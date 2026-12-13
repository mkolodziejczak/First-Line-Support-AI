"""In-process event bus: everything the dashboard shows travels through here.

Publishers may be on the event loop (ingest, triage) or on worker threads (fixer
sessions stream from a blocking subprocess), so ``publish`` is thread-safe: off
the loop it hops over with ``call_soon_threadsafe``. Each subscriber (one per
open dashboard) gets its own bounded queue; a dashboard that cannot keep up
loses old events rather than stalling the system.
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

_QUEUE_MAX = 5000


class EventBus:
    def __init__(self) -> None:
        self._subs: set[asyncio.Queue[dict[str, Any]]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = threading.Lock()

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=_QUEUE_MAX)
        with self._lock:
            self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._subs.discard(q)

    def publish(self, type_: str, data: Any) -> None:
        event = {"type": type_, "ts": time.time(), "data": data}
        loop = self._loop
        if loop is None:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self._fanout(event)
        elif not loop.is_closed():
            loop.call_soon_threadsafe(self._fanout, event)

    def _fanout(self, event: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            if q.full():
                try:
                    q.get_nowait()  # drop the oldest
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(event)


bus = EventBus()
