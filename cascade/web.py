from __future__ import annotations

import argparse
import json
import threading
import time
import urllib.parse
import webbrowser
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .config import AppConfig, load_config
from .audit import observe as observe_audit, summary as audit_summary
from .market import _fred_latest, _news_sentiment, collect_snapshot
from .notify import send_telegram
from .research_v2 import (guidance as research_guidance, mark_entry_review_sent,
                          maybe_hermes_batch, observe as observe_research,
                          review_entry_candidate, summary as research_summary)
from .store import Store
from .stream import (record_derivatives_snapshot, start_background as start_event_stream,
                     status as event_stream_status)


ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "dashboard"
CONFIG_PATH = "config.toml"
refresh_lock = threading.Lock()
last_decision: dict = {}
last_error = ""


def _store() -> Store:
    return Store(load_config(CONFIG_PATH).db_path)


def _harvest_cooling(snapshot) -> tuple[bool, list[str]]:
    """Require broad, live deterioration before interrupting a profitable run."""
    metrics = snapshot.metrics
    atr = max(0.001, float(metrics.get("atr_pct", 0.003)))
    velocity = float(metrics.get("downside_velocity_5m", 0.0))
    flow = float(metrics.get("trade_flow_imbalance", 0.0))
    book = float(metrics.get("book_imbalance", 0.0))
    vwap_distance = float(metrics.get("vwap_distance_pct", 0.0))
    reasons = []
    price_break = velocity < -max(0.0025, 1.25 * atr)
    below_value = vwap_distance < -max(0.0015, 0.60 * atr)
    if price_break: reasons.append(f"5m price impulse turned down ({velocity:+.2%})")
    if below_value: reasons.append(f"price lost short-term VWAP ({vwap_distance:+.2%})")
    if flow < -0.20: reasons.append(f"aggressive spot flow reversed ({flow:+.2f})")
    if book < -0.15: reasons.append(f"order-book liquidity shifted to asks ({book:+.2f})")
    # A harvest alert requires price deterioration plus at least two independent
    # confirming signals. Merely reaching +5%, RSI, or model uncertainty is silent.
    return bool((price_break or below_value) and len(reasons) >= 3), reasons


def _portfolio(store: Store, current_price: float, config: AppConfig | None = None) -> dict:
    config = config or load_config(CONFIG_PATH)
    lots = [dict(row) for row in store.all_lots()]
    open_lots = [row for row in lots if row["closed_at"] is None]
    managed_open = [row for row in open_lots if row.get("managed_capital", 0)]
    legacy_open = [row for row in open_lots if not row.get("managed_capital", 0)]
    closed = [row for row in lots if row["closed_at"] is not None]
    invested = sum(row["entry_price"] * row["amount_eth"] for row in open_lots)
    current_value = sum(row["amount_eth"] * current_price for row in open_lots)
    realized = sum(row["amount_eth"] * (row["exit_price"] - row["entry_price"]) for row in closed)
    total_deployed = invested + sum(row["entry_price"] * row["amount_eth"] for row in closed)
    total_pnl = realized + current_value - invested
    managed_active = sum(row["entry_price"] * row["amount_eth"] for row in managed_open)
    working_limit = config.strategy.total_capital_usd
    start_value = store.setting("strategy_start_date")
    strategy_days = None
    project_apr = None
    project_return = total_pnl / total_deployed if total_deployed > 0 else None
    if start_value:
        try:
            start = datetime.fromisoformat(start_value).replace(tzinfo=timezone.utc)
            strategy_days = max(1, (datetime.now(timezone.utc) - start).days)
            if total_deployed > 0:
                project_apr = total_pnl / total_deployed * 365 / strategy_days
        except ValueError:
            pass
    return {
        "lots": lots, "open_count": len(open_lots), "invested": invested,
        "current_value": current_value, "unrealized": current_value - invested,
        "realized": realized, "total_pnl": total_pnl, "total_deployed": total_deployed,
        "strategy_days": strategy_days, "project_apr": project_apr, "project_return": project_return,
        "capital_budget": config.strategy.total_capital_usd,
        "protected_reserve": config.strategy.protected_reserve_usd,
        "working_limit": working_limit, "managed_active": managed_active,
        "working_available": max(0.0, working_limit - managed_active),
        "managed_open_count": len(managed_open), "legacy_open_count": len(legacy_open),
        "targets_ready": sum(current_price >= row["target_price"] for row in open_lots),
    }


