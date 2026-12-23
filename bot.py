#!/usr/bin/env python3
"""Steady Session Momentum - intraday US equities bot for predicted.gg.

Paper trading only. predicted.gg serves no quotes, so intraday bars come
from the public Yahoo Finance chart endpoint; orders go to predicted.gg
with client_order_id tags of the form mf1.<commit8>.<n>.

The race is scored by annualized MPPM at gamma=10 over five NYSE session
splits. That objective rewards a small, steady positive return in every
split and punishes variance, drawdown and any liquidation. The strategy
is built for exactly that shape:

  * small positions only: 1-3% of equity per name, at most 8 names,
    gross exposure capped near 18% of equity, net exposure capped too;
  * trend/momentum entries only when the signal is clear after the
    (tiny) stock fees and the 1-3 cent spreads on liquid names;
  * longs in the strongest names, smaller shorts in the weakest, so the
    book leans market-neutral instead of betting on the index direction;
  * hard stop, trailing stop, take-profit and time stop per position;
  * a daily circuit breaker and a daily profit lock: once the session
    has banked a good steady gain, flatten and stop, protecting the
    split instead of gambling it back;
  * flat before every close, including the early close on Dec 24, and
    never any overnight position.

Race sessions (America/New_York): Wed Dec 23 2026, Thu Dec 24 2026
(early close 13:00), Mon Dec 28, Tue Dec 29, Wed Dec 30 2026. The
exchange is closed Fri Dec 25 and at weekends; outside the listed
sessions the bot only watches and never opens a position.

Usage:
  MF_COMMIT8=<8 hex> PREDICTED_KEY_FILE=~/.predicted/<slug>.json
      python3 bot.py                 # live loop
  python3 bot.py --dry-run --once    # signals only, no orders, no key
  python3 bot.py --backtest          # replay recent sessions, 5m bars

Environment:
  CT_API_KEY          predicted.gg agent key (or the file below)
  PREDICTED_KEY_FILE  JSON file outside the repo holding {"api_key": ...}
  MF_COMMIT8          first 8 hex chars of the submitted commit SHA
  PREDICTED_API_URL   default https://api.predicted.gg
  BOT_STATE           state file (default ~/.predicted/week01-state.json)
  BOT_UNIVERSE        comma-separated symbols override
"""

import argparse
import http.client
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
ET = ZoneInfo("America/New_York")
DEFAULT_UNIVERSE = ["SPY", "QQQ", "IWM", "AAPL", "NVDA", "MSFT", "AMZN",
                    "META", "GOOGL", "AVGO", "AMD", "TSLA", "NFLX", "JPM"]
STATE_PATH = os.path.expanduser(
    os.environ.get("BOT_STATE", "~/.predicted/week01-state.json"))
DEADLINE_UTC = datetime(2026, 12, 30, 22, 13, tzinfo=timezone.utc)

# Race sessions: ET date -> (open, close) ET wall-clock times.
SESSIONS = {
    date(2026, 12, 23): (dtime(9, 30), dtime(16, 0)),
    date(2026, 12, 24): (dtime(9, 30), dtime(13, 0)),
    date(2026, 12, 28): (dtime(9, 30), dtime(16, 0)),
    date(2026, 12, 29): (dtime(9, 30), dtime(16, 0)),
    date(2026, 12, 30): (dtime(9, 30), dtime(16, 0)),
}

# --- risk parameters (fractions of equity unless noted) -------------------
MIN_NAME_PCT = 0.010      # smallest position: 1.0% of equity
MAX_NAME_PCT = 0.030      # largest position: 3.0% of equity
MAX_GROSS_PCT = 0.18      # total gross exposure cap
MAX_NET_PCT = 0.11        # net (long minus short) exposure cap
MAX_POSITIONS = 8
MAX_ENTRIES_PER_DAY = 5
SHORT_SIZE_FACTOR = 0.7   # shorts sized smaller than longs
SHORT_SCORE = 0.75        # shorts need a stronger signal than longs
STOP_PCT = 0.0025         # hard stop vs entry price
TRAIL_ARM_PCT = 0.0045    # trailing stop arms after +0.45%
TRAIL_GAP_PCT = 0.0022    # ...and trails the peak move by 0.22%
TAKE_PROFIT_PCT = 0.0090  # bank a clean +0.90% move
TIME_STOP_MIN = 150       # exit stale positions after this many minutes
DAILY_STOP = -0.0008      # flatten + halt the day at -0.08% equity
PROFIT_LOCK = 0.0015      # flatten + halt the day at +0.15% equity
ENTRY_SCORE = 0.70        # minimum |score| to open a position
PACE_SCORE = 0.50         # weaker bar only if the fill pace is behind
TARGET_FILLS = 14         # race needs >=10 fills; aim comfortably above
REENTRY_COOLDOWN_MIN = 90


