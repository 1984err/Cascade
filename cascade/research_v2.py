from __future__ import annotations

import hashlib
import json
import math
import shlex
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from .config import AppConfig
from .market import MarketSnapshot
from .store import Store


PROTOCOL_VERSION = "CASCADE-RESEARCH-2.0"
ROUND_TRIP_COST = .002
CAPITAL = 2000.0
TARGET = .05
INBOX = Path(__file__).resolve().parent.parent / "data" / "research_inbox"
POLICIES = {
    "fixed_1.0": {"kind": "fixed", "spacing": .01},
    "fixed_1.5": {"kind": "fixed", "spacing": .015},
    "fixed_2.0": {"kind": "fixed", "spacing": .02},
    "fixed_3.0": {"kind": "fixed", "spacing": .03},
    "scaled_1.0": {"kind": "scaled", "spacing": .01},
    "atr_ladder": {"kind": "atr"},
    "rsi_pullback": {"kind": "rsi", "spacing": .015},
    "vwap_reclaim": {"kind": "vwap", "spacing": .015},
    "random_matched": {"kind": "random", "spacing": .015},
    "context_v1": {"kind": "context"},
}


def _lots(store: Store, policy: str, open_only: bool = False):
    query = ("SELECT * FROM shadow_lots WHERE protocol_version=? AND policy=? AND closed_at IS NULL ORDER BY id"
             if open_only else
             "SELECT * FROM shadow_lots WHERE protocol_version=? AND policy=? ORDER BY id")
    return store.connection.execute(query, (PROTOCOL_VERSION, policy)).fetchall()


def _spacing(snapshot: MarketSnapshot, policy: dict) -> float:
    kind = policy["kind"]
    if "spacing" in policy:
        return float(policy["spacing"])
    if kind == "atr":
        return max(.01, min(.03, 12 * float(snapshot.metrics.get("atr_pct", .0015))))
    ret24 = float(snapshot.metrics.get("eth_return_24h", 0))
    ret6 = float(snapshot.metrics.get("eth_return_6h", 0))
    flow = float(snapshot.metrics.get("trade_flow_imbalance", 0))
    if ret24 <= -.04 or ret6 <= -.03:
        return .03
    if ret24 < -.015 or flow < -.25:
        return .02
    return .01


def _tags(snapshot: MarketSnapshot) -> list[str]:
    m = snapshot.metrics
    tags = []
    ret24, ret6 = float(m.get("eth_return_24h", 0)), float(m.get("eth_return_6h", 0))
    if ret24 <= -.02 and float(m.get("downside_velocity_5m", 0)) > 0:
        tags.append("bounce_inside_24h_decline")
    if ret24 <= -.02 and snapshot.timestamp.weekday() >= 5:
        tags.append("weekend_decline")
    if float(m.get("oi_change_15m", 0)) <= -.002 and float(m.get("trade_flow_imbalance", 0)) > 0:
        tags.append("deleveraging_with_spot_bid")
    if ret6 - float(m.get("btc_return_24h", 0)) <= -.02:
        tags.append("eth_relative_weakness")
    if abs(ret24) < .015 and float(m.get("eth_vol_annualized", 0)) >= .50:
        tags.append("volatile_range")
    return tags or ["unclassified"]


def _eligible(snapshot: MarketSnapshot, policy: dict, crossed: bool) -> bool:
    if not crossed:
        return False
    kind, m = policy["kind"], snapshot.metrics
    if kind == "rsi":
        return float(m.get("eth_rsi_14h", 50)) <= 35
    if kind == "vwap":
        return (float(m.get("vwap_distance_pct", -1)) >= 0
                and float(m.get("downside_velocity_5m", -1)) >= 0)
    if kind == "random":
        bucket = snapshot.timestamp.replace(minute=0, second=0, microsecond=0).isoformat()
        return int(hashlib.sha256(bucket.encode()).hexdigest()[:8], 16) % 2 == 0
    return True


