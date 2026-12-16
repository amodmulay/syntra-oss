"""A live event log for the control room.

Each graph node that runs, and each run that starts or ends, adds one event here.
The control room reads them through GET /events (a list) or GET /events/stream
(Server-Sent Events, which pushes each new event as it happens).

The log is in memory and keeps the last 500 events. It is lost on restart. A
database-backed history is a later stage, once runs must survive a restart.
"""

from __future__ import annotations

import threading
import time
from collections import deque


class EventLog:
    def __init__(self, maxlen: int = 500) -> None:
        self._events: deque[dict] = deque(maxlen=maxlen)
        self._seq = 0
        self._cond = threading.Condition()

    def add(self, project_id: str, run_id: str, kind: str, **data: object) -> dict:
        with self._cond:
            self._seq += 1
            event = {
                "seq": self._seq,
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()),
                "project_id": project_id,
                "run_id": run_id,
                "kind": kind,
                **data,
            }
            self._events.append(event)
            self._cond.notify_all()
            return event

    def since(self, seq: int) -> list[dict]:
        with self._cond:
            return [e for e in self._events if e["seq"] > seq]

    def wait_for(self, seq: int, timeout: float) -> list[dict]:
        """Block until there is an event after `seq`, or the timeout passes."""
        with self._cond:
            if not any(e["seq"] > seq for e in self._events):
                self._cond.wait(timeout)
            return [e for e in self._events if e["seq"] > seq]


log = EventLog()