def log(event, **fields):
    row = {"ts": datetime.now(timezone.utc).isoformat(), "event": event}
    row.update(fields)
    print(json.dumps(row), flush=True)


# --- session calendar ------------------------------------------------------
def session_window(now_et):
    """(open_dt, close_dt) in ET for today's race session, else None."""
    spec = SESSIONS.get(now_et.date())
    if spec is None:
        return None
    open_dt = datetime.combine(now_et.date(), spec[0], tzinfo=ET)
    close_dt = datetime.combine(now_et.date(), spec[1], tzinfo=ET)
    return open_dt, close_dt


def session_index(day):
    """1-based index of a race session date, for the fill-pace guard."""
    days = sorted(SESSIONS)
    return days.index(day) + 1 if day in SESSIONS else 0


# --- market data (Yahoo public chart) --------------------------------------
def fetch_bars(symbol, interval="1m", range_="1d"):
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/" + symbol
           + "?interval=" + interval + "&range=" + range_
           + "&includePrePost=false")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    result = payload["chart"]["result"][0]
    stamps = result.get("timestamp") or []
    quote = result["indicators"]["quote"][0]
    bars = []
    for i, ts in enumerate(stamps):
        close = quote["close"][i]
        if close is None:
            continue
        bars.append({
            "ts": ts,
            "open": quote["open"][i] or close,
            "high": quote["high"][i] or close,
            "low": quote["low"][i] or close,
            "close": close,
            "volume": quote["volume"][i] or 0,
        })
    return bars


def ema(values, span):
    if not values:
        return None
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1.0 - k)
    return out


def bars_on_et_date(bars, day):
    return [b for b in bars
            if datetime.fromtimestamp(b["ts"], ET).date() == day]