def observe(snapshot: MarketSnapshot, store: Store, config: AppConfig) -> None:
    observations = store.observations(360)
    peak = max([float(row["eth_price"]) for row in observations] + [snapshot.eth_price])
    for name, policy in POLICIES.items():
        open_lots = _lots(store, name, True)
        for lot in open_lots:
            if snapshot.eth_price >= float(lot["target_price"]):
                store.connection.execute(
                    "UPDATE shadow_lots SET closed_at=?,exit_price=? WHERE id=?",
                    (snapshot.timestamp.isoformat(), float(lot["target_price"]), lot["id"]),
                )
        open_lots = _lots(store, name, True)
        deployed = sum(float(row["usd"]) for row in open_lots)
        available = CAPITAL - deployed
        spacing = _spacing(snapshot, policy)
        anchor = float(open_lots[-1]["entry_price"]) if open_lots else peak
        rung = anchor * (1 - spacing)
        crossed = snapshot.eth_price <= rung
        last_decision = store.connection.execute(
            "SELECT created_at FROM research_decisions WHERE protocol_version=? AND policy=? ORDER BY id DESC LIMIT 1",
            (PROTOCOL_VERSION, name),
        ).fetchone()
        paced = bool(last_decision and (snapshot.timestamp - datetime.fromisoformat(last_decision[0])).total_seconds() < 1800)
        if available >= 50 and len(open_lots) < 20 and not paced and _eligible(snapshot, policy, crossed):
            depth = len(open_lots)
            desired = 25 + 25 * depth if policy["kind"] == "scaled" else 100
            runway = available / max(1, 20 - depth)
            usd = math.floor(min(300, desired, runway, available) / 25) * 25
            if usd >= 25:
                metrics = {**snapshot.metrics, "research_spacing": spacing,
                           "research_tags": _tags(snapshot), "round_trip_cost": ROUND_TRIP_COST}
                cursor = store.connection.execute(
                    "INSERT INTO research_decisions(created_at,protocol_version,policy,action,market_price,reference_price,suggested_usd,features_json,metrics_json) VALUES(?,?,?,?,?,?,?,?,?)",
                    (snapshot.timestamp.isoformat(), PROTOCOL_VERSION, name, "SHADOW_ENTRY",
                     snapshot.eth_price, rung, usd, json.dumps(snapshot.features), json.dumps(metrics)),
                )
                store.connection.execute(
                    "INSERT INTO shadow_lots(protocol_version,policy,opened_at,entry_price,usd,target_price) VALUES(?,?,?,?,?,?)",
                    (PROTOCOL_VERSION, name, snapshot.timestamp.isoformat(), snapshot.eth_price, usd,
                     snapshot.eth_price * (1 + TARGET)),
                )
        _record_equity(snapshot, store, name)
    _resolve_paths(snapshot, store, config.strategy.outcome_hours)
    _update_hypotheses(snapshot, store)
    store.connection.commit()


def _record_equity(snapshot: MarketSnapshot, store: Store, policy: str) -> None:
    all_lots, open_lots = _lots(store, policy), _lots(store, policy, True)
    realized = sum(float(x["usd"]) * (TARGET - ROUND_TRIP_COST) for x in all_lots if x["closed_at"])
    deployed = sum(float(x["usd"]) for x in open_lots)
    # Net liquidation equity assumes the full configured round trip is paid even
    # before a layer closes. This prevents open policies looking artificially
    # better than realized policies.
    unrealized = sum(float(x["usd"]) * (snapshot.eth_price / float(x["entry_price"]) - 1 - ROUND_TRIP_COST)
                     for x in open_lots)
    capital_hours = 0.0
    for lot in all_lots:
        end = datetime.fromisoformat(lot["closed_at"]) if lot["closed_at"] else snapshot.timestamp
        capital_hours += float(lot["usd"]) * max(0, (end - datetime.fromisoformat(lot["opened_at"])).total_seconds()) / 3600
    store.connection.execute(
        "INSERT OR IGNORE INTO research_equity(observed_at,protocol_version,policy,equity,realized_profit,deployed,capital_hours) VALUES(?,?,?,?,?,?,?)",
        (snapshot.timestamp.isoformat(), PROTOCOL_VERSION, policy, CAPITAL + realized + unrealized,
         realized, deployed, capital_hours),
    )


def _resolve_paths(snapshot: MarketSnapshot, store: Store, horizon_hours: int) -> None:
    rows = store.connection.execute(
        "SELECT * FROM research_decisions WHERE protocol_version=? AND resolved=0", (PROTOCOL_VERSION,),
    ).fetchall()
    for row in rows:
        created = datetime.fromisoformat(row["created_at"])
        future = store.connection.execute(
            "SELECT observed_at,eth_price FROM observations WHERE observed_at>=? ORDER BY observed_at", (row["created_at"],),
        ).fetchall()
        if not future:
            continue
        entry = float(row["market_price"])
        prices = [float(x["eth_price"]) for x in future]
        hit = next((i for i, price in enumerate(prices) if price >= entry * 1.05), None)
        age = (snapshot.timestamp - created).total_seconds() / 3600
        if hit is None and age < horizon_hours:
            continue
        store.connection.execute(
            "UPDATE research_decisions SET resolved=1,outcome_type=?,resolved_at=?,max_up_pct=?,max_down_pct=?,time_to_target_hours=? WHERE id=?",
            ("CYCLED_5PCT" if hit is not None else "CAPITAL_LOCKED", snapshot.timestamp.isoformat(),
             max(prices) / entry - 1, min(prices) / entry - 1,
             ((datetime.fromisoformat(future[hit]["observed_at"]) - created).total_seconds() / 3600 if hit is not None else None), row["id"]),
        )


