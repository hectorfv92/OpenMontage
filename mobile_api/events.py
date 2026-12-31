"""Bus de eventos por proyecto para el flujo SSE."""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict


class EventBus:
    """Fan-out de eventos a los suscriptores SSE de cada proyecto."""

    def __init__(self) -> None:
        self._subs: dict[str, set[asyncio.Queue]] = defaultdict(set)
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self, project_id: str) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=200)
        self._subs[project_id].add(queue)
        return queue

    def unsubscribe(self, project_id: str, queue: asyncio.Queue) -> None:
        subs = self._subs.get(project_id)
        if subs is not None:
            subs.discard(queue)
            if not subs:
                self._subs.pop(project_id, None)

    def publish(self, project_id: str, event: dict) -> None:
        """Publica un evento. Seguro desde hilos y desde el bucle de eventos."""
        payload = {"project_id": project_id, "ts": time.time(), **event}
        try:
            asyncio.get_running_loop()
            in_loop = True
        except RuntimeError:
            in_loop = False
        if in_loop:
            self._deliver(payload)
        elif self._loop is not None:
            self._loop.call_soon_threadsafe(self._deliver, payload)

    def _deliver(self, payload: dict) -> None:
        project_id = payload["project_id"]
        for queue in list(self._subs.get(project_id, ())):
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                # Descarta el evento más viejo para no bloquear al agente.
                try:
                    queue.get_nowait()
                    queue.put_nowait(payload)
                except Exception:
                    pass
