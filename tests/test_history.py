"""Tests for the position-history recorder, its SQLite backend and the trilat_eval script."""

from __future__ import annotations

import asyncio
import csv
import importlib.util
import logging
import math
import sqlite3
import sys
import threading
from datetime import timedelta
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.bermuda import history
from custom_components.bermuda.history import (
    SCHEMA_VERSION,
    HistoryBackend,
    LayoutEntry,
    Marker,
    PositionHistoryRecorder,
    PositionSample,
    RangeObs,
    SqliteHistoryBackend,
    SqliteHistoryStore,
    default_sqlite_path,
    ranges_from_json,
    ranges_to_json,
)

T0 = 1_800_000_000.0  # a fixed wall-clock epoch for deterministic samples
DAY = 86400.0


def _sample(ts=T0, addr="aa:bb:cc:dd:ee:01", x=1.0, y=2.0, status="ok", **kw):
    fields = {
        "ts": ts,
        "device_address": addr,
        "device_name": "Phone",
        "floor_id": "ground",
        "area_id": "living_room",
        "x": x,
        "y": y,
        "accuracy": 1.5,
        "method": "centroid",
        "status": status,
        "anchors": 3,
        "ranges": (("sc:01", 2.5, 0.5), RangeObs("sc:02", 4.0, 1.0, 0.5, -70.0)),
    }
    fields.update(kw)
    return PositionSample(**fields)


class FakeBackend(HistoryBackend):
    """An in-memory backend with knobs for failures and stalls."""

    def __init__(self):
        self.batches: list[list[PositionSample]] = []
        self.markers: list[Marker] = []
        self.layouts: list[list[LayoutEntry]] = []
        self._available = False
        self.fail_next = 0  # transient failures to report
        self.raise_next = False
        self.gate: asyncio.Event | None = None
        self.stopped = False

    @property
    def available(self):
        return self._available

    async def async_start(self):
        self._available = True
        return True

    async def async_record(self, samples):
        if self.gate is not None:
            await self.gate.wait()
        if self.raise_next:
            self.raise_next = False
            raise RuntimeError("boom")
        if self.fail_next:
            self.fail_next -= 1
            return False
        self.batches.append(list(samples))
        return True

    async def async_record_marker(self, marker):
        self.markers.append(marker)
        return True

    async def async_record_layout(self, entries):
        self.layouts.append(list(entries))
        return True

    async def async_stop(self):
        self.stopped = True
        self._available = False

    @property
    def written(self):
        return [s for b in self.batches for s in b]


async def _recorder(hass, backend=None, **kw):
    backend = backend or FakeBackend()
    kw.setdefault("flush_interval", 999.0)
    rec = PositionHistoryRecorder(hass, backend, **kw)
    assert await rec.async_start()
    return rec, backend


def _rows(path, sql, params=()):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


# ---------------------------------------------------------------------------- data


def test_ranges_json_roundtrip_and_sanitising():
    text = ranges_to_json([("sc:01", 2.34567, 0.123), RangeObs("sc:02", float("nan"), 1.0, 0.5, -71.26)])
    assert "NaN" not in text
    back = ranges_from_json(text)
    assert back[0] == RangeObs("sc:01", 2.346, 0.12, 1.0, None)
    # A range with no distance is dropped on the way back.
    assert len(back) == 1
    assert ranges_from_json(None) == ()
    assert ranges_from_json('[["sc:03", 1.0, null], "junk", ["short"]]') == (RangeObs("sc:03", 1.0, 0.0),)


def test_default_path_is_under_config_bermuda(hass: HomeAssistant):
    path = Path(default_sqlite_path(hass))
    assert path.parent == Path(hass.config.config_dir) / "bermuda"
    assert path.name == "position_history.sqlite"


# ---------------------------------------------------------------------------- recorder


async def test_record_is_rejected_until_started(hass: HomeAssistant):
    rec = PositionHistoryRecorder(hass, FakeBackend())
    assert rec.record(_sample()) is False
    assert rec.buffered == 0
    assert await rec.async_record_marker(Marker(T0, None, "x", None, 1.0, 1.0)) is False
    assert rec.record_layout({"sc:01": (0.0, 0.0, None)}) is False


