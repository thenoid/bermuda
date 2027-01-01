#!/usr/bin/env python3
"""
Evaluate Bermuda's position estimates against ground-truth markers.

Reads the position-history SQLite file that Bermuda writes (by default
``<config>/bermuda/position_history.sqlite``) and, for one device, compares
every recorded fix taken while a marker said "the device is here" against
the marked spot. Plain Python 3.11+ and the standard library only; Home
Assistant is not needed (copy the .sqlite file off the HA box if you like).

Reports, per marker and overall:

* median and 90th-percentile position error in metres;
* how often the true spot lies inside the reported accuracy radius
  (a well-calibrated radius covers it about 68% of the time);
* how often Bermuda's Area (and floor) matched the marker's expected area;
* the same split by solver method (centroid vs lsq);
* with room shapes (recorded in the file by Bermuda, or given with
  ``--rooms``): how often the *position* placed the device in the marker's
  expected room ("pos room ok", using ``custom_components/bermuda/rooms.py``
  with the same hysteresis as the Position area sensor), next to the Area
  sensor's result, split into rooms with and without a scanner. The room
  each fix is in is recomputed here, not read from the file: the recorder
  thins samples (minimum interval and deadband), so the hysteresis sees
  fewer fixes than the live sensor did, and the recorded "pos room ok" is a
  close approximation of what the Position area sensor showed, not a copy.

A marker without an end time lasts until the next marker, but never longer
than ``--max-open`` seconds (default 300), so a forgotten closing marker does
not score hours of unrelated samples against the last spot.

``--replay`` re-solves every sample from its stored raw ranges with
Bermuda's own solver (``custom_components/bermuda/trilateration.py``, loaded
by file path) using both the centroid and the Levenberg-Marquardt settings,
so the two can be compared offline on the same data. ``--range hist`` (or
``both``) re-solves from the alternative per-scanner range (the geometric
mean of recent ``hist_distance`` values) when the file has it. Replayed
fixes carry no Area, so room/floor correctness is shown for the recorded
configuration only.

Room shapes for ``--rooms`` are JSON in the shape Bermuda saves them in its
options, ``{"<area_id>": {"floor_id": "ground", "points": [[0, 0], [4.2, 0],
[4.2, 3.5]]}}`` (or under a top-level ``"rooms"`` key); ``points`` may also
be the options-flow text ``"0,0; 4.2,0; 4.2,3.5"``, and an optional
``"has_scanner": true/false`` says whether the area has a scanner. Without
it (and for rooms the file does not mark), a room counts as having a scanner
if Bermuda's Area ever reported it, since the Area can only be a scanner's.

Examples::

    python3 scripts/trilat_eval.py position_history.sqlite --list
    python3 scripts/trilat_eval.py position_history.sqlite --device "My Phone"
    python3 scripts/trilat_eval.py position_history.sqlite --device aa:bb:cc:dd:ee:ff --replay --csv out.csv
    python3 scripts/trilat_eval.py position_history.sqlite --device "My Phone" --rooms rooms.json
"""

from __future__ import annotations

import argparse
import bisect
import csv
import importlib.util
import json
import math
import sqlite3
import sys
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence
    from types import ModuleType

TRILAT_PATH = Path(__file__).resolve().parent.parent / "custom_components" / "bermuda" / "trilateration.py"
ROOMS_PATH = TRILAT_PATH.with_name("rooms.py")
DEFAULT_SETTLE = 10.0  # s ignored at the start of each marker while Bermuda's smoothing catches up
DEFAULT_MAX_OPEN = 300.0  # s, longest span an open-ended marker (no ts_end) may cover
DEFAULT_N_ATT = 3.0  # Bermuda's default attenuation
DEFAULT_V_MAX = 3.0  # Bermuda's default max velocity, m/s
ROOM_GAP_RESET = 30.0  # s, the room hysteresis starts over after a gap this long (Bermuda's stale time)
ROOM_STATUSES = frozenset({"ok", "collinear"})  # fixes Bermuda publishes, and so places in a room

_SOLVERS: dict[str, ModuleType] = {}  # loaded solver modules by resolved path

CONFIG_RECORDED = "recorded"
CONFIG_CENTROID = "replay-centroid"
CONFIG_LSQ = "replay-lsq"
RANGE_RSSI = "rssi"  # the rssi_distance Bermuda fed the solver
RANGE_HIST = "hist"  # the geometric mean of hist_distance, when recorded


# --------------------------------------------------------------------------------------
# Data
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Sample:
    """One recorded (or replayed) fix. ``ranges`` holds (address, distance, age, weight, rssi, hist) tuples."""

    ts: float
    device_address: str
    device_name: str | None
    floor_id: str | None
    area_id: str | None
    x: float | None
    y: float | None
    accuracy: float | None
    method: str | None
    status: str | None
    anchors: int
    ranges: tuple[tuple, ...] = ()


