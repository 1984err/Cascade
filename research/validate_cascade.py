from __future__ import annotations

import argparse
import json
import math
import zipfile
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import brier_score_loss, roc_auc_score


COLUMNS = ["time", "open", "high", "low", "close", "volume", "close_time",
           "quote_volume", "trades", "taker_base", "taker_quote", "ignore"]
FEATURES = ["ret_1h", "ret_6h", "ret_24h", "runup_24h", "drawdown_6h", "atr_pct",
            "spot_flow_30m", "spot_flow_2h", "perp_flow_30m", "perp_flow_2h",
            "basis", "btc_ret_1h", "btc_ret_6h", "eth_btc_6h", "volume_z"]


def load_market(root: Path, market: str, symbol: str) -> pd.DataFrame:
    pieces = []
    for path in sorted((root / market / symbol).glob(f"{symbol}-1m-*.zip")):
        with zipfile.ZipFile(path) as archive:
            name = archive.namelist()[0]
            frame = pd.read_csv(archive.open(name), header=None, names=COLUMNS, usecols=range(12), low_memory=False)
        frame["time"] = pd.to_numeric(frame["time"], errors="coerce")
        frame = frame.dropna(subset=["time"])
        divisor = 1000 if frame["time"].median() > 10**14 else 1
        frame["time"] = pd.to_datetime(frame["time"] / divisor, unit="ms", utc=True)
        for column in ("open", "high", "low", "close", "quote_volume", "taker_quote", "trades"):
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
        frame = frame.set_index("time").resample("5min").agg({
            "open": "first", "high": "max", "low": "min", "close": "last",
            "quote_volume": "sum", "taker_quote": "sum", "trades": "sum",
        }).dropna(subset=["close"])
        pieces.append(frame)
    if not pieces:
        raise FileNotFoundError(f"No history found for {market}/{symbol}")
    return pd.concat(pieces).sort_index().loc[lambda x: ~x.index.duplicated(keep="last")]


def feature_frame(root: Path) -> pd.DataFrame:
    eth = load_market(root, "spot", "ETHUSDT").add_prefix("eth_")
    btc = load_market(root, "spot", "BTCUSDT").add_prefix("btc_")
    perp = load_market(root, "um", "ETHUSDT").add_prefix("perp_")
    df = eth.join(btc[["btc_close"]], how="inner").join(
        perp[["perp_close", "perp_quote_volume", "perp_taker_quote"]], how="inner")
    close = df["eth_close"]
    for bars, name in ((12, "1h"), (72, "6h"), (288, "24h")):
        df[f"ret_{name}"] = close.pct_change(bars)
    high24, low24 = close.rolling(288).max(), close.rolling(288).min()
    df["runup_24h"] = high24 / low24 - 1
    df["drawdown_6h"] = close / close.rolling(72).max() - 1
    previous = close.shift()
    tr = pd.concat([(df["eth_high"] - df["eth_low"]),
                    (df["eth_high"] - previous).abs(), (df["eth_low"] - previous).abs()], axis=1).max(axis=1)
    df["atr_pct"] = tr.rolling(12).mean() / close
    spot_signed = 2 * df["eth_taker_quote"] - df["eth_quote_volume"]
    perp_signed = 2 * df["perp_taker_quote"] - df["perp_quote_volume"]
    for bars, name in ((6, "30m"), (24, "2h")):
        df[f"spot_flow_{name}"] = spot_signed.rolling(bars).sum() / df["eth_quote_volume"].rolling(bars).sum()
        df[f"perp_flow_{name}"] = perp_signed.rolling(bars).sum() / df["perp_quote_volume"].rolling(bars).sum()
    df["basis"] = df["perp_close"] / close - 1
    df["btc_ret_1h"] = df["btc_close"].pct_change(12)
    df["btc_ret_6h"] = df["btc_close"].pct_change(72)
    df["eth_btc_6h"] = df["ret_6h"] - df["btc_ret_6h"]
    log_volume = np.log1p(df["eth_quote_volume"])
    df["volume_z"] = (log_volume - log_volume.rolling(288).mean()) / log_volume.rolling(288).std()
    return df.dropna(subset=FEATURES)


@dataclass
class Lot:
    entry: float
    usd: float
    opened_index: int
    entry_regime: str


