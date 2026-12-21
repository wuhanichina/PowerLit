"""Bounded process-local cache of immutable edition data. No authorization or reply caching."""

import contextlib
import sqlite3
import threading
from collections import OrderedDict

from powerlit_mcp.chunker import terms


class Article:
    def __init__(self, rows):
        self.items = {row["part"]: row for row in rows}
        self.weight = 65536 + sum(2048 + 10 * len(r["text"]) for r in self.items.values())
        self._lock = threading.Lock()
        self._image = None

    @contextlib.contextmanager
    def index(self):
        # A separate connection per caller avoids sharing SQLite cursors between threads.
        # Only retain serialized, contentless FTS data for small documents.
        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            with self._lock:
                if self._image is not None:
                    db.deserialize(self._image)
                else:
                    db.execute("CREATE VIRTUAL TABLE f USING fts5(t,content='')")
                    db.executemany(
                        "INSERT INTO f(rowid,t) VALUES(?,?)",
                        ((n, terms(r["text"].replace("\0", " "))) for n, r in self.items.items()),
                    )
                    db.commit()
                    if (
                        self.weight <= 4 << 20
                        and hasattr(db, "serialize")
                        and hasattr(db, "deserialize")
                    ):
                        self._image = db.serialize()
            yield db


class Articles:
    def __init__(self, budget=24 << 20):
        self._data = OrderedDict()
        self._lock = threading.Lock()
        self._size = 0
        self.budget = budget

    def load(self, key, factory):
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
                return self._data[key]
        article = Article(factory())
        if article.weight <= self.budget:
            with self._lock:
                if key in self._data:
                    return self._data[key]
                while self._size + article.weight > self.budget:
                    _, old = self._data.popitem(last=False)
                    self._size -= old.weight
                self._data[key] = article
                self._size += article.weight
        return article