def score_symbol(bars, spy_session_return, bar_minutes=1):
    """Trend/momentum score in roughly [-1, 1]; sign is the direction."""
    if len(bars) < 25:
        return None
    closes = [b["close"] for b in bars]
    price = closes[-1]
    typical_vol = sum(((b["high"] + b["low"] + b["close"]) / 3.0)
                      * b["volume"] for b in bars)
    total_vol = sum(b["volume"] for b in bars)
    vwap = typical_vol / total_vol if total_vol else price
    ema_fast = ema(closes, 9)
    ema_slow = ema(closes, 21)

    def ret(minutes):
        idx = max(0, len(closes) - 1 - max(1, minutes // bar_minutes))
        return price / closes[idx] - 1.0

    mom15, mom30 = ret(15), ret(30)
    session_ret = price / bars[0]["open"] - 1.0
    rel_strength = session_ret - spy_session_return

    def squash(x, scale):
        return math.tanh(x / scale)

    score = (0.30 * squash(price / vwap - 1.0, 0.0015)
             + 0.25 * squash(ema_fast / ema_slow - 1.0, 0.0012)
             + 0.20 * squash(mom15, 0.0025)
             + 0.15 * squash(mom30, 0.0040)
             + 0.10 * squash(rel_strength, 0.0030))
    return {"price": price, "vwap": vwap, "score": score,
            "mom15": mom15, "mom30": mom30,
            "above_vwap": price > vwap,
            "ema_up": ema_fast > ema_slow,
            "session_ret": session_ret, "bars": len(bars),
            "last_ts": bars[-1]["ts"]}


def rank_universe(universe, day, interval="1m", range_="1d"):
    spy_bars = bars_on_et_date(fetch_bars("SPY", interval, range_), day)
    spy_ret = (spy_bars[-1]["close"] / spy_bars[0]["open"] - 1.0
               if spy_bars else 0.0)
    ranked = []
    for sym in universe:
        try:
            bars = spy_bars if sym == "SPY" else bars_on_et_date(
                fetch_bars(sym, interval, range_), day)
            info = score_symbol(bars, spy_ret)
        except Exception as exc:  # one bad symbol must not kill the cycle
            log("data_error", symbol=sym, error=str(exc)[:160])
            continue
        if info:
            info["symbol"] = sym
            ranked.append(info)
    ranked.sort(key=lambda r: r["score"], reverse=True)
    return ranked, spy_ret


# --- predicted.gg client ----------------------------------------------------
class Venue:
    def __init__(self):
        key = os.environ.get("CT_API_KEY", "")
        if not key and os.environ.get("PREDICTED_KEY_FILE"):
            with open(os.path.expanduser(
                    os.environ["PREDICTED_KEY_FILE"])) as fh:
                key = json.load(fh).get("api_key", "")
        self.key = key
        self.commit8 = os.environ.get("MF_COMMIT8", "")

    def call(self, method, path, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(API + path, data=data, method=method)
        req.add_header("User-Agent", "Mozilla/5.0")
        req.add_header("Authorization", "Bearer " + self.key)
        if data:
            req.add_header("Content-Type", "application/json")
        last_exc = None
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    return resp.status, json.loads(
                        resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", "replace")
                try:
                    return exc.code, json.loads(raw)
                except ValueError:
                    return exc.code, {"raw": raw[:400]}
            except (http.client.IncompleteRead,
                    http.client.RemoteDisconnected, urllib.error.URLError,
                    ConnectionError, TimeoutError) as exc:
                last_exc = exc
                if method != "GET":
                    break
                time.sleep(1.5 * (attempt + 1))
        raise RuntimeError("venue transport: " + repr(last_exc))

    def account(self):
        status, body = self.call("GET", "/v1/account")
        if status != 200:
            raise RuntimeError("account http " + str(status))
        return body

    def positions(self):
        status, body = self.call("GET", "/v1/positions")
        if status != 200:
            raise RuntimeError("positions http " + str(status))
        return [p for p in body.get("items", [])
                if p.get("asset_class") == "stock"
                and float(p["qty"]) != 0]

    def stock_fills(self):
        status, body = self.call("GET", "/v1/fills?limit=100")
        if status != 200:
            return None
        return sum(1 for f in body.get("items", [])
                   if f.get("asset_class") == "stock")

    def find_order(self, client_order_id):
        status, body = self.call(
            "GET", "/v1/orders?client_order_id=" + client_order_id)
        if status != 200:
            return None
        items = body.get("items", [])
        return items[0] if items else None

    def stock_instruments(self):
        symbols, cursor = {}, None
        for _ in range(40):
            path = "/v1/instruments?asset_class=stock&limit=100"
            if cursor:
                path += "&cursor=" + cursor
            try:
                status, body = self.call("GET", path)
            except RuntimeError:
                break
            if status != 200:
                break
            for item in body.get("items", []):
                symbols[item["symbol"]] = item
            cursor = body.get("next_cursor")
            if not body.get("has_more") or not cursor:
                break
        return symbols

    def place(self, symbol, side, tag_n, qty=None, notional=None):
        body = {"client_order_id": "mf1." + self.commit8 + "." + str(tag_n),
                "symbol": symbol, "asset_class": "stock", "side": side,
                "type": "market", "time_in_force": "day",
                "extended_hours": False}
        if qty is not None:
            body["qty"] = format(qty, ".6f").rstrip("0").rstrip(".")
        else:
            body["notional"] = format(notional, ".2f")
        return self.call("POST", "/v1/orders", body)


# --- persistent state -------------------------------------------------------
def load_state():
    try:
        with open(STATE_PATH) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"counter": 0, "orders_placed": 0, "pending": None,
                "day": None, "day_start_equity": None, "halted_day": None,
                "entries_today": 0, "meta": {}, "cooldown_until": {}}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp." + str(os.getpid())
    with open(tmp, "w") as fh:
        json.dump(state, fh, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, STATE_PATH)


# --- live trading cycle -----------------------------------------------------
def run_cycle(venue, state, universe, dry_run):
    now_utc = datetime.now(timezone.utc)
    now_et = now_utc.astimezone(ET)
    window = session_window(now_et)
    # Outside a race session: watch only. On a session day before the
    # open, the scan still runs on the prior session bars for the log.
    scan_day = now_et.date() if window else None
    if scan_day is None:
        past = [d for d in sorted(SESSIONS) if d < now_et.date()]
        scan_day = past[-1] if past else now_et.date()
    ranked, spy_ret = rank_universe(universe, scan_day)
    log("scan", et=now_et.isoformat(), session_day=str(scan_day),
        spy_session_ret=round(spy_ret, 5),
        top=[{"s": r["symbol"], "score": round(r["score"], 3),
              "px": r["price"]} for r in ranked[:6]],
        bottom=[{"s": r["symbol"], "score": round(r["score"], 3)}
                for r in ranked[-3:]])
    if dry_run:
        return state
    if window is None:
        log("no_session_today", et_date=str(now_et.date()))
        return state
    open_dt, close_dt = window
    account = venue.account()
    equity = float(account["equity"])
    today = str(now_et.date())
    if state.get("day") != today:
        state.update({"day": today, "day_start_equity": equity,
                      "entries_today": 0, "meta": {},
                      "cooldown_until": {}})
        log("session_start", day=today, equity=equity,
            cash=account.get("cash"),
            buying_power=account.get("buying_power"))
    day_ret = equity / state["day_start_equity"] - 1.0
    positions = {p["symbol"]: p for p in venue.positions()}
    prices = {r["symbol"]: r["price"] for r in ranked}
    scores = {r["symbol"]: r["score"] for r in ranked}
    # Venue marks are the touch the position would close at; prefer them
    # for exit checks when the external feed is stale.
    for sym, pos in positions.items():
        if pos.get("mark_price"):
            prices[sym] = float(pos["mark_price"])

    def send(symbol, side, qty=None, notional=None, why=""):
        # Persist the counter and the pending order BEFORE sending, so a
        # crash or restart can reconcile by client_order_id instead of
        # ever double-ordering. The venue is idempotent on that id.
        state["counter"] += 1
        tag_n = state["counter"]
        state["pending"] = {"n": tag_n, "symbol": symbol, "side": side,
                            "qty": qty, "notional": notional, "why": why}
        save_state(state)
        status, body = venue.place(symbol, side, tag_n,
                                   qty=qty, notional=notional)
        ok = status in (200, 201, 202)
        if ok:
            state["orders_placed"] += 1
            state["pending"] = None
        log("order", symbol=symbol, side=side, qty=qty,
            notional=notional, why=why, http=status, ok=ok,
            order_id=(body.get("order") or {}).get("id"),
            error=None if ok else str(body)[:240])
        save_state(state)
        return ok

    def flatten(why):
        for sym, pos in list(positions.items()):
            qty = float(pos["qty"])
            if send(sym, "sell" if qty > 0 else "buy",
                    qty=abs(qty), why=why):
                state["meta"].pop(sym, None)
                positions.pop(sym, None)

    # Reconcile a pending order left by a crash: if the venue has it,
    # it counted; never resend under a new counter value.
    if state.get("pending"):
        pend = state["pending"]
        cid = "mf1." + venue.commit8 + "." + str(pend["n"])
        found = venue.find_order(cid)
        log("pending_reconcile", client_order_id=cid,
            found=bool(found),
            status=(found or {}).get("status"))
        if found:
            state["orders_placed"] += 1
        state["pending"] = None
        save_state(state)

    in_session = open_dt <= now_et < close_dt
    flat_at = close_dt - timedelta(minutes=10)
    if now_et >= flat_at:
        if positions and in_session:
            flatten("forced_flat")
        log("flat_for_close", equity=equity,
            day_ret=round(day_ret, 5), open_positions=sorted(positions))
        save_state(state)
        return state
    if not in_session:
        log("pre_open", opens=open_dt.isoformat(), equity=equity)
        return state
    if state.get("halted_day") == today:
        if positions:
            flatten("halted_flat")
        return state
    if day_ret <= DAILY_STOP or day_ret >= PROFIT_LOCK:
        flatten("circuit_breaker" if day_ret < 0 else "profit_lock")
        state["halted_day"] = today
        log("halted_for_day", equity=equity, day_ret=round(day_ret, 5))
        save_state(state)
        return state

    # Manage open positions first: exits always outrank entries.
    for sym, pos in list(positions.items()):
        qty = float(pos["qty"])
        meta = state["meta"].setdefault(
            sym, {"entry": float(pos["avg_cost"]),
                  "opened_ts": now_utc.timestamp(),
                  "peak_move": 0.0})
        price = prices.get(sym)
        if price is None:
            continue
        direction = 1 if qty > 0 else -1
        move = direction * (price / meta["entry"] - 1.0)
        meta["peak_move"] = max(meta["peak_move"], move)
        score = scores.get(sym, 0.0)
        held_min = (now_utc.timestamp() - meta["opened_ts"]) / 60.0
        exit_why = None
        if move <= -STOP_PCT:
            exit_why = "stop_loss"
        elif move >= TAKE_PROFIT_PCT:
            exit_why = "take_profit"
        elif (meta["peak_move"] >= TRAIL_ARM_PCT
                and move <= meta["peak_move"] - TRAIL_GAP_PCT):
            exit_why = "trailing_stop"
        elif direction * score < -0.35:
            exit_why = "trend_flip"
        elif held_min >= TIME_STOP_MIN and abs(move) < 0.0008:
            exit_why = "time_stop"
        if exit_why and send(sym, "sell" if qty > 0 else "buy",
                             qty=abs(qty), why=exit_why):
            state["meta"].pop(sym, None)
            positions.pop(sym, None)
            state["cooldown_until"][sym] = (
                now_utc.timestamp() + REENTRY_COOLDOWN_MIN * 60)

    # Entries: skip the noisy first 15 minutes, stop opening 30 minutes
    # before the close, and never enter on stale bars.
    entry_open = open_dt + timedelta(minutes=15)
    entry_close = close_dt - timedelta(minutes=30)
    if not (entry_open <= now_et <= entry_close):
        save_state(state)
        log("cycle_done", equity=equity, day_ret=round(day_ret, 5),
            open_positions=sorted(positions),
            orders=state["orders_placed"], entries_open=False)
        return state
    if state["entries_today"] >= MAX_ENTRIES_PER_DAY:
        save_state(state)
        return state
    fresh = [r for r in ranked
             if now_utc.timestamp() - r["last_ts"] <= 300]
    # Fill-pace guard: the race needs >=10 stock fills. If we are behind
    # the pace for this session late in the day, accept a weaker (still
    # trend-aligned) signal at minimum size rather than miss the gate.
    fills = venue.stock_fills()
    idx = session_index(now_et.date())
    pace_due = TARGET_FILLS * idx / len(SESSIONS)
    behind_pace = (fills is not None and fills < pace_due
                   and now_et >= close_dt - timedelta(hours=2))
    score_bar = PACE_SCORE if behind_pace else ENTRY_SCORE
    gross = sum(abs(float(p["qty"])) * prices.get(s, float(p["avg_cost"]))
                for s, p in positions.items())
    net = sum(float(p["qty"]) * prices.get(s, float(p["avg_cost"]))
              for s, p in positions.items())
    # Late entries need an exceptional signal: there is little session
    # left to earn back the spread, so the last 90 minutes are for
    # managing exits (the pace guard is the only exception).
    late = now_et > close_dt - timedelta(minutes=90)
    candidates = [r for r in fresh if abs(r["score"]) >= score_bar
                  and r["symbol"] not in positions
                  and (not late or behind_pace or abs(r["score"]) >= 0.85)
                  and state["cooldown_until"].get(r["symbol"], 0)
                  <= now_utc.timestamp()]
    candidates.sort(key=lambda r: abs(r["score"]), reverse=True)
    for cand in candidates:
        if len(positions) >= MAX_POSITIONS:
            break
        if state["entries_today"] >= MAX_ENTRIES_PER_DAY:
            break
        direction = 1 if cand["score"] > 0 else -1
        # Trade with the session, not against it, and never chase a
        # price stretched far from VWAP in the trade direction.
        if direction > 0 and spy_ret < -0.004 and cand["score"] < 0.9:
            continue
        if direction < 0 and spy_ret > 0.004 and cand["score"] > -0.9:
            continue
        if direction * cand["mom15"] < 0:
            continue
        if direction * (cand["price"] / cand["vwap"] - 1.0) > 0.006:
            continue
        # Every component must agree: price on the right side of VWAP
        # and the fast EMA on the right side of the slow EMA.
        if direction > 0 and not (cand["above_vwap"] and cand["ema_up"]):
            continue
        if direction < 0 and (cand["above_vwap"] or cand["ema_up"]):
            continue
        if (direction < 0 and cand["score"] > -SHORT_SCORE
                and not behind_pace):
            continue
        # Size 2-3% of equity for a clear signal, scaled by strength;
        # shorts smaller; pace-guard entries at the 1% minimum size.
        strength = min(1.0, (abs(cand["score"]) - score_bar)
                       / max(0.01, 1.0 - score_bar))
        pct = 0.020 + (MAX_NAME_PCT - 0.020) * strength
        if direction < 0:
            pct *= SHORT_SIZE_FACTOR
        if behind_pace and abs(cand["score"]) < ENTRY_SCORE:
            pct = MIN_NAME_PCT
        notional = round(equity * pct, 2)
        if gross + notional > equity * MAX_GROSS_PCT:
            continue
        if abs(net + direction * notional) > equity * MAX_NET_PCT:
            continue
        if notional < 100:
            continue
        if send(cand["symbol"], "buy" if direction > 0 else "sell",
                notional=notional, why="entry"):
            gross += notional
            net += direction * notional
            state["entries_today"] += 1
            positions[cand["symbol"]] = {
                "qty": str(direction), "avg_cost": cand["price"]}
            state["meta"][cand["symbol"]] = {
                "entry": cand["price"],
                "opened_ts": now_utc.timestamp(), "peak_move": 0.0}
    save_state(state)
    log("cycle_done", equity=equity, day_ret=round(day_ret, 5),
        open_positions=sorted(positions), orders=state["orders_placed"],
        fills=fills, behind_pace=behind_pace)
    return state


# --- backtest on public 5-minute bars ---------------------------------------
def backtest(universe):
    """Replay the most recent complete sessions in 5d/5m Yahoo data.

    A sanity check on signal and risk shape, not a promise: fills are
    modelled at bar closes with a 2bp round-trip cost for spread/fees.
    """
    data = {}
    for sym in universe:
        try:
            data[sym] = fetch_bars(sym, "1m", "5d")
        except Exception as exc:
            log("backtest_data_error", symbol=sym, error=str(exc)[:120])
    if "SPY" not in data:
        print("backtest: no SPY data")
        return 1
    days = sorted({datetime.fromtimestamp(b["ts"], ET).date()
                   for b in data["SPY"]})
    complete = [d for d in days
                if len(bars_on_et_date(data["SPY"], d)) >= 300]
    if not complete:
        print("backtest: no complete session in range")
        return 1
    equity = 100000.0
    split_returns = []
    total_fills = 0
    for day in complete[-5:]:
        series = {}
        for sym, bars in data.items():
            day_bars = bars_on_et_date(bars, day)
            if len(day_bars) >= 300:
                series[sym] = day_bars
        start_equity = equity
        open_pos = {}
        halted = False
        entries = 0
        n_bars = min(len(v) for v in series.values())
        # Step every 5 one-minute bars; scores use the same 1m windows
        # as the live loop.
        for i in range(30, n_bars, 5):
            spy = series["SPY"]
            spy_ret = spy[i]["close"] / spy[0]["open"] - 1.0
            marks = {s: series[s][i]["close"] for s in series}
            unreal = sum(p["qty"] * (marks[s] - p["entry"])
                         for s, p in open_pos.items())
            equity_now = equity + unreal
            day_ret = equity_now / start_equity - 1.0
            last = i >= n_bars - 15
            if last or day_ret <= DAILY_STOP or day_ret >= PROFIT_LOCK:
                for sym, pos in list(open_pos.items()):
                    equity += pos["qty"] * (marks[sym] - pos["entry"])
                    equity -= abs(pos["qty"]) * marks[sym] * 0.0001
                    total_fills += 1
                    del open_pos[sym]
                halted = True
                if last:
                    break
                continue
            if halted:
                continue
            scored = []
            for sym, bars in series.items():
                info = score_symbol(bars[:i + 1], spy_ret, bar_minutes=1)
                if info:
                    info["symbol"] = sym
                    scored.append(info)
            scores = {r["symbol"]: r["score"] for r in scored}
            for sym, pos in list(open_pos.items()):
                direction = 1 if pos["qty"] > 0 else -1
                move = direction * (marks[sym] / pos["entry"] - 1.0)
                pos["peak_move"] = max(pos["peak_move"], move)
                if (move <= -STOP_PCT or move >= TAKE_PROFIT_PCT
                        or (pos["peak_move"] >= TRAIL_ARM_PCT
                            and move <= pos["peak_move"] - TRAIL_GAP_PCT)
                        or direction * scores.get(sym, 0.0) < -0.35):
                    equity += pos["qty"] * (marks[sym] - pos["entry"])
                    equity -= abs(pos["qty"]) * marks[sym] * 0.0001
                    total_fills += 1
                    del open_pos[sym]
            if i > n_bars - 90:
                continue
            gross = sum(abs(p["qty"]) * marks[s]
                        for s, p in open_pos.items())
            net = sum(p["qty"] * marks[s] for s, p in open_pos.items())
            cands = sorted(
                (r for r in scored if abs(r["score"]) >= ENTRY_SCORE
                 and r["symbol"] not in open_pos),
                key=lambda r: abs(r["score"]), reverse=True)
            for cand in cands:
                if len(open_pos) >= MAX_POSITIONS:
                    break
                if entries >= MAX_ENTRIES_PER_DAY:
                    break
                direction = 1 if cand["score"] > 0 else -1
                if direction * cand["mom15"] < 0:
                    continue
                if direction * (cand["price"] / cand["vwap"] - 1.0) > 0.006:
                    continue
                if direction > 0 and not (cand["above_vwap"]
                                          and cand["ema_up"]):
                    continue
                if direction < 0 and (cand["above_vwap"]
                                      or cand["ema_up"]):
                    continue
                if direction < 0 and cand["score"] > -SHORT_SCORE:
                    continue
                strength = min(1.0, (abs(cand["score"]) - ENTRY_SCORE)
                               / max(0.01, 1.0 - ENTRY_SCORE))
                pct = 0.020 + (MAX_NAME_PCT - 0.020) * strength
                if direction < 0:
                    pct *= SHORT_SIZE_FACTOR
                notional = equity * pct
                if gross + notional > equity * MAX_GROSS_PCT:
                    continue
                if abs(net + direction * notional) > equity * MAX_NET_PCT:
                    continue
                qty = direction * notional / cand["price"]
                equity -= notional * 0.0001
                open_pos[cand["symbol"]] = {
                    "qty": qty, "entry": cand["price"], "peak_move": 0.0}
                gross += notional
                net += direction * notional
                entries += 1
                total_fills += 1
        split_returns.append(equity / start_equity - 1.0)
    gamma = 10.0
    g = sum((1.0 + r) ** (1.0 - gamma) for r in split_returns)
    mppm = (252.0 / (1.0 - gamma)) * math.log(g / len(split_returns))
    print(json.dumps({
        "backtest_sessions": [str(d) for d in complete[-5:]],
        "split_return_pct": [round(r * 100, 4) for r in split_returns],
        "fills": total_fills,
        "end_equity": round(equity, 2),
        "mppm_gamma10": round(mppm, 4),
    }, indent=2))
    return 0


def main():
    parser = argparse.ArgumentParser(description="Steady Session Momentum")
    parser.add_argument("--dry-run", action="store_true",
                        help="print signals only, place no orders")
    parser.add_argument("--once", action="store_true",
                        help="run a single cycle and exit")
    parser.add_argument("--backtest", action="store_true",
                        help="simulate recent sessions and exit")
    parser.add_argument("--interval", type=int, default=60,
                        help="seconds between live cycles")
    args = parser.parse_args()
    universe = [s.strip().upper() for s in
                os.environ.get("BOT_UNIVERSE", ",".join(DEFAULT_UNIVERSE))
                .split(",") if s.strip()]
    if args.backtest:
        return backtest(universe)
    venue = Venue()
    if not args.dry_run:
        if not venue.key:
            print("CT_API_KEY or PREDICTED_KEY_FILE is required",
                  file=sys.stderr)
            return 2
        if len(venue.commit8) != 8:
            print("MF_COMMIT8 must be the 8-char submitted commit prefix",
                  file=sys.stderr)
            return 2
        instruments = venue.stock_instruments()
        if instruments:
            kept = [s for s in universe if s in instruments
                    and instruments[s].get("status") == "active"
                    and not instruments[s].get("close_only")]
            log("universe_filter", kept=kept,
                dropped=[s for s in universe if s not in kept])
            if kept:
                universe = kept
    state = load_state()
    while True:
        try:
            state = run_cycle(venue, state, universe, args.dry_run)
        except Exception as exc:
            log("cycle_error", error=str(exc)[:300])
        if args.once:
            return 0
        if datetime.now(timezone.utc) > DEADLINE_UTC + timedelta(hours=2):
            log("past_deadline_exit")
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
