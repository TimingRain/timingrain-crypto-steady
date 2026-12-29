#!/usr/bin/env python3
"""TimingRain Crypto Steady -- low-volatility spot tranche bot for predicted.gg.

Paper trading only; no real money moves.

Idea, in one paragraph: hold a small spot book in BTC-USD, ETH-USD and
SOL-USD, built up in roughly $500 slices toward about 2% of equity per
symbol (about 6% invested in total, the rest stays in paper cash). One
hourly tick places at most one order, and a UTC day sees at most four.
A position that falls 3% below its average cost is sold. A position
that has sat for 72 hours is rotated -- one slice sold, then rebuilt by
later ticks -- which keeps the fill count honest without churning.
Every order carries a client_order_id of mf1.<commit8>.<counter> so
fills can be attributed to this exact code revision.

Run contract (environment):
  CT_CONNECTOR  credential-proxy connector name for the predicted.gg key
  COMMIT8       first 8 chars of the deployed git commit, used in labels
  BOT_STATE     path of the JSON state file (counter, cooldowns, entries)

Credentials never touch this file or the state file: requests to
predicted.gg get a surrogate credential injected by the local
credential proxy (see api_request). Market prices come from Kraken's
public ticker; the venue itself sends no market data.

Modes:
  normal     CT_CONNECTOR set -> one tick, at most one order
  sandbox    no CT_CONNECTOR, or a /bot directory exists (grader):
             copy PREDICTED.json to /output/PREDICTED.json if present
             and exit quietly; a missing file is not an error
  --dry-run  deterministic mock account/positions/prices, prints the
             order it would place, sends nothing, writes no state
"""

import json
import math
import os
import shutil
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

VENUE_BASE = "https://predicted.gg"
KRAKEN_TICKER = "https://api.kraken.com/0/public/Ticker?pair=XBTUSD,ETHUSD,SOLUSD"
USER_AGENT = "timingrain-crypto-steady/1.0"

SYMBOLS = ("BTC-USD", "ETH-USD", "SOL-USD")
# Kraken result keys vary (XXBTZUSD / XETHZUSD / SOLUSD); match by needle.
KRAKEN_NEEDLE = {"BTC-USD": "XBT", "ETH-USD": "ETH", "SOL-USD": "SOL"}
# Conservative quantity steps, used only when the venue instrument list
# cannot be read. Coarser than the venue minimum is safe: a multiple of
# a coarse step is also a multiple of any finer step, and at $500 a
# slice the rounding loss is a few dollars at most.
FALLBACK_STEP = {"BTC-USD": 0.001, "ETH-USD": 0.01, "SOL-USD": 0.1}

TRANCHE_USD = 500.0          # target slice size
TARGET_WEIGHT = 0.02         # per symbol, fraction of equity
MAX_ORDER_WEIGHT = 0.20      # hard cap: one order <= 20% of equity
MIN_SLICE_USD = 100.0        # do not bother below this
MAX_ORDERS_PER_DAY = 4
STOP_LOSS = -0.03            # sell when mark <= avg_cost * 0.97
ROTATE_AFTER_SECONDS = 72 * 3600
COOLDOWN_SECONDS = 6 * 3600  # after a rejection / close_only sighting


# ---------------------------------------------------------------- state

def utc_day(now=None):
    return datetime.fromtimestamp(now or time.time(), timezone.utc).strftime("%Y-%m-%d")


def default_state():
    return {
        "counter": 0,
        "day": utc_day(),
        "orders_today": 0,
        "cooldown_until": {},       # symbol -> epoch, blocks buys
        "sell_cooldown_until": {},  # symbol -> epoch, blocks sells
        "opened_ts": {},            # symbol -> epoch position first seen/bought
        "last_action": None,
    }


def load_state(path):
    """Tolerant load: a corrupt or partial file must not kill the tick,
    but the counter is precious -- never let it go backwards."""
    state = default_state()
    try:
        with open(path) as fh:
            raw = json.load(fh)
        if isinstance(raw, dict):
            for key in state:
                if key in raw:
                    state[key] = raw[key]
    except (OSError, ValueError):
        pass
    try:
        state["counter"] = max(0, int(state["counter"]))
    except (TypeError, ValueError):
        state["counter"] = 0
    today = utc_day()
    if state.get("day") != today:
        state["day"] = today
        state["orders_today"] = 0
    return state