async def test_record_buffers_without_touching_backend(hass: HomeAssistant):
    rec, backend = await _recorder(hass)
    assert rec.record(_sample())
    assert rec.buffered == 1
    assert backend.batches == []
    await rec.async_stop()


async def test_min_interval_and_deadband(hass: HomeAssistant):
    rec, _ = await _recorder(hass, min_interval=2.0, max_interval=30.0, deadband_m=0.5)
    assert rec.record(_sample(T0, x=0.0, y=0.0))
    assert not rec.record(_sample(T0 + 1.0, x=5.0, y=0.0)), "inside min_interval, even for a big move"
    assert not rec.record(_sample(T0 + 2.5, x=0.1, y=0.2)), "moved less than the deadband"
    assert rec.record(_sample(T0 + 3.0, x=1.0, y=0.0)), "moved past the deadband"
    assert rec.record(_sample(T0 + 5.0, x=1.0, y=0.0, status="collinear")), "status change"
    assert rec.record(_sample(T0 + 7.0, x=1.0, y=0.0, status="collinear", area_id="kitchen")), "area change"
    assert not rec.record(_sample(T0 + 20.0, x=1.1, y=0.0, status="collinear", area_id="kitchen"))
    assert rec.record(_sample(T0 + 37.0, x=1.1, y=0.0, status="collinear", area_id="kitchen")), "max_interval"
    # Another device has its own limiter.
    assert rec.record(_sample(T0 + 37.5, addr="other", x=1.0, y=0.0))
    # No fix -> no fix with the same status is not a change; gaining a fix is.
    dev = "nofix"
    assert rec.record(_sample(T0, addr=dev, x=None, y=None, status="insufficient_anchors"))
    assert not rec.record(_sample(T0 + 5, addr=dev, x=None, y=None, status="insufficient_anchors"))
    assert rec.record(_sample(T0 + 10, addr=dev, x=1.0, y=1.0, status="insufficient_anchors"))
    # A wall-clock step backwards restarts the limiter.
    assert rec.record(_sample(T0 - 100, addr=dev, x=1.0, y=1.0, status="insufficient_anchors"))
    assert rec.buffered == 9
    await rec.async_stop()


async def test_full_batch_triggers_flush_in_batches(hass: HomeAssistant):
    rec, backend = await _recorder(hass, batch_size=3)
    for i in range(7):
        assert rec.record(_sample(addr=f"dev{i}"))
    await hass.async_block_till_done()
    assert [len(b) for b in backend.batches] == [3, 3, 1]
    assert rec.buffered == 0
    assert rec.written == 7
    await rec.async_stop()


async def test_periodic_flush(hass: HomeAssistant):
    rec, backend = await _recorder(hass, flush_interval=5.0)
    rec.record(_sample())
    await hass.async_block_till_done()
    assert backend.batches == []
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
    await hass.async_block_till_done()
    assert len(backend.written) == 1
    await rec.async_stop()


async def test_transient_failure_keeps_samples_for_retry(hass: HomeAssistant):
    rec, backend = await _recorder(hass, batch_size=2)
    for i in range(3):
        rec.record(_sample(addr=f"dev{i}"))
    await hass.async_block_till_done()  # early flush for the full batch
    backend.batches.clear()
    backend.fail_next = 1
    rec.record(_sample(addr="dev9"))
    assert await rec.async_flush() == 0
    assert rec.buffered == 1
    assert await rec.async_flush() == 1
    assert backend.written[0].device_address == "dev9"
    await rec.async_stop()


async def test_backend_exception_loses_only_that_batch(hass: HomeAssistant, caplog):
    rec, backend = await _recorder(hass)
    backend.raise_next = True
    rec.record(_sample(addr="a"))
    with caplog.at_level(logging.ERROR):
        assert await rec.async_flush() == 0
    assert "backend FakeBackend failed" in caplog.text
    rec.record(_sample(addr="b"))
    assert await rec.async_flush() == 1
    await rec.async_stop()


