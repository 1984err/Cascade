from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
import urllib.request
from pathlib import Path

import websockets


EVENT_DB = Path("data/events.db")
SPOT_URL = "wss://stream.binance.com:9443/stream?streams=ethusdt@aggTrade/ethusdt@depth20@100ms"
# Binance's primary futures stream is unreachable on some regional network paths
# even when its REST API and alternate stream host remain available.
FUTURES_URL = "wss://fstream.binancefuture.com/stream?streams=ethusdt@aggTrade/ethusdt@forceOrder/ethusdt@markPrice@1s"
BYBIT_URL = "wss://stream.bybit.com/v5/public/linear"
OKX_URL = "wss://ws.okx.com:8443/ws/v5/public"
STATUS = {"running": False, "last_event": 0.0, "events": 0, "error": "",
          "sources": {"SPOT": {"last_event": 0.0, "events": 0, "error": ""},
                      "PERP": {"last_event": 0.0, "events": 0, "error": ""},
                      "PERP_REST": {"last_event": 0.0, "events": 0, "error": ""},
                      "BYBIT": {"last_event": 0.0, "events": 0, "error": ""},
                      "OKX": {"last_event": 0.0, "events": 0, "error": ""}}}
_LAST_COMMIT: dict[str, int] = {}


SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS flow_1s (
  ts INTEGER NOT NULL, venue TEXT NOT NULL, market TEXT NOT NULL,
  buy_qty REAL NOT NULL DEFAULT 0, sell_qty REAL NOT NULL DEFAULT 0,
  buy_notional REAL NOT NULL DEFAULT 0, sell_notional REAL NOT NULL DEFAULT 0,
  trades INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(ts,venue,market)
);
CREATE TABLE IF NOT EXISTS book_1s (
  ts INTEGER PRIMARY KEY, best_bid REAL, best_ask REAL,
  bid_notional_10 REAL, ask_notional_10 REAL, imbalance REAL
);
CREATE TABLE IF NOT EXISTS liquidations (
  id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, side TEXT NOT NULL,
  price REAL NOT NULL, qty REAL NOT NULL, notional REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS mark_1s (
  ts INTEGER PRIMARY KEY, mark REAL, index_price REAL, funding REAL
);
CREATE TABLE IF NOT EXISTS derivatives_5s (
  ts INTEGER PRIMARY KEY, venue TEXT NOT NULL, mark REAL, index_price REAL,
  funding REAL, open_interest REAL
);
CREATE TABLE IF NOT EXISTS derivatives_1s (
  ts INTEGER NOT NULL, venue TEXT NOT NULL, last REAL, mark REAL, index_price REAL,
  funding REAL, open_interest REAL, open_interest_usd REAL, bid REAL, ask REAL,
  PRIMARY KEY(ts,venue)
);
CREATE INDEX IF NOT EXISTS idx_liquidations_ts ON liquidations(ts);
"""


def _initialize_database() -> None:
    EVENT_DB.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(EVENT_DB, timeout=30)
    try:
        connection.executescript(SCHEMA)
        columns = {row[1] for row in connection.execute("PRAGMA table_info(liquidations)")}
        if "venue" not in columns:
            connection.execute("ALTER TABLE liquidations ADD COLUMN venue TEXT NOT NULL DEFAULT 'BINANCE'")
        connection.commit()
    finally:
        connection.close()


def _connection() -> sqlite3.Connection:
    connection = sqlite3.connect(EVENT_DB, timeout=5, isolation_level=None)
    connection.execute("PRAGMA busy_timeout=5000")
    connection.execute("PRAGMA synchronous=NORMAL")
    return connection


def _touch(source_name: str) -> None:
    now = time.time()
    STATUS["last_event"] = now
    STATUS["events"] = int(STATUS["events"]) + 1
    source = STATUS["sources"][source_name]
    source["last_event"] = now
    source["events"] = int(source["events"]) + 1
    source["error"] = ""


def _flow(connection: sqlite3.Connection, ts: int, venue: str, market: str,
          price: float, qty: float, buyer_initiated: bool) -> None:
    connection.execute(
        "INSERT INTO flow_1s(ts,venue,market,buy_qty,sell_qty,buy_notional,sell_notional,trades) VALUES(?,?,?,?,?,?,?,1) "
        "ON CONFLICT(ts,venue,market) DO UPDATE SET buy_qty=buy_qty+excluded.buy_qty,"
        "sell_qty=sell_qty+excluded.sell_qty,buy_notional=buy_notional+excluded.buy_notional,"
        "sell_notional=sell_notional+excluded.sell_notional,trades=trades+1",
        (ts, venue, market, qty if buyer_initiated else 0.0, qty if not buyer_initiated else 0.0,
         price * qty if buyer_initiated else 0.0, price * qty if not buyer_initiated else 0.0),
    )


def process_event(connection: sqlite3.Connection, market: str, data: dict) -> None:
    event = data.get("e")
    ts = int(data.get("E", int(time.time() * 1000)) // 1000)
    if event == "aggTrade":
        price, qty = float(data["p"]), float(data["q"])
        buyer_initiated = not bool(data["m"])
        _flow(connection, ts, "BINANCE", market, price, qty, buyer_initiated)
    elif event == "depthUpdate" or ("bids" in data and "asks" in data):
        bids = data.get("b", data.get("bids", []))[:10]
        asks = data.get("a", data.get("asks", []))[:10]
        if bids and asks:
            bid_value = sum(float(p) * float(q) for p, q in bids)
            ask_value = sum(float(p) * float(q) for p, q in asks)
            imbalance = (bid_value - ask_value) / max(1e-9, bid_value + ask_value)
            connection.execute(
                "INSERT OR REPLACE INTO book_1s(ts,best_bid,best_ask,bid_notional_10,ask_notional_10,imbalance) VALUES(?,?,?,?,?,?)",
                (ts, float(bids[0][0]), float(asks[0][0]), bid_value, ask_value, imbalance),
            )
    elif event == "forceOrder":
        order = data["o"]
        price, qty = float(order.get("ap") or order["p"]), float(order["q"])
        connection.execute(
            "INSERT INTO liquidations(ts,side,price,qty,notional,venue) VALUES(?,?,?,?,?,?)",
            (ts, str(order["S"]), price, qty, price * qty, "BINANCE"),
        )
    elif event == "markPriceUpdate":
        connection.execute(
            "INSERT OR REPLACE INTO mark_1s(ts,mark,index_price,funding) VALUES(?,?,?,?)",
            (ts, float(data["p"]), float(data["i"]), float(data["r"])),
        )
    current_second = int(time.time())
    if _LAST_COMMIT.get(market) != current_second:
        connection.commit()
        _LAST_COMMIT[market] = current_second
    _touch(market)


async def _consume(url: str, market: str) -> None:
    while True:
        try:
            async with websockets.connect(url, ping_interval=20, ping_timeout=20, close_timeout=5) as socket:
                connection = _connection()
                try:
                    async for raw in socket:
                        payload = json.loads(raw)
                        process_event(connection, market, payload.get("data", payload))
                finally:
                    connection.close()
        except Exception as exc:
            message = f"{exc.__class__.__name__}: {str(exc)[:160]}"
            STATUS["sources"][market]["error"] = message
            STATUS["error"] = message
            await asyncio.sleep(5)


def _write_derivative(connection: sqlite3.Connection, ts: int, venue: str, values: dict) -> None:
    def number(name: str) -> float | None:
        value = values.get(name)
        return float(value) if value not in (None, "") else None
    connection.execute(
        "INSERT OR REPLACE INTO derivatives_1s(ts,venue,last,mark,index_price,funding,open_interest,open_interest_usd,bid,ask) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (ts, venue, number("last"), number("mark"), number("index"), number("funding"),
         number("oi"), number("oi_usd"), number("bid"), number("ask")),
    )


async def _consume_bybit() -> None:
    cache: dict = {}
    while True:
        try:
            async with websockets.connect(BYBIT_URL, ping_interval=20, ping_timeout=20, close_timeout=5) as socket:
                await socket.send(json.dumps({"op": "subscribe", "args": [
                    "tickers.ETHUSDT", "publicTrade.ETHUSDT", "allLiquidation.ETHUSDT",
                ]}))
                connection = _connection()
                try:
                    async for raw in socket:
                        payload = json.loads(raw)
                        topic = str(payload.get("topic", ""))
                        ts = int(payload.get("ts", int(time.time() * 1000)) // 1000)
                        data = payload.get("data")
                        if topic.startswith("tickers.") and isinstance(data, dict):
                            mapping = {"lastPrice": "last", "markPrice": "mark", "indexPrice": "index",
                                       "fundingRate": "funding", "openInterest": "oi",
                                       "openInterestValue": "oi_usd", "bid1Price": "bid", "ask1Price": "ask"}
                            cache.update({target: data[source] for source, target in mapping.items() if data.get(source) not in (None, "")})
                            _write_derivative(connection, ts, "BYBIT", cache)
                        elif topic.startswith("publicTrade.") and isinstance(data, list):
                            for trade in data:
                                price, qty = float(trade["p"]), float(trade["v"])
                                _flow(connection, int(int(trade.get("T", ts * 1000)) / 1000), "BYBIT", "PERP",
                                      price, qty, str(trade.get("S", "")).lower() == "buy")
                        elif topic.startswith("allLiquidation.") and isinstance(data, list):
                            for order in data:
                                price, qty = float(order["p"]), float(order["v"])
                                side = "LONG_LIQ" if order.get("S") == "Buy" else "SHORT_LIQ"
                                connection.execute(
                                    "INSERT INTO liquidations(ts,side,price,qty,notional,venue) VALUES(?,?,?,?,?,?)",
                                    (int(int(order.get("T", ts * 1000)) / 1000), side, price, qty, price * qty, "BYBIT"),
                                )
                        else:
                            continue
                        current = int(time.time())
                        if _LAST_COMMIT.get("BYBIT") != current:
                            connection.commit(); _LAST_COMMIT["BYBIT"] = current
                        _touch("BYBIT")
                finally:
                    connection.close()
        except Exception as exc:
            STATUS["sources"]["BYBIT"]["error"] = f"{exc.__class__.__name__}: {str(exc)[:160]}"
            await asyncio.sleep(5)


async def _consume_okx() -> None:
    cache: dict = {}
    while True:
        try:
            async with websockets.connect(OKX_URL, ping_interval=20, ping_timeout=20, close_timeout=5) as socket:
                await socket.send(json.dumps({"op": "subscribe", "args": [
                    {"channel": "tickers", "instId": "ETH-USDT-SWAP"},
                    {"channel": "open-interest", "instId": "ETH-USDT-SWAP"},
                ]}))
                connection = _connection()
                try:
                    async for raw in socket:
                        payload = json.loads(raw)
                        channel = str(payload.get("arg", {}).get("channel", ""))
                        rows = payload.get("data", [])
                        if not channel or not rows:
                            continue
                        row = rows[0]
                        ts = int(int(row.get("ts", int(time.time() * 1000))) / 1000)
                        if channel == "tickers":
                            cache.update({target: row[source] for source, target in
                                          (("last", "last"), ("bidPx", "bid"), ("askPx", "ask"))
                                          if row.get(source) not in (None, "")})
                        elif channel == "open-interest":
                            cache.update({target: row[source] for source, target in (("oi", "oi"), ("oiUsd", "oi_usd"))
                                          if row.get(source) not in (None, "")})
                        else:
                            continue
                        _write_derivative(connection, ts, "OKX", cache)
                        current = int(time.time())
                        if _LAST_COMMIT.get("OKX") != current:
                            connection.commit(); _LAST_COMMIT["OKX"] = current
                        _touch("OKX")
                finally:
                    connection.close()
        except Exception as exc:
            STATUS["sources"]["OKX"]["error"] = f"{exc.__class__.__name__}: {str(exc)[:160]}"
            await asyncio.sleep(5)


async def run() -> None:
    STATUS["running"] = True
    _initialize_database()
    await asyncio.gather(
        _consume(SPOT_URL, "SPOT"), _consume(FUTURES_URL, "PERP"), _poll_futures_rest(),
        _consume_bybit(), _consume_okx(),
    )


def _futures_rest_snapshot() -> tuple[float, float, float, float]:
    def load(url: str) -> dict:
        request = urllib.request.Request(url, headers={"User-Agent": "CASCADE/0.2"})
        with urllib.request.urlopen(request, timeout=10) as response:  # nosec B310: caller uses fixed Binance HTTPS URLs
            return json.loads(response.read())
    premium = load("https://fapi.binance.com/fapi/v1/premiumIndex?symbol=ETHUSDT")
    interest = load("https://fapi.binance.com/fapi/v1/openInterest?symbol=ETHUSDT")
    return float(premium["markPrice"]), float(premium["indexPrice"]), float(premium["lastFundingRate"]), float(interest["openInterest"])


async def _poll_futures_rest() -> None:
    while True:
        try:
            mark, index, funding, interest = await asyncio.to_thread(_futures_rest_snapshot)
            connection = sqlite3.connect(EVENT_DB, timeout=30)
            try:
                connection.execute("PRAGMA busy_timeout=30000")
                connection.execute(
                    "INSERT OR REPLACE INTO derivatives_5s VALUES(?,?,?,?,?,?)",
                    (int(time.time()), "BINANCE", mark, index, funding, interest),
                )
                connection.commit()
            finally:
                connection.close()
            source = STATUS["sources"]["PERP_REST"]
            source["last_event"] = time.time(); source["events"] = int(source["events"]) + 1; source["error"] = ""
        except Exception as exc:
            STATUS["sources"]["PERP_REST"]["error"] = f"{exc.__class__.__name__}: {str(exc)[:160]}"
        await asyncio.sleep(5)


def start_background() -> threading.Thread:
    thread = threading.Thread(target=lambda: asyncio.run(run()), daemon=True, name="cascade-event-stream")
    thread.start()
    return thread


def record_derivatives_snapshot(metrics: dict) -> None:
    """Persist the independently collected REST context from each market refresh."""
    mark = metrics.get("eth_price")
    basis = metrics.get("perp_basis_pct")
    funding = metrics.get("binance_funding_rate")
    if mark is None or basis is None or funding is None:
        return
    index_price = float(mark) / (1 + float(basis))
    connection = sqlite3.connect(EVENT_DB, timeout=10)
    try:
        connection.execute("PRAGMA busy_timeout=10000")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS derivatives_5s(ts INTEGER PRIMARY KEY,venue TEXT NOT NULL,"
            "mark REAL,index_price REAL,funding REAL,open_interest REAL)"
        )
        connection.execute(
            "INSERT OR REPLACE INTO derivatives_5s VALUES(?,?,?,?,?,?)",
            (int(time.time()), "BINANCE", float(mark), index_price, float(funding), None),
        )
        connection.commit()
    finally:
        connection.close()
    source = STATUS["sources"]["PERP_REST"]
    source["last_event"] = time.time(); source["events"] = int(source["events"]) + 1; source["error"] = ""


def status() -> dict:
    age = time.time() - float(STATUS["last_event"]) if STATUS["last_event"] else None
    sources = {}
    for name, value in STATUS["sources"].items():
        source_age = time.time() - float(value["last_event"]) if value["last_event"] else None
        freshness_limit = 75 if name == "PERP_REST" else 10
        sources[name] = {**value, "age_seconds": source_age,
                         "healthy": bool(source_age is not None and source_age < freshness_limit)}
    degraded_sources = [name for name, value in sources.items() if not value["healthy"]]
    return {**STATUS, "sources": sources, "age_seconds": age,
            "healthy": bool(sources["SPOT"]["healthy"]),
            "complete": not degraded_sources,
            "degraded": bool(degraded_sources),
            "degraded_sources": degraded_sources,
            "derivatives_context": bool(sources["PERP"]["healthy"] or sources["PERP_REST"]["healthy"]
                                        or sources["BYBIT"]["healthy"] or sources["OKX"]["healthy"])}
