#!/usr/bin/env python3
"""Conservative favorite-harvesting basket for predicted.gg prediction markets.

Strategy
--------
Buy YES/NO outcomes that the public Polymarket book already prices as strong
favorites (0.82..0.96), resolving in 1..20 days, in liquid markets. Hold a
diversified basket of small, roughly equal positions so that the steady
convergence of favorites toward 1.0 produces smooth daily gains rather than
a few large binary swings. Exit early to lock in near-certain winners, cut
positions whose price has fallen materially below entry, and flatten into
the campaign deadline.

Paper trading only. Configuration is via environment variables:
  CT_API_KEY         predicted.gg API key (required for live runs)
  RACE_COMMIT8       8-character commit tag used in client_order_id values
  PREDICTED_API_URL  API base URL (default https://predicted.gg)
  BOT_STATE          state file path (default ./bot_state.json)
  BOT_INTERVAL_SEC   seconds between cycles (default 1800)

Run with --dry-run for one offline cycle that prints planned orders and
never places an order or uses an API key.
"""

import argparse
import gzip
import http.client
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN, InvalidOperation

# --------------------------------------------------------------------------
# Strategy constants
# --------------------------------------------------------------------------
PRICE_MIN = 0.82
PRICE_MAX = 0.96
MIN_DAYS_TO_END = 1.0
MAX_DAYS_TO_END = 20.0
MIN_VOLUME_24H = 5000.0
MAX_POSITIONS = 24
ORDER_NOTIONAL = 1500.0
MAX_NEW_PER_CYCLE = 8
MAX_EXPOSURE = 40000.0
MIN_EQUITY_TO_BUY = 90000.0
LOCK_IN_PRICE = 0.985
STOP_DROP = 0.18
NEAR_END_HOURS = 6.0
NEAR_END_PRICE = 0.97
STOP_OPENING_AT = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
FLATTEN_AT = datetime(2027, 1, 2, 20, 0, tzinfo=timezone.utc)
FLATTEN_MIN_PRICE = 0.50
KEEP_TO_RESOLUTION_PRICE = 0.97

DEFAULT_API_URL = "https://predicted.gg"
POLYMARKET_URL = (
    "https://gamma-api.polymarket.com/markets"
    "?closed=false&active=true&limit=500&order=volume24hr&ascending=false"
)
USER_AGENT = "makefun-predicted-week-bot/1.0 (+https://make.fun)"


def log(message):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)


def parse_float(value, default=None):
    """Best-effort float conversion for API fields of unknown shape."""
    if value is None:
        return default
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    if math.isnan(result) or math.isinf(result):
        return default
    return result