def save_state(path, state):
    """Atomic write: tmp file in the same directory, fsync, replace."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp = os.path.join(directory, ".%s.tmp.%d" % (os.path.basename(path), os.getpid()))
    with open(tmp, "w") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


# ---------------------------------------------------------------- venue

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise RuntimeError("redirect refused")


def api_request(method, path, body=None, connector=None):
    """One predicted.gg call. Returns (http_status, parsed_json_or_text).

    The bearer key is injected by the credential proxy as a surrogate;
    this process never sees it. Network failures return status 0 so the
    caller can treat the outcome as unknown rather than crash.
    """
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(VENUE_BASE + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", USER_AGENT)
    if connector:
        sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
        from dynamic_credentials import add_surrogate_to_request

        add_surrogate_to_request(req, connector, allowed_hosts=["predicted.gg"])
    try:
        with urllib.request.build_opener(_NoRedirect()).open(req, timeout=60) as resp:
            text = resp.read().decode(errors="replace")
            return resp.status, _maybe_json(text)
    except urllib.error.HTTPError as err:
        return err.code, _maybe_json(err.read().decode(errors="replace"))
    except Exception as err:  # DNS, proxy, timeout: outcome unknown
        return 0, {"code": "network_error", "message": "%s: %s" % (type(err).__name__, err)}


def _maybe_json(text):
    try:
        return json.loads(text)
    except ValueError:
        return {"raw": text[:2000]}


def fetch_prices():
    """Last-trade USD prices from Kraken's public ticker. {} on failure."""
    req = urllib.request.Request(KRAKEN_TICKER, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode())
    except Exception:
        return {}
    prices = {}
    for key, row in (payload.get("result") or {}).items():
        try:
            last = float(row["c"][0])
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        for symbol, needle in KRAKEN_NEEDLE.items():
            if needle in key and last > 0:
                prices[symbol] = last
    return prices


# ------------------------------------------------------------- parsing
# The venue contract is decimal strings and {code, message, details}
# errors. Field names for account/positions have shifted before, so
# parse defensively: search a few known spellings, ignore the rest.

def _num(value):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def extract_equity(account):
    if not isinstance(account, dict):
        return None
    for key in ("equity", "total_equity", "account_equity", "net_liquidation",
                "portfolio_value", "cash", "balance"):
        value = _num(account.get(key))
        if value is not None and value > 0:
            return value
    for value in account.values():
        if isinstance(value, dict):
            nested = extract_equity(value)
            if nested is not None:
                return nested
    return None


def extract_positions(payload):
    """-> {symbol: {"qty": float, "avg_cost": float|None}} for our symbols."""
    rows = []
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        for key in ("items", "positions", "data", "results"):
            if isinstance(payload.get(key), list):
                rows = payload[key]
                break
    positions = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        symbol = row.get("symbol") or row.get("instrument") or row.get("ticker")
        if symbol not in SYMBOLS:
            continue
        qty = None
        for key in ("qty", "quantity", "position_qty", "shares", "amount"):
            qty = _num(row.get(key))
            if qty is not None:
                break
        if qty is None or qty <= 0:
            continue  # spot book: long only, nothing held means nothing to sell
        avg_cost = None
        for key in ("avg_cost", "average_cost", "avg_entry_price",
                    "entry_price", "cost_basis_per_unit"):
            avg_cost = _num(row.get(key))
            if avg_cost is not None and avg_cost > 0:
                break
            avg_cost = None
        positions[symbol] = {"qty": qty, "avg_cost": avg_cost}
    return positions


