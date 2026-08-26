from __future__ import annotations

import json
import math
import shlex
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone

from .config import AppConfig
from .market import MarketSnapshot
from .store import Store


@dataclass
class Decision:
    action: str
    phase: str
    score: float
    price: float
    target: float
    suggested_usd: float
    target_pct: float
    reasons: list[str]
    hermes_note: str = ""


def _sigmoid(value: float) -> float:
    return 1.0 / (1.0 + math.exp(-value))


def _legacy_decide(snapshot: MarketSnapshot, store: Store, config: AppConfig) -> Decision:
    weights = store.weights()
    raw = -0.35 + sum(weights.get(name, 0) * value for name, value in snapshot.features.items())
    score = 100.0 * _sigmoid(raw)
    all_lots = store.open_lots()
    lots = store.managed_open_lots()
    reasons: list[str] = []
    falling = snapshot.metrics.get("downside_velocity_5m", 0) < -0.0025 and snapshot.features.get("downside_deceleration", 0) < 0
    stabilizing = snapshot.features.get("downside_deceleration", 0) > 0.15 and snapshot.features.get("pullback_depth", 0) > 0.05
    confirmed = stabilizing and (snapshot.features.get("vwap_reclaim", 0) > 0 or snapshot.features.get("trade_flow", 0) > 0.10)
    cooling = snapshot.metrics.get("vwap_distance_pct", 0) > snapshot.metrics.get("atr_pct", 0) * 0.8 and snapshot.features.get("trade_flow", 0) < -0.08
    phase = "FALLING — PROTECT RESERVE" if falling else "COOLING — CONSIDER HARVEST" if cooling and all_lots else "ADD WINDOW" if confirmed else "PULLBACK STABILIZING" if stabilizing else "MONITORING"
    if snapshot.features.get("pullback_depth", 0) > 0.1:
        reasons.append(f"pullback is {abs(float(snapshot.metrics.get('vwap_distance_pct', 0))):.2%} from 20m VWAP")
    if snapshot.features.get("downside_deceleration", 0) > 0.15:
        reasons.append("downside momentum is decelerating")
    if snapshot.features.get("book_support", 0) > 0.10:
        reasons.append("bid depth is absorbing pressure")
    if snapshot.features.get("trade_flow", 0) > 0.10:
        reasons.append("aggressive trade flow has turned positive")
    if snapshot.features["vix_relief"] < -0.4:
        reasons.append("VIX is a material risk headwind")
    if snapshot.features["news_sentiment"] < -0.25:
        reasons.append("headline tone is negative")
    if snapshot.features.get("oi_flush", 0) > 0:
        reasons.append("open interest is contracting during the pullback")
    if snapshot.features.get("funding_relief", 0) > 0.25:
        reasons.append("Binance perpetual funding is providing contrarian relief")
    action = "WAIT"
    last_entry = float(lots[-1]["entry_price"]) if lots else None
    atr_pct = float(snapshot.metrics.get("atr_pct", config.strategy.min_drop_from_last_buy_pct))
    required_spacing = max(config.strategy.min_drop_from_last_buy_pct, atr_pct * config.strategy.ladder_atr_multiple)
    spacing_ok = last_entry is None or snapshot.eth_price <= last_entry * (1 - required_spacing)
    last_alert = store.last_alert_time()
    cooldown_ok = last_alert is None or (snapshot.timestamp - last_alert).total_seconds() >= config.strategy.cooldown_minutes * 60
    working_capital = max(0.0, config.strategy.total_capital_usd - config.strategy.protected_reserve_usd)
    active_managed = sum(float(lot["entry_price"]) * float(lot["amount_eth"]) for lot in lots)
    available = max(0.0, working_capital - active_managed)
    if cooling and all_lots:
        action = "HARVEST — MOMENTUM COOLING"
        reasons.append("price is extended while buying pressure fades")
    elif falling:
        reasons.append("decline is still accelerating; preserve the next ladder slot")
    elif len(lots) >= config.strategy.max_open_lots:
        reasons.append("maximum open-lot limit reached")
    elif not spacing_ok:
        reasons.append(f"next ladder requires {required_spacing:.2%} below the last lot")
    elif not cooldown_ok:
        reasons.append("alert cooldown is active")
    elif confirmed and score >= config.strategy.strong_alert_score:
        action = "BUY — STRONG SETUP"
    elif confirmed and score >= config.strategy.alert_score:
        action = "BUY — SETUP"
    elif not reasons:
        reasons.append("conditions are mixed; no statistical edge yet")
    harvest_pct = max(config.strategy.harvest_min_pct, atr_pct * config.strategy.harvest_atr_multiple)
    suggested = 0.0
    if action.startswith("BUY"):
        quality = max(0.0, min(1.0, (score - config.strategy.alert_score) / max(1.0, 100.0 - config.strategy.alert_score)))
        depth = max(0.0, min(1.0, snapshot.features.get("pullback_depth", 0.0)))
        confirmation = sum(max(0.0, snapshot.features.get(name, 0.0)) for name in ("downside_deceleration", "trade_flow", "book_support")) / 3.0
        calculated = config.strategy.base_lot_usd * (0.80 + 0.55 * quality) + 60.0 * depth + 40.0 * confirmation
        calculated = round(calculated / 25.0) * 25.0
        suggested = min(config.strategy.max_lot_usd, max(config.strategy.min_lot_usd, calculated), available)
        if suggested < config.strategy.min_lot_usd:
            action = "WAIT"
            suggested = 0.0
            reasons.insert(0, "managed working-capital limit reached; protected reserve remains untouched")
        else:
            reasons.insert(0, f"${suggested:.0f} uses signal quality and pullback depth; ${available - suggested:.0f} working capital remains")
    return Decision(action, phase, score, snapshot.eth_price, snapshot.eth_price * (1 + harvest_pct), suggested, harvest_pct, reasons[:4])


