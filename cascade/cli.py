from __future__ import annotations

import argparse
import time
from datetime import datetime, timezone

from .config import load_config
from .engine import ask_hermes, decide, format_decision
from .market import collect_snapshot
from .notify import send_telegram
from .store import Store


def run_once(config_path: str, alert_waits: bool = False) -> int:
    config = load_config(config_path)
    store = Store(config.db_path)
    snapshot = collect_snapshot(
        store.setting("fred_api_key", config.fred_api_key),
        store.setting("news_rss_url", config.news_rss_url),
    )
    store.resolve_and_learn(snapshot.timestamp, config.strategy.outcome_hours)
    decision = decide(snapshot, store, config)
    decision.hermes_note = ask_hermes(config.hermes_command, snapshot, decision)
    message = format_decision(decision, snapshot.warnings)
    print(message)
    store.record_observation(snapshot.timestamp, snapshot.eth_price, snapshot.features, snapshot.metrics)
    recommendation_id = None
    if decision.action.startswith(("ADD", "HARVEST", "BLOCK")):
        recommendation_id = store.record_recommendation(snapshot.timestamp, decision.price, decision.target, decision.score, decision.action, snapshot.features)
    if decision.action.startswith(("ADD", "HARVEST")) or alert_waits:
        token = store.setting("telegram_token", config.telegram_token)
        chat_id = store.setting("telegram_chat_id", config.telegram_chat_id)
        if token and chat_id:
            send_telegram(token, chat_id, message)
            if recommendation_id:
                store.mark_telegram_sent(recommendation_id)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="CASCADE ETH entry monitor (no trade execution)")
    parser.add_argument("--config", default="config.toml")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="collect data and print one recommendation")
    run.add_argument("--alert-waits", action="store_true", help="also send WAIT messages")
    sub.add_parser("daemon", help="run continuously at poll_minutes interval")
    add = sub.add_parser("add-lot", help="record a manually executed ETH buy")
    add.add_argument("--price", type=float, required=True)
    add.add_argument("--usd", type=float)
    close = sub.add_parser("close-lot", help="record a manually executed sell")
    close.add_argument("--id", type=int, required=True)
    close.add_argument("--price", type=float, required=True)
    sub.add_parser("status", help="show open lots")
    test = sub.add_parser("test-telegram", help="send a Telegram setup test")
    test.add_argument("--message", default="CASCADE Telegram connection is working.")
    args = parser.parse_args()
    config = load_config(args.config)
    store = Store(config.db_path)
    if args.command == "run":
        return run_once(args.config, args.alert_waits)
    if args.command == "daemon":
        while True:
            try:
                run_once(args.config)
            except Exception as exc:
                print(f"{datetime.now(timezone.utc).isoformat()} run failed: {exc}")
            time.sleep(config.poll_minutes * 60)
    if args.command == "add-lot":
        lot_id = store.add_lot(args.price, args.usd or config.strategy.base_lot_usd, config.strategy.take_profit_pct)
        print(f"Added lot {lot_id}: target ${args.price * (1 + config.strategy.take_profit_pct):,.2f}")
    elif args.command == "close-lot":
        print("Closed." if store.close_lot(args.id, args.price) else "Open lot not found.")
    elif args.command == "status":
        lots = store.open_lots()
        if not lots:
            print("No open lots recorded.")
        for lot in lots:
            print(f"#{lot['id']}  {lot['amount_eth']:.6f} ETH @ ${lot['entry_price']:,.2f}  target ${lot['target_price']:,.2f}")
    elif args.command == "test-telegram":
        send_telegram(config.telegram_token, config.telegram_chat_id, args.message)
        print("Telegram test sent.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
