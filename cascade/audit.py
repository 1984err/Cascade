from __future__ import annotations

import hashlib
import random
from datetime import datetime, timedelta

from .market import MarketSnapshot
from .store import Store


AUDIT_PROTOCOL = "CASCADE-AUDIT-3.0"
CAPITAL = 2000.0
ENTRY_COST = 0.001
EXIT_COST = 0.001
TARGET = 0.05
BLOCK_HOURS = 72
RANDOM_SEEDS = 20


def observe(snapshot: MarketSnapshot, store: Store) -> None:
    """Maintain non-overlapping forward blocks and evaluate only completed blocks."""
    block = store.connection.execute(
        "SELECT * FROM audit_blocks WHERE protocol_version=? AND status='OPEN' ORDER BY id DESC LIMIT 1",
        (AUDIT_PROTOCOL,),
    ).fetchone()
    if block is None:
        start = snapshot.timestamp
        store.connection.execute(
            "INSERT INTO audit_blocks(protocol_version,started_at,ends_at,start_price) VALUES(?,?,?,?)",
            (AUDIT_PROTOCOL, start.isoformat(), (start + timedelta(hours=BLOCK_HOURS)).isoformat(), snapshot.eth_price),
        )
        store.connection.commit()
        return
    if snapshot.timestamp < datetime.fromisoformat(block["ends_at"]):
        return
    rows = store.connection.execute(
        "SELECT observed_at,eth_price FROM observations WHERE observed_at>=? AND observed_at<=? ORDER BY observed_at",
        (block["started_at"], block["ends_at"]),
    ).fetchall()
    if len(rows) < 2:
        return
    path = [(datetime.fromisoformat(row["observed_at"]), float(row["eth_price"])) for row in rows]
    _evaluate_block(store, block, path)
    store.connection.execute(
        "UPDATE audit_blocks SET status='COMPLETE',completed_at=?,end_price=? WHERE id=?",
        (snapshot.timestamp.isoformat(), path[-1][1], block["id"]),
    )
    # The next block begins only after the prior outcome horizon has ended.
    start = snapshot.timestamp
    store.connection.execute(
        "INSERT INTO audit_blocks(protocol_version,started_at,ends_at,start_price) VALUES(?,?,?,?)",
        (AUDIT_PROTOCOL, start.isoformat(), (start + timedelta(hours=BLOCK_HOURS)).isoformat(), snapshot.eth_price),
    )
    store.connection.commit()


def _evaluate_block(store: Store, block, path: list[tuple[datetime, float]]) -> None:
    start, end = path[0][0], path[-1][0]
    context_rows = store.connection.execute(
        "SELECT created_at,market_price,suggested_usd FROM research_decisions "
        "WHERE protocol_version='CASCADE-RESEARCH-2.0' AND policy='context_v1' AND created_at>=? AND created_at<=? ORDER BY created_at",
        (start.isoformat(), end.isoformat()),
    ).fetchall()
    context_entries = [(datetime.fromisoformat(row["created_at"]), float(row["market_price"]),
                        float(row["suggested_usd"])) for row in context_rows]
    strategies: list[tuple[str, int, list[tuple[datetime, float, float]]]] = [
        ("cash", -1, []),
        ("buy_hold", -1, [(start, path[0][1], CAPITAL)]),
        ("fixed_schedule_dca", -1, _scheduled_entries(path, 4, CAPITAL / 4)),
        ("plain_fixed_2_ladder", -1, _ladder_entries(path, 0.02, 100.0)),
        ("context_v1", -1, context_entries),
        ("signal_ablation", -1, _ladder_entries(path, 0.02, 100.0)),
    ]
    eligible = _hourly_opportunities(path)
    matched_count = len(context_entries)
    for seed in range(RANDOM_SEEDS):
        rng = random.Random(_seed(block["started_at"], seed))  # nosec B311: reproducible research control, not security
        chosen = sorted(rng.sample(eligible, min(matched_count, len(eligible))), key=lambda item: item[0])
        strategies.append(("random_matched", seed, [(ts, price, 100.0) for ts, price in chosen]))
    for policy, seed, entries in strategies:
        _simulate(store, int(block["id"]), policy, seed, path, entries)


def _scheduled_entries(path, count: int, usd: float):
    if not path:
        return []
    indexes = sorted({round(i * (len(path) - 1) / max(1, count - 1)) for i in range(count)})
    return [(path[index][0], path[index][1], usd) for index in indexes]


def _ladder_entries(path, spacing: float, usd: float):
    entries, anchor = [], path[0][1]
    entries.append((path[0][0], path[0][1], usd))
    for ts, price in path[1:]:
        if len(entries) >= int(CAPITAL / usd):
            break
        if price <= anchor * (1 - spacing):
            entries.append((ts, price, usd)); anchor = price
    return entries


def _hourly_opportunities(path):
    seen, result = set(), []
    for ts, price in path:
        key = ts.replace(minute=0, second=0, microsecond=0)
        if key not in seen:
            seen.add(key); result.append((ts, price))
    return result


def _seed(started_at: str, seed: int) -> int:
    return int(hashlib.sha256(f"{started_at}:{seed}".encode()).hexdigest()[:16], 16)