def regime_for(row: pd.Series) -> str:
    """Backward-looking regime label; uses no future prices."""
    if row["ret_24h"] >= 0.04:
        return "RUN_UP"
    if row["ret_24h"] <= -0.04:
        return "SELL_OFF"
    if row["runup_24h"] >= 0.08:
        return "HIGH_VOL_CHOP"
    return "NORMAL_CHOP"


def spacing_for(row: pd.Series, policy: str, stable_regime: str | None = None) -> float:
    if policy.startswith("fixed_"):
        return float(policy.split("_")[1]) / 100
    if policy.startswith("controller_1."):
        return {"RUN_UP": 0.006, "SELL_OFF": 0.030,
                "HIGH_VOL_CHOP": 0.010, "NORMAL_CHOP": 0.006}[stable_regime or regime_for(row)]
    # Predeclared post-run policy: close rungs require an ordinary, non-extended regime.
    if row["ret_24h"] >= 0.06 or row["runup_24h"] >= 0.09:
        return 0.025
    if row["ret_24h"] >= 0.03 or row["runup_24h"] >= 0.06:
        return 0.015
    return max(0.006, min(0.015, 2.0 * row["atr_pct"]))


def replay(df: pd.DataFrame, policy: str, round_trip_cost: float = 0.002,
           working: float = 2000.0, min_lot: float = 50.0,
           lot_step: float = 25.0, max_lot: float = 250.0,
           max_layers: int = 16, architecture: str = "entry_anchor") -> tuple[dict, pd.DataFrame]:
    cash = working
    lots: list[Lot] = []
    realized = 0.0
    cycles = 0
    max_deployed = 0.0
    equity_peak = working
    max_drawdown = 0.0
    entries = []
    hold_hours = []
    regime_stats = {name: {"entries": 0, "cycles": 0, "realized_profit": 0.0,
                           "hold_hours": []} for name in
                    ("RUN_UP", "SELL_OFF", "HIGH_VOL_CHOP", "NORMAL_CHOP")}
    rolling_peak = df["eth_high"].rolling(72).max().to_numpy(float)
    stable_regime = "NORMAL_CHOP"
    pending_regime = stable_regime
    pending_bars = 0
    bars_in_state = 0
    last_entry_index = -10_000
    fast_until_index = -1
    risk_latched = False
    recovery_bars = 0
    for index, (_, row) in enumerate(df.iterrows()):
        if index < 72:
            continue
        survivors = []
        for lot in lots:
            target = lot.entry * 1.05
            if row["eth_high"] >= target:
                # Return principal to the fixed working pool; realized profit is
                # withdrawn instead of silently expanding risk capital.
                cash += lot.usd
                realized += lot.usd * (0.05 - round_trip_cost)
                regime_stats[lot.entry_regime]["cycles"] += 1
                regime_stats[lot.entry_regime]["realized_profit"] += lot.usd * (0.05 - round_trip_cost)
                regime_stats[lot.entry_regime]["hold_hours"].append((index - lot.opened_index) * 5 / 60)
                cycles += 1
                hold_hours.append((index - lot.opened_index) * 5 / 60)
            else:
                survivors.append(lot)
        lots = survivors
        raw_regime = regime_for(row)
        if policy.startswith("controller_1."):
            bars_in_state += 1
            if raw_regime == stable_regime:
                pending_regime, pending_bars = stable_regime, 0
            else:
                if raw_regime != pending_regime:
                    pending_regime, pending_bars = raw_regime, 1
                else:
                    pending_bars += 1
                required = 3 if raw_regime == "SELL_OFF" else 6
                if pending_bars >= required and bars_in_state >= 12:
                    stable_regime, bars_in_state = raw_regime, 0
                    pending_bars = 0
        fast_now = bool(policy in ("controller_1.2", "controller_1.3") and (
            row["ret_6h"] <= -0.03
            or (row["ret_1h"] <= -0.008 and row["spot_flow_30m"] <= -0.10)
            or (row["ret_1h"] <= -0.008 and row["perp_flow_30m"] <= -0.20)))
        if policy == "controller_1.2":
            if fast_now: fast_until_index = index + 6
            fast_downside = index <= fast_until_index
        elif policy == "controller_1.3":
            if fast_now:
                risk_latched, recovery_bars = True, 0
            elif risk_latched:
                recovered = (row["ret_1h"] >= 0 and row["spot_flow_30m"] >= 0
                             and row["perp_flow_30m"] >= -0.05)
                recovery_bars = recovery_bars + 1 if recovered else 0
                if recovery_bars >= 3:
                    risk_latched, recovery_bars = False, 0
            fast_downside = risk_latched
        else:
            fast_downside = False
        spacing = spacing_for(row, policy, stable_regime)
        if fast_downside:
            spacing = max(spacing, 0.02)
        anchor = lots[-1].entry if lots and architecture == "entry_anchor" else rolling_peak[index]
        trigger = anchor * (1 - spacing)
        depth = len(lots)
        if architecture == "market_ladder":
            occupied = [lot.entry for lot in lots]
            occupancy_width = max(0.004, spacing * 0.35)
            while any(abs(entry / trigger - 1) <= occupancy_width for entry in occupied):
                trigger *= 1 - spacing
        entry_regime = stable_regime if policy.startswith("controller_1.") else raw_regime
        if policy in ("controller_1.1", "controller_1.2", "controller_1.3") and index - last_entry_index < 6:
            trigger = -math.inf
        while row["eth_low"] <= trigger and cash >= min_lot and depth < max_layers:
            active_step = (lot_step if not policy.startswith("controller_1.") or entry_regime == "SELL_OFF" else 0.0)
            desired = min_lot + active_step * depth
            runway = cash / max(1, max_layers - depth)
            usd = math.floor(min(max_lot, desired, runway, cash) / 25) * 25
            if usd < min_lot:
                break
            cash -= usd
            lots.append(Lot(trigger, usd, index, entry_regime))
            last_entry_index = index
            regime_stats[entry_regime]["entries"] += 1
            entries.append({"index": index, "time": row.name, "entry": trigger, "usd": usd,
                            "spacing": spacing, **{name: float(row[name]) for name in FEATURES}})
            depth += 1
            trigger *= 1 - spacing
            if policy in ("controller_1.1", "controller_1.2", "controller_1.3"):
                break
        deployed = sum(lot.usd for lot in lots)
        max_deployed = max(max_deployed, deployed)
        equity = cash + sum(lot.usd * row["eth_close"] / lot.entry for lot in lots)
        equity_peak = max(equity_peak, equity)
        max_drawdown = min(max_drawdown, equity / equity_peak - 1)
    final_price = float(df["eth_close"].iloc[-1])
    ending_equity = cash + sum(lot.usd * final_price / lot.entry for lot in lots)
    return {
        "policy": policy, "architecture": architecture,
        "realized_profit": realized, "cycles": cycles,
        "ending_working_equity": ending_equity,
        "total_wealth_with_withdrawn_profit": ending_equity + realized,
        "open_lots": len(lots),
        "open_cost": sum(lot.usd for lot in lots), "max_deployed": max_deployed,
        "max_equity_drawdown": max_drawdown,
        "median_cycle_hours": float(np.median(hold_hours)) if hold_hours else None,
        "entries": len(entries), "starting_capital": working,
        "allocation": {"min_lot": min_lot, "lot_step": lot_step,
                       "max_lot": max_lot, "max_layers": max_layers},
        "entry_regimes": {name: {
            "entries": values["entries"], "cycles": values["cycles"],
            "cycle_rate": values["cycles"] / values["entries"] if values["entries"] else None,
            "realized_profit": values["realized_profit"],
            "median_cycle_hours": float(np.median(values["hold_hours"])) if values["hold_hours"] else None,
        } for name, values in regime_stats.items()},
    }, pd.DataFrame(entries)


