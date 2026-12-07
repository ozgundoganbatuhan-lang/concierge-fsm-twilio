"""In-memory event hub feeding the live dashboard over Server-Sent Events."""
from __future__ import annotations

import asyncio
import re
import time
from collections import deque


def mask_phone(s: str | None) -> str | None:
    if not s:
        return s
    d = re.sub(r"\D", "", s)
    return ("+" if s.startswith("+") else "") + "•" * max(0, len(d) - 4) + d[-4:]


class Hub:
    def __init__(self, max_events: int = 2000):
        self.events: deque[dict] = deque(maxlen=max_events)
        self.sessions: dict[str, dict] = {}
        self._subs: set[asyncio.Queue] = set()

    def publish(self, session: str, event: str, **data) -> dict:
        ev = {"ts": time.time(), "session": session, "event": event, **data}
        self.events.append(ev)
        snap = self.sessions.setdefault(session, {"session": session, "started": ev["ts"], "turns": 0})
        snap["updated"] = ev["ts"]
        if "state" in data:
            snap["state"] = data["state"]
        if event == "turn" and data.get("role") == "agent":
            snap["turns"] += 1
        for q in list(self._subs):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                pass
        return ev

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)


hub = Hub()
