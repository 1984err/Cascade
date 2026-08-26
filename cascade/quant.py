from __future__ import annotations

import argparse
import json
import math
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import brier_score_loss, roc_auc_score


MODEL_PATH = Path("data/quant_model.joblib")
REPORT_PATH = Path("data/quant_report.json")
USER_AGENT = "CASCADE-Quant/1.0"
FEATURES = [
    "ret_1", "ret_3", "ret_5", "ret_15", "ret_30", "ret_60",
    "slope_5", "slope_15", "accel", "vol_5", "vol_15", "vol_60",
    "vol_ratio", "dist_high_30", "dist_low_30", "range_pos_30",
    "ema_5_20", "ema_20_60", "volume_z", "body_atr", "upper_wick_atr",
    "lower_wick_atr", "efficiency_15", "btc_ret_5", "btc_ret_30",
    "relative_5", "relative_30", "hour_sin", "hour_cos",
]


def rows_to_frame(rows: list) -> pd.DataFrame:
    frame = pd.DataFrame(rows, columns=[
        "time", "open", "high", "low", "close", "volume", "close_time",
        "quote_volume", "trades", "taker_base", "taker_quote", "ignore",
    ])
    for column in ("open", "high", "low", "close", "volume", "quote_volume", "taker_base"):
        frame[column] = pd.to_numeric(frame[column])
    frame["time"] = pd.to_datetime(frame["time"], unit="ms", utc=True)
    return frame


def _get_json(url: str, timeout: int = 12) -> object:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in {
        "data-api.binance.vision", "api.binance.com", "api1.binance.com"
    }:
        raise ValueError("Quant data URL is not an approved Binance HTTPS endpoint")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # nosec B310: scheme and host allowlisted above
        return json.loads(response.read())


def fetch_klines(symbol: str, days: int = 45, interval: str = "1m") -> pd.DataFrame:
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - days * 86_400_000
    rows: list[list] = []
    cursor = start_ms
    while cursor < end_ms:
        query = urllib.parse.urlencode({
            "symbol": symbol, "interval": interval, "limit": 1000,
            "startTime": cursor, "endTime": end_ms,
        })
        batch = None
        error: Exception | None = None
        for host in ("data-api.binance.vision", "api.binance.com", "api1.binance.com"):
            try:
                batch = _get_json(f"https://{host}/api/v3/klines?{query}")
                break
            except Exception as exc:
                error = exc
        if not batch:
            if rows:
                break
            raise RuntimeError(f"Unable to backfill {symbol}") from error
        rows.extend(batch)  # type: ignore[arg-type]
        next_cursor = int(batch[-1][0]) + 60_000  # type: ignore[index]
        if next_cursor <= cursor:
            break
        cursor = next_cursor
        if len(batch) < 1000:  # type: ignore[arg-type]
            break
    frame = rows_to_frame(rows)
    frame = frame.drop_duplicates("time").sort_values("time")
    return frame.reset_index(drop=True)


