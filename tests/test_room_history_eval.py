"""Room shapes in the position history (room_layout table) and the eval script's position-room metrics."""

from __future__ import annotations

import csv
import importlib.util
import json
import math
import sqlite3
import sys
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant

from custom_components.bermuda.history import (
    HistoryBackend,
    LayoutEntry,
    Marker,
    PositionHistoryRecorder,
    PositionSample,
    RangeObs,
    RoomEntry,
    SqliteHistoryBackend,
    SqliteHistoryStore,
)

T0 = 1_800_000_000.0
EVAL_PATH = Path(__file__).resolve().parent.parent / "scripts" / "trilat_eval.py"
CORNERS = {"sc:00": (0.0, 0.0), "sc:01": (12.0, 0.0), "sc:02": (12.0, 10.0), "sc:03": (0.0, 10.0)}
# A 12 x 10 m floor: the living room (with a scanner) on the left, the dining room (with one)
# top right and a pantry (without one) bottom right.
ROOMS = {
    "living_room": ([(0, 0), (6, 0), (6, 10), (0, 10)], True),
    "dining_room": ([(6, 3), (12, 3), (12, 10), (6, 10)], True),
    "pantry": ([(6, 0), (12, 0), (12, 3), (6, 3)], False),
}


def _rows(path, sql):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


class RoomsBackend(HistoryBackend):
    """Just enough backend to see what the recorder hands over."""

    def __init__(self):
        self.rooms: list[list[RoomEntry]] = []
        self.fail_next = False
        self.raise_next = False
        self._available = False

    @property
    def available(self):
        return self._available

    async def async_start(self):
        self._available = True
        return True

    async def async_record(self, samples):
        return True

    async def async_record_marker(self, marker):
        return True

    async def async_record_rooms(self, entries):
        if self.raise_next:
            self.raise_next = False
            raise RuntimeError("rooms boom")
        if self.fail_next:
            self.fail_next = False
            return False
        self.rooms.append(list(entries))
        return True

    async def async_stop(self):
        self._available = False


# --- recorder and SQLite -------------------------------------------------------------


async def test_recorder_queues_a_snapshot_when_the_rooms_change(hass: HomeAssistant):
    backend = RoomsBackend()
    rec = PositionHistoryRecorder(hass, backend, flush_interval=999.0)
    assert rec.record_rooms({"a": ("ground", [(0, 0), (1, 0), (1, 1)])}) is False, "not started"
    assert await rec.async_start()
    rooms = {"a": ("ground", [(0, 0), (1, 0), (1, 1)], True), "b": ("up", ((0, 0), (2, 0), (2, 2)))}
    assert rec.record_rooms(rooms, ts=T0)
    assert not rec.record_rooms(rooms, ts=T0 + 1), "an unchanged set is not queued again"
    # Any change queues the whole set again, so a reader can tell what is gone.
    changed = {**rooms, "a": ("ground", [(0, 0), (1, 0), (1, 1)], False)}
    assert rec.record_rooms(changed, ts=T0 + 2), "has_scanner changed"
    # Unreadable or non-finite points are left out; "b" deleted.
    assert rec.record_rooms({**changed, "b": ("g", "nonsense"), "c": ("g", [(0, 0), (math.nan, 0), (1, 1)])}, ts=T0 + 3)
    del changed["b"]
    assert not rec.record_rooms(changed, ts=T0 + 4), "the same as the last snapshot"
    # Every room deleted: an empty snapshot marker.
    assert rec.record_rooms({}, ts=T0 + 5)
    await rec.async_flush()
    entries = [e for batch in backend.rooms for e in batch]
    assert [(e.ts, e.area_id, e.has_scanner) for e in entries] == [
        (T0, "a", True),
        (T0, "b", None),
        (T0 + 2, "a", False),
        (T0 + 2, "b", None),
        (T0 + 3, "a", False),
        (T0 + 5, "", None),
    ]
    assert entries[1].points == ((0.0, 0.0), (2.0, 0.0), (2.0, 2.0))
    assert entries[-1].points == ()
    await rec.async_stop()