def parse_datetime(value):
    """Parse an ISO-8601 timestamp into an aware UTC datetime, or None."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def normalize_question(text):
    """Normalize a market question/name for cross-venue matching."""
    if not text:
        return ""
    lowered = str(text).strip().rstrip("?").lower()
    return re.sub(r"[^a-z0-9]+", " ", lowered).strip()


def name_variants(name):
    """Yield normalized variants of an instrument name for matching.

    Instrument names sometimes carry the outcome side as a trailing word;
    try the full name first, then the name without a trailing yes/no.
    """
    base = normalize_question(name)
    if not base:
        return
    yield base
    for suffix in (" yes", " no"):
        if base.endswith(suffix):
            yield base[: -len(suffix)].strip()


def format_decimal(value):
    """Format a Decimal as a plain string without trailing zeros."""
    text = format(value.normalize(), "f")
    return text if text else "0"


def round_qty(notional, price, increment_text, min_qty_text):
    """Quantity for a target notional, rounded down to the qty increment."""
    try:
        increment = Decimal(str(increment_text)) if increment_text else Decimal("0.01")
    except InvalidOperation:
        increment = Decimal("0.01")
    if increment <= 0:
        increment = Decimal("0.01")
    try:
        min_qty = Decimal(str(min_qty_text)) if min_qty_text else Decimal("5")
    except InvalidOperation:
        min_qty = Decimal("5")
    raw = Decimal(str(notional)) / Decimal(str(price))
    steps = (raw / increment).to_integral_value(rounding=ROUND_DOWN)
    qty = steps * increment
    if qty < min_qty:
        return None
    return qty


# --------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------
class HttpError(RuntimeError):
    def __init__(self, status, body):
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status = status
        self.body = body


def http_json(method, url, api_key=None, payload=None, attempts=6):
    """JSON HTTP request with a custom User-Agent and simple backoff.

    Retrying a POST /v1/orders with the same client_order_id is safe: the
    venue returns the first order for a repeated client_order_id.
    """
    data = None
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    last_error = None
    for attempt in range(attempts):
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read()
                if response.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                body = raw.decode("utf-8", "replace")
                return json.loads(body) if body.strip() else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace") if exc.fp else ""
            last_error = HttpError(exc.code, body)
            # Client errors other than rate limiting will not heal by retrying.
            if exc.code < 500 and exc.code != 429:
                raise last_error
        except (
            urllib.error.URLError,
            TimeoutError,
            ConnectionError,
            http.client.IncompleteRead,
            http.client.RemoteDisconnected,
        ) as exc:
            # The venue intermittently truncates large instrument pages;
            # a fresh request usually lands whole.
            last_error = exc
        if attempt + 1 < attempts:
            delay = min(30, 2 * (2 ** attempt))
            log(f"request {method} {url} failed ({last_error}); retry in {delay}s")
            time.sleep(delay)
    raise last_error


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------
class BotState:
    """Persistent order counter and entry bookkeeping.

    The counter is incremented and saved before each order is sent, so a
    client_order_id is never reused even if the process dies mid-request.
    """

    def __init__(self, path):
        self.path = path
        self.counter = 0
        self.bought = {}  # symbol -> {entry_price, qty, time, event_id}
        self.load()

    def load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
        except (OSError, ValueError):
            return
        if isinstance(raw, dict):
            counter = raw.get("counter")
            if isinstance(counter, int) and counter >= 0:
                self.counter = counter
            bought = raw.get("bought")
            if isinstance(bought, dict):
                self.bought = bought

    def save(self):
        tmp_path = self.path + ".tmp"
        payload = {"counter": self.counter, "bought": self.bought}
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
        os.replace(tmp_path, self.path)

    def next_order_id(self, commit8):
        self.counter += 1
        self.save()
        return f"mf1.{commit8}.{self.counter}"


# --------------------------------------------------------------------------
# Venue data
# --------------------------------------------------------------------------
def extract_items(payload, *keys):
    """Pull a list out of a response that may be a list or a wrapped dict."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in keys:
            value = payload.get(key)
            if isinstance(value, list):
                return value
    return []


def fetch_instruments(api_url, api_key, max_items=2000):
    items = []
    cursor = None
    while len(items) < max_items:
        params = {
            "asset_class": "prediction",
            "resolution_status": "open",
            "limit": "50",
        }
        if cursor:
            params["cursor"] = cursor
        url = f"{api_url}/v1/instruments?{urllib.parse.urlencode(params)}"
        payload = http_json("GET", url, api_key=api_key)
        page = extract_items(payload, "items", "instruments", "data")
        items.extend(page)
        if not isinstance(payload, dict) or not payload.get("has_more"):
            break
        cursor = payload.get("next_cursor")
        if not cursor or not page:
            break
    return items[:max_items]


def fetch_polymarket_markets():
    """Public Polymarket markets keyed by normalized question text."""
    local_file = os.environ.get("POLYMARKET_MARKETS_FILE", "").strip()
    if local_file:
        with open(local_file, "r", encoding="utf-8") as handle:
            markets = json.load(handle)
    else:
        markets = http_json("GET", POLYMARKET_URL)
    if isinstance(markets, dict):
        markets = extract_items(markets, "markets", "data", "items")
    by_question = {}
    for market in markets or []:
        if not isinstance(market, dict):
            continue
        key = normalize_question(market.get("question"))
        if key and key not in by_question:
            by_question[key] = market
    return by_question


def market_side_price(market, side):
    """Price of the yes/no side of a Polymarket market, or None."""
    outcomes_raw = market.get("outcomes")
    prices_raw = market.get("outcomePrices")
    try:
        outcomes = json.loads(outcomes_raw) if isinstance(outcomes_raw, str) else outcomes_raw
        prices = json.loads(prices_raw) if isinstance(prices_raw, str) else prices_raw
    except ValueError:
        return None
    if not isinstance(outcomes, list) or not isinstance(prices, list):
        return None
    wanted = "yes" if side == "yes" else "no"
    for index, outcome in enumerate(outcomes):
        if str(outcome).strip().lower() == wanted and index < len(prices):
            return parse_float(prices[index])
    # Fall back to the conventional [Yes, No] ordering.
    index = 0 if side == "yes" else 1
    if index < len(prices):
        return parse_float(prices[index])
    return None