def _simulate(store: Store, block_id: int, policy: str, seed: int,
              path: list[tuple[datetime, float]], entries: list[tuple[datetime, float, float]]) -> None:
    cash, inventory, fees, realized = CAPITAL, 0.0, 0.0, 0.0
    open_lots: list[dict] = []
    ledger, equity_path = [], []
    entry_index = 0
    peak_risk, capital_hours, prior_ts = 0.0, 0.0, path[0][0]
    cycles = 0

    def record(ts, event, mark):
        liquidation = inventory * mark * (1 - EXIT_COST)
        equity = cash + liquidation
        ledger.append((ts.isoformat(), event, cash, inventory, mark, realized, fees, equity))
        equity_path.append(equity)

    for ts, mark in path:
        deployed = sum(lot["usd"] for lot in open_lots)
        capital_hours += deployed * max(0.0, (ts - prior_ts).total_seconds()) / 3600
        prior_ts = ts
        for lot in list(open_lots):
            if mark >= lot["target"]:
                proceeds = lot["qty"] * lot["target"] * (1 - EXIT_COST)
                exit_fee = lot["qty"] * lot["target"] * EXIT_COST
                cash += proceeds; inventory -= lot["qty"]; fees += exit_fee
                realized += proceeds - lot["usd"]
                open_lots.remove(lot); cycles += 1
                record(ts, "TARGET_EXIT", lot["target"])
        while entry_index < len(entries) and entries[entry_index][0] <= ts:
            entry_ts, entry_price, requested = entries[entry_index]; entry_index += 1
            usd = min(requested, cash)
            if usd <= 0:
                continue
            fee = usd * ENTRY_COST
            qty = (usd - fee) / entry_price
            cash -= usd; inventory += qty; fees += fee
            open_lots.append({"usd": usd, "qty": qty, "target": entry_price * (1 + TARGET)})
            peak_risk = max(peak_risk, sum(lot["usd"] for lot in open_lots))
            record(entry_ts, "ENTRY", entry_price)
        # Keep the durable ledger event-based; the in-memory mark series is
        # sufficient for drawdown and avoids millions of redundant rows.
        equity_path.append(cash + inventory * mark * (1 - EXIT_COST))
    terminal = path[-1][1]
    terminal_proceeds = inventory * terminal * (1 - EXIT_COST)
    terminal_fee = inventory * terminal * EXIT_COST
    unrealized = terminal_proceeds - sum(lot["usd"] for lot in open_lots)
    fees += terminal_fee
    cash += terminal_proceeds; inventory = 0.0
    record(path[-1][0], "FORCED_TERMINAL_LIQUIDATION", terminal)
    terminal_equity = cash
    peak, max_dd = CAPITAL, 0.0
    for equity in equity_path:
        peak = max(peak, equity); max_dd = min(max_dd, equity / peak - 1)
    expected = CAPITAL + realized + unrealized
    reconciliation_error = terminal_equity - expected
    store.connection.execute(
        "INSERT OR REPLACE INTO audit_results(block_id,policy,seed,committed_capital,terminal_equity,net_return,realized_pnl,unrealized_pnl,execution_cost,entries,completed_cycles,peak_capital_at_risk,capital_hours,max_drawdown,reconciliation_error) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (block_id, policy, seed, CAPITAL, terminal_equity, terminal_equity / CAPITAL - 1,
         realized, unrealized, fees, len(entries), cycles, peak_risk, capital_hours, max_dd, reconciliation_error),
    )
    store.connection.executemany(
        "INSERT INTO audit_ledger(block_id,policy,seed,occurred_at,event,cash,inventory_eth,mark_price,realized_pnl,fees,equity) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        [(block_id, policy, seed, *row) for row in ledger],
    )


def summary(store: Store) -> dict:
    blocks = store.connection.execute(
        "SELECT COUNT(*) total,SUM(CASE WHEN status='COMPLETE' THEN 1 ELSE 0 END) complete FROM audit_blocks WHERE protocol_version=?",
        (AUDIT_PROTOCOL,),
    ).fetchone()
    active = store.connection.execute(
        "SELECT * FROM audit_blocks WHERE protocol_version=? AND status='OPEN' ORDER BY id DESC LIMIT 1",
        (AUDIT_PROTOCOL,),
    ).fetchone()
    results = []
    for row in store.connection.execute(
        "SELECT policy,COUNT(*) blocks,AVG(net_return) average_return,AVG(terminal_equity) average_equity,"
        "AVG(max_drawdown) average_drawdown,AVG(peak_capital_at_risk) average_peak_risk,"
        "MAX(ABS(reconciliation_error)) max_reconciliation_error FROM audit_results "
        "JOIN audit_blocks ON audit_blocks.id=audit_results.block_id WHERE audit_blocks.protocol_version=? "
        "GROUP BY policy ORDER BY policy",
        (AUDIT_PROTOCOL,),
    ):
        results.append(dict(row))
    return {
        "protocol": AUDIT_PROTOCOL, "status": "COLLECTING_COMMON_BLOCKS",
        "block_hours": BLOCK_HOURS, "random_seeds": RANDOM_SEEDS,
        "blocks_total": int(blocks["total"] or 0), "blocks_complete": int(blocks["complete"] or 0),
        "active_block_ends": active["ends_at"] if active else None,
        "primary_metric": "marked-to-market net liquidation return on the full $2,000 commitment",
        "independence_rule": "non-overlapping 72-hour common blocks; all policies share start, end, prices, costs, and capital",
        "pre_audit_results_valid_for_claims": False,
        "results": results,
    }