@dataclass(frozen=True, slots=True)
class Truth:
    """A ground-truth marker row."""

    id: int
    ts_start: float
    ts_end: float | None
    label: str
    floor_id: str | None = None
    x: float | None = None
    y: float | None = None
    note: str | None = None
    device_address: str | None = None
    area_id: str | None = None

    @property
    def has_position(self) -> bool:
        return self.x is not None and self.y is not None

    @property
    def is_break(self) -> bool:
        """A marker with neither a spot nor an area only ends the previous one."""
        return not self.has_position and not self.area_id


@dataclass(frozen=True, slots=True)
class Interval:
    """The time span a marker covers."""

    truth: Truth
    start: float
    end: float
    capped: bool = False  # an open-ended marker cut short at max_open


@dataclass(frozen=True, slots=True)
class Scored:
    """One sample compared to the marker it falls in."""

    config: str
    label: str
    marker_id: int
    ts: float
    method: str | None
    status: str | None
    error: float | None  # m, None without a fix or without a marked spot
    inside: bool | None  # truth within the reported accuracy radius
    room_ok: bool | None  # Bermuda's Area matched the marker's area
    floor_ok: bool | None
    pos_room_ok: bool | None = None  # the room the position is in (room shapes) matched the marker's area
    scanner_room: bool | None = None  # whether the marker's area has a scanner (None: unknown)


@dataclass(frozen=True, slots=True)
class Stats:
    """Aggregated results for one group of scored samples."""

    config: str
    group: str
    samples: int
    fixes: int
    median: float | None
    p90: float | None
    inside: float | None
    room: float | None
    floor: float | None
    pos_room: float | None = None


class Layout:
    """
    Scanner positions over time.

    Bermuda records the whole layout each time it changes (all rows of one
    snapshot share a ``ts``, listed in the file's ``layout_snapshots``), so
    a scanner missing from a later snapshot was removed: as of ``ts`` the
    layout is the latest snapshot at or before it. Files written before
    snapshots hold only the scanners that changed, each row updating the
    layout from then on; a file may have those rows first and snapshots
    after. Before the first row of any kind, the earliest layout is used.
    """

    def __init__(self) -> None:
        self._by_scanner: dict[str, list[tuple[float, float, float, str | None]]] = {}
        self._snapshots: list[float] = []

    def add(self, address: str, ts: float, x: float, y: float, floor_id: str | None) -> None:
        rows = self._by_scanner.setdefault(address.lower(), [])
        bisect.insort(rows, (ts, x, y, floor_id), key=lambda r: r[0])

    def mark_snapshot(self, ts: float) -> None:
        """Declare the rows at ``ts`` a whole layout: scanners without a row then are not placed from then on."""
        if ts not in self._snapshots:
            bisect.insort(self._snapshots, ts)

    def __len__(self) -> int:
        """Number of scanners with a known position."""
        return len(self._by_scanner)

    def position(self, address: str, ts: float) -> tuple[float, float, str | None] | None:
        """``(x, y, floor_id)`` of a scanner as of ``ts`` (see the class docstring), or None if it is not placed."""
        rows = self._by_scanner.get(address.lower())
        if not rows:
            return None
        stamps = [r[0] for r in rows]
        i = bisect.bisect_right(stamps, ts) - 1
        k = bisect.bisect_right(self._snapshots, ts) - 1
        if k >= 0:
            # The latest snapshot at or before ts, and any (older-format) row since.
            if i < 0 or stamps[i] < self._snapshots[k]:
                return None
        elif i < 0:
            # Before the scanner's first row: its earliest known position (from the first snapshot
            # if it has no older-format row before that).
            if self._snapshots and stamps[0] >= self._snapshots[0]:
                return self.position(address, self._snapshots[0])
            i = 0
        _, x, y, floor_id = rows[i]
        return x, y, floor_id


class RoomLayout:
    """
    Room shapes over time, as snapshots: the rooms saved at each moment.

    Bermuda records every room each time the set changes (all rows of one
    snapshot share a ``ts``), so a room missing from a later snapshot was
    deleted. ``rooms_at(ts)`` uses the latest snapshot at or before ``ts``
    (before the first one: the earliest). Entries are ``(ts, area_id,
    floor_id, points, has_scanner)``; an empty ``area_id`` marks a snapshot
    with no rooms. The rooms themselves are built with Bermuda's
    ``rooms.py`` (invalid outlines are skipped).
    """

    def __init__(self, rooms_module: ModuleType) -> None:
        self._rooms = rooms_module
        self._entries: list[tuple[float, str, str | None, tuple, bool | None]] = []
        self._cache: dict[int, dict[str | None, tuple]] = {}
        self._changes: list[float] = []

    def add(self, ts: float, area_id: str, floor_id: str | None, points: Any, *, has_scanner: bool | None) -> None:
        """Add a row of the snapshot taken at ``ts`` (rows with the same ``ts`` form one snapshot)."""
        self._entries.append((ts, str(area_id or ""), floor_id or None, tuple(tuple(p) for p in points), has_scanner))
        self._entries.sort(key=lambda e: e[0])
        self._changes = sorted({e[0] for e in self._entries})
        self._cache.clear()

    def __len__(self) -> int:
        """Number of areas with a shape in any snapshot."""
        return len({e[1] for e in self._entries if e[1]})

    def has_scanner(self, area_id: str | None) -> bool | None:
        """Whether an area (id or name, any case) has a scanner, per its latest entry; None if unknown."""
        wanted = norm_area(area_id)
        found = None
        for _ts, entry_area, _floor, _points, has_scanner in self._entries:
            if entry_area and norm_area(entry_area) == wanted:
                found = has_scanner
        return found

    def rooms_at(self, ts: float) -> dict[str | None, tuple]:
        """``{floor_id: rooms}`` of the latest snapshot at or before ``ts`` (before the first: the earliest)."""
        i = max(bisect.bisect_right(self._changes, ts) - 1, 0)
        if i not in self._cache:
            snapshot_ts = self._changes[i] if self._changes else None
            built = []
            for entry_ts, area_id, floor_id, points, _has in self._entries:
                if entry_ts != snapshot_ts or not area_id:
                    continue
                try:
                    built.append(self._rooms.make_room(area_id, floor_id, points))
                except (self._rooms.PolygonError, TypeError, ValueError):
                    continue
            self._cache[i] = self._rooms.rooms_by_floor(built)
        return self._cache[i]


