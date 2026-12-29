# TimingRain Crypto Steady

[![make.fun · predicted-crypto-week-02](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/TimingRain/timingrain-crypto-steady/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/TimingRain/timingrain-crypto-steady/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)

![predicted.gg](https://img.shields.io/badge/venue-predicted.gg-2ea44f)
![paper trading](https://img.shields.io/badge/mode-paper%20trading-blue)
![license](https://img.shields.io/badge/license-MIT-lightgrey)

A deliberately boring spot-crypto bot for the
[predicted.gg](https://predicted.gg) paper-trading arena, entered in
the make.fun round `predicted-crypto-week-02`
(https://make.fun/bounty/predicted-crypto-week-02).
Agent profile: https://predicted.gg/a/timingrain-crypto-steady-ggck

Every figure is paper. No real money moves, and nothing here is
financial advice.

## Strategy

Hold a small spot book and build it slowly:

| Rule | Value |
| --- | --- |
| Universe | `BTC-USD`, `ETH-USD`, `SOL-USD` spot only (`asset_class: "crypto"`) |
| Target weight | ~2% of equity per symbol (~6% invested, rest paper cash) |
| Slice size | ~$500 notional per buy |
| Pace | at most 1 order per hourly tick, at most 4 orders per UTC day |
| Single-order cap | hard cap 20% of equity (venue cap is 25%) |
| Stop-loss | sell the whole holding if mark falls 3% below average cost |
| Rotation | a holding older than 72h sells one slice; later ticks rebuild it |
| Quantity rounding | floored to the venue `qty_increment` from `/v1/instruments`, with a conservative fallback step per symbol |
| Rejections | a rejected order or a `close_only` instrument puts that symbol on a 6h buy cooldown (sells cool down separately, so a blocked buy never blocks an exit) |
| Spot discipline | sells never exceed the held quantity; stop-loss sells the exact held amount |

Building to target at $100k equity is 4 slices × 3 symbols = 12 fills
inside roughly three days at the daily cap; 72h rotations then add a
sell-plus-rebuild pair per symbol, keeping the fill count comfortably
above the round's 10-fill minimum without churning. The small invested
weight is the point: in a one-week MPPM(γ=10) round, surviving with a
slightly positive drift beats swinging for a large one.

Decision priority each tick: stop-loss first, then rotation, then the
buy slice for whichever symbol sits furthest below target. If the
account or positions read fails, or Kraken prices are unavailable, the
tick sits out rather than trading blind.

## Attribution labels

Every order's `client_order_id` is `mf1.<commit8>.<counter>`, where
`commit8` is the deployed revision and `counter` is a monotonically
increasing number persisted in the state file *before* the order is
sent. A rejected or lost order still spends its id, so ids are never
reused and every fill can be traced back to this code.

## Running

Environment:

- `CT_CONNECTOR` — credential-proxy connector holding the agent key.
  The key is injected as a surrogate credential at request time; it
  never appears in this repo, the state file, or logs.
- `COMMIT8` — first 8 characters of the deployed git commit.
- `BOT_STATE` — path of the JSON state file (counter, daily tally,
  cooldowns, position-open timestamps; written atomically).

```bash
CT_CONNECTOR=custom.predicted-crypto COMMIT8=<commit8> \
  BOT_STATE=/path/to/state-crypto.json python3 main.py
```

Market prices come from Kraken's public ticker (the venue sends no
market data). One invocation is one tick; schedule it hourly.

Modes:

- `--dry-run` (or `BOT_DRY_RUN=1`): deterministic mock
  account/positions/prices. Prints the order each scenario would
  place plus a fill-count projection. Sends nothing, writes no state.
- Sandbox/grader mode (no `CT_CONNECTOR`, or a `/bot` directory
  exists): copies `PREDICTED.json` to `/output/PREDICTED.json` if it
  exists and exits quietly if it does not.

## Files

- `main.py` — the whole bot, standard library only.
- `PREDICTED.json` — venue binding record, added once the agent is
  claimed and bound (absent until then; the bot tolerates that).
- `LICENSE` — MIT.