async def test_recorder_retries_rooms_after_a_failed_write(hass: HomeAssistant):
    backend = RoomsBackend()
    rec = PositionHistoryRecorder(hass, backend, flush_interval=999.0)
    assert await rec.async_start()
    rooms = {"a": ("ground", [(0, 0), (1, 0), (1, 1)])}
    backend.fail_next = True
    rec.record_rooms(rooms, ts=T0)
    await rec.async_flush()
    assert backend.rooms == []
    await rec.async_flush()
    assert [e.area_id for e in backend.rooms[0]] == ["a"], "a transient failure is retried"
    # A write that raises is dropped, but the snapshot is queued again by the next record_rooms().
    rooms2 = {**rooms, "b": ("ground", [(0, 0), (1, 0), (1, 1)])}
    backend.raise_next = True
    rec.record_rooms(rooms2, ts=T0)
    await rec.async_flush()
    assert rec.record_rooms(rooms2, ts=T0 + 1)
    await rec.async_flush()
    assert [e.area_id for e in backend.rooms[-1]] == ["a", "b"]
    await rec.async_stop()


async def test_default_backend_discards_rooms():
    class Minimal(HistoryBackend):
        available = True

        async def async_start(self):
            return True

        async def async_record(self, samples):
            return True

        async def async_record_marker(self, marker):
            return True

        async def async_stop(self):
            return None

    assert await Minimal().async_record_rooms([RoomEntry(T0, "a", None, ((0.0, 0.0),))])


async def test_sqlite_stores_rooms(hass: HomeAssistant, tmp_path):
    path = tmp_path / "hist.sqlite"
    rec = PositionHistoryRecorder(hass, SqliteHistoryBackend(hass, path), flush_interval=999.0)
    assert await rec.async_start()
    rec.record_rooms(
        {"pantry": ("ground", [(6, 0), (12, 0), (12, 3)], False), "hall": (None, [(0, 0), (1, 0), (1, 1)])}
    )
    await rec.async_flush()
    await rec.async_stop()
    rows = _rows(path, "SELECT area_id, floor_id, points, has_scanner FROM room_layout ORDER BY area_id")
    assert rows == [
        ("hall", None, "[[0.0,0.0],[1.0,0.0],[1.0,1.0]]", None),
        ("pantry", "ground", json.dumps([[6.0, 0.0], [12.0, 0.0], [12.0, 3.0]], separators=(",", ":")), 0),
    ]


async def test_room_table_is_added_to_an_existing_file(hass: HomeAssistant, tmp_path):
    """A history file from before room shapes gains the table on open, without a schema version change."""
    path = tmp_path / "hist.sqlite"
    store = SqliteHistoryStore(path)
    store.open()
    store.close()
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE room_layout")
    conn.commit()
    conn.close()
    assert ("room_layout",) not in _rows(path, "SELECT name FROM sqlite_master WHERE type='table'")
    version = _rows(path, "SELECT version FROM schema_version")
    backend = SqliteHistoryBackend(hass, path)
    assert await backend.async_start()
    assert await backend.async_record_rooms([RoomEntry(T0, "a", "g", ((0.0, 0.0), (1.0, 0.0), (1.0, 1.0)), True)])
    assert await backend.async_record_rooms([])
    await backend.async_stop()
    assert _rows(path, "SELECT area_id, has_scanner FROM room_layout") == [("a", 1)]
    assert _rows(path, "SELECT version FROM schema_version") == version


# --- eval script ---------------------------------------------------------------------