def decide(snapshot: MarketSnapshot, store: Store, config: AppConfig) -> Decision:
    """Run the portfolio cascade; a crossed rung is eligible unless danger is proven."""
    price = snapshot.eth_price
    target_pct = config.strategy.take_profit_pct
    managed = store.managed_open_lots()
    # The entire dedicated pool is available to CASCADE.  "Available" cash is
    # runway, not a permanently protected reserve.
    working = config.strategy.total_capital_usd
    active = sum(float(lot["entry_price"]) * float(lot["amount_eth"]) for lot in managed)
    available = max(0.0, working - active)
    atr = max(0.001, float(snapshot.metrics.get("atr_pct", 0.003)))
    learned = store.cascade_profile()
    spacing_factor = 1.0
    size_adjustment = 0.0
    if learned["samples"] >= 5:
        if float(learned["cycle_rate"] or 0) >= 0.70 and float(learned["median_lock_hours"] or 999) <= 24:
            spacing_factor, size_adjustment = 0.90, 25.0
        elif float(learned["cycle_rate"] or 0) < 0.40 or float(learned["median_lock_hours"] or 0) >= 60:
            spacing_factor, size_adjustment = 1.10, -25.0
    # Historical validation supplies the broad 3% prior.  Live volatility and
    # completed-cycle evidence may move it, but cannot collapse it back to the
    # previously unvalidated 0.6% clustering.
    historical_prior = config.strategy.historical_rung_prior_pct
    spacing = min(config.strategy.max_rung_spacing_pct,
                  max(config.strategy.min_drop_from_last_buy_pct,
                      historical_prior * spacing_factor,
                      atr * config.strategy.ladder_atr_multiple))
    observations = store.observations(config.strategy.anchor_lookback_observations)
    observed_peak = max([float(row["eth_price"]) for row in observations] + [price])

    anchor = float(managed[-1]["entry_price"]) if managed else observed_peak
    next_rung = anchor * (1.0 - spacing)
    if price > next_rung:
        return Decision("MONITOR — NEXT DIP RUNG", "CASCADE ACTIVE", 0.0, price,
                        next_rung, 0.0, target_pct,
                        [f"next add review at ${next_rung:,.2f} ({spacing:.2%} below the anchor)",
                         f"${available:,.0f} of the dedicated pool remains deployable"])

    if len(managed) >= config.strategy.max_open_lots or available < config.strategy.min_lot_usd:
        return Decision("BLOCK — CAPITAL LIMIT", "RUNG REACHED", 0.0, price,
                        price * (1 + target_pct), 0.0, target_pct,
                        ["dedicated capital or layer limit reached"])

    velocity = float(snapshot.metrics.get("downside_velocity_5m", 0.0))
    previous_velocity = float(snapshot.metrics.get("previous_velocity_5m", 0.0))
    flow = float(snapshot.metrics.get("trade_flow_imbalance", 0.0))
    book = float(snapshot.metrics.get("book_imbalance", 0.0))
    btc = float(snapshot.metrics.get("btc_return_24h", 0.0))
    news_risk = float(snapshot.metrics.get("news_event_risk", 0.0))
    news_tone = float(snapshot.metrics.get("news_sentiment", 0.0))
    accelerating = velocity < -0.006 and velocity < previous_velocity * 1.25
    danger_votes = sum((accelerating, flow < -0.35 and book < -0.20,
                        btc < -0.06, news_risk > 0.80 and news_tone < -0.35))
    if danger_votes >= 2:
        return Decision("BLOCK — EXCEPTIONAL DOWNSIDE", "RUNG VETO",
                        100.0 * danger_votes / 4.0, price, price * (1 + target_pct),
                        0.0, target_pct,
                        ["multiple independent danger signals agree; skip this rung only",
                         "the next lower rung remains eligible for a fresh review"])

    cooldown = store.last_alert_time()
    if cooldown and (snapshot.timestamp - cooldown).total_seconds() < config.strategy.cooldown_minutes * 60:
        return Decision("MONITOR — RUNG ALREADY ALERTED", "CASCADE ACTIVE", 0.0, price,
                        next_rung, 0.0, target_pct, ["duplicate alert suppressed"])

    depth = len(managed)
    # Small upper rungs preserve more of the fully deployable pool for lower
    # prices; size grows with depth.  This is capital scheduling, not a reserve.
    desired = config.strategy.base_lot_usd + depth * config.strategy.lot_step_usd + size_adjustment
    remaining_slots = max(1, config.strategy.min_remaining_slots - depth)
    runway_cap = available / remaining_slots
    suggested = min(config.strategy.max_lot_usd, desired, runway_cap, available)
    suggested = math.floor(suggested / 25.0) * 25.0
    if suggested < config.strategy.min_lot_usd:
        suggested = min(available, config.strategy.min_lot_usd)
    return Decision("ADD — DIP RUNG", "CASCADE DEPLOYMENT",
                    max(0.0, 100.0 - danger_votes * 25.0), price,
                    price * (1 + target_pct), suggested, target_pct,
                    [f"price crossed the volatility-scaled rung ({spacing:.2%})",
                     f"active layer {depth + 1}: ${suggested:.0f}; ${available - suggested:.0f} working capital remains",
                     (f"learned from {learned['samples']} completed/lock-time layer outcomes"
                      if learned["samples"] >= 5 else "learning remains neutral until five layer outcomes exist"),
                     "no multi-signal exceptional downside case justifies skipping this layer"])


