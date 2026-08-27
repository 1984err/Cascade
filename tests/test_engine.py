import tempfile
import unittest
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cascade.config import AppConfig, StrategyConfig
from cascade.audit import observe as observe_audit, summary as audit_summary
from cascade.engine import decide
from cascade import episodes
from cascade.episodes import _json_from_output, complete_review, is_actionable_entry, resolve_reviews
from cascade.market import (MarketSnapshot, _realized_vol, _rsi, _thresholded_z,
                            _validate_news_url, _zscore_latest)
from cascade.news import analyze as analyze_news
from cascade.store import Store
from cascade.research import observe as observe_research, summary as research_summary
from cascade.research_v2 import (guidance as lab_guidance, observe as observe_lab,
                                 maybe_hermes_batch, review_entry_candidate,
                                 summary as lab_summary)
from cascade.controller import decide as controller_decide
from cascade.web import _harvest_cooling, _portfolio


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "test.db")
        self.config = AppConfig(db_path=Path(self.tmp.name) / "test.db", strategy=StrategyConfig(alert_score=60))

    def tearDown(self):
        self.store.connection.close()
        self.tmp.cleanup()

    def quant_snapshot(self, probability=0.78, threshold=0.62, expected=0.001, validated=1):
        return MarketSnapshot(datetime.now(timezone.utc), 2000, {}, {
            "atr_pct": 0.004, "quant_probability": probability,
            "quant_threshold": threshold, "quant_expected_value": expected,
            "quant_validated": validated, "quant_test_auc": 0.61,
            "quant_analog_win_rate": 0.70, "quant_analog_count": 50,
        })

    def crossed_rung_snapshot(self, **metrics):
        now = datetime.now(timezone.utc)
        self.store.record_observation(now - timedelta(minutes=10), 2100, {}, {})
        base = {"atr_pct": 0.004, "downside_velocity_5m": -0.002,
                "previous_velocity_5m": -0.002, "trade_flow_imbalance": 0,
                "book_imbalance": 0, "btc_return_24h": 0,
                "news_event_risk": 0, "news_sentiment": 0}
        base.update(metrics)
        return MarketSnapshot(now, 2000, {}, base)

    def test_crossed_rung_adds_without_demanding_perfect_confirmation(self):
        snapshot = self.crossed_rung_snapshot()
        decision = decide(snapshot, self.store, self.config)
        self.assertTrue(decision.action.startswith("ADD"))
        self.assertEqual(decision.phase, "CASCADE DEPLOYMENT")
        self.assertGreaterEqual(decision.suggested_usd, 50)
        self.assertLessEqual(decision.suggested_usd, 250)

    def test_two_independent_danger_signals_veto_only_that_rung(self):
        decision = decide(self.crossed_rung_snapshot(
            downside_velocity_5m=-0.01, previous_velocity_5m=-0.005,
            btc_return_24h=-0.08), self.store, self.config)
        self.assertTrue(decision.action.startswith("BLOCK — EXCEPTIONAL"))
        self.assertEqual(decision.suggested_usd, 0)

    def test_legacy_lot_does_not_consume_managed_pool_or_spacing(self):
        self.store.add_lot(2200, 1000, 0.05, managed_capital=False)
        decision = decide(self.crossed_rung_snapshot(), self.store, self.config)
        self.assertTrue(decision.action.startswith("ADD"))
        self.assertGreaterEqual(decision.suggested_usd, 50)

    def test_full_dedicated_pool_blocks_only_when_deployed(self):
        for _ in range(8):
            self.store.add_lot(2100, 250, 0.05)
        decision = decide(self.crossed_rung_snapshot(), self.store, self.config)
        self.assertTrue(decision.action.startswith("BLOCK"))
        self.assertEqual(decision.suggested_usd, 0)
        self.assertTrue(any("dedicated capital or layer limit" in reason for reason in decision.reasons))

    def test_target_ready_legacy_lot_does_not_block_new_entry(self):
        self.store.add_lot(1900, 100, 0.05, managed_capital=False)
        decision = decide(self.crossed_rung_snapshot(), self.store, self.config)
        self.assertTrue(decision.action.startswith("ADD"))

    def test_fast_completed_layers_make_future_rung_less_conservative(self):
        old = datetime.now(timezone.utc) - timedelta(days=10)
        for index in range(5):
            rec_id = self.store.record_recommendation(old + timedelta(hours=index), 100, 105, 80,
                                                      "ADD — DIP RUNG", {})
            self.store.connection.execute(
                "UPDATE recommendations SET resolved=1,outcome=1,outcome_type='CASCADE_CYCLED',capital_lock_hours=10 WHERE id=?",
                (rec_id,),
            )
        self.store.connection.commit()
        decision = decide(self.crossed_rung_snapshot(), self.store, self.config)
        self.assertTrue(decision.action.startswith("ADD"))
        self.assertEqual(decision.suggested_usd, 100)

    def test_harvest_zone_is_silent_during_strong_continuation(self):
        snapshot = MarketSnapshot(datetime.now(timezone.utc), 2500, {}, {
            "atr_pct": 0.002, "downside_velocity_5m": 0.006,
            "vwap_distance_pct": 0.008, "trade_flow_imbalance": 0.45,
            "book_imbalance": 0.30,
        })
        cooling, reasons = _harvest_cooling(snapshot)
        self.assertFalse(cooling)
        self.assertEqual(reasons, [])

    def test_harvest_requires_price_break_and_broad_confirmation(self):
        snapshot = MarketSnapshot(datetime.now(timezone.utc), 2500, {}, {
            "atr_pct": 0.002, "downside_velocity_5m": -0.004,
            "vwap_distance_pct": -0.003, "trade_flow_imbalance": -0.35,
            "book_imbalance": -0.25,
        })
        cooling, reasons = _harvest_cooling(snapshot)
        self.assertTrue(cooling)
        self.assertGreaterEqual(len(reasons), 3)

    def test_indicators(self):
        self.assertGreater(_rsi(list(range(1, 30))), 99)
        self.assertGreaterEqual(_realized_vol([100, 101, 99, 102, 98, 103] * 5), 0)
        self.assertEqual(_thresholded_z(1.0), 0.0)
        self.assertGreater(_thresholded_z(2.0), 0.0)
        self.assertGreater(_zscore_latest([1] * 10 + [10]), 1.25)

    def test_learning_classifies_missed_and_collapsed_moves(self):
        now = datetime.now(timezone.utc)
        created = now - timedelta(hours=80)
        features = {name: 0.5 for name in self.store.weights()}
        self.store.record_recommendation(created, 100, 105, 45, "BLOCK — EXCEPTIONAL DOWNSIDE", features)
        self.store.record_recommendation(created + timedelta(minutes=1), 110, 115.5, 70, "ADD — DIP RUNG", features)
        self.store.record_observation(created + timedelta(hours=1), 106, features, {})
        self.store.record_observation(created + timedelta(hours=2), 100, features, {})
        self.assertEqual(self.store.resolve_and_learn(now, 72), 2)
        outcomes = self.store.learning_summary()["outcomes"]
        self.assertEqual(outcomes["SKIPPED_PROFITABLE_LAYER"], 1)
        self.assertEqual(outcomes["CAPITAL_STILL_DEPLOYED"], 1)

    def test_historical_closed_trade_can_be_edited_and_deleted(self):
        opened = datetime(2026, 1, 1, tzinfo=timezone.utc)
        closed = datetime(2026, 1, 5, tzinfo=timezone.utc)
        lot_id = self.store.add_lot(2000, 50, 0.05, opened, True, closed, 2100)
        lot = dict(self.store.all_lots()[0])
        self.assertEqual(lot["opened_at_estimated"], 1)
        self.assertIsNotNone(lot["closed_at"])
        self.assertTrue(self.store.update_lot(lot_id, 2050, 75, 0.05, opened, True, closed, 2200))
        self.assertAlmostEqual(dict(self.store.all_lots()[0])["entry_price"], 2050)
        self.assertTrue(self.store.delete_lot(lot_id))
        self.assertEqual(self.store.all_lots(), [])

    def test_saved_data_source_can_be_removed(self):
        self.store.set_settings({"news_rss_url": "https://example.com/feed.xml"})
        self.assertTrue(self.store.setting("news_rss_url"))
        self.store.delete_settings(["news_rss_url"])
        self.assertEqual(self.store.setting("news_rss_url"), "")

    def test_portfolio_reports_overall_gain(self):
        lot_id = self.store.add_lot(100, 100, 0.05)
        self.store.close_lot(lot_id, 110)
        portfolio = _portfolio(self.store, 110)
        self.assertAlmostEqual(portfolio["total_pnl"], 10)
        self.assertAlmostEqual(portfolio["project_return"], 0.10)

    def test_recorded_trade_is_identified_and_removed_with_lot(self):
        now = datetime.now(timezone.utc)
        features = {name: 0.0 for name in self.store.weights()}
        self.store.record_observation(now, 100, features, {})
        lot_id = self.store.add_lot(100, 100, 0.05)
        row = self.store.connection.execute("SELECT sample_kind,lot_id FROM recommendations").fetchone()
        self.assertEqual(row["sample_kind"], "EXECUTED")
        self.assertEqual(row["lot_id"], lot_id)
        self.store.delete_lot(lot_id)
        self.assertEqual(self.store.connection.execute("SELECT COUNT(*) FROM recommendations").fetchone()[0], 0)

    def test_completed_ai_pullback_review_is_scored_from_future_path(self):
        now = datetime.now(timezone.utc)
        requested = now - timedelta(minutes=10)
        cursor = self.store.connection.execute(
            "INSERT INTO episodes(started_at,updated_at,peak_price,trough_price,last_price,state,depth_atr,context_json) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (requested.isoformat(), requested.isoformat(), 101, 98, 100, "RECOVERING", 3, "{}"),
        )
        episode_id = cursor.lastrowid
        review = self.store.connection.execute(
            "INSERT INTO ai_reviews(episode_id,requested_at,trigger,fingerprint,payload_json) VALUES(?,?,?,?,?)",
            (episode_id, requested.isoformat(), "STATE_CHANGED", "test-review", json.dumps({"price": 100})),
        ).lastrowid
        self.store.connection.commit()
        complete_review(self.store, review, {
            "decision": "ADD_AS_PLANNED", "profit_barrier_pct": 0.004,
            "adverse_barrier_pct": 0.006,
        })
        event_db = Path(self.tmp.name) / "events.db"
        connection = sqlite3.connect(event_db)
        connection.execute("CREATE TABLE book_1s(ts INTEGER,best_bid REAL,best_ask REAL)")
        connection.executemany("INSERT INTO book_1s VALUES(?,?,?)", [
            (int(requested.timestamp()) + 60, 99.94, 99.96),
            (int(requested.timestamp()) + 120, 100.49, 100.51),
        ])
        connection.commit(); connection.close()
        original = episodes.EVENT_DB
        episodes.EVENT_DB = event_db
        try:
            self.assertEqual(resolve_reviews(self.store, now), 1)
        finally:
            episodes.EVENT_DB = original
        row = self.store.connection.execute("SELECT outcome,resolved FROM ai_reviews WHERE id=?", (review,)).fetchone()
        self.assertEqual(row["outcome"], "AI_APPROVAL_WON")
        self.assertEqual(row["resolved"], 1)

    def test_hermes_json_is_extracted_from_cli_noise(self):
        parsed = _json_from_output('warning before output\n{"decision":"WATCH_SHADOW","confidence":0.4}\nsession_id: x')
        self.assertEqual(parsed["decision"], "WATCH_SHADOW")

    def test_ai_review_requires_actionable_recovery_not_market_chatter(self):
        self.assertFalse(is_actionable_entry("DECLINING", "STABILIZING", 2.0, 3, 1.0))
        self.assertFalse(is_actionable_entry("STABILIZING", "DECLINING", 2.0, 3, 1.0))
        self.assertFalse(is_actionable_entry("RECOVERING", "STABILIZING", 0.5, 3, 1.0))
        self.assertFalse(is_actionable_entry("RECOVERING", "STABILIZING", 1.0, 1, 1.0))
        self.assertFalse(is_actionable_entry("RECOVERING", "STABILIZING", 1.0, 3, 0.6))
        self.assertFalse(is_actionable_entry("RECOVERING", "RECOVERING", 1.0, 3, 1.0))
        self.assertTrue(is_actionable_entry("RECOVERING", "STABILIZING", 1.0, 2, 0.8))

    def test_news_is_deduplicated_relevant_and_time_aware(self):
        now = datetime(2026, 8, 21, 12, tzinfo=timezone.utc)
        xml = b'''<rss><channel><item><title>Ethereum exchange exploit triggers outflows</title>
        <description>ETH markets react to a security breach</description><link>https://example.com/1</link>
        <pubDate>Fri, 21 Aug 2026 11:30:00 GMT</pubDate></item></channel></rss>'''
        path = Path(self.tmp.name) / "news.db"
        first = analyze_news(xml, now, path)
        second = analyze_news(xml, now, path)
        self.assertEqual(first["fresh_items"], 1)
        self.assertEqual(second["fresh_items"], 0)
        self.assertGreater(first["event_risk"], 0.5)
        self.assertLess(first["directional_bias"], 0)

    def test_news_url_rejects_local_and_credential_bearing_targets(self):
        with patch("cascade.market.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 443))]):
            with self.assertRaises(ValueError):
                _validate_news_url("https://localhost/feed.xml")
        with self.assertRaises(ValueError):
            _validate_news_url("https://user:password@example.com/feed.xml")
        with self.assertRaises(ValueError):
            _validate_news_url("http://example.com/feed.xml")

    def test_news_url_accepts_public_https_target(self):
        with patch("cascade.market.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("8.8.8.8", 443))]):
            self.assertEqual(_validate_news_url("https://example.com/feed.xml"),
                             "https://example.com/feed.xml")

    def test_parallel_research_policies_record_without_touching_real_lots(self):
        now = datetime.now(timezone.utc)
        self.store.record_observation(now - timedelta(minutes=5), 2100, {}, {})
        snapshot = MarketSnapshot(now, 2000, {}, {"atr_pct": 0.004})
        observe_research(snapshot, self.store, self.config)
        report = research_summary(self.store)
        self.assertEqual(len(report["policies"]), 9)
        self.assertGreater(sum(item["samples"] for item in report["policies"]), 0)
        self.assertEqual(self.store.all_lots(), [])

    def test_research_v2_uses_independent_shadow_capital_costs_and_hypotheses(self):
        now = datetime.now(timezone.utc)
        self.store.record_observation(now - timedelta(minutes=5), 2100, {}, {})
        metrics = {"atr_pct": .002, "eth_return_24h": -.03, "eth_return_6h": -.01,
                   "eth_rsi_14h": 30, "vwap_distance_pct": .001,
                   "downside_velocity_5m": .001, "trade_flow_imbalance": .2,
                   "book_imbalance": 0, "oi_change_15m": -.003,
                   "btc_return_24h": 0, "eth_vol_annualized": .6}
        observe_lab(MarketSnapshot(now, 2000, {}, metrics), self.store, self.config)
        report = lab_summary(self.store)
        self.assertEqual(report["mode"], "RESEARCH_ONLY")
        self.assertEqual(report["round_trip_cost"], .002)
        self.assertEqual(len(report["policies"]), 10)
        self.assertEqual(len(report["hypotheses"]), 5)
        self.assertGreater(sum(p["samples"] for p in report["policies"]), 0)
        opened = [p for p in report["policies"] if p["deployed"] > 0]
        self.assertTrue(opened)
        self.assertTrue(all(p["equity"] < 2000 for p in opened))
        guidance = lab_guidance(MarketSnapshot(now, 2000, {}, metrics), self.store)
        self.assertEqual(guidance["action"], "EXPERIMENTAL ADD CANDIDATE")
        self.assertEqual(guidance["policy"], "fixed_2.0")
        self.assertFalse(guidance["actionable"])
        self.assertEqual(self.store.all_lots(), [])

    def test_one_supported_hermes_review_per_unique_research_rung(self):
        now = datetime.now(timezone.utc)
        self.store.record_observation(now - timedelta(minutes=5), 2100, {}, {})
        metrics = {"atr_pct": .002, "eth_return_24h": -.01, "eth_return_6h": 0,
                   "eth_rsi_14h": 40, "vwap_distance_pct": .001,
                   "downside_velocity_5m": .001, "trade_flow_imbalance": .2,
                   "book_imbalance": .1, "oi_change_15m": 0,
                   "btc_return_24h": 0, "eth_vol_annualized": .5,
                   "exchange_confirmations": 3}
        snapshot = MarketSnapshot(now, 2000, {}, metrics)
        observe_lab(snapshot, self.store, self.config)
        output = json.dumps({"decision": "EXPERIMENTAL_ADD", "confidence": .75,
                             "market_state": "range pullback", "supporting_evidence": ["fact one", "fact two"],
                             "contradictory_evidence": ["broader trend uncertain"],
                             "deeper_decline_risk": "MODERATE", "reason": "Research participation is supported."})
        with patch("cascade.research_v2.subprocess.run", return_value=SimpleNamespace(stdout=output)) as run:
            first = review_entry_candidate(snapshot, self.store, "hermes")
            second = review_entry_candidate(snapshot, self.store, "hermes")
        self.assertEqual(first["decision"], "EXPERIMENTAL_ADD")
        self.assertTrue(first["new"])
        self.assertFalse(second["new"])
        self.assertEqual(run.call_count, 1)

    def test_hermes_initial_audit_is_adversarial_and_usage_capped(self):
        now = datetime.now(timezone.utc)
        response = json.dumps({"title": "Design audit", "verdict": "INVALID_AS_DESIGNED",
                               "executive_summary": "The current sample cannot establish edge."})
        inbox = Path(self.tmp.name) / "inbox"
        with patch("cascade.research_v2.INBOX", inbox), \
             patch("cascade.research_v2.subprocess.run", return_value=SimpleNamespace(stdout=response)) as run:
            maybe_hermes_batch(self.store, "hermes", now)
            maybe_hermes_batch(self.store, "hermes", now + timedelta(hours=1))
            self.store.connection.execute(
                "UPDATE research_ai_batches SET status='REVIEWED_WITH_USER'"
            )
            self.store.set_settings({"research_hermes_last_date": ""})
            maybe_hermes_batch(self.store, "hermes", now + timedelta(days=1))
        self.assertEqual(run.call_count, 1)
        prompt = json.loads(run.call_args.args[0][-1])
        self.assertEqual(prompt["audit_kind"], "INITIAL_DESIGN_AUDIT")
        self.assertIn("selection bias", " ".join(prompt["mandate"]).lower())
        row = self.store.connection.execute("SELECT status FROM research_ai_batches").fetchone()
        self.assertEqual(row["status"], "REVIEWED_WITH_USER")
        self.assertEqual(len(list(inbox.glob("*.json"))), 1)

    def test_audit_uses_common_non_overlapping_blocks_and_reconciled_ledgers(self):
        start = datetime(2026, 8, 1, tzinfo=timezone.utc)
        first = MarketSnapshot(start, 2000, {}, {})
        self.store.record_observation(start, 2000, {}, {})
        observe_audit(first, self.store)
        for hour in range(1, 74):
            ts = start + timedelta(hours=hour)
            price = 2000 * (1 - 0.0005 * hour)
            self.store.record_observation(ts, price, {}, {})
        end = start + timedelta(hours=73)
        observe_audit(MarketSnapshot(end, 2000 * (1 - 0.0005 * 73), {}, {}), self.store)
        report = audit_summary(self.store)
        self.assertEqual(report["blocks_complete"], 1)
        results = self.store.connection.execute("SELECT * FROM audit_results").fetchall()
        self.assertEqual(len(results), 26)
        self.assertEqual(sum(row["policy"] == "random_matched" for row in results), 20)
        self.assertLess(max(abs(row["reconciliation_error"]) for row in results), 1e-8)
        blocks = self.store.connection.execute("SELECT started_at,ends_at FROM audit_blocks ORDER BY id").fetchall()
        self.assertGreaterEqual(datetime.fromisoformat(blocks[1]["started_at"]),
                                datetime.fromisoformat(blocks[0]["ends_at"]))

    def test_post_transition_risk_never_expires_on_time_and_needs_sustained_recovery(self):
        now = datetime.now(timezone.utc)
        self.store.set_settings({"controller_1_3_risk": json.dumps({"latched": True,
                                                                      "recovery_count": 0})})
        recovery = {"eth_return_24h": 0, "eth_return_6h": 0,
                    "downside_velocity_5m": .001, "trade_flow_imbalance": .10,
                    "book_imbalance": 0, "vwap_distance_pct": .001}
        for minute in range(5):
            observe_research(MarketSnapshot(now + timedelta(minutes=minute), 2000, {}, recovery),
                             self.store, self.config)
        risk = json.loads(self.store.setting("controller_1_3_risk"))
        self.assertTrue(risk["latched"])
        observe_research(MarketSnapshot(now + timedelta(minutes=6), 2000, {},
                                        {**recovery, "trade_flow_imbalance": -.01}), self.store, self.config)
        self.assertEqual(json.loads(self.store.setting("controller_1_3_risk"))["recovery_count"], 0)
        for minute in range(7, 13):
            observe_research(MarketSnapshot(now + timedelta(minutes=minute), 2000, {}, recovery),
                             self.store, self.config)
        self.assertFalse(json.loads(self.store.setting("controller_1_3_risk"))["latched"])

    def test_operational_controller_returns_one_clear_action_and_then_paces(self):
        now = datetime.now(timezone.utc)
        self.store.record_observation(now - timedelta(minutes=5), 2100, {}, {})
        stable = {"downside_velocity_5m": .001, "trade_flow_imbalance": .1,
                  "vwap_distance_pct": 0, "book_imbalance": 0, "eth_return_6h": 0}
        snapshot = MarketSnapshot(now, 2000, {}, stable)
        controller_decide(snapshot, self.store, self.config)
        controller_decide(snapshot, self.store, self.config)
        decision, signature = controller_decide(snapshot, self.store, self.config)
        self.assertTrue(decision.action.startswith("ADD"))
        self.assertEqual(decision.suggested_usd, 100)
        self.assertTrue(signature)
        self.store.record_recommendation(now, decision.price, decision.target, 0, decision.action, {})
        paced, _ = controller_decide(snapshot, self.store, self.config)
        self.assertEqual(paced.action, "ADD ACTIVE — CONTROLLER 1.4")

    def test_operational_controller_does_not_repeat_add_without_new_low(self):
        now = datetime.now(timezone.utc)
        self.store.set_settings({"controller_1_4_last_rung": "2058"})
        self.store.record_observation(now - timedelta(hours=1), 2100, {}, {})
        self.store.record_recommendation(now - timedelta(minutes=31), 2000, 2100, 0,
                                         "ADD — CONTROLLER 1.4 RUNG", {})
        snapshot = MarketSnapshot(now, 2005, {}, {})
        decision, _ = controller_decide(snapshot, self.store, self.config)
        self.assertEqual(decision.action, "WAIT — NO NEW LOWER STEP")

    def test_transition_requires_full_effective_spacing_between_alerts(self):
        now = datetime.now(timezone.utc)
        self.store.set_settings({"controller_1_4_last_rung": "2058"})
        self.store.record_observation(now - timedelta(hours=1), 2100, {}, {})
        self.store.record_recommendation(now - timedelta(minutes=31), 2000, 2100, 0,
                                         "ADD — CONTROLLER 1.4 RUNG", {})
        decision, _ = controller_decide(MarketSnapshot(now, 1985, {}, {}), self.store, self.config)
        self.assertEqual(decision.action, "WAIT — NO NEW LOWER STEP")

    def test_downside_default_anchors_two_percent_below_latest_real_fill_and_blocks_falling_rung(self):
        now = datetime.now(timezone.utc)
        self.store.add_lot(2436.52, 100, .05, now - timedelta(hours=1), True)
        falling = {"downside_velocity_5m": -.003, "trade_flow_imbalance": -.6,
                   "vwap_distance_pct": -.002, "book_imbalance": .5, "eth_return_6h": -.01}
        decision, signature = controller_decide(MarketSnapshot(now, 2387, {}, falling), self.store, self.config)
        self.assertEqual(decision.action, "WAIT — RUNG HIT, DECLINE NOT STABILIZED")
        self.assertAlmostEqual(decision.target, 2436.52 * .98, places=2)
        self.assertIsNone(signature)


if __name__ == "__main__":
    unittest.main()