def refresh_market(send_alert: bool = False) -> dict:
    global last_decision, last_error
    if not refresh_lock.acquire(blocking=False):
        return last_decision
    try:
        config = load_config(CONFIG_PATH)
        store = _store()
        snapshot = collect_snapshot(
            store.setting("fred_api_key", config.fred_api_key),
            store.setting("news_rss_url", config.news_rss_url),
        )
        record_derivatives_snapshot(snapshot.metrics)
        store.record_observation(snapshot.timestamp, snapshot.eth_price, snapshot.features, snapshot.metrics)
        observe_research(snapshot, store, config)
        observe_audit(snapshot, store)
        hermes_command = store.setting("hermes_command", config.hermes_command)
        entry_review = review_entry_candidate(snapshot, store, hermes_command)
        maybe_hermes_batch(store, hermes_command, snapshot.timestamp)
        if entry_review and entry_review.get("new") and entry_review.get("decision") == "EXPERIMENTAL_ADD":
            token = store.setting("telegram_token", config.telegram_token)
            chat_id = store.setting("telegram_chat_id", config.telegram_chat_id)
            if store.setting("research_entry_alerts_enabled", "0") == "1" and token and chat_id:
                response = entry_review["response"]
                support = "; ".join(response.get("supporting_evidence", [])[:3])
                contradictions = "; ".join(response.get("contradictory_evidence", [])[:2]) or "none identified"
                price = float(entry_review["candidate_price"])
                message = (f"CASCADE — EXPERIMENTAL ADD\n"
                           f"Policy: fixed 2% research baseline\n"
                           f"ETH candidate: ${price:,.2f}\nAmount: $100\nResearch target: ${price * 1.05:,.2f}\n"
                           f"Hermes confidence: {float(entry_review['confidence']):.0%}\n"
                           f"Support: {support}\nConflicts: {contradictions}\n"
                           "Unvalidated research assessment — not an order or certainty.")
                send_telegram(token, chat_id, message)
                mark_entry_review_sent(store, int(entry_review["id"]))
        last_decision = {
            **research_guidance(snapshot, store),
            "timestamp": snapshot.timestamp.isoformat(), "metrics": snapshot.metrics,
            "warnings": snapshot.warnings,
        }
        last_error = ""
        return last_decision
    except Exception as exc:
        last_error = "Market refresh failed. Check the internet connection, then press Refresh market."
        raise
    finally:
        refresh_lock.release()


def state() -> dict:
    store = _store()
    config = load_config(CONFIG_PATH)
    latest = store.latest_observation()
    price = float(latest["eth_price"]) if latest else 0.0
    observations = [{"time": row["observed_at"], "price": row["eth_price"]} for row in store.observations(160)]
    settings = {
        "telegram_connected": False,
        "fred_connected": bool(store.setting("fred_api_key")),
        "news_connected": bool(store.setting("news_rss_url")),
        "news_rss_url": store.setting("news_rss_url"),
        "hermes_command": store.setting("hermes_command"),
        "strategy_start_date": store.setting("strategy_start_date"),
        "research_entry_alerts_enabled": store.setting("research_entry_alerts_enabled", "0") == "1",
    }
    metrics = json.loads(latest["metrics_json"]) if latest else {}
    current_episode = None
    pending_reviews = 0
    return {
        "price": price, "portfolio": _portfolio(store, price, config), "observations": observations,
        "decision": last_decision, "metrics": metrics, "settings": settings,
        "weights": store.weights(), "learning": store.learning_summary(), "last_error": last_error,
        "event_stream": event_stream_status(),
        "current_episode": current_episode, "pending_ai_reviews": pending_reviews,
        "research": research_summary(store, config.strategy.total_capital_usd),
        "audit": audit_summary(store),
    }


