"""Telegram notifications for drop progress.

Reads telegram.json ({"bot_token": "", "chat_id": ""}) next to this file.
Without it, notifications are off. Run `python notify.py` to set it up.

Request URLs contain the bot token, so never log a URL or an exception message.
"""
import json
import os
import queue
import threading

import requests

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "telegram.json")
API_URL = "https://api.telegram.org/bot{token}/{method}"
TIMEOUT = 10


def load_settings():
    """Returns (bot_token, chat_id), each "" when not set."""
    try:
        with open(CONFIG_PATH, encoding="utf-8-sig") as f:
            data = json.load(f)
        return str(data.get("bot_token") or "").strip(), str(data.get("chat_id") or "").strip()
    except FileNotFoundError:
        return "", ""
    except (OSError, ValueError, AttributeError):
        print(f"Couldn't read {CONFIG_PATH} - check that it is valid JSON")
        return "", ""


def call_api(token, method, params):
    """Returns (result, None) on success or (None, reason) on failure."""
    try:
        response = requests.post(API_URL.format(token=token, method=method), json=params, timeout=TIMEOUT)
        body = response.json()
    except (requests.RequestException, ValueError) as e:
        return None, type(e).__name__
    if not body.get("ok"):
        return None, body.get("description", "unknown error")
    return body.get("result"), None


class Notifier:
    def __init__(self, log=print):
        self.log = log
        self.notified = set()     # drops already announced as ready
        self.message_id = None    # the live progress message
        self.live_text = None
        self.last_error = None

    def handle(self, in_progress, completed, streamers):
        """in_progress: {name: ("45%", minutes_left)}, completed: set of names."""
        token, chat_id = load_settings()
        if not token or not chat_id:
            return

        # Teammates share one reward, so report per drop rather than per streamer
        drop_of = {s[0]: s[4] for s in streamers}
        ready = {drop_of.get(name, name) for name in completed}
        progress = {drop_of.get(name, name): value for name, value in in_progress.items()}

        for drop in sorted(ready - self.notified):
            if self._send(token, chat_id, f"Ready to claim: {drop}") is not None:
                self.notified.add(drop)

        lines = [f"{drop}: {percent} ({minutes} min left)"
                 for drop, (percent, minutes) in sorted(progress.items()) if drop not in ready]
        self._update_live(token, chat_id, "\n".join(["Drop progress", *(lines or ["No drops in progress"])]))

    def _send(self, token, chat_id, text, silent=False):
        result, error = call_api(token, "sendMessage",
                                 {"chat_id": chat_id, "text": text, "disable_notification": silent})
        self._report(error)
        return result

    def _update_live(self, token, chat_id, text):
        if text == self.live_text:
            return
        if self.message_id is not None:
            _, error = call_api(token, "editMessageText",
                                {"chat_id": chat_id, "message_id": self.message_id, "text": text})
            if error is None or "not modified" in error:
                self.live_text = text
                return
            if "not found" not in error:
                self._report(error)   # temporary problem - retry on the next update
                return
        result = self._send(token, chat_id, text, silent=True)
        if result is not None:
            self.message_id = result["message_id"]
            self.live_text = text

    def _report(self, error):
        # Log each distinct problem once, not on every inventory snapshot
        if error and error != self.last_error:
            self.log(f"Telegram notification failed: {error}")
        self.last_error = error


_queue = queue.Queue()
_worker = None
_worker_lock = threading.Lock()


def _run(notifier):
    while True:
        snapshot = _queue.get()
        try:
            notifier.handle(*snapshot)
        except Exception as e:
            notifier.log(f"Telegram notification failed: {type(e).__name__}")


def update(in_progress, completed, streamers, log=print):
    """Queues a snapshot; a background thread sends it so callers never block."""
    global _worker
    with _worker_lock:
        if _worker is None:
            _worker = threading.Thread(target=_run, args=(Notifier(log),), daemon=True)
            _worker.start()
    _queue.put((dict(in_progress), set(completed), list(streamers)))


def main():
    token, chat_id = load_settings()
    if not token:
        print(f'Create {CONFIG_PATH} containing {{"bot_token": "<token from @BotFather>", "chat_id": ""}}')
        return
    if not chat_id:
        updates, error = call_api(token, "getUpdates", {})
        if error:
            print(f"Telegram error: {error}")
            return
        chats = {u["message"]["chat"]["id"] for u in updates if "message" in u}
        if not chats:
            print("No messages found. Send your bot any message in Telegram, then run this again.")
        for found in chats:
            print(f'Put this in telegram.json as "chat_id": "{found}"')
        return
    _, error = call_api(token, "sendMessage", {"chat_id": chat_id, "text": "Rust drops notifications are working."})
    print(f"Telegram error: {error}" if error else "Test message sent.")


if __name__ == "__main__":
    main()
