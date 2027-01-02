"""
Position history for Bermuda: a small, backend-agnostic recorder.

The coordinator hands each device's position fix (plus the raw per-scanner
ranges it was computed from) to :meth:`PositionHistoryRecorder.record`, which
runs on the event loop and only appends to an in-memory buffer. A periodic
flush hands batches to a :class:`HistoryBackend`, whose I/O never runs on the
event loop. Ground-truth :class:`Marker` records (for the walkthrough
evaluation, see ``scripts/trilat_eval.py``), scanner-layout snapshots and
room shapes go through the same recorder.

The Home Assistant recorder never stores x/y; this module is the opt-in place
for that data. The first backend is :class:`SqliteHistoryBackend` (stdlib
``sqlite3``, a file in the HA config directory); the InfluxDB backend lives in
``history_influx.py``. Both implement :class:`HistoryBackend`. How the
coordinator builds and feeds them from the options is in ``history_wiring.py``.

Threading model of the SQLite backend
-------------------------------------
All sqlite work runs through ``hass.async_add_executor_job``, i.e. HA's shared
executor, rather than a dedicated thread. Writes are rare (one batch every few
seconds) so pool overhead is irrelevant, HA already tracks and drains its
executor on shutdown, and no extra thread needs its own lifecycle. Because a
job may land on any pool thread, the connection is opened with
``check_same_thread=False``; all access is serialised twice over: the recorder
runs at most one flush at a time (an ``asyncio.Lock``), and the store guards
the connection with a ``threading.Lock``.

Backups and removal
-------------------
The SQLite file lives in the HA config folder, so Home Assistant's backups
include it. Around a backup (``backup.py``, HA's backup platform) the recorder
flushes, the backend stops writing and checkpoints the WAL into the main file
(``PRAGMA wal_checkpoint(TRUNCATE)``), so the copy is consistent; writes
resume afterwards. The pause is also kept per Home Assistant instance
(:func:`begin_backup` / :func:`end_backup`), so a SQLite backend started while
a backup runs (eg an options reload) neither opens nor writes its file until
the backup is over. A file whose opening (which may create the file or update
its schema) is already running in the executor when the backup starts cannot
be stopped half-way: the backup waits for it (at most ``BACKUP_OPEN_WAIT``
seconds, without blocking the event loop) before copying, and that backend
writes nothing more until the backup is over. Removing Bermuda deletes the file
(:func:`remove_sqlite_files`); switching history off keeps it.

Ranges storage
--------------
Each sample's ranges are stored as a compact JSON array in the sample row
(``[[scanner_address, distance_m, age_s, weight_mult, rssi, hist_distance_m], ...]``,
trailing nulls trimmed) rather than a normalised child table. One row per sample keeps batched inserts a
single ``executemany`` (no per-row id round-trips), retention a single
``DELETE``, and every row self-contained for the eval script. Per-scanner
analysis is still possible in SQL via SQLite's built-in ``json_each``.
New optional per-range values can be appended to the array without a schema
migration.

File size
---------
Measured: a sample takes about 0.75 KB on disk with 10 ranges and about
2.1 KB with 30 (indexes included). A device that sits still is recorded every
``max_interval`` (2-6 MB per device per day); one that keeps moving every
``min_interval`` (30-90 MB per device per day). With hundreds of devices that
is many GB, so the recorder can be limited to chosen devices (``devices``),
retention deletes old samples, and :class:`SqliteHistoryBackend` caps the
file by deleting the oldest samples once ``max_size_mb`` is reached.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import sqlite3
import threading
import time
from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval

from .const import _LOGGER, _LOGGER_SPAM_LESS, DEFAULT_HISTORY_MAX_SIZE_MB, DOMAIN
from .util import finite_float

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from homeassistant.core import CALLBACK_TYPE

# Recorder defaults. Only the backend, the devices and the SQLite limits are user options.
DEFAULT_FLUSH_INTERVAL = 5.0  # s between periodic flushes
DEFAULT_BATCH_SIZE = 500  # samples per backend write; a full batch also triggers an early flush
DEFAULT_MAX_BUFFER = 20_000  # samples held in memory at most; the oldest are dropped beyond this
DEFAULT_MIN_INTERVAL = 2.0  # s, a device is recorded at most this often
DEFAULT_MAX_INTERVAL = 30.0  # s, ...and at least this often while it keeps reporting
DEFAULT_DEADBAND_M = 0.5  # m, smaller moves (with no state change) are not recorded
DEFAULT_MARKER_TIMEOUT = 5.0  # s record_marker waits for the backend before queueing the marker
DEFAULT_MAX_PENDING_MARKERS = 200  # markers queued for the next flush at most
SHUTDOWN_BUDGET = 5.0  # s async_stop waits for marker writes still in flight (InfluxDB gives all writes as long)
BACKUP_FLUSH_TIMEOUT = 10.0  # s a backup waits for the buffered samples to be written before it starts
BACKUP_MAX_PAUSE = 3600.0  # s writes stay paused for a backup at most, should its end never be signalled
BACKUP_OPEN_WAIT = 30.0  # s a backup, or a stop, waits at most for a history file that is being opened

# What PositionHistoryRecorder.async_record_marker did with a marker.
MARKER_SAVED = "saved"  # written
MARKER_QUEUED = "queued"  # not written yet: it goes out with the next flush
MARKER_FAILED = "failed"  # not stored (refused, the queue is full, or history is not running)

# SQLite backend defaults.
SQLITE_DIRNAME = DOMAIN
SQLITE_FILENAME = "position_history.sqlite"
DEFAULT_RETENTION_DAYS = 7
DEFAULT_MAX_SIZE_MB = float(DEFAULT_HISTORY_MAX_SIZE_MB)  # the oldest samples are deleted once the data reaches this
_SIZE_TRIM_TARGET = 0.9  # ...down to this fraction of the cap
DEFAULT_JOURNAL_SIZE_LIMIT = 16 * 1024 * 1024  # bytes the WAL file is truncated to after a checkpoint
DEFAULT_PURGE_INTERVAL = 3600.0  # s between retention sweeps
DEFAULT_BUSY_TIMEOUT = 2.0  # s sqlite waits on a locked database before giving up for this batch
SCHEMA_VERSION = 1

_SECONDS_PER_DAY = 86400.0

# hass.data key: present (a _BackupPause) while a Home Assistant backup is in progress.
_BACKUP_IN_PROGRESS = f"{DOMAIN}_history_backup"
# hass.data key: the executor jobs opening a SQLite history file right now (a set, absent when empty).
_OPENING = f"{DOMAIN}_history_opening"


class RangeObs(NamedTuple):
    """
    One raw range from one scanner, as fed to the solver.

    A plain ``(scanner_address, distance_m, age_s)`` tuple is accepted wherever
    a RangeObs is expected; the optional fields then take their defaults.
    """

    scanner_address: str
    distance_m: float
    age_s: float
    weight_mult: float = 1.0
    rssi: float | None = None
    # Alternative range estimate (geometric mean of the advert's recent
    # hist_distance values), for the offline rssi_distance-vs-hist comparison.
    hist_distance_m: float | None = None


@dataclass(frozen=True, slots=True)
class PositionSample:
    """One device's position fix at one moment, with the ranges behind it. Primitives only."""

    ts: float  # unix epoch seconds (wall clock)
    device_address: str
    device_name: str | None
    floor_id: str | None
    area_id: str | None  # Bermuda's current Area for the device
    x: float | None
    y: float | None
    accuracy: float | None
    method: str | None
    status: str | None
    anchors: int
    ranges: tuple[tuple, ...] = ()  # RangeObs or plain (scanner_address, distance_m, age_s)


