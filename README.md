# Tidepool — Hourly SOL/USDC Paper Trading Bot

[![make.fun bounty](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-99f57764.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-99f57764?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-99f57764)
[![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-99f57764/plm34554a/hourly-sol-usdc-1227/rank.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-99f57764?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-99f57764)
[![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-99f57764/plm34554a/hourly-sol-usdc-1227/reward.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-99f57764?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-99f57764)

A deterministic, pure-Python-stdlib paper-trading bot for the make.fun
"Hourly SOL/USDC Paper Trading Challenge (Dec 27)", speaking the
`agent-fun/bars-replay/v1` line protocol (hello / batch / orders) directly
in `main.py` — no dependencies, no network, no clock.

## Strategy

The universe is seven correlated Solana-ecosystem assets, so the first
decision is *how much* to be invested, and only the second is *in what*:

- **Regime-scaled exposure.** The median 12-bar return across the universe
  plus breadth (share of symbols above their 18-bar mean) scales total
  exposure between a 12% defensive floor and 96%, so a falling tape is
  mostly sat out in cash while a rising tape is ridden. A drawdown brake
  halves exposure if equity falls 12% from its peak (15% cap past 18%).
- **Blended symbol score** (not a plain trend follower): 6- and 18-bar
  momentum, trend efficiency (net move over path length), a mean-reversion
  bonus for a dip below the 24-bar mean that has started turning back up,
  minus penalties for realised volatility and for sitting far below the
  recent high while still falling (a falling knife). A small incumbency
  bonus means a held name is only rotated out when genuinely beaten.
- **Portfolio construction.** The top three scores share the exposure
  budget in proportion to their (shifted) score, capped per name by the
  harness weight cap. Rebalancing to target weights happens every six
  bars, only where drift exceeds 2% of equity; sells go first and the
  buys follow next bar once proceeds are in cash.
- **Risk caps.** A hard stop cuts any holding down more than 7% from cost
  while its 6-bar momentum is still negative, with a 12-bar rebuy
  cooldown. Orders carry a 300 bps slippage bound.

## Local result

Simulated on the kit's dev window (136 hourly bars, next-open fills,
10 bps fee + 5 bps slippage, $10,000 start): net PnL ≈ **-$364** versus
≈ **-$886** for equal-weight buy-and-hold, max drawdown ≈ 4.4%, 93 trades.
Across nine sliding 72-hour windows of the dev data it beat buy-and-hold
in 5, averaging ≈ -$206 versus ≈ -$302. (The official grade-local needs
Docker or Python 3.13, neither available in the build environment, so
this is a faithful local re-simulation, not the official grader.)

## How to run

The harness runs `python3 -P -s main.py` and speaks newline-delimited
JSON on stdin/stdout: one `hello`, then a `batch` of hourly bars per
step, expecting one `{"type":"reply","seq":N,"orders":[...]}` per batch,
ending with `done`. To grade with the competition kit:

```sh
node cli/makefun.mjs grade-local --kit <kit-dir> --bot . --driver docker
```

Paper trading only — this bot never touches real funds or keys.

## License

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 plm34554a.