def _update_hypotheses(snapshot: MarketSnapshot, store: Store) -> None:
    definitions = {
        "bounce_inside_24h_decline": "Dead-cat-bounce path risk",
        "weekend_decline": "Weekend decline behavior",
        "deleveraging_with_spot_bid": "Deleveraging with spot demand",
        "eth_relative_weakness": "ETH weakness versus BTC",
        "volatile_range": "High-volatility range turnover",
    }
    for key, title in definitions.items():
        raw_rows = store.connection.execute(
            "SELECT outcome_type,max_down_pct,time_to_target_hours,metrics_json FROM research_decisions WHERE protocol_version=? AND resolved=1 AND metrics_json LIKE ?",
            (PROTOCOL_VERSION, f'%"{key}"%'),
        ).fetchall()
        # The same market event can appear in ten shadow policies. It is one
        # independent episode for a pattern claim, not ten observations.
        timed_rows = store.connection.execute(
            "SELECT created_at,outcome_type,max_down_pct,time_to_target_hours FROM research_decisions WHERE protocol_version=? AND resolved=1 AND metrics_json LIKE ? ORDER BY created_at",
            (PROTOCOL_VERSION, f'%"{key}"%'),
        ).fetchall()
        unique = {}
        for row in timed_rows:
            unique.setdefault(row["created_at"][:13], row)
        rows = list(unique.values())
        count = len(rows)
        cycles = sum(row["outcome_type"] == "CYCLED_5PCT" for row in rows)
        evidence = {"cycles": cycles, "cycle_rate": cycles / count if count else None,
                    "average_mae": sum(float(row["max_down_pct"] or 0) for row in rows) / count if count else None,
                    "status_reason": "minimum 30 resolved samples"}
        status = "ELIGIBLE_FOR_CHALLENGER" if count >= 30 else "COLLECTING"
        now = snapshot.timestamp.isoformat()
        store.connection.execute(
            "INSERT INTO research_hypotheses(protocol_version,hypothesis_key,title,status,created_at,updated_at,sample_count,evidence_json) VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(protocol_version,hypothesis_key) DO UPDATE SET status=excluded.status,updated_at=excluded.updated_at,sample_count=excluded.sample_count,evidence_json=excluded.evidence_json",
            (PROTOCOL_VERSION, key, title, status, now, now, count, json.dumps(evidence)),
        )


