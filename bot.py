"""Arunika Forex Quality — live bot for predicted-forex-week-01.

Runs on the entrant's machine against https://api.predicted.gg
(paper money, real forex prices) across five forex trading days:
28, 29, 30, 31 Dec 2026 and 4 Jan 2027, each ending 17:00 New York
time (22:00 UTC). The market closes from 31 Dec 17:00 New York to
3 Jan 17:00 New York for New Year's Day and the weekend, and pauses
daily 16:55-17:15 New York for rollover. Scoring is annualized
MPPM(gamma=10) over the five daily splits, which punishes variance
hard, so the bot trades one moderate position at a time with a daily
stop and a daily profit lock instead of chasing one large day.

Strategy: hourly momentum rotation over the liquid majors. Kraken
public 15-minute candles give a 1h/4h/8h drift blend per pair; the
bot holds the strongest pair long or short when the blend clears a
threshold and stays flat otherwise. A market order on predicted.gg
fills only up to the size shown near the best price and the rest is
cancelled, so the position is built toward its target notional in
chunks over successive five-minute cycles. Every order is capped at
20% of live equity, below the venue's 25% per-order limit, and the
full position never exceeds about 1.2x equity notional, far from
any liquidation. Every race order carries client_order_id
mf1.<commit8>.<n>; the counter is persisted to the state file
before the order is sent, so a restart can never reuse a tag.
"""

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

API = "https://api.predicted.gg"
KRAKEN = "https://api.kraken.com/0/public"
# pair -> Kraken candle symbol. Venue symbols are <pair>.MASSIVE_FX
# with <pair>.KRAKEN as the fallback suffix if an order is refused
# (both verified live in GET /v1/instruments?asset_class=fx).
PAIRS = {
    "EUR-USD": "EURUSD",
    "GBP-USD": "GBPUSD",
    "AUD-USD": "AUDUSD",
    "USD-CAD": "USDCAD",
    "USD-CHF": "USDCHF",
    "USD-JPY": "USDJPY",
}
ORDER_CAP = 0.20         # of live equity per order; venue cap is 25%
STRONG_TARGET = 1.20     # target notional as a fraction of equity
MODERATE_TARGET = 0.70
INSURANCE_NOTIONAL = 750.0
SIGNAL_MIN = 0.0006      # |drift blend| needed to open (FX scale)
SIGNAL_STRONG = 0.0015
DAY_STOP = -0.0035       # per forex day: flatten, stand down
DAY_LOCK = 0.0030
FILL_TARGET = 16         # tagged fills; gate is 10 window fills
RACE_END = "2027-01-04T22:00:00+00:00"
HOLIDAY_CLOSE = "2026-12-31T22:00:00+00:00"   # flat before this
HOLIDAY_OPEN = "2027-01-03T22:00:00+00:00"
FINAL_FLAT = "2027-01-04T21:30:00+00:00"


def log(message):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print("%s %s" % (stamp, message), flush=True)


def parse_ts(text):
    return datetime.fromisoformat(text)


class Venue:
    """predicted.gg client with retry and a curl fallback for GETs.

    urllib intermittently dies with IncompleteRead against this API
    (seen on /v1/instruments), while curl reads the same payload
    fine, so a failed GET is retried through curl before giving up.
    """

    def __init__(self, api_key):
        self.api_key = api_key

    def _headers(self):
        return {"Authorization": "Bearer " + self.api_key,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "Mozilla/5.0 arunika-forex-bot/1.0"}

    def call(self, method, path, payload=None, tries=4):
        body = None if payload is None else json.dumps(payload).encode()
        last = None
        for attempt in range(tries):
            req = urllib.request.Request(
                API + path, data=body, method=method,
                headers=self._headers())
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    raw = resp.read()
                    return resp.status, json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")[:300]
                last = "HTTP %s %s: %s" % (exc.code, path, detail)
                if exc.code in (400, 403, 404, 409, 422):
                    raise RuntimeError(last)
            except Exception as exc:
                last = "%s %s: %s" % (type(exc).__name__, path, exc)
                if method == "GET":
                    got = self._curl_get(path)
                    if got is not None:
                        return got
            time.sleep(3 * (attempt + 1))
        raise RuntimeError(last or ("call failed: " + path))

    def _curl_get(self, path):
        try:
            out = subprocess.run(
                ["curl", "-s", "--http1.1", "-m", "30",
                 "-H", "Authorization: Bearer " + self.api_key,
                 "-H", "User-Agent: Mozilla/5.0 arunika-forex-bot/1.0",
                 API + path],
                capture_output=True, timeout=40)
            if out.returncode == 0 and out.stdout:
                return 200, json.loads(out.stdout)
        except Exception as exc:
            log("curl fallback %s failed: %s" % (path, exc))
        return None

    def account(self):
        return self.call("GET", "/v1/account")[1]

    def positions(self):
        data = self.call("GET", "/v1/positions")[1]
        return [p for p in data.get("items", [])
                if float(p.get("qty", 0)) != 0]

    def order_by_tag(self, tag):
        data = self.call("GET", "/v1/orders?client_order_id=" + tag)[1]
        items = data.get("items", [])
        return items[0] if items else None

    def orders(self):
        data = self.call("GET", "/v1/orders?limit=500")[1]
        return data.get("items", [])


