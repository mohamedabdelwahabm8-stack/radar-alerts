"""Answer the recommendation command from its own listener block.

Deliberately separate from the alert bot: this process reads the chat, replies
to anything that looks like "SYMBOL PRICE", and exits. It never touches the
alert state, the watch list or the alert workflow.

It runs as a block of run_minutes (six blocks a day cover the clock), polling
Telegram every 20 seconds, so a reply lands in under a minute instead of waiting
for GitHub's cron, which fires late or not at all.

Two things matter for trust:

* the update offset is stored on a small branch, so a run never answers the same
  message twice;
* the very first run only drains the queue. Telegram keeps up to 100 updates for
  a bot that has never read them, and answering that backlog would be a burst of
  messages he never asked for.

Standard library only: no install step, so a run costs a few seconds.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.request

from . import recommend

BRANCH = "recommend-state"
STATE_PATH = "recommend.json"
WORKFLOW_FILE = "recommend.yml"
log = logging.getLogger("recommend")


def _open(url: str, data=None, headers=None, method=None):
    body = json.dumps(data).encode() if data is not None else None
    request = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    return urllib.request.urlopen(request, timeout=20)


def _json(url: str, data=None, headers=None, method=None):
    raw = _open(url, data, headers, method).read()
    return json.loads(raw) if raw else {}


class GitHub:
    def __init__(self, token: str, repo: str):
        self.token, self.repo = token, repo
        self.head = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "radar-recommend",
        }

    def _url(self, path: str) -> str:
        return f"https://api.github.com/repos/{self.repo}/{path}"

    def read_state(self) -> tuple[dict, str | None]:
        try:
            body = _json(self._url(f"contents/{STATE_PATH}?ref={BRANCH}"), headers=self.head)
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 409):
                return {}, None
            raise
        try:
            return json.loads(base64.b64decode(body.get("content") or "").decode() or "{}"), body.get("sha")
        except ValueError:
            return {}, body.get("sha")

    def _ensure_branch(self) -> None:
        try:
            main = _json(self._url("git/ref/heads/main"), headers=self.head)
        except urllib.error.HTTPError:
            main = {}
        sha = ((main.get("object") or {}).get("sha")) or ""
        if not sha:
            return
        try:
            _json(self._url("git/refs"), {"ref": f"refs/heads/{BRANCH}", "sha": sha}, self.head, "POST")
        except urllib.error.HTTPError as exc:
            if exc.code not in (422,):  # already there
                log.warning("could not create the state branch (%s)", exc)

    def write_state(self, state: dict, sha: str | None) -> bool:
        payload = {
            "message": "recommend offset %s" % state.get("offset"),
            "content": base64.b64encode(json.dumps(state, ensure_ascii=False, indent=2).encode()).decode(),
            "branch": BRANCH,
        }
        if sha:
            payload["sha"] = sha
        else:
            self._ensure_branch()
        try:
            _json(self._url(f"contents/{STATE_PATH}"), payload, self.head, "PUT")
            return True
        except urllib.error.HTTPError as exc:
            log.error("could not save the offset (%s): %s", exc.code, exc.read()[:200])
            return False

    def disable_workflow(self) -> None:
        try:
            _open(self._url(f"actions/workflows/{WORKFLOW_FILE}/disable"), None, self.head, "PUT")
            log.error("recommend workflow disabled after a Telegram conflict")
        except urllib.error.HTTPError as exc:
            log.error("could not disable the workflow (%s); the flag in the state file stops it", exc.code)


class Telegram:
    def __init__(self, token: str):
        self.token = token

    def _url(self, method: str) -> str:
        return f"https://api.telegram.org/bot{self.token}/{method}"

    def updates(self, offset: int | None) -> list[dict]:
        data = {"limit": 50, "timeout": 0, "allowed_updates": '["message"]'}
        if offset:
            data["offset"] = offset
        try:
            body = _json(self._url("getUpdates"), data)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode()[:300]
            raise RuntimeError("getUpdates HTTP %s: %s" % (exc.code, detail))
        if not body.get("ok"):
            raise RuntimeError("getUpdates: %s" % body.get("description"))
        return body.get("result") or []

    def send(self, chat_id: str, text: str) -> None:
        body = _json(self._url("sendMessage"), {"chat_id": chat_id, "text": text,
                                                "disable_web_page_preview": True})
        if not body.get("ok"):
            raise RuntimeError("sendMessage: %s" % body.get("description"))


def known_symbols() -> set[str]:
    """The tradable US list, so a typo gets the format message, not a card."""
    key = os.environ.get("APCA_API_KEY_ID")
    secret = os.environ.get("APCA_API_SECRET_KEY")
    if not key or not secret:
        return set()
    url = "https://paper-api.alpaca.markets/v2/assets?status=active&asset_class=us_equity"
    head = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret, "User-Agent": "radar-recommend"}
    try:
        rows = _json(url, headers=head)
    except Exception as exc:
        log.warning("symbol list unavailable (%s)", exc)
        return set()
    return {str(r.get("symbol", "")).upper() for r in rows if r.get("tradable")}


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or ""
    chat_id = str(os.environ.get("TELEGRAM_CHAT_ID") or "")
    gh_token = os.environ.get("GITHUB_TOKEN") or ""
    repo = os.environ.get("GITHUB_REPOSITORY") or ""
    if not token or not chat_id:
        log.error("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID missing")
        return 1

    run_minutes = float(os.environ.get("RECOMMEND_RUN_MINUTES") or 240)
    interval = float(os.environ.get("RECOMMEND_POLL_SECONDS") or 20)
    deadline = time.monotonic() + run_minutes * 60

    gh = GitHub(gh_token, repo) if gh_token and repo else None
    state, sha = gh.read_state() if gh else ({}, None)
    if state.get("disabled"):
        log.error("switched off earlier: %s", state.get("reason") or "no reason recorded")
        return 0

    telegram = Telegram(token)
    log.info("listening for %.0f minute(s), polling every %.0fs, offset %s",
             run_minutes, interval, state.get("offset"))
    symbols = None
    answered = 0
    last_beat = time.monotonic()
    while time.monotonic() < deadline:
        try:
            updates = telegram.updates(state.get("offset"))
        except Exception as exc:  # a network blip must not end a four-hour block
            text = "%s: %s" % (type(exc).__name__, exc)
            log.error("getUpdates failed (%s)", text)
            if "409" in text or "webhook" in text.lower():
                state.update({"disabled": True, "reason": "telegram 409: a webhook is set on this bot"})
                if gh:
                    gh.write_state(state, sha)
                    gh.disable_workflow()
                return 1
            time.sleep(interval * 3)
            continue

        if not updates:
            if time.monotonic() - last_beat > 600:
                log.info("still listening, %d answered so far", answered)
                last_beat = time.monotonic()
            time.sleep(interval)
            continue

        highest = max(int(u.get("update_id") or 0) for u in updates)
        # A bot that has never read its queue can hold a backlog. On the first
        # run anything older than a quarter of an hour is left alone, so a fresh
        # test message is still answered while yesterday's messages are not.
        first_run = not state.get("offset")
        now = time.time()
        for update in updates:
            message = update.get("message") or {}
            if str((message.get("chat") or {}).get("id")) != chat_id:
                continue
            text = (message.get("text") or "").strip()
            if not text:
                continue
            if first_run:
                sent_at = int(message.get("date") or 0)
                if sent_at and now - sent_at > 15 * 60:
                    log.info("first run: skipping a message from %d minutes ago", (now - sent_at) // 60)
                    continue
            if symbols is None:
                symbols = known_symbols()
            reply = recommend.handle(text, lambda s: not symbols or s in symbols)
            try:
                telegram.send(chat_id, reply)
                answered += 1
                log.info("answered %r", text[:40])
            except Exception as exc:
                log.error("send failed (%s: %s)", type(exc).__name__, exc)
        state["offset"] = highest + 1
        if gh:
            try:
                if gh.write_state(state, sha):
                    state, sha = gh.read_state()
            except Exception as exc:  # the offset is retried next round
                log.error("state save failed (%s: %s)", type(exc).__name__, exc)
        time.sleep(interval)

    log.info("block finished: %d answered, offset %s", answered, state.get("offset"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