async def test_stalled_backend_drops_oldest_with_warning(hass: HomeAssistant, caplog):
    backend = FakeBackend()
    backend.gate = asyncio.Event()
    rec, _ = await _recorder(hass, backend, batch_size=2, max_buffer=4)
    rec.record(_sample(addr="s0"))
    rec.record(_sample(addr="s1"))  # full batch: a flush starts and stalls in the backend
    await asyncio.sleep(0)
    assert rec.buffered == 0
    with caplog.at_level(logging.WARNING):
        for i in range(2, 8):
            assert rec.record(_sample(addr=f"s{i}"))
    assert rec.buffered == 4
    assert rec.dropped == 2
    assert "not keeping up" in caplog.text
    backend.gate.set()
    await rec.async_stop()
    assert [s.device_address for s in backend.written] == ["s0", "s1", "s4", "s5", "s6", "s7"]
    assert rec.stats == {"running": False, "buffered": 0, "written": 6, "dropped": 2}


async def test_markers_and_layout_go_through(hass: HomeAssistant):
    rec, backend = await _recorder(hass)
    marker = Marker(T0, T0 + 60, "sofa", "ground", 3.0, 4.0, note="left cushion", area_id="living_room")
    assert await rec.async_record_marker(marker)
    assert backend.markers == [marker]
    anchors = {"sc:01": (0.0, 0.0, "ground", "Hall"), "sc:02": (5.0, 0.0, "ground")}
    assert rec.record_layout(anchors, ts=T0)
    assert not rec.record_layout(anchors, ts=T0 + 1), "unchanged layout is not queued again"
    assert rec.record_layout({"sc:02": (6.0, 0.0, "ground"), "sc:03": (math.nan, 0.0, None)}, ts=T0 + 2)
    await rec.async_flush()
    assert [[e.scanner_address for e in batch] for batch in backend.layouts] == [["sc:01", "sc:02", "sc:02"]]
    assert backend.layouts[0][0] == LayoutEntry(T0, "sc:01", "Hall", 0.0, 0.0, "ground")
    await rec.async_stop()


async def test_stop_flushes_and_stops_backend(hass: HomeAssistant):
    rec, backend = await _recorder(hass)
    for i in range(5):
        rec.record(_sample(addr=f"dev{i}"))
    await rec.async_stop()
    assert len(backend.written) == 5
    assert backend.stopped
    assert not rec.running
    assert rec.record(_sample(addr="late")) is False


async def test_start_fails_cleanly_when_backend_unusable(hass: HomeAssistant):
    class Broken(FakeBackend):
        async def async_start(self):
            return False

    rec = PositionHistoryRecorder(hass, Broken())
    assert await rec.async_start() is False
    assert rec.record(_sample()) is False


# ---------------------------------------------------------------------------- sqlite backend


@pytest.fixture
def executor_threads(monkeypatch):
    """Record which thread each blocking SqliteHistoryStore call runs on."""
    seen: list[tuple[str, int]] = []
    for name in ("open", "insert_samples", "insert_marker", "insert_layout", "purge", "close"):
        orig = getattr(SqliteHistoryStore, name)

        def wrapper(self, *args, _orig=orig, _name=name, **kwargs):
            seen.append((_name, threading.get_ident()))
            return _orig(self, *args, **kwargs)

        monkeypatch.setattr(SqliteHistoryStore, name, wrapper)
    return seen


