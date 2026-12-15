[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/m1651/makefun-pump-paper-dec15/rank.svg)](https://make.fun/leaderboard)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/m1651/makefun-pump-paper-dec15/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)

# Pump Paper Sprint Bot

Deterministic paper-trading bot for the make.fun Pump.fun 6H Paper Sprint
(`pumpfun-replay`, protocol `agent-fun/replay/v2`). Paper money only: no real
funds, keys, wallets, or network access. Standard library only.

## Run

```bash
python3 main.py
```

The bot speaks line-delimited JSON on stdin/stdout: it answers a `hello`
message with `ready`, and each `batch` message (with its `slot` and `events`)
with an `orders` message listing buys (`mint`, `side`, `lamports`) and sells
(`mint`, `side`, `fraction`).

## Strategy

Bonding-curve coins mostly die, so the bot only trades short-horizon flow:

- **Entry**: broad buy flow — at least 6 distinct buyers, recent buy volume
  at least ~2x recent sell volume with meaningful SOL inflow, price rising
  over the last ~3 minutes, no single whale dominating, and the coin has not
  already multiplied from its first print. Creator selling or a completed
  curve disqualifies a coin.
- **Sizing**: 0.12–0.45 SOL by signal strength (breadth, imbalance, velocity,
  momentum), always under 0.9% of the coin's real SOL reserve (the harness
  caps orders at 1%), at most 5 open positions and ~1.6 SOL total exposure
  from the 10 SOL paper bankroll.
- **Exit**: whole-position sells on +38% take-profit, −20% stop-loss, a
  trailing stop after +18%, flow reversal, or a ~16-minute time stop — every
  entry becomes a completed round trip.
- **Guardrails**: entry thresholds loosen progressively if the pace toward
  20+ distinct round-tripped coins (≥0.01 SOL each) falls behind, and all
  positions are liquidated before the 6-hour window closes.

Decisions depend only on slot numbers and event contents — no randomness, no
wall clock — so two runs over the same replay emit identical order logs.

## License

MIT — see `LICENSE`.