@pytest.fixture(scope="module")
def ev():
    """The eval script, imported by file path."""
    name = "trilat_eval_rooms_under_test"
    spec = importlib.util.spec_from_file_location(name, EVAL_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    yield module
    del sys.modules[name]


def _ranges_at(px, py):
    return tuple(RangeObs(a, math.hypot(px - ax, py - ay), 0.5) for a, (ax, ay) in CORNERS.items())


def _sample(ts, x, y, area_id, truth, accuracy=1.5):
    return PositionSample(
        ts=ts,
        device_address="aa:bb:cc:dd:ee:01",
        device_name="Phone",
        floor_id="ground",
        area_id=area_id,
        x=x,
        y=y,
        accuracy=accuracy,
        method="centroid",
        status="ok",
        anchors=4,
        ranges=_ranges_at(*truth),
    )


def _write_db(path, *, with_rooms=True):
    """
    One phone at three marked spots, 10 samples each, with noise-free ranges.

    * sofa, living room (has a scanner): the Area and the position both right;
    * pantry (no scanner): the Area says kitchen (it cannot say pantry), the position is in the pantry;
    * table, dining room (has a scanner): the Area is right, the recorded position is in the pantry.
    """
    store = SqliteHistoryStore(path)
    store.open()
    store.insert_layout([LayoutEntry(T0 - 10, a, a, x, y, "ground") for a, (x, y) in CORNERS.items()])
    if with_rooms:
        store.insert_rooms(
            [RoomEntry(T0 - 10, area, "ground", tuple(map(tuple, pts)), has) for area, (pts, has) in ROOMS.items()]
        )
    samples = []
    for i in range(10):
        samples.append(_sample(T0 + 2 * i, 3.5, 4.0, "living_room", (3.0, 4.0)))
        samples.append(_sample(T0 + 100 + 2 * i, 9.0, 1.5, "kitchen", (9.0, 1.5)))
        samples.append(_sample(T0 + 200 + 2 * i, 9.0, 2.0, "dining_room", (9.0, 7.0), accuracy=1.0))
    store.insert_samples(sorted(samples, key=lambda s: s.ts))
    store.insert_marker(Marker(T0, T0 + 20, "sofa", "ground", 3.0, 4.0, area_id="Living Room"))
    store.insert_marker(Marker(T0 + 100, T0 + 120, "pantry", "ground", 9.0, 1.5, area_id="pantry"))
    store.insert_marker(Marker(T0 + 200, T0 + 220, "table", "ground", 9.0, 7.0, area_id="dining_room"))
    store.close()


@pytest.fixture
def rooms_db(tmp_path):
    path = tmp_path / "hist.sqlite"
    _write_db(path)
    return path


def _load(ev, path):
    conn = ev.connect(path)
    try:
        samples = ev.load_samples(conn, "aa:bb:cc:dd:ee:01")
        intervals = ev.marker_intervals(ev.load_markers(conn), samples[-1].ts)
        rooms = ev.load_rooms(conn, ev.load_rooms_module())
        layout = ev.load_layout(conn)
    finally:
        conn.close()
    return samples, intervals, rooms, layout


def test_eval_loads_recorded_rooms(ev, rooms_db):
    _samples, _intervals, rooms, _layout = _load(ev, rooms_db)
    assert len(rooms) == 3
    assert rooms.has_scanner("Pantry") is False
    assert rooms.has_scanner("living_room") is True
    assert rooms.has_scanner("unknown_room") is None
    assert [r.area_id for r in rooms.rooms_at(T0)["ground"]] == ["dining_room", "living_room", "pantry"]


def test_eval_rooms_at_uses_the_latest_snapshot_so_deleted_rooms_stay_gone(ev):
    """A room deleted in a later session must not come back (and win ties) in the evaluation."""
    rooms_module = ev.load_rooms_module()
    rooms = ev.RoomLayout(rooms_module)
    bedroom = [(0, 0), (4, 0), (4, 4), (0, 4)]
    closet = [(4, 0), (6, 0), (6, 2), (4, 2)]
    # Session 1: bedroom + guest_bathroom. Session 2: guest_bathroom deleted, walk_in_closet drawn over it.
    rooms.add(0.0, "bedroom", "ground", bedroom, has_scanner=True)
    rooms.add(0.0, "guest_bathroom", "ground", closet, has_scanner=False)
    rooms.add(100.0, "bedroom", "ground", bedroom, has_scanner=True)
    rooms.add(100.0, "walk_in_closet", "ground", closet, has_scanner=False)
    # Session 3: every shape deleted.
    rooms.add(300.0, "", None, [], has_scanner=None)

    def ids(ts):
        return sorted(r.area_id for floor in rooms.rooms_at(ts).values() for r in floor)

    assert ids(-5.0) == ["bedroom", "guest_bathroom"], "before the first snapshot: the earliest"
    assert ids(50.0) == ["bedroom", "guest_bathroom"]
    assert ids(200.0) == ["bedroom", "walk_in_closet"]
    assert ids(400.0) == []
    assert len(rooms) == 3

    def s(ts):
        return ev.Sample(ts, "d", None, "ground", None, 5.0, 1.0, 0.5, "centroid", "ok", 4)

    assert ev.position_areas([s(200.0)], rooms, rooms_module) == ["walk_in_closet"]


async def test_eval_reads_snapshots_recorded_across_sessions(ev, hass: HomeAssistant, tmp_path):
    """End to end: two recorder sessions write snapshots; the second deletes a room."""
    path = tmp_path / "hist.sqlite"
    bedroom = [(0, 0), (4, 0), (4, 4), (0, 4)]
    closet = [(4, 0), (6, 0), (6, 2), (4, 2)]
    for ts, layout in (
        (T0, {"bedroom": ("ground", bedroom, True), "guest_bathroom": ("ground", closet, False)}),
        (T0 + 100, {"bedroom": ("ground", bedroom, True), "walk_in_closet": ("ground", closet, False)}),
    ):
        rec = PositionHistoryRecorder(hass, SqliteHistoryBackend(hass, path), flush_interval=999.0)
        assert await rec.async_start()
        assert rec.record_rooms(layout, ts=ts)
        await rec.async_flush()
        await rec.async_stop()
    conn = ev.connect(path)
    try:
        rooms = ev.load_rooms(conn, ev.load_rooms_module())
    finally:
        conn.close()
    assert sorted(r.area_id for r in rooms.rooms_at(T0 + 200)["ground"]) == ["bedroom", "walk_in_closet"]
    assert sorted(r.area_id for r in rooms.rooms_at(T0 + 50)["ground"]) == ["bedroom", "guest_bathroom"]


def test_eval_scores_position_room_against_the_area(ev, rooms_db):
    samples, intervals, rooms, _layout = _load(ev, rooms_db)
    rooms_module = ev.load_rooms_module()
    pos = ev.position_areas(samples, rooms, rooms_module)
    assert len(pos) == len(samples)
    assert set(pos[:10]) == {"living_room"}
    scored = ev.score(samples, intervals, pos_areas=pos, has_scanner=ev.scanner_rooms(rooms, samples))
    stats = {s.group: s for s in ev.summarize(scored)}
    with_scanner = stats["rooms with a scanner"]
    without = stats["rooms without a scanner"]
    assert (with_scanner.samples, with_scanner.room, with_scanner.pos_room) == (20, 1.0, 0.5)
    assert (without.samples, without.room, without.pos_room) == (10, 0.0, 1.0)
    assert stats["marker 2: pantry"].pos_room == 1.0
    assert stats["ALL"].pos_room == pytest.approx(2 / 3)


def test_eval_position_areas_use_the_hysteresis_and_reset_after_gaps(ev):
    rooms_module = ev.load_rooms_module()
    rooms = ev.RoomLayout(rooms_module)
    for area, (pts, has) in ROOMS.items():
        rooms.add(0.0, area, "ground", pts, has_scanner=has)

    def s(ts, x, status="ok"):
        return ev.Sample(ts, "d", None, "ground", None, x, 5.0, 2.0, "centroid", status, 4)

    # Jitter across the living/dining wall stays in the living room.
    seq = [s(0, 5.5), s(2, 6.3), s(4, 5.8), s(6, 6.2), s(8, 5.9)]
    assert ev.position_areas(seq, rooms, rooms_module) == ["living_room"] * 5
    # After a 60 s gap (or a fix Bermuda would not publish) the first fix is taken as it is.
    assert ev.position_areas([s(0, 5.5), s(60, 6.3)], rooms, rooms_module) == ["living_room", "dining_room"]
    assert ev.position_areas([s(0, 5.5), s(2, 6.3, "insufficient_anchors"), s(4, 6.3)], rooms, rooms_module) == [
        "living_room",
        None,
        "dining_room",
    ]


def test_eval_rooms_json_and_fallback_scanner_rooms(ev, tmp_path):
    path = tmp_path / "hist.sqlite"
    _write_db(path, with_rooms=False)
    rooms_file = tmp_path / "rooms.json"
    rooms_file.write_text(
        json.dumps(
            {
                "rooms": {
                    "living_room": {"floor_id": "ground", "points": "0,0; 6,0; 6,10; 0,10"},
                    "dining_room": {"floor_id": "ground", "points": [[6, 3], [12, 3], [12, 10], [6, 10]]},
                    "pantry": {"floor_id": "ground", "points": [[6, 0], [12, 0], [12, 3], [6, 3]]},
                }
            }
        ),
        encoding="utf-8",
    )
    rooms_module = ev.load_rooms_module()
    rooms = ev.load_rooms_json(rooms_file, rooms_module)
    assert len(rooms) == 3
    conn = ev.connect(path)
    try:
        samples = ev.load_samples(conn, "aa:bb:cc:dd:ee:01")
        assert len(ev.load_rooms(conn, rooms_module)) == 0, "nothing recorded"
    finally:
        conn.close()
    # Without has_scanner in the file: rooms Bermuda's Area reported have a scanner, others not.
    lookup = ev.scanner_rooms(rooms, samples)
    assert lookup("living_room") is True
    assert lookup("pantry") is False
    assert lookup(None) is None

    bad = tmp_path / "bad.json"
    for content in ('["a"]', '{"a": {"points": "1,2,3"}}', '{"a": {"points": 5}}'):
        bad.write_text(content, encoding="utf-8")
        with pytest.raises(ValueError, match="bad.json"):
            ev.load_rooms_json(bad, rooms_module)


def test_eval_cli_reports_position_rooms(ev, rooms_db, tmp_path, capsys):
    summary = tmp_path / "summary.csv"
    per_sample = tmp_path / "samples.csv"
    argv = [str(rooms_db), "--settle", "0", "--replay", "--csv", str(summary), "--samples-csv", str(per_sample)]
    assert ev.main(argv) == 0
    out = capsys.readouterr().out
    assert "Room shapes: 3 rooms. Marked rooms without a scanner: pantry" in out
    assert "pos room ok" in out
    assert "rooms without a scanner" in out
    with summary.open(encoding="utf-8") as fh:
        rows = {(r["config"], r["group"]): r for r in csv.DictReader(fh)}
    assert float(rows["recorded", "rooms without a scanner"]["pos_room_ok"]) == 1.0
    assert float(rows["recorded", "rooms without a scanner"]["room_ok"]) == 0.0
    # Replayed (noise-free, LM) fixes land on the marked spots, so their rooms are all right.
    assert float(rows["replay-lsq", "ALL"]["pos_room_ok"]) == 1.0
    assert rows["replay-lsq", "ALL"]["room_ok"] == ""
    with per_sample.open(encoding="utf-8") as fh:
        first = next(csv.DictReader(fh))
    assert first["pos_room_ok"] == "True"
    assert first["scanner_room"] == "True"


def test_eval_cli_without_rooms_shows_no_room_column(ev, tmp_path, capsys):
    path = tmp_path / "hist.sqlite"
    _write_db(path, with_rooms=False)
    assert ev.main([str(path), "--settle", "0"]) == 0
    out = capsys.readouterr().out
    assert "pos room ok" not in out
    assert "Room shapes" not in out
    rooms_file = tmp_path / "rooms.json"
    rooms_file.write_text(
        json.dumps({area: {"floor_id": "ground", "points": pts} for area, (pts, _has) in ROOMS.items()}),
        encoding="utf-8",
    )
    assert ev.main([str(path), "--settle", "0", "--rooms", str(rooms_file)]) == 0
    out = capsys.readouterr().out
    assert "Marked rooms without a scanner: pantry" in out, "found from the rooms the Area never reported"
    assert ev.main([str(path), "--rooms", str(tmp_path / "missing.json")]) == 2