class State:
    def __init__(self, path):
        self.path = path
        self.data = {"counter": 0, "fx_day": None,
                     "day_start_equity": None, "mode": "main",
                     "target": None, "last_rank_hour": None,
                     "suffix": {}}
        if os.path.exists(path):
            with open(path) as fh:
                self.data.update(json.load(fh))

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.data, fh, indent=1)
        os.replace(tmp, self.path)

    def next_tag(self, commit8):
        self.data["counter"] += 1
        self.save()  # persist before sending: never reuse a tag
        return "mf1.%s.%d" % (commit8, self.data["counter"])


def kraken_closes(pair_symbol, tries=3):
    """Recent 15-minute closes from Kraken public OHLC, oldest first."""
    url = "%s/OHLC?pair=%s&interval=15" % (KRAKEN, pair_symbol)
    for attempt in range(tries):
        try:
            req = urllib.request.Request(
                url, headers={"Accept": "application/json",
                              "User-Agent": "Mozilla/5.0 arunika-forex-bot/1.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.load(resp)
            if data.get("error"):
                raise RuntimeError(str(data["error"])[:200])
            for key, rows in data.get("result", {}).items():
                if key == "last":
                    continue
                closes = [float(r[4]) for r in rows if float(r[4]) > 0]
                if len(closes) >= 33:
                    return closes
            return []
        except Exception as exc:
            log("kraken candles %s failed (try %d): %s"
                % (pair_symbol, attempt + 1, exc))
            time.sleep(5 * (attempt + 1))
    return []


def drift_blend(closes):
    """1h/4h/8h drift blend on 15-minute closes; None if too thin."""
    if len(closes) < 33:
        return None
    last = closes[-1]
    h1 = last / closes[-5] - 1.0
    h4 = last / closes[-17] - 1.0
    h8 = last / closes[-33] - 1.0
    return 0.45 * h1 + 0.35 * h4 + 0.20 * h8


def market_open(now):
    """Forex session check in UTC (17:00 New York = 22:00 UTC)."""
    if parse_ts(HOLIDAY_CLOSE) <= now < parse_ts(HOLIDAY_OPEN):
        return False
    # Daily rollover pause 21:55-22:15 UTC.
    if now.hour == 21 and now.minute >= 55:
        return False
    if now.hour == 22 and now.minute < 15:
        return False
    weekday = now.weekday()  # Monday = 0
    if weekday == 5:                      # Saturday
        return False
    if weekday == 6 and now.hour < 22:    # Sunday before the open
        return False
    if weekday == 4 and now.hour >= 22:   # Friday after the close
        return False
    return True


def fx_day_of(now):
    """Trading-day label: the day ends 22:00 UTC, so shift by 2h."""
    return (now + timedelta(hours=2)).strftime("%Y-%m-%d")


class Bot:
    def __init__(self):
        with open(os.environ["PREDICTED_SECRET_FILE"]) as fh:
            secret = json.load(fh)
        self.handle = secret["handle"]
        self.venue = Venue(secret["api_key"])
        self.commit8 = os.environ["RACE_COMMIT8"]
        self.live = os.environ.get("BOT_LIVE") == "1"
        self.state = State(os.environ["BOT_STATE_FILE"])
        self.prices = {}
        log("start handle=%s commit8=%s live=%s counter=%d fx_day=%s mode=%s"
            % (self.handle, self.commit8, self.live,
               self.state.data["counter"], self.state.data["fx_day"],
               self.state.data["mode"]))

    def equity(self):
        return float(self.venue.account()["equity"])

    def symbol_for(self, pair):
        suffix = self.state.data["suffix"].get(pair, "MASSIVE_FX")
        return "%s.%s" % (pair, suffix)

    def place(self, side, symbol, notional=None, qty=None):
        if notional is not None:
            cap = ORDER_CAP * self.equity()
            if notional > cap:
                log("order cap: %.2f -> %.2f" % (notional, cap))
                notional = cap
        tag = self.state.next_tag(self.commit8)
        payload = {"client_order_id": tag, "symbol": symbol,
                   "asset_class": "fx", "side": side, "type": "market",
                   "time_in_force": "gtc"}
        if notional is not None:
            payload["notional"] = "%.2f" % notional
        else:
            payload["qty"] = ("%.8f" % qty).rstrip("0").rstrip(".")
        if not self.live:
            log("DRY-RUN %s" % json.dumps(payload))
            return {"status": "dry-run", "client_order_id": tag}
        status, data = self.venue.call("POST", "/v1/orders", payload)
        order = data.get("order", {})
        log("order %s %s %s tag=%s http=%s status=%s"
            % (side, symbol, payload.get("notional") or payload.get("qty"),
               tag, status, order.get("status")))
        return self.wait_fill(tag)

    def wait_fill(self, tag, timeout=150):
        deadline = time.time() + timeout
        while time.time() < deadline:
            order = self.venue.order_by_tag(tag)
            if order and order.get("status") in (
                    "filled", "cancelled", "rejected", "expired"):
                log("order %s %s filled_qty=%s avg=%s"
                    % (tag, order.get("status"), order.get("filled_qty"),
                       order.get("avg_fill_price")))
                return order
            time.sleep(5)
        log("order %s still open after %ss" % (tag, timeout))
        return self.venue.order_by_tag(tag) or {}

    def flatten(self, reason):
        for pos in self.venue.positions():
            qty = float(pos["qty"])
            log("flatten %s qty=%s (%s)" % (pos["symbol"], qty, reason))
            try:
                self.place("sell" if qty > 0 else "buy", pos["symbol"],
                           qty=abs(qty))
            except RuntimeError as exc:
                log("flatten refused %s: %s" % (pos["symbol"], exc))

    def day_return(self):
        start = self.state.data["day_start_equity"]
        if not start:
            return 0.0
        return self.equity() / float(start) - 1.0

    def risk_check(self):
        if self.state.data["mode"] != "main":
            return
        ret = self.day_return()
        if ret <= DAY_STOP or ret >= DAY_LOCK:
            kind = "stopped" if ret <= DAY_STOP else "locked"
            log("fx day %s ret=%+.4f; flatten, stand down today"
                % (kind, ret))
            self.flatten("day " + kind)
            self.state.data["mode"] = kind
            self.state.data["target"] = None
            self.state.save()

    def tagged_fills(self):
        # /v1/fills carries no client_order_id, so count filled
        # tagged orders from /v1/orders instead.
        tagged = [o for o in self.venue.orders()
                  if o.get("status") == "filled"
                  and str(o.get("client_order_id", "")).startswith(
                      "mf1." + self.commit8 + ".")]
        return len(tagged)

    def ensure_fills(self):
        tagged = self.tagged_fills()
        log("tagged fills=%d equity=%.2f" % (tagged, self.equity()))
        if tagged >= FILL_TARGET or self.venue.positions():
            return
        symbol = self.symbol_for("EUR-USD")
        try:
            self.place("buy", symbol, notional=INSURANCE_NOTIONAL)
            self.flatten("fill insurance round trip")
        except RuntimeError as exc:
            log("insurance refused %s: %s" % (symbol, exc))
            self.flip_suffix("EUR-USD")

    def flip_suffix(self, pair):
        current = self.state.data["suffix"].get(pair, "MASSIVE_FX")
        other = "KRAKEN" if current == "MASSIVE_FX" else "MASSIVE_FX"
        if pair in ("USD-JPY",):
            return  # no KRAKEN listing for USD-JPY on the venue
        self.state.data["suffix"][pair] = other
        self.state.save()
        log("venue suffix %s -> %s" % (pair, other))

    def rank_pairs(self):
        scored = []
        for pair, kraken_symbol in PAIRS.items():
            closes = kraken_closes(kraken_symbol)
            if closes:
                self.prices[pair] = closes[-1]
            score = drift_blend(closes)
            if score is not None:
                scored.append((score, pair))
        scored.sort(key=lambda item: abs(item[0]), reverse=True)
        return scored

    def position_notional(self, pos):
        pair = str(pos["symbol"]).split(".")[0]
        qty = abs(float(pos["qty"]))
        if pair.startswith("USD-"):
            return qty  # one unit of USD base is one US dollar
        return qty * self.prices.get(pair, 1.0)

    def top_up(self):
        """Build the held position toward its target in capped chunks."""
        target = self.state.data["target"]
        if not target or self.state.data["mode"] != "main":
            return
        equity = self.equity()
        want_symbol = self.symbol_for(target["pair"])
        held = [p for p in self.venue.positions()
                if p["symbol"] == want_symbol]
        current = sum(self.position_notional(p) for p in held)
        goal = target["frac"] * equity
        if current >= goal * 0.97:
            return
        chunk = min(goal - current, ORDER_CAP * equity)
        if chunk < 500:
            return
        log("top-up %s %s chunk=%.0f current=%.0f goal=%.0f"
            % (target["side"], want_symbol, chunk, current, goal))
        try:
            self.place(target["side"], want_symbol, notional=chunk)
        except RuntimeError as exc:
            log("top-up refused %s: %s" % (want_symbol, exc))
            self.flip_suffix(target["pair"])

    def rank_block(self):
        """Hourly decision: pick the strongest pair or stand flat."""
        self.risk_check()
        if self.state.data["mode"] != "main":
            self.ensure_fills()
            return
        ranked = self.rank_pairs()
        if not ranked:
            log("rank: no candle history; holding")
            return
        log("rank %s" % ", ".join(
            "%s %+.4f" % (pair, score) for score, pair in ranked[:4]))
        best_score, best_pair = ranked[0]
        if abs(best_score) < SIGNAL_MIN:
            if self.venue.positions():
                self.flatten("no signal")
            self.state.data["target"] = None
            self.state.save()
            self.ensure_fills()
            return
        side = "buy" if best_score > 0 else "sell"
        frac = (STRONG_TARGET if abs(best_score) > SIGNAL_STRONG
                else MODERATE_TARGET)
        target = {"pair": best_pair, "side": side, "frac": frac}
        held = self.venue.positions()
        want_symbol = self.symbol_for(best_pair)
        aligned = (len(held) == 1 and held[0]["symbol"] == want_symbol
                   and (float(held[0]["qty"]) > 0) == (side == "buy"))
        if held and not aligned:
            self.flatten("rotate to " + best_pair)
        self.state.data["target"] = target
        self.state.save()
        log("target %s %s frac=%.2f" % (side, want_symbol, frac))
        self.top_up()

    def run(self):
        race_end = parse_ts(RACE_END)
        while datetime.now(timezone.utc) < race_end:
            now = datetime.now(timezone.utc)
            today = fx_day_of(now)
            if self.state.data["fx_day"] != today:
                self.state.data.update(
                    fx_day=today, day_start_equity=self.equity(),
                    mode="main", last_rank_hour=None)
                self.state.save()
                log("new fx day %s start_equity=%.2f"
                    % (today, self.state.data["day_start_equity"]))
            if not market_open(now):
                time.sleep(60)
                continue
            # Flat ahead of the holiday/weekend close and the final cut.
            if (parse_ts(HOLIDAY_CLOSE) - timedelta(minutes=30) <= now
                    < parse_ts(HOLIDAY_OPEN)) or now >= parse_ts(FINAL_FLAT):
                if self.venue.positions():
                    self.flatten("pre-close flat")
                    self.state.data["target"] = None
                    self.state.save()
                time.sleep(60)
                continue
            try:
                self.risk_check()
                hour_key = now.strftime("%Y-%m-%dT%H")
                if self.state.data["last_rank_hour"] != hour_key:
                    self.state.data["last_rank_hour"] = hour_key
                    self.state.save()
                    self.rank_block()
                else:
                    self.top_up()
            except Exception as exc:
                log("cycle error: %s %s" % (type(exc).__name__, exc))
            time.sleep(300)
        log("race window over; bot exiting")
        return 0


if __name__ == "__main__":
    raise SystemExit(Bot().run())