@dataclass(frozen=True, slots=True)
class Marker:
    """
    A ground-truth record: "between ts_start and ts_end, the device was here".

    ``ts_end`` may be None for an open-ended marker; the evaluation then ends
    it at the next marker's start. ``x``/``y`` may be None for a room-only
    marker (``area_id`` set) or for a plain "walking now" break. If
    ``device_address`` is None the marker applies to whichever device is
    being evaluated.
    """

    ts_start: float
    ts_end: float | None
    label: str
    floor_id: str | None
    x: float | None
    y: float | None
    note: str | None = None
    device_address: str | None = None
    area_id: str | None = None  # expected HA area id, for room correctness


@dataclass(frozen=True, slots=True)
class LayoutEntry:
    """
    A scanner's placed position at a moment, so recorded ranges can be re-solved offline.

    Like :class:`RoomEntry`, rows are written as whole snapshots: every placed
    scanner at that moment, all with the same ``ts``, so a scanner missing
    from a later snapshot was removed. A snapshot with no scanners is one
    entry with an empty ``scanner_address``. (Files written before snapshots
    hold only the scanners that changed; see ``layout_snapshots`` in the
    SQLite schema.)
    """

    ts: float
    scanner_address: str
    name: str | None
    x: float
    y: float
    floor_id: str | None


@dataclass(frozen=True, slots=True)
class RoomEntry:
    """
    A room's outline at a moment (CONF_ROOM_POLYGONS), so positions can be scored against rooms offline.

    Rows are written as whole snapshots: every room saved at that moment, all
    with the same ``ts``, so a room missing from a later snapshot was deleted.
    A snapshot with no rooms is one row with an empty ``area_id`` and no points.
    """

    ts: float
    area_id: str
    floor_id: str | None
    points: tuple[tuple[float, float], ...]
    has_scanner: bool | None = None  # whether any scanner is in this area


class HistorySchemaError(Exception):
    """The history database has a schema this version cannot use."""


class HistoryDataError(ValueError):
    """A record could not be stored because of its content. Only that record is lost."""


class WriteResult(NamedTuple):
    """What one :meth:`SqliteHistoryStore.insert_samples` call did besides inserting."""

    purged: int = 0  # samples deleted by retention
    trimmed: int = 0  # oldest samples deleted by the size cap
    rejected: int = 0  # samples of the batch that could not be stored (bad data)


class HistoryBackend(ABC):
    """
    Where position history goes. All methods run on the event loop and must not block it.

    Write methods return True on success and False if nothing was written. A
    False return while :attr:`available` stays True means "transient, try the
    same data again later"; once :attr:`available` is False the backend has
    given up for good (it logs why) and the recorder stops feeding it.
    Backends should not raise; the recorder treats an exception as a lost
    batch (:class:`HistoryDataError` is logged without a traceback). A write
    that is cancelled before it finishes is assumed not to have happened.
    """

    @property
    @abstractmethod
    def available(self) -> bool:
        """True while the backend accepts writes."""

    @abstractmethod
    async def async_start(self) -> bool:
        """Open the backend. Return False (and log) if it cannot be used."""

    @abstractmethod
    async def async_record(self, samples: Sequence[PositionSample]) -> bool:
        """Persist a batch of samples."""

    @abstractmethod
    async def async_record_marker(self, marker: Marker) -> bool:
        """Persist one ground-truth marker."""

    def unwritten(self, samples: Sequence[PositionSample]) -> Sequence[PositionSample]:
        """
        After :meth:`async_record` returned False for ``samples``: those still to be written.

        The recorder puts back only these, so a backend that writes a batch in
        parts can report that some of it was written (or refused, and counted
        in its ``rejected``) before a transient failure. Optional: the default,
        nothing was written, suits a backend that writes a batch all or nothing.
        """
        return samples

    async def async_record_layout(self, entries: Sequence[LayoutEntry]) -> bool:
        """Persist a scanner-layout snapshot. Optional: the default discards it."""
        return True

    async def async_record_rooms(self, entries: Sequence[RoomEntry]) -> bool:
        """Persist room outlines. Optional: the default discards them."""
        return True

    # True for a backend that writes a file in the HA config folder (so into HA's backups).
    local_file = False

    async def async_pre_backup(self) -> None:  # noqa: B027 - an optional hook, deliberately not abstract
        """
        A Home Assistant backup is about to copy the config folder: make the files consistent and stop writing.

        Writes return False (transient) until :meth:`resume`. Must not raise.
        Optional: the default does nothing.
        """

    def resume(self) -> None:  # noqa: B027 - an optional hook, deliberately not abstract
        """The backup is over: write again. Optional: the default does nothing."""

    def begin_shutdown(self) -> None:  # noqa: B027 - an optional hook, deliberately not abstract
        """
        Called just before the final flush in :meth:`PositionHistoryRecorder.async_stop`.

        A backend that retries slow writes (eg over the network) should fail
        fast from now on, so stopping Home Assistant is not held up. Optional:
        the default does nothing.
        """

    @abstractmethod
    async def async_stop(self) -> None:
        """Flush anything pending and release resources."""


def _round_or_none(value: Any, digits: int) -> float | None:
    f = finite_float(value)
    return None if f is None else round(f, digits)


def ranges_to_json(ranges: Iterable[tuple]) -> str:
    """
    Serialise ranges compactly as ``[[address, distance, age, weight, rssi, hist_distance], ...]``.

    Trailing null values are left out of each entry.
    """
    out = []
    for item in ranges:
        r = RangeObs(*item)
        entry = [
            str(r.scanner_address),
            _round_or_none(r.distance_m, 3),
            _round_or_none(r.age_s, 2),
            _round_or_none(r.weight_mult, 3),
            _round_or_none(r.rssi, 1),
            _round_or_none(r.hist_distance_m, 3),
        ]
        while len(entry) > 3 and entry[-1] is None:
            entry.pop()
        out.append(entry)
    return json.dumps(out, separators=(",", ":"), allow_nan=False)


def ranges_from_json(text: str | None) -> tuple[RangeObs, ...]:
    """Inverse of :func:`ranges_to_json`. Malformed entries are skipped."""
    if not text:
        return ()
    out = []
    for item in json.loads(text):
        if not isinstance(item, list) or len(item) < 3 or item[1] is None:
            continue
        weight = item[3] if len(item) > 3 and item[3] is not None else 1.0
        rssi = item[4] if len(item) > 4 else None
        hist = item[5] if len(item) > 5 else None
        age = item[2] if item[2] is not None else 0.0
        out.append(RangeObs(item[0], item[1], age, weight, rssi, hist))
    return tuple(out)


def default_sqlite_path(hass: HomeAssistant) -> str:
    """The default history file: ``<config>/bermuda/position_history.sqlite``."""
    return hass.config.path(SQLITE_DIRNAME, SQLITE_FILENAME)


def remove_sqlite_files(path: str | Path) -> list[Path]:
    """
    Delete the history file at ``path`` and its ``-wal`` and ``-shm`` files. Blocking: run it in an executor.

    Only those exact files: never the folder or anything else in it. Returns
    the files deleted; a missing one is skipped, and OSError is raised as is.
    """
    base = Path(path)
    removed = []
    for candidate in (base, base.with_name(base.name + "-wal"), base.with_name(base.name + "-shm")):
        if candidate.is_file():
            candidate.unlink()
            removed.append(candidate)
    return removed


# --------------------------------------------------------------------------------------
# SQLite backend
# --------------------------------------------------------------------------------------

