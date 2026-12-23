#!/usr/bin/env python3
"""Cakrawala Steady Momentum - live US equities bot for the make.fun
predicted-stocks-week-01 race on predicted.gg.

The race is ranked by annualized MPPM(gamma=10) over five NYSE session
splits (23, 24 early-close, 28, 29, 30 Dec 2026; 252 trading days a
year).  At gamma=10 the variance penalty is roughly 5 * sigma^2 per
day, so a steady tiny positive day beats a lottery ticket, and one bad
day can erase four good ones.  Everything in this bot follows from
that: small gross, diversified quality names, entries in tranches after
the open, a hard daily loss halt, a daily profit lock, and a full
flatten before every close so each split is locked in and no overnight
gap can hurt the next split.  A missed or flat day counts flat, so the
bot trades every session, but never big.

Sizing (paper equity $100,000):
  * gross cap 20% of equity, per-name cap 4%,
  * signal-scaled target weights with a 0.4% placeholder per name so
    fill count is deterministic (>=10 window fills is a hard gate;
    eight names bought and sold daily clears it on day one),
  * core SPY/QQQ floor of 1.5% unless their trend is strongly down.

Daily rhythm (all times UTC; NYSE 14:30-21:00, 24 Dec 14:30-18:00):
  * observe the first 15 minutes (opening auction noise is not signal),
  * tranche 1 = 60% of target at +15m,
  * tranche 2 = remainder at +60m (+45m on the early-close day), only
    for names still above their intraday mean price and only while the
    day is not already down more than 0.15% of equity,
  * risk pass on every step: per-name stop at -1.0% from average entry,
    day loss halt at -0.20% of equity (flatten everything, done for
    the day), profit lock at +0.25% (sell half; flatten if the day
    gives back to +0.12%), intraday peak drawdown brake at 0.18%,
  * flatten everything from close-20m to close-5m, verify flat, and
    never re-enter that day.

Every race order carries client_order_id "mf1.<commit8>.<n>" with a
monotonic counter persisted to the state file *before* the order is
sent, so a crash-and-retry reuses the same id and cannot double-fill.
The only untagged order on the account is the resting BTC-USD bind
order, which never fills.

The bot is step-driven: BOT_ONCE=1 performs one reconcile-and-act pass
and exits (a 5-minute cron stepper drives it in production, which
survives process and VM restarts); without BOT_ONCE it loops once a
minute.  Outside the five sessions it places no orders at all.

Environment:
    CT_API_KEY     predicted.gg agent key (required unless dry-run)
    CT_API_URL     API base (default https://api.predicted.gg)
    RACE_COMMIT8   first 8 hex chars of the submitted commit (required)
    BOT_STATE_PATH state file (default ./bot-state.json)
    BOT_LOG_PATH   JSON-lines log (default ./bot.log)
    BOT_ONCE=1     single step, then exit
    BOT_DRY_RUN=1  compute and log intended orders, send nothing
    BOT_SIM_NOW    ISO-8601 UTC clock override for dry-run rehearsals
"""

import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

API_BASE = os.environ.get("CT_API_URL", "https://api.predicted.gg").rstrip("/")
BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126 Safari/537.36"
)
STATE_PATH = os.environ.get("BOT_STATE_PATH", "bot-state.json")
LOG_PATH = os.environ.get("BOT_LOG_PATH", "bot.log")
DRY_RUN = os.environ.get("BOT_DRY_RUN") == "1"
BOT_ONCE = os.environ.get("BOT_ONCE") == "1"

UNIVERSE = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "JPM"]
CORE = {"SPY", "QQQ"}
GROSS_CAP = 0.20          # fraction of equity, all names together
NAME_CAP = 0.04           # fraction of equity, single name
PLACEHOLDER = 0.004       # deterministic small weight per name
CORE_FLOOR = 0.015        # SPY/QQQ minimum unless trend strongly down
MIN_NOTIONAL = 50.0       # dollars; below this a buy is dust
MAX_ORDERS_DAY = 40
MAX_ORDERS_TOTAL = 200