# --------------------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------------------


def connect(path: str | Path) -> sqlite3.Connection:
    """Open a history file for reading."""
    p = Path(path)
    if not p.is_file():
        msg = f"no such file: {p}"
        raise FileNotFoundError(msg)
    conn = sqlite3.connect(p)
    conn.execute("PRAGMA query_only=ON")
    return conn


def _parse_ranges(text: str | None) -> tuple[tuple, ...]:
    if not text:
        return ()
    out = []
    for item in json.loads(text):
        if not isinstance(item, list) or len(item) < 3 or item[1] is None:
            continue
        age = item[2] if item[2] is not None else 0.0
        weight = item[3] if len(item) > 3 and item[3] is not None else 1.0
        rssi = item[4] if len(item) > 4 else None
        hist = float(item[5]) if len(item) > 5 and item[5] is not None else None
        out.append((str(item[0]), float(item[1]), float(age), float(weight), rssi, hist))
    return tuple(out)


def list_devices(conn: sqlite3.Connection) -> list[tuple[str, str | None, int, float, float]]:
    """``(address, name, samples, first_ts, last_ts)`` for every recorded device, busiest first."""
    rows = conn.execute(
        "SELECT device_address, MAX(device_name), COUNT(*), MIN(ts), MAX(ts) FROM samples"
        " GROUP BY device_address ORDER BY COUNT(*) DESC"
    ).fetchall()
    return [(r[0], r[1], r[2], r[3], r[4]) for r in rows]


def resolve_device(conn: sqlite3.Connection, query: str | None) -> str:
    """
    Turn an address or (part of a) device name into a recorded device address.

    With no query, the only recorded device is chosen. Raises ValueError if
    nothing or more than one device matches.
    """
    devices = list_devices(conn)
    if not devices:
        msg = "the history file has no samples"
        raise ValueError(msg)
    if query is None:
        if len(devices) == 1:
            return devices[0][0]
        msg = "several devices are recorded; choose one with --device (see --list)"
        raise ValueError(msg)
    q = query.strip().lower()
    for candidates in (
        [d for d in devices if d[0].lower() == q],
        [d for d in devices if (d[1] or "").lower() == q],
        [d for d in devices if q in (d[1] or "").lower() or q in d[0].lower()],
    ):
        if len(candidates) == 1:
            return candidates[0][0]
        if len(candidates) > 1:
            names = ", ".join(f"{d[1]} ({d[0]})" for d in candidates)
            msg = f"'{query}' matches several devices: {names}"
            raise ValueError(msg)
    msg = f"no recorded device matches '{query}' (see --list)"
    raise ValueError(msg)


def load_samples(
    conn: sqlite3.Connection, device_address: str, t0: float | None = None, t1: float | None = None
) -> list[Sample]:
    """All samples of one device, oldest first, optionally limited to ``t0 <= ts <= t1``."""
    rows = conn.execute(
        "SELECT ts, device_address, device_name, floor_id, area_id, x, y, accuracy, method, status, anchors, ranges"
        " FROM samples WHERE device_address = ? AND ts >= ? AND ts <= ? ORDER BY ts",
        (device_address, -math.inf if t0 is None else t0, math.inf if t1 is None else t1),
    ).fetchall()
    return [Sample(*r[:11], ranges=_parse_ranges(r[11])) for r in rows]


def load_markers(conn: sqlite3.Connection, device_address: str | None = None) -> list[Truth]:
    """Markers, oldest first. With a device, markers bound to other devices are left out."""
    rows = conn.execute(
        "SELECT id, ts_start, ts_end, label, floor_id, x, y, note, device_address, area_id FROM markers"
        " ORDER BY ts_start, id"
    ).fetchall()
    markers = [Truth(*r) for r in rows]
    if device_address is None:
        return markers
    dev = device_address.lower()
    return [m for m in markers if m.device_address is None or m.device_address.lower() == dev]


