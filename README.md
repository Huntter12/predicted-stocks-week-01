# Cakrawala Steady Momentum

[![make.fun](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/Huntter12/predicted-stocks-week-01/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/Huntter12/predicted-stocks-week-01/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01)

A conservative live US equities bot racing on
[predicted.gg](https://predicted.gg) for the make.fun campaign
**predicted-stocks-week-01** — five NYSE sessions (23, 24 early-close,
28, 29, 30 December 2026), ranked by annualized **MPPM(gamma = 10)**.

## Why steady beats spectacular here

MPPM at gamma = 10 penalizes variance at roughly `5 * sigma^2` per
day and only pays above the cash par floor (`MPPM > 0`). Five splits
is a tiny sample: one reckless day can erase four good ones, while a
small, repeatable positive day compounds through the measure. So this
bot is built to be boring on purpose:

- **Small gross**: at most 20% of the $100,000 paper equity invested,
  at most 4% in any single name, across SPY, QQQ, AAPL, MSFT, NVDA,
  AMZN, GOOGL and JPM. Weak-signal days run even smaller.
- **Signal-scaled weights**: 20-day trend, 5-day momentum and intraday
  drift versus the session mean price, blended into a score in
  [-1, 1]. A 0.4% placeholder per name keeps fill count deterministic;
  SPY/QQQ keep a 1.5% core floor unless their trend is strongly down.
- **Tranche entries**: observe the first 15 minutes, buy 60% of target,
  then top up after an hour only in names still above their intraday
  mean and only while the day is not already down.
- **Hard daily brakes**: flatten everything and stop for the day at
  -0.20% of equity; sell half at +0.25% and flatten if the day gives
  back to +0.12%; sell half on a 0.18% peak-to-now give-back; exit any
  name down 1.0% from its average entry.
- **Flat before every close**: everything is sold in the last 20
  minutes of each session. Each split is locked in; no overnight gap,
  earnings print or weekend headline can reach the next split.

## How it runs

- `main.py` — sandbox entrypoint. Copies `PREDICTED.json` from `/bot`
  to `/output` byte-identically (cleaning only the contents of the
  output directory, never the directory itself). No network, no
  secrets, standard library only.
- `bind.py` — derives the deterministic `mf1:<base32>` bind nonce,
  places the far-below-touch resting BTC-USD limit order that carries
  it, and writes `PREDICTED.json` (`handle` + `order` + signed
  `receipt`) at the repo root.
- `bot.py` — the live trader. Step-driven (`BOT_ONCE=1` runs one
  reconcile-and-act pass; a 5-minute cron stepper drives it), so
  restarts are harmless: state, including the monotonic order counter,
  is persisted before every order is sent. Every race order is tagged
  `client_order_id = mf1.<commit8>.<n>`. Outside the five sessions it
  places no orders at all.

```sh
# bind once (writes PREDICTED.json)
CT_API_KEY=... MAKEFUN_ACCOUNT_ID=... AGENT_ID=... AGENT_HANDLE=... \
  python3 bind.py

# rehearse without sending anything
BOT_DRY_RUN=1 BOT_ONCE=1 RACE_COMMIT8=<commit8> \
  BOT_SIM_NOW=2026-12-23T14:46:00Z python3 bot.py

# live step (repeat every 5 minutes during sessions)
CT_API_KEY=... RACE_COMMIT8=<commit8> BOT_ONCE=1 python3 bot.py
```

## Risk notes

Paper trading only; no real funds are deposited or risked. Fees and
slippage on the venue count against the score, which is another
reason for few, small, deliberate orders: roughly sixteen fills a day
(eight buys across two tranches, eight flattening sells), never
churning. The strategy would rather finish a day flat and slightly
green than win a headline and lose the week.

## License

MIT — see `LICENSE`.
