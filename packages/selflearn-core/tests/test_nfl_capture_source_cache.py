"""Reuse immutable forecast inputs only at a freshly checked scoped fence."""

import json
from unittest.mock import patch

import pytest

from selflearn_core.adapters import nfl_capture_application_v2 as application
from selflearn_core.adapters import nfl_capture_source_cache as source_cache
from selflearn_core.adapters.nfl_capture_application_journal import NFLCaptureApplicationJournal
from selflearn_core.adapters.nfl_capture_source_cache import CaptureForecastSourceCache
from selflearn_core.probability_receipts import fingerprint
from selflearn_core.store.supabase_store import StoreError

from test_supabase_journal import object_row, page


ORIGIN = "https://cache-scope.supabase.invalid"
SECRET = "sb_secret_private_fixture_only"
GAME = application.CaptureGameScope(2026, 11, "GAME1")
OTHER_GAME = application.CaptureGameScope(2026, 11, "GAME2")
SMALL = object_row({"calibration": []}, "source_snapshot", "20")
LARGE = object_row({"pool": ["p" * 200]}, "source_snapshot", "22")
IDS = [SMALL["object_id"], LARGE["object_id"]]
OBJECTS = "/rest/v1/rpc/selflearn_journal_read_objects_v1"
GAME_READ = "/rest/v1/rpc/selflearn_journal_read_observed_game_v1"


class Wire:
    def __init__(self):
        self.rows = {row["object_id"]: row.copy() for row in (SMALL, LARGE)}
        self.watermark, self.policy = "50", "initial"
        self.objects, self.views = [], []
        self.mutate = None

    def __call__(self, method, path, *, data):
        assert method == "POST"
        if path.endswith("prepare_capture_generation_proofs_v1"):
            return {"version": 2, "kind": "nfl.capture_generation_proofs.v1",
                    "scope": "derived_generation_envelope_proofs_only",
                    "game_scope": json.loads(data["p_game_scope_json"]), "policy_id": fingerprint("proof"),
                    "total_generation_count": 0, "verified_generation_count": 0,
                    "remaining_generation_count": 0, "prepared_object_id": None, "added": False,
                    "durable_ack": False, "learning_accepted": False}
        if path.endswith("prepare_capture_membership_v3"):
            return {"version": 2, "kind": "nfl.capture_membership_cache.v2",
                    "scope": "derived_membership_cache_only", "durable_ack": False, "learning_accepted": False,
                    "season": data["p_season"], "weeks": json.loads(data["p_weeks_json"]),
                    "game_scope": json.loads(data["p_game_scope_json"]), "authority_watermark": "20",
                    "policy_id": fingerprint(self.policy), "cache_id": fingerprint("cache"),
                    "membership_id": fingerprint("membership"), "member_count": 0, "group_count": 0}
        if path == GAME_READ:
            self.views.append((data["p_view"], data["p_watermark"]))
            return page([], watermark=self.watermark)
        assert path == OBJECTS
        ids = json.loads(data["p_key"])
        fence = data["p_watermark"]
        self.objects.append((set(ids), fence))
        found = [self.rows[oid].copy() for oid in ids if oid in self.rows
                 and int(data["p_after"] or "0") < int(self.rows[oid]["journal_seq"]) <= int(fence)]
        found.sort(key=lambda row: int(row["journal_seq"]))
        more = len(found) > data["p_limit"]
        found = found[:data["p_limit"]]
        if self.mutate is not None:
            found = self.mutate(found)
        return page(found, watermark=fence, next_after=found[-1]["journal_seq"] if more else None)


def read(wire, cache, *, scope=GAME, origin=ORIGIN, key=SECRET, prepare=True, page_size=500, ids=IDS):
    db = NFLCaptureApplicationJournal(origin, key, transport=wire, forecast_source_cache=cache, page_size=page_size)
    if prepare:
        db.prepare_capture_membership(scope.season, [scope.week], game_scope=scope.document())
    snapshot = application._snapshot(db, scope.document())
    return application._game_source_reader(db, scope)(ids, watermark=snapshot["watermark"])


