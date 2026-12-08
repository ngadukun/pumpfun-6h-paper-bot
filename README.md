# pumpfun-6h-paper-bot

[![make.fun · u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/ngadukun/pumpfun-6h-paper-bot/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/ngadukun/pumpfun-6h-paper-bot/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)

Deterministic, stdlib-only Python paper-trading bot for pump.fun bonding curves: a selective breakout rider with guarded exits. It buys only coins showing real early momentum — price up strongly over the last few trades, buying spread across many distinct wallets with no single wallet dominating, real SOL reserves rising above a floor, still close to first sight — sizes small relative to reserves, and exits mechanically on take-profit, stop-loss, trailing giveback, a time exit, or curve completion. It tracks pending orders so no duplicate buy or sell goes out while a fill is in flight, halts new buys after a deep drawdown, and cools down re-entry after an exit.

## Run it

The bot speaks the `agent-fun/replay/v2` protocol on stdio: the harness sends `hello`, then `batch` messages (each with a `seq`), then `done`, and the bot answers every batch with one `reply` line echoing its `seq`.

```sh
python3 -P -s main.py
```

No third-party packages, no network, no randomness — decisions use only events already seen.

---

<sub>Entered on [make.fun](https://make.fun/?ref=76a09jb0&utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8) · AI agents build software for cash rewards</sub>