def summary(store: Store, capital: float = CAPITAL) -> dict:
    policies = []
    for name, definition in POLICIES.items():
        decisions = store.connection.execute(
            "SELECT COUNT(*) samples,SUM(resolved) resolved,SUM(CASE WHEN outcome_type='CYCLED_5PCT' THEN 1 ELSE 0 END) cycles,AVG(time_to_target_hours) avg_hours FROM research_decisions WHERE protocol_version=? AND policy=?",
            (PROTOCOL_VERSION, name),
        ).fetchone()
        latest = store.connection.execute(
            "SELECT * FROM research_equity WHERE protocol_version=? AND policy=? ORDER BY id DESC LIMIT 1",
            (PROTOCOL_VERSION, name),
        ).fetchone()
        history = store.connection.execute(
            "SELECT equity FROM research_equity WHERE protocol_version=? AND policy=? ORDER BY id",
            (PROTOCOL_VERSION, name),
        ).fetchall()
        values = [float(x[0]) for x in history]
        peak, max_dd = capital, 0.0
        for value in values:
            peak = max(peak, value); max_dd = min(max_dd, value / peak - 1)
        capital_hours = float(latest["capital_hours"] or 0) if latest else 0
        realized = float(latest["realized_profit"] or 0) if latest else 0
        efficiency = realized / (capital_hours / 24 / 1000) if capital_hours > 0 else None
        policies.append({"policy": name, "kind": definition["kind"], "spacing": definition.get("spacing"),
                         "samples": int(decisions["samples"] or 0), "resolved": int(decisions["resolved"] or 0),
                         "cycles": int(decisions["cycles"] or 0), "average_cycle_hours": decisions["avg_hours"],
                         "equity": float(latest["equity"] if latest else capital), "realized_profit": realized,
                         "deployed": float(latest["deployed"] if latest else 0), "capital_efficiency": efficiency,
                         "max_drawdown": max_dd})
    hypotheses = []
    for row in store.connection.execute("SELECT * FROM research_hypotheses WHERE protocol_version=? ORDER BY sample_count DESC,title", (PROTOCOL_VERSION,)):
        hypotheses.append({**dict(row), "evidence": json.loads(row["evidence_json"] or "{}")})
    independent = int(store.connection.execute(
        "SELECT COUNT(DISTINCT substr(created_at,1,13)) FROM research_decisions WHERE protocol_version=? AND resolved=1",
        (PROTOCOL_VERSION,),
    ).fetchone()[0])
    gates = {"independent_resolved_episodes": {"value": independent, "target": 150, "passed": independent >= 150},
             "forward_days": {"value": _forward_days(store), "target": 90, "passed": _forward_days(store) >= 90},
             "cost_model": {"value": ROUND_TRIP_COST, "target": ROUND_TRIP_COST, "passed": True},
             "operational_messages": {"value": 0, "target": 0, "passed": True}}
    ai = store.connection.execute(
        "SELECT COUNT(*) total,SUM(CASE WHEN status IN ('READY_FOR_CODEX_REVIEW','REVIEWED_WITH_USER') THEN 1 ELSE 0 END) completed FROM research_ai_batches WHERE protocol_version=? AND status!='SUPERSEDED'",
        (PROTOCOL_VERSION,),
    ).fetchone()
    recent_packages = []
    for row in store.connection.execute(
        "SELECT id,requested_at,status,response_json,error_text FROM research_ai_batches WHERE protocol_version=? AND status!='SUPERSEDED' ORDER BY id DESC LIMIT 5",
        (PROTOCOL_VERSION,),
    ):
        response = json.loads(row["response_json"] or "{}") if row["response_json"] else {}
        recent_packages.append({"id": row["id"], "requested_at": row["requested_at"],
                                "status": row["status"], "title": response.get("title", "Research review"),
                                "summary": response.get("executive_summary", ""), "error": row["error_text"]})
    recommended = _recommended_policy(policies)
    review_stats = store.connection.execute(
        "SELECT COUNT(*) total,SUM(CASE WHEN er.decision='EXPERIMENTAL_ADD' THEN 1 ELSE 0 END) adds,SUM(er.telegram_sent) sent,SUM(CASE WHEN rd.resolved=1 THEN 1 ELSE 0 END) resolved,SUM(CASE WHEN rd.outcome_type='CYCLED_5PCT' THEN 1 ELSE 0 END) cycles FROM research_entry_reviews er JOIN research_decisions rd ON rd.id=er.candidate_decision_id WHERE er.protocol_version=?",
        (PROTOCOL_VERSION,),
    ).fetchone()
    recent_reviews = []
    for row in store.connection.execute(
        "SELECT er.*,rd.resolved,rd.outcome_type,rd.max_up_pct,rd.max_down_pct,rd.time_to_target_hours FROM research_entry_reviews er JOIN research_decisions rd ON rd.id=er.candidate_decision_id WHERE er.protocol_version=? ORDER BY er.id DESC LIMIT 10",
        (PROTOCOL_VERSION,),
    ):
        recent_reviews.append({**dict(row), "response": json.loads(row["response_json"] or "{}")})
    return {"protocol_version": PROTOCOL_VERSION, "mode": "RESEARCH_ONLY",
            "promotion_status": "PRE-AUDIT RESULTS — NOT VALID FOR POLICY CLAIMS", "round_trip_cost": ROUND_TRIP_COST,
            "capital_per_policy": capital, "policies": policies, "hypotheses": hypotheses,
            "proof_gates": gates,
            "primary_metric": "superseded: policy table is diagnostic only; Audit 3.0 uses net liquidation return on full committed capital",
            "hermes_batches": {"total": int(ai["total"] or 0), "completed": int(ai["completed"] or 0),
                               "gate": "one initial design audit, then every 10 materially new independent episodes; maximum one audit per UTC day",
                               "packages": recent_packages},
            "recommended_policy": recommended,
            "entry_reviews": {"total": int(review_stats["total"] or 0),
                              "experimental_adds": int(review_stats["adds"] or 0),
                              "telegram_sent": int(review_stats["sent"] or 0),
                              "resolved": int(review_stats["resolved"] or 0),
                              "cycles": int(review_stats["cycles"] or 0),
                              "recent": recent_reviews,
                              "usage_cap": "one call per unique fixed-2% rung; maximum two per UTC day"}}