def test_cached_sources_still_check_exact_live_anchor_and_reload_all_mutable_views():
    wire, cache = Wire(), CaptureForecastSourceCache(ORIGIN, SECRET)
    original = read(wire, cache)
    assert wire.objects == [(set(IDS), "50")]
    # A caller cannot change a cached nested result. Advance the observed
    # global fence as another worker would after recording a correction.
    next(row for row in original if row["object_id"] == LARGE["object_id"])["payload"]["pool"].clear()
    wire.watermark = "71"
    recovered = read(wire, cache)
    assert next(row for row in recovered if row["object_id"] == LARGE["object_id"])["payload"]["pool"] == ["p" * 200]
    assert wire.objects[-1] == ({SMALL["object_id"]}, "71")
    assert wire.views[-4:] == [("receipts", None), ("game_generations", "71"),
                              ("revisions", "71"), ("observations", "71")]


def test_policy_game_origin_and_credential_partition_reuse_and_require_fresh_prepare():
    wire, cache = Wire(), CaptureForecastSourceCache(ORIGIN, SECRET)
    read(wire, cache)
    read(wire, cache, prepare=False)
    read(wire, cache, origin="https://other.supabase.invalid")
    read(wire, cache, key="sb_secret_other_fixture_only")
    read(wire, cache, scope=OTHER_GAME)
    wire.policy = "new_database_validation_policy"
    read(wire, cache)
    assert wire.objects == [(set(IDS), "50")] * 6
    read(wire, cache)
    assert wire.objects[-1] == ({SMALL["object_id"]}, "50")


def test_cached_row_after_requested_fence_is_queried_and_cannot_count_as_present():
    wire, cache = Wire(), CaptureForecastSourceCache(ORIGIN, SECRET)
    read(wire, cache)
    wire.watermark = "21"
    with pytest.raises(StoreError) as error:
        read(wire, cache)
    assert error.value.status == 502 and wire.objects[-1] == (set(IDS), "21")


@pytest.mark.parametrize("fault", ["missing", "foreign", "hash", "future", "clock"])
def test_partial_invalid_batches_never_seed_any_cached_object(fault):
    wire, cache = Wire(), CaptureForecastSourceCache(ORIGIN, SECRET)
    def damaged(rows):
        if rows[0]["object_id"] != LARGE["object_id"]:
            return rows
        if fault == "missing":
            return []
        if fault == "foreign":
            return [object_row({"unrequested": True}, "source_snapshot", "22")]
        key, value = {"hash": ("payload_json", '{"wrong":2}'),
                      "future": ("journal_seq", "900"),
                      "clock": ("received_utc", "invalid")}[fault]
        return [{**rows[0], key: value}]
    wire.mutate = damaged
    with pytest.raises(StoreError) as error:
        read(wire, cache, page_size=1)
    assert error.value.status == 502 and len(wire.objects) == 2
    wire.mutate = None
    read(wire, cache)
    assert wire.objects[-1] == (set(IDS), "50")


def test_warm_read_does_not_hide_live_source_rpc_denial_or_changed_insert_clock():
    wire, cache = Wire(), CaptureForecastSourceCache(ORIGIN, SECRET)
    read(wire, cache)
    def denied(_rows):
        raise StoreError(403)
    wire.mutate = denied
    with pytest.raises(StoreError) as error:
        read(wire, cache)
    assert error.value.status == 403 and wire.objects[-1] == ({SMALL["object_id"]}, "50")

    wire.mutate = None
    wire.rows[SMALL["object_id"]]["received_utc"] = "2026-01-01T00:00:00Z"
    with pytest.raises(StoreError) as error:
        read(wire, cache)
    assert error.value.status == 502
    read(wire, cache)
    assert wire.objects[-1] == (set(IDS), "50")


def test_byte_and_count_limits_discard_large_entries_and_evict_old_sources():
    wire = Wire()
    small_budget = CaptureForecastSourceCache(ORIGIN, SECRET, max_bytes=1)
    for _ in range(2):
        assert len(read(wire, small_budget)) == 2
    assert wire.objects == [(set(IDS), "50")] * 2 and small_budget._bytes == 0

    one_entry = CaptureForecastSourceCache(ORIGIN, SECRET, max_entries=1)
    for object_id in IDS:
        read(wire, one_entry, ids=[object_id])
    assert [key[1] for key in one_entry._items] == [LARGE["object_id"]]
    assert 0 < one_entry._bytes < one_entry._max_bytes