async def test_sqlite_schema_creation(hass: HomeAssistant, tmp_path, executor_threads):
    path = tmp_path / "nested" / "dir" / "hist.sqlite"
    backend = SqliteHistoryBackend(hass, path)
    assert await backend.async_start()
    assert backend.available
    assert path.is_file(), "the folder and file are created"
    tables = {r[0] for r in _rows(path, "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"schema_version", "samples", "markers", "scanner_layout"} <= tables
    indexes = {r[0] for r in _rows(path, "SELECT name FROM sqlite_master WHERE type='index'")}
    assert "idx_samples_device_ts" in indexes
    assert _rows(path, "SELECT version FROM schema_version") == [(SCHEMA_VERSION,)]
    assert _rows(path, "PRAGMA journal_mode") == [("wal",)]
    await backend.async_stop()
    # Re-opening an existing, current database is a no-op.
    backend2 = SqliteHistoryBackend(hass, path)
    assert await backend2.async_start()
    await backend2.async_stop()
    assert _rows(path, "SELECT version FROM schema_version") == [(SCHEMA_VERSION,)]
    loop_thread = threading.get_ident()
    assert executor_threads, "the store was used"
    assert all(tid != loop_thread for _, tid in executor_threads), "sqlite work must run in the executor"


async def test_sqlite_newer_schema_disables(hass: HomeAssistant, tmp_path, caplog):
    path = tmp_path / "hist.sqlite"
    backend = SqliteHistoryBackend(hass, path)
    assert await backend.async_start()
    await backend.async_stop()
    conn = sqlite3.connect(path)
    conn.execute("UPDATE schema_version SET version = ?", (SCHEMA_VERSION + 1,))
    conn.commit()
    conn.close()
    backend = SqliteHistoryBackend(hass, path)
    with caplog.at_level(logging.ERROR):
        assert await backend.async_start() is False
    assert not backend.available
    assert "newer than supported" in caplog.text


async def test_sqlite_unversioned_tables_disable(hass: HomeAssistant, tmp_path):
    path = tmp_path / "hist.sqlite"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE samples (id INTEGER)")
    conn.commit()
    conn.close()
    backend = SqliteHistoryBackend(hass, path)
    assert await backend.async_start() is False


async def test_sqlite_migration_path(hass: HomeAssistant, tmp_path, monkeypatch):
    """An older schema is upgraded in place; a gap in the upgrade chain disables history."""
    path = tmp_path / "hist.sqlite"
    backend = SqliteHistoryBackend(hass, path)
    assert await backend.async_start()
    await backend.async_stop()
    conn = sqlite3.connect(path)
    conn.execute("UPDATE schema_version SET version = ?", (SCHEMA_VERSION - 1,))
    conn.commit()
    conn.close()
    assert await SqliteHistoryBackend(hass, path).async_start() is False, "no upgrade path registered"
    monkeypatch.setitem(history._MIGRATIONS, SCHEMA_VERSION - 1, ("CREATE TABLE extra (id INTEGER)",))
    backend = SqliteHistoryBackend(hass, path)
    assert await backend.async_start()
    await backend.async_stop()
    assert _rows(path, "SELECT version FROM schema_version") == [(SCHEMA_VERSION,)]
    assert _rows(path, "SELECT name FROM sqlite_master WHERE name='extra'") == [("extra",)]


async def test_sqlite_corrupt_file_disables_without_crashing(hass: HomeAssistant, tmp_path, caplog):
    path = tmp_path / "hist.sqlite"
    path.write_bytes(b"this is definitely not a sqlite database" * 100)
    backend = SqliteHistoryBackend(hass, path)
    rec = PositionHistoryRecorder(hass, backend)
    with caplog.at_level(logging.ERROR):
        assert await rec.async_start() is False
    assert "Position history disabled" in caplog.text
    assert rec.record(_sample()) is False
    await rec.async_stop()  # safe even though it never started


async def test_sqlite_error_mid_run_disables_and_drops(hass: HomeAssistant, tmp_path, monkeypatch):
    backend = SqliteHistoryBackend(hass, tmp_path / "hist.sqlite")
    rec, _ = await _recorder(hass, backend)
    rec.record(_sample(addr="a"))
    rec.record(_sample(addr="b"))

    def broken(self, *args):
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(SqliteHistoryStore, "insert_samples", broken)
    assert await rec.async_flush() == 0
    assert not backend.available
    assert rec.buffered == 0
    assert rec.dropped == 2
    assert rec.record(_sample(addr="c")) is False
    await rec.async_stop()


async def test_sqlite_locked_database_retries(hass: HomeAssistant, tmp_path):
    path = tmp_path / "hist.sqlite"
    backend = SqliteHistoryBackend(hass, path, busy_timeout=0.05)
    rec, _ = await _recorder(hass, backend)
    rec.record(_sample())
    blocker = sqlite3.connect(path, isolation_level=None)
    blocker.execute("BEGIN EXCLUSIVE")
    try:
        assert await rec.async_flush() == 0
        assert backend.available, "a locked database is transient"
        assert rec.buffered == 1
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()
    assert await rec.async_flush() == 1
    await rec.async_stop()
    assert _rows(path, "SELECT COUNT(*) FROM samples") == [(1,)]


async def test_sqlite_samples_markers_layout_roundtrip(hass: HomeAssistant, tmp_path):
    path = tmp_path / "hist.sqlite"
    rec, backend = await _recorder(hass, SqliteHistoryBackend(hass, path))
    rec.record(_sample(T0, x=1.25, y=float("nan")))
    rec.record(_sample(T0 + 1, addr="bb", x=None, y=None, status="insufficient_anchors", anchors=1, ranges=()))
    rec.record_layout({"sc:01": (0.0, 0.5, "ground", "Hall")}, ts=T0)
    assert await rec.async_record_marker(Marker(T0, None, "sofa", "ground", 3.0, 4.0, "n", "aa", "living_room"))
    await rec.async_stop()
    rows = _rows(path, "SELECT ts, device_address, x, y, status, anchors, ranges FROM samples ORDER BY ts")
    assert rows[0][:6] == (T0, "aa:bb:cc:dd:ee:01", 1.25, None, "ok", 3)
    assert ranges_from_json(rows[0][6]) == (RangeObs("sc:01", 2.5, 0.5), RangeObs("sc:02", 4.0, 1.0, 0.5, -70.0))
    assert rows[1][2:6] == (None, None, "insufficient_anchors", 1)
    assert rows[1][6] == "[]"
    assert _rows(
        path, "SELECT ts_start, ts_end, label, floor_id, x, y, note, device_address, area_id FROM markers"
    ) == [(T0, None, "sofa", "ground", 3.0, 4.0, "n", "aa", "living_room")]
    assert _rows(path, "SELECT ts, scanner_address, name, x, y, floor_id FROM scanner_layout") == [
        (T0, "sc:01", "Hall", 0.0, 0.5, "ground")
    ]


async def test_sqlite_retention(hass: HomeAssistant, tmp_path):
    path = tmp_path / "hist.sqlite"
    now = [T0]
    backend = SqliteHistoryBackend(hass, path, retention_days=14, purge_interval=3600, clock=lambda: now[0])
    assert await backend.async_start()  # purges (nothing) at start
    old = [_sample(T0 - 20 * DAY, addr="old"), _sample(T0 - 15 * DAY, addr="old")]
    new = [_sample(T0 - 13 * DAY, addr="new"), _sample(T0, addr="new")]
    assert await backend.async_record(old + new)
    assert _rows(path, "SELECT COUNT(*) FROM samples") == [(4,)], "purge is not due yet"
    now[0] += 3601
    assert await backend.async_record([_sample(now[0], addr="new")])
    assert _rows(path, "SELECT device_address, COUNT(*) FROM samples GROUP BY device_address") == [("new", 3)]
    await backend.async_stop()
    # Retention 0 keeps everything.
    keep = SqliteHistoryBackend(hass, path, retention_days=0, clock=lambda: T0 + 365 * DAY)
    assert await keep.async_start()
    assert await keep.async_record([_sample(T0 - 400 * DAY, addr="ancient")])
    await keep.async_stop()
    assert _rows(path, "SELECT COUNT(*) FROM samples") == [(4,)]


async def test_sqlite_stop_is_idempotent_and_refuses_writes(hass: HomeAssistant, tmp_path):
    backend = SqliteHistoryBackend(hass, tmp_path / "hist.sqlite")
    assert await backend.async_start()
    assert await backend.async_start(), "starting twice is harmless"
    await backend.async_stop()
    await backend.async_stop()
    assert await backend.async_record([_sample()]) is False
    assert await backend.async_record_marker(Marker(T0, None, "x", None, None, None)) is False
    assert await backend.async_record([]) is False
    assert await backend.async_record_layout([]) is False


async def test_sqlite_stop_with_locked_database_warns(hass: HomeAssistant, tmp_path, caplog):
    path = tmp_path / "hist.sqlite"
    backend = SqliteHistoryBackend(hass, path, busy_timeout=0.05)
    rec, _ = await _recorder(hass, backend)
    assert await rec.async_start(), "starting twice is harmless"
    assert backend.path == path
    rec.record(_sample())
    blocker = sqlite3.connect(path, isolation_level=None)
    blocker.execute("BEGIN EXCLUSIVE")
    try:
        with caplog.at_level(logging.WARNING):
            await rec.async_stop()
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()
    assert "1 samples could not be written before shutdown" in caplog.text
    assert rec.dropped == 1


async def test_sqlite_unusable_path_disables(hass: HomeAssistant, tmp_path):
    blocker = tmp_path / "a_file"
    blocker.write_text("x", encoding="utf-8")
    backend = SqliteHistoryBackend(hass, blocker / "sub" / "hist.sqlite")
    assert await backend.async_start() is False
    assert not backend.available


def test_store_rolls_back_failed_writes(tmp_path):
    store = SqliteHistoryStore(tmp_path / "hist.sqlite")
    with pytest.raises(sqlite3.ProgrammingError):
        store.insert_marker(Marker(T0, None, "x", None, None, None))
    store.open()
    store.open()  # idempotent
    store.insert_marker(Marker(T0, None, "ok", None, None, None))
    with pytest.raises(sqlite3.IntegrityError):
        store.insert_marker(Marker(T0, None, None, None, None, None))  # label is NOT NULL
    # The failed transaction was rolled back and the connection is still usable.
    store.insert_marker(Marker(T0 + 1, None, "ok2", None, "junk", None))
    assert store.purge(T0) == 0
    store.close()
    assert _rows(tmp_path / "hist.sqlite", "SELECT label, x FROM markers ORDER BY ts_start") == [
        ("ok", None),
        ("ok2", None),
    ]


async def test_backend_default_layout_is_a_no_op(hass: HomeAssistant):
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

    assert await Minimal().async_record_layout([LayoutEntry(T0, "a", None, 0.0, 0.0, None)])


# ---------------------------------------------------------------------------- eval script


EVAL_PATH = Path(__file__).resolve().parent.parent / "scripts" / "trilat_eval.py"
CORNERS = {"sc:00": (0.0, 0.0), "sc:01": (12.0, 0.0), "sc:02": (12.0, 10.0), "sc:03": (0.0, 10.0)}


@pytest.fixture(scope="module")
def ev():
    """The eval script, imported by file path."""
    name = "trilat_eval_under_test"
    spec = importlib.util.spec_from_file_location(name, EVAL_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    yield module
    del sys.modules[name]


def _ranges_at(px, py):
    return tuple(RangeObs(a, math.hypot(px - ax, py - ay), 0.5) for a, (ax, ay) in CORNERS.items())


@pytest.fixture
def synth_db(tmp_path):
    """
    A small history file: one phone at two marked spots, noise-free ranges.

    At "sofa" (3, 4) the recorded fix is 1 m off with a 1.5 m radius (inside)
    and the right area; at "table" (9, 7) it is 2 m off (outside) in the wrong
    area. Between them the phone walked (a break marker), and a second device
    and a marker bound to it must not leak into the phone's results.
    """
    path = tmp_path / "hist.sqlite"
    store = SqliteHistoryStore(path)
    store.open()
    store.insert_layout([LayoutEntry(T0 - 10, a, a, x, y, "ground") for a, (x, y) in CORNERS.items()])
    samples = []
    for i in range(10):  # sofa: T0 .. T0+18
        ts = T0 + 2 * i
        samples.append(_sample(ts, x=4.0, y=4.0, area_id="living_room", ranges=_ranges_at(3.0, 4.0)))
    for i in range(10):  # table: T0+100 .. T0+118
        ts = T0 + 100 + 2 * i
        samples.append(_sample(ts, x=9.0, y=9.0, area_id="kitchen", method="lsq", ranges=_ranges_at(9.0, 7.0)))
    samples.append(_sample(T0 + 50, x=6.0, y=6.0, ranges=()))  # walking, between markers
    samples.append(_sample(T0 + 5, addr="11:22", device_name="Watch"))
    store.insert_samples(samples)
    store.insert_marker(Marker(T0, None, "sofa", "ground", 3.0, 4.0, area_id="Living Room"))
    store.insert_marker(Marker(T0 + 30, None, "walking", None, None, None))
    store.insert_marker(Marker(T0 + 100, T0 + 120, "table", "ground", 9.0, 7.0, area_id="dining_room"))
    store.insert_marker(Marker(T0 + 100, T0 + 120, "watch only", "ground", 0.0, 0.0, device_address="11:22"))
    store.close()
    return path


def test_eval_helpers(ev):
    assert ev.percentile([], 50) is None
    assert ev.percentile([3.0], 90) == 3.0
    assert ev.percentile([1.0, 2.0, 3.0, 4.0], 50) == 2.5
    assert ev.percentile(range(11), 90) == pytest.approx(9.0)
    assert ev.norm_area(" Living  Room ") == "living_room"
    assert ev.norm_area("living_room") == "living_room"
    assert ev.norm_area(None) is None


def test_eval_marker_intervals(ev):
    t = ev.Truth
    markers = [
        t(1, 100.0, None, "a", x=1.0, y=1.0),
        t(2, 160.0, None, "walk"),  # break: ends "a", no interval
        t(3, 200.0, 230.0, "b", x=2.0, y=2.0),
        t(4, 300.0, None, "room only", area_id="kitchen"),
    ]
    ivs = ev.marker_intervals(markers, end_ts=400.0)
    assert [(iv.truth.label, iv.start, iv.end) for iv in ivs] == [
        ("a", 100.0, 160.0),
        ("b", 200.0, 230.0),
        ("room only", 300.0, 400.0),
    ]


def test_eval_device_resolution(ev, synth_db):
    conn = ev.connect(synth_db)
    try:
        assert ev.resolve_device(conn, "aa:bb:cc:dd:ee:01") == "aa:bb:cc:dd:ee:01"
        assert ev.resolve_device(conn, "phone") == "aa:bb:cc:dd:ee:01"
        assert ev.resolve_device(conn, "watch") == "11:22"
        with pytest.raises(ValueError, match="several devices"):
            ev.resolve_device(conn, None)
        with pytest.raises(ValueError, match="no recorded device"):
            ev.resolve_device(conn, "toaster")
        markers = ev.load_markers(conn, "aa:bb:cc:dd:ee:01")
        assert "watch only" not in [m.label for m in markers]
    finally:
        conn.close()


def test_eval_scores_recorded_fixes(ev, synth_db):
    conn = ev.connect(synth_db)
    try:
        samples = ev.load_samples(conn, "aa:bb:cc:dd:ee:01")
        intervals = ev.marker_intervals(ev.load_markers(conn, "aa:bb:cc:dd:ee:01"), samples[-1].ts)
    finally:
        conn.close()
    assert len(samples) == 21
    assert samples[0].ranges[0][:3] == ("sc:00", 5.0, 0.5)
    scored = ev.score(samples, intervals, settle=0.0)
    assert len(scored) == 20, "the walking sample falls in no marker"
    stats = {s.group: s for s in ev.summarize(scored)}
    sofa = stats["marker 1: sofa"]
    assert (sofa.samples, sofa.fixes, sofa.median, sofa.p90) == (10, 10, 1.0, 1.0)
    assert sofa.inside == 1.0
    assert sofa.room == 1.0, "'Living Room' matches area id living_room"
    assert sofa.floor == 1.0
    table = stats["marker 3: table"]
    assert (table.median, table.inside, table.room) == (2.0, 0.0, 0.0)
    assert stats["method: centroid"].median == 1.0
    assert stats["method: lsq"].median == 2.0
    overall = stats["ALL"]
    assert overall.samples == 20
    assert overall.median == pytest.approx(1.5)
    assert overall.inside == 0.5
    # Settling skips the start of each marker.
    assert len(ev.score(samples, intervals, settle=10.0)) == 10


def test_eval_replay_compares_centroid_and_lsq(ev, synth_db):
    conn = ev.connect(synth_db)
    try:
        samples = ev.load_samples(conn, "aa:bb:cc:dd:ee:01")
        layout = ev.load_layout(conn)
        intervals = ev.marker_intervals(ev.load_markers(conn, "aa:bb:cc:dd:ee:01"), samples[-1].ts)
    finally:
        conn.close()
    trilat = ev.load_trilateration()
    assert ev.load_trilateration() is trilat
    cent = ev.replay(samples, layout, trilat, use_lsq=False)
    lsq = ev.replay(samples, layout, trilat, use_lsq=True)
    assert {s.method for s in cent if s.ranges} == {"centroid"}
    assert all(0 <= s.x <= 12 and 0 <= s.y <= 10 for s in cent if s.ranges), "the centroid stays inside the hull"
    assert {s.method for s in lsq if s.ranges} == {"lsq"}
    cent_all = ev.aggregate(ev.score(cent, intervals, config="c"), "ALL", "c")
    lsq_all = ev.aggregate(ev.score(lsq, intervals, config="l"), "ALL", "l")
    assert lsq_all.median < 0.1, "noise-free ranges are recovered almost exactly by LM"
    assert lsq_all.median < cent_all.median
    # The walking sample has no ranges: no fix, no crash.
    walking = next(s for s in lsq if s.ts == T0 + 50)
    assert walking.x is None
    assert walking.status == "insufficient_anchors"
    # Scanners on another floor are gated out; without the gate they count again.
    upstairs = ev.Layout()
    for a, (x, y) in CORNERS.items():
        upstairs.add(a, 0.0, x, y, "upstairs")
    gated = ev.replay(samples[:1], upstairs, trilat, use_lsq=False)
    assert gated[0].status == "insufficient_anchors"
    ungated = ev.replay(samples[:1], upstairs, trilat, use_lsq=False, floor_gate=False, smooth=True, min_anchors=3)
    assert ungated[0].status == "ok"


def test_eval_layout_json_and_history(ev, tmp_path):
    f = tmp_path / "layout.json"
    f.write_text('{"scanners": {"SC:01": {"x": 1, "y": 2, "floor_id": "g"}}}', encoding="utf-8")
    layout = ev.load_layout_json(f)
    assert layout.position("sc:01", 0.0) == (1.0, 2.0, "g")
    assert layout.position("sc:99", 0.0) is None
    moved = ev.Layout()
    moved.add("a", 100.0, 1.0, 1.0, None)
    moved.add("a", 200.0, 5.0, 5.0, None)
    assert moved.position("a", 50.0) == (1.0, 1.0, None), "before the first entry: the earliest"
    assert moved.position("a", 150.0) == (1.0, 1.0, None)
    assert moved.position("a", 250.0) == (5.0, 5.0, None)


def test_eval_cli(ev, synth_db, tmp_path, capsys):
    summary = tmp_path / "summary.csv"
    per_sample = tmp_path / "samples.csv"
    argv = [str(synth_db), "--device", "phone", "--settle", "0", "--replay"]
    assert ev.main([*argv, "--csv", str(summary), "--samples-csv", str(per_sample)]) == 0
    out = capsys.readouterr().out
    assert "replay-lsq" in out
    assert "marker 1: sofa" in out
    with summary.open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert {r["config"] for r in rows} == {"recorded", "replay-centroid", "replay-lsq"}
    recorded_all = next(r for r in rows if r["config"] == "recorded" and r["group"] == "ALL")
    assert float(recorded_all["median_m"]) == pytest.approx(1.5)
    with per_sample.open(encoding="utf-8") as fh:
        assert len(list(csv.DictReader(fh))) == 60
    assert ev.main([*argv[:3], "--quiet-markers"]) == 0
    assert "marker 1" not in capsys.readouterr().out
    assert ev.main([str(synth_db), "--list"]) == 0
    assert "watch only" in capsys.readouterr().out
    assert ev.main([str(synth_db)]) == 2, "several devices and no --device"
    assert ev.main([str(tmp_path / "missing.sqlite")]) == 2
    assert ev.main([*argv, "--trilat", str(tmp_path / "nope.py")]) == 2, "a missing solver file is an error"
    assert "error:" in capsys.readouterr().err


def test_eval_cli_without_markers_or_layout(ev, tmp_path, capsys):
    path = tmp_path / "hist.sqlite"
    store = SqliteHistoryStore(path)
    store.open()
    store.insert_samples([_sample()])
    store.close()
    assert ev.main([str(path)]) == 1
    assert "No markers" in capsys.readouterr().out
    store.open()
    store.insert_marker(Marker(T0 - 1, T0 + 1, "spot", None, 1.0, 2.0))
    store.close()
    assert ev.main([str(path), "--settle", "0"]) == 0
    assert ev.main([str(path), "--settle", "0", "--replay"]) == 1
    assert "needs scanner positions" in capsys.readouterr().out
