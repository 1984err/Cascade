from __future__ import annotations

import csv
import io
import json
import math
import ipaddress
import socket
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed


USER_AGENT = "CASCADE/0.1 market monitor"
ALLOWED_HTTP_HOSTS = {
    "api.binance.com", "api1.binance.com", "api2.binance.com",
    "data-api.binance.vision", "fapi.binance.com", "api.bybit.com",
    "www.okx.com", "api.stlouisfed.org", "fred.stlouisfed.org",
}


def _get(url: str, timeout: int = 15) -> bytes:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HTTP_HOSTS:
        raise ValueError("Market data URL is not an approved HTTPS endpoint")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # nosec B310: scheme and host allowlisted above
        return response.read()


def _json(url: str) -> object:
    return json.loads(_get(url))


@dataclass
class MarketSnapshot:
    timestamp: datetime
    eth_price: float
    features: dict[str, float]
    metrics: dict[str, float | str | None] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def _closes(symbol: str, interval: str = "1h", limit: int = 200) -> list[float]:
    query = urllib.parse.urlencode({"symbol": symbol, "interval": interval, "limit": limit})
    error: Exception | None = None
    for host in ("api.binance.com", "api1.binance.com", "api2.binance.com", "data-api.binance.vision"):
        try:
            data = _json(f"https://{host}/api/v3/klines?{query}")
            return [float(row[4]) for row in data]  # type: ignore[index]
        except Exception as exc:
            error = exc
    raise RuntimeError("All Binance public market-data hosts are unavailable") from error


def _binance_spot(path: str, params: dict[str, str | int]) -> object:
    query = urllib.parse.urlencode(params)
    error: Exception | None = None
    for host in ("api.binance.com", "api1.binance.com", "api2.binance.com", "data-api.binance.vision"):
        try:
            return _json(f"https://{host}{path}?{query}")
        except Exception as exc:
            error = exc
    raise RuntimeError("Binance spot data unavailable") from error


def _clip(value: float) -> float:
    return max(-1.0, min(1.0, value))