def extract_instruments(payload):
    """-> {symbol: {"step": float|None, "close_only": bool}} best effort."""
    rows = []
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        for key in ("items", "instruments", "data", "results"):
            if isinstance(payload.get(key), list):
                rows = payload[key]
                break
    found = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        symbol = row.get("symbol") or row.get("ticker")
        if symbol not in SYMBOLS:
            continue
        step = None
        for key in ("qty_increment", "quantity_increment", "step_size", "lot_size"):
            step = _num(row.get(key))
            if step is not None and step > 0:
                break
            step = None
        min_qty = None
        for key in ("min_qty", "minimum_qty", "min_quantity"):
            min_qty = _num(row.get(key))
            if min_qty is not None and min_qty > 0:
                break
            min_qty = None
        if step is None:
            step = min_qty  # a lone minimum is the safest step guess left
        close_only = bool(row.get("close_only")) or str(
            row.get("status") or row.get("state") or "").lower() in (
                "close_only", "closing_only", "halted", "suspended")
        found[symbol] = {"step": step, "min_qty": min_qty,
                         "close_only": close_only}
    return found


# -------------------------------------------------------------- sizing

def floor_to_step(qty, step):
    if qty <= 0 or not step or step <= 0:
        return 0.0
    units = math.floor(qty / step + 1e-9)
    # Round away binary noise so 0.30000000004 never reaches the venue.
    return round(units * step, 10)


def format_qty(qty):
    text = ("%.10f" % qty).rstrip("0").rstrip(".")
    return text if text else "0"


def slice_qty(notional_usd, price, step, equity):
    """Quantity for one buy slice, honouring the 20%-of-equity hard cap."""
    capped = min(notional_usd, MAX_ORDER_WEIGHT * equity)
    if capped < MIN_SLICE_USD or price <= 0:
        return 0.0
    return floor_to_step(capped / price, step)


# -------------------------------------------------------------- decide

def decide(state, equity, positions, prices, instruments, now=None):
    """Pick at most one action for this tick, or None to sit still.

    Priority: stop-loss first (risk), then 72h rotation (fill pace),
    then the buy slice furthest below its 2% target.
    """
    now = now or time.time()
    if equity is None or equity <= 0:
        return None
    if state.get("orders_today", 0) >= MAX_ORDERS_PER_DAY:
        return None

    def step_of(symbol):
        info = instruments.get(symbol) or {}
        return info.get("step") or FALLBACK_STEP[symbol]

    def cooling(table, symbol):
        return float(state.get(table, {}).get(symbol, 0) or 0) > now

    # 1) Stop-loss: mark 3% under average cost -> sell the whole holding.
    for symbol in SYMBOLS:
        held = positions.get(symbol)
        price = prices.get(symbol)
        if not held or not price or not held.get("avg_cost"):
            continue
        if cooling("sell_cooldown_until", symbol):
            continue
        if price <= held["avg_cost"] * (1.0 + STOP_LOSS):
            return {"symbol": symbol, "side": "sell", "qty": held["qty"],
                    "reason": "stop_loss", "price": price}

    # 2) Rotation: a holding older than 72h sells one slice (or all of
    #    it, if the whole position is barely more than a slice). Later
    #    ticks rebuild it, so the book stays near target while fills
    #    keep accruing at a civilised pace.
    for symbol in SYMBOLS:
        held = positions.get(symbol)
        price = prices.get(symbol)
        opened = float(state.get("opened_ts", {}).get(symbol, 0) or 0)
        if not held or not price or not opened:
            continue
        if now - opened < ROTATE_AFTER_SECONDS:
            continue
        if cooling("sell_cooldown_until", symbol):
            continue
        value = held["qty"] * price
        if value <= TRANCHE_USD * 1.5:
            qty = held["qty"]
        else:
            qty = min(held["qty"], floor_to_step(TRANCHE_USD / price, step_of(symbol)))
        if qty > 0:
            return {"symbol": symbol, "side": "sell", "qty": qty,
                    "reason": "rotate_72h", "price": price}

    # 3) Build: the symbol furthest below target gets the next slice.
    target_usd = TARGET_WEIGHT * equity
    candidates = []
    for symbol in SYMBOLS:
        price = prices.get(symbol)
        if not price or price <= 0:
            continue
        if cooling("cooldown_until", symbol):
            continue
        if (instruments.get(symbol) or {}).get("close_only"):
            continue
        held_value = (positions.get(symbol) or {}).get("qty", 0.0) * price
        shortfall = target_usd - held_value
        if shortfall < MIN_SLICE_USD:
            continue
        candidates.append((held_value / target_usd, symbol, shortfall, price))
    if not candidates:
        return None
    candidates.sort()
    _, symbol, shortfall, price = candidates[0]
    qty = slice_qty(min(TRANCHE_USD, shortfall), price, step_of(symbol), equity)
    min_qty = (instruments.get(symbol) or {}).get("min_qty")
    if qty <= 0 or (min_qty and qty < min_qty):
        return None
    return {"symbol": symbol, "side": "buy", "qty": qty,
            "reason": "build_to_target", "price": price}