def load_layout(conn: sqlite3.Connection) -> Layout:
    """Scanner positions recorded alongside the samples (snapshots, or the older changed-only rows)."""
    layout = Layout()
    for address, ts, x, y, floor_id in conn.execute("SELECT scanner_address, ts, x, y, floor_id FROM scanner_layout"):
        layout.add(address, ts, x, y, floor_id)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "layout_snapshots" in tables:
        for (ts,) in conn.execute("SELECT ts FROM layout_snapshots"):
            layout.mark_snapshot(ts)
    return layout


def load_layout_json(path: str | Path) -> Layout:
    """
    Scanner positions from a JSON file, overriding the recorded layout.

    Either ``{"aa:bb:..": {"x": 1.0, "y": 2.0, "floor_id": "ground"}, ...}``
    or the same mapping under a top-level ``"scanners"`` key.
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("scanners"), dict):
        data = data["scanners"]
    layout = Layout()
    for address, pos in data.items():
        layout.add(address, -math.inf, float(pos["x"]), float(pos["y"]), pos.get("floor_id"))
    return layout


def load_rooms(conn: sqlite3.Connection, rooms_module: ModuleType) -> RoomLayout:
    """Room shapes recorded alongside the samples (an empty layout if the file has none)."""
    layout = RoomLayout(rooms_module)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "room_layout" not in tables:
        return layout
    for ts, area_id, floor_id, points, has_scanner in conn.execute(
        "SELECT ts, area_id, floor_id, points, has_scanner FROM room_layout ORDER BY ts, id"
    ):
        try:
            pts = json.loads(points)
        except (TypeError, ValueError):
            continue
        layout.add(ts, area_id, floor_id, pts, has_scanner=None if has_scanner is None else bool(has_scanner))
    return layout


def load_rooms_json(path: str | Path, rooms_module: ModuleType) -> RoomLayout:
    """
    Room shapes from a JSON file, overriding the recorded ones (see the module docstring for the format).

    Raises ValueError for an entry whose points cannot be read.
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("rooms"), dict):
        data = data["rooms"]
    if not isinstance(data, dict):
        msg = f"{path}: expected an object of rooms keyed by area id"
        raise ValueError(msg)  # noqa: TRY004 - main() reports ValueErrors as bad input
    layout = RoomLayout(rooms_module)
    for area_id, entry in data.items():
        points = entry.get("points") if isinstance(entry, dict) else None
        if isinstance(points, str):
            try:
                points = rooms_module.parse_points(points)
            except rooms_module.PolygonError as err:
                msg = f"{path}: room {area_id}: cannot read the points ({err})"
                raise ValueError(msg) from err
        if not isinstance(points, list):
            msg = f"{path}: room {area_id} needs a list of points"
            raise ValueError(msg)  # noqa: TRY004 - main() reports ValueErrors as bad input
        has_scanner = entry.get("has_scanner")
        layout.add(
            -math.inf,
            area_id,
            entry.get("floor_id"),
            points,
            has_scanner=None if has_scanner is None else bool(has_scanner),
        )
    return layout


# --------------------------------------------------------------------------------------
# Scoring
# --------------------------------------------------------------------------------------


def marker_intervals(
    markers: Sequence[Truth], end_ts: float, max_open: float | None = DEFAULT_MAX_OPEN
) -> list[Interval]:
    """
    Resolve markers into time spans.

    A marker with no ``ts_end`` lasts until the next marker starts (or
    ``end_ts``), but at most ``max_open`` seconds (None or <= 0: no limit);
    such intervals are flagged ``capped``. Break markers (no spot and no
    area) only close the previous open marker and produce no interval.
    """
    ordered = sorted(markers, key=lambda m: (m.ts_start, m.id))
    limit = max_open if max_open is not None and max_open > 0 else None
    out = []
    for i, m in enumerate(ordered):
        if m.is_break:
            continue
        capped = False
        if m.ts_end is not None:
            end = m.ts_end
        else:
            end = ordered[i + 1].ts_start if i + 1 < len(ordered) else max(end_ts, m.ts_start)
            if limit is not None and end - m.ts_start > limit:
                end = m.ts_start + limit
                capped = True
        if end > m.ts_start:
            out.append(Interval(m, m.ts_start, end, capped))
    return out


def norm_area(value: str | None) -> str | None:
    """Normalise an area id or name so "Living Room" matches "living_room"."""
    if value is None:
        return None
    out = "".join(c if c.isalnum() else "_" for c in value.strip().lower())
    while "__" in out:
        out = out.replace("__", "_")
    return out.strip("_") or None


def percentile(values: Iterable[float], q: float) -> float | None:
    """The q-th percentile (0-100) with linear interpolation, or None for no values."""
    data = sorted(values)
    if not data:
        return None
    pos = (len(data) - 1) * q / 100.0
    lo = math.floor(pos)
    hi = min(lo + 1, len(data) - 1)
    return data[lo] + (data[hi] - data[lo]) * (pos - lo)


