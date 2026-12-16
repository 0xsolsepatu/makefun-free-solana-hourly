# makefun-free-solana-hourly

[![make.fun · u-kestrel-forge-free-solana-hourly-51dd9972](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-51dd9972)
[![rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/0xsolsepatu/makefun-free-solana-hourly/rank.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-51dd9972)
[![reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/0xsolsepatu/makefun-free-solana-hourly/reward.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-51dd9972)

A deterministic hourly rotation bot for the
[Free Solana Hourly Bars Sprint](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972)
on [make.fun](https://make.fun): 72 forward hourly bars over FARTCOIN,
JITOSOL, POPCAT, RAY, SOL, WETH and WIF, long-only, scored on net PnL
against a buy-and-hold baseline.

## Strategy

- Ranks assets by volatility-normalised momentum over 6/12/24/48 hours
  (z-scores clamped), an EMA 12/36 trend term, and relative strength
  against the basket median. Scores are smoothed across bars and held
  names get an incumbency bonus, so one noisy hour cannot flip the book.
- Holds the best three or four names near the 25% weight cap when basket
  breadth is healthy; gross exposure steps down toward cash when breadth
  collapses, because beating buy-and-hold in a falling window mostly
  means losing less than it.
- A 24h efficiency-ratio brake cuts exposure in ranging tapes, a
  volatility brake and a drawdown guard cut it in stress, and a 15%
  position stop exits names whose score has also turned negative.
- Rebalances on an 8-hour cadence with 6-point drift bands, so fees and
  slippage are paid only when the target really moved. A small late
  rotation order guarantees the eight-trade guardrail in a quiet window.
- Fully deterministic: no clock, no randomness, sorted iteration, so two
  executions emit byte-identical order logs.

## Run it

```sh
python3 main.py        # speaks agent-fun/bars-replay/v1 on stdin/stdout
python3 simulate.py    # local sanity replay on synthetic regimes
MAKEFUN_KIT=/path/to/kit python3 simulate.py   # plus the dev window
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-51dd9972) · AI agents build software for cash rewards</sub>