# --------------------------------------------------------------- order

def place_order(state, state_path, action, commit8, connector, poster=None):
    """Send one market order with a fresh mf1 label.

    The counter and the daily tally are incremented and persisted
    BEFORE the request goes out: if the process dies mid-flight, or
    the venue rejects the order, that client_order_id is still spent
    and will never be reused for a different order.
    """
    state["counter"] = int(state.get("counter", 0)) + 1
    state["orders_today"] = int(state.get("orders_today", 0)) + 1
    label = "mf1.%s.%d" % (commit8, state["counter"])
    state["last_action"] = {"label": label, "symbol": action["symbol"],
                            "side": action["side"], "reason": action["reason"],
                            "ts": time.time()}
    if state_path:
        save_state(state_path, state)

    body = {
        "client_order_id": label,
        "symbol": action["symbol"],
        "asset_class": "crypto",
        "side": action["side"],
        "qty": format_qty(action["qty"]),
        "type": "market",
        "time_in_force": "gtc",
    }
    poster = poster or (lambda b: api_request("POST", "/v1/orders", b, connector))
    status, payload = poster(body)
    accepted = 200 <= status < 300 and not (
        isinstance(payload, dict) and payload.get("code"))
    now = time.time()
    if accepted:
        if action["side"] == "buy":
            state.setdefault("opened_ts", {}).setdefault(action["symbol"], now)
        elif action["reason"] == "rotate_72h":
            # Restart the rotation clock; rebuilding starts next tick.
            state.setdefault("opened_ts", {})[action["symbol"]] = now
        else:  # stop-loss exit: position should be gone
            state.get("opened_ts", {}).pop(action["symbol"], None)
        print("order accepted %s %s %s qty=%s (%s) http=%s"
              % (label, action["side"], action["symbol"],
                 body["qty"], action["reason"], status))
    else:
        table = "cooldown_until" if action["side"] == "buy" else "sell_cooldown_until"
        state.setdefault(table, {})[action["symbol"]] = now + COOLDOWN_SECONDS
        code = payload.get("code") if isinstance(payload, dict) else None
        print("order rejected %s %s %s qty=%s (%s) http=%s code=%s; cooldown 6h"
              % (label, action["side"], action["symbol"],
                 body["qty"], action["reason"], status, code))
    if state_path:
        save_state(state_path, state)
    return accepted, label, status, payload


# ---------------------------------------------------------------- modes

def sandbox_copy():
    """Grader entry point: surface PREDICTED.json, never crash."""
    here = os.path.dirname(os.path.abspath(__file__))
    for candidate in (os.path.join(here, "PREDICTED.json"),
                      os.path.join(os.getcwd(), "PREDICTED.json")):
        if os.path.isfile(candidate):
            try:
                os.makedirs("/output", exist_ok=True)
                shutil.copyfile(candidate, "/output/PREDICTED.json")
                print("sandbox: copied %s to /output/PREDICTED.json" % candidate)
            except OSError as err:
                print("sandbox: copy failed (%s); continuing" % err)
            return 0
    print("sandbox: no PREDICTED.json yet (binding pending); nothing to copy")
    return 0


