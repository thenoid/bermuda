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
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.bermuda import history, history_wiring, positioning
from custom_components.bermuda.const import CONF_ATTENUATION, CONF_MAX_VELOCITY
from custom_components.bermuda.history import (
    MARKER_FAILED,
    MARKER_QUEUED,
    MARKER_SAVED,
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

from . import test_positioning as tp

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
        self.cancel_next = False  # the backend's own await gets cancelled
        self.layout_raise_next = False
        self.gate: asyncio.Event | None = None
        self.marker_gate: asyncio.Event | None = None
        self.marker_fail_next = 0  # transient marker failures to report
        self.marker_calls = 0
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
        if self.cancel_next:
            self.cancel_next = False
            raise asyncio.CancelledError
        if self.fail_next:
            self.fail_next -= 1
            return False
        self.batches.append(list(samples))
        return True

    async def async_record_marker(self, marker):
        self.marker_calls += 1
        if self.marker_gate is not None:
            await self.marker_gate.wait()
        if self.marker_fail_next:
            self.marker_fail_next -= 1
            return False
        self.markers.append(marker)
        return True

    async def async_record_layout(self, entries):
        if self.layout_raise_next:
            self.layout_raise_next = False
            raise RuntimeError("layout boom")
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
    # Trailing nulls are trimmed; the optional hist_distance survives a round trip.
    assert ranges_to_json([("sc:01", 1.0, 0.5)]) == '[["sc:01",1.0,0.5,1.0]]'
    with_hist = RangeObs("sc:01", 1.0, 0.5, 1.0, None, 2.25)
    assert ranges_from_json(ranges_to_json([with_hist])) == (with_hist,)


def test_default_path_is_under_config_bermuda(hass: HomeAssistant):
    path = Path(default_sqlite_path(hass))
    assert path.parent == Path(hass.config.config_dir) / "bermuda"
    assert path.name == "position_history.sqlite"


# ---------------------------------------------------------------------------- recorder


async def test_record_is_rejected_until_started(hass: HomeAssistant):
    rec = PositionHistoryRecorder(hass, FakeBackend())
    assert rec.record(_sample()) is False
    assert rec.buffered == 0
    assert await rec.async_record_marker(Marker(T0, None, "x", None, 1.0, 1.0)) == MARKER_FAILED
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
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [len(b) for b in backend.batches] == [3, 3, 1]
    assert rec.buffered == 0
    assert rec.written == 7
    await rec.async_stop()


async def test_periodic_flush(hass: HomeAssistant):
    rec, backend = await _recorder(hass, flush_interval=5.0)
    rec.record(_sample())
    await hass.async_block_till_done(wait_background_tasks=True)
    assert backend.batches == []
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(backend.written) == 1
    await rec.async_stop()


async def test_transient_failure_keeps_samples_for_retry(hass: HomeAssistant):
    rec, backend = await _recorder(hass, batch_size=2)
    for i in range(3):
        rec.record(_sample(addr=f"dev{i}"))
    await hass.async_block_till_done(wait_background_tasks=True)  # early flush for the full batch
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
    assert rec.stats == {
        "running": False,
        "buffered": 0,
        "written": 6,
        "dropped": 2,
        "markers_written": 0,
        "markers_pending": 0,
        "markers_dropped": 0,
    }


async def test_markers_and_layout_go_through(hass: HomeAssistant):
    rec, backend = await _recorder(hass)
    marker = Marker(T0, T0 + 60, "sofa", "ground", 3.0, 4.0, note="left cushion", area_id="living_room")
    assert await rec.async_record_marker(marker) == MARKER_SAVED
    assert backend.markers == [marker]
    anchors = {"sc:01": (0.0, 0.0, "ground", "Hall"), "sc:02": (5.0, 0.0, "ground")}
    assert rec.record_layout(anchors, ts=T0)
    assert not rec.record_layout(anchors, ts=T0 + 1), "unchanged layout is not queued again"
    # A whole snapshot each time: sc:01 is gone, sc:02 moved, sc:03 has no usable position.
    assert rec.record_layout({"sc:02": (6.0, 0.0, "ground"), "sc:03": (math.nan, 0.0, None)}, ts=T0 + 2)
    assert not rec.record_layout({"sc:02": (6, 0, "ground")}, ts=T0 + 3), "the same as the last snapshot"
    assert rec.record_layout({}, ts=T0 + 4), "no scanners placed any more"
    assert not rec.record_layout({}, ts=T0 + 5)
    await rec.async_flush()
    assert [[(e.ts, e.scanner_address) for e in batch] for batch in backend.layouts] == [
        [(T0, "sc:01"), (T0, "sc:02"), (T0 + 2, "sc:02"), (T0 + 4, "")]
    ]
    assert backend.layouts[0][0] == LayoutEntry(T0, "sc:01", "Hall", 0.0, 0.0, "ground")
    await rec.async_stop()


async def test_marker_does_not_wait_for_a_stalled_flush(hass: HomeAssistant):
    """A flush stuck in the backend (eg InfluxDB retrying) must not hold up record_marker."""
    backend = FakeBackend()
    backend.gate = asyncio.Event()
    rec, _ = await _recorder(hass, backend, batch_size=1)
    rec.record(_sample())  # a full batch: the flush starts and stalls
    for _ in range(3):
        await asyncio.sleep(0)
    assert rec._flush_lock.locked()
    marker = Marker(T0, None, "sofa", None, 1.0, 2.0)
    assert await asyncio.wait_for(rec.async_record_marker(marker), 1) == MARKER_SAVED
    assert backend.markers == [marker]
    backend.gate.set()
    await rec.async_stop()


async def test_failed_marker_is_queued_and_written_with_the_next_flush(hass: HomeAssistant, caplog):
    backend = FakeBackend()
    rec, _ = await _recorder(hass, backend, max_pending_markers=2)
    backend.marker_fail_next = 4  # the history backend is down for a while
    first, second, third = (Marker(T0 + i, None, f"m{i}", None, 1.0, 1.0) for i in range(3))
    assert await rec.async_record_marker(first) == MARKER_QUEUED
    assert await rec.async_record_marker(second) == MARKER_QUEUED
    with caplog.at_level(logging.WARNING):
        assert await rec.async_record_marker(third) == MARKER_FAILED, "the queue is bounded"
    assert "cannot be queued" in caplog.text
    assert rec.pending_markers == 2
    await rec.async_flush()  # still down: the queue is kept, in order
    assert rec.pending_markers == 2
    assert backend.markers == []
    rec.record(_sample())
    await rec.async_flush()  # back up: queued markers go first, then the samples
    assert backend.markers == [first, second]
    assert len(backend.written) == 1
    assert rec.stats["markers_written"] == 2
    assert rec.stats["markers_pending"] == 0
    assert rec.stats["markers_dropped"] == 1
    await rec.async_stop()


async def test_slow_marker_write_answers_queued_in_time(hass: HomeAssistant):
    """A backend that does not answer within marker_timeout: the caller hears "queued" at once."""
    backend = FakeBackend()
    backend.marker_gate = asyncio.Event()
    rec, _ = await _recorder(hass, backend, marker_timeout=0.05)
    slow = Marker(T0, None, "slow", None, 1.0, 1.0)
    assert await asyncio.wait_for(rec.async_record_marker(slow), 1) == MARKER_QUEUED
    assert rec.pending_markers == 0, "still being written: not queued twice"
    # The write finishes but fails: now the marker waits for the next flush.
    backend.marker_fail_next = 1
    backend.marker_gate.set()
    await hass.async_block_till_done()
    assert rec.pending_markers == 1
    await rec.async_flush()
    assert backend.markers == [slow]

    # A slow write that ends up succeeding is not queued at all.
    backend.marker_gate = asyncio.Event()
    late = Marker(T0 + 1, None, "late", None, 1.0, 1.0)
    assert await rec.async_record_marker(late) == MARKER_QUEUED
    backend.marker_gate.set()
    await hass.async_block_till_done()
    assert rec.pending_markers == 0
    assert backend.markers == [slow, late]
    await rec.async_stop()


async def test_markers_still_queued_at_stop_are_dropped_with_a_warning(hass: HomeAssistant, caplog):
    backend = FakeBackend()
    rec, _ = await _recorder(hass, backend)
    backend.marker_fail_next = 10
    assert await rec.async_record_marker(Marker(T0, None, "kitchen", None, 1.0, 1.0)) == MARKER_QUEUED
    with caplog.at_level(logging.WARNING):
        await rec.async_stop()
    assert "1 markers could not be written before shutdown: 'kitchen'" in caplog.text
    assert rec.stats["markers_dropped"] == 1
    assert rec.pending_markers == 0


async def test_stop_waits_for_a_marker_write_in_flight(hass: HomeAssistant):
    """A marker answered "queued" (still being written) is waited for at stop, not lost."""
    backend = FakeBackend()
    backend.marker_gate = asyncio.Event()
    rec, _ = await _recorder(hass, backend, marker_timeout=0.01)
    slow = Marker(T0, None, "slow", None, 1.0, 1.0)
    assert await rec.async_record_marker(slow) == MARKER_QUEUED
    hass.loop.call_later(0.05, backend.marker_gate.set)
    await rec.async_stop()
    assert backend.markers == [slow]
    assert rec.stats["markers_written"] == 1
    assert rec.stats["markers_dropped"] == 0
    assert backend.stopped


async def test_marker_written_just_before_stop_answers_saved(hass: HomeAssistant):
    """
    Stop can start after a marker's write finished but before async_record_marker resumes.

    Stop then accounts for the finished write (saved, counted as written);
    the service used to answer "failed" for that saved marker.
    """
    backend = FakeBackend()
    backend.marker_gate = asyncio.Event()
    rec, _ = await _recorder(hass, backend)
    marker = Marker(T0, None, "sofa", None, 1.0, 1.0)
    answer = hass.async_create_task(rec.async_record_marker(marker))
    while backend.marker_calls == 0:
        await asyncio.sleep(0)
    (write,) = rec._marker_tasks
    stops = []
    # Runs right after the write ends, in the same loop turn as the callback that wakes
    # async_record_marker (added before this one), so always before it resumes.
    write.add_done_callback(lambda _task: stops.append(hass.async_create_task(rec.async_stop(), eager_start=True)))
    backend.marker_gate.set()
    assert await answer == MARKER_SAVED
    await stops[0]
    assert backend.markers == [marker]
    assert rec.stats["markers_written"] == 1
    assert rec.stats["markers_dropped"] == 0


async def test_marker_whose_write_failed_just_before_stop_answers_queued(hass: HomeAssistant):
    """
    Stop settles a marker write that just failed transiently, before async_record_marker resumes.

    Stop queues the marker and its final flush writes it, so the caller hears
    "queued" (it used to hear "failed" for a marker that was then saved).
    """
    backend = FakeBackend()
    backend.marker_gate = asyncio.Event()
    backend.marker_fail_next = 1
    rec, _ = await _recorder(hass, backend)
    marker = Marker(T0, None, "sofa", None, 1.0, 1.0)
    answer = hass.async_create_task(rec.async_record_marker(marker))
    while backend.marker_calls == 0:
        await asyncio.sleep(0)
    (write,) = rec._marker_tasks
    stops = []
    # As in the "saved" case above: stop runs before async_record_marker resumes.
    write.add_done_callback(lambda _task: stops.append(hass.async_create_task(rec.async_stop(), eager_start=True)))
    backend.marker_gate.set()
    assert await answer == MARKER_QUEUED
    await stops[0]
    assert backend.markers == [marker], "the final flush wrote it"
    assert backend.marker_calls == 2
    assert rec.stats["markers_written"] == 1
    assert rec.stats["markers_dropped"] == 0
    assert rec._stop_outcomes == {}


async def test_stop_writes_a_marker_whose_slow_write_failed(hass: HomeAssistant):
    """A write in flight that fails transiently during stop is queued and goes out with the final flush."""
    backend = FakeBackend()
    backend.marker_gate = asyncio.Event()
    backend.marker_fail_next = 1
    rec, _ = await _recorder(hass, backend, marker_timeout=0.01)
    slow = Marker(T0, None, "slow", None, 1.0, 1.0)
    assert await rec.async_record_marker(slow) == MARKER_QUEUED

    async def release():
        await asyncio.sleep(0.02)
        backend.marker_gate.set()
        await asyncio.sleep(0)
        backend.marker_gate = None  # the retry is not held up

    hass.async_create_task(release())
    await rec.async_stop()
    assert backend.markers == [slow]
    assert backend.marker_calls == 2
    assert rec.stats["markers_written"] == 1


async def test_stop_gives_up_on_a_stuck_marker_write_once(hass: HomeAssistant, caplog):
    backend = FakeBackend()
    backend.marker_gate = asyncio.Event()
    rec, _ = await _recorder(hass, backend, marker_timeout=0.01, stop_timeout=0.05)
    assert await rec.async_record_marker(Marker(T0, None, "stuck", None, 1.0, 1.0)) == MARKER_QUEUED
    with caplog.at_level(logging.INFO):
        await rec.async_stop()
        assert "1 markers were not written within 0 s of shutdown and are dropped: 'stuck'" in caplog.text
        assert rec.stats["markers_dropped"] == 1
        # The write ends later (here: it fails): it is not counted or logged a second time.
        backend.marker_fail_next = 1
        backend.marker_gate.set()
        await hass.async_block_till_done()
    assert rec.stats["markers_dropped"] == 1
    assert rec.stats["markers_written"] == 0
    assert "cannot be queued" not in caplog.text
    assert caplog.text.count("'stuck'") == 1


async def test_sqlite_slow_marker_is_written_at_stop(hass: HomeAssistant, tmp_path, caplog, monkeypatch):
    """With SQLite a marker still being written at stop is written, with no error about a closed database."""
    path = tmp_path / "hist.sqlite"
    backend = SqliteHistoryBackend(hass, path)
    rec, _ = await _recorder(hass, backend, marker_timeout=0.01)
    release = threading.Event()
    insert_marker = backend._store.insert_marker

    def slow_insert(marker):
        release.wait(2)
        insert_marker(marker)

    monkeypatch.setattr(backend._store, "insert_marker", slow_insert)
    assert await rec.async_record_marker(Marker(T0, None, "slow", None, 1.0, 1.0)) == MARKER_QUEUED
    hass.loop.call_later(0.05, release.set)
    with caplog.at_level(logging.DEBUG):
        await rec.async_stop()
        await hass.async_block_till_done()
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert _rows(path, "SELECT label FROM markers") == [("slow",)]
    assert rec.stats["markers_written"] == 1


async def test_sqlite_marker_past_the_stop_budget_is_dropped_quietly(
    hass: HomeAssistant, tmp_path, caplog, monkeypatch
):
    """A marker write that fails only because stop closed the file is logged as dropped, not as a broken file."""
    path = tmp_path / "hist.sqlite"
    backend = SqliteHistoryBackend(hass, path)
    rec, _ = await _recorder(hass, backend, marker_timeout=0.01, stop_timeout=0.02)
    release = threading.Event()
    insert_marker = backend._store.insert_marker

    def slow_insert(marker):
        release.wait(2)
        insert_marker(marker)

    monkeypatch.setattr(backend._store, "insert_marker", slow_insert)
    assert await rec.async_record_marker(Marker(T0, None, "late", None, 1.0, 1.0)) == MARKER_QUEUED
    with caplog.at_level(logging.DEBUG):
        await rec.async_stop()
        release.set()
        await hass.async_block_till_done()
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert "are dropped: 'late'" in caplog.text
    assert "Position history disabled" not in caplog.text
    assert rec.stats["markers_dropped"] == 1
    assert _rows(path, "SELECT COUNT(*) FROM markers") == [(0,)]


async def test_rejected_samples_count_as_dropped_not_written(hass: HomeAssistant):
    class Rejecting(FakeBackend):
        rejected = 0

        async def async_record(self, samples):
            self.rejected += 1  # one sample of the batch refused, the rest written
            return await super().async_record(samples[1:])

    backend = Rejecting()
    rec, _ = await _recorder(hass, backend)
    for i in range(3):
        rec.record(_sample(addr=f"d{i}"))
    assert await rec.async_flush() == 2
    assert rec.stats["written"] == 2
    assert rec.stats["dropped"] == 1
    await rec.async_stop()


async def test_partial_write_requeues_only_the_unwritten_samples(hass: HomeAssistant, caplog):
    class Partial(FakeBackend):
        rejected = 0
        broken = False

        async def async_record(self, samples):
            self._rest = list(samples[2:])
            self.rejected += 1  # the second sample refused
            self.batches.append(list(samples[:1]))
            return False  # ...and the rest failed transiently

        def unwritten(self, samples):
            if self.broken:
                raise RuntimeError("unwritten boom")
            return self._rest

    backend = Partial()
    rec, _ = await _recorder(hass, backend)
    batch = [_sample(addr=f"d{i}") for i in range(4)]
    for sample in batch:
        rec.record(sample)
    assert await rec.async_flush() == 1
    assert rec.stats["dropped"] == 1
    assert list(rec._buffer) == batch[2:]
    # A backend whose unwritten() fails: the whole batch is kept, as if nothing was written.
    backend.broken = True
    assert await rec.async_flush() == 0
    assert list(rec._buffer) == batch[2:]
    assert "unwritten boom" in caplog.text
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


async def test_stop_after_cancelled_flush_loses_nothing(hass: HomeAssistant):
    """HA cancels background tasks (the early flush) before EVENT_HOMEASSISTANT_STOP; async_stop must cope."""
    backend = FakeBackend()
    backend.gate = asyncio.Event()
    rec, _ = await _recorder(hass, backend, batch_size=2)
    rec.record(_sample(addr="a"))
    rec.record(_sample(addr="b"))  # full batch: the early flush starts and stalls in the backend
    for _ in range(3):
        await asyncio.sleep(0)
    assert rec.buffered == 0, "the batch is in flight"
    rec.record(_sample(addr="c"))
    flush = rec._flush_task
    flush.cancel("Home Assistant is stopping")  # as core.py does at shutdown
    await asyncio.wait([flush])
    assert flush.cancelled()
    asyncio.get_running_loop().call_later(0.05, backend.gate.set)  # the in-flight write finishes later
    await rec.async_stop()  # must not raise CancelledError
    assert [s.device_address for s in backend.written] == ["a", "b", "c"], "written once each, in order"
    assert backend.stopped
    assert rec.stats["written"] == 3
    assert rec.stats["dropped"] == 0
    assert rec.stats["buffered"] == 0


async def test_cancelled_flush_is_settled_by_the_next_flush(hass: HomeAssistant):
    backend = FakeBackend()
    backend.gate = asyncio.Event()
    rec, _ = await _recorder(hass, backend)
    rec.record(_sample(addr="a"))
    flush = hass.async_create_background_task(rec.async_flush(), "test flush")
    for _ in range(3):
        await asyncio.sleep(0)
    flush.cancel()
    await asyncio.wait([flush])
    backend.fail_next = 1  # the orphaned write fails transiently: its batch must come back
    backend.gate.set()
    assert await rec.async_flush() == 1
    assert [s.device_address for s in backend.written] == ["a"]
    await rec.async_stop()


async def test_write_cancelled_inside_backend_keeps_batch(hass: HomeAssistant):
    rec, backend = await _recorder(hass)
    rec.record(_sample(addr="a"))
    backend.cancel_next = True
    assert await rec.async_flush() == 0, "the caller is not cancelled"
    assert rec.buffered == 1
    assert await rec.async_flush() == 1
    await rec.async_stop()


async def test_stop_stops_backend_even_if_flush_fails(hass: HomeAssistant):
    rec, backend = await _recorder(hass)
    rec.record(_sample())

    async def broken_flush():
        raise RuntimeError("flush broke")

    rec.async_flush = broken_flush
    with pytest.raises(RuntimeError):
        await rec.async_stop()
    assert backend.stopped


async def test_device_filter_and_bad_samples(hass: HomeAssistant):
    rec, backend = await _recorder(hass, devices=["AA:01"])
    assert rec.record(_sample(addr="aa:01")), "addresses match in any case"
    assert not rec.record(_sample(addr="bb:02"))
    rec.set_devices(None)
    assert rec.record(_sample(addr="bb:02"))
    rec.set_devices([])
    assert not rec.record(_sample(T0 + 60, addr="aa:01")), "an empty list records nothing"
    rec.set_devices(None)
    assert not rec.record(_sample(addr=None)), "a sample without an address is refused"
    await rec.async_stop()
    assert [s.device_address for s in backend.written] == ["aa:01", "bb:02"]


async def test_layout_is_offered_again_after_a_failed_write(hass: HomeAssistant):
    rec, backend = await _recorder(hass)
    anchors = {"sc:01": (0.0, 0.0, "ground"), "sc:02": (5, 0, "ground")}
    assert rec.record_layout(anchors, ts=T0)
    backend.layout_raise_next = True
    await rec.async_flush()
    assert backend.layouts == []
    assert rec.record_layout(anchors, ts=T0 + 1), "the lost entries are queued again"
    await rec.async_flush()
    assert [[e.scanner_address for e in b] for b in backend.layouts] == [["sc:01", "sc:02"]]
    # A transient False keeps the entries pending.
    backend2 = FakeBackend()
    rec2, _ = await _recorder(hass, backend2)

    async def no(_entries):
        return False

    backend2.async_record_layout = no
    rec2.record_layout(anchors, ts=T0)
    await rec2.async_flush()
    assert len(rec2._layout_pending) == 2
    await rec.async_stop()
    await rec2.async_stop()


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
    # Every kind of write goes through the executor too.
    rec, _ = await _recorder(hass, SqliteHistoryBackend(hass, path))
    rec.record(_sample())
    rec.record_layout({"sc:01": (0.0, 0.0, "ground")}, ts=T0)
    assert await rec.async_record_marker(Marker(T0, None, "m", None, 1.0, 1.0)) == MARKER_SAVED
    assert await rec.async_flush() == 1
    await rec.async_stop()
    loop_thread = threading.get_ident()
    names = {name for name, _ in executor_threads}
    assert names == {"open", "insert_samples", "insert_marker", "insert_layout", "purge", "close"}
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


async def test_sqlite_bad_samples_are_skipped_not_fatal(hass: HomeAssistant, tmp_path, caplog):
    """One bad sample must lose only itself, never disable history."""
    path = tmp_path / "hist.sqlite"
    backend = SqliteHistoryBackend(hass, path)
    assert await backend.async_start()
    batch = [
        _sample(T0, addr="good1"),
        _sample(T0, addr=None),  # NOT NULL
        _sample(T0, addr="bad2", device_name={"not": "bindable"}),  # unsupported bind type
        _sample(T0, addr="bad3", anchors="many"),  # not an int
        _sample(T0, addr="bad4", ranges=(("sc:01",),)),  # malformed range
        _sample(math.nan, addr="bad5"),
        _sample(T0 + 1, addr="good2"),
    ]
    with caplog.at_level(logging.WARNING):
        assert await backend.async_record(batch)
    assert backend.available
    assert backend.rejected == 5
    assert "could not be stored" in caplog.text
    assert _rows(path, "SELECT device_address FROM samples ORDER BY ts") == [("good1",), ("good2",)]
    # A bad marker is refused on its own, too.
    rec, _ = await _recorder(hass, backend)
    assert await rec.async_record_marker(Marker(T0, None, None, None, None, None)) == MARKER_FAILED
    assert rec.pending_markers == 0, "a refused marker is not queued"
    assert backend.available
    assert await rec.async_record_marker(Marker(T0, None, "fine", None, None, None)) == MARKER_SAVED
    await rec.async_stop()


async def test_sqlite_size_cap_deletes_oldest(hass: HomeAssistant, tmp_path, caplog):
    path = tmp_path / "hist.sqlite"
    cap_mb = 0.25
    backend = SqliteHistoryBackend(hass, path, max_size_mb=cap_mb, retention_days=0)
    assert await backend.async_start()
    ranges = tuple(RangeObs(f"sc:{j:02d}", 1.0 + j, 0.5, 1.0, -70.0) for j in range(12))
    assert await backend.async_record_marker(Marker(T0, None, "kept", None, 1.0, 1.0))
    with caplog.at_level(logging.WARNING):
        for b in range(8):
            assert await backend.async_record([_sample(T0 + b * 1000 + i, ranges=ranges) for i in range(200)])
    assert backend.available
    assert backend.trimmed > 0
    assert "MB limit" in caplog.text
    (pages,), (free,), (page_size,) = (
        _rows(path, "PRAGMA page_count")[0],
        _rows(path, "PRAGMA freelist_count")[0],
        _rows(path, "PRAGMA page_size")[0],
    )
    assert (pages - free) * page_size <= cap_mb * 1024 * 1024 * 1.1
    lo, hi, count = _rows(path, "SELECT MIN(ts), MAX(ts), COUNT(*) FROM samples")[0]
    assert hi == T0 + 7 * 1000 + 199, "the newest samples are kept"
    assert lo > T0 + 1000, "the oldest samples went first"
    assert 0 < count < 1600
    assert _rows(path, "SELECT label FROM markers") == [("kept",)]
    await backend.async_stop()


async def test_sqlite_samples_markers_layout_roundtrip(hass: HomeAssistant, tmp_path):
    path = tmp_path / "hist.sqlite"
    rec, backend = await _recorder(hass, SqliteHistoryBackend(hass, path))
    rec.record(_sample(T0, x=1.25, y=float("nan")))
    rec.record(_sample(T0 + 1, addr="bb", x=None, y=None, status="insufficient_anchors", anchors=1, ranges=()))
    rec.record_layout({"sc:01": (0.0, 0.5, "ground", "Hall")}, ts=T0)
    await rec.async_flush()
    rec.record_layout({}, ts=T0 + 1)  # every scanner removed: an empty snapshot
    marker = Marker(T0, None, "sofa", "ground", 3.0, 4.0, "n", "aa", "living_room")
    assert await rec.async_record_marker(marker) == MARKER_SAVED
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
    assert _rows(path, "SELECT ts FROM layout_snapshots ORDER BY ts") == [(T0,), (T0 + 1,)]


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


async def test_sqlite_pre_backup_waits_for_a_write_already_running(hass: HomeAssistant, tmp_path, monkeypatch):
    """
    A backup that starts while a write runs in the executor waits for it before checkpointing.

    The write is held (outside the store's lock, so only the backend's own
    count of running jobs can make pre_backup wait) until the test lets it go.
    """
    backend = SqliteHistoryBackend(hass, tmp_path / "hist.sqlite")
    assert await backend.async_start()
    store = backend._store
    started, release = threading.Event(), threading.Event()
    order: list[str] = []
    insert_marker, checkpoint = store.insert_marker, store.checkpoint

    def held_insert(marker):
        started.set()
        assert release.wait(5), "the test never released the write"
        insert_marker(marker)
        order.append("written")

    def noted_checkpoint():
        order.append("checkpoint")
        return checkpoint()

    monkeypatch.setattr(store, "insert_marker", held_insert)
    monkeypatch.setattr(store, "checkpoint", noted_checkpoint)
    write = hass.async_create_task(backend.async_record_marker(Marker(T0, None, "sofa", None, 1.0, 1.0)))
    assert await hass.async_add_executor_job(started.wait, 5)
    pre = hass.async_create_task(backend.async_pre_backup())
    try:
        done, _ = await asyncio.wait([pre], timeout=0.1)
        assert not done, "pre_backup returned while a write was still running"
        assert order == []
        assert backend.paused
    finally:
        release.set()
    await pre
    assert await write is True
    assert order == ["written", "checkpoint"]
    assert _rows(backend.path, "SELECT label FROM markers") == [("sofa",)]
    backend.resume()
    await backend.async_stop()


def _hold_open(store, monkeypatch):
    """Hold ``store.open`` in the executor (outside the store's lock) until the test sets the returned event."""
    started, release = threading.Event(), threading.Event()
    real_open = store.open

    def held_open():
        started.set()
        assert release.wait(5), "the test never released the open"
        real_open()

    monkeypatch.setattr(store, "open", held_open)
    return started, release


async def _deferred_backend(hass: HomeAssistant, path) -> SqliteHistoryBackend:
    """A backend started during a backup that is over again: it opens its file with its first write."""
    history.begin_backup(hass)
    backend = SqliteHistoryBackend(hass, path)
    assert await backend.async_start()
    history.end_backup(hass)
    assert backend._open_deferred
    assert not backend._store.is_open
    return backend


@pytest.mark.parametrize("stop_waits", [True, False], ids=["stop-waits-for-the-open", "stop-closes-before-the-open"])
async def test_sqlite_deferred_open_racing_stop_writes_nothing_and_closes(
    hass: HomeAssistant, tmp_path, monkeypatch, stop_waits
):
    """
    async_stop while the deferred open runs in the executor: no write after the stop, the file ends up closed.

    Normally the stop waits for the open and closes the file after it. If it
    does not (its wait is cut to 0 here), its close finds nothing to close and
    the open completes after the stop: the backend must see that and close
    the file again instead of carrying on with the write.
    """
    if not stop_waits:
        monkeypatch.setattr(history, "BACKUP_OPEN_WAIT", 0.0)
    backend = await _deferred_backend(hass, tmp_path / "hist.sqlite")
    store = backend._store
    started, release = _hold_open(store, monkeypatch)
    inserts: list[Marker] = []
    insert_marker = store.insert_marker
    monkeypatch.setattr(store, "insert_marker", lambda marker: (inserts.append(marker), insert_marker(marker)))

    write = hass.async_create_task(backend.async_record_marker(Marker(T0, None, "sofa", None, 1.0, 1.0)))
    assert await hass.async_add_executor_job(started.wait, 5)
    stop = hass.async_create_task(backend.async_stop())
    try:
        done, _ = await asyncio.wait([stop], timeout=0.05)
        assert bool(done) is not stop_waits
    finally:
        release.set()
    await stop
    assert await write is False
    assert not store.is_open, "the file is not left open after the stop"
    assert inserts == [], "nothing written after the stop"
    assert _rows(backend.path, "SELECT COUNT(*) FROM markers") == [(0,)]
    assert history._OPENING not in hass.data
    assert backend._opening is None


async def test_sqlite_deferred_open_racing_a_backup_writes_nothing_until_it_ends(
    hass: HomeAssistant, tmp_path, monkeypatch
):
    """
    A backup that starts while the deferred open runs: the open completes, but its write waits for the backup's end.

    Both kinds of pause are covered: the backend's own (its pre_backup, which
    also waits for the open before it checkpoints) and that of the whole hass
    (a backend the backup did not prepare).
    """
    backend = await _deferred_backend(hass, tmp_path / "hist.sqlite")
    store = backend._store
    started, release = _hold_open(store, monkeypatch)
    order: list[str] = []
    insert_marker, checkpoint = store.insert_marker, store.checkpoint
    monkeypatch.setattr(store, "insert_marker", lambda marker: (order.append("written"), insert_marker(marker)))
    monkeypatch.setattr(store, "checkpoint", lambda: (order.append("checkpoint"), checkpoint())[1])

    write = hass.async_create_task(backend.async_record_marker(Marker(T0, None, "sofa", None, 1.0, 1.0)))
    assert await hass.async_add_executor_job(started.wait, 5)
    history.begin_backup(hass)
    pre = hass.async_create_task(backend.async_pre_backup())
    try:
        done, _ = await asyncio.wait([pre], timeout=0.05)
        assert not done, "pre_backup did not wait for the open"
    finally:
        release.set()
    await pre
    assert await write is False, "transient: the recorder keeps the marker for after the backup"
    assert store.is_open, "the open itself went ahead"
    assert order == ["checkpoint"], "no write after the open, then the checkpoint"
    assert await backend.async_record_marker(Marker(T0 + 1, None, "sofa", None, 1.0, 1.0)) is False

    backend.resume()
    assert backend.paused, "the backup of this hass still runs"
    assert await backend.async_record_marker(Marker(T0 + 2, None, "sofa", None, 1.0, 1.0)) is False
    history.end_backup(hass)
    assert await backend.async_record_marker(Marker(T0 + 3, None, "sofa", None, 1.0, 1.0)) is True
    assert order == ["checkpoint", "written"]
    assert _rows(backend.path, "SELECT ts_start FROM markers") == [(T0 + 3,)]
    await backend.async_stop()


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
    with pytest.raises(sqlite3.OperationalError, match="not open"):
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


def _live_walk(ev, walk, params=positioning.DEFAULT_PARAMS):
    """
    Solve a walk live, as Bermuda does each cycle, and record it as the history would.

    ``walk``: (timestamp, spot) pairs. Live is positioning.solve_device with
    ``params`` (solver, warm start and display EMA), recorded as a sample with
    history_wiring.sample_ranges. Returns the displayed positions, the
    samples and the scanner layout.
    """
    scanners, anchors = tp._corner_setup()
    options = tp.OPTIONS | {CONF_ATTENUATION: ev.DEFAULT_N_ATT, CONF_MAX_VELOCITY: ev.DEFAULT_V_MAX}
    state = positioning.TrilatState()
    live, samples = [], []
    for i, (ts, spot) in enumerate(walk):
        adverts = [
            # Deterministic range errors of a few per cent, so the fixes are not exact.
            tp._advert(s, d * (1.0 + 0.04 * math.sin(3 * i + k)), stamp=ts - 0.5)
            for k, (s, d) in enumerate(zip(scanners, tp._ranges_to(spot, scanners).values(), strict=True))
        ]
        device = tp._tracked_device(adverts, scanners[0])
        positioning.solve_device(device, anchors, ts, options, state, params=params)
        live.append((device.position_x, device.position_y))
        ranges = history_wiring.sample_ranges(device, ts, anchors, options)
        samples.append(
            ev.Sample(ts, "aa:bb", "Demo Phone", device.position_floor_id, None, *live[-1], None, None, None, 0, ranges)
        )
    layout = ev.Layout()
    for address, (x, y) in tp.CORNERS.items():
        layout.add(address, T0 - 10, x, y, "ground")
    return live, samples, layout


def _assert_same_fixes(replayed, live):
    for fix, (x, y) in zip(replayed, live, strict=True):
        assert fix.status == "ok"
        assert (fix.x, fix.y) == (pytest.approx(x, abs=1e-9), pytest.approx(y, abs=1e-9))


def _max_miss(replayed, live) -> float:
    return max(math.dist((r.x, r.y), xy) for r, xy in zip(replayed, live, strict=True))


def test_eval_smoothed_replay_matches_the_live_solve(ev):
    """
    ``replay(smooth=True)`` of a recorded walk gives the positions Bermuda displayed live.

    The replay must apply the same smoothing as the live solve (the solver's
    ema_alpha and reset); without it the fixes differ, so a wrong alpha in the
    replay shows up here. The reset is covered by the next test.
    """
    walk = [(T0 + 2.0 * i, (2.0 + 0.5 * i, 2.0 + 0.35 * i)) for i in range(12)]  # across the room
    live, samples, layout = _live_walk(ev, walk)
    trilat = ev.load_trilateration()
    use_lsq = trilat.DEFAULT_PARAMS.use_lsq

    _assert_same_fixes(ev.replay(samples, layout, trilat, use_lsq=use_lsq, smooth=True), live)
    raw = ev.replay(samples, layout, trilat, use_lsq=use_lsq, smooth=False)
    assert _max_miss(raw, live) > 0.3, "smoothing matters here"


def test_eval_smoothed_replay_resets_after_a_gap_as_live(ev, monkeypatch):
    """
    The replay restarts the display EMA after a gap exactly as live does: with the solver's ``ema_reset_after``.

    The walk has a 20 s gap (the device reappears across the room) between
    2 s steps. With ``ema_reset_after`` at 10 s (set in the solver's params,
    live and in the replay) live restarts at the first fix after the gap. A
    replay that leaves reset_after out (smooth's own default is 30 s), passes
    a larger one (blends across the gap) or a smaller one (restarts at every
    fix) gives other positions, which this test checks it would catch.
    """
    walk = [(T0 + 2.0 * i, (2.0 + 0.4 * i, 2.0 + 0.3 * i)) for i in range(6)]
    gap_end = walk[-1][0] + 20.0
    walk += [(gap_end + 2.0 * i, (8.0 - 0.3 * i, 6.0 - 0.2 * i)) for i in range(6)]
    first_after_gap = 6
    reset_after = 10.0
    assert 2.0 < reset_after < 20.0 < positioning.DEFAULT_PARAMS.ema_reset_after

    live, samples, layout = _live_walk(ev, walk, replace(positioning.DEFAULT_PARAMS, ema_reset_after=reset_after))
    trilat = ev.load_trilateration()
    monkeypatch.setattr(trilat, "DEFAULT_PARAMS", replace(trilat.DEFAULT_PARAMS, ema_reset_after=reset_after))
    use_lsq = trilat.DEFAULT_PARAMS.use_lsq

    _assert_same_fixes(ev.replay(samples, layout, trilat, use_lsq=use_lsq, smooth=True), live)
    raw = ev.replay(samples, layout, trilat, use_lsq=use_lsq, smooth=False)
    assert (raw[first_after_gap].x, raw[first_after_gap].y) == (
        pytest.approx(live[first_after_gap][0], abs=1e-9),
        pytest.approx(live[first_after_gap][1], abs=1e-9),
    ), "live restarted the EMA after the gap"

    # A replay that gets the reset wrong does not match: reset_after left out, too large, too small.
    real_smooth = trilat.smooth
    for wrong in (None, 1e9, 1.0):

        def wrong_smooth(*args, reset_after=None, _wrong=wrong, **kwargs):
            if _wrong is not None:
                kwargs["reset_after"] = _wrong
            return real_smooth(*args, **kwargs)

        monkeypatch.setattr(trilat, "smooth", wrong_smooth)
        wrong_replay = ev.replay(samples, layout, trilat, use_lsq=use_lsq, smooth=True)
        assert _max_miss(wrong_replay, live) > 0.3, f"a replay with reset_after={wrong} would pass"
    monkeypatch.setattr(trilat, "smooth", real_smooth)


def test_eval_layout_snapshots_drop_removed_scanners(ev):
    """A scanner missing from a later snapshot is not placed from then on; older-format rows still work."""
    layout = ev.Layout()
    # Older-format rows (changed scanners only), then snapshots.
    layout.add("a", 100.0, 1.0, 1.0, "g")
    layout.add("b", 110.0, 2.0, 2.0, "g")
    layout.add("a", 120.0, 1.5, 1.5, "g")
    for address, xy in (("a", 3.0), ("c", 4.0)):
        layout.add(address, 200.0, xy, xy, "g")
    layout.mark_snapshot(200.0)
    layout.add("c", 300.0, 5.0, 5.0, "g")
    layout.mark_snapshot(300.0)
    assert layout.position("a", 50.0) == (1.0, 1.0, "g"), "before the first row: the earliest"
    assert layout.position("b", 150.0) == (2.0, 2.0, "g"), "older rows update the layout"
    assert layout.position("a", 150.0) == (1.5, 1.5, "g")
    assert layout.position("b", 250.0) is None, "b is not in the snapshot at 200"
    assert layout.position("a", 250.0) == (3.0, 3.0, "g")
    assert layout.position("c", 150.0) == (4.0, 4.0, "g"), "c only appears in a snapshot: its first one"
    assert layout.position("a", 350.0) is None, "removed in the snapshot at 300"
    assert layout.position("c", 350.0) == (5.0, 5.0, "g")
    assert len(layout) == 3


async def test_eval_reads_recorded_layout_snapshots(ev, hass: HomeAssistant, tmp_path):
    path = tmp_path / "hist.sqlite"
    rec, _ = await _recorder(hass, SqliteHistoryBackend(hass, path))
    rec.record_layout({"sc:01": (0.0, 0.0, "g"), "sc:02": (5.0, 0.0, "g")}, ts=T0)
    await rec.async_flush()
    rec.record_layout({"sc:02": (5.0, 0.0, "g")}, ts=T0 + 10)
    await rec.async_flush()
    rec.record_layout({}, ts=T0 + 20)
    await rec.async_stop()
    conn = ev.connect(path)
    try:
        layout = ev.load_layout(conn)
    finally:
        conn.close()
    assert layout.position("sc:01", T0 + 5) == (0.0, 0.0, "g")
    assert layout.position("sc:01", T0 + 15) is None, "removed: no longer in the eval's layout"
    assert layout.position("sc:02", T0 + 15) == (5.0, 0.0, "g")
    assert layout.position("sc:02", T0 + 25) is None


def test_eval_reads_an_old_format_layout(ev, tmp_path):
    """A file written before snapshots (no layout_snapshots table): rows update the layout as before."""
    path = tmp_path / "old.sqlite"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE scanner_layout (id INTEGER PRIMARY KEY, ts REAL, scanner_address TEXT,"
        " name TEXT, x REAL, y REAL, floor_id TEXT)"
    )
    conn.executemany(
        "INSERT INTO scanner_layout (ts, scanner_address, name, x, y, floor_id) VALUES (?,?,?,?,?,?)",
        [
            (T0, "sc:01", None, 0.0, 0.0, "g"),
            (T0, "sc:02", None, 5.0, 0.0, "g"),
            (T0 + 10, "sc:02", None, 6.0, 0.0, "g"),
        ],
    )
    conn.commit()
    conn.close()
    conn = ev.connect(path)
    try:
        layout = ev.load_layout(conn)
    finally:
        conn.close()
    assert layout.position("sc:01", T0 + 20) == (0.0, 0.0, "g")
    assert layout.position("sc:02", T0 + 20) == (6.0, 0.0, "g")


async def test_sqlite_opens_a_file_from_before_layout_snapshots(hass: HomeAssistant, tmp_path):
    """An existing file without the layout_snapshots table gets it on open, its old rows kept."""
    path = tmp_path / "hist.sqlite"
    store = SqliteHistoryStore(path)
    store.open()
    store.close()
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE layout_snapshots")
    conn.execute("INSERT INTO scanner_layout (ts, scanner_address, x, y) VALUES (?, 'old', 1, 1)", (T0,))
    conn.commit()
    conn.close()
    rec, _ = await _recorder(hass, SqliteHistoryBackend(hass, path))
    rec.record_layout({"new": (2.0, 2.0, None)}, ts=T0 + 1)
    await rec.async_stop()
    assert _rows(path, "SELECT ts, scanner_address FROM scanner_layout ORDER BY ts") == [(T0, "old"), (T0 + 1, "new")]
    assert _rows(path, "SELECT ts FROM layout_snapshots") == [(T0 + 1,)]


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


def test_eval_open_marker_is_capped(ev):
    """A last marker without an end must not swallow the rest of the file."""
    t = ev.Truth
    spot = t(1, 100.0, None, "sofa", x=3.0, y=4.0)
    samples = [ev.Sample(100.0 + 2 * i, "d", None, None, None, 3.0, 4.0, 1.0, "lsq", "ok", 4) for i in range(45)]
    # Then a day elsewhere, 20 m away.
    samples += [
        ev.Sample(200.0 + 30 * i, "d", None, None, None, 23.0, 4.0, 1.0, "lsq", "ok", 4) for i in range(1, 2900)
    ]
    ivs = ev.marker_intervals([spot], end_ts=samples[-1].ts)
    assert [(iv.start, iv.end, iv.capped) for iv in ivs] == [(100.0, 100.0 + ev.DEFAULT_MAX_OPEN, True)]
    stats = ev.aggregate(ev.score(samples, ivs), "ALL", "recorded")
    assert stats.median == 0.0
    assert stats.samples < 60
    # The cap also applies to a long gap between two open markers; an explicit end is never capped.
    later = t(2, 90_000.0, None, "table", x=1.0, y=1.0)
    fixed = t(3, 100_000.0, 100_000.0 + 3600, "long stay", x=1.0, y=1.0)
    ivs = ev.marker_intervals([spot, later, fixed], end_ts=200_000.0)
    assert [(iv.end - iv.start, iv.capped) for iv in ivs] == [(300.0, True), (300.0, True), (3600.0, False)]
    # No limit: the old behaviour.
    assert ev.marker_intervals([spot], end_ts=5000.0, max_open=0)[0].end == 5000.0
    assert ev.marker_intervals([spot], end_ts=5000.0, max_open=None)[0].end == 5000.0


def test_eval_cli_warns_about_capped_markers(ev, tmp_path, capsys):
    path = tmp_path / "hist.sqlite"
    store = SqliteHistoryStore(path)
    store.open()
    store.insert_samples([_sample(T0 + 2 * i, x=3.0, y=4.0) for i in range(300)])
    store.insert_marker(Marker(T0, None, "sofa", "ground", 3.0, 4.0))
    store.close()
    assert ev.main([str(path), "--settle", "0"]) == 0
    out = capsys.readouterr().out
    assert "cut off after 300 s (sofa)" in out
    assert ev.main([str(path), "--settle", "0", "--max-open", "0"]) == 0
    assert "cut off" not in capsys.readouterr().out


def test_eval_replay_does_not_claim_room_results(ev, synth_db, tmp_path):
    summary = tmp_path / "summary.csv"
    assert ev.main([str(synth_db), "--device", "phone", "--settle", "0", "--replay", "--csv", str(summary)]) == 0
    with summary.open(encoding="utf-8") as fh:
        rows = {(r["config"], r["group"]): r for r in csv.DictReader(fh)}
    assert rows["recorded", "ALL"]["room_ok"] != ""
    for config in ("replay-centroid", "replay-lsq"):
        assert rows[config, "ALL"]["room_ok"] == "", "replayed fixes have no Area of their own"
        assert rows[config, "ALL"]["floor_ok"] == ""


def test_eval_replay_from_hist_distance(ev, tmp_path, capsys):
    """--range hist re-solves from the hist_distance estimate; here it is exact and rssi_distance is biased."""
    path = tmp_path / "hist.sqlite"
    store = SqliteHistoryStore(path)
    store.open()
    store.insert_layout([LayoutEntry(T0 - 10, a, a, x, y, "ground") for a, (x, y) in CORNERS.items()])
    truth = (3.0, 4.0)
    ranges = tuple(
        RangeObs(
            a, 1.6 * math.hypot(truth[0] - ax, truth[1] - ay), 0.5, 1.0, None, math.hypot(truth[0] - ax, truth[1] - ay)
        )
        for a, (ax, ay) in CORNERS.items()
    )
    store.insert_samples([_sample(T0 + 2 * i, x=4.0, y=4.0, ranges=ranges) for i in range(20)])
    store.insert_marker(Marker(T0, T0 + 40, "sofa", "ground", *truth))
    store.close()
    conn = ev.connect(path)
    try:
        samples = ev.load_samples(conn, "aa:bb:cc:dd:ee:01")
        layout = ev.load_layout(conn)
    finally:
        conn.close()
    assert samples[0].ranges[0][5] == pytest.approx(5.0)
    trilat = ev.load_trilateration()
    ivs = ev.marker_intervals([ev.Truth(1, T0, T0 + 40, "sofa", x=3.0, y=4.0)], T0 + 40)
    rssi = ev.aggregate(ev.score(ev.replay(samples, layout, trilat, use_lsq=True), ivs), "ALL", "r")
    hist = ev.aggregate(
        ev.score(ev.replay(samples, layout, trilat, use_lsq=True, range_source=ev.RANGE_HIST), ivs), "ALL", "h"
    )
    assert hist.median < 0.1
    assert hist.median < rssi.median
    summary = tmp_path / "summary.csv"
    assert ev.main([str(path), "--settle", "0", "--replay", "--range", "both", "--csv", str(summary)]) == 0
    with summary.open(encoding="utf-8") as fh:
        configs = {r["config"] for r in csv.DictReader(fh)}
    assert configs == {"recorded", "replay-centroid", "replay-lsq", "replay-centroid-hist", "replay-lsq-hist"}
    capsys.readouterr()


def test_eval_hist_range_missing_is_skipped(ev, synth_db, capsys):
    assert ev.main([str(synth_db), "--device", "phone", "--replay", "--range", "hist"]) == 0
    out = capsys.readouterr().out
    assert "no hist_distance ranges" in out
    assert "replay-lsq" not in out