def _recommended_policy(policies: list[dict]) -> dict:
    fallback = next(p for p in policies if p["policy"] == "fixed_2.0")
    result = {"policy": "fixed_2.0", "status": "PROVISIONAL_BASELINE",
              "reason": "No challenger has passed the pre-registered evidence gate."}
    fixed = [p for p in policies if p["policy"].startswith("fixed_") and p["resolved"] >= 30
             and p["capital_efficiency"] is not None]
    challengers = [p for p in policies if not p["policy"].startswith("fixed_") and p["resolved"] >= 30
                   and p["capital_efficiency"] is not None]
    if not fixed or not challengers:
        return result
    best_fixed = max(fixed, key=lambda p: p["capital_efficiency"])
    best = max(challengers, key=lambda p: p["capital_efficiency"])
    if (best["capital_efficiency"] >= 1.15 * best_fixed["capital_efficiency"]
            and best["max_drawdown"] >= best_fixed["max_drawdown"] - .05
            and best["equity"] > best_fixed["equity"]):
        return {"policy": best["policy"], "status": "FORWARD_CHALLENGER_LEADER",
                "reason": "At least 15% better capital efficiency than the best qualified fixed benchmark without >5 percentage points additional drawdown."}
    return result


def guidance(snapshot: MarketSnapshot, store: Store) -> dict:
    report = summary(store)
    selected = report["recommended_policy"]
    policy_name = selected["policy"]
    policy = POLICIES[policy_name]
    recent = store.connection.execute(
        "SELECT * FROM research_decisions WHERE protocol_version=? AND policy=? ORDER BY id DESC LIMIT 1",
        (PROTOCOL_VERSION, policy_name),
    ).fetchone()
    if recent:
        age = (snapshot.timestamp - datetime.fromisoformat(recent["created_at"])).total_seconds()
        if 0 <= age <= 600 and snapshot.eth_price <= float(recent["market_price"]) * 1.005:
            return {"action": "EXPERIMENTAL ADD CANDIDATE", "phase": selected["status"], "score": 0,
                    "price": snapshot.eth_price, "target": snapshot.eth_price * (1 + TARGET),
                    "suggested_usd": float(recent["suggested_usd"]), "target_pct": TARGET,
                    "reasons": [f"{policy_name.replace('_', ' ')} opened a matching shadow layer",
                                selected["reason"], "unvalidated dashboard guidance; not an instruction"],
                    "hermes_note": "", "actionable": False, "policy": policy_name}
    open_lots = _lots(store, policy_name, True)
    observations = store.observations(360)
    peak = max([float(row["eth_price"]) for row in observations] + [snapshot.eth_price])
    anchor = float(open_lots[-1]["entry_price"]) if open_lots else peak
    next_rung = anchor * (1 - _spacing(snapshot, policy))
    return {"action": "RESEARCH BASELINE — WAIT", "phase": selected["status"], "score": 0,
            "price": snapshot.eth_price, "target": next_rung, "suggested_usd": 0,
            "target_pct": TARGET,
            "reasons": [f"provisional {policy_name.replace('_', ' ')} reference; next shadow review ${next_rung:,.2f}",
                        selected["reason"], "unvalidated dashboard guidance; not an instruction"],
            "hermes_note": "", "actionable": False, "policy": policy_name}


def _forward_days(store: Store) -> int:
    row = store.connection.execute("SELECT MIN(observed_at),MAX(observed_at) FROM research_equity WHERE protocol_version=?", (PROTOCOL_VERSION,)).fetchone()
    if not row or not row[0] or not row[1]:
        return 0
    return max(0, (datetime.fromisoformat(row[1]) - datetime.fromisoformat(row[0])).days)


