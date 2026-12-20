"""Telegram delivery: one bot, the owner's chat, plus named extra chats.

The owner's chat is always first and is the only one that can fail a send: an
extra chat that errors is logged and dropped, so a second recipient can never
cost the owner an alert. The bot still only talks to chat ids listed
explicitly, so it cannot leak into a group by accident.
"""
from __future__ import annotations

import logging
import time

import requests

log = logging.getLogger("movers")

API = "https://api.telegram.org/bot{token}/{method}"


class TelegramError(RuntimeError):
    pass


class Telegram:
    def __init__(self, token: str, chat_id: str, timeout: int = 30,
                 extra_chat_ids: list[str] | None = None):
        if not token:
            raise TelegramError("TELEGRAM_BOT_TOKEN is empty")
        if not chat_id:
            raise TelegramError("telegram_chat_id is empty")
        self.token = token
        self.chat_id = str(chat_id)
        self.timeout = timeout
        self.extra_chat_ids = [
            str(c).strip() for c in (extra_chat_ids or [])
            if str(c).strip() and str(c).strip() != self.chat_id
        ]
        self.extra_failures = 0
        self._extras_announced = False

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

    def _copy_to_extras(self, method: str, data: dict, path: str | None = None) -> None:
        """Send the same thing to the extra chats. Never raises."""
        for cid in self.extra_chat_ids:
            try:
                if path is None:
                    self._post(method, {**data, "chat_id": cid})
                else:
                    with open(path, "rb") as fh:
                        files = {"photo": (path.rsplit("/", 1)[-1], fh, "image/png")}
                        self._post(method, {**data, "chat_id": cid}, files=files)
                if not self._extras_announced:
                    self._extras_announced = True
                    log.info("extra chat %s: first send ok", cid)
            except Exception as exc:  # a second recipient is never worth an alert
                self.extra_failures += 1
                log.warning("extra chat %s failed: %s", cid, exc)

    def send_message(self, text: str, fanout: bool = True) -> dict:
        body = self._post("sendMessage",
                          {"chat_id": self.chat_id, "text": text, "disable_web_page_preview": True})
        if fanout:
            self._copy_to_extras("sendMessage", {"text": text, "disable_web_page_preview": True})
        return body

    def send_photo(self, path: str, caption: str = "", fanout: bool = True) -> dict:
        with open(path, "rb") as fh:
            files = {"photo": (path.rsplit("/", 1)[-1], fh, "image/png")}
            body = self._post("sendPhoto", {"chat_id": self.chat_id, "caption": caption[:1024]}, files=files)
        if fanout:
            self._copy_to_extras("sendPhoto", {"caption": caption[:1024]}, path=path)
        return body