class Handler(BaseHTTPRequestHandler):
    def end_headers(self) -> None:
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _require_local_request(self) -> None:
        host = self.headers.get("Host", "").lower()
        if host not in {"127.0.0.1:8765", "localhost:8765"}:
            raise PermissionError("Invalid local dashboard host")
        origin = self.headers.get("Origin")
        if origin and origin.lower() not in {"http://127.0.0.1:8765", "http://localhost:8765"}:
            raise PermissionError("Cross-origin dashboard requests are not allowed")

    def _json(self, value: object, status: int = 200) -> None:
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if length > 65536:
            raise ValueError("Request body is too large")
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise ValueError("API requests must use application/json")
        return json.loads(self.rfile.read(length) or b"{}")

    def do_GET(self) -> None:
        parsed_url = urllib.parse.urlparse(self.path)
        path = parsed_url.path
        if path == "/api/state":
            try: self._require_local_request()
            except PermissionError as exc: return self._json({"error": str(exc)}, 403)
            return self._json(state())
        if path == "/api/learning":
            try: self._require_local_request()
            except PermissionError as exc: return self._json({"error": str(exc)}, 403)
            query = urllib.parse.parse_qs(parsed_url.query)
            limit = max(1, min(100, int(query.get("limit", ["10"])[0])))
            offset = max(0, int(query.get("offset", ["0"])[0]))
            return self._json(_store().learning_summary(limit, offset))
        file_path = ASSETS / ("index.html" if path == "/" else path.lstrip("/"))
        if not file_path.is_file() or ASSETS not in file_path.resolve().parents:
            return self.send_error(HTTPStatus.NOT_FOUND)
        content = file_path.read_bytes()
        mime = "text/html" if file_path.suffix == ".html" else "text/css" if file_path.suffix == ".css" else "application/javascript"
        self.send_response(200); self.send_header("Content-Type", mime); self.send_header("Content-Length", str(len(content))); self.end_headers(); self.wfile.write(content)

    def do_POST(self) -> None:
        try:
            self._require_local_request()
            body = self._body()
            store = _store()
            if self.path == "/api/refresh":
                return self._json(refresh_market())
            if self.path == "/api/lots":
                price, usd = float(body["price"]), float(body["usd"])
                if price <= 0 or usd <= 0: raise ValueError("Price and amount must be positive")
                config = load_config(CONFIG_PATH)
                opened = None
                closed = datetime.now(timezone.utc) if body.get("status") == "closed" else None
                exit_price = float(body["exit_price"]) if body.get("exit_price") else None
                if closed and not exit_price: raise ValueError("A closed trade requires an exit price")
                return self._json({"id": store.add_lot(price, usd, config.strategy.take_profit_pct, opened, False, closed, exit_price, managed_capital=True)})
            if self.path == "/api/lots/update":
                config = load_config(CONFIG_PATH)
                existing = next((row for row in store.all_lots() if int(row["id"]) == int(body["id"])), None)
                if not existing: raise ValueError("Trade not found")
                opened = datetime.fromisoformat(existing["opened_at"])
                closed = datetime.now(timezone.utc) if body.get("status") == "closed" and not existing["closed_at"] else (datetime.fromisoformat(existing["closed_at"]) if body.get("status") == "closed" and existing["closed_at"] else None)
                exit_price = float(body["exit_price"]) if body.get("exit_price") else None
                if closed and not exit_price: raise ValueError("A closed trade requires an exit price")
                ok = store.update_lot(int(body["id"]), float(body["price"]), float(body["usd"]), config.strategy.take_profit_pct, opened, False, closed, exit_price)
                return self._json({"ok": ok})
            if self.path == "/api/lots/delete":
                return self._json({"ok": store.delete_lot(int(body["id"]))})
            if self.path == "/api/lots/close":
                return self._json({"ok": store.close_lot(int(body["id"]), float(body["price"]))})
            if self.path == "/api/settings":
                allowed = {"telegram_token", "telegram_chat_id", "fred_api_key", "news_rss_url", "hermes_command", "strategy_start_date"}
                values = {key: str(value).strip() for key, value in body.items() if key in allowed and str(value).strip()}
                store.set_settings(values)
                return self._json({"ok": True})
            if self.path == "/api/settings/delete":
                removable = {"fred": ["fred_api_key"], "news": ["news_rss_url"]}
                source = str(body.get("source", ""))
                if source not in removable: raise ValueError("Unknown data source")
                store.delete_settings(removable[source])
                return self._json({"ok": True, "source": source})
            if self.path == "/api/test-telegram":
                raise ValueError("Telegram is disabled while CASCADE is in research-only mode")
            if self.path == "/api/test-fred":
                key = store.setting("fred_api_key")
                if not key: raise ValueError("Save a FRED API key first")
                values = {}
                for name, series in (("sp500", "SP500"), ("vix", "VIXCLS"), ("us10y", "DGS10")):
                    result = _fred_latest(series, key)
                    if result: values[name] = result[0]
                if len(values) != 3: raise ValueError("FRED did not return all three configured series")
                return self._json({"ok": True, "metrics": values})
            if self.path == "/api/test-news":
                url = store.setting("news_rss_url")
                if not url: raise ValueError("Save a News RSS URL first")
                sentiment, count = _news_sentiment(url)
                if count == 0: raise ValueError("The RSS feed returned no readable items")
                return self._json({"ok": True, "items": count, "sentiment": sentiment})
            self.send_error(HTTPStatus.NOT_FOUND)
        except PermissionError as exc:
            self._json({"error": str(exc)}, 403)
        except Exception as exc:
            if self.path == "/api/refresh":
                self._json({"error": "Live market data is blocked. Start CASCADE from File Explorer, then try again; cached dashboard data remains available."}, 503)
            else:
                self._json({"error": str(exc)}, 400)

    def log_message(self, format: str, *args: object) -> None:
        return


class ExclusiveHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False


def _scheduler(minutes: int) -> None:
    while True:
        try: refresh_market()
        except Exception: pass
        time.sleep(max(1, minutes) * 60)


def _parse_date(value: object) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(str(value))
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def main() -> None:
    parser = argparse.ArgumentParser(description="CASCADE local dashboard")
    parser.add_argument("--no-browser", action="store_true", help="do not open a browser automatically")
    args = parser.parse_args()
    config = load_config(CONFIG_PATH)
    start_event_stream()
    threading.Thread(target=_scheduler, args=(config.poll_minutes,), daemon=True).start()
    try:
        server = ExclusiveHTTPServer(("127.0.0.1", 8765), Handler)
    except OSError as exc:
        raise SystemExit("Another CASCADE dashboard is already running. Open http://127.0.0.1:8765 or use STOP_CASCADE.bat first.") from exc
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open("http://127.0.0.1:8765")).start()
    print("CASCADE dashboard: http://127.0.0.1:8765")
    print("Keep this window open. Press Ctrl+C to stop.")
    try: server.serve_forever()
    except KeyboardInterrupt: pass
    finally: server.server_close()


if __name__ == "__main__":
    main()