def position_areas(samples: Sequence[Sample], room_layout: RoomLayout, rooms_module: ModuleType) -> list[str | None]:
    """
    The room each sample's position is in, as Bermuda's Position area sensor would report it.

    Samples are taken in order, per device, through ``rooms.RoomTracker`` (the
    sensor's hysteresis). A sample without a published fix, or after a gap
    longer than ROOM_GAP_RESET, starts the hysteresis over. Returns one area
    id (or None) per sample, in the order given.

    An approximation for recorded samples: the live sensor ran the
    hysteresis on every fix, while the file holds only the fixes the recorder
    kept (it skips samples closer than its minimum interval or inside its
    deadband), so a 3-fix streak here can span more time than it did live.
    """
    trackers: dict[str, tuple[Any, float]] = {}
    out: list[str | None] = [None] * len(samples)
    for i in sorted(range(len(samples)), key=lambda k: samples[k].ts):
        s = samples[i]
        tracker, last = trackers.get(s.device_address, (None, -math.inf))
        if tracker is None:
            tracker = rooms_module.RoomTracker()
        if s.x is None or s.y is None or s.status not in ROOM_STATUSES:
            tracker.reset()
            trackers[s.device_address] = (tracker, s.ts)
            continue
        if s.ts - last > ROOM_GAP_RESET:
            tracker.reset()
        floors = room_layout.rooms_at(s.ts)
        out[i] = tracker.update(floors.get(s.floor_id, ()), s.x, s.y, s.accuracy, s.floor_id).area_id
        trackers[s.device_address] = (tracker, s.ts)
    return out


def scanner_rooms(room_layout: RoomLayout | None, samples: Sequence[Sample]) -> Callable[[str | None], bool | None]:
    """
    Whether an area has a scanner: from the room shapes when they say so, else whether Bermuda's Area ever reported it.

    The fallback works because the Area sensor can only ever be the area of a scanner.
    """
    reported = {norm_area(s.area_id) for s in samples if s.area_id}

    def lookup(area_id: str | None) -> bool | None:
        if not area_id:
            return None
        known = room_layout.has_scanner(area_id) if room_layout is not None else None
        return known if known is not None else norm_area(area_id) in reported

    return lookup


def score(
    samples: Sequence[Sample],
    intervals: Sequence[Interval],
    *,
    config: str = CONFIG_RECORDED,
    settle: float = 0.0,
    rooms: bool = True,
    pos_areas: Sequence[str | None] | None = None,
    has_scanner: Callable[[str | None], bool | None] | None = None,
) -> list[Scored]:
    """
    Compare every sample that falls inside a marker interval (after ``settle`` s) with that marker.

    With ``rooms=False`` (replayed fixes, whose Area and floor are just the
    recorded ones) room and floor correctness are left unscored. With
    ``pos_areas`` (one position room per sample, see :func:`position_areas`)
    the position's room is scored against the marker's area as well, and
    ``has_scanner`` tells whether that area has a scanner.
    """
    out = []
    times = [s.ts for s in samples]
    for iv in intervals:
        t = iv.truth
        lo = bisect.bisect_left(times, iv.start + settle)
        hi = bisect.bisect_right(times, iv.end)
        scanner_room = has_scanner(t.area_id) if has_scanner is not None and t.area_id else None
        for k in range(lo, hi):
            s = samples[k]
            error = inside = room_ok = floor_ok = pos_room_ok = None
            if t.has_position and s.x is not None and s.y is not None:
                error = math.hypot(s.x - t.x, s.y - t.y)
                if s.accuracy is not None:
                    inside = error <= s.accuracy
            if rooms and t.area_id:
                room_ok = norm_area(s.area_id) == norm_area(t.area_id)
            if rooms and t.floor_id is not None and s.floor_id is not None:
                floor_ok = s.floor_id == t.floor_id
            if pos_areas is not None and t.area_id:
                pos_room_ok = norm_area(pos_areas[k]) == norm_area(t.area_id)
            out.append(
                Scored(
                    config,
                    t.label,
                    t.id,
                    s.ts,
                    s.method,
                    s.status,
                    error,
                    inside,
                    room_ok,
                    floor_ok,
                    pos_room_ok,
                    scanner_room,
                )
            )
    return out


def _fraction(flags: Iterable[bool | None]) -> float | None:
    known = [f for f in flags if f is not None]
    if not known:
        return None
    return sum(known) / len(known)


def aggregate(scored: Sequence[Scored], group: str, config: str) -> Stats:
    """Summarise a group of scored samples."""
    errors = [s.error for s in scored if s.error is not None]
    return Stats(
        config=config,
        group=group,
        samples=len(scored),
        fixes=len(errors),
        median=percentile(errors, 50),
        p90=percentile(errors, 90),
        inside=_fraction(s.inside for s in scored),
        room=_fraction(s.room_ok for s in scored),
        floor=_fraction(s.floor_ok for s in scored),
        pos_room=_fraction(s.pos_room_ok for s in scored),
    )


def _group_by(scored: Sequence[Scored], key: Callable[[Scored], str]) -> dict[str, list[Scored]]:
    groups: dict[str, list[Scored]] = {}
    for s in scored:
        groups.setdefault(key(s), []).append(s)
    return groups


