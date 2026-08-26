from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


SCHEMA = """
CREATE TABLE IF NOT EXISTS observations (
  id INTEGER PRIMARY KEY, observed_at TEXT NOT NULL, eth_price REAL NOT NULL,
  features_json TEXT NOT NULL, metrics_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS recommendations (
  id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, entry_price REAL NOT NULL,
  target_price REAL NOT NULL, score REAL NOT NULL, action TEXT NOT NULL,
  features_json TEXT NOT NULL, resolved INTEGER NOT NULL DEFAULT 0,
  outcome INTEGER, resolved_at TEXT, outcome_type TEXT,
  max_up_pct REAL, max_down_pct REAL, investigation TEXT,
  time_to_target_hours REAL, capital_lock_hours REAL,
  sample_kind TEXT NOT NULL DEFAULT 'SHADOW', telegram_sent INTEGER NOT NULL DEFAULT 0,
  lot_id INTEGER
);
CREATE TABLE IF NOT EXISTS lots (
  id INTEGER PRIMARY KEY, opened_at TEXT NOT NULL, entry_price REAL NOT NULL,
  amount_eth REAL NOT NULL, target_price REAL NOT NULL, closed_at TEXT, exit_price REAL,
  opened_at_estimated INTEGER NOT NULL DEFAULT 0,
  managed_capital INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS weights (feature TEXT PRIMARY KEY, weight REAL NOT NULL);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS episodes (
  id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  peak_price REAL NOT NULL, trough_price REAL NOT NULL, last_price REAL NOT NULL,
  state TEXT NOT NULL, depth_atr REAL NOT NULL, status TEXT NOT NULL DEFAULT 'OPEN',
  context_json TEXT NOT NULL DEFAULT '{}', closed_at TEXT
);
CREATE TABLE IF NOT EXISTS ai_reviews (
  id INTEGER PRIMARY KEY, episode_id INTEGER NOT NULL, requested_at TEXT NOT NULL,
  trigger TEXT NOT NULL, fingerprint TEXT NOT NULL UNIQUE, payload_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'PENDING', response_json TEXT, completed_at TEXT,
  resolved INTEGER NOT NULL DEFAULT 0, outcome TEXT, resolved_at TEXT,
  max_up_pct REAL, max_down_pct REAL,
  postmortem_status TEXT NOT NULL DEFAULT 'NONE', postmortem_json TEXT,
  postmortem_at TEXT,
  FOREIGN KEY(episode_id) REFERENCES episodes(id)
);
CREATE TABLE IF NOT EXISTS research_decisions (
  id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, protocol_version TEXT NOT NULL,
  policy TEXT NOT NULL, action TEXT NOT NULL, market_price REAL NOT NULL,
  reference_price REAL NOT NULL, suggested_usd REAL NOT NULL DEFAULT 0,
  features_json TEXT NOT NULL, metrics_json TEXT NOT NULL,
  resolved INTEGER NOT NULL DEFAULT 0, outcome_type TEXT,
  resolved_at TEXT, max_up_pct REAL, max_down_pct REAL, time_to_target_hours REAL
);
CREATE TABLE IF NOT EXISTS shadow_lots (
  id INTEGER PRIMARY KEY, protocol_version TEXT NOT NULL, policy TEXT NOT NULL,
  opened_at TEXT NOT NULL, entry_price REAL NOT NULL, usd REAL NOT NULL,
  target_price REAL NOT NULL, closed_at TEXT, exit_price REAL
);
CREATE TABLE IF NOT EXISTS research_equity (
  id INTEGER PRIMARY KEY, observed_at TEXT NOT NULL, protocol_version TEXT NOT NULL,
  policy TEXT NOT NULL, equity REAL NOT NULL, realized_profit REAL NOT NULL,
  deployed REAL NOT NULL, capital_hours REAL NOT NULL DEFAULT 0,
  UNIQUE(observed_at, protocol_version, policy)
);
CREATE TABLE IF NOT EXISTS research_hypotheses (
  id INTEGER PRIMARY KEY, protocol_version TEXT NOT NULL, hypothesis_key TEXT NOT NULL,
  title TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'COLLECTING',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, sample_count INTEGER NOT NULL DEFAULT 0,
  evidence_json TEXT NOT NULL DEFAULT '{}', UNIQUE(protocol_version, hypothesis_key)
);
CREATE TABLE IF NOT EXISTS research_ai_batches (
  id INTEGER PRIMARY KEY, protocol_version TEXT NOT NULL, requested_at TEXT NOT NULL,
  status TEXT NOT NULL, payload_json TEXT NOT NULL, response_json TEXT,
  error_text TEXT
);
CREATE TABLE IF NOT EXISTS research_entry_reviews (
  id INTEGER PRIMARY KEY, protocol_version TEXT NOT NULL,
  candidate_decision_id INTEGER NOT NULL UNIQUE, requested_at TEXT NOT NULL,
  policy TEXT NOT NULL, candidate_price REAL NOT NULL,
  decision TEXT NOT NULL, confidence REAL NOT NULL DEFAULT 0,
  payload_json TEXT NOT NULL, response_json TEXT NOT NULL,
  telegram_sent INTEGER NOT NULL DEFAULT 0,
  FOREIGN KEY(candidate_decision_id) REFERENCES research_decisions(id)
);
CREATE TABLE IF NOT EXISTS audit_blocks (
  id INTEGER PRIMARY KEY, protocol_version TEXT NOT NULL,
  started_at TEXT NOT NULL, ends_at TEXT NOT NULL, completed_at TEXT,
  status TEXT NOT NULL DEFAULT 'OPEN', start_price REAL NOT NULL, end_price REAL,
  UNIQUE(protocol_version, started_at)
);
CREATE TABLE IF NOT EXISTS audit_results (
  id INTEGER PRIMARY KEY, block_id INTEGER NOT NULL, policy TEXT NOT NULL,
  seed INTEGER, committed_capital REAL NOT NULL, terminal_equity REAL NOT NULL,
  net_return REAL NOT NULL, realized_pnl REAL NOT NULL, unrealized_pnl REAL NOT NULL,
  execution_cost REAL NOT NULL, entries INTEGER NOT NULL, completed_cycles INTEGER NOT NULL,
  peak_capital_at_risk REAL NOT NULL, capital_hours REAL NOT NULL,
  max_drawdown REAL NOT NULL, reconciliation_error REAL NOT NULL,
  UNIQUE(block_id, policy, seed), FOREIGN KEY(block_id) REFERENCES audit_blocks(id)
);
CREATE TABLE IF NOT EXISTS audit_ledger (
  id INTEGER PRIMARY KEY, block_id INTEGER NOT NULL, policy TEXT NOT NULL,
  seed INTEGER, occurred_at TEXT NOT NULL, event TEXT NOT NULL,
  cash REAL NOT NULL, inventory_eth REAL NOT NULL, mark_price REAL NOT NULL,
  realized_pnl REAL NOT NULL, fees REAL NOT NULL, equity REAL NOT NULL,
  FOREIGN KEY(block_id) REFERENCES audit_blocks(id)
);
"""


