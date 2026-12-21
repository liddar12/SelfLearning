"""Process-local reuse of proven immutable NFL forecast source objects."""

from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
import json
from sys import getsizeof
from threading import Lock
import zlib

from ..store.supabase_journal import _MAX_OBJECT_BATCH_BYTES, _canonical
from ..store.supabase_store import StoreError


_MAX_SOURCE_CACHE_BYTES = 96 * 1024 * 1024
_MAX_SOURCE_CACHE_ENTRIES = 256
_MAX_GENERATION_PREFIX_BYTES = 24 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class _SourceObject:
    sequence: int
    received_utc: str
    payload_json: str
    wire_bytes: int

    def size(self):
        # Canonical JSON is ASCII. Account for the Python values and reserve
        # overhead for the IDs, LRU key/node and remaining object references.
        return 512 + getsizeof(self.payload_json) + getsizeof(self.received_utc) + getsizeof(self.sequence)

    def view(self, object_id):
        return {"object_id": object_id, "kind": "source_snapshot",
                "payload": json.loads(self.payload_json), "received_utc": self.received_utc}


@dataclass(frozen=True, slots=True)
class _GenerationPrefix:
    partition: tuple
    watermark: int
    last_sequence: int
    rows: tuple[bytes, ...]

    @classmethod
    def pack(cls, partition, watermark, rows):
        if not rows:
            return None
        last_sequence = int(rows[-1]["journal_seq"])
        if last_sequence <= 0:
            return None
        packed, size = [], 0
        for row in rows:
            value = zlib.compress(_canonical(row).encode("ascii"), level=1)
            size += getsizeof(value) + 16
            if size > _MAX_GENERATION_PREFIX_BYTES:
                return None
            packed.append(value)
        return cls(partition, int(watermark), last_sequence, tuple(packed))


class CaptureForecastSourceCache:
    """Bound to one v2 factory and populated only from validated RPCs."""

    def __init__(self, origin, key, *, max_bytes=_MAX_SOURCE_CACHE_BYTES, max_entries=_MAX_SOURCE_CACHE_ENTRIES):
        if (type(max_bytes) is not int or not 0 < max_bytes <= _MAX_SOURCE_CACHE_BYTES
                or type(max_entries) is not int or not 0 < max_entries <= _MAX_SOURCE_CACHE_ENTRIES):
            raise ValueError("invalid_forecast_source_cache_budget")
        self._origin = origin.rstrip("/")
        self._key_digest = sha256(key.encode("utf-8")).digest()
        self._max_bytes, self._max_entries = max_bytes, max_entries
        self._items = OrderedDict()
        self._bytes = 0
        self._generation_prefix = None
        self._lock = Lock()

    def matches_backend(self, origin, key):
        return self._origin == origin.rstrip("/") and self._key_digest == sha256(key.encode("utf-8")).digest()

    def read_generation_rows(self, partition, watermark, fetch):
        """Read a pinned immutable prefix only after a fresh tail check."""
        with self._lock:
            prefix = self._generation_prefix
        if prefix is not None and prefix.partition == partition and prefix.watermark <= int(watermark):
            # The SQL projection writes each generation's index in the same
            # commit and uses that generation's sequence. Start just before
            # the cached last row to check exact immutable bytes, permissions
            # and any later rows at the fresh global read fence.
            tail, fence = fetch(after=str(prefix.last_sequence - 1))
            if not tail or _canonical(tail[0]).encode("ascii") != zlib.decompress(prefix.rows[-1]):
                with self._lock:
                    if self._generation_prefix is prefix:
                        self._generation_prefix = None
                raise StoreError(502)
            if len(tail) == 1:
                rows = [json.loads(zlib.decompress(row)) for row in prefix.rows[:-1]]
                return rows + tail, fence, None
        rows, fence = fetch()
        return rows, fence, _GenerationPrefix.pack(partition, fence, rows)

    def remember_generation_rows(self, prefix):
        # Only call after the complete pinned snapshot, including all ACKs
        # and receipt/observation/revision bindings, has been validated.
        with self._lock:
            current = self._generation_prefix
            if current is None or current.watermark <= prefix.watermark:
                self._generation_prefix = prefix

    def _hits(self, partition, ids, fence):
        results = {}
        with self._lock:
            for object_id in ids:
                key = (partition, object_id)
                value = self._items.get(key)
                if value is not None and value.sequence <= fence:
                    self._items.move_to_end(key)
                    results[object_id] = value
        return results

    def _discard_partition(self, partition):
        for key in [key for key in self._items if key[0] == partition]:
            self._bytes -= self._items.pop(key).size()

    def _admit(self, partition, values):
        with self._lock:
            for object_id, value in values.items():
                old = self._items.get((partition, object_id))
                if old is not None and old != value:
                    self._discard_partition(partition)
                    raise StoreError(502)
            for object_id, value in values.items():
                key = (partition, object_id)
                if key in self._items:
                    self._items.move_to_end(key)
                    continue
                size = value.size()
                if size > self._max_bytes:
                    continue
                while len(self._items) >= self._max_entries or self._bytes + size > self._max_bytes:
                    self._bytes -= self._items.popitem(last=False)[1].size()
                self._items[key] = value
                self._bytes += size

    def read(self, partition, object_ids, fence, fetch):
        hits = self._hits(partition, object_ids, int(fence))
        missing = [object_id for object_id in object_ids if object_id not in hits]
        anchor = None
        if hits:
            # Keep the existing exact RPC, even for a fully warm request, to
            # check authorization and obtain a live same-backend fence witness.
            anchor = min(hits, key=lambda object_id: (len(hits[object_id].payload_json), object_id))
            missing.append(anchor)
        staged = {}
        staged_bytes = 0
        wire_bytes = 0
        matched_anchor = False

        def stage(row):
            nonlocal staged_bytes, matched_anchor, wire_bytes
            # Include the old aggregate wire budget even when cached rows
            # would no longer be represented in the returned RPC pages.
            row_bytes = len(_canonical(row)) + 1
            wire_bytes += row_bytes
            if row["kind"] != "source_snapshot":
                return
            object_id = row["object_id"]
            value = _SourceObject(int(row["journal_seq"]), row["received_utc"], row["payload_json"], row_bytes)
            if object_id == anchor:
                matched_anchor = value == hits[anchor]
            size = value.size()
            if len(staged) < self._max_entries and staged_bytes + size <= self._max_bytes:
                staged[object_id] = value
                staged_bytes += size

        current = {row["object_id"]: row for row in fetch(missing, watermark=fence, on_validated_row=stage)}
        if anchor is not None and not matched_anchor:
            with self._lock:
                self._discard_partition(partition)
            raise StoreError(502)
        omitted = {object_id: item for object_id, item in hits.items() if object_id not in current}
        if omitted and wire_bytes + sum(item.wire_bytes for item in omitted.values()) + len(object_ids) > _MAX_OBJECT_BATCH_BYTES:
            # Account for a worst-case bracket per page. For a result near
            # the limit, let the unchanged complete RPC decide exact bounds.
            return fetch(object_ids, watermark=fence)
        current.update({object_id: value.view(object_id) for object_id, value in omitted.items()})
        # The RPC first validates the entire result and exact ID set. A
        # missing, malformed or foreign row never publishes staged entries.
        if len(staged) == len(missing):
            self._admit(partition, staged)
        return [current[object_id] for object_id in sorted(object_ids)]
