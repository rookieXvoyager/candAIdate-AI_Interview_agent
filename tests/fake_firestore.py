"""An in-memory Firestore: just the calls the backend makes."""
import copy
import itertools
import threading
from datetime import datetime, timezone

from google.api_core.exceptions import NotFound
from google.cloud import firestore


def _resolve(value):
    """Copy a value the way a write would, with server timestamps filled in."""
    if value is firestore.SERVER_TIMESTAMP:
        return datetime.now(timezone.utc)
    if isinstance(value, dict):
        return {key: _resolve(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_resolve(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool, datetime)):
        return value
    raise TypeError(f"Firestore cannot store {type(value).__name__}")


def _merge(target, source):
    for key, value in source.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _merge(target[key], value)
        else:
            target[key] = value


class Snapshot:
    def __init__(self, reference, data):
        self.reference, self.id = reference, reference.id
        self.exists = data is not None
        self._data = data

    def to_dict(self):
        return copy.deepcopy(self._data)


class Document:
    def __init__(self, db, collection, key):
        self._db, self._collection, self.id = db, collection, key

    @property
    def _docs(self):
        return self._db.data.setdefault(self._collection, {})

    def get(self, transaction=None):
        with self._db.lock:
            return Snapshot(self, copy.deepcopy(self._docs.get(self.id)))

    def set(self, data, merge=False):
        with self._db.lock:
            self._db.check_write()
            data = _resolve(data)
            if merge and self.id in self._docs:
                _merge(self._docs[self.id], data)
            else:
                self._docs[self.id] = data

    def update(self, updates):
        with self._db.lock:
            self._db.check_write()
            if self.id not in self._docs:
                raise NotFound(f"No document to update: {self.id}")
            for path, value in updates.items():
                node = self._docs[self.id]
                *parents, leaf = path.split(".")
                for key in parents:
                    if not isinstance(node.get(key), dict):
                        node[key] = {}
                    node = node[key]
                node[leaf] = _resolve(value)


class Collection:
    def __init__(self, db, name, limit=None):
        self._db, self._name, self._limit = db, name, limit

    def document(self, key):
        if not key or "/" in key:
            raise ValueError("invalid document id")
        return Document(self._db, self._name, key)

    def limit(self, count):
        return Collection(self._db, self._name, count)

    def stream(self):
        keys = list(self._db.data.get(self._name, {}))
        return (self.document(key).get() for key in itertools.islice(keys, self._limit))


class Transaction:
    def update(self, reference, updates):
        reference.update(updates)


class Batch:
    def __init__(self):
        self._writes = []

    def set(self, reference, data):
        self._writes.append((reference.set, copy.copy(data)))

    def update(self, reference, updates):
        self._writes.append((reference.update, copy.copy(updates)))

    def commit(self):
        for write, data in self._writes:
            write(data)


class FakeFirestore:
    def __init__(self):
        self.data = {}
        self.lock = threading.RLock()
        self.failing_writes = 0  # how many of the next writes raise

    def check_write(self):
        if self.failing_writes:
            self.failing_writes -= 1
            raise RuntimeError("Firestore is unavailable")

    def collection(self, name):
        return Collection(self, name)

    def batch(self):
        return Batch()

    def transaction(self):
        return Transaction()

    def transactional(self, function):
        """Stand-in for ``firestore.transactional``: one transaction at a time."""

        def run(transaction, *args):
            with self.lock:
                return function(transaction, *args)

        return run