DEFAULT_WEIGHTS = {
    "pullback_depth": 0.45, "downside_deceleration": 0.80, "vwap_reclaim": 0.65,
    "trade_flow": 0.55, "book_support": 0.50, "oi_flush": 0.35,
    "funding_relief": 0.15, "btc_support": 0.25, "vol_opportunity": 0.20,
    "sp_support": 0.08, "vix_relief": 0.08, "yield_relief": 0.05,
    "news_sentiment": 0.05,
}


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(SCHEMA)
        self._migrate()
        self.connection.executemany(
            "INSERT OR IGNORE INTO weights(feature, weight) VALUES (?, ?)", DEFAULT_WEIGHTS.items()
        )
        self.connection.commit()

    def _migrate(self) -> None:
        columns = {row[1] for row in self.connection.execute("PRAGMA table_info(recommendations)")}
        for name, kind in (
            ("outcome_type", "TEXT"), ("max_up_pct", "REAL"),
            ("max_down_pct", "REAL"), ("investigation", "TEXT"),
            ("time_to_target_hours", "REAL"), ("capital_lock_hours", "REAL"),
            ("sample_kind", "TEXT NOT NULL DEFAULT 'SHADOW'"),
            ("telegram_sent", "INTEGER NOT NULL DEFAULT 0"), ("lot_id", "INTEGER"),
        ):
            if name not in columns:
                self.connection.execute(f"ALTER TABLE recommendations ADD COLUMN {name} {kind}")
        lot_columns = {row[1] for row in self.connection.execute("PRAGMA table_info(lots)")}
        if "opened_at_estimated" not in lot_columns:
            self.connection.execute("ALTER TABLE lots ADD COLUMN opened_at_estimated INTEGER NOT NULL DEFAULT 0")
        if "managed_capital" not in lot_columns:
            # Existing/demo lots remain tracked but are grandfathered outside the new pool.
            self.connection.execute("ALTER TABLE lots ADD COLUMN managed_capital INTEGER NOT NULL DEFAULT 0")
        review_columns = {row[1] for row in self.connection.execute("PRAGMA table_info(ai_reviews)")}
        for name, kind in (
            ("resolved", "INTEGER NOT NULL DEFAULT 0"), ("outcome", "TEXT"),
            ("resolved_at", "TEXT"), ("max_up_pct", "REAL"), ("max_down_pct", "REAL"),
            ("postmortem_status", "TEXT NOT NULL DEFAULT 'NONE'"),
            ("postmortem_json", "TEXT"), ("postmortem_at", "TEXT"),
        ):
            if name not in review_columns:
                self.connection.execute(f"ALTER TABLE ai_reviews ADD COLUMN {name} {kind}")
        self.connection.execute(
            "DELETE FROM weights WHERE feature IN ('rsi_discount','dip_24h','short_reversal',"
            "'oi_deleveraging','long_liq_capitulation')"
        )
        self.connection.commit()

    def weights(self) -> dict[str, float]:
        return {row["feature"]: row["weight"] for row in self.connection.execute("SELECT * FROM weights")}

    def record_observation(self, timestamp: datetime, price: float, features: dict, metrics: dict) -> None:
        self.connection.execute(
            "INSERT INTO observations(observed_at, eth_price, features_json, metrics_json) VALUES(?,?,?,?)",
            (timestamp.isoformat(), price, json.dumps(features), json.dumps(metrics)),
        )
        self.connection.commit()

    def record_recommendation(
        self, timestamp: datetime, price: float, target: float, score: float,
        action: str, features: dict, sample_kind: str | None = None,
        lot_id: int | None = None,
    ) -> int:
        kind = sample_kind or ("EXECUTED" if action == "EXECUTED_BUY" else "SIGNAL" if action.startswith(("BUY", "HARVEST")) else "SHADOW")
        cursor = self.connection.execute(
            "INSERT INTO recommendations(created_at,entry_price,target_price,score,action,features_json,sample_kind,lot_id) VALUES(?,?,?,?,?,?,?,?)",
            (timestamp.isoformat(), price, target, score, action, json.dumps(features), kind, lot_id),
        )
        self.connection.commit()
        return int(cursor.lastrowid)

    def mark_telegram_sent(self, recommendation_id: int) -> None:
        self.connection.execute("UPDATE recommendations SET telegram_sent=1 WHERE id=?", (recommendation_id,))
        self.connection.commit()

    def last_alert_time(self) -> datetime | None:
        row = self.connection.execute("SELECT created_at FROM recommendations WHERE action LIKE 'ADD%' ORDER BY id DESC LIMIT 1").fetchone()
        return datetime.fromisoformat(row[0]) if row else None

    def last_model_sample_time(self) -> datetime | None:
        row = self.connection.execute("SELECT created_at FROM recommendations ORDER BY id DESC LIMIT 1").fetchone()
        return datetime.fromisoformat(row[0]) if row else None

    def should_record_model_sample(self, now: datetime, minimum_minutes: int = 5) -> bool:
        last = self.last_model_sample_time()
        return last is None or (now - last).total_seconds() >= minimum_minutes * 60

    def add_lot(
        self, price: float, usd: float, target_pct: float,
        opened_at: datetime | None = None, opened_at_estimated: bool = False,
        closed_at: datetime | None = None, exit_price: float | None = None,
        managed_capital: bool = True,
    ) -> int:
        opened = opened_at or datetime.now(timezone.utc)
        cursor = self.connection.execute(
            "INSERT INTO lots(opened_at,entry_price,amount_eth,target_price,closed_at,exit_price,opened_at_estimated,managed_capital) VALUES(?,?,?,?,?,?,?,?)",
            (opened.isoformat(), price, usd / price, price * (1 + target_pct),
             closed_at.isoformat() if closed_at else None, exit_price, int(opened_at_estimated), int(managed_capital)),
        )
        self.connection.commit()
        latest = self.latest_observation()
        if latest and abs((datetime.now(timezone.utc) - opened).total_seconds()) <= 7200:
            features = json.loads(latest["features_json"])
            weights = self.weights()
            raw_score = -0.25 + sum(weights.get(name, 0.0) * float(value) for name, value in features.items())
            score = 100.0 / (1.0 + math.exp(-raw_score))
            self.record_recommendation(
                datetime.now(timezone.utc), price, price * (1 + target_pct), score,
                "EXECUTED_BUY", features, "EXECUTED", int(cursor.lastrowid),
            )
        return int(cursor.lastrowid)

    def update_lot(
        self, lot_id: int, price: float, usd: float, target_pct: float,
        opened_at: datetime, opened_at_estimated: bool,
        closed_at: datetime | None = None, exit_price: float | None = None,
    ) -> bool:
        cursor = self.connection.execute(
            "UPDATE lots SET opened_at=?,entry_price=?,amount_eth=?,target_price=?,closed_at=?,exit_price=?,opened_at_estimated=? WHERE id=?",
            (opened_at.isoformat(), price, usd / price, price * (1 + target_pct),
             closed_at.isoformat() if closed_at else None, exit_price, int(opened_at_estimated), lot_id),
        )
        self.connection.commit()
        return cursor.rowcount == 1

    def delete_lot(self, lot_id: int) -> bool:
        self.connection.execute("DELETE FROM recommendations WHERE lot_id=?", (lot_id,))
        cursor = self.connection.execute("DELETE FROM lots WHERE id=?", (lot_id,))
        self.connection.commit()
        return cursor.rowcount == 1

    def close_lot(self, lot_id: int, exit_price: float) -> bool:
        now = datetime.now(timezone.utc)
        cursor = self.connection.execute(
            "UPDATE lots SET closed_at=?, exit_price=? WHERE id=? AND closed_at IS NULL",
            (now.isoformat(), exit_price, lot_id),
        )
        if cursor.rowcount == 1:
            lot = self.connection.execute("SELECT * FROM lots WHERE id=?", (lot_id,)).fetchone()
            if lot:
                lock_hours = max(0.0, (now - datetime.fromisoformat(lot["opened_at"])).total_seconds() / 3600)
                cycled = exit_price >= float(lot["target_price"])
                self.connection.execute(
                    "UPDATE recommendations SET resolved=1,outcome=?,resolved_at=?,outcome_type=?,"
                    "time_to_target_hours=?,capital_lock_hours=?,investigation=? WHERE lot_id=?",
                    (int(cycled), now.isoformat(), "CASCADE_CYCLED" if cycled else "MANUAL_EARLY_EXIT",
                     lock_hours if cycled else None, lock_hours,
                     f"Layer closed after {lock_hours:.1f} hours at {(exit_price / float(lot['entry_price']) - 1):+.2%}.", lot_id),
                )
        self.connection.commit()
        return cursor.rowcount == 1

    def open_lots(self) -> list[sqlite3.Row]:
        return list(self.connection.execute("SELECT * FROM lots WHERE closed_at IS NULL ORDER BY opened_at"))

    def managed_open_lots(self) -> list[sqlite3.Row]:
        return list(self.connection.execute(
            "SELECT * FROM lots WHERE closed_at IS NULL AND managed_capital=1 ORDER BY opened_at"
        ))

    def all_lots(self) -> list[sqlite3.Row]:
        return list(self.connection.execute("SELECT * FROM lots ORDER BY opened_at DESC"))

    def observations(self, limit: int = 200) -> list[sqlite3.Row]:
        rows = self.connection.execute("SELECT * FROM observations ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return list(reversed(rows))

    def latest_observation(self) -> sqlite3.Row | None:
        return self.connection.execute("SELECT * FROM observations ORDER BY id DESC LIMIT 1").fetchone()

    def latest_recommendation(self) -> sqlite3.Row | None:
        return self.connection.execute("SELECT * FROM recommendations ORDER BY id DESC LIMIT 1").fetchone()

    def learning_summary(self, limit: int = 10, offset: int = 0) -> dict:
        row = self.connection.execute(
            "SELECT COUNT(*) samples, SUM(CASE WHEN resolved=1 THEN 1 ELSE 0 END) resolved, "
            "SUM(CASE WHEN resolved=1 AND outcome=1 THEN 1 ELSE 0 END) successes FROM recommendations"
        ).fetchone()
        resolved = int(row["resolved"] or 0)
        successes = int(row["successes"] or 0)
        weights = self.weights()
        recent = [dict(item) for item in self.connection.execute(
            "SELECT created_at,resolved_at,action,sample_kind,telegram_sent,entry_price,outcome_type,max_up_pct,max_down_pct,"
            "time_to_target_hours,capital_lock_hours,investigation "
            "FROM recommendations WHERE resolved=1 ORDER BY resolved_at DESC,id DESC LIMIT ? OFFSET ?",
            (max(1, min(50, limit)), max(0, offset)),
        )]
        counts = {item["outcome_type"]: int(item["count"]) for item in self.connection.execute(
            "SELECT outcome_type,COUNT(*) count FROM recommendations WHERE resolved=1 GROUP BY outcome_type"
        )}
        return {
            "samples": int(row["samples"] or 0), "resolved": resolved, "successes": successes,
            "success_rate": successes / resolved if resolved else None,
            "weights": dict(sorted(weights.items(), key=lambda item: abs(item[1]), reverse=True)),
            "outcomes": counts, "recent": recent, "page_offset": max(0, offset),
            "page_limit": max(1, min(50, limit)), "has_more": offset + len(recent) < resolved,
        }

    def cascade_profile(self) -> dict:
        rows = self.connection.execute(
            "SELECT outcome_type,capital_lock_hours FROM recommendations "
            "WHERE resolved=1 AND (action LIKE 'ADD%' OR action='EXECUTED_BUY') "
            "AND outcome_type IN ('CASCADE_CYCLED','CAPITAL_STILL_DEPLOYED')"
        ).fetchall()
        locks = sorted(float(row["capital_lock_hours"]) for row in rows if row["capital_lock_hours"] is not None)
        cycles = sum(row["outcome_type"] == "CASCADE_CYCLED" for row in rows)
        median_lock = locks[len(locks) // 2] if locks else None
        return {"samples": len(rows), "cycle_rate": cycles / len(rows) if rows else None,
                "median_lock_hours": median_lock}

    def reset_learning(self) -> None:
        self.connection.execute("DELETE FROM recommendations")
        self.connection.execute("DELETE FROM weights")
        self.connection.executemany("INSERT INTO weights(feature,weight) VALUES(?,?)", DEFAULT_WEIGHTS.items())
        self.connection.commit()

    def setting(self, key: str, default: str = "") -> str:
        row = self.connection.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return str(row[0]) if row else default

    def set_settings(self, values: dict[str, str]) -> None:
        self.connection.executemany(
            "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            values.items(),
        )
        self.connection.commit()

    def delete_settings(self, keys: list[str]) -> None:
        self.connection.executemany("DELETE FROM settings WHERE key=?", [(key,) for key in keys])
        self.connection.commit()

    def resolve_and_learn(self, now: datetime, outcome_hours: int, learning_rate: float = 0.08) -> int:
        cutoff = now.timestamp() - outcome_hours * 3600
        pending = self.connection.execute("SELECT * FROM recommendations WHERE resolved=0").fetchall()
        weights = self.weights()
        resolved = 0
        for row in pending:
            created = datetime.fromisoformat(row["created_at"])
            if created.timestamp() > cutoff:
                continue
            observations = self.connection.execute(
                "SELECT observed_at,eth_price FROM observations WHERE observed_at>=? AND observed_at<=? ORDER BY observed_at",
                (row["created_at"], datetime.fromtimestamp(created.timestamp() + outcome_hours * 3600, timezone.utc).isoformat()),
            ).fetchall()
            if not observations:
                continue
            prices = [float(item["eth_price"]) for item in observations]
            entry = float(row["entry_price"])
            features = json.loads(row["features_json"])
            # Cascade labels care about eventual layer completion. Drawdown before
            # the 5% target is inventory duration, not an automatic failed trade.
            target_index = next((i for i, price in enumerate(prices) if price >= row["target_price"]), None)
            harvest_like = row["action"].startswith("HARVEST")
            add_like = row["action"].startswith("ADD") or row["action"] == "EXECUTED_BUY"
            block_like = row["action"].startswith("BLOCK")
            future_drop = min(prices) <= entry * 0.99
            if add_like:
                outcome = int(target_index is not None)
                outcome_type = "CASCADE_CYCLED" if outcome else "CAPITAL_STILL_DEPLOYED"
            elif block_like:
                outcome = int(target_index is None)
                outcome_type = "DEFENSIVE_SKIP" if outcome else "SKIPPED_PROFITABLE_LAYER"
            elif harvest_like:
                outcome = int(future_drop)
                outcome_type = "TIMELY_HARVEST" if outcome else "EARLY_HARVEST"
            else:
                outcome = int(target_index is None)
                outcome_type = "UNSCOPED_SAMPLE"
            prediction = max(0.01, min(0.99, row["score"] / 100.0))
            error = outcome - prediction
            contributions = sorted(
                ((name, weights.get(name, 0.0) * float(value)) for name, value in features.items()),
                key=lambda item: abs(item[1]), reverse=True,
            )[:3]
            factor_text = ", ".join(f"{name.replace('_', ' ')} {value:+.2f}" for name, value in contributions)
            max_up = max(prices) / entry - 1.0
            max_down = min(prices) / entry - 1.0
            investigation = (
                f"{outcome_type.replace('_', ' ').title()}. Intraday MFE {max_up:+.2%}, "
                f"MAE {max_down:+.2%}; largest contributions: {factor_text}."
            )
            time_to_target = ((datetime.fromisoformat(observations[target_index]["observed_at"]) - created).total_seconds() / 3600
                              if target_index is not None else None)
            capital_lock = min(outcome_hours, max(0.0, (now - created).total_seconds() / 3600))
            # Open inventory is unresolved economically; do not teach the model
            # that temporary drawdown is failure.
            if outcome_type != "CAPITAL_STILL_DEPLOYED":
                for name, value in features.items():
                    if name in weights:
                        weights[name] = max(-2.0, min(2.0, weights[name] + learning_rate * error * float(value)))
            self.connection.execute(
                "UPDATE recommendations SET resolved=1,outcome=?,resolved_at=?,outcome_type=?,max_up_pct=?,max_down_pct=?,"
                "time_to_target_hours=?,capital_lock_hours=?,investigation=? WHERE id=?",
                (outcome, now.isoformat(), outcome_type, max_up, max_down, time_to_target, capital_lock,
                 investigation, row["id"]),
            )
            resolved += 1
        self.connection.executemany("UPDATE weights SET weight=? WHERE feature=?", [(value, name) for name, value in weights.items()])
        self.connection.commit()
        return resolved