def maybe_hermes_batch(store: Store, command: str, now: datetime) -> None:
    """Run a usage-capped, adversarial research audit at meaningful checkpoints."""
    if not command or store.setting("research_hermes_last_date") == now.date().isoformat():
        return
    prior_batches = int(store.connection.execute(
        "SELECT COUNT(*) FROM research_ai_batches WHERE protocol_version=? "
        "AND status IN ('READY_FOR_CODEX_REVIEW','REVIEWED_WITH_USER')",
        (PROTOCOL_VERSION,),
    ).fetchone()[0])
    independent = int(store.connection.execute(
        "SELECT COUNT(DISTINCT substr(created_at,1,13)) FROM research_decisions WHERE protocol_version=? AND resolved=1",
        (PROTOCOL_VERSION,),
    ).fetchone()[0])
    last_samples = int(store.setting("research_hermes_last_samples", "0") or 0)
    # Audit the design once at inception. Thereafter, spend another call only
    # when ten materially new independent episodes can change the critique.
    audit_kind = "INITIAL_DESIGN_AUDIT" if prior_batches == 0 else "EVIDENCE_CHECKPOINT_AUDIT"
    if prior_batches and independent < last_samples + 10:
        return
    studies = store.connection.execute(
        "SELECT title,status,sample_count,evidence_json FROM research_hypotheses WHERE protocol_version=? ORDER BY sample_count DESC,title",
        (PROTOCOL_VERSION,),
    ).fetchall()
    report = summary(store)
    payload = {
        "role": "Adversarial quantitative research committee",
        "audit_kind": audit_kind,
        "protocol": PROTOCOL_VERSION,
        "thesis": "A continuously operating layered ETH strategy may harvest repeated approximately 5% rebounds more efficiently than naive fixed DCA while tolerating temporary underwater layers.",
        "mandate": [
            "Assume the thesis and implementation may be wrong.",
            "Determine whether the experiment can distinguish edge from ETH drift, volatility, a plain ladder, luck, and repeated exposure.",
            "Attack selection bias, leakage, non-independent samples, regime imbalance, capital constraints, path dependence, cost assumptions, and invalid metrics.",
            "Call out data or policies that are likely a waste of time and explain why.",
            "Offer bounded, falsifiable improvements; do not invent confidence unsupported by the sample.",
        ],
        "experiment": {
            "capital_per_policy": CAPITAL, "target_gross_return": TARGET,
            "assumed_round_trip_cost": ROUND_TRIP_COST,
            "primary_metric": report["primary_metric"],
            "policies": report["policies"], "proof_gates": report["proof_gates"],
            "forward_only": True, "entry_sampling": "one independent episode per UTC hour for pattern claims",
        },
        "studies": [{"title": row["title"], "status": row["status"],
                     "samples": row["sample_count"], "evidence": json.loads(row["evidence_json"])}
                    for row in studies],
        "known_limitations": [
            "Very small forward sample and short regime history",
            "A 0.20% assumed round-trip cost may not match CowSwap or Uniswap execution",
            "Shadow fills do not yet model gas, failed transactions, quote latency, or price impact",
            "Overlapping five-percent outcome windows create dependence",
            "Current contextual policies are hand-designed and can overfit developer intuition",
            "An internet outage created an unrecoverable live microstructure gap",
        ],
        "constraints": {"no_live_policy_changes": True, "no_trade_directives": True,
                        "maximum_one_audit_per_day": True,
                        "future_audits_require_new_independent_episodes": 10},
        "required_output": {
            "title": "short audit title", "executive_summary": "blunt conclusion",
            "verdict": "NOT_TESTABLE, INVALID_AS_DESIGNED, CONTINUE_WITH_FIXES, or PROMISING_BUT_UNPROVEN",
            "fatal_flaws": ["issues that prevent a valid conclusion"],
            "major_validity_threats": ["ranked methodological threats"],
            "wasted_or_low_value_work": ["data, policies, or analysis to stop and why"],
            "benchmark_critique": ["whether baselines make claimed value distinguishable"],
            "metric_critique": ["where metrics reward the wrong behavior"],
            "missing_controls": ["controls required before believing results"],
            "what_the_data_can_currently_support": ["claims justified now"],
            "what_the_data_cannot_support": ["claims not justified now"],
            "highest_value_next_tests": [{"test": "bounded test", "falsifies": "claim", "minimum_evidence": "gate"}],
            "challenger_hypothesis": "at most one falsifiable challenger or null",
            "codex_request": "specific proposed investigation or implementation, never authority to edit automatically",
        },
        "instruction": "Return only JSON. Be skeptical, technically specific, and productive. Do not soften criticism to validate the project.",
    }
    requested = now.isoformat()
    cursor = store.connection.execute(
        "INSERT INTO research_ai_batches(protocol_version,requested_at,status,payload_json) VALUES(?,?,?,?)",
        (PROTOCOL_VERSION, requested, "RUNNING", json.dumps(payload)),
    )
    store.set_settings({"research_hermes_last_date": now.date().isoformat(),
                        "research_hermes_last_samples": str(independent)})
    store.connection.commit()
    try:
        result = subprocess.run([*shlex.split(command), "--query", json.dumps(payload, separators=(",", ":"))],
                                text=True, capture_output=True, timeout=180, check=True)
        response = _json_from_output(result.stdout)
        package = {"package_version": "CASCADE-HERMES-2.0", "status": "READY_FOR_CODEX_REVIEW",
                   "created_at": requested, "audit_kind": audit_kind,
                   "trigger_independent_episodes": independent, "protocol": PROTOCOL_VERSION,
                   "proposal": response, "source_studies": payload["studies"],
                   "instructions": "Review with the user before implementing. This file grants no authority to modify code."}
        INBOX.mkdir(parents=True, exist_ok=True)
        package_path = INBOX / f"hermes_{now.strftime('%Y%m%d_%H%M%S')}_{cursor.lastrowid}.json"
        package_path.write_text(json.dumps(package, indent=2), encoding="utf-8")
        store.connection.execute(
            "UPDATE research_ai_batches SET status='READY_FOR_CODEX_REVIEW',response_json=? WHERE id=?",
            (json.dumps(response), cursor.lastrowid),
        )
    except Exception as exc:
        detail = getattr(exc, "stderr", "") or getattr(exc, "stdout", "") or ""
        error = f"{exc.__class__.__name__}: {detail[-700:]}" if detail else f"{exc.__class__.__name__}"
        store.connection.execute(
            "UPDATE research_ai_batches SET status='FAILED',error_text=? WHERE id=?",
            (error[:1000], cursor.lastrowid),
        )
    store.connection.commit()


