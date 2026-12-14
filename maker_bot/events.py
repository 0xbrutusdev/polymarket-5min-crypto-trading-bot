"""In-process event bus between the bot and whatever watches it.

The engine writes every decision to the log file and hands the same record to
`EventBus.publish`. Market data snapshots, order lifecycle updates and health
records go to the bus only. The trading terminal subscribes here; it never
reads engine state directly and never blocks the loop.

Publishing never waits on a subscriber. A subscriber that falls behind loses
its oldest events and is told how many (`Subscription.dropped`), so a stalled
browser tab cannot slow a tick or grow memory without bound.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Iterator


class Subscription:
    """One consumer's bounded queue. Created by `EventBus.subscribe`."""

    def __init__(self, bus: "EventBus", maxsize: int) -> None:
        self._bus = bus
        self._items: deque[tuple[int, dict]] = deque()
        self._maxsize = maxsize
        self._cond = threading.Condition()
        self.dropped = 0
        self.closed = False

    def _push(self, seq: int, record: dict) -> None:
        with self._cond:
            if self.closed:
                return
            if len(self._items) >= self._maxsize:
                self._items.popleft()
                self.dropped += 1
            self._items.append((seq, record))
            self._cond.notify()

    def get(self, timeout: float | None = None) -> tuple[int, dict] | None:
        """Next (sequence, record), or None after `timeout` seconds or once closed."""
        with self._cond:
            if not self._items and not self.closed:
                self._cond.wait(timeout)
            if self._items:
                return self._items.popleft()
            return None

    def drain(self) -> list[tuple[int, dict]]:
        with self._cond:
            out = list(self._items)
            self._items.clear()
            return out

    def close(self) -> None:
        with self._cond:
            self.closed = True
            self._cond.notify_all()
        self._bus._forget(self)

    def __iter__(self) -> Iterator[tuple[int, dict]]:
        while not self.closed:
            item = self.get(timeout=0.5)
            if item is not None:
                yield item


class EventBus:
    """Fan-out with a replay buffer. Thread-safe; publish is O(subscribers)."""

    def __init__(self, capacity: int = 4000) -> None:
        self._lock = threading.Lock()
        self._history: deque[tuple[int, dict]] = deque(maxlen=capacity)
        self._subs: list[Subscription] = []
        self._seq = 0
        self.published = 0

    def publish(self, record: dict) -> int:
        """Stamp `record` with a sequence number and hand it to every subscriber.

        The record is not copied: publishers hand over dicts they no longer
        mutate (the engine builds a fresh one per decision).
        """
        with self._lock:
            self._seq += 1
            seq = self._seq
            self._history.append((seq, record))
            self.published += 1
            subs = list(self._subs)
        for sub in subs:
            sub._push(seq, record)
        return seq

    def emit(self, event: str, **fields) -> int:
        """Publish `{"event": event, "ts": <wall seconds>, **fields}`."""
        record = {"event": event, "ts": fields.pop("ts", None) or time.time(), **fields}
        return self.publish(record)

    def subscribe(self, maxsize: int = 5000, *, replay_from: int | None = None) -> Subscription:
        """A new subscription. With `replay_from`, events after that sequence
        number that are still in the buffer are queued first, so a client
        that reconnects misses nothing the buffer still holds."""
        sub = Subscription(self, maxsize)
        with self._lock:
            if replay_from is not None:
                for seq, record in self._history:
                    if seq > replay_from:
                        sub._push(seq, record)
            self._subs.append(sub)
        return sub

    def history(self, since: int = 0) -> list[tuple[int, dict]]:
        with self._lock:
            return [(seq, record) for seq, record in self._history if seq > since]

    @property
    def sequence(self) -> int:
        with self._lock:
            return self._seq

    def subscribers(self) -> int:
        with self._lock:
            return len(self._subs)

    def _forget(self, sub: Subscription) -> None:
        with self._lock:
            if sub in self._subs:
                self._subs.remove(sub)
