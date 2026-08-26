from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class StrategyConfig:
    total_capital_usd: float = 2000.0
    # All dedicated capital is deployable.  The allocator can retain runway for
    # deeper rungs, but there is no permanently excluded cash reserve.
    protected_reserve_usd: float = 0.0
    base_lot_usd: float = 75.0
    min_lot_usd: float = 50.0
    max_lot_usd: float = 250.0
    take_profit_pct: float = 0.05
    harvest_min_pct: float = 0.004
    harvest_atr_multiple: float = 0.80
    min_drop_from_last_buy_pct: float = 0.015
    historical_rung_prior_pct: float = 0.03
    ladder_atr_multiple: float = 2.00
    max_rung_spacing_pct: float = 0.04
    lot_step_usd: float = 25.0
    min_remaining_slots: int = 16
    anchor_lookback_observations: int = 360
    alert_score: float = 65.0
    strong_alert_score: float = 78.0
    cooldown_minutes: int = 20
    outcome_hours: int = 72
    max_open_lots: int = 20


@dataclass
class AppConfig:
    db_path: Path = Path("data/cascade.db")
    poll_minutes: int = 1
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    telegram_token: str = ""
    telegram_chat_id: str = ""
    fred_api_key: str = ""
    news_rss_url: str = ""
    hermes_command: str = ""


def load_config(path: str | Path = "config.toml") -> AppConfig:
    raw: dict = {}
    config_path = Path(path)
    if config_path.exists():
        with config_path.open("rb") as handle:
            raw = tomllib.load(handle)
    strategy = StrategyConfig(**raw.get("strategy", {}))
    telegram = raw.get("telegram", {})
    data = raw.get("data", {})
    hermes = raw.get("hermes", {})
    return AppConfig(
        db_path=Path(raw.get("db_path", "data/cascade.db")),
        poll_minutes=int(raw.get("poll_minutes", 1)),
        strategy=strategy,
        telegram_token=os.getenv("TELEGRAM_BOT_TOKEN", telegram.get("bot_token", "")),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", telegram.get("chat_id", "")),
        fred_api_key=os.getenv("FRED_API_KEY", data.get("fred_api_key", "")),
        news_rss_url=data.get("news_rss_url", ""),
        hermes_command=hermes.get("command", ""),
    )