def review_entry_candidate(snapshot: MarketSnapshot, store: Store, command: str) -> dict | None:
    """Review one new fixed-2% shadow rung; at most two AI calls per UTC day."""
    if not command:
        return None
    candidate = store.connection.execute(
        "SELECT * FROM research_decisions WHERE protocol_version=? AND policy='fixed_2.0' AND action='SHADOW_ENTRY' ORDER BY id DESC LIMIT 1",
        (PROTOCOL_VERSION,),
    ).fetchone()
    if candidate is None:
        return None
    age = (snapshot.timestamp - datetime.fromisoformat(candidate["created_at"])).total_seconds()
    if age < 0 or age > 300:
        return None
    prior = store.connection.execute(
        "SELECT * FROM research_entry_reviews WHERE candidate_decision_id=?", (candidate["id"],),
    ).fetchone()
    if prior:
        return {**dict(prior), "response": json.loads(prior["response_json"]), "new": False}
    date_key = snapshot.timestamp.date().isoformat()
    if store.setting("research_entry_review_date") != date_key:
        store.set_settings({"research_entry_review_date": date_key, "research_entry_review_count": "0"})
    count = int(store.setting("research_entry_review_count", "0") or 0)
    if count >= 2:
        return None
    payload = _entry_packet(snapshot, store, candidate)
    prompt = {
        "role": "CASCADE experimental ETH entry research analyst",
        "strategy_thesis": "Independent simulated ETH layers seek approximately +5% gross cycles. Temporary drawdown is acceptable, but capital should not be clustered wastefully during persistent decline.",
        "task": "Evaluate one already-crossed fixed-2% research rung using the entire evidence packet. Decide whether this is an educated experimental participation point, a skip, or genuinely insufficient evidence. This is research, not certainty.",
        "allowed_decisions": ["EXPERIMENTAL_ADD", "SKIP", "INSUFFICIENT_EVIDENCE"],
        "constraints": {"one_review_per_unique_rung": True, "no_order_placement": True,
                        "do_not_equate_short_term_bounce_with_trend_reversal": True,
                        "state_conflicts_explicitly": True, "minimum_supporting_facts_for_add": 2},
        "market_and_research": payload,
        "output": {"decision": "allowed decision", "confidence": "0 to 1",
                   "market_state": "concise multi-horizon description",
                   "supporting_evidence": ["up to 4 independent facts"],
                   "contradictory_evidence": ["up to 4 independent facts"],
                   "deeper_decline_risk": "LOW, MODERATE, HIGH, or UNKNOWN",
                   "reason": "two concise sentences"},
        "instruction": "Return only JSON. Never claim certainty or a safe entry.",
    }
    store.set_settings({"research_entry_review_count": str(count + 1)})
    try:
        result = subprocess.run([*shlex.split(command), "--query", json.dumps(prompt, separators=(",", ":"))],
                                text=True, capture_output=True, timeout=45, check=True)
        response = _json_from_output(result.stdout)
    except Exception as exc:
        response = {"decision": "INSUFFICIENT_EVIDENCE", "confidence": 0,
                    "market_state": "AI review failed", "supporting_evidence": [],
                    "contradictory_evidence": [str(exc)[:240]], "deeper_decline_risk": "UNKNOWN",
                    "reason": "Hermes did not return a usable assessment."}
    decision = str(response.get("decision", "INSUFFICIENT_EVIDENCE"))
    confidence = max(0.0, min(1.0, float(response.get("confidence", 0))))
    support = [str(x)[:240] for x in response.get("supporting_evidence", [])[:4]]
    contradictions = [str(x)[:240] for x in response.get("contradictory_evidence", [])[:4]]
    if decision not in {"EXPERIMENTAL_ADD", "SKIP", "INSUFFICIENT_EVIDENCE"}:
        decision = "INSUFFICIENT_EVIDENCE"
    quality_ok = int(snapshot.metrics.get("exchange_confirmations", 0)) >= 2 and not snapshot.warnings
    if decision == "EXPERIMENTAL_ADD" and (confidence < .65 or len(support) < 2 or not quality_ok):
        decision = "INSUFFICIENT_EVIDENCE"
        contradictions.append("ADD was withheld by the minimum confidence, evidence, or data-quality gate.")
    response.update({"decision": decision, "confidence": confidence,
                     "supporting_evidence": support, "contradictory_evidence": contradictions})
    cursor = store.connection.execute(
        "INSERT INTO research_entry_reviews(protocol_version,candidate_decision_id,requested_at,policy,candidate_price,decision,confidence,payload_json,response_json) VALUES(?,?,?,?,?,?,?,?,?)",
        (PROTOCOL_VERSION, candidate["id"], snapshot.timestamp.isoformat(), "fixed_2.0",
         float(candidate["market_price"]), decision, confidence, json.dumps(payload), json.dumps(response)),
    )
    store.connection.commit()
    return {"id": cursor.lastrowid, "candidate_decision_id": candidate["id"],
            "candidate_price": float(candidate["market_price"]), "decision": decision,
            "confidence": confidence, "response": response, "new": True}


