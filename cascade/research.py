from __future__ import annotations

import json
import math
from datetime import datetime, timedelta

from .config import AppConfig
from .market import MarketSnapshot
from .store import Store


PROTOCOL_VERSION = "CASCADE-BASELINE-1.0"
FAILED_CHALLENGERS = ("controller_1.0_T100_D50_L10", "controller_1.1_T100_D50_L10",
                      "controller_1.2_T100_D50_L10")
CHALLENGER = "controller_1.3_T100_D50_L10"
SPACINGS = {"market_0.6": 0.006, "market_1.0": 0.010, "market_1.5": 0.015,
            "market_2.0": 0.020, "market_3.0": 0.030}


def _open_lots(store: Store, policy: str):
    return store.connection.execute(
        "SELECT * FROM shadow_lots WHERE protocol_version=? AND policy=? AND closed_at IS NULL ORDER BY id",
        (PROTOCOL_VERSION, policy),
    ).fetchall()


def observe(snapshot: MarketSnapshot, store: Store, config: AppConfig) -> None:
    """Advance parallel mechanical controls. Never sends alerts or places orders."""
    observations = store.observations(config.strategy.anchor_lookback_observations)
    peak = max([float(row["eth_price"]) for row in observations] + [snapshot.eth_price])
    for policy, spacing in SPACINGS.items():
        lots = _open_lots(store, policy)
        for lot in lots:
            if snapshot.eth_price >= float(lot["target_price"]):
                store.connection.execute(
                    "UPDATE shadow_lots SET closed_at=?,exit_price=? WHERE id=?",
                    (snapshot.timestamp.isoformat(), snapshot.eth_price, lot["id"]),
                )
        lots = _open_lots(store, policy)
        active = sum(float(lot["usd"]) for lot in lots)
        available = max(0.0, config.strategy.total_capital_usd - active)
        if available < config.strategy.min_lot_usd or len(lots) >= config.strategy.max_open_lots:
            continue
        rung = peak * (1 - spacing)
        occupied = [float(lot["entry_price"]) for lot in lots]
        width = max(0.004, spacing * 0.35)
        while any(abs(entry / rung - 1) <= width for entry in occupied):
            rung *= 1 - spacing
        if snapshot.eth_price > rung:
            continue
        depth = len(lots)
        desired = config.strategy.base_lot_usd + depth * config.strategy.lot_step_usd
        runway = available / max(1, config.strategy.min_remaining_slots - depth)
        usd = math.floor(min(config.strategy.max_lot_usd, desired, runway, available) / 25) * 25
        if usd < config.strategy.min_lot_usd:
            continue
        store.connection.execute(
            "INSERT INTO research_decisions(created_at,protocol_version,policy,action,market_price,reference_price,suggested_usd,features_json,metrics_json) VALUES(?,?,?,?,?,?,?,?,?)",
            (snapshot.timestamp.isoformat(), PROTOCOL_VERSION, policy, "SHADOW_ADD", snapshot.eth_price,
             rung, usd, json.dumps(snapshot.features), json.dumps(snapshot.metrics)),
        )
        store.connection.execute(
            "INSERT INTO shadow_lots(protocol_version,policy,opened_at,entry_price,usd,target_price) VALUES(?,?,?,?,?,?)",
            (PROTOCOL_VERSION, policy, snapshot.timestamp.isoformat(), rung, usd,
             rung * (1 + config.strategy.take_profit_pct)),
        )
    _observe_challenger(snapshot, store, config, peak)
    _resolve_counterfactuals(snapshot, store, config.strategy.outcome_hours)
    store.connection.commit()


def _stable_regime(snapshot: MarketSnapshot, store: Store) -> tuple[str, str, float]:
    history = store.observations(1440)
    prices = [float(row["eth_price"]) for row in history] + [snapshot.eth_price]
    # Use the complete exchange series. Local observations may contain only a
    # few hours after a restart and must never masquerade as a 24-hour return.
    ret24 = float(snapshot.metrics.get("eth_return_24h", 0))
    runup = max(prices) / min(prices) - 1 if len(prices) >= 1200 else 0.0
    raw = "RUN_UP" if ret24 >= .04 else "SELL_OFF" if ret24 <= -.04 else "HIGH_VOL_CHOP" if runup >= .08 else "NORMAL_CHOP"
    state = json.loads(store.setting("controller_1_3_state", "{}") or "{}")
    stable = state.get("stable", "NORMAL_CHOP"); pending = state.get("pending", stable)
    count = int(state.get("count", 0)); held = int(state.get("held", 0)) + 1
    if raw == stable: pending, count = stable, 0
    else:
        pending, count = (raw, 1) if pending != raw else (pending, count + 1)
        if count >= (3 if raw == "SELL_OFF" else 6) and held >= 12:
            stable, pending, count, held = raw, raw, 0, 0
    store.set_settings({"controller_1_3_state": json.dumps({"stable": stable, "pending": pending, "count": count, "held": held})})
    return stable, raw, ret24


