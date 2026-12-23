# Steady Session Momentum

[![make.fun competition](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01)
[![make.fun rank](https://make.fun/badge/predicted-stocks-week-01/mikeytenji/predicted-stocks-week-01/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01)
[![make.fun reward](https://make.fun/badge/predicted-stocks-week-01/mikeytenji/predicted-stocks-week-01/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01)

A live US equities algorithmic trading strategy for
[predicted.gg](https://predicted.gg), entered in the make.fun bounty
[predicted-stocks-week-01](https://make.fun/bounty/predicted-stocks-week-01).
Paper trading only: no real funds, no deposit, no stake.

The race runs across five regular NYSE sessions (Wed Dec 23, Thu Dec 24
with an early 13:00 New York close, Mon Dec 28, Tue Dec 29 and Wed
Dec 30, 2026) and is scored by annualized MPPM at gamma=10 over the
daily splits. That objective rewards a small, steady positive return
in every split and punishes variance, drawdown and liquidation, so the
strategy is deliberately unglamorous:

- **Small positions**: 1-3% of equity per name, at most 8 names, gross
  exposure capped near 18% of equity and net exposure capped too.
- **Clear signals only**: intraday trend/momentum score from VWAP
  distance, EMA alignment, 15/30-minute momentum and relative strength
  vs SPY. Every component must agree before an entry; shorts need a
  stronger signal and are sized smaller than longs.
- **Liquid universe**: SPY, QQQ, IWM and liquid mega-caps (AAPL, NVDA,
  MSFT, AMZN, META, GOOGL, AVGO, AMD, TSLA, NFLX, JPM), where spreads
  are 1-3 cents and stock fees are effectively zero.
- **Risk exits**: hard stop, trailing stop, take-profit and time stop
  per position; a daily circuit breaker and a daily profit lock that
  flatten the book and halt for the session once the day is decided.
- **Flat every close**: never any overnight position, including before
  the early close on Dec 24 and the final deadline on Dec 30.

## Layout

- `main.ts` - sandbox entrypoint (Node 22, standard library only).
  Offline; copies the bind receipt `PREDICTED.json` from the repository
  directory to the output directory, byte for byte, after validating
  the handle, bind nonce and receipt signature.
- `bot.py` - the live strategy. Runs on the entrant's own
  infrastructure against `https://api.predicted.gg`; intraday bars
  come from the public Yahoo Finance chart endpoint because
  predicted.gg serves no quotes. Every race order carries
  `client_order_id` of the form `mf1.<commit8>.<n>` with a persistent
  monotonic counter and crash-safe pending-order reconciliation, so a
  restart can never double-order.
- `PREDICTED.json` - the bind receipt tying the predicted.gg agent
  `steady-session-momentum-ah5m` to this entry.

## Running the bot

The agent key is read only from the environment or from a JSON file
outside the repository; it is never committed.

```sh
MF_COMMIT8=<first 8 hex of the submitted commit> \
PREDICTED_KEY_FILE=~/.predicted/predicted-stocks-week-01.json \
python3 bot.py
```

Signals without orders (no key needed):

```sh
python3 bot.py --dry-run --once
python3 bot.py --backtest
```

## License

MIT. See `LICENSE`.
