"""WebSocket hub: fans out engine events to connected dashboard clients."""
from __future__ import annotations

import asyncio
from typing import Any

from ..util import json_safe


class Hub:
    def __init__(self) -> None:
        self._queues: dict[Any, asyncio.Queue] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    @property
    def client_count(self) -> int:
        return len(self._queues)

    def register(self, websocket: Any) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=300)
        self._queues[websocket] = q
        return q

    def unregister(self, websocket: Any) -> None:
        self._queues.pop(websocket, None)

    def publish(self, event_type: str, data: dict) -> None:
        msg = {"type": event_type, "data": json_safe(data)}
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self._fanout(msg)
        else:
            try:
                loop.call_soon_threadsafe(self._fanout, msg)
            except RuntimeError:
                pass

    def _fanout(self, msg: dict) -> None:
        for q in list(self._queues.values()):
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                    q.put_nowait(msg)
                except Exception:
                    pass

    async def sender(self, websocket: Any, queue: asyncio.Queue) -> None:
        while True:
            msg = await queue.get()
            await websocket.send_json(msg)