def _observe_challenger(snapshot: MarketSnapshot, store: Store, config: AppConfig, peak: float) -> None:
    stable, raw, ret24 = _stable_regime(snapshot, store)
    spacing = {"RUN_UP": .006, "SELL_OFF": .03, "HIGH_VOL_CHOP": .01, "NORMAL_CHOP": .006}[stable]
    velocity = float(snapshot.metrics.get("downside_velocity_5m", 0))
    flow = float(snapshot.metrics.get("trade_flow_imbalance", 0))
    book = float(snapshot.metrics.get("book_imbalance", 0))
    ret6 = float(snapshot.metrics.get("eth_return_6h", 0))
    fast_now = ret6 <= -.03 or (velocity <= -.004 and flow <= -.10) or (velocity <= -.008 and book <= -.20)
    risk = json.loads(store.setting("controller_1_3_risk", "{}") or "{}")
    latched = bool(risk.get("latched"))
    recovery_count = int(risk.get("recovery_count", 0))
    if fast_now:
        latched, recovery_count = True, 0
    # A timer cannot prove recovery. Release only after six consecutive live
    # crypto observations reclaim VWAP with non-negative velocity and flow.
    recovery_now = (float(snapshot.metrics.get("vwap_distance_pct", -1)) >= 0
                    and velocity >= 0 and flow >= 0 and book >= -0.05)
    if latched and not fast_now:
        recovery_count = recovery_count + 1 if recovery_now else 0
        if recovery_count >= 6:
            latched, recovery_count = False, 0
    risk_state = "POST_TRANSITION_RISK" if latched and not fast_now else ("TRANSITION_DOWNSIDE" if latched else stable)
    if latched: spacing = max(spacing, .02)
    store.set_settings({"controller_1_3_risk": json.dumps({"latched": latched, "recovery_count": recovery_count,
                                                           "state": risk_state}),
                        "controller_1_3_effective": json.dumps({"spacing": spacing, "fast_downside": latched,
                                                                "risk_state": risk_state})})
    lots = _open_lots(store, CHALLENGER)
    for lot in lots:
        if snapshot.eth_price >= float(lot["target_price"]):
            store.connection.execute("UPDATE shadow_lots SET closed_at=?,exit_price=? WHERE id=?",
                                     (snapshot.timestamp.isoformat(), snapshot.eth_price, lot["id"]))
    lots = _open_lots(store, CHALLENGER); active = sum(float(x["usd"]) for x in lots)
    if lots:
        elapsed = (snapshot.timestamp - datetime.fromisoformat(lots[-1]["opened_at"])).total_seconds()
        if elapsed < 1800: return
    available = max(0.0, 2000.0 - active)
    if available < 100 or len(lots) >= 10: return
    rung = peak * (1 - spacing); occupied = [float(x["entry_price"]) for x in lots]
    while any(abs(entry / rung - 1) <= max(.004, spacing * .35) for entry in occupied): rung *= 1 - spacing
    if snapshot.eth_price > rung: return
    desired = 100 + (50 * len(lots) if stable == "SELL_OFF" else 0)
    usd = math.floor(min(400, desired, available / max(1, 10 - len(lots)), available) / 25) * 25
    if usd < 100: return
    metrics = {**snapshot.metrics, "controller_stable_regime": stable, "controller_raw_regime": raw,
               "controller_live_return_24h": ret24, "controller_spacing": spacing,
               "controller_fast_downside": latched, "controller_risk_state": risk_state,
               "controller_recovery_count": recovery_count}
    store.connection.execute("INSERT INTO research_decisions(created_at,protocol_version,policy,action,market_price,reference_price,suggested_usd,features_json,metrics_json) VALUES(?,?,?,?,?,?,?,?,?)",
                             (snapshot.timestamp.isoformat(), PROTOCOL_VERSION, CHALLENGER, "SHADOW_ADD", snapshot.eth_price, rung, usd, json.dumps(snapshot.features), json.dumps(metrics)))
    store.connection.execute("INSERT INTO shadow_lots(protocol_version,policy,opened_at,entry_price,usd,target_price) VALUES(?,?,?,?,?,?)",
                             (PROTOCOL_VERSION, CHALLENGER, snapshot.timestamp.isoformat(), rung, usd, rung * 1.05))