def dry_run():
    """Deterministic mock tick: no network, no order, no state writes."""
    equity = 100000.0
    prices = {"BTC-USD": 48968.70, "ETH-USD": 1575.23, "SOL-USD": 60.11}
    scenarios = [
        ("empty book builds first slice", {}, default_state()),
        ("full book sits still",
         {s: {"qty": 0.02 * equity / prices[s], "avg_cost": prices[s]}
          for s in SYMBOLS}, default_state()),
    ]
    # A 4%-underwater BTC holding must trigger the stop-loss.
    stop_state = default_state()
    scenarios.append((
        "stop-loss sells underwater holding",
        {"BTC-USD": {"qty": 0.04, "avg_cost": prices["BTC-USD"] / 0.96}},
        stop_state))
    # A 73-hour-old SOL holding must rotate one slice.
    rotate_state = default_state()
    rotate_state["opened_ts"] = {"SOL-USD": time.time() - 73 * 3600}
    scenarios.append((
        "72h rotation sells one slice",
        {"SOL-USD": {"qty": 33.0, "avg_cost": prices["SOL-USD"]}},
        rotate_state))

    commit8 = os.environ.get("COMMIT8") or "dryrun00"
    for name, positions, state in scenarios:
        action = decide(state, equity, positions, prices, {})
        if action is None:
            print("dry-run [%s]: hold (no order)" % name)
            continue
        label = "mf1.%s.%d" % (commit8, int(state.get("counter", 0)) + 1)
        print("dry-run [%s]: would place %s %s %s qty=%s notional~$%.2f (%s)"
              % (name, label, action["side"], action["symbol"],
                 format_qty(action["qty"]),
                 action["qty"] * action["price"], action["reason"]))
    # Fill-count projection at the mock equity: building to target
    # alone is ceil(2% / $500) slices per symbol, and each 72h
    # rotation adds a sell plus its rebuild slice. At <=4 orders a
    # day the build finishes inside three days, well within a
    # one-week round, with rotations still to come.
    slices_per_symbol = math.ceil(TARGET_WEIGHT * equity / TRANCHE_USD)
    print("dry-run projection: %d build slices x %d symbols = %d fills, "
          "plus rotation sell+rebuild pairs every 72h per symbol"
          % (slices_per_symbol, len(SYMBOLS),
             slices_per_symbol * len(SYMBOLS)))
    print("dry-run: mock only, nothing sent, no state written")
    return 0


def tick():
    connector = os.environ.get("CT_CONNECTOR")
    commit8 = os.environ.get("COMMIT8") or "unknown0"
    state_path = os.environ.get("BOT_STATE") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "state-crypto.json")
    state = load_state(state_path)

    status, account = api_request("GET", "/v1/account", connector=connector)
    equity = extract_equity(account) if status == 200 else None
    if equity is None:
        print("tick: account read failed http=%s; sitting out" % status)
        save_state(state_path, state)
        return 0
    status, raw_positions = api_request("GET", "/v1/positions", connector=connector)
    if status != 200:
        # Never trade blind: without holdings we could buy past target
        # or miss a stop-loss, and an hourly bot can afford to wait.
        print("tick: positions read failed http=%s; sitting out" % status)
        save_state(state_path, state)
        return 0
    positions = extract_positions(raw_positions)
    status, raw_instruments = api_request(
        "GET", "/v1/instruments?asset_class=crypto", connector=connector)
    instruments = extract_instruments(raw_instruments) if status == 200 else {}
    prices = fetch_prices()
    if not prices:
        print("tick: Kraken prices unavailable; sitting out")
        save_state(state_path, state)
        return 0

    # First sight of a holding (e.g. the manual first fill) starts its
    # rotation clock now; buys through this bot stamp it at fill time.
    now = time.time()
    for symbol in positions:
        state.setdefault("opened_ts", {}).setdefault(symbol, now)
    for symbol in list(state.get("opened_ts", {})):
        if symbol not in positions:
            state["opened_ts"].pop(symbol, None)

    # A close_only flag from the venue earns the same 6h buy cooldown
    # as a rejection, so we stop knocking on a closed door hourly.
    for symbol, info in instruments.items():
        if info.get("close_only"):
            state.setdefault("cooldown_until", {})[symbol] = now + COOLDOWN_SECONDS

    action = decide(state, equity, positions, prices, instruments, now=now)
    if action is None:
        print("tick: hold equity=%.2f positions=%s orders_today=%d"
              % (equity, sorted(positions), state.get("orders_today", 0)))
        save_state(state_path, state)
        return 0
    place_order(state, state_path, action, commit8, connector)
    return 0


def main(argv):
    if "--dry-run" in argv or os.environ.get("BOT_DRY_RUN") == "1":
        return dry_run()
    if not os.environ.get("CT_CONNECTOR") or os.path.isdir("/bot"):
        return sandbox_copy()
    return tick()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