_SCHEMA_V1 = (
    "CREATE TABLE schema_version (version INTEGER NOT NULL)",
    """CREATE TABLE samples (
        id INTEGER PRIMARY KEY,
        ts REAL NOT NULL,
        device_address TEXT NOT NULL,
        device_name TEXT,
        floor_id TEXT,
        area_id TEXT,
        x REAL,
        y REAL,
        accuracy REAL,
        method TEXT,
        status TEXT,
        anchors INTEGER NOT NULL DEFAULT 0,
        ranges TEXT NOT NULL DEFAULT '[]'
    )""",
    "CREATE INDEX idx_samples_device_ts ON samples (device_address, ts)",
    "CREATE INDEX idx_samples_ts ON samples (ts)",
    """CREATE TABLE markers (
        id INTEGER PRIMARY KEY,
        ts_start REAL NOT NULL,
        ts_end REAL,
        label TEXT NOT NULL,
        floor_id TEXT,
        x REAL,
        y REAL,
        note TEXT,
        device_address TEXT,
        area_id TEXT
    )""",
    "CREATE INDEX idx_markers_ts ON markers (ts_start)",
    """CREATE TABLE scanner_layout (
        id INTEGER PRIMARY KEY,
        ts REAL NOT NULL,
        scanner_address TEXT NOT NULL,
        name TEXT,
        x REAL NOT NULL,
        y REAL NOT NULL,
        floor_id TEXT
    )""",
    "CREATE INDEX idx_layout_scanner_ts ON scanner_layout (scanner_address, ts)",
)

# Tables added after version 1 that older Bermuda versions can simply ignore. Created if
# missing on every open, so adding one needs no schema version bump (and files stay
# readable by older versions).
_ADDITIVE_TABLES = (
    """CREATE TABLE IF NOT EXISTS room_layout (
        id INTEGER PRIMARY KEY,
        ts REAL NOT NULL,
        area_id TEXT NOT NULL,
        floor_id TEXT,
        points TEXT NOT NULL,
        has_scanner INTEGER
    )""",
    "CREATE INDEX IF NOT EXISTS idx_room_layout_area_ts ON room_layout (area_id, ts)",
    # The times of whole scanner-layout snapshots (see LayoutEntry). scanner_layout rows at
    # such a time are the complete layout then; rows at any other time (written by older
    # versions, which recorded only the scanners that changed) update the layout before them.
    "CREATE TABLE IF NOT EXISTS layout_snapshots (ts REAL PRIMARY KEY)",
)

# Upgrades from version N to N+1, keyed by N. Each is a sequence of SQL statements.
_MIGRATIONS: dict[int, tuple[str, ...]] = {}

_INSERT_SAMPLE = (
    "INSERT INTO samples (ts, device_address, device_name, floor_id, area_id, x, y, accuracy,"
    " method, status, anchors, ranges) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"
)
# Errors caused by one row's content (NOT NULL, unsupported bind type). They never mean the file is broken.
_ROW_ERRORS = (sqlite3.IntegrityError, sqlite3.InterfaceError, sqlite3.ProgrammingError)


def _sample_row(s: PositionSample) -> tuple:
    """A sample as an insert row. Raises TypeError/ValueError for unusable content."""
    if not isinstance(s.device_address, str) or not s.device_address:
        msg = f"device_address must be a non-empty string, not {s.device_address!r}"
        raise TypeError(msg)
    ts = finite_float(s.ts)
    if ts is None:
        msg = f"ts must be a finite number, not {s.ts!r}"
        raise ValueError(msg)
    return (
        ts,
        s.device_address,
        s.device_name,
        s.floor_id,
        s.area_id,
        finite_float(s.x),
        finite_float(s.y),
        finite_float(s.accuracy),
        s.method,
        s.status,
        int(s.anchors or 0),
        ranges_to_json(s.ranges),
    )