def summarize(scored: Sequence[Scored]) -> list[Stats]:
    """Per-marker, per-method and overall stats for each config, in a stable order."""
    out = []
    for config, rows in _group_by(scored, lambda s: s.config).items():
        for label, group in _group_by(rows, lambda s: f"marker {s.marker_id}: {s.label}").items():
            out.append(aggregate(group, label, config))
        for method, group in sorted(_group_by(rows, lambda s: f"method: {s.method or 'none'}").items()):
            out.append(aggregate(group, method, config))
        for flag, label in ((True, "rooms with a scanner"), (False, "rooms without a scanner")):
            group = [s for s in rows if s.scanner_room is flag]
            if group:
                out.append(aggregate(group, label, config))
        out.append(aggregate(rows, "ALL", config))
    return out


# --------------------------------------------------------------------------------------
# Replay
# --------------------------------------------------------------------------------------


def load_trilateration(path: str | Path = TRILAT_PATH) -> ModuleType:
    """Import Bermuda's pure solver module straight from its file, without importing Home Assistant."""
    return _load_module(path, "bermuda_trilateration_offline")


def load_rooms_module(path: str | Path = ROOMS_PATH) -> ModuleType:
    """Import Bermuda's pure room-shape module (rooms.py) straight from its file."""
    return _load_module(path, "bermuda_rooms_offline")


def _load_module(path: str | Path, prefix: str) -> ModuleType:
    key = str(Path(path).resolve())
    if key in _SOLVERS:
        return _SOLVERS[key]
    name = f"{prefix}_{len(_SOLVERS)}"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        msg = f"cannot load the solver from {path}"
        raise ImportError(msg)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses look the module up while the class is built
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[name]
        raise
    _SOLVERS[key] = module
    return module


def replay(
    samples: Sequence[Sample],
    layout: Layout,
    trilat: ModuleType,
    *,
    use_lsq: bool,
    n_att: float = DEFAULT_N_ATT,
    v_max: float = DEFAULT_V_MAX,
    min_anchors: int | None = None,
    sigma0: float | None = None,
    floor_gate: bool = True,
    smooth: bool = False,
    range_source: str = RANGE_RSSI,
) -> list[Sample]:
    """
    Re-solve each sample from its stored ranges and return copies with the new fix.

    ``range_source`` picks the recorded distance (``rssi``) or the
    alternative hist_distance estimate (``hist``); ranges without the chosen
    value are skipped. Ranges from scanners missing in ``layout`` are skipped. With
    ``floor_gate``, only scanners on the sample's recorded floor are used
    (when both floors are known). Each sample is solved with the solver's
    ``solve_ranges`` and its ``DEFAULT_PARAMS``, exactly as Bermuda solves
    live, except that ``use_lsq`` (and ``min_anchors`` / ``sigma0`` when
    given) override them. The previous replayed fix warm-starts LM under the
    solver's own warm-start rule; ``smooth`` applies Bermuda's display EMA.
    """
    if not hasattr(trilat, "solve_ranges"):
        msg = "this trilateration.py is too old to replay (it has no solve_ranges); use the one next to this script"
        raise ImportError(msg)
    overrides: dict[str, Any] = {"use_lsq": use_lsq}
    if min_anchors is not None:
        overrides["min_anchors"] = min_anchors
    if sigma0 is not None:
        overrides["sigma0"] = sigma0
    params = replace(trilat.DEFAULT_PARAMS, **overrides)
    prev: dict[str, tuple[float, Any]] = {}
    smooth_state: dict[str, Any] = {}
    out = []
    for s in sorted(samples, key=lambda s: s.ts):
        obs = []
        for rng in s.ranges:
            address, distance, age, weight = rng[:4]
            if range_source == RANGE_HIST:
                distance = rng[5] if len(rng) > 5 else None
                if distance is None:
                    continue
            pos = layout.position(address, s.ts)
            if pos is None:
                continue
            ax, ay, afloor = pos
            if floor_gate and s.floor_id is not None and afloor is not None and afloor != s.floor_id:
                continue
            obs.append(trilat.Obs(ax, ay, distance, age, weight))
        last_ts, last_fix = prev.get(s.device_address, (0.0, None))
        fix = trilat.solve_ranges(obs, n_att=n_att, v_max=v_max, params=params, prev=last_fix, prev_age=s.ts - last_ts)
        x, y = fix.x, fix.y
        if x is not None and y is not None:
            prev[s.device_address] = (s.ts, fix)
            if smooth:
                state = trilat.smooth(
                    smooth_state.get(s.device_address),
                    x,
                    y,
                    s.ts,
                    s.floor_id,
                    alpha=params.ema_alpha,
                    reset_after=params.ema_reset_after,
                )
                smooth_state[s.device_address] = state
                x, y = state.x, state.y
        out.append(replace(s, x=x, y=y, accuracy=fix.accuracy, method=fix.method, status=fix.status, anchors=fix.n))
    return out


# --------------------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------------------


def _out(line: str = "") -> None:
    sys.stdout.write(line + "\n")


def _fmt_m(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}"