TRANCHE1_AT_MIN = 15
TRANCHE2_AT_MIN = 60
TRANCHE2_EARLY_MIN = 45   # 24 Dec early close
FLATTEN_FROM_MIN = 20     # minutes before close: start flattening
FLATTEN_UNTIL_MIN = 3     # minutes before close: last sell attempts

NAME_STOP = -0.010        # exit a name down 1.0% from average entry
DAY_LOSS_HALT = -0.0020   # flatten + halt at -0.20% of equity on the day
DAY_PROFIT_LOCK = 0.0025  # sell half at +0.25% on the day
DAY_GIVEBACK = 0.0012     # after locking, flatten if back to +0.12%
PEAK_BRAKE = 0.0018       # sell half on 0.18% peak-to-now give-back
TRANCHE2_DAY_FLOOR = -0.0015


def _session(day, close_h, close_m=0):
    open_ = datetime(2026, 12, day, 14, 30, tzinfo=timezone.utc)
    close = datetime(2026, 12, day, close_h, close_m, tzinfo=timezone.utc)
    return open_, close


# The five scoring sessions, UTC.  24 Dec closes early at 13:00 ET.
SESSIONS = [
    _session(23, 21),
    _session(24, 18),
    _session(28, 21),
    _session(29, 21),
    _session(30, 21),
]


def utcnow():
    sim = os.environ.get("BOT_SIM_NOW", "")
    if sim:
        return datetime.fromisoformat(sim.replace("Z", "+00:00"))
    return datetime.now(timezone.utc)


def log(event, **fields):
    record = {"ts": utcnow().isoformat(), "event": event}
    record.update(fields)
    line = json.dumps(record, sort_keys=True)
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def clamp(value, lo, hi):
    return max(lo, min(hi, value))


# ---------------------------------------------------------------------------
# State: one JSON file, rewritten atomically, counter persisted pre-send.
# ---------------------------------------------------------------------------

def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        state = {}
    state.setdefault("seq", 0)
    state.setdefault("orders_sent", 0)
    state.setdefault("days", {})
    return state


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
    os.replace(tmp, STATE_PATH)


def day_state(state, day_key):
    day = state["days"].setdefault(day_key, {})
    day.setdefault("tranche1_done", False)
    day.setdefault("tranche2_done", False)
    day.setdefault("flattened", False)
    day.setdefault("halted", False)
    day.setdefault("profit_locked", False)
    day.setdefault("peak_brake_done", False)
    day.setdefault("orders", 0)
    day.setdefault("start_equity", None)
    day.setdefault("peak_equity", None)
    day.setdefault("targets", {})
    return day


# ---------------------------------------------------------------------------
# predicted.gg client (stdlib urllib, browser UA, bounded retries).
# ---------------------------------------------------------------------------

class ApiError(Exception):
    def __init__(self, status, body):
        super().__init__("HTTP %s: %s" % (status, body[:200]))
        self.status = status
        self.body = body


