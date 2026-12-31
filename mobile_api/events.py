"""Bus de eventos por proyecto para el flujo SSE."""

from __future__ import annotations

import asyncio
import threading
import time
from collections import defaultdict, deque


class EventBus:
    """Fan-out de eventos a los suscriptores SSE de cada proyecto.

    Cada evento recibe un id creciente por proyecto. Se guardan los últimos
    eventos para reenviarlos cuando la app reconecta con Last-Event-ID.
    """

    REPLAY_SIZE = 200

    def __init__(self) -> None:
        self._subs: dict[str, set[asyncio.Queue]] = defaultdict(set)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._seq: dict[str, int] = defaultdict(int)
        self._history: dict[str, deque[dict]] = defaultdict(
            lambda: deque(maxlen=self.REPLAY_SIZE)
        )
        self._lock = threading.Lock()

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self, project_id: str, after_event_id: int | None = None) -> asyncio.Queue:
        """Crea una cola y, si se pide, reenvía los eventos posteriores al id dado."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=200)
        with self._lock:
            self._subs[project_id].add(queue)
            replay = [
                event for event in self._history.get(project_id, ())
                if after_event_id is not None and event["event_id"] > after_event_id
            ]
        for event in replay:
            queue.put_nowait(event)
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
        with self._lock:
            self._seq[project_id] += 1
            payload["event_id"] = self._seq[project_id]
            self._history[project_id].append(payload)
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
