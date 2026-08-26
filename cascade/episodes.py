from __future__ import annotations

import hashlib
import json
import shlex
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .market import MarketSnapshot
from .store import Store


EVENT_DB = Path("data/events.db")


def is_actionable_entry(state: str, previous_state: str, recovery_atr: float,
                        positive_votes: int, quality_score: float) -> bool:
    return bool(state == "RECOVERING" and previous_state != "RECOVERING"
                and recovery_atr >= 0.75 and positive_votes >= 2 and quality_score >= 0.75)


def _event_context(now: datetime) -> dict:
    if not EVENT_DB.exists():
        return {"event_data_available": False}
    connection = sqlite3.connect(EVENT_DB)
    connection.row_factory = sqlite3.Row
    connection.execute(
        "CREATE TABLE IF NOT EXISTS derivatives_5s(ts INTEGER PRIMARY KEY,venue TEXT NOT NULL,"
        "mark REAL,index_price REAL,funding REAL,open_interest REAL)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS derivatives_1s(ts INTEGER NOT NULL,venue TEXT NOT NULL,last REAL,mark REAL,"
        "index_price REAL,funding REAL,open_interest REAL,open_interest_usd REAL,bid REAL,ask REAL,PRIMARY KEY(ts,venue))"
    )
    now_ts = int(now.timestamp())
    result: dict = {"event_data_available": True}
    try:
        for minutes in (5, 15, 30):
            row = connection.execute(
                "SELECT SUM(buy_notional) buy,SUM(sell_notional) sell,SUM(trades) trades "
                "FROM flow_1s WHERE market='SPOT' AND ts>=?", (now_ts - minutes * 60,),
            ).fetchone()
            buy, sell = float(row["buy"] or 0), float(row["sell"] or 0)
            result[f"flow_{minutes}m"] = (buy - sell) / max(1.0, buy + sell)
            result[f"buy_notional_{minutes}m"] = buy
            result[f"sell_notional_{minutes}m"] = sell
            result[f"trades_{minutes}m"] = int(row["trades"] or 0)
            perp = connection.execute(
                "SELECT SUM(buy_notional) buy,SUM(sell_notional) sell,SUM(trades) trades "
                "FROM flow_1s WHERE market='PERP' AND ts>=?", (now_ts - minutes * 60,),
            ).fetchone()
            perp_buy, perp_sell = float(perp["buy"] or 0), float(perp["sell"] or 0)
            result[f"perp_flow_{minutes}m"] = (perp_buy - perp_sell) / max(1.0, perp_buy + perp_sell)
            result[f"perp_trades_{minutes}m"] = int(perp["trades"] or 0)
        book = connection.execute(
            "SELECT AVG(imbalance) avg_imbalance,MIN(best_bid) low_bid,MAX(best_ask) high_ask,COUNT(*) samples,"
            "AVG((best_ask-best_bid)/((best_ask+best_bid)/2)*10000) spread_bps,"
            "AVG(bid_notional_10) avg_bid_depth,AVG(ask_notional_10) avg_ask_depth "
            "FROM book_1s WHERE ts>=?", (now_ts - 15 * 60,),
        ).fetchone()
        result.update({
            "book_imbalance_15m": float(book["avg_imbalance"] or 0),
            "event_low_15m": float(book["low_bid"] or 0),
            "event_high_15m": float(book["high_ask"] or 0),
            "book_samples_15m": int(book["samples"] or 0),
            "spread_bps_15m": float(book["spread_bps"] or 0),
            "bid_depth_10_avg": float(book["avg_bid_depth"] or 0),
            "ask_depth_10_avg": float(book["avg_ask_depth"] or 0),
        })
        liquidation_columns = {row[1] for row in connection.execute("PRAGMA table_info(liquidations)")}
        if "venue" in liquidation_columns:
            liquidations = connection.execute(
                "SELECT venue,side,SUM(notional) total FROM liquidations WHERE ts>=? GROUP BY venue,side",
                (now_ts - 30 * 60,),
            ).fetchall()
        else:
            liquidations = connection.execute(
                "SELECT 'BINANCE' venue,side,SUM(notional) total FROM liquidations WHERE ts>=? GROUP BY side",
                (now_ts - 30 * 60,),
            ).fetchall()
        result["liquidations_30m"] = {f"{row['venue']}:{row['side']}": float(row["total"] or 0) for row in liquidations}
        latest = connection.execute(
            "SELECT (SELECT MAX(ts) FROM flow_1s WHERE market='SPOT') spot_ts,"
            "(SELECT MAX(ts) FROM book_1s) book_ts,(SELECT MAX(ts) FROM mark_1s) perp_ts,"
            "(SELECT MAX(ts) FROM derivatives_5s) perp_rest_ts"
        ).fetchone()
        spot_seconds = connection.execute(
            "SELECT COUNT(DISTINCT ts) FROM flow_1s WHERE market='SPOT' AND ts>=?", (now_ts - 300,)
        ).fetchone()[0]
        book_seconds = connection.execute(
            "SELECT COUNT(DISTINCT ts) FROM book_1s WHERE ts>=?", (now_ts - 300,)
        ).fetchone()[0]
        perp_seconds = connection.execute(
            "SELECT COUNT(DISTINCT ts) FROM mark_1s WHERE ts>=?", (now_ts - 300,)
        ).fetchone()[0]
        perp_rest_samples = connection.execute(
            "SELECT COUNT(DISTINCT ts) FROM derivatives_5s WHERE ts>=?", (now_ts - 300,)
        ).fetchone()[0]
        derivative = connection.execute(
            "SELECT mark,index_price,funding,open_interest FROM derivatives_5s ORDER BY ts DESC LIMIT 1"
        ).fetchone()
        venue_rows = connection.execute(
            "SELECT d.* FROM derivatives_1s d JOIN "
            "(SELECT venue,MAX(ts) ts FROM derivatives_1s GROUP BY venue) latest "
            "ON d.venue=latest.venue AND d.ts=latest.ts ORDER BY d.venue"
        ).fetchall()
        derivative_coverage = {}
        for venue in ("BYBIT", "OKX"):
            samples = connection.execute(
                "SELECT COUNT(DISTINCT ts) FROM derivatives_1s WHERE venue=? AND ts>=?", (venue, now_ts - 300),
            ).fetchone()[0]
            expected_samples = 240 if venue == "BYBIT" else 30
            derivative_coverage[venue] = min(1.0, samples / expected_samples)
        live_derivatives = {row["venue"]: {key: row[key] for key in
                            ("ts", "last", "mark", "index_price", "funding", "open_interest", "open_interest_usd", "bid", "ask")}
                            for row in venue_rows if now_ts - int(row["ts"]) <= 15}
        live_prices = [float(row["last"] or row["mark"]) for row in venue_rows
                       if now_ts - int(row["ts"]) <= 15 and (row["last"] or row["mark"])]
        result["derivatives_venues"] = live_derivatives
        result["derivatives_price_dispersion"] = max(live_prices) / min(live_prices) - 1 if len(live_prices) >= 2 else None
        result["quality"] = {
            "spot_flow_coverage_5m": min(1.0, spot_seconds / 300),
            "book_coverage_5m": min(1.0, book_seconds / 300),
            "perp_coverage_5m": min(1.0, perp_seconds / 300),
            # OI/funding move slowly; the refresh loop guarantees roughly one sample per minute.
            "perp_rest_coverage_5m": min(1.0, perp_rest_samples / 5),
            "bybit_derivatives_coverage_5m": derivative_coverage["BYBIT"],
            "okx_derivatives_coverage_5m": derivative_coverage["OKX"],
            "live_derivatives_venues": len(live_derivatives),
            "spot_age_seconds": now_ts - latest["spot_ts"] if latest["spot_ts"] else None,
            "book_age_seconds": now_ts - latest["book_ts"] if latest["book_ts"] else None,
            "perp_age_seconds": now_ts - latest["perp_ts"] if latest["perp_ts"] else None,
            "perp_rest_age_seconds": now_ts - latest["perp_rest_ts"] if latest["perp_rest_ts"] else None,
        }
        if derivative:
            result["derivatives_rest"] = {"mark": derivative[0], "index_price": derivative[1],
                                            "funding": derivative[2], "open_interest": derivative[3]}
    finally:
        connection.close()
    return result


