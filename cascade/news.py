from __future__ import annotations

import hashlib
import html
import re
import sqlite3
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from defusedxml import ElementTree as ET


NEWS_DB = Path("data/news.db")
SCHEMA = """
CREATE TABLE IF NOT EXISTS news_items(
  fingerprint TEXT PRIMARY KEY, published_at TEXT NOT NULL, fetched_at TEXT NOT NULL,
  title TEXT NOT NULL, source TEXT, category TEXT NOT NULL, relevance REAL NOT NULL,
  severity REAL NOT NULL, direction REAL NOT NULL, url TEXT
);
CREATE INDEX IF NOT EXISTS idx_news_published ON news_items(published_at);
"""

CATEGORIES = {
    "security": (0.95, ("hack", "exploit", "breach", "drain", "vulnerability", "stolen")),
    "network": (0.85, ("outage", "halt", "fork", "upgrade", "pectra", "validator", "mainnet")),
    "regulation": (0.80, ("sec ", "regulator", "lawsuit", "ban", "legislation", "court", "approval")),
    "institutional": (0.70, ("etf", "treasury", "inflow", "outflow", "institutional", "staking")),
    "exchange": (0.75, ("exchange", "coinbase", "binance", "kraken", "bybit", "okx", "liquidation")),
    "macro": (0.55, ("federal reserve", "fed ", "inflation", "cpi", "rates", "tariff", "recession")),
}
ETH_TERMS = ("ethereum", " ether ", " eth ", "eth-", "vitalik", "staking", "layer 2", "l2")
POSITIVE = ("approval", "inflow", "launch", "adoption", "upgrade successful", "record demand", "rally")
NEGATIVE = ("hack", "exploit", "outflow", "ban", "lawsuit", "outage", "selloff", "stolen", "liquidation")


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", value or ""))).strip()


def _published(item: ET.Element, now: datetime) -> datetime:
    raw = item.findtext("pubDate") or item.findtext("{http://purl.org/dc/elements/1.1/}date") or ""
    try:
        value = parsedate_to_datetime(raw)
        return value.replace(tzinfo=value.tzinfo or timezone.utc).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return now


def analyze(xml_bytes: bytes, now: datetime | None = None, path: Path = NEWS_DB) -> dict:
    now = now or datetime.now(timezone.utc)
    root = ET.fromstring(xml_bytes)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.executescript(SCHEMA)
    fresh = 0
    try:
        for item in root.findall(".//item")[:50]:
            title = _clean(item.findtext("title", ""))
            description = _clean(item.findtext("description", ""))
            link = _clean(item.findtext("link", ""))
            source = _clean(item.findtext("source", ""))
            text = f" {title} {description} ".lower()
            relevance = 1.0 if any(term in text for term in ETH_TERMS) else 0.35 if any(term in text for term in ("bitcoin", "crypto", "defi")) else 0.10
            category, base = "general", 0.25
            for candidate, (severity, terms) in CATEGORIES.items():
                if any(term in text for term in terms) and severity > base:
                    category, base = candidate, severity
            positive = sum(term in text for term in POSITIVE)
            negative = sum(term in text for term in NEGATIVE)
            direction = max(-1.0, min(1.0, (positive - negative) / max(1, positive + negative)))
            published = _published(item, now)
            fingerprint = hashlib.sha256((link or f"{published.isoformat()}|{title}").encode()).hexdigest()
            cursor = connection.execute(
                "INSERT OR IGNORE INTO news_items VALUES(?,?,?,?,?,?,?,?,?,?)",
                (fingerprint, published.isoformat(), now.isoformat(), title, source, category,
                 relevance, base * relevance, direction, link),
            )
            fresh += int(cursor.rowcount > 0)
        connection.commit()
        rows = connection.execute(
            "SELECT * FROM news_items ORDER BY published_at DESC LIMIT 100"
        ).fetchall()
    finally:
        connection.close()
    # SQLite compares ISO text; retain a defensive Python timestamp filter as feeds vary.
    parsed = []
    for row in rows:
        try:
            age_hours = max(0.0, (now - datetime.fromisoformat(row[1])).total_seconds() / 3600)
        except ValueError:
            continue
        if age_hours <= 24:
            decay = 0.5 ** (age_hours / 4.0)
            parsed.append((row, decay))
    risk = max((float(row[7]) * decay for row, decay in parsed), default=0.0)
    weighted = sum(float(row[7]) * decay for row, decay in parsed)
    bias = sum(float(row[8]) * float(row[7]) * decay for row, decay in parsed) / max(1e-9, weighted)
    high = [{"title": row[3], "category": row[5], "severity": round(float(row[7]) * decay, 3),
             "published_at": row[1]} for row, decay in parsed if float(row[7]) * decay >= 0.45][:5]
    return {"items_24h": len(parsed), "fresh_items": fresh, "event_risk": risk,
            "directional_bias": bias if parsed else 0.0, "high_impact": high}
