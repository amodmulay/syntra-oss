"""Persistent checkpoints for paused graphs, stored in SQLite under the data folder.

A paused plan or fix waits in the checkpoint file, so a server restart does not lose it.
One file holds every project's checkpoints. Thread ids carry the project id, so the
projects stay apart.

The compiled graph is cached per data folder, because tests point the data folder at
a fresh temp folder and each folder needs its own file.
"""

from __future__ import annotations

import sqlite3
import threading
from typing import Any, Callable

from langgraph.checkpoint.sqlite import SqliteSaver

from factory import store

_lock = threading.Lock()
_savers: dict[str, SqliteSaver] = {}
_graphs: dict[tuple[str, str], Any] = {}


def saver() -> SqliteSaver:
    path = store.data_dir() / "checkpoints.sqlite3"
    key = str(path)
    with _lock:
        if key not in _savers:
            path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(key, check_same_thread=False)
            _savers[key] = SqliteSaver(conn)
        return _savers[key]


def compiled(name: str, build: Callable[[SqliteSaver], Any]) -> Any:
    """The graph `name`, compiled once per data folder with the persistent saver."""
    checkpointer = saver()
    key = (name, str(store.data_dir()))
    with _lock:
        if key not in _graphs:
            _graphs[key] = build(checkpointer)
        return _graphs[key]


def close_all() -> None:
    """Close the checkpoint connections. Needed before a temp data folder can be deleted on Windows."""
    with _lock:
        for saver_ in _savers.values():
            saver_.conn.close()
        _savers.clear()
        _graphs.clear()