class SqliteHistoryStore:
    """
    Blocking sqlite3 access. Every method does I/O: call them only from an executor.

    Safe to call from any thread: the connection is shared across threads and
    guarded by a lock.
    """

    def __init__(
        self,
        path: str | Path,
        busy_timeout: float = DEFAULT_BUSY_TIMEOUT,
        max_bytes: int | None = None,
    ) -> None:
        self.path = Path(path)
        self._busy_timeout = busy_timeout
        self._max_bytes = max_bytes if max_bytes and max_bytes > 0 else None
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.Lock()

    @property
    def is_open(self) -> bool:
        return self._conn is not None

    def open(self) -> None:
        """Create the folder and file if needed, set pragmas and make sure the schema is current."""
        with self._lock:
            if self._conn is not None:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                self.path,
                timeout=self._busy_timeout,
                check_same_thread=False,
                isolation_level=None,  # autocommit; transactions are explicit
            )
            try:
                # auto_vacuum only takes effect before the first table exists.
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
                conn.execute("PRAGMA journal_mode=WAL").fetchone()
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute(f"PRAGMA journal_size_limit={DEFAULT_JOURNAL_SIZE_LIMIT}").fetchone()
                self._ensure_schema(conn)
            except BaseException:
                conn.close()
                raise
            self._conn = conn

    @staticmethod
    def _schema_plan(conn: sqlite3.Connection) -> list[tuple[str, tuple]]:
        """Return the statements that bring the schema to SCHEMA_VERSION, or raise HistorySchemaError."""
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        set_version = "INSERT INTO schema_version (version) VALUES (?)"
        if "schema_version" not in tables:
            if tables & {"samples", "markers", "scanner_layout"}:
                msg = "tables exist but schema_version is missing"
                raise HistorySchemaError(msg)
            return (
                [(stmt, ()) for stmt in _SCHEMA_V1]
                + [(set_version, (SCHEMA_VERSION,))]
                + [(stmt, ()) for stmt in _ADDITIVE_TABLES]
            )
        row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
        version = row[0] if row and row[0] is not None else 0
        if version > SCHEMA_VERSION:
            msg = f"schema version {version} is newer than supported version {SCHEMA_VERSION}"
            raise HistorySchemaError(msg)
        plan: list[tuple[str, tuple]] = []
        while version < SCHEMA_VERSION:
            if version not in _MIGRATIONS:
                msg = f"no upgrade path from schema version {version}"
                raise HistorySchemaError(msg)
            plan.extend((stmt, ()) for stmt in _MIGRATIONS[version])
            version += 1
            plan.extend([("DELETE FROM schema_version", ()), (set_version, (version,))])
        return plan + [(stmt, ()) for stmt in _ADDITIVE_TABLES]

    @classmethod
    def _ensure_schema(cls, conn: sqlite3.Connection) -> None:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for stmt, params in cls._schema_plan(conn):
                conn.execute(stmt, params)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    def _write(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        """Run ``fn`` in one transaction."""
        with self._lock:
            conn = self._conn
            if conn is None:
                msg = "history database is not open"
                raise sqlite3.OperationalError(msg)
            conn.execute("BEGIN IMMEDIATE")
            try:
                result = fn(conn)
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
            return result

    def insert_samples(self, samples: Sequence[PositionSample], purge_before: float | None = None) -> WriteResult:
        """
        Insert a batch; delete samples older than ``purge_before`` (if given) and trim to the size cap.

        A sample whose content cannot be stored is skipped and counted in
        ``rejected``; the rest of the batch is still written.
        """
        rows = []
        rejected = 0
        for s in samples:
            try:
                rows.append(_sample_row(s))
            except (TypeError, ValueError, AttributeError):
                rejected += 1

        def txn(conn: sqlite3.Connection) -> WriteResult:
            bad = rejected
            conn.execute("SAVEPOINT batch")
            try:
                conn.executemany(_INSERT_SAMPLE, rows)
            except _ROW_ERRORS:
                # Some row is unusable: undo the partial batch and insert row by row, skipping the bad ones.
                conn.execute("ROLLBACK TO batch")
                for row in rows:
                    try:
                        conn.execute(_INSERT_SAMPLE, row)
                    except _ROW_ERRORS:
                        bad += 1
            conn.execute("RELEASE batch")
            purged = 0
            if purge_before is not None:
                purged = conn.execute("DELETE FROM samples WHERE ts < ?", (purge_before,)).rowcount
            return WriteResult(purged, self._trim_to_size(conn), bad)

        # Insert, purge and trim share one transaction, so a failure never
        # half-applies a batch (which the recorder would then write twice on retry).
        result = self._write(txn)
        if result.purged or result.trimmed:
            self._vacuum()
        return result

    def _trim_to_size(self, conn: sqlite3.Connection) -> int:
        """If the file's data exceeds the size cap, delete the oldest samples down to 90% of it."""
        if self._max_bytes is None:
            return 0
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        free = conn.execute("PRAGMA freelist_count").fetchone()[0]
        used = (pages - free) * page_size
        if used <= self._max_bytes:
            return 0
        lo, hi = conn.execute("SELECT MIN(id), MAX(id) FROM samples").fetchone()
        if lo is None:
            return 0
        # Rows are inserted oldest first, so ids approximate age; the id range approximates the row count.
        rows = hi - lo + 1
        drop = max(1, math.ceil(rows * (1.0 - _SIZE_TRIM_TARGET * self._max_bytes / used)))
        return conn.execute("DELETE FROM samples WHERE id < ?", (lo + drop,)).rowcount

    def insert_marker(self, marker: Marker) -> None:
        row = (
            marker.ts_start,
            marker.ts_end,
            marker.label,
            marker.floor_id,
            finite_float(marker.x),
            finite_float(marker.y),
            marker.note,
            marker.device_address,
            marker.area_id,
        )
        self._write(
            lambda conn: conn.execute(
                "INSERT INTO markers (ts_start, ts_end, label, floor_id, x, y, note, device_address, area_id)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                row,
            )
        )

    def insert_layout(self, entries: Sequence[LayoutEntry]) -> None:
        """Insert layout snapshots (each distinct ``ts`` is one) and mark their times as snapshots."""
        rows = [(e.ts, e.scanner_address, e.name, e.x, e.y, e.floor_id) for e in entries if e.scanner_address]
        stamps = [(ts,) for ts in sorted({e.ts for e in entries})]

        def txn(conn: sqlite3.Connection) -> None:
            conn.executemany(
                "INSERT INTO scanner_layout (ts, scanner_address, name, x, y, floor_id) VALUES (?,?,?,?,?,?)",
                rows,
            )
            conn.executemany("INSERT OR IGNORE INTO layout_snapshots (ts) VALUES (?)", stamps)

        self._write(txn)

    def insert_rooms(self, entries: Sequence[RoomEntry]) -> None:
        rows = [
            (
                e.ts,
                e.area_id,
                e.floor_id,
                json.dumps([[float(x), float(y)] for x, y in e.points], separators=(",", ":")),
                None if e.has_scanner is None else int(bool(e.has_scanner)),
            )
            for e in entries
        ]
        self._write(
            lambda conn: conn.executemany(
                "INSERT INTO room_layout (ts, area_id, floor_id, points, has_scanner) VALUES (?,?,?,?,?)",
                rows,
            )
        )

    def purge(self, before: float) -> int:
        """Delete samples older than ``before`` (epoch s) and return the space to the file system."""
        deleted = self._write(lambda conn: conn.execute("DELETE FROM samples WHERE ts < ?", (before,)).rowcount)
        if deleted:
            self._vacuum()
        return deleted

    def checkpoint(self) -> tuple[int, int, int] | None:
        """
        Move everything in the WAL into the main file and empty the WAL (a TRUNCATE checkpoint).

        Returns SQLite's ``(busy, wal pages, pages checkpointed)``, or None if the file is not open.
        """
        with self._lock:
            if self._conn is None:
                return None
            row = self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            return (int(row[0]), int(row[1]), int(row[2]))

    def _vacuum(self) -> None:
        """Best effort: hand freed pages back to the file system (auto_vacuum=INCREMENTAL)."""
        with self._lock:
            if self._conn is not None:
                with contextlib.suppress(sqlite3.OperationalError):
                    self._conn.execute("PRAGMA incremental_vacuum").fetchall()

    def close(self) -> None:
        with self._lock:
            conn, self._conn = self._conn, None
            if conn is not None:
                conn.close()


def _is_busy(err: sqlite3.Error) -> bool:
    """True for a transient "database is locked/busy" error."""
    code = getattr(err, "sqlite_errorcode", None)
    if code is not None:
        return (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    text = str(err).lower()
    return "locked" in text or "busy" in text


@dataclass
class _BackupPause:
    """The backup of a Home Assistant instance in progress (``hass.data[_BACKUP_IN_PROGRESS]``)."""

    handle: asyncio.TimerHandle  # ends the pause should the backup's end never be signalled
    sqlite: bool  # a SQLite history was paused for, or started during, this backup


def backup_in_progress(hass: HomeAssistant) -> bool:
    """True between :func:`begin_backup` and :func:`end_backup` (or ``BACKUP_MAX_PAUSE``): SQLite writes wait."""
    return _BACKUP_IN_PROGRESS in hass.data


@callback
def begin_backup(hass: HomeAssistant, *, sqlite: bool = False) -> None:
    """
    A backup is copying the config folder: no SQLite history backend of this hass opens or writes its file.

    Covers backends that did not take part in the backup's preparation (one
    started during the backup, or not started yet). Ends with
    :func:`end_backup`, or by itself after ``BACKUP_MAX_PAUSE`` seconds.
    ``sqlite``: the backup paused a SQLite history. Only then (or if one is
    opening or starts during the backup) is a backup that never ends logged:
    with history off or on InfluxDB the pause concerns nothing.
    """
    end_backup(hass)
    hass.data[_BACKUP_IN_PROGRESS] = _BackupPause(
        hass.loop.call_later(BACKUP_MAX_PAUSE, _backup_timed_out, hass),
        sqlite or bool(hass.data.get(_OPENING)),
    )


@callback
def end_backup(hass: HomeAssistant) -> None:
    """The backup is over: SQLite history backends may write again."""
    pause: _BackupPause | None = hass.data.pop(_BACKUP_IN_PROGRESS, None)
    if pause is not None:
        pause.handle.cancel()


async def async_wait_for_opens(hass: HomeAssistant) -> None:
    """
    Wait (at most ``BACKUP_OPEN_WAIT`` s) for the SQLite history files being opened right now.

    Called once :func:`begin_backup` stops new opens: an open already running
    in the executor may create the file or update its schema and cannot be
    interrupted, so the backup waits for it rather than copy a file that is
    being written. Never raises.
    """
    if not (pending := list(hass.data.get(_OPENING, ()))):
        return
    _, late = await asyncio.wait(pending, timeout=BACKUP_OPEN_WAIT)
    if late:
        _LOGGER.warning(
            "Position history: a history file was still being opened %.0f s after a backup started;"
            " the backup goes ahead and may copy it mid-write",
            BACKUP_OPEN_WAIT,
        )


def _note_sqlite_during_backup(hass: HomeAssistant) -> None:
    """A SQLite history starts while a backup is in progress: a backup that never ends concerns it."""
    if (pause := hass.data.get(_BACKUP_IN_PROGRESS)) is not None:
        pause.sqlite = True


@callback
def _backup_timed_out(hass: HomeAssistant) -> None:
    pause: _BackupPause | None = hass.data.pop(_BACKUP_IN_PROGRESS, None)
    if pause is not None and pause.sqlite:
        _LOGGER.warning(
            "Position history: a backup did not end within %.0f s; the history file is written again",
            BACKUP_MAX_PAUSE,
        )


class SqliteHistoryBackend(HistoryBackend):
    """
    Position history in a local SQLite file, written from HA's executor.

    A locked database only skips the current batch (the recorder keeps it and
    retries). A record with unusable content (NOT NULL, unsupported type) is
    skipped on its own. Any other sqlite or file-system error (corrupt file,
    disk full, unreadable path, a schema from a newer Bermuda) is logged once
    and disables history until the next reload; Bermuda itself carries on.

    Samples older than ``retention_days`` are deleted (hourly), and once the
    file's data reaches ``max_size_mb`` the oldest samples are deleted to make
    room. Markers and the scanner layout are never deleted.

    For a Home Assistant backup (:meth:`async_pre_backup`) writes are paused:
    they return False (transient, so the recorder keeps the data) without
    touching the file, until :meth:`resume` or at most ``BACKUP_MAX_PAUSE`` s.
    They are also paused while :func:`backup_in_progress` is True for this
    hass; a backend started then opens its file with its first write after
    the backup. An open that is already running when a backup (or
    :meth:`async_stop`) begins finishes, but nothing is written after it
    until the backup is over (and never after a stop: the file is closed
    again).
    """

    local_file = True

    def __init__(
        self,
        hass: HomeAssistant,
        path: str | Path | None = None,
        *,
        retention_days: float = DEFAULT_RETENTION_DAYS,
        max_size_mb: float | None = DEFAULT_MAX_SIZE_MB,
        purge_interval: float = DEFAULT_PURGE_INTERVAL,
        busy_timeout: float = DEFAULT_BUSY_TIMEOUT,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._hass = hass
        max_bytes = int(max_size_mb * 1024 * 1024) if max_size_mb and max_size_mb > 0 else None
        self._store = SqliteHistoryStore(path or default_sqlite_path(hass), busy_timeout, max_bytes)
        self._max_size_mb = max_size_mb
        self._retention = retention_days * _SECONDS_PER_DAY if retention_days and retention_days > 0 else None
        self._purge_interval = purge_interval
        self._clock = clock
        self._last_purge: float | None = None
        self._available = False
        self._stopping = False  # async_stop has begun: a write that fails from now on is not an error
        self._paused = False  # a backup is copying the file: do not write
        self._open_deferred = False  # started during a backup: open the file with the first write after it
        self._open_lock = asyncio.Lock()
        self._opening: asyncio.Future | None = None  # the executor job opening the file, while it runs
        self._resume_handle: asyncio.TimerHandle | None = None
        self._jobs = 0  # store calls running in the executor
        self._idle = asyncio.Event()  # set while no store call is running
        self._idle.set()
        self.rejected = 0  # samples skipped for bad content
        self.trimmed = 0  # samples deleted by the size cap

    @property
    def path(self) -> Path:
        return self._store.path

    @property
    def available(self) -> bool:
        return self._available

    def _purge_cutoff_if_due(self) -> float | None:
        if self._retention is None:
            return None
        now = self._clock()
        if self._last_purge is not None and now - self._last_purge < self._purge_interval:
            return None
        self._last_purge = now
        return now - self._retention

    async def _disable(self, action: str, err: BaseException) -> None:
        self._available = False
        _LOGGER.error(
            "Position history disabled: could not %s %s (%s: %s). Bermuda carries on without history;"
            " fix or delete the file and reload Bermuda to re-enable it",
            action,
            self._store.path,
            type(err).__name__,
            err,
        )
        with contextlib.suppress(sqlite3.Error, OSError):
            await self._hass.async_add_executor_job(self._store.close)

    async def _open_store(self) -> bool:
        """
        Open the file (in the executor); on failure disable history and return False.

        The open is listed in ``hass.data[_OPENING]`` while it runs, so a
        backup starting meanwhile waits for it (:func:`async_wait_for_opens`).
        If :meth:`async_stop` ran while it was opening, the file is closed
        again and False is returned: nothing is written after a stop.
        """
        opening = self._hass.async_add_executor_job(self._store.open)
        self._opening = opening
        opens: set[asyncio.Future] = self._hass.data.setdefault(_OPENING, set())
        opens.add(opening)
        opening.add_done_callback(self._open_done)
        try:
            await opening
        except (sqlite3.Error, OSError, HistorySchemaError) as err:
            self._open_deferred = False
            await self._disable("open", err)
            return False
        finally:
            self._opening = None
        self._open_deferred = False
        if self._stopping:
            # async_stop closed the store while it was being opened (maybe before the open got
            # the connection): close it again, so the file is not left open after the stop.
            with contextlib.suppress(sqlite3.Error, OSError):
                await self._hass.async_add_executor_job(self._store.close)
            _LOGGER.debug("Position history: %s was opened during a stop; closed again", self._store.path)
            return False
        _LOGGER.debug("Position history: recording to %s", self._store.path)
        return True

    def _open_done(self, opening: asyncio.Future) -> None:
        opens = self._hass.data.get(_OPENING)
        if opens is not None:
            opens.discard(opening)
            if not opens:
                del self._hass.data[_OPENING]

    async def _open_deferred_store(self) -> bool:
        """
        Started during a backup, which is now over: open the file first (once, for every caller).

        False if nothing may be written now: the open failed, or a stop or a
        new backup began while the file was opening (the recorder keeps the
        data for after the backup).
        """
        async with self._open_lock:
            if self._open_deferred and not await self._open_store():
                return False
        return self._available and not self.paused

    async def _run(self, action: str, func: Callable[..., Any], *args: Any) -> tuple[bool, Any]:
        """Run a store call in the executor, turning sqlite/OS errors into a (False, None) result."""
        if not self._available or self.paused:
            # Paused for a backup: transient, the recorder keeps the data for later.
            return False, None
        self._jobs += 1
        self._idle.clear()
        try:
            if self._open_deferred and not await self._open_deferred_store():
                return False, None
            result = await self._hass.async_add_executor_job(func, *args)
        except _ROW_ERRORS as err:
            # The record's content, not the file: lose only this record, keep history running.
            msg = f"could not {action} {self._store.path}: {type(err).__name__}: {err}"
            raise HistoryDataError(msg) from err
        except (sqlite3.Error, OSError) as err:
            if self._stopping:
                # A write that was already queued when async_stop closed the file: the recorder
                # accounts for what it carried, so this is not a broken database.
                _LOGGER.debug("Position history: could not %s %s while stopping: %s", action, self._store.path, err)
                return False, None
            if isinstance(err, sqlite3.Error) and _is_busy(err):
                _LOGGER_SPAM_LESS.warning(
                    f"history_busy_{self._store.path}",
                    "Position history: database %s is busy (%s); will retry",
                    self._store.path,
                    err,
                )
                return False, None
            await self._disable(action, err)
            return False, None
        finally:
            self._jobs -= 1
            if not self._jobs:
                self._idle.set()
        return True, result

    @property
    def paused(self) -> bool:
        """True while writes are paused for a backup (this backend's own pause, or any backup of this hass)."""
        return self._paused or backup_in_progress(self._hass)

    async def async_pre_backup(self) -> None:
        """Stop writing, wait for a write in progress, then checkpoint the WAL into the main file."""
        self._paused = True
        if self._resume_handle is not None:
            self._resume_handle.cancel()
        self._resume_handle = self._hass.loop.call_later(BACKUP_MAX_PAUSE, self._resume_after_timeout)
        await self._idle.wait()
        if not self._store.is_open:
            return
        try:
            result = await self._hass.async_add_executor_job(self._store.checkpoint)
        except (sqlite3.Error, OSError) as err:
            # The backup still goes ahead: with writes paused, the file and its WAL do not change.
            _LOGGER.warning("Position history: could not checkpoint %s before a backup: %s", self._store.path, err)
            return
        if result is not None and result[0]:
            _LOGGER.debug("Position history: %s was busy; the backup includes its WAL file", self._store.path)
        else:
            _LOGGER.debug("Position history: %s checkpointed for a backup; writes paused", self._store.path)

    def resume(self) -> None:
        """Write again after a backup."""
        if self._resume_handle is not None:
            self._resume_handle.cancel()
            self._resume_handle = None
        if self._paused:
            self._paused = False
            _LOGGER.debug("Position history: writes to %s resumed after the backup", self._store.path)

    def _resume_after_timeout(self) -> None:
        self._resume_handle = None
        if self._paused:
            _LOGGER.warning(
                "Position history: writes to %s were paused for a backup that did not end within %.0f s; writing again",
                self._store.path,
                BACKUP_MAX_PAUSE,
            )
            self._paused = False

    async def async_start(self) -> bool:
        if self._store.is_open:
            return self._available
        self._stopping = False
        _note_sqlite_during_backup(self._hass)
        if backup_in_progress(self._hass):
            # Opening may create the file or update its schema: not while a backup copies it.
            self._open_deferred = True
            self._available = True
            _LOGGER.debug("Position history: a backup is in progress; %s is opened after it", self._store.path)
            return True
        if not await self._open_store():
            return False
        self._available = True
        cutoff = self._purge_cutoff_if_due()
        if cutoff is not None:
            # Refused while a backup that began during the open runs: purge with a write after it.
            ok, _ = await self._run("purge", self._store.purge, cutoff)
            if not ok:
                self._last_purge = None
        return self._available

    async def async_record(self, samples: Sequence[PositionSample]) -> bool:
        if not samples:
            return self._available
        cutoff = self._purge_cutoff_if_due()
        ok, result = await self._run("write samples to", self._store.insert_samples, list(samples), cutoff)
        if not ok:
            if cutoff is not None:
                self._last_purge = None  # try the purge again with the next batch
            return False
        if result.rejected:
            self.rejected += result.rejected
            _LOGGER_SPAM_LESS.warning(
                f"history_rejected_{self._store.path}",
                "Position history: skipped samples that could not be stored (%d so far)",
                self.rejected,
            )
        if result.trimmed:
            self.trimmed += result.trimmed
            _LOGGER_SPAM_LESS.warning(
                f"history_trimmed_{self._store.path}",
                "Position history: %s reached its %.0f MB limit; deleting the oldest samples (%d so far)."
                " Record fewer devices or lower the retention to keep more history",
                self._store.path,
                self._max_size_mb,
                self.trimmed,
            )
        return True

    async def async_record_marker(self, marker: Marker) -> bool:
        ok, _ = await self._run("write a marker to", self._store.insert_marker, marker)
        return ok

    async def async_record_layout(self, entries: Sequence[LayoutEntry]) -> bool:
        if not entries:
            return self._available
        ok, _ = await self._run("write the scanner layout to", self._store.insert_layout, list(entries))
        return ok

    async def async_record_rooms(self, entries: Sequence[RoomEntry]) -> bool:
        if not entries:
            return self._available
        ok, _ = await self._run("write the room shapes to", self._store.insert_rooms, list(entries))
        return ok

    async def async_stop(self) -> None:
        self._available = False
        self._stopping = True
        self._open_deferred = False
        self.resume()  # drops the timer; nothing more is written anyway
        if (opening := self._opening) is not None:
            # The file is being opened: let that finish, so it is closed below (and not left open).
            await asyncio.wait([opening], timeout=BACKUP_OPEN_WAIT)
        try:
            await self._hass.async_add_executor_job(self._store.close)
        except (sqlite3.Error, OSError) as err:  # pragma: no cover - closing a broken handle
            _LOGGER.debug("Position history: error closing %s: %s", self._store.path, err)


# --------------------------------------------------------------------------------------
# Recorder front-end
# --------------------------------------------------------------------------------------


class PositionHistoryRecorder:
    """
    Buffer position samples on the event loop and hand them to a backend in batches.

    :meth:`record` is cheap and synchronous, meant for the coordinator's update
    loop. It applies a per-device rate limit: a device is recorded at most
    every ``min_interval`` seconds, and then only if its fix moved at least
    ``deadband_m``, its floor/area/status/method changed, or ``max_interval``
    passed since its last recorded sample. Buffered samples are flushed every
    ``flush_interval`` seconds, or early once ``batch_size`` are waiting. If
    the backend stalls, at most ``max_buffer`` samples are held and the oldest
    are dropped (with a rate-limited warning). ``devices`` (addresses, any
    case) limits recording to those devices; None records every device.

    Shutdown safety: a batch write runs in its own task that the flush only
    waits on, so cancelling a flush (as Home Assistant does to background
    tasks when it stops) never cancels a write half-way. The next flush, or
    :meth:`async_stop`, waits for that write and puts the batch back if it
    did not succeed.

    Markers: :meth:`async_record_marker` never waits for a flush in progress
    and waits at most ``marker_timeout`` seconds for the backend; a marker
    that is not written by then is queued (at most ``max_pending_markers``)
    and written first by the next flush. :meth:`async_stop` waits up to
    ``stop_timeout`` seconds for marker writes still in flight (and writes
    any that failed transiently with the final flush); a marker still not
    written after that is logged as dropped, by label.

    Samples a backend reports as rejected (its ``rejected`` counter; bad
    content, or a chunk the server refused) are counted as dropped, not
    written; the rest of their batch still counts as written.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        backend: HistoryBackend,
        *,
        flush_interval: float = DEFAULT_FLUSH_INTERVAL,
        batch_size: int = DEFAULT_BATCH_SIZE,
        max_buffer: int = DEFAULT_MAX_BUFFER,
        min_interval: float = DEFAULT_MIN_INTERVAL,
        max_interval: float = DEFAULT_MAX_INTERVAL,
        deadband_m: float = DEFAULT_DEADBAND_M,
        devices: Iterable[str] | None = None,
        marker_timeout: float = DEFAULT_MARKER_TIMEOUT,
        max_pending_markers: int = DEFAULT_MAX_PENDING_MARKERS,
        stop_timeout: float = SHUTDOWN_BUDGET,
    ) -> None:
        self._hass = hass
        self.backend = backend
        self._flush_interval = flush_interval
        self._batch_size = max(1, int(batch_size))
        self._max_buffer = max(self._batch_size, int(max_buffer))
        self._min_interval = min_interval
        self._max_interval = max_interval
        self._deadband = deadband_m
        self._buffer: deque[PositionSample] = deque()
        self._last: dict[str, PositionSample] = {}
        self._layout: dict[str, tuple] | None = None  # the last snapshot queued
        self._layout_pending: list[LayoutEntry] = []
        self._markers: deque[Marker] = deque()
        self._marker_timeout = marker_timeout
        self._max_pending_markers = max(1, int(max_pending_markers))
        # Marker writes that record_marker started and has not accounted for yet.
        self._marker_tasks: dict[asyncio.Task, Marker] = {}
        # What async_stop made of a marker write it settled, for the record_marker call still waiting on it.
        self._stop_outcomes: dict[asyncio.Task, str] = {}
        self._stop_timeout = stop_timeout
        self._rooms: dict[str, tuple] | None = None  # the last snapshot queued
        self._rooms_pending: list[RoomEntry] = []
        self._flush_lock = asyncio.Lock()
        self._flush_task: asyncio.Task | None = None
        # A batch write whose flush was cancelled while it ran: (write task, batch).
        self._inflight: tuple[asyncio.Task, list[PositionSample]] | None = None
        self._unsub_timer: CALLBACK_TYPE | None = None
        self._running = False
        self._devices: frozenset[str] | None = None
        self.set_devices(devices)
        self.written = 0
        self.dropped = 0
        self.markers_written = 0
        self.markers_dropped = 0

    @property
    def running(self) -> bool:
        """True while samples are being accepted."""
        return self._running and self.backend.available

    @property
    def buffered(self) -> int:
        return len(self._buffer)

    @property
    def pending_markers(self) -> int:
        """Markers waiting for the next flush."""
        return len(self._markers)

    @property
    def stats(self) -> dict[str, Any]:
        """Counters for diagnostics."""
        return {
            "running": self.running,
            "buffered": len(self._buffer),
            "written": self.written,
            "dropped": self.dropped,
            "markers_written": self.markers_written,
            "markers_pending": len(self._markers),
            "markers_dropped": self.markers_dropped,
        }

    @callback
    def set_devices(self, devices: Iterable[str] | None) -> None:
        """Record only these device addresses (any case) from now on; None records every device."""
        self._devices = None if devices is None else frozenset(str(a).lower() for a in devices)

    async def async_start(self) -> bool:
        """Start the backend and the periodic flush. Returns False if the backend is unusable."""
        if self._running:
            return self.running
        if not await self.backend.async_start():
            return False
        self._running = True
        self._unsub_timer = async_track_time_interval(
            self._hass,
            self._on_timer,
            timedelta(seconds=self._flush_interval),
            name="bermuda position history flush",
            cancel_on_shutdown=True,
        )
        return True

    async def async_stop(self) -> None:
        """
        Stop accepting samples, flush everything buffered, then stop the backend.

        Safe when a flush in progress has been cancelled (HA cancels background
        tasks at shutdown): the write it started is waited for, and its batch
        is kept if that write did not succeed. Marker writes still in flight
        (answered "queued") are waited for too, at most ``stop_timeout``
        seconds, before the backend is stopped.
        """
        self._running = False
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None
        self.backend.begin_shutdown()
        task, self._flush_task = self._flush_task, None
        try:
            if task is not None and not task.done():
                # asyncio.wait neither raises the task's CancelledError nor cancels it.
                await asyncio.wait([task])
            await self._wait_marker_tasks()
            await self.async_flush()
            if self._buffer:
                _LOGGER.warning("Position history: %d samples could not be written before shutdown", len(self._buffer))
                self.dropped += len(self._buffer)
                self._buffer.clear()
            if self._markers:
                _LOGGER.warning(
                    "Position history: %d markers could not be written before shutdown: %s",
                    len(self._markers),
                    ", ".join(repr(m.label) for m in self._markers),
                )
                self.markers_dropped += len(self._markers)
                self._markers.clear()
        finally:
            await self.backend.async_stop()

    @staticmethod
    def _changed(sample: PositionSample, prev: PositionSample, deadband: float) -> bool:
        """True if the fix moved at least ``deadband`` or its state (status, floor, ...) changed."""
        if (sample.status, sample.method, sample.floor_id, sample.area_id) != (
            prev.status,
            prev.method,
            prev.floor_id,
            prev.area_id,
        ):
            return True
        if sample.x is None or sample.y is None or prev.x is None or prev.y is None:
            return (sample.x is None) != (prev.x is None) or (sample.y is None) != (prev.y is None)
        return math.hypot(sample.x - prev.x, sample.y - prev.y) >= deadband

    def _should_record(self, sample: PositionSample) -> bool:
        prev = self._last.get(sample.device_address)
        if prev is None:
            return True
        elapsed = sample.ts - prev.ts
        if elapsed < 0 or elapsed >= self._max_interval:
            # A backwards wall-clock step starts over from this sample.
            return True
        if elapsed < self._min_interval:
            return False
        return self._changed(sample, prev, self._deadband)

    @callback
    def record(self, sample: PositionSample) -> bool:
        """
        Offer a sample from the event loop. Returns True if it was buffered.

        Never does I/O: at most it schedules a background flush.
        """
        if not self.running or not isinstance(sample.device_address, str):
            return False
        if self._devices is not None and sample.device_address.lower() not in self._devices:
            return False
        if not self._should_record(sample):
            return False
        self._last[sample.device_address] = sample
        if len(self._buffer) >= self._max_buffer:
            self._buffer.popleft()
            self.dropped += 1
            _LOGGER_SPAM_LESS.warning(
                "history_buffer_full",
                "Position history: backend is not keeping up, dropping the oldest buffered samples (%d dropped so far)",
                self.dropped,
            )
        self._buffer.append(sample)
        if len(self._buffer) >= self._batch_size:
            self._schedule_flush()
        return True

    @callback
    def record_layout(self, anchors: Mapping[str, Any], ts: float | None = None) -> bool:
        """
        Offer the whole current scanner layout: ``{address: (x, y, floor_id[, name])}``.

        When anything differs from the last snapshot (a scanner placed, moved,
        renamed or removed, or the first call since start), every placed
        scanner is queued as one snapshot (see :class:`LayoutEntry`), so
        readers can tell removed scanners from unchanged ones, as for
        :meth:`record_rooms`. Scanners without a finite x/y are left out.
        Returns True if a snapshot was queued.
        """
        if not self.running:
            return False
        snapshot: dict[str, tuple] = {}
        for address, value in anchors.items():
            x, y = finite_float(value[0]), finite_float(value[1])
            if x is None or y is None:
                continue
            snapshot[str(address)] = (x, y, value[2], value[3] if len(value) > 3 else None)
        if snapshot == self._layout:
            return False
        self._layout = snapshot
        stamp = time.time() if ts is None else ts
        entries = [
            LayoutEntry(stamp, address, name, x, y, floor_id)
            for address, (x, y, floor_id, name) in sorted(snapshot.items())
        ]
        self._layout_pending.extend(entries or [LayoutEntry(stamp, "", None, 0.0, 0.0, None)])
        return True

    @callback
    def record_rooms(self, rooms: Mapping[str, Any], ts: float | None = None) -> bool:
        """
        Offer all the room shapes: ``{area_id: (floor_id, points[, has_scanner])}``.

        When anything differs from the last snapshot (a room added, changed or
        deleted, or the first call since start), the whole set is queued as one
        snapshot (see :class:`RoomEntry`), so readers can tell deleted rooms
        from unchanged ones. Entries with unreadable or non-finite points are
        left out. Returns True if a snapshot was queued.
        """
        if not self.running:
            return False
        snapshot: dict[str, tuple] = {}
        for area_id, value in rooms.items():
            floor_id, points = value[0], value[1]
            has_scanner = value[2] if len(value) > 2 else None
            try:
                pts = tuple((float(x), float(y)) for x, y in points)
            except (TypeError, ValueError):
                continue
            if not pts or not all(math.isfinite(v) for p in pts for v in p):
                continue
            snapshot[str(area_id)] = (floor_id, pts, has_scanner)
        if snapshot == self._rooms:
            return False
        self._rooms = snapshot
        stamp = time.time() if ts is None else ts
        entries = [RoomEntry(stamp, area_id, *value) for area_id, value in sorted(snapshot.items())]
        self._rooms_pending.extend(entries or [RoomEntry(stamp, "", None, ())])
        return True

    async def _wait_marker_tasks(self) -> None:
        """
        Wait (at most ``stop_timeout`` s) for marker writes in flight; give up on the rest, logging them once.

        A write that finishes unwritten but retryable is queued by
        :meth:`_marker_settled` and goes out with the final flush.
        """
        if pending := [task for task in self._marker_tasks if not task.done()]:
            await asyncio.wait(pending, timeout=self._stop_timeout)
        for task in [task for task in self._marker_tasks if task.done()]:
            self._stop_outcomes[task] = self._marker_settled(task)
        if not self._marker_tasks:
            return
        late, self._marker_tasks = list(self._marker_tasks.values()), {}
        self.markers_dropped += len(late)
        _LOGGER.warning(
            "Position history: %d markers were not written within %.0f s of shutdown and are dropped: %s",
            len(late),
            self._stop_timeout,
            ", ".join(repr(m.label) for m in late),
        )

    async def async_record_marker(self, marker: Marker) -> str:
        """
        Write a ground-truth marker now; returns MARKER_SAVED, MARKER_QUEUED or MARKER_FAILED.

        Answers within ``marker_timeout`` seconds: it does not wait for a
        flush in progress, and a write that fails (transiently) or is still
        running by then leaves the marker queued for the next flush. A marker
        the backend refuses is not queued (it would be refused again).
        """
        if not self.running:
            return MARKER_FAILED
        # A tracked task, so HA waits for it at shutdown; it is never cancelled from here.
        task = self._hass.async_create_task(
            self._call(self.backend.async_record_marker(marker)), "bermuda position history marker", eager_start=True
        )
        self._marker_tasks[task] = marker
        try:
            done, _pending = await asyncio.wait([task], timeout=self._marker_timeout)
        except asyncio.CancelledError:
            task.add_done_callback(self._marker_settled)
            raise
        if not done:
            # Still going: queue it if it ends up not written.
            task.add_done_callback(self._marker_settled)
            return MARKER_QUEUED
        return self._marker_settled(task)

    async def async_pre_backup(self) -> None:
        """
        A Home Assistant backup is starting: write what is buffered, then let the backend pause.

        Only for a backend with a file in the config folder. The flush is
        bounded by ``BACKUP_FLUSH_TIMEOUT`` (a flush cut short loses nothing:
        see the class docstring). Samples and markers recorded during the
        backup wait in the buffer and the marker queue.
        """
        if not self.backend.local_file:
            return
        if self.running:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(BACKUP_FLUSH_TIMEOUT):
                    await self.async_flush()
        await self.backend.async_pre_backup()

    @callback
    def post_backup(self) -> None:
        """The backup is over: the backend writes again, starting with what waited."""
        if not self.backend.local_file:
            return
        self.backend.resume()
        if self.running:
            self._schedule_flush()

    def _marker_settled(self, task: asyncio.Task) -> str:
        """Account for a finished marker write, queueing the marker if it was not written."""
        marker = self._marker_tasks.pop(task, None)
        if marker is None:
            # Already accounted for, by async_stop. It may have settled the write for us: stop
            # can start after the write finished but before async_record_marker resumes. Then it
            # saved, queued (for its final flush) or dropped the marker: answer what it did.
            if (outcome := self._stop_outcomes.pop(task, None)) is not None:
                return outcome
            if task.done() and not task.cancelled() and task.result():
                return MARKER_SAVED
            # Otherwise stop gave up on it (logged as dropped).
            return MARKER_FAILED
        result = None if task.cancelled() else task.result()
        if result:
            self.markers_written += 1
            return MARKER_SAVED
        if result is None and not task.cancelled():
            # The backend refused it (logged): never retry what may be poison data.
            self.markers_dropped += 1
            return MARKER_FAILED
        return self._queue_marker(marker)

    def _queue_marker(self, marker: Marker) -> str:
        if not self.backend.available or len(self._markers) >= self._max_pending_markers:
            self.markers_dropped += 1
            _LOGGER.warning(
                "Position history: marker %r could not be written and cannot be queued (%s)",
                marker.label,
                "history is not running" if not self.backend.available else "too many markers are waiting",
            )
            return MARKER_FAILED
        self._markers.append(marker)
        _LOGGER.info(
            "Position history: marker %r not written yet; it will be written with the next flush", marker.label
        )
        return MARKER_QUEUED

    async def _write_markers(self) -> None:
        """Write the queued markers in order; stop at the first one that fails transiently."""
        while self._markers and self.backend.available:
            marker = self._markers[0]
            result = await self._call(self.backend.async_record_marker(marker))
            if result is False:
                return
            self._markers.popleft()
            if result:
                self.markers_written += 1
            else:
                self.markers_dropped += 1

    @callback
    def _schedule_flush(self) -> None:
        if self._flush_task is None or self._flush_task.done():
            # Not eager: record() must return without running any backend code.
            self._flush_task = self._hass.async_create_background_task(
                self.async_flush(), "bermuda position history flush", eager_start=False
            )

    @callback
    def _on_timer(self, _now: Any) -> None:
        self._schedule_flush()

    async def _call(self, coro: Any) -> bool | None:
        """Await a backend call: its result as a bool, or None if it raised (logged)."""
        try:
            return bool(await coro)
        except HistoryDataError as err:
            _LOGGER_SPAM_LESS.warning("history_data_error", "Position history: record not stored: %s", err)
            return None
        except Exception:  # noqa: BLE001 - a broken backend must never take Bermuda down
            _LOGGER.exception("Position history: backend %s failed", type(self.backend).__name__)
            return None

    def _requeue(self, batch: list[PositionSample]) -> None:
        """Put a batch back at the front of the buffer, keeping the buffer bounded."""
        self._buffer.extendleft(reversed(batch))
        while len(self._buffer) > self._max_buffer:
            self._buffer.popleft()
            self.dropped += 1

    def _backend_rejected(self) -> int:
        rejected = getattr(self.backend, "rejected", 0)
        return rejected if isinstance(rejected, int) else 0

    async def _write_batch(self, batch: list[PositionSample]) -> tuple[bool | None, int, list[PositionSample]]:
        """
        Write a batch: the backend's result (see _call), how many of its samples it rejected, and the unwritten ones.

        The unwritten samples matter only for a False result (see HistoryBackend.unwritten).
        """
        before = self._backend_rejected()
        result = await self._call(self.backend.async_record(batch))
        rejected = min(max(self._backend_rejected() - before, 0), len(batch))
        unwritten = batch
        if result is False:
            try:
                unwritten = list(self.backend.unwritten(batch))
            except Exception:  # noqa: BLE001 - a broken backend must never take Bermuda down
                _LOGGER.exception("Position history: backend %s failed", type(self.backend).__name__)
            if len(unwritten) + rejected > len(batch):
                unwritten, rejected = batch, 0  # inconsistent: assume nothing was written
        return result, rejected, unwritten

    def _settle(self, task: asyncio.Task, batch: list[PositionSample]) -> bool:
        """Account for a finished batch write. Returns True if the batch was written."""
        if task.cancelled():
            # Cancelled inside the backend: assumed not to have happened (see HistoryBackend).
            result, rejected, unwritten = False, 0, batch
        else:
            result, rejected, unwritten = task.result()
        if result:
            self.written += len(batch) - rejected
            self.dropped += rejected
            return True
        if result is None:
            # The backend raised: never retry what may be poison data.
            self.dropped += len(batch)
            return False
        # Transient, possibly after writing (or refusing) part of the batch: account for
        # that part, and retry only the rest on the next flush (unless the backend gave up).
        self.written += len(batch) - rejected - len(unwritten)
        self.dropped += rejected
        if self.backend.available:
            self._requeue(unwritten)
        else:
            self.dropped += len(unwritten)
        return False

    async def _wait_write(self, task: asyncio.Task, batch: list[PositionSample]) -> bool:
        """Wait for a batch write without ever cancelling it; see the class docstring."""
        try:
            if not task.done():
                await asyncio.wait([task])
        except asyncio.CancelledError:
            # This flush was cancelled; the write carries on and is settled by the next flush or async_stop.
            self._inflight = (task, batch)
            raise
        self._inflight = None
        return self._settle(task, batch)

    async def _write_layout(self) -> None:
        pending, self._layout_pending = self._layout_pending, []
        try:
            result = await self._call(self.backend.async_record_layout(pending))
        except asyncio.CancelledError:
            # Possibly written twice later; a snapshot written twice is harmless.
            self._layout_pending = pending + self._layout_pending
            raise
        if result or not self.backend.available:
            return
        if result is False:
            self._layout_pending = pending + self._layout_pending
            return
        # The write raised: forget the last snapshot so the next record_layout() queues it again.
        self._layout = None

    async def _write_rooms(self) -> None:
        pending, self._rooms_pending = self._rooms_pending, []
        try:
            result = await self._call(self.backend.async_record_rooms(pending))
        except asyncio.CancelledError:
            self._rooms_pending = pending + self._rooms_pending
            raise
        if result or not self.backend.available:
            return
        if result is False:
            self._rooms_pending = pending + self._rooms_pending
            return
        # The write raised: forget the last snapshot so the next record_rooms() queues it again.
        self._rooms = None

    async def async_flush(self) -> int:
        """Write everything buffered, in batches. Returns the number of samples written."""
        async with self._flush_lock:
            before = self.written
            if self._inflight is not None:
                await self._wait_write(*self._inflight)
            if self._markers and self.backend.available:
                await self._write_markers()
            if self._layout_pending and self.backend.available:
                await self._write_layout()
            if self._rooms_pending and self.backend.available:
                await self._write_rooms()
            while self._buffer and self.backend.available:
                batch = [self._buffer.popleft() for _ in range(min(self._batch_size, len(self._buffer)))]
                # A tracked (not background) task: HA waits for these at shutdown instead of cancelling them.
                task = self._hass.async_create_task(
                    self._write_batch(batch), "bermuda position history write", eager_start=True
                )
                if not await self._wait_write(task, batch):
                    break
            if not self.backend.available:
                self.dropped += len(self._buffer)
                self._buffer.clear()
                self.markers_dropped += len(self._markers)
                self._markers.clear()
            return self.written - before