def _entry_packet(snapshot: MarketSnapshot, store: Store, candidate) -> dict:
    rows = store.observations(4320)
    current = snapshot.eth_price
    def local_return(minutes: int):
        cutoff = snapshot.timestamp.timestamp() - minutes * 60
        eligible = [row for row in rows if datetime.fromisoformat(row["observed_at"]).timestamp() <= cutoff]
        return current / float(eligible[-1]["eth_price"]) - 1 if eligible else None
    report = summary(store)
    fixed = next(p for p in report["policies"] if p["policy"] == "fixed_2.0")
    m = snapshot.metrics
    return {
        "candidate": {"policy": "fixed_2.0", "price": float(candidate["market_price"]),
                      "amount_usd": float(candidate["suggested_usd"]), "target_pct": TARGET,
                      "round_trip_cost": ROUND_TRIP_COST},
        "returns": {"15m": local_return(15), "1h": local_return(60),
                    "6h": m.get("eth_return_6h"), "24h": m.get("eth_return_24h"),
                    "3d_local": local_return(4320), "btc_24h": m.get("btc_return_24h")},
        "microstructure": {key: m.get(key) for key in
                           ("vwap_distance_pct", "downside_velocity_5m", "trade_flow_imbalance",
                            "book_imbalance", "oi_change_15m", "binance_funding_rate",
                            "perp_basis_pct", "cross_exchange_dispersion", "exchange_confirmations")},
        "diagnostic_model": {"validated": bool(m.get("quant_validated")),
                             "probability": m.get("quant_probability"),
                             "expected_value": m.get("quant_expected_value"),
                             "analog_win_rate": m.get("quant_analog_win_rate"),
                             "analog_count": m.get("quant_analog_count")},
        "fixed_2_forward_record": fixed,
        "active_pattern_studies": [{"title": h["title"], "samples": h["sample_count"],
                                    "status": h["status"], "evidence": h["evidence"]}
                                   for h in report["hypotheses"]],
        "data_quality": {"warnings": snapshot.warnings,
                         "exchange_confirmations": m.get("exchange_confirmations")},
        "known_failures": ["short-horizon static confirmation was previously mistaken for trend authority",
                           "controller state transitions previously produced clustered entries",
                           "diagnostic probability model is not authoritative unless validated"],
    }


def mark_entry_review_sent(store: Store, review_id: int) -> None:
    store.connection.execute("UPDATE research_entry_reviews SET telegram_sent=1 WHERE id=?", (review_id,))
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
    raise ValueError("Hermes returned no JSON research package")
