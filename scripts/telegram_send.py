"""Send one Telegram message. Shared by bet_alert.py and auto_add_players.py."""

import os
import time

import requests


def send_telegram(message):
    """-> message_id. Raises after three attempts. The bot token never appears in an error."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not (token and chat):
        raise RuntimeError("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are not set")
    last = None
    for attempt in range(3):
        try:
            r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                              json={"chat_id": chat, "text": message, "parse_mode": "HTML",
                                    "disable_web_page_preview": True}, timeout=15)
            if r.status_code == 200 and r.json().get("ok"):
                return r.json()["result"]["message_id"]
            last = f"HTTP {r.status_code}: {r.text[:200]}"
        except Exception as e:  # noqa: BLE001  requests puts the URL, token included, in its error text
            last = f"request failed: {str(e).replace(token, '***')}"
        if attempt < 2:
            time.sleep(2)
    raise RuntimeError(f"Telegram send failed: {last}".replace(token, "***"))