def detect(snapshot: MarketSnapshot, store: Store, cascade_decision: object | None = None) -> dict | None:
    now = snapshot.timestamp
    cutoff = (now - timedelta(hours=6)).isoformat()
    observed = store.connection.execute(
        "SELECT observed_at,eth_price FROM observations WHERE observed_at>=? ORDER BY observed_at", (cutoff,),
    ).fetchall()
    prices = [float(row["eth_price"]) for row in observed] + [snapshot.eth_price]
    if len(prices) < 3:
        return None
    peak = max(prices)
    drawdown = snapshot.eth_price / peak - 1.0
    atr_pct = max(0.001, float(snapshot.metrics.get("atr_pct", 0.003)))
    trigger_depth = max(0.004, 1.25 * atr_pct)
    requested_rung_review = str(getattr(cascade_decision, "action", "")).startswith(("ADD", "BLOCK — EXCEPTIONAL"))
    active = store.connection.execute(
        "SELECT * FROM episodes WHERE status='OPEN' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if active is None and drawdown > -trigger_depth and not requested_rung_review:
        return None
    if active is not None and snapshot.eth_price >= float(active["peak_price"]) * 0.998:
        store.connection.execute(
            "UPDATE episodes SET status='CLOSED',closed_at=?,updated_at=?,last_price=? WHERE id=?",
            (now.isoformat(), now.isoformat(), snapshot.eth_price, active["id"]),
        )
        store.connection.commit()
        return None

    event = _event_context(now)
    event_low = float(event.get("event_low_15m", 0) or 0)
    if active:
        episode_id = int(active["id"])
        peak = max(float(active["peak_price"]), peak)
        trough = min(float(active["trough_price"]), snapshot.eth_price, event_low if event_low > 0 else snapshot.eth_price)
        previous_state = str(active["state"])
        previous_depth = float(active["depth_atr"])
        try:
            previous_context = json.loads(active["context_json"] or "{}")
        except json.JSONDecodeError:
            previous_context = {}
    else:
        trough = min(snapshot.eth_price, event_low if event_low > 0 else snapshot.eth_price)
        previous_state = ""
        previous_depth = 0.0
        previous_context = {}
        cursor = store.connection.execute(
            "INSERT INTO episodes(started_at,updated_at,peak_price,trough_price,last_price,state,depth_atr,context_json) VALUES(?,?,?,?,?,?,?,?)",
            (now.isoformat(), now.isoformat(), peak, trough, snapshot.eth_price, "DECLINING", abs(drawdown) / atr_pct, "{}"),
        )
        episode_id = int(cursor.lastrowid)

    depth_atr = max(0.0, (peak - snapshot.eth_price) / max(1e-9, snapshot.eth_price * atr_pct))
    recovery_atr = max(0.0, (snapshot.eth_price - trough) / max(1e-9, snapshot.eth_price * atr_pct))
    flow5 = float(event.get("flow_5m", 0))
    flow15 = float(event.get("flow_15m", 0))
    perp_flow5 = float(event.get("perp_flow_5m", 0))
    book15 = float(event.get("book_imbalance_15m", 0))
    quality = event.get("quality", {})
    confirmation_quality = min(1.0, max(0.0, (float(snapshot.metrics.get("exchange_confirmations", 1)) - 1) / 2))
    quality_score = (
        0.35 * float(quality.get("spot_flow_coverage_5m", 0))
        + 0.35 * float(quality.get("book_coverage_5m", 0))
        + 0.20 * max(float(quality.get("perp_coverage_5m", 0)),
                     float(quality.get("bybit_derivatives_coverage_5m", 0)),
                     float(quality.get("okx_derivatives_coverage_5m", 0)),
                     float(quality.get("perp_rest_coverage_5m", 0)) * 0.75)
        + 0.10 * confirmation_quality
    )
    quality_gaps = []
    if float(quality.get("spot_flow_coverage_5m", 0)) < 0.9: quality_gaps.append("spot flow coverage incomplete")
    if float(quality.get("book_coverage_5m", 0)) < 0.9: quality_gaps.append("order-book coverage incomplete")
    if float(quality.get("bybit_derivatives_coverage_5m", 0)) < 0.8: quality_gaps.append("Bybit derivatives feed incomplete")
    if float(quality.get("okx_derivatives_coverage_5m", 0)) < 0.8: quality_gaps.append("OKX derivatives feed incomplete")
    if float(quality.get("perp_rest_coverage_5m", 0)) < 0.8: quality_gaps.append("derivatives REST fallback still warming")
    if confirmation_quality < 0.5: quality_gaps.append("cross-exchange confirmation incomplete")
    positive_votes = sum((flow5 > 0.02, perp_flow5 > 0.02, book15 > 0.02))
    negative_votes = sum((flow5 < -0.02, perp_flow5 < -0.02, book15 < -0.02))
    if recovery_atr >= 0.50 and positive_votes >= 2:
        raw_state = "RECOVERING"
    elif snapshot.eth_price <= trough * 1.001 or (negative_votes >= 2 and flow15 < 0):
        raw_state = "DECLINING"
    else:
        raw_state = "STABILIZING"
    candidate_state = ""
    candidate_count = 0
    if previous_state and raw_state != previous_state:
        candidate_state = raw_state
        candidate_count = int(previous_context.get("candidate_count", 0)) + 1 if previous_context.get("candidate_state") == raw_state else 1
        state = raw_state if candidate_count >= 2 else previous_state
        if state == raw_state:
            candidate_state, candidate_count = "", 0
    else:
        state = raw_state
    context = {
        "episode_id": episode_id, "timestamp": now.isoformat(), "state": state, "price": snapshot.eth_price,
        "raw_state": raw_state, "candidate_state": candidate_state, "candidate_count": candidate_count,
        "peak": peak, "trough": trough, "drawdown_pct": snapshot.eth_price / peak - 1,
        "depth_atr": depth_atr, "recovery_atr": recovery_atr,
        "oi_change_15m": snapshot.metrics.get("oi_change_15m"),
        "model_probability": snapshot.metrics.get("quant_probability"),
        "model_validated": bool(snapshot.metrics.get("quant_validated", 0)),
        "model_expected_value": snapshot.metrics.get("quant_expected_value"),
        "model_role": "eligible" if snapshot.metrics.get("quant_validated", 0) else "diagnostic_only",
        "funding_rate": snapshot.metrics.get("binance_funding_rate"),
        "perp_basis_pct": snapshot.metrics.get("perp_basis_pct"),
        "exchange_confirmations": snapshot.metrics.get("exchange_confirmations"),
        "news": {"event_risk": snapshot.metrics.get("news_event_risk", 0),
                 "fresh_items": snapshot.metrics.get("news_fresh_items", 0),
                 "high_impact": snapshot.metrics.get("news_high_impact", [])},
        "data_quality_score": quality_score, "data_quality_gaps": quality_gaps,
        "event": event,
        "cascade": getattr(cascade_decision, "__dict__", None),
    }
    store.connection.execute(
        "UPDATE episodes SET updated_at=?,peak_price=?,trough_price=?,last_price=?,state=?,depth_atr=?,context_json=? WHERE id=?",
        (now.isoformat(), peak, trough, snapshot.eth_price, state, depth_atr, json.dumps(context), episode_id),
    )
    # AI is event-driven: one bounded review for a reached cascade rung, never for
    # ordinary minute-by-minute market chatter.
    actionable = requested_rung_review
    if not actionable:
        store.connection.commit()
        return None
    trigger = "CASCADE_RUNG_REVIEW"
    # One review per materially distinct rung; repeated minute ticks deduplicate.
    rung_key = round(float(getattr(cascade_decision, "target", snapshot.eth_price * 1.05)))
    fingerprint_text = f"{episode_id}:CASCADE_RUNG:{rung_key}"
    fingerprint = hashlib.sha256(fingerprint_text.encode()).hexdigest()
    try:
        store.connection.execute(
            "UPDATE ai_reviews SET status='SUPERSEDED' WHERE episode_id=? AND status='PENDING'",
            (episode_id,),
        )
        cursor = store.connection.execute(
            "INSERT INTO ai_reviews(episode_id,requested_at,trigger,fingerprint,payload_json) VALUES(?,?,?,?,?)",
            (episode_id, now.isoformat(), trigger, fingerprint, json.dumps(context)),
        )
    except sqlite3.IntegrityError:
        store.connection.commit()
        return None
    store.connection.commit()
    return {"review_id": int(cursor.lastrowid), "trigger": trigger, **context}


def format_review(review: dict) -> str:
    event = review.get("event", {})
    return "\n".join([
        f"CASCADE REVIEW: {review['state']}",
        f"ETH: ${review['price']:,.2f} | pullback {review['drawdown_pct']:.2%} ({review['depth_atr']:.1f} ATR)",
        f"Recovery: {review['recovery_atr']:.1f} ATR | OI 15m: {float(review.get('oi_change_15m') or 0):+.2%}",
        f"Flow 5m/15m: {float(event.get('flow_5m', 0)):+.2f} / {float(event.get('flow_15m', 0)):+.2f}",
        f"Book 15m: {float(event.get('book_imbalance_15m', 0)):+.2f}",
        "This is a discussion/review event, not a BUY or WAIT directive.",
    ])


def complete_review(store: Store, review_id: int, response: dict) -> None:
    store.connection.execute(
        "UPDATE ai_reviews SET status='COMPLETED',response_json=?,completed_at=? WHERE id=?",
        (json.dumps(response), datetime.now(timezone.utc).isoformat(), review_id),
    )
    store.connection.commit()


def _json_from_output(output: str) -> dict:
    decoder = json.JSONDecoder()
    for index, character in enumerate(output):
        if character != "{":
            continue
        try:
            value, _ = decoder.raw_decode(output[index:])
            if isinstance(value, dict):
                return value
        except json.JSONDecodeError:
            continue
    raise ValueError("Hermes returned no JSON object")


def review_pending(store: Store, command: str) -> dict | None:
    """Run at most one bounded Hermes review; never called on ordinary minute ticks."""
    if not command:
        return None
    row = store.connection.execute(
        "SELECT * FROM ai_reviews WHERE status='PENDING' ORDER BY id LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    payload = json.loads(row["payload_json"])
    mistakes = []
    for prior in store.connection.execute(
        "SELECT outcome,payload_json,response_json,postmortem_json FROM ai_reviews "
        "WHERE resolved=1 AND outcome IN ('AI_VETO_MISSED','AI_APPROVAL_FAILED') "
        "AND id<>? ORDER BY resolved_at DESC LIMIT 3", (row["id"],),
    ).fetchall():
        mistakes.append({
            "outcome": prior["outcome"], "market": json.loads(prior["payload_json"]),
            "decision": json.loads(prior["response_json"] or "{}"),
            "lesson": json.loads(prior["postmortem_json"] or "{}"),
        })
    prompt = {
        "role": "CASCADE ETH inventory-flow risk reviewer",
        "strategy_goal": "Continuously buy independent layers into ordinary ETH dips and recycle each near +5%. Temporary drawdown is expected. Missing a profitable layer is costly; perfect entries are not required.",
        "task": "Review one already-crossed cascade rung. Determine whether live evidence shows an exceptional trending/breakdown regime where ordinary mean-reverting cascade deployment should pause.",
        "allowed_decisions": ["ADD_AS_PLANNED", "REDUCE_ONE_STEP", "SKIP_THIS_RUNG"],
        "constraints": {
            "profit_target_pct": 0.05, "one_review_per_rung": True,
            "default_decision": "ADD_AS_PLANNED",
            "skip_requires": "confidence >= 0.80, adequate data, a named dangerous regime, and at least two independent live facts",
            "missing_data_policy": "missing data cannot justify skipping an otherwise valid rung",
        },
        "market": payload,
        "similar_prior_mistakes": mistakes,
        "output": {
            "decision": "one allowed decision", "confidence": "0 to 1",
            "regime": "CHOP, TREND_UP, TREND_DOWN, EVENT_RISK, or UNCERTAIN",
            "reasoning": ["up to 3 independent live facts"], "risks": ["up to 3 concise facts"],
        },
        "instruction": "Return only JSON. Do not demand reversal confirmation. Do not veto because an entry could draw down. Optimize cascade turnover, capital lock time, and runway. Historical sequence-model output is diagnostic only until validated.",
    }
    store.connection.execute("UPDATE ai_reviews SET status='RUNNING' WHERE id=?", (row["id"],))
    store.connection.commit()
    try:
        argv = shlex.split(command)
        result = subprocess.run(
            [*argv, "--query", json.dumps(prompt, separators=(",", ":"))],
            text=True, capture_output=True, timeout=45, check=True,
        )
        response = _json_from_output(result.stdout)
        decision = str(response.get("decision", ""))
        if decision not in {"ADD_AS_PLANNED", "REDUCE_ONE_STEP", "SKIP_THIS_RUNG"}:
            raise ValueError("Hermes returned an unsupported decision")
        response["confidence"] = max(0.0, min(1.0, float(response.get("confidence", 0))))
        quality_score = float(payload.get("data_quality_score", 0))
        facts = [str(item)[:240] for item in response.get("reasoning", [])[:3]]
        if decision == "SKIP_THIS_RUNG" and (quality_score < 0.75 or response["confidence"] < 0.80 or len(facts) < 2):
            response["decision"] = decision = "ADD_AS_PLANNED"
            response["override_note"] = "Veto rejected: exceptional-downside evidence threshold was not met."
        elif quality_score < 0.80:
            response["confidence"] = min(response["confidence"], 0.70)
        planned = float((payload.get("cascade") or {}).get("suggested_usd", 0))
        response["suggested_usd"] = (max(100, planned - 25) if decision == "REDUCE_ONE_STEP"
                                     else 0 if decision == "SKIP_THIS_RUNG" else planned)
        response["profit_barrier_pct"] = 0.05
        response["adverse_barrier_pct"] = 0.08
        response["status"] = "RUNG_REVIEW"
        response["reasoning"] = facts
        response["risks"] = [str(item)[:240] for item in response.get("risks", [])[:3]]
        complete_review(store, int(row["id"]), response)
        return {"review_id": int(row["id"]), **response}
    except Exception as exc:
        store.connection.execute(
            "UPDATE ai_reviews SET status='ERROR',response_json=?,completed_at=? WHERE id=?",
            (json.dumps({"error": f"{exc.__class__.__name__}: {str(exc)[:240]}"}),
             datetime.now(timezone.utc).isoformat(), row["id"]),
        )
        store.connection.commit()
        return None


def format_ai_decision(review: dict) -> str:
    reasons = "; ".join(review.get("reasoning", [])) or "No reasoning returned"
    risks = "; ".join(review.get("risks", [])) or "No risks returned"
    return "\n".join([
        f"CASCADE AI REVIEW: {review['decision']}",
        f"Confidence: {float(review.get('confidence', 0)):.0%} | Rung size: ${int(review.get('suggested_usd', 0))}",
        f"Evidence: {reasons}", f"Risks: {risks}",
        "One-rung review only; the next lower rung is evaluated independently.",
    ])


def postmortem_pending(store: Store, command: str) -> dict | None:
    """Use one AI call only after a wrong decision; persist the lesson for retrieval."""
    if not command:
        return None
    row = store.connection.execute(
        "SELECT * FROM ai_reviews WHERE resolved=1 AND outcome IN ('AI_VETO_MISSED','AI_APPROVAL_FAILED') "
        "AND postmortem_status='NONE' ORDER BY resolved_at LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    prompt = {
        "role": "CASCADE error analyst",
        "strategy_goal": "Maximize repeated 5% layer completion and daily capital turnover in chop while preserving runway during exceptional trends.",
        "task": "Diagnose why this rung decision hurt cascade turnover. Separate bad data, regime classification, sizing, capital-lock duration, missed rebound, and irreducible uncertainty.",
        "original_market": json.loads(row["payload_json"]),
        "original_decision": json.loads(row["response_json"] or "{}"),
        "observed_outcome": {"type": row["outcome"], "max_up_pct": row["max_up_pct"], "max_down_pct": row["max_down_pct"]},
        "output": {"primary_error": "concise", "overweighted": ["facts"], "underweighted": ["facts"],
                   "data_gaps": ["facts"], "reusable_lesson": "one cautious rule for similar episodes"},
        "instruction": "Return only JSON. Temporary drawdown alone is not failure. Judge opportunity cost, time-to-target, capital lock, runway, and whether a skipped layer later completed. Do not claim one example proves a strategy change.",
    }
    store.connection.execute("UPDATE ai_reviews SET postmortem_status='RUNNING' WHERE id=?", (row["id"],))
    store.connection.commit()
    try:
        result = subprocess.run([*shlex.split(command), "--query", json.dumps(prompt, separators=(",", ":"))],
                                text=True, capture_output=True, timeout=45, check=True)
        lesson = _json_from_output(result.stdout)
        store.connection.execute(
            "UPDATE ai_reviews SET postmortem_status='COMPLETED',postmortem_json=?,postmortem_at=? WHERE id=?",
            (json.dumps(lesson), datetime.now(timezone.utc).isoformat(), row["id"]),
        )
        store.connection.commit()
        return {"review_id": int(row["id"]), **lesson}
    except Exception as exc:
        store.connection.execute(
            "UPDATE ai_reviews SET postmortem_status='ERROR',postmortem_json=?,postmortem_at=? WHERE id=?",
            (json.dumps({"error": f"{exc.__class__.__name__}: {str(exc)[:240]}"}),
             datetime.now(timezone.utc).isoformat(), row["id"]),
        )
        store.connection.commit()
        return None


def resolve_reviews(store: Store, now: datetime, horizon_minutes: int = 4320) -> int:
    rows = store.connection.execute(
        "SELECT * FROM ai_reviews WHERE status='COMPLETED' AND resolved=0"
    ).fetchall()
    if not EVENT_DB.exists():
        return 0
    events = sqlite3.connect(EVENT_DB)
    resolved = 0
    try:
        for row in rows:
            created = datetime.fromisoformat(row["requested_at"])
            deadline = created + timedelta(minutes=horizon_minutes)
            expired = now >= deadline
            payload = json.loads(row["payload_json"])
            response = json.loads(row["response_json"] or "{}")
            reference = float(payload["price"])
            gain = float(response.get("profit_barrier_pct", 0.004))
            loss = float(response.get("adverse_barrier_pct", 0.006))
            start_ts = int(created.timestamp())
            end_ts = int(min(now, deadline).timestamp())
            path_rows = events.execute(
                "SELECT ts,(best_bid+best_ask)/2 price FROM book_1s WHERE ts>=? AND ts<=? ORDER BY ts",
                (start_ts, end_ts),
            ).fetchall()
            prices = [float(item[1]) for item in path_rows if item[1]]
            if not prices:
                continue
            upper, lower = reference * (1 + gain), reference * (1 - loss)
            up_index = next((i for i, price in enumerate(prices) if price >= upper), None)
            down_index = next((i for i, price in enumerate(prices) if price <= lower), None)
            if up_index is None and down_index is None and not expired:
                continue
            up_first = up_index is not None and (down_index is None or up_index < down_index)
            down_first = down_index is not None and (up_index is None or down_index < up_index)
            decision = str(response.get("decision", ""))
            entry_like = decision in ("ADD_AS_PLANNED", "REDUCE_ONE_STEP")
            if entry_like and up_first:
                outcome = "AI_APPROVAL_WON"
            elif entry_like and down_first:
                outcome = "AI_APPROVAL_FAILED"
            elif entry_like:
                outcome = "AI_APPROVAL_TIMED_OUT"
            elif not entry_like and up_first:
                outcome = "AI_VETO_MISSED"
            elif down_first:
                outcome = "AI_VETO_HELPED"
            else:
                outcome = "AI_VETO_TIMED_OUT"
            store.connection.execute(
                "UPDATE ai_reviews SET resolved=1,outcome=?,resolved_at=?,max_up_pct=?,max_down_pct=?,postmortem_status=? WHERE id=?",
                (outcome, now.isoformat(), max(prices) / reference - 1, min(prices) / reference - 1,
                 "NONE" if outcome in ("AI_VETO_MISSED", "AI_APPROVAL_FAILED") else "NOT_NEEDED", row["id"]),
            )
            resolved += 1
        store.connection.commit()
    finally:
        events.close()
    return resolved