def _microstructure() -> tuple[dict[str, float], dict[str, float], list[str]]:
    """Collect the short-horizon inputs that drive the active state machine."""
    warnings: list[str] = []
    rows = _binance_spot("/api/v3/klines", {"symbol": "ETHUSDT", "interval": "1m", "limit": 90})
    btc_rows = _binance_spot("/api/v3/klines", {"symbol": "BTCUSDT", "interval": "1m", "limit": 90})
    candles = [[float(value) for value in (row[1], row[2], row[3], row[4], row[5])] for row in rows]  # type: ignore[index]
    opens, highs, lows, closes, volumes = map(list, zip(*candles))
    true_ranges = [max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])) for i in range(1, len(closes))]
    atr = sum(true_ranges[-14:]) / 14
    atr_pct = atr / closes[-1]
    typical = [(highs[i] + lows[i] + closes[i]) / 3 for i in range(len(closes))]
    vwap = sum(p * v for p, v in zip(typical[-20:], volumes[-20:])) / max(1e-9, sum(volumes[-20:]))
    prior_vwap = sum(p * v for p, v in zip(typical[-21:-1], volumes[-21:-1])) / max(1e-9, sum(volumes[-21:-1]))
    velocity_5m = closes[-1] / closes[-6] - 1
    previous_velocity = closes[-6] / closes[-11] - 1
    deceleration = _clip((velocity_5m - previous_velocity) / max(atr_pct * 2, 0.001))
    vwap_distance = closes[-1] / vwap - 1
    pullback_depth = _clip(-vwap_distance / max(atr_pct * 2, 0.001))
    reclaim = 1.0 if closes[-1] > vwap and closes[-2] <= prior_vwap else _clip(vwap_distance / max(atr_pct, 0.001))

    trade_flow = book_support = 0.0
    try:
        trades = _binance_spot("/api/v3/aggTrades", {"symbol": "ETHUSDT", "limit": 750})
        buy = sum(float(item["q"]) for item in trades if not item["m"])  # type: ignore[index]
        sell = sum(float(item["q"]) for item in trades if item["m"])  # type: ignore[index]
        trade_flow = (buy - sell) / max(1e-9, buy + sell)
    except Exception as exc:
        warnings.append(f"trade flow unavailable: {exc.__class__.__name__}")
    try:
        depth = _binance_spot("/api/v3/depth", {"symbol": "ETHUSDT", "limit": 100})
        bids = sum(float(price) * float(qty) for price, qty in depth["bids"][:30])  # type: ignore[index]
        asks = sum(float(price) * float(qty) for price, qty in depth["asks"][:30])  # type: ignore[index]
        book_support = (bids - asks) / max(1e-9, bids + asks)
    except Exception as exc:
        warnings.append(f"order book unavailable: {exc.__class__.__name__}")

    oi_flush = funding_relief = 0.0
    funding = basis = oi_change = 0.0
    try:
        premium = _json("https://fapi.binance.com/fapi/v1/premiumIndex?symbol=ETHUSDT")
        funding = float(premium["lastFundingRate"])  # type: ignore[index]
        basis = float(premium["markPrice"]) / float(premium["indexPrice"]) - 1  # type: ignore[index]
        funding_relief = _clip(-funding / 0.0003)
        oi = _json("https://fapi.binance.com/futures/data/openInterestHist?symbol=ETHUSDT&period=5m&limit=12")
        oi_values = [float(item["sumOpenInterestValue"]) for item in oi]  # type: ignore[index]
        oi_change = oi_values[-1] / oi_values[-4] - 1 if len(oi_values) >= 4 else 0.0
        oi_flush = _clip(-oi_change / 0.025)
    except Exception as exc:
        warnings.append(f"Binance futures context unavailable: {exc.__class__.__name__}")

    cross_prices: list[float] = []
    for name, url, extractor in (
        ("Bybit", "https://api.bybit.com/v5/market/tickers?category=spot&symbol=ETHUSDT", lambda p: p["result"]["list"][0]["lastPrice"]),
        ("OKX", "https://www.okx.com/api/v5/market/ticker?instId=ETH-USDT", lambda p: p["data"][0]["last"]),
    ):
        try:
            cross_prices.append(float(extractor(_json(url))))
        except Exception as exc:
            warnings.append(f"{name} confirmation unavailable: {exc.__class__.__name__}")
    dispersion = max([closes[-1], *cross_prices]) / min([closes[-1], *cross_prices]) - 1 if cross_prices else 0.0
    metrics = {
        "eth_price": closes[-1], "atr_1m": atr, "atr_pct": atr_pct, "vwap_20m": vwap,
        "vwap_distance_pct": vwap_distance, "downside_velocity_5m": velocity_5m,
        "previous_velocity_5m": previous_velocity, "trade_flow_imbalance": trade_flow,
        "book_imbalance": book_support, "binance_funding_rate": funding,
        "perp_basis_pct": basis, "oi_change_15m": oi_change,
        "cross_exchange_dispersion": dispersion, "exchange_confirmations": len(cross_prices) + 1,
    }
    try:
        from .quant import MODEL_PATH, predict, rows_to_frame
        prediction = predict(rows_to_frame(rows), rows_to_frame(btc_rows), MODEL_PATH)
        if prediction:
            metrics.update({
                "quant_probability": prediction.probability,
                "quant_threshold": prediction.threshold,
                "quant_expected_value": prediction.expected_value,
                "quant_validated": int(prediction.validated),
                "quant_test_auc": prediction.test_auc,
                "quant_analog_win_rate": prediction.analog_win_rate,
                "quant_analog_count": prediction.analog_count,
            })
    except Exception as exc:
        warnings.append(f"quant model unavailable: {exc.__class__.__name__}")
    features = {
        "pullback_depth": pullback_depth, "downside_deceleration": deceleration,
        "vwap_reclaim": reclaim, "trade_flow": trade_flow, "book_support": book_support,
        "oi_flush": oi_flush, "funding_relief": funding_relief,
    }
    return metrics, features, warnings


def _rsi(values: list[float], period: int = 14) -> float:
    changes = [b - a for a, b in zip(values[-period - 1 : -1], values[-period:])]
    gains = sum(max(change, 0) for change in changes) / period
    losses = sum(max(-change, 0) for change in changes) / period
    if losses == 0:
        return 100.0
    return 100.0 - 100.0 / (1.0 + gains / losses)


def _return(values: list[float], periods: int) -> float:
    return values[-1] / values[-1 - periods] - 1.0


def _realized_vol(values: list[float], periods: int = 24) -> float:
    sample = values[-periods - 1 :]
    returns = [math.log(b / a) for a, b in zip(sample, sample[1:])]
    mean = sum(returns) / len(returns)
    variance = sum((value - mean) ** 2 for value in returns) / max(1, len(returns) - 1)
    return math.sqrt(variance) * math.sqrt(24 * 365)


def _zscore_latest(values: list[float]) -> float:
    if len(values) < 8:
        return 0.0
    history = values[:-1]
    mean = sum(history) / len(history)
    variance = sum((value - mean) ** 2 for value in history) / max(1, len(history) - 1)
    deviation = math.sqrt(variance)
    if deviation > 0:
        return (values[-1] - mean) / deviation
    return math.copysign(3.0, values[-1] - mean) if values[-1] != mean else 0.0


def _thresholded_z(zscore: float, threshold: float = 1.25, ceiling: float = 3.0) -> float:
    if abs(zscore) < threshold:
        return 0.0
    scaled = (abs(zscore) - threshold) / max(0.01, ceiling - threshold)
    return math.copysign(min(1.0, scaled), zscore)


