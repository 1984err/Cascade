from __future__ import annotations

import json
import math
from datetime import datetime, timedelta

from .config import AppConfig
from .engine import Decision
from .market import MarketSnapshot
from .store import Store


VERSION = "CONTROLLER_1.4"


def decide(snapshot: MarketSnapshot, store: Store, config: AppConfig) -> tuple[Decision, str | None]:
    """Provisional downside-resumption controller using real inventory."""
    state = json.loads(store.setting("controller_1_3_state", "{}") or "{}")
    effective = json.loads(store.setting("controller_1_3_effective", "{}") or "{}")
    background = state.get("stable", "NORMAL_CHOP")
    # Until close-spacing trend authority is validated, every operational rung
    # defaults to the historically tested downside-resumption floor.
    spacing = .02
    regime = "DOWNSIDE_RESUMPTION"
    observations = store.observations(config.strategy.anchor_lookback_observations)
    peak = max([float(row["eth_price"]) for row in observations] + [snapshot.eth_price])
    lots = store.managed_open_lots()
    active = sum(float(row["entry_price"]) * float(row["amount_eth"]) for row in lots)
    available = max(0.0, config.strategy.total_capital_usd - active)
    last = store.connection.execute(
        "SELECT created_at,entry_price FROM recommendations WHERE action LIKE 'ADD — CONTROLLER 1.4%' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    newest_real = max((datetime.fromisoformat(row["opened_at"]) for row in lots), default=None)
    if last:
        alerted_at = datetime.fromisoformat(last["created_at"])
        age = (snapshot.timestamp - alerted_at).total_seconds()
        executed = bool(newest_real and newest_real >= alerted_at)
        if not executed and 0 <= age <= 600 and snapshot.eth_price <= float(last["entry_price"]) * 1.003:
            return Decision("ADD ACTIVE — CONTROLLER 1.4", f"{VERSION} · ACTIVE DIRECTIVE", 0,
                            snapshot.eth_price, snapshot.eth_price * 1.05, 100, .05,
                            [f"recent $100 add at ${float(last['entry_price']):,.2f} remains active",
                             "execute once, record the fill, or allow the 10-minute validity window to expire"]), None
    occupied = [float(row["entry_price"]) for row in lots]
    cutoff = (snapshot.timestamp - timedelta(hours=24)).isoformat()
    occupied += [float(row[0]) for row in store.connection.execute(
        "SELECT entry_price FROM recommendations WHERE created_at>=? AND action LIKE 'ADD — CONTROLLER 1.4%'",
        (cutoff,),
    )]
    last_rung = store.setting("controller_1_4_last_rung")
    if last_rung:
        occupied.append(float(last_rung))
    # Each new rung is anchored to the latest actual fill. A rolling market peak
    # is used only before CASCADE has a real managed layer.
    anchor = float(lots[-1]["entry_price"]) if lots else peak
    rung = anchor * (1 - spacing)
    width = max(.004, spacing * .35)
    while any(abs(entry / rung - 1) <= width for entry in occupied):
        rung *= 1 - spacing
    phase = f"{VERSION} · {regime}"
    candidate = json.loads(store.setting("controller_1_4_candidate", "{}") or "{}")
    same_candidate = candidate and abs(float(candidate.get("rung", 0)) / rung - 1) < .001
    if snapshot.eth_price > rung * 1.005:
        if candidate:
            store.delete_settings(["controller_1_4_candidate"])
        return Decision("WAIT — NEXT CASCADE RUNG", phase, 0, snapshot.eth_price, rung, 0,
                        config.strategy.take_profit_pct,
                        [f"next distinct rung is ${rung:,.2f} ({spacing:.2%} spacing)",
                         f"${available:,.0f} real CASCADE capital remains"]), None
    if snapshot.eth_price > rung and not same_candidate:
        return Decision("WAIT — NEXT CASCADE RUNG", phase, 0, snapshot.eth_price, rung, 0,
                        config.strategy.take_profit_pct,
                        [f"next rung is ${rung:,.2f}, 2.00% below the latest real layer"]), None
    if available < 100 or len(lots) >= 10:
        return Decision("WAIT — CAPITAL CAPACITY", phase, 0, snapshot.eth_price,
                        snapshot.eth_price * 1.05, 0, .05,
                        ["real CASCADE capital or ten-layer capacity is fully allocated"]), None
    if last and (snapshot.timestamp - datetime.fromisoformat(last[0])).total_seconds() < 1800:
        lower_step = float(last["entry_price"]) * (1 - width)
        return Decision("WAIT — DEPLOYMENT PACING", phase, 0, snapshot.eth_price, rung, 0, .05,
                        ["one operational layer per 30-minute decline step",
                         f"no repeated add; a new lower step must reach approximately ${lower_step:,.2f} or below"]), None
    if last and snapshot.eth_price > float(last["entry_price"]) * (1 - spacing):
        return Decision("WAIT — NO NEW LOWER STEP", phase, 0, snapshot.eth_price, rung, 0, .05,
                        [f"last alert was ${float(last['entry_price']):,.2f}; the required {spacing:.2%} lower step has not formed",
                         "no repeated add at approximately the same price"]), None
    metrics = snapshot.metrics
    velocity = float(metrics.get("downside_velocity_5m", 0))
    flow = float(metrics.get("trade_flow_imbalance", 0))
    vwap = float(metrics.get("vwap_distance_pct", 0))
    book = float(metrics.get("book_imbalance", 0))
    ret6 = float(metrics.get("eth_return_6h", 0))
    still_falling = (ret6 <= -.03 or velocity <= -.0025 or flow <= -.35
                     or (vwap < 0 and velocity < 0))
    stabilized = velocity >= 0 and flow >= -.10 and vwap >= -.001 and book >= -.20
    count = int(candidate.get("count", 0)) if same_candidate else 0
    count = count + 1 if stabilized and not still_falling else 0
    store.set_settings({"controller_1_4_candidate": json.dumps({"rung": rung, "count": count,
                                                                 "last_price": snapshot.eth_price})})
    if count < 3:
        return Decision("WAIT — RUNG HIT, DECLINE NOT STABILIZED", phase, 0, snapshot.eth_price, rung, 0, .05,
                        [f"2.00% rung ${rung:,.2f} is eligible, but no ADD is authorized",
                         f"recovery confirmation {count}/3; velocity {velocity:+.2%}, flow {flow:+.2f}, VWAP {vwap:+.2%}",
                         "a falling market resets confirmation to zero"]), None
    depth = len(lots)
    desired = 100 + (50 * depth if background == "SELL_OFF" else 0)
    runway = available / max(1, 10 - depth)
    usd = math.floor(min(400, desired, runway, available) / 25) * 25
    if usd < 100:
        return Decision("WAIT — PRESERVE RUNWAY", phase, 0, snapshot.eth_price, rung, 0, .05,
                        ["remaining capital cannot support the planned lower layers"]), None
    signature = f"{VERSION}:{round(rung, 2):.2f}"
    return Decision("ADD — CONTROLLER 1.4 RUNG", phase, 0, snapshot.eth_price,
                    snapshot.eth_price * 1.05, usd, .05,
                    [f"distinct {regime.lower().replace('_', ' ')} rung crossed at ${rung:,.2f}",
                     f"add ${usd:.0f}; ${available - usd:.0f} real CASCADE capital remains",
                     f"effective spacing {spacing:.2%}; decline stabilized for 3 consecutive reads",
                     "provisional downside-resumption rule; outcome will be recorded for learning"]), signature