def ask_hermes(command: str, snapshot: MarketSnapshot, decision: Decision) -> str:
    if not command:
        return ""
    prompt = {
        "role": "risk reviewer",
        "instruction": "Review this ETH entry signal. Return one concise sentence; do not override risk limits.",
        "market": snapshot.metrics,
        "decision": decision.__dict__,
    }
    try:
        result = subprocess.run(shlex.split(command), input=json.dumps(prompt), text=True, capture_output=True, timeout=30, check=True)
        return result.stdout.strip()[:500]
    except Exception as exc:
        return f"Hermes unavailable ({exc.__class__.__name__})"


def format_decision(decision: Decision, warnings: list[str]) -> str:
    if decision.action.startswith("ADD"):
        return "\n".join([
            "CASCADE — ADD",
            f"Amount: ${decision.suggested_usd:,.0f}",
            f"ETH: ${decision.price:,.2f}",
            f"5% target: ${decision.target:,.2f}",
            f"State: {decision.phase}",
        ])
    lines = [
        f"CASCADE: {decision.action}",
        f"Phase: {decision.phase}",
        f"ETH: ${decision.price:,.2f}",
    ]
    if decision.action.startswith("ADD"):
        lines.append(f"Suggested lot: ${decision.suggested_usd:,.2f}")
        lines.append(f"Active harvest (+{decision.target_pct:.2%}): ${decision.target:,.2f}")
    elif decision.action.startswith("HARVEST"):
        lines.append("Review profitable lots for a partial or full harvest.")
    if decision.reasons:
        lines.append("Why: " + "; ".join(decision.reasons))
    if decision.hermes_note:
        lines.append("Hermes: " + decision.hermes_note)
    if warnings:
        lines.append("Data note: " + "; ".join(warnings[:2]))
    lines.append("Decision support only — verify price and risk before trading.")
    return "\n".join(lines)