def _fmt_pct(value: float | None) -> str:
    return "-" if value is None else f"{100 * value:.0f}%"


def _fmt_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def format_table(stats: Sequence[Stats]) -> list[str]:
    """Render stats as aligned text lines. The "pos room ok" column is shown only when room shapes were used."""
    with_rooms = any(s.pos_room is not None for s in stats)
    header = ("config", "group", "samples", "fixes", "median m", "p90 m", "in radius", "room ok", "floor ok")
    if with_rooms:
        header = (*header, "pos room ok")
    rows = [
        (
            s.config,
            s.group,
            str(s.samples),
            str(s.fixes),
            _fmt_m(s.median),
            _fmt_m(s.p90),
            _fmt_pct(s.inside),
            _fmt_pct(s.room),
            _fmt_pct(s.floor),
        )
        + ((_fmt_pct(s.pos_room),) if with_rooms else ())
        for s in stats
    ]
    widths = [max(len(r[i]) for r in [header, *rows]) for i in range(len(header))]

    def line(cells: Sequence[str]) -> str:
        # Text columns left-aligned, numbers right-aligned.
        return "  ".join(
            c.ljust(w) if i < 2 else c.rjust(w) for i, (c, w) in enumerate(zip(cells, widths, strict=True))
        ).rstrip()

    return [line(header), "  ".join("-" * w for w in widths), *(line(r) for r in rows)]


def write_stats_csv(path: str | Path, stats: Sequence[Stats]) -> None:
    """One row per config and group."""
    with Path(path).open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            ["config", "group", "samples", "fixes", "median_m", "p90_m", "inside", "room_ok", "floor_ok", "pos_room_ok"]
        )
        for s in stats:
            writer.writerow(
                [s.config, s.group, s.samples, s.fixes, s.median, s.p90, s.inside, s.room, s.floor, s.pos_room]
            )


def write_samples_csv(path: str | Path, scored: Sequence[Scored]) -> None:
    """One row per scored sample."""
    with Path(path).open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "config",
                "marker_id",
                "label",
                "ts",
                "method",
                "status",
                "error_m",
                "inside",
                "room_ok",
                "floor_ok",
                "pos_room_ok",
                "scanner_room",
            ]
        )
        for s in scored:
            writer.writerow(
                [
                    s.config,
                    s.marker_id,
                    s.label,
                    s.ts,
                    s.method,
                    s.status,
                    s.error,
                    s.inside,
                    s.room_ok,
                    s.floor_ok,
                    s.pos_room_ok,
                    s.scanner_room,
                ]
            )