def match_market(instrument, markets_by_question):
    for variant in name_variants(instrument.get("name")):
        market = markets_by_question.get(variant)
        if market is not None:
            return market
    return None


def position_qty(position):
    for key in ("qty", "quantity", "position_qty", "shares", "amount"):
        value = position.get(key)
        if value is not None:
            return value
    return None


def position_avg_price(position):
    for key in ("avg_price", "avg_entry_price", "average_price", "entry_price", "cost_basis_price"):
        value = parse_float(position.get(key))
        if value is not None:
            return value
    return None


# --------------------------------------------------------------------------
# Bot
# --------------------------------------------------------------------------
class PredictionBot:
    def __init__(self, api_url, api_key, commit8, state, dry_run=False):
        self.api_url = api_url.rstrip("/")
        self.api_key = api_key
        self.commit8 = commit8
        self.state = state
        self.dry_run = dry_run
        self.planned = []

    # -- order placement ---------------------------------------------------
    def place_order(self, symbol, side, qty_text, reason):
        if self.dry_run:
            planned = {
                "symbol": symbol,
                "side": side,
                "qty": qty_text,
                "reason": reason,
            }
            self.planned.append(planned)
            log(f"DRY-RUN planned {side} {qty_text} {symbol} ({reason})")
            return planned
        client_order_id = self.state.next_order_id(self.commit8)
        payload = {
            "client_order_id": client_order_id,
            "symbol": symbol,
            "asset_class": "prediction",
            "side": side,
            "type": "market",
            "qty": qty_text,
            "time_in_force": "gtc",
        }
        result = http_json(
            "POST", f"{self.api_url}/v1/orders", api_key=self.api_key, payload=payload
        )
        order = result.get("order", result) if isinstance(result, dict) else {}
        status = order.get("status") if isinstance(order, dict) else None
        filled = order.get("filled_qty") if isinstance(order, dict) else None
        avg_price = order.get("avg_fill_price") if isinstance(order, dict) else None
        log(
            f"order {client_order_id} {side} {qty_text} {symbol} ({reason}) "
            f"status={status} filled={filled} avg_fill_price={avg_price}"
        )
        self.state.save()
        return order

    # -- candidate selection ----------------------------------------------
    def build_candidates(self, instruments, markets_by_question, held_symbols, now):
        candidates = []
        # Never open the opposite side of an event we already hold.
        held_events = {
            record.get("event_id")
            for record in self.state.bought.values()
            if isinstance(record, dict) and record.get("event_id")
        }
        for instrument in instruments:
            if not isinstance(instrument, dict):
                continue
            symbol = instrument.get("symbol")
            if not symbol or symbol in held_symbols or symbol in self.state.bought:
                continue
            if instrument.get("tradable") is False or instrument.get("close_only"):
                continue
            side = str(instrument.get("outcome_side") or "").strip().lower()
            if side not in ("yes", "no"):
                continue
            market = match_market(instrument, markets_by_question)
            if market is None:
                continue
            price = market_side_price(market, side)
            if price is None or not (PRICE_MIN <= price <= PRICE_MAX):
                continue
            end_date = parse_datetime(market.get("endDate") or market.get("end_date"))
            if end_date is None:
                continue
            days_to_end = (end_date - now).total_seconds() / 86400.0
            if not (MIN_DAYS_TO_END <= days_to_end <= MAX_DAYS_TO_END):
                continue
            volume = parse_float(market.get("volume24hr"), 0.0) or 0.0
            if volume < MIN_VOLUME_24H:
                continue
            event_key = instrument.get("event_id") or market.get("slug") or symbol
            if event_key in held_events:
                continue
            # Prefer steady convergence: good remaining upside per day,
            # without chasing the cheapest (riskiest) favorites.
            upside_per_day = (1.0 - price) / max(days_to_end, 0.5)
            candidates.append(
                {
                    "symbol": symbol,
                    "side": side,
                    "price": price,
                    "days_to_end": days_to_end,
                    "volume": volume,
                    "event_id": event_key,
                    "instrument": instrument,
                    "score": upside_per_day,
                }
            )
        candidates.sort(key=lambda item: (-item["score"], -item["volume"]))
        # One side per event: keep the best-scoring side after sorting,
        # rather than whichever side the instrument list happened to put first.
        deduped = []
        seen_events = set()
        for candidate in candidates:
            if candidate["event_id"] in seen_events:
                continue
            seen_events.add(candidate["event_id"])
            deduped.append(candidate)
        return deduped

    # -- one cycle ----------------------------------------------------------
    def run_cycle(self, now=None):
        now = now or datetime.now(timezone.utc)
        self.planned = []

        if self.dry_run:
            account = {"cash": "100000", "equity": "100000", "buying_power": "100000"}
            positions = []
            instruments = []
            try:
                markets_by_question = fetch_polymarket_markets()
            except Exception as exc:  # offline dry-run must still succeed
                log(f"dry-run: Polymarket fetch unavailable ({exc}); using no markets")
                markets_by_question = {}
            log(
                f"dry-run cycle: mocked account equity=100000, "
                f"{len(markets_by_question)} public markets visible, "
                f"no instruments without an API key"
            )
        else:
            account = http_json("GET", f"{self.api_url}/v1/account", api_key=self.api_key)
            positions_payload = http_json(
                "GET", f"{self.api_url}/v1/positions", api_key=self.api_key
            )
            positions = extract_items(positions_payload, "positions", "items", "data")
            instruments = fetch_instruments(self.api_url, self.api_key)
            markets_by_question = fetch_polymarket_markets()

        equity = parse_float(
            account.get("equity") if isinstance(account, dict) else None, 0.0
        ) or 0.0
        instruments_by_symbol = {
            item.get("symbol"): item
            for item in instruments
            if isinstance(item, dict) and item.get("symbol")
        }

        held = {}
        for position in positions:
            if not isinstance(position, dict):
                continue
            symbol = position.get("symbol")
            qty_value = position_qty(position)
            qty_float = parse_float(qty_value)
            if symbol and qty_float and qty_float > 0:
                held[symbol] = position

        # Current price / end date for each held symbol, when matchable.
        held_info = {}
        exposure = 0.0
        for symbol, position in held.items():
            qty_float = parse_float(position_qty(position), 0.0) or 0.0
            entry_price = None
            recorded = self.state.bought.get(symbol)
            if isinstance(recorded, dict):
                entry_price = parse_float(recorded.get("entry_price"))
            if entry_price is None:
                entry_price = position_avg_price(position)
            price = None
            end_date = None
            instrument = instruments_by_symbol.get(symbol)
            if instrument is not None:
                side = str(instrument.get("outcome_side") or "").strip().lower()
                market = match_market(instrument, markets_by_question)
                if market is not None and side in ("yes", "no"):
                    price = market_side_price(market, side)
                    end_date = parse_datetime(
                        market.get("endDate") or market.get("end_date")
                    )
            held_info[symbol] = {
                "position": position,
                "qty": qty_float,
                "entry_price": entry_price,
                "price": price,
                "end_date": end_date,
            }
            exposure += qty_float * (price if price is not None else (entry_price or 0.0))

        log(
            f"cycle: equity={equity:.2f} held={len(held)} "
            f"exposure={exposure:.2f} instruments={len(instruments)} "
            f"markets={len(markets_by_question)}"
        )

        # ---- exits -------------------------------------------------------
        sold_symbols = set()
        for symbol, info in held_info.items():
            price = info["price"]
            reason = None
            if now >= FLATTEN_AT:
                if price is not None and FLATTEN_MIN_PRICE <= price < KEEP_TO_RESOLUTION_PRICE:
                    reason = "flatten before deadline"
            elif price is not None and price >= LOCK_IN_PRICE:
                reason = f"lock in at {price:.3f}"
            elif (
                price is not None
                and info["entry_price"] is not None
                and price <= info["entry_price"] - STOP_DROP
            ):
                reason = f"stop: {price:.3f} vs entry {info['entry_price']:.3f}"
            elif (
                price is not None
                and info["end_date"] is not None
                and info["end_date"] - now <= timedelta(hours=NEAR_END_HOURS)
                and price < NEAR_END_PRICE
            ):
                reason = f"near end at {price:.3f}"
            if reason is None:
                continue
            qty_value = position_qty(info["position"])
            qty_text = str(qty_value)
            try:
                self.place_order(symbol, "sell", qty_text, reason)
                sold_symbols.add(symbol)
                exposure -= info["qty"] * (price if price is not None else 0.0)
                if not self.dry_run:
                    self.state.bought.pop(symbol, None)
                    self.state.save()
            except Exception as exc:
                log(f"sell failed for {symbol}: {exc}")

        # ---- entries -----------------------------------------------------
        if now >= STOP_OPENING_AT:
            log("past stop-opening time; no new positions")
            return self.planned
        if equity < MIN_EQUITY_TO_BUY:
            log(f"equity {equity:.2f} below {MIN_EQUITY_TO_BUY:.0f}; no new positions")
            return self.planned

        open_slots = MAX_POSITIONS - (len(held) - len(sold_symbols))
        if open_slots <= 0:
            log("basket full; no new positions")
            return self.planned

        candidates = self.build_candidates(
            instruments, markets_by_question, set(held), now
        )
        log(f"candidates: {len(candidates)}")
        bought_this_cycle = 0
        for candidate in candidates:
            if bought_this_cycle >= MAX_NEW_PER_CYCLE or bought_this_cycle >= open_slots:
                break
            if exposure + ORDER_NOTIONAL > MAX_EXPOSURE:
                log("exposure cap reached; no more buys this cycle")
                break
            instrument = candidate["instrument"]
            qty = round_qty(
                ORDER_NOTIONAL,
                candidate["price"],
                instrument.get("qty_increment"),
                instrument.get("min_qty"),
            )
            if qty is None:
                continue
            qty_text = format_decimal(qty)
            reason = (
                f"favorite {candidate['side']} @ {candidate['price']:.3f}, "
                f"{candidate['days_to_end']:.1f}d to end, "
                f"vol24h {candidate['volume']:.0f}"
            )
            try:
                order = self.place_order(candidate["symbol"], "buy", qty_text, reason)
            except Exception as exc:
                log(f"buy failed for {candidate['symbol']}: {exc}")
                continue
            bought_this_cycle += 1
            exposure += float(qty) * candidate["price"]
            if not self.dry_run:
                filled = parse_float(
                    order.get("filled_qty") if isinstance(order, dict) else None
                )
                avg_price = parse_float(
                    order.get("avg_fill_price") if isinstance(order, dict) else None
                )
                self.state.bought[candidate["symbol"]] = {
                    "entry_price": avg_price if avg_price else candidate["price"],
                    "qty": filled if filled else float(qty),
                    "time": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "event_id": candidate["event_id"],
                }
                self.state.save()
        log(
            f"cycle done: bought={bought_this_cycle} sold={len(sold_symbols)} "
            f"exposure~{exposure:.2f}"
        )
        return self.planned


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="run one offline cycle with a mocked account; never place orders",
    )
    args = parser.parse_args(argv)

    api_url = os.environ.get("PREDICTED_API_URL", DEFAULT_API_URL).strip() or DEFAULT_API_URL
    interval = parse_float(os.environ.get("BOT_INTERVAL_SEC"), 1800.0) or 1800.0
    state_path = os.environ.get("BOT_STATE", "./bot_state.json").strip() or "./bot_state.json"

    if args.dry_run:
        # Never read or use a key in dry-run mode, and never write state.
        state = BotState.__new__(BotState)
        state.path = state_path
        state.counter = 0
        state.bought = {}
        bot = PredictionBot(api_url, api_key=None, commit8="dryrun00", state=state, dry_run=True)
        planned = bot.run_cycle()
        print(json.dumps({"dry_run": True, "planned_orders": planned}, indent=2))
        return 0

    api_key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip()
    if not api_key:
        log("CT_API_KEY is not set; refusing to run live")
        return 2
    if not commit8:
        log("RACE_COMMIT8 is not set; refusing to run live")
        return 2

    state = BotState(state_path)
    bot = PredictionBot(api_url, api_key=api_key, commit8=commit8, state=state)
    log(
        f"starting bot: api={api_url} commit8={commit8} interval={interval:.0f}s "
        f"state={state_path} counter={state.counter}"
    )
    while True:
        try:
            bot.run_cycle()
        except Exception as exc:  # one bad cycle must never kill the loop
            log(f"cycle failed: {exc}")
        time.sleep(max(30.0, interval))


if __name__ == "__main__":
    sys.exit(main())
