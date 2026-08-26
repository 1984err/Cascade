from __future__ import annotations

import json
import urllib.error
import urllib.request


def send_telegram(token: str, chat_id: str, message: str) -> None:
    token = token.strip()
    chat_id = chat_id.strip()
    if not token or not chat_id:
        raise ValueError("Enter both the Telegram bot token and chat ID, then test again")
    if ":" not in token:
        raise ValueError("The Telegram bot token is not in the expected 123456:ABC format")
    payload = json.dumps({"chat_id": chat_id, "text": message}).encode()
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:  # nosec B310: fixed Telegram HTTPS host
            body = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read()).get("description", "")
        except Exception:
            detail = ""
        if exc.code == 401:
            raise ValueError("Telegram rejected the bot token. Copy a fresh token from BotFather") from exc
        if exc.code == 400 and "chat not found" in detail.lower():
            raise ValueError("Telegram could not find that chat. Message the bot first, then verify the chat ID") from exc
        raise RuntimeError(f"Telegram connection failed ({exc.code}): {detail or exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise ConnectionError("Windows could not reach api.telegram.org. Check firewall/VPN access and restart CASCADE") from exc
    if not body.get("ok"):
        raise RuntimeError(f"Telegram rejected the message: {body}")
