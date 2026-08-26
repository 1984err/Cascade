from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path


BASE = "https://data.binance.vision/data"
USER_AGENT = "CASCADE-Research/1.0"


def months(start: str, end: str):
    year, month = map(int, start.split("-"))
    end_year, end_month = map(int, end.split("-"))
    while (year, month) <= (end_year, end_month):
        yield f"{year:04d}-{month:02d}"
        month += 1
        if month == 13:
            year, month = year + 1, 1


def fetch(url: str) -> bytes:
    if not url.startswith(BASE + "/"):
        raise ValueError("Historical download URL is outside the Binance data archive")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=90) as response:  # nosec B310: fixed HTTPS archive prefix above
        return response.read()


def download_one(task: tuple[str, str, str, str, Path]) -> str:
    market, symbol, interval, month, root = task
    segment = "spot" if market == "spot" else "futures/um"
    filename = f"{symbol}-{interval}-{month}.zip"
    relative = f"{segment}/monthly/klines/{symbol}/{interval}/{filename}"
    target = root / market / symbol / filename
    checksum_target = target.with_suffix(target.suffix + ".CHECKSUM")
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and checksum_target.exists():
        expected = checksum_target.read_text(encoding="utf-8").split()[0]
        if hashlib.sha256(target.read_bytes()).hexdigest() == expected:
            return f"cached {market} {symbol} {month}"
    try:
        payload = fetch(f"{BASE}/{relative}")
        checksum = fetch(f"{BASE}/{relative}.CHECKSUM").decode("utf-8")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return f"missing {market} {symbol} {month}"
        raise
    expected = checksum.split()[0]
    actual = hashlib.sha256(payload).hexdigest()
    if actual != expected:
        raise RuntimeError(f"Checksum mismatch for {relative}: {actual} != {expected}")
    target.write_bytes(payload)
    checksum_target.write_text(checksum, encoding="utf-8")
    return f"downloaded {market} {symbol} {month} {len(payload) / 1_000_000:.1f} MB"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default="2021-01")
    parser.add_argument("--end", default=f"{date.today().year:04d}-{date.today().month - 1:02d}")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--output", type=Path, default=Path("data/history/binance"))
    args = parser.parse_args()
    tasks = [(market, symbol, "1m", month, args.output)
             for market in ("spot", "um")
             for symbol in ("ETHUSDT", "BTCUSDT")
             for month in months(args.start, args.end)]
    completed = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = [executor.submit(download_one, task) for task in tasks]
        for future in concurrent.futures.as_completed(futures):
            print(future.result(), flush=True)
            completed += 1
    print(f"complete {completed}/{len(tasks)} files", flush=True)


if __name__ == "__main__":
    main()