def _fred_latest(series_id: str, api_key: str = "") -> tuple[float, float] | None:
    if api_key:
        query = urllib.parse.urlencode({
            "series_id": series_id, "api_key": api_key, "file_type": "json",
            "sort_order": "desc", "limit": 8,
        })
        payload = _json(f"https://api.stlouisfed.org/fred/series/observations?{query}")
        values = [float(row["value"]) for row in payload["observations"] if row["value"] != "."]  # type: ignore[index]
        values.reverse()
    else:
        start = (datetime.now(timezone.utc) - timedelta(days=21)).date().isoformat()
        text = _get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd={start}").decode()
        rows = list(csv.reader(io.StringIO(text)))[1:]
        values = [float(row[1]) for row in rows[-15:] if len(row) > 1 and row[1] not in ("", ".")]
    if len(values) < 2:
        return None
    baseline = values[-6] if len(values) >= 6 else values[0]
    return values[-1], values[-1] / baseline - 1.0


def _news_sentiment(url: str) -> tuple[float, int]:
    if not url:
        return 0.0, 0
    from .news import analyze
    result = analyze(_get_news(url))
    return float(result["directional_bias"]), int(result["items_24h"])


def _news_context(url: str) -> dict:
    if not url:
        return {"items_24h": 0, "fresh_items": 0, "event_risk": 0.0,
                "directional_bias": 0.0, "high_impact": []}
    from .news import analyze
    return analyze(_get_news(url))


def _validate_news_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("News RSS must use a public HTTPS URL without embedded credentials")
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)}
    except socket.gaierror as exc:
        raise ValueError("News RSS hostname could not be resolved") from exc
    for value in addresses:
        address = ipaddress.ip_address(value)
        if not address.is_global:
            raise ValueError("News RSS must not resolve to a private, local, or reserved address")
    return url


class _SafeNewsRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, _validate_news_url(newurl))


def _get_news(url: str, timeout: int = 15) -> bytes:
    safe_url = _validate_news_url(url)
    request = urllib.request.Request(safe_url, headers={"User-Agent": USER_AGENT})
    opener = urllib.request.build_opener(_SafeNewsRedirect())
    with opener.open(request, timeout=timeout) as response:
        return response.read(2_000_001)[:2_000_000]


def collect_snapshot(fred_api_key: str = "", news_rss_url: str = "") -> MarketSnapshot:
    eth = _closes("ETHUSDT")
    btc = _closes("BTCUSDT")
    micro_metrics, micro_features, micro_warnings = _microstructure()
    metrics: dict[str, float | str | None] = {
        "eth_price": eth[-1], "eth_rsi_14h": _rsi(eth), "eth_return_6h": _return(eth, 6),
        "eth_return_24h": _return(eth, 24), "eth_vol_annualized": _realized_vol(eth),
        "btc_return_24h": _return(btc, 24),
        **micro_metrics,
    }
    warnings: list[str] = micro_warnings
    macro: dict[str, tuple[float, float] | None] = {}
    series_map = {"sp500": "SP500", "vix": "VIXCLS", "us10y": "DGS10"}
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {pool.submit(_fred_latest, series, fred_api_key): name for name, series in series_map.items()}
        for future in as_completed(futures):
            name = futures[future]
            try:
                macro[name] = future.result()
                if macro[name]:
                    metrics[name], metrics[f"{name}_5d_change"] = macro[name]
            except Exception as exc:
                warnings.append(f"{name} unavailable: {exc.__class__.__name__}")
    try:
        news = _news_context(news_rss_url)
        news_score, news_count = float(news["directional_bias"]), int(news["items_24h"])
    except Exception as exc:
        news_score, news_count = 0.0, 0
        warnings.append(f"news unavailable: {exc.__class__.__name__}")
    metrics["news_sentiment"] = news_score
    metrics["news_items"] = news_count
    metrics["news_fresh_items"] = int(news.get("fresh_items", 0)) if 'news' in locals() else 0
    metrics["news_event_risk"] = float(news.get("event_risk", 0)) if 'news' in locals() else 0.0
    metrics["news_high_impact"] = news.get("high_impact", []) if 'news' in locals() else []

    btc_support = max(-1.0, min(1.0, float(metrics["btc_return_24h"]) / 0.04))
    vol_opportunity = max(-1.0, min(1.0, (float(metrics["eth_vol_annualized"]) - 0.45) / 0.55))
    sp_support = max(-1.0, min(1.0, (macro.get("sp500") or (0, 0))[1] / 0.025))
    vix_relief = max(-1.0, min(1.0, -(macro.get("vix") or (0, 0))[1] / 0.20))
    yield_relief = max(-1.0, min(1.0, -(macro.get("us10y") or (0, 0))[1] / 0.08))
    features = {
        **micro_features,
        "btc_support": btc_support, "vol_opportunity": vol_opportunity, "sp_support": sp_support,
        "vix_relief": vix_relief, "yield_relief": yield_relief, "news_sentiment": news_score,
        "oi_flush": micro_features["oi_flush"],
        "funding_relief": micro_features["funding_relief"],
    }
    return MarketSnapshot(datetime.now(timezone.utc), eth[-1], features, metrics, warnings)