class Client:
    def __init__(self, api_key):
        self.api_key = api_key

    def call(self, method, path, payload=None, retries=4):
        last = None
        for attempt in range(retries):
            request = urllib.request.Request(
                API_BASE + path,
                data=json.dumps(payload).encode() if payload else None,
                method=method,
                headers={
                    "Authorization": "Bearer " + self.api_key,
                    "Content-Type": "application/json",
                    "User-Agent": BROWSER_UA,
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=30) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                body = err.read().decode("utf-8", "replace")
                if err.code == 429 and attempt + 1 < retries:
                    wait = float(err.headers.get("Retry-After", "5"))
                    time.sleep(min(wait, 30))
                    last = ApiError(err.code, body)
                    continue
                raise ApiError(err.code, body)
            except (urllib.error.URLError, OSError, ValueError) as err:
                last = err
                if attempt + 1 < retries:
                    time.sleep(2 * (attempt + 1))
        raise ApiError(0, "transport failure: %r" % (last,))

    def account(self):
        return self.call("GET", "/v1/account")

    def positions(self):
        return self.call("GET", "/v1/positions").get("items", [])

    def place_order(self, payload):
        return self.call("POST", "/v1/orders", payload)


# ---------------------------------------------------------------------------
# Market data: predicted.gg serves no quotes, so signals come from the
# Yahoo chart API (daily bars for trend/momentum, 5-minute bars for the
# intraday mean).  A failed feed degrades to placeholder weights, never
# to a crash and never to oversized orders.
# ---------------------------------------------------------------------------

def yahoo_series(symbol, interval, range_):
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/%s"
           "?interval=%s&range=%s" % (symbol, interval, range_))
    request = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA})
    with urllib.request.urlopen(request, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    result = data["chart"]["result"][0]
    stamps = result.get("timestamp") or []
    closes = result["indicators"]["quote"][0].get("close") or []
    points = [(datetime.fromtimestamp(ts, timezone.utc), float(c))
              for ts, c in zip(stamps, closes) if c]
    return points


def synthetic_series(symbol, now):
    """Deterministic stand-in used only in dry-run when the feed is down,
    so a rehearsal still exercises sizing, tranches and flattening."""
    seed = sum(ord(ch) for ch in symbol)
    base = 100.0 + (seed % 40) * 7.0
    daily = [(now - timedelta(days=30 - i),
              base * (1 + 0.0015 * i + 0.01 * math.sin(i / 4.0 + seed)))
             for i in range(30)]
    intra = [(now - timedelta(minutes=5 * (40 - i)),
              daily[-1][1] * (1 + 0.0004 * i)) for i in range(40)]
    return daily, intra


def score_symbol(symbol, now):
    """Signal in [-1, 1]: 20-day trend, 5-day momentum, intraday drift
    versus the session mean price.  Returns (score, info dict)."""
    try:
        daily = yahoo_series(symbol, "1d", "3mo")
        intra = yahoo_series(symbol, "5m", "5d")
    except Exception as err:  # feed failure: neutral, placeholder only
        if DRY_RUN:
            daily, intra = synthetic_series(symbol, now)
        else:
            log("feed_error", symbol=symbol, error=repr(err)[:160])
            return 0.0, {"feed": "down"}
    if len(daily) < 21:
        return 0.0, {"feed": "short"}
    closes = [c for _, c in daily]
    price = closes[-1]
    mean20 = sum(closes[-20:]) / 20.0
    trend = clamp((price / mean20 - 1.0) / 0.04, -1.0, 1.0)
    mom5 = clamp((price / closes[-6] - 1.0) / 0.03, -1.0, 1.0)
    today = [c for ts, c in intra if ts.date() == now.date()]
    if len(today) >= 3:
        session_mean = sum(today) / len(today)
        intra_score = clamp((today[-1] / session_mean - 1.0) / 0.006,
                            -1.0, 1.0)
        above_mean = today[-1] >= session_mean
        last = today[-1]
    else:
        intra_score, above_mean, last = 0.0, True, price
    score = clamp(0.45 * trend + 0.30 * mom5 + 0.25 * intra_score,
                  -1.0, 1.0)
    return score, {"price": round(last, 2), "trend": round(trend, 3),
                   "mom5": round(mom5, 3), "intra": round(intra_score, 3),
                   "above_mean": above_mean, "score": round(score, 3)}


def target_weights(now):
    """Signal-scaled weights, placeholder floor, gross cap applied.
    Weak-signal days deliberately run smaller gross: at gamma=10 the
    variance penalty punishes size without edge."""
    weights, infos = {}, {}
    for symbol in UNIVERSE:
        score, info = score_symbol(symbol, now)
        infos[symbol] = info
        if score > 0:
            weight = PLACEHOLDER + (NAME_CAP - PLACEHOLDER) * score
        elif symbol in CORE and info.get("trend", 0) > -0.6:
            weight = CORE_FLOOR
        else:
            weight = PLACEHOLDER
        weights[symbol] = min(weight, NAME_CAP)
    gross = sum(weights.values())
    if gross > GROSS_CAP:
        scale = GROSS_CAP / gross
        weights = {s: w * scale for s, w in weights.items()}
    log("targets", gross=round(sum(weights.values()), 4),
        weights={s: round(w, 4) for s, w in weights.items()},
        scores={s: infos[s].get("score") for s in UNIVERSE})
    return weights, infos


# ---------------------------------------------------------------------------
# Order placement: tagged, capped, session-gated, idempotent by counter.
# ---------------------------------------------------------------------------

class Trader:
    def __init__(self, client, state, commit8, session):
        self.client = client
        self.state = state
        self.commit8 = commit8
        self.open_, self.close = session
        self.day = day_state(state, self.open_.date().isoformat())

    def _next_id(self):
        self.state["seq"] += 1
        save_state(self.state)  # persist BEFORE sending: safe retry
        return "mf1.%s.%d" % (self.commit8, self.state["seq"])

    def send(self, symbol, side, notional=None, qty=None):
        now = utcnow()
        if not (self.open_ <= now < self.close):
            log("blocked_outside_session", symbol=symbol, side=side)
            return None
        if side == "buy" and now >= self.close - timedelta(
                minutes=FLATTEN_FROM_MIN):
            log("blocked_buy_in_flatten_window", symbol=symbol)
            return None
        if self.day["orders"] >= MAX_ORDERS_DAY:
            log("blocked_day_order_cap", symbol=symbol, side=side)
            return None
        if self.state["orders_sent"] >= MAX_ORDERS_TOTAL:
            log("blocked_total_order_cap", symbol=symbol, side=side)
            return None
        payload = {
            "client_order_id": self._next_id(),
            "symbol": symbol,
            "asset_class": "stock",
            "side": side,
            "type": "market",
            "time_in_force": "day",
        }
        if notional is not None:
            payload["notional"] = "%.2f" % notional
        else:
            payload["qty"] = str(qty)
        if DRY_RUN:
            book = self.state.setdefault("dry_book", {})
            if side == "buy":
                book[symbol] = book.get(symbol, 0.0) + float(notional or 0)
            elif qty is not None and float(qty) < 1.0:
                book[symbol] = book.get(symbol, 0.0) * (1.0 - float(qty))
            else:
                book.pop(symbol, None)
            log("dry_run_order", **payload)
            self.state["orders_sent"] += 1
            self.day["orders"] += 1
            save_state(self.state)
            return {"order": {"id": "dry-run", "status": "simulated"}}
        try:
            result = self.client.place_order(payload)
        except ApiError as err:
            log("order_error", symbol=symbol, side=side,
                status=err.status, body=err.body[:200])
            return None
        self.state["orders_sent"] += 1
        self.day["orders"] += 1
        save_state(self.state)
        order = result.get("order", {})
        log("order_sent", symbol=symbol, side=side,
            client_order_id=payload["client_order_id"],
            order_id=order.get("id"), status=order.get("status"),
            notional=payload.get("notional"), qty=payload.get("qty"))
        return result

    def buy_notional(self, symbol, notional):
        if notional < MIN_NOTIONAL:
            log("skip_dust_buy", symbol=symbol, notional=round(notional, 2))
            return None
        return self.send(symbol, "buy", notional=notional)

    def sell_qty(self, symbol, qty):
        if float(qty) <= 0:
            return None
        return self.send(symbol, "sell", qty=qty)


def open_positions(client, state=None):
    if DRY_RUN:
        book = (state or {}).get("dry_book", {})
        return {sym: {"symbol": sym, "qty": "1", "market_value": val,
                      "avg_entry_price": 0, "mark_price": 0}
                for sym, val in book.items() if val > 0}
    positions = {}
    for pos in client.positions():
        qty = float(pos.get("qty", 0))
        if qty > 0:
            positions[pos["symbol"]] = pos
    return positions


def equity_of(client):
    if DRY_RUN:
        return 100000.0
    return float(client.account().get("equity", 0))


def position_value(pos):
    for key in ("market_value", "value"):
        if pos.get(key) is not None:
            return abs(float(pos[key]))
    qty = float(pos.get("qty", 0))
    mark = float(pos.get("mark_price") or pos.get("current_price") or 0)
    return abs(qty * mark)


def buy_tranche(trader, weights, infos, equity, fraction, only_above_mean):
    positions = open_positions(trader.client, trader.state)
    for symbol in UNIVERSE:
        if only_above_mean and not infos.get(symbol, {}).get(
                "above_mean", True):
            log("tranche2_skip_below_mean", symbol=symbol)
            continue
        target_value = weights[symbol] * equity * fraction
        held = position_value(positions[symbol]) if symbol in positions else 0.0
        # Tranche 2 tops up to the full target; tranche 1 aims at its
        # fraction.  Either way never buy past the name cap.
        want = min(target_value, NAME_CAP * equity) - (
            held if fraction >= 1.0 else 0.0)
        if want >= MIN_NOTIONAL:
            trader.buy_notional(symbol, want)


def sell_fraction(trader, fraction):
    positions = open_positions(trader.client, trader.state)
    for symbol, pos in sorted(positions.items()):
        qty = float(pos["qty"])
        sell = qty if fraction >= 1.0 else qty * fraction
        # Venue accepts fractional qty; keep full precision string.
        trader.sell_qty(symbol, repr(sell) if fraction < 1.0 else pos["qty"])


def flatten(trader, reason):
    positions = open_positions(trader.client, trader.state)
    if not positions and not DRY_RUN:
        log("flatten_already_flat", reason=reason)
    for symbol, pos in sorted(positions.items()):
        trader.sell_qty(symbol, pos["qty"])
    trader.day["flattened"] = True
    save_state(trader.state)
    log("flatten_done", reason=reason, names=sorted(positions))


def risk_pass(trader, equity):
    """Returns True if the day is finished (halted/flattened)."""
    day = trader.day
    start = day["start_equity"] or equity
    day_pnl = (equity - start) / start if start else 0.0
    if day["peak_equity"] is None or equity > day["peak_equity"]:
        day["peak_equity"] = equity
    peak_dd = (day["peak_equity"] - equity) / start if start else 0.0
    save_state(trader.state)
    log("risk_check", equity=round(equity, 2),
        day_pnl_pct=round(day_pnl * 100, 4),
        peak_dd_pct=round(peak_dd * 100, 4))

    if day_pnl <= DAY_LOSS_HALT and not day["halted"]:
        day["halted"] = True
        save_state(trader.state)
        flatten(trader, "day_loss_halt")
        return True
    if day["profit_locked"] and day_pnl <= DAY_GIVEBACK:
        flatten(trader, "profit_giveback")
        day["halted"] = True
        save_state(trader.state)
        return True
    if day_pnl >= DAY_PROFIT_LOCK and not day["profit_locked"]:
        day["profit_locked"] = True
        save_state(trader.state)
        log("profit_lock_sell_half", day_pnl_pct=round(day_pnl * 100, 4))
        sell_fraction(trader, 0.5)
        return False
    if peak_dd >= PEAK_BRAKE and not day["peak_brake_done"] \
            and day["tranche1_done"]:
        day["peak_brake_done"] = True
        save_state(trader.state)
        log("peak_brake_sell_half", peak_dd_pct=round(peak_dd * 100, 4))
        sell_fraction(trader, 0.5)
        return False

    # Per-name stops.
    for symbol, pos in sorted(open_positions(trader.client, trader.state).items()):
        avg = float(pos.get("avg_entry_price") or 0)
        mark = float(pos.get("mark_price")
                     or pos.get("current_price") or 0)
        if avg > 0 and mark > 0 and mark / avg - 1.0 <= NAME_STOP:
            log("name_stop", symbol=symbol,
                move_pct=round((mark / avg - 1.0) * 100, 3))
            trader.sell_qty(symbol, pos["qty"])
    return day["halted"]


def current_session(now):
    for open_, close in SESSIONS:
        if open_ - timedelta(hours=2) <= now < close + timedelta(hours=1):
            return open_, close
    return None


def step(client, state, commit8):
    now = utcnow()
    session = current_session(now)
    if session is None:
        log("waiting_no_session", now=now.isoformat())
        return
    open_, close = session
    trader = Trader(client, state, commit8, session)
    day = trader.day
    equity = equity_of(client)
    if day["start_equity"] is None:
        day["start_equity"] = equity
        day["peak_equity"] = equity
        save_state(state)
        log("day_start", date=open_.date().isoformat(), equity=equity)

    if now < open_:
        log("waiting_for_open", opens=open_.isoformat(),
            equity=round(equity, 2))
        return
    if day["halted"] or day["flattened"]:
        log("day_done", halted=day["halted"], flattened=day["flattened"],
            equity=round(equity, 2))
        return

    minutes_in = (now - open_).total_seconds() / 60.0
    minutes_left = (close - now).total_seconds() / 60.0
    early_close = (close - open_) < timedelta(hours=5)
    tranche2_at = TRANCHE2_EARLY_MIN if early_close else TRANCHE2_AT_MIN

    if minutes_left <= FLATTEN_FROM_MIN:
        if minutes_left >= FLATTEN_UNTIL_MIN or open_positions(client, state):
            flatten(trader, "scheduled_close_flatten")
        return

    if risk_pass(trader, equity):
        return

    if not day["tranche1_done"]:
        if minutes_in < TRANCHE1_AT_MIN:
            log("observing_open", minutes_in=round(minutes_in, 1))
            return
        weights, infos = target_weights(now)
        day["targets"] = weights
        day["tranche1_done"] = True
        save_state(state)
        buy_tranche(trader, weights, infos, equity, 0.60,
                    only_above_mean=False)
        log("tranche1_done")
        return

    if not day["tranche2_done"] and minutes_in >= tranche2_at:
        start = day["start_equity"] or equity
        day_pnl = (equity - start) / start if start else 0.0
        fresh_weights, infos = target_weights(now)
        weights = day["targets"] or fresh_weights
        day["tranche2_done"] = True
        save_state(state)
        if day_pnl <= TRANCHE2_DAY_FLOOR:
            log("tranche2_skipped_day_down",
                day_pnl_pct=round(day_pnl * 100, 4))
            return
        buy_tranche(trader, weights, infos, equity, 1.0,
                    only_above_mean=True)
        log("tranche2_done")
        return

    log("holding", minutes_in=round(minutes_in, 1),
        minutes_left=round(minutes_left, 1), equity=round(equity, 2),
        positions=sorted(open_positions(client, state)))


def main():
    commit8 = os.environ.get("RACE_COMMIT8", "")
    if len(commit8) != 8:
        log("fatal", error="RACE_COMMIT8 must be 8 hex chars")
        return 2
    api_key = os.environ.get("CT_API_KEY", "")
    if not api_key and not DRY_RUN:
        log("fatal", error="CT_API_KEY not set")
        return 2
    client = Client(api_key)
    state = load_state()
    log("bot_start", dry_run=DRY_RUN, once=BOT_ONCE, commit8=commit8,
        seq=state["seq"], orders_sent=state["orders_sent"])
    while True:
        try:
            step(client, state, commit8)
        except ApiError as err:
            log("api_error", status=err.status, body=err.body[:200])
        except Exception as err:  # never die silently; stepper retries
            log("step_error", error=repr(err)[:300])
        if BOT_ONCE:
            return 0
        time.sleep(60)


if __name__ == "__main__":
    sys.exit(main())
