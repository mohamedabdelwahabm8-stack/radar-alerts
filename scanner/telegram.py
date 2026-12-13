"""Telegram delivery: one bot, one chat.

The bot only ever talks to the chat id in the config, so the trial cannot leak
into a group by accident.
"""
from __future__ import annotations

import time

import requests

API = "https://api.telegram.org/bot{token}/{method}"


class TelegramError(RuntimeError):
    pass


class Telegram:
    def __init__(self, token: str, chat_id: str, timeout: int = 30):
        if not token:
            raise TelegramError("TELEGRAM_BOT_TOKEN is empty")
        if not chat_id:
            raise TelegramError("telegram_chat_id is empty")
        self.token = token
        self.chat_id = str(chat_id)
        self.timeout = timeout

    def _post(self, method: str, data: dict, files: dict | None = None) -> dict:
        url = API.format(token=self.token, method=method)
        for attempt in range(3):
            r = requests.post(url, data=data, files=files, timeout=self.timeout)
            try:
                body = r.json()
            except ValueError:
                body = {"ok": False, "description": r.text[:200]}
            if body.get("ok"):
                return body
            if r.status_code == 429:
                wait = int(body.get("parameters", {}).get("retry_after", 3))
                time.sleep(wait + 1)
                continue
            raise TelegramError(f"{method}: {body.get('description') or r.text[:200]}")
        raise TelegramError(f"{method}: rate limited")

    def get_updates(self, offset: int | None = None, limit: int = 10) -> list[dict]:
        """The messages waiting for the bot, oldest first."""
        data = {"limit": limit, "timeout": 0, "allowed_updates": '["message"]'}
        if offset:
            data["offset"] = offset
        body = self._post("getUpdates", data)
        return body.get("result") or []

    def send_message(self, text: str) -> dict:
        return self._post("sendMessage", {"chat_id": self.chat_id, "text": text, "disable_web_page_preview": True})

    def send_photo(self, path: str, caption: str = "") -> dict:
        with open(path, "rb") as fh:
            files = {"photo": (path.rsplit("/", 1)[-1], fh, "image/png")}
            return self._post("sendPhoto", {"chat_id": self.chat_id, "caption": caption[:1024]}, files=files)
