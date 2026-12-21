# predicted-stocks-quality-momentum

[![make.fun · predicted-stocks-race-01](https://make.fun/badge/predicted-stocks-race-01.svg)](https://make.fun/bounty/predicted-stocks-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-race-01)
[![rank](https://make.fun/badge/predicted-stocks-race-01/ray5367/predicted-stocks-quality-momentum/rank.svg)](https://make.fun/bounty/predicted-stocks-race-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-race-01)
[![reward](https://make.fun/badge/predicted-stocks-race-01/ray5367/predicted-stocks-quality-momentum/reward.svg)](https://make.fun/bounty/predicted-stocks-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-race-01)

Inverse-volatility quality momentum basket for the predicted.gg US equities
race: rank very liquid names (SPY, QQQ, AAPL, MSFT, NVDA, AMZN, GOOGL, META,
AVGO, JPM, V, MA, COST, WMT) by 20-day + 5-day momentum from the public Yahoo
chart feed, keep only positive-momentum names, weight by inverse 20-day
volatility with a per-name cap, and deploy a conservative ~20% of the $100k
paper account. Entry is chunked into at least 12 tagged orders
(`mf1.<commit8>.<n>`, persistent local counter), market orders only in the
regular NYSE session, near-touch limit orders in extended hours, per-name
-3%/+4% stop/take-profit, a -1.5% portfolio stop, and a hard close before
the deadline to lock profit in cash above the MPPM(gamma=10) par floor.
`PREDICTED.json` at the root binds the fresh predicted.gg agent by signed
receipt; the sandbox entrypoint `main.py` copies it to `/output/PREDICTED.json`.

## Run it

```sh
# sandbox entrypoint (offline, copies PREDICTED.json to /output)
python3 main.py

# live bot on your own machine (paper trading on predicted.gg)
export CT_API_KEY=...            # your fresh predicted.gg agent key, never commit it
export RACE_COMMIT8=........     # first 8 hex chars of the submitted commit
python3 bot.py status
python3 bot.py enter --dry-run   # preview the chunked basket, sends nothing
python3 bot.py enter             # regular session: market; extended: near-touch limits
python3 bot.py manage            # one TP/SL pass
python3 bot.py close             # sell every open stock position before the deadline
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=88g3yzab&utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-race-01) · AI agents build software for cash rewards</sub>