def attach_path_labels(df: pd.DataFrame, entries: pd.DataFrame, horizon_bars: int = 2016) -> pd.DataFrame:
    high, low = df["eth_high"].to_numpy(float), df["eth_low"].to_numpy(float)
    labels = []
    for row in entries.itertuples(index=False):
        start, entry = int(row.index), float(row.entry)
        if start + horizon_bars >= len(high):
            labels.append({"hit_5pct_7d": np.nan, "hours_to_5pct": np.nan,
                           "drop_2_before_5": np.nan, "drop_4_before_5": np.nan,
                           "drop_8_before_5": np.nan, "mae_7d": np.nan})
            continue
        future_high = high[start + 1:min(len(high), start + horizon_bars + 1)]
        future_low = low[start + 1:min(len(low), start + horizon_bars + 1)]
        result = {}
        up = np.flatnonzero(future_high >= entry * 1.05)
        result["hit_5pct_7d"] = int(len(up) > 0)
        result["hours_to_5pct"] = float((up[0] + 1) * 5 / 60) if len(up) else np.nan
        for decline in (0.02, 0.04, 0.08):
            down = np.flatnonzero(future_low <= entry * (1 - decline))
            result[f"drop_{int(decline*100)}_before_5"] = int(len(down) > 0 and (not len(up) or down[0] < up[0]))
        result["mae_7d"] = float(future_low.min() / entry - 1) if len(future_low) else np.nan
        labels.append(result)
    return pd.concat([entries.reset_index(drop=True), pd.DataFrame(labels)], axis=1)


