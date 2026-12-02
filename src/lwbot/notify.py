"""Optional Slack (or any JSON webhook) notifications.

Set SLACK_WEBHOOK_URL in the environment (a Slack Incoming Webhook URL). Posting happens on
a background thread and never blocks or crashes the trading loop.
"""
from __future__ import annotations

import logging
import os
import threading

import httpx

log = logging.getLogger(__name__)


class Notifier:
    def __init__(self, prefix: str = ""):
        self.url = os.environ.get("SLACK_WEBHOOK_URL", "").strip()
        self.prefix = prefix

    def send(self, text: str) -> None:
        if not self.url:
            return
        threading.Thread(target=self._post, args=(f"{self.prefix}{text}",), daemon=True).start()

    def _post(self, text: str) -> None:
        try:
            httpx.post(self.url, json={"text": text}, timeout=10)
        except Exception as e:  # noqa: BLE001
            log.warning("webhook failed: %s", e)