def _resolve_counterfactuals(snapshot: MarketSnapshot, store: Store, outcome_hours: int) -> None:
    pending = store.connection.execute(
        "SELECT * FROM research_decisions WHERE protocol_version=? AND resolved=0", (PROTOCOL_VERSION,)
    ).fetchall()
    for row in pending:
        created = datetime.fromisoformat(row["created_at"])
        age = (snapshot.timestamp - created).total_seconds() / 3600
        observations = store.connection.execute(
            "SELECT observed_at,eth_price FROM observations WHERE observed_at>=? ORDER BY observed_at",
            (row["created_at"],),
        ).fetchall()
        if not observations:
            continue
        entry = float(row["reference_price"])
        prices = [float(item["eth_price"]) for item in observations]
        target_index = next((i for i, value in enumerate(prices) if value >= entry * 1.05), None)
        if target_index is None and age < outcome_hours:
            continue
        outcome = "CYCLED_5PCT" if target_index is not None else "STILL_DEPLOYED"
        hours = ((datetime.fromisoformat(observations[target_index]["observed_at"]) - created).total_seconds() / 3600
                 if target_index is not None else None)
        store.connection.execute(
            "UPDATE research_decisions SET resolved=1,outcome_type=?,resolved_at=?,max_up_pct=?,max_down_pct=?,time_to_target_hours=? WHERE id=?",
            (outcome, snapshot.timestamp.isoformat(), max(prices) / entry - 1,
             min(prices) / entry - 1, hours, row["id"]),
        )


def summary(store: Store, capital: float = 2000.0) -> dict:
    policies = []
    for policy in [*SPACINGS, *FAILED_CHALLENGERS, CHALLENGER]:
        row = store.connection.execute(
            "SELECT COUNT(*) samples,SUM(resolved) resolved,SUM(CASE WHEN outcome_type='CYCLED_5PCT' THEN 1 ELSE 0 END) cycles,AVG(CASE WHEN outcome_type='CYCLED_5PCT' THEN time_to_target_hours END) avg_hours FROM research_decisions WHERE protocol_version=? AND policy=?",
            (PROTOCOL_VERSION, policy),
        ).fetchone()
        lots = store.connection.execute(
            "SELECT COUNT(*) open_count,COALESCE(SUM(usd),0) deployed FROM shadow_lots WHERE protocol_version=? AND policy=? AND closed_at IS NULL",
            (PROTOCOL_VERSION, policy),
        ).fetchone()
        state = json.loads(store.setting("controller_1_3_state", "{}") or "{}") if policy == CHALLENGER else {}
        effective = json.loads(store.setting("controller_1_3_effective", "{}") or "{}") if policy == CHALLENGER else {}
        challenger_spacing = effective.get("spacing") if policy == CHALLENGER else None
        shown_spacing = challenger_spacing if policy == CHALLENGER else SPACINGS.get(policy)
        policies.append({"policy": policy, "spacing": shown_spacing, "samples": int(row["samples"] or 0),
                         "resolved": int(row["resolved"] or 0), "cycles": int(row["cycles"] or 0),
                         "average_cycle_hours": row["avg_hours"], "open_lots": int(lots["open_count"] or 0),
                         "deployed": float(lots["deployed"] or 0), "available": max(0.0, capital - float(lots["deployed"] or 0)),
                         "state": ((effective.get("risk_state") or state.get("stable")) if policy == CHALLENGER else ("FAILED_FROZEN" if policy in FAILED_CHALLENGERS else None))})
    return {"protocol_version": PROTOCOL_VERSION, "mode": "RESEARCH_BASELINE",
            "promotion_status": "CONTROLLER_1_3_VALIDATION_PENDING", "policies": policies}