def feature_frame(eth: pd.DataFrame, btc: pd.DataFrame) -> pd.DataFrame:
    btc_close = btc.set_index("time")["close"].rename("btc_close")
    df = eth.copy().join(btc_close, on="time")
    df["btc_close"] = df["btc_close"].ffill()
    log_close = np.log(df["close"])
    log_btc = np.log(df["btc_close"])
    one = log_close.diff()
    for window in (1, 3, 5, 15, 30, 60):
        df[f"ret_{window}"] = log_close.diff(window)
    df["slope_5"] = one.rolling(5).mean()
    df["slope_15"] = one.rolling(15).mean()
    df["accel"] = df["slope_5"] - df["slope_15"]
    for window in (5, 15, 60):
        df[f"vol_{window}"] = one.rolling(window).std()
    df["vol_ratio"] = df["vol_5"] / df["vol_60"].replace(0, np.nan)
    high30 = df["high"].rolling(30).max()
    low30 = df["low"].rolling(30).min()
    df["dist_high_30"] = df["close"] / high30 - 1
    df["dist_low_30"] = df["close"] / low30 - 1
    df["range_pos_30"] = (df["close"] - low30) / (high30 - low30).replace(0, np.nan)
    ema5 = df["close"].ewm(span=5, adjust=False).mean()
    ema20 = df["close"].ewm(span=20, adjust=False).mean()
    ema60 = df["close"].ewm(span=60, adjust=False).mean()
    df["ema_5_20"] = ema5 / ema20 - 1
    df["ema_20_60"] = ema20 / ema60 - 1
    log_volume = np.log1p(df["volume"])
    df["volume_z"] = (log_volume - log_volume.rolling(60).mean()) / log_volume.rolling(60).std()
    previous = df["close"].shift(1)
    tr = pd.concat([(df["high"] - df["low"]), (df["high"] - previous).abs(), (df["low"] - previous).abs()], axis=1).max(axis=1)
    atr = tr.rolling(14).mean().replace(0, np.nan)
    df["body_atr"] = (df["close"] - df["open"]) / atr
    df["upper_wick_atr"] = (df["high"] - df[["open", "close"]].max(axis=1)) / atr
    df["lower_wick_atr"] = (df[["open", "close"]].min(axis=1) - df["low"]) / atr
    path = one.abs().rolling(15).sum().replace(0, np.nan)
    df["efficiency_15"] = log_close.diff(15).abs() / path
    df["btc_ret_5"] = log_btc.diff(5)
    df["btc_ret_30"] = log_btc.diff(30)
    df["relative_5"] = df["ret_5"] - df["btc_ret_5"]
    df["relative_30"] = df["ret_30"] - df["btc_ret_30"]
    minutes = df["time"].dt.hour * 60 + df["time"].dt.minute
    df["hour_sin"] = np.sin(2 * math.pi * minutes / 1440)
    df["hour_cos"] = np.cos(2 * math.pi * minutes / 1440)
    return df


def triple_barrier(df: pd.DataFrame, gain: float = 0.004, loss: float = 0.006, horizon: int = 180) -> np.ndarray:
    close = df["close"].to_numpy(float)
    high = df["high"].to_numpy(float)
    low = df["low"].to_numpy(float)
    labels = np.full(len(df), np.nan)
    for index in range(len(df) - horizon):
        upper, lower = close[index] * (1 + gain), close[index] * (1 - loss)
        up = np.flatnonzero(high[index + 1:index + horizon + 1] >= upper)
        down = np.flatnonzero(low[index + 1:index + horizon + 1] <= lower)
        labels[index] = 1.0 if len(up) and (not len(down) or up[0] < down[0]) else 0.0
    return labels


@dataclass
class QuantPrediction:
    probability: float
    threshold: float
    expected_value: float
    validated: bool
    test_auc: float
    analog_win_rate: float
    analog_count: int


def _best_threshold(probability: np.ndarray, labels: np.ndarray, gain: float, loss: float, cost: float) -> float:
    best = (float("-inf"), 0.65)
    for threshold in np.arange(0.50, 0.86, 0.01):
        selected = probability >= threshold
        if selected.sum() < 40:
            continue
        realized = labels[selected] * gain - (1 - labels[selected]) * loss - cost
        # Total return rewards both quality and usable frequency.
        objective = float(realized.sum())
        if objective > best[0]:
            best = (objective, float(threshold))
    return best[1]