def potential_rungs(df: pd.DataFrame) -> pd.DataFrame:
    """Hourly, non-overlapping observations of real 0.6%+ pullbacks from a 6h peak."""
    sampled = df.iloc[::12].copy()
    sampled = sampled[sampled["drawdown_6h"] <= -0.006]
    positions = df.index.get_indexer(sampled.index)
    result = pd.DataFrame({
        "index": positions, "time": sampled.index, "entry": sampled["eth_close"].to_numpy(),
        "usd": 100.0, "spacing": sampled["drawdown_6h"].abs().to_numpy(),
    })
    for name in FEATURES:
        result[name] = sampled[name].to_numpy(float)
    return result


def model_report(entries: pd.DataFrame) -> dict:
    clean = entries.dropna(subset=FEATURES + ["drop_4_before_5"]).copy()
    train = clean[clean["time"] < "2025-01-01"]
    test = clean[clean["time"] >= "2025-01-01"]
    if len(train) < 200 or len(test) < 100 or test["drop_4_before_5"].nunique() < 2:
        return {"validated": False, "reason": "insufficient chronological rung samples",
                "train_rows": len(train), "test_rows": len(test)}
    model = HistGradientBoostingClassifier(max_iter=160, max_leaf_nodes=15,
                                           min_samples_leaf=30, l2_regularization=2.0,
                                           random_state=42)
    model.fit(train[FEATURES], train["drop_4_before_5"])
    probability = model.predict_proba(test[FEATURES])[:, 1]
    y = test["drop_4_before_5"].to_numpy(int)
    base = float(train["drop_4_before_5"].mean())
    return {
        "validated": True, "train_rows": len(train), "test_rows": len(test),
        "test_auc": float(roc_auc_score(y, probability)),
        "test_brier": float(brier_score_loss(y, probability)),
        "baseline_brier": float(brier_score_loss(y, np.full(len(y), base))),
        "train_event_rate": base, "test_event_rate": float(y.mean()),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", type=Path, default=Path("data/history/binance"))
    parser.add_argument("--output", type=Path, default=Path("data/validation"))
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    df = feature_frame(args.input)
    results = {"period": {"start": str(df.index.min()), "end": str(df.index.max()), "bars_5m": len(df)},
               "splits": {}, "path_model": {}}
    for split_name, start, end in (("train", "2021-01-01", "2025-01-01"),
                                   ("test", "2025-01-01", "2027-01-01")):
        segment = df[(df.index >= start) & (df.index < end)]
        results["splits"][split_name] = []
        for architecture in ("entry_anchor", "market_ladder"):
            for policy in ("fixed_0.6", "fixed_1.0", "fixed_1.5", "fixed_2.0", "fixed_3.0", "post_run", "controller_1.0"):
                metrics, entries = replay(segment, policy, architecture=architecture)
                results["splits"][split_name].append(metrics)
    labeled = attach_path_labels(df, potential_rungs(df)).dropna(subset=["drop_4_before_5"])
    results["path_model"] = model_report(labeled)
    results["rung_path_summary"] = {
        "samples": len(labeled),
        "hit_5pct_within_7d": float(labeled["hit_5pct_7d"].mean()),
        "drop_2_before_5": float(labeled["drop_2_before_5"].mean()),
        "drop_4_before_5": float(labeled["drop_4_before_5"].mean()),
        "drop_8_before_5": float(labeled["drop_8_before_5"].mean()),
        "median_hours_to_5pct": float(labeled["hours_to_5pct"].median()),
    }
    labeled.to_csv(args.output / "rung_samples.csv", index=False)
    (args.output / "validation_report.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