def test_combined_result_near_legacy_wire_budget_rechecks_full_authoritative_batch(monkeypatch):
    wire, cache = Wire(), CaptureForecastSourceCache(ORIGIN, SECRET)
    original = read(wire, cache)
    monkeypatch.setattr(source_cache, "_MAX_OBJECT_BATCH_BYTES", 1)
    assert read(wire, cache) == original
    assert wire.objects[-2:] == [({SMALL["object_id"]}, "50"), (set(IDS), "50")]


def test_generation_prefix_checks_new_rows_and_keeps_older_fences_independent():
    cache = CaptureForecastSourceCache(ORIGIN, SECRET)
    partition = (GAME, fingerprint("database policy"), 22)
    raw = [{"journal_seq": "21", "payload_json": "first"}, {"journal_seq": "22", "payload_json": "second"}]
    requests = []

    def read(fence):
        def fetch(*, after=None):
            requests.append((after, fence))
            return [row.copy() for row in raw if int(after or 0) < int(row["journal_seq"]) <= int(fence)], fence
        return cache.read_generation_rows(partition, fence, fetch)

    initial, _, staged = read("50")
    assert read("50")[0] == initial and requests == [(None, "50")] * 2
    cache.remember_generation_rows(staged)
    unlocked, fence, staged = read("51")
    assert unlocked == initial and fence == "51" and staged is None
    assert requests[-1] == ("21", "51")
    unlocked[0]["payload_json"] = "caller-mutated"
    assert read("51")[0] == initial

    # A new generation can arrive between SQL prewarm and the global read.
    raw.append({"journal_seq": "52", "payload_json": "newly committed"})
    fresh, _, checked = read("52")
    assert fresh == raw and requests[-2:] == [("21", "52"), (None, "52")]
    cache.remember_generation_rows(checked)
    old, _, older = read("50")
    assert old == initial and requests[-1] == (None, "50")
    cache.remember_generation_rows(older)
    assert read("53")[0] == raw and requests[-1] == ("51", "53")


def test_generation_anchor_requires_identical_json_types():
    cache = CaptureForecastSourceCache(ORIGIN, SECRET)
    partition = (GAME, fingerprint("database policy"), 22)
    row = {"journal_seq": "22", "payload_json": "verified", "count": 1}
    fetch = lambda **cursor: ([row.copy()], "50")
    _, _, prefix = cache.read_generation_rows(partition, "50", fetch)
    cache.remember_generation_rows(prefix)
    row["count"] = True  # Python considers True == 1, but these JSON values differ.
    with pytest.raises(StoreError) as error:
        cache.read_generation_rows(partition, "50", fetch)
    assert error.value.status == 502


def test_generation_cache_is_bounded_and_clears_the_prefix_when_live_anchor_changes(monkeypatch):
    cache = CaptureForecastSourceCache(ORIGIN, SECRET)
    partition = (GAME, fingerprint("database policy"), 22)
    raw = {"journal_seq": "22", "payload_json": "verified"}
    fetch = lambda **cursor: ([raw.copy()], "50")
    _, _, staged = cache.read_generation_rows(partition, "50", fetch)
    cache.remember_generation_rows(staged)

    def denied(**_):
        raise StoreError(403)
    with pytest.raises(StoreError) as error:
        cache.read_generation_rows(partition, "50", denied)
    assert error.value.status == 403

    raw["payload_json"] = "changed"
    with pytest.raises(StoreError) as error:
        cache.read_generation_rows(partition, "50", fetch)
    assert error.value.status == 502
    monkeypatch.setattr(source_cache, "_MAX_GENERATION_PREFIX_BYTES", 1)
    rows, _, prefix = cache.read_generation_rows(partition, "50", fetch)
    assert rows == [raw] and prefix is None