def train(days: int = 45, gain: float = 0.004, loss: float = 0.006, cost: float = 0.0012) -> dict:
    eth = fetch_klines("ETHUSDT", days)
    btc = fetch_klines("BTCUSDT", days)
    df = feature_frame(eth, btc)
    df["label"] = triple_barrier(df, gain, loss)
    usable = df.dropna(subset=FEATURES + ["label"]).iloc[::5].copy()
    x = usable[FEATURES].to_numpy(float)
    y = usable["label"].to_numpy(int)
    n = len(usable)
    train_end, calibration_end = int(n * 0.70), int(n * 0.85)
    x_train, y_train = x[:train_end], y[:train_end]
    x_cal, y_cal = x[train_end:calibration_end], y[train_end:calibration_end]
    x_test, y_test = x[calibration_end:], y[calibration_end:]
    model = HistGradientBoostingClassifier(
        learning_rate=0.05, max_iter=250, max_leaf_nodes=31,
        min_samples_leaf=40, l2_regularization=1.0, random_state=42,
    )
    model.fit(x_train, y_train)
    cal_raw = model.predict_proba(x_cal)[:, 1]
    calibrator = LogisticRegression(C=0.5).fit(cal_raw.reshape(-1, 1), y_cal)
    cal_probability = calibrator.predict_proba(cal_raw.reshape(-1, 1))[:, 1]
    threshold = _best_threshold(cal_probability, y_cal, gain, loss, cost)
    test_raw = model.predict_proba(x_test)[:, 1]
    test_probability = calibrator.predict_proba(test_raw.reshape(-1, 1))[:, 1]
    selected = test_probability >= threshold
    realized = y_test[selected] * gain - (1 - y_test[selected]) * loss - cost
    auc = float(roc_auc_score(y_test, test_probability))
    brier = float(brier_score_loss(y_test, test_probability))
    baseline_brier = float(brier_score_loss(y_test, np.full(len(y_test), y_train.mean())))
    expectancy = float(realized.mean()) if len(realized) else -1.0
    validated = bool(auc >= 0.56 and brier < baseline_brier and selected.sum() >= 100 and expectancy > 0)
    analog_x = x_train[-min(6000, len(x_train)):]
    analog_y = y_train[-len(analog_x):]
    center = np.nanmean(analog_x, axis=0)
    scale = np.nanstd(analog_x, axis=0)
    scale[scale < 1e-9] = 1.0
    bundle = {
        "model": model, "calibrator": calibrator, "features": FEATURES,
        "threshold": threshold, "gain": gain, "loss": loss, "cost": cost,
        "validated": validated, "test_auc": auc, "test_brier": brier,
        "baseline_brier": baseline_brier, "test_expectancy": expectancy,
        "test_signals": int(selected.sum()), "trained_rows": n,
        "trained_through": str(usable["time"].iloc[calibration_end - 1]),
        "analog_x": (analog_x - center) / scale, "analog_y": analog_y,
        "analog_center": center, "analog_scale": scale,
    }
    MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(bundle, MODEL_PATH)
    report = {key: value for key, value in bundle.items() if isinstance(value, (str, bool, int, float))}
    REPORT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def predict(eth: pd.DataFrame, btc: pd.DataFrame, path: Path = MODEL_PATH) -> QuantPrediction | None:
    if not path.exists():
        return None
    bundle = joblib.load(path)
    row = feature_frame(eth, btc).dropna(subset=FEATURES).iloc[-1]
    x = row[FEATURES].to_numpy(float).reshape(1, -1)
    raw = bundle["model"].predict_proba(x)[:, 1]
    probability = float(bundle["calibrator"].predict_proba(raw.reshape(-1, 1))[0, 1])
    expected = probability * bundle["gain"] - (1 - probability) * bundle["loss"] - bundle["cost"]
    normalized = (x[0] - bundle["analog_center"]) / bundle["analog_scale"]
    distances = np.mean((bundle["analog_x"] - normalized) ** 2, axis=1)
    nearest = np.argpartition(distances, min(49, len(distances) - 1))[:50]
    return QuantPrediction(
        probability, float(bundle["threshold"]), float(expected),
        bool(bundle["validated"] and bundle.get("test_auc", 0) >= 0.56 and bundle.get("test_signals", 0) >= 100),
        float(bundle["test_auc"]), float(np.mean(bundle["analog_y"][nearest])), int(len(nearest)),
    )


def live_prediction(days: int = 1) -> QuantPrediction | None:
    return predict(fetch_klines("ETHUSDT", days), fetch_klines("BTCUSDT", days))


def main() -> None:
    parser = argparse.ArgumentParser(description="CASCADE trained sequence model")
    sub = parser.add_subparsers(dest="command", required=True)
    training = sub.add_parser("train")
    training.add_argument("--days", type=int, default=45)
    sub.add_parser("predict")
    args = parser.parse_args()
    print(json.dumps(train(args.days) if args.command == "train" else (live_prediction().__dict__ if live_prediction() else {"ready": False}), indent=2))


if __name__ == "__main__":
    main()