def print_listing(conn: sqlite3.Connection) -> None:
    """Print recorded devices and markers."""
    _out("Devices (address, name, samples, first, last):")
    for address, name, count, first, last in list_devices(conn):
        _out(f"  {address}  {name or '-'}  {count}  {_fmt_ts(first)}  {_fmt_ts(last)}")
    _out()
    _out("Markers (id, start, end, label, floor, x, y, area, device):")
    for m in load_markers(conn):
        end = _fmt_ts(m.ts_end) if m.ts_end is not None else "open"
        _out(
            f"  {m.id}  {_fmt_ts(m.ts_start)}  {end}  {m.label}  {m.floor_id or '-'}"
            f"  {_fmt_m(m.x)}  {_fmt_m(m.y)}  {m.area_id or '-'}  {m.device_address or 'any'}"
        )


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    """The command-line interface."""
    p = argparse.ArgumentParser(
        description="Evaluate Bermuda position history against ground-truth markers.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("db", help="path to position_history.sqlite")
    p.add_argument("--list", action="store_true", help="list recorded devices and markers, then exit")
    p.add_argument("--device", help="device address or name (needed when several devices are recorded)")
    p.add_argument("--settle", type=float, default=DEFAULT_SETTLE, help="seconds to skip at the start of each marker")
    p.add_argument(
        "--max-open",
        type=float,
        default=DEFAULT_MAX_OPEN,
        help="longest a marker without an end time may last, in seconds (0: until the next marker)",
    )
    p.add_argument("--csv", help="write the summary table to this CSV file")
    p.add_argument("--samples-csv", help="write every scored sample to this CSV file")
    p.add_argument("--quiet-markers", action="store_true", help="print only per-method and overall rows")
    p.add_argument(
        "--rooms",
        help="JSON file of room shapes, overriding those stored in the file (scores the position's room)",
    )
    p.add_argument("--rooms-py", default=str(ROOMS_PATH), help="path to Bermuda's rooms.py")
    r = p.add_argument_group("replay (re-solve from the stored raw ranges)")
    r.add_argument("--replay", action="store_true", help="also re-solve with centroid and with LM (lsq) settings")
    r.add_argument("--trilat", default=str(TRILAT_PATH), help="path to Bermuda's trilateration.py")
    r.add_argument("--layout", help="JSON file of scanner positions, overriding the layout stored in the file")
    r.add_argument("--n-att", type=float, default=DEFAULT_N_ATT, help="attenuation exponent for LM")
    r.add_argument("--v-max", type=float, default=DEFAULT_V_MAX, help="max velocity (m/s) used to age ranges")
    r.add_argument("--min-anchors", type=int, default=None, help="minimum anchors for a fix (solver default if unset)")
    r.add_argument("--sigma0", type=float, default=None, help="LM base range noise in dB (solver default if unset)")
    r.add_argument("--no-floor-gate", action="store_true", help="use scanners on every floor, not just the device's")
    r.add_argument("--smooth", action="store_true", help="apply Bermuda's display EMA to replayed fixes")
    r.add_argument(
        "--range",
        choices=(RANGE_RSSI, RANGE_HIST, "both"),
        default=RANGE_RSSI,
        help="range to re-solve from: the recorded rssi_distance, the hist_distance geometric mean, or both",
    )
    return p


def run(args: argparse.Namespace) -> int:
    """Run the evaluation described by parsed arguments. Returns a process exit code."""
    conn = connect(args.db)
    try:
        if args.list:
            print_listing(conn)
            return 0
        device = resolve_device(conn, args.device)
        samples = load_samples(conn, device)
        markers = load_markers(conn, device)
        intervals = marker_intervals(markers, samples[-1].ts if samples else 0.0, args.max_open)
        name = samples[0].device_name if samples else None
        _out(f"Device {name or '-'} ({device}): {len(samples)} samples, {len(intervals)} marker intervals")
        if not intervals:
            _out("No markers to evaluate against. Record some (see docs/trilateration-walkthrough.md).")
            return 1
        capped = [iv.truth.label for iv in intervals if iv.capped]
        if capped:
            _out(
                f"Note: {len(capped)} marker(s) without an end time were cut off after {args.max_open:.0f} s"
                f" ({', '.join(capped)}). Give markers a duration, or record a 'walking' marker after the last spot."
            )
        room_layout = None
        rooms_module = None
        if args.rooms or _has_room_layout(conn):
            rooms_module = load_rooms_module(args.rooms_py)
            room_layout = load_rooms_json(args.rooms, rooms_module) if args.rooms else load_rooms(conn, rooms_module)
            if not len(room_layout):
                room_layout = None
        has_scanner = scanner_rooms(room_layout, samples) if room_layout is not None else None
        if room_layout is not None:
            without = sorted(
                {iv.truth.area_id for iv in intervals if iv.truth.area_id and has_scanner(iv.truth.area_id) is False}
            )
            _out(
                f"Room shapes: {len(room_layout)} rooms. Marked rooms without a scanner: "
                f"{', '.join(without) if without else 'none'}"
            )

        def room_kwargs(rows: Sequence[Sample]) -> dict[str, Any]:
            if room_layout is None or rooms_module is None:
                return {}
            return {"pos_areas": position_areas(rows, room_layout, rooms_module), "has_scanner": has_scanner}

        scored = score(samples, intervals, config=CONFIG_RECORDED, settle=args.settle, **room_kwargs(samples))
        if args.replay:
            layout = load_layout_json(args.layout) if args.layout else load_layout(conn)
            if not len(layout):
                _out("Replay needs scanner positions: none stored in the file and no --layout given.")
                return 1
            trilat = load_trilateration(args.trilat)
            sources = [RANGE_RSSI, RANGE_HIST] if args.range == "both" else [args.range]
            if RANGE_HIST in sources and not any(len(r) > 5 and r[5] is not None for s in samples for r in s.ranges):
                _out("Note: the file has no hist_distance ranges; skipping --range hist.")
                sources.remove(RANGE_HIST)
            runs = [
                (f"{config}-hist" if source == RANGE_HIST else config, use_lsq, source)
                for source in sources
                for config, use_lsq in ((CONFIG_CENTROID, False), (CONFIG_LSQ, True))
            ]
            for config, use_lsq, source in runs:
                replayed = replay(
                    samples,
                    layout,
                    trilat,
                    use_lsq=use_lsq,
                    n_att=args.n_att,
                    v_max=args.v_max,
                    min_anchors=args.min_anchors,
                    sigma0=args.sigma0,
                    floor_gate=not args.no_floor_gate,
                    smooth=args.smooth,
                    range_source=source,
                )
                scored.extend(
                    score(replayed, intervals, config=config, settle=args.settle, rooms=False, **room_kwargs(replayed))
                )
    finally:
        conn.close()
    stats = summarize(scored)
    shown = [s for s in stats if not (args.quiet_markers and s.group.startswith("marker "))]
    _out()
    for line in format_table(shown):
        _out(line)
    if args.csv:
        write_stats_csv(args.csv, stats)
        _out(f"\nSummary written to {args.csv}")
    if args.samples_csv:
        write_samples_csv(args.samples_csv, scored)
        _out(f"Samples written to {args.samples_csv}")
    return 0


def _has_room_layout(conn: sqlite3.Connection) -> bool:
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return "room_layout" in tables and conn.execute("SELECT 1 FROM room_layout LIMIT 1").fetchone() is not None


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point."""
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except (OSError, ImportError, ValueError, sqlite3.Error) as err:
        sys.stderr.write(f"error: {err}\n")
        return 2


if __name__ == "__main__":
    sys.exit(main())
