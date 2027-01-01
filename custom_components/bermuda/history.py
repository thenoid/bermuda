"""
Position history for Bermuda: a small, backend-agnostic recorder.

The coordinator hands each device's position fix (plus the raw per-scanner
ranges it was computed from) to :meth:`PositionHistoryRecorder.record`, which
runs on the event loop and only appends to an in-memory buffer. A periodic
flush hands batches to a :class:`HistoryBackend`, whose I/O never runs on the
event loop. Ground-truth :class:`Marker` records (for the walkthrough
evaluation, see ``scripts/trilat_eval.py``) and scanner-layout snapshots go
through the same recorder.

The Home Assistant recorder never stores x/y; this module is the opt-in place
for that data. The first backend is :class:`SqliteHistoryBackend` (stdlib
``sqlite3``, a file in the HA config directory). Other backends (InfluxDB) only
need to implement :class:`HistoryBackend`.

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

Ranges storage
--------------
Each sample's ranges are stored as a compact JSON array in the sample row
(``[[scanner_address, distance_m, age_s, weight_mult, rssi], ...]``) rather
than a normalised child table. One row per sample keeps batched inserts a
single ``executemany`` (no per-row id round-trips), retention a single
``DELETE``, and every row self-contained for the eval script. Per-scanner
analysis is still possible in SQL via SQLite's built-in ``json_each``.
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

from .const import _LOGGER, _LOGGER_SPAM_LESS, DOMAIN

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from homeassistant.core import CALLBACK_TYPE

# Recorder defaults. These become user options in a later wave.
DEFAULT_FLUSH_INTERVAL = 5.0  # s between periodic flushes
DEFAULT_BATCH_SIZE = 500  # samples per backend write; a full batch also triggers an early flush
DEFAULT_MAX_BUFFER = 20_000  # samples held in memory at most; the oldest are dropped beyond this
DEFAULT_MIN_INTERVAL = 2.0  # s, a device is recorded at most this often
DEFAULT_MAX_INTERVAL = 30.0  # s, ...and at least this often while it keeps reporting
DEFAULT_DEADBAND_M = 0.5  # m, smaller moves (with no state change) are not recorded

# SQLite backend defaults.
SQLITE_DIRNAME = DOMAIN
SQLITE_FILENAME = "position_history.sqlite"
DEFAULT_RETENTION_DAYS = 14
DEFAULT_PURGE_INTERVAL = 3600.0  # s between retention sweeps
DEFAULT_BUSY_TIMEOUT = 2.0  # s sqlite waits on a locked database before giving up for this batch
SCHEMA_VERSION = 1

_SECONDS_PER_DAY = 86400.0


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
    """A scanner's placed position at a moment, so recorded ranges can be re-solved offline."""

    ts: float
    scanner_address: str
    name: str | None
    x: float
    y: float
    floor_id: str | None


class HistorySchemaError(Exception):
    """The history database has a schema this version cannot use."""


class HistoryBackend(ABC):
    """
    Where position history goes. All methods run on the event loop and must not block it.

    Write methods return True on success and False if nothing was written. A
    False return while :attr:`available` stays True means "transient, try the
    same data again later"; once :attr:`available` is False the backend has
    given up for good (it logs why) and the recorder stops feeding it.
    Backends should not raise; the recorder treats an exception as a lost
    batch.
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

    async def async_record_layout(self, entries: Sequence[LayoutEntry]) -> bool:
        """Persist a scanner-layout snapshot. Optional: the default discards it."""
        return True

    @abstractmethod
    async def async_stop(self) -> None:
        """Flush anything pending and release resources."""


def _finite_or_none(value: Any) -> float | None:
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _round_or_none(value: Any, digits: int) -> float | None:
    f = _finite_or_none(value)
    return None if f is None else round(f, digits)


def ranges_to_json(ranges: Iterable[tuple]) -> str:
    """Serialise ranges compactly as ``[[address, distance, age, weight, rssi], ...]``."""
    out = []
    for item in ranges:
        r = RangeObs(*item)
        out.append(
            [
                str(r.scanner_address),
                _round_or_none(r.distance_m, 3),
                _round_or_none(r.age_s, 2),
                _round_or_none(r.weight_mult, 3),
                _round_or_none(r.rssi, 1),
            ]
        )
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
        age = item[2] if item[2] is not None else 0.0
        out.append(RangeObs(item[0], item[1], age, weight, rssi))
    return tuple(out)


def default_sqlite_path(hass: HomeAssistant) -> str:
    """The default history file: ``<config>/bermuda/position_history.sqlite``."""
    return hass.config.path(SQLITE_DIRNAME, SQLITE_FILENAME)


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

# Upgrades from version N to N+1, keyed by N. Each is a sequence of SQL statements.
_MIGRATIONS: dict[int, tuple[str, ...]] = {}


class SqliteHistoryStore:
    """
    Blocking sqlite3 access. Every method does I/O: call them only from an executor.

    Safe to call from any thread: the connection is shared across threads and
    guarded by a lock.
    """

    def __init__(self, path: str | Path, busy_timeout: float = DEFAULT_BUSY_TIMEOUT) -> None:
        self.path = Path(path)
        self._busy_timeout = busy_timeout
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
            return [(stmt, ()) for stmt in _SCHEMA_V1] + [(set_version, (SCHEMA_VERSION,))]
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
        return plan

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
                raise sqlite3.ProgrammingError(msg)
            conn.execute("BEGIN IMMEDIATE")
            try:
                result = fn(conn)
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
            return result

    def insert_samples(self, samples: Sequence[PositionSample], purge_before: float | None = None) -> int:
        """Insert a batch and, if ``purge_before`` is given, delete samples older than it. Returns rows purged."""
        rows = [
            (
                s.ts,
                s.device_address,
                s.device_name,
                s.floor_id,
                s.area_id,
                _finite_or_none(s.x),
                _finite_or_none(s.y),
                _finite_or_none(s.accuracy),
                s.method,
                s.status,
                int(s.anchors or 0),
                ranges_to_json(s.ranges),
            )
            for s in samples
        ]

        def txn(conn: sqlite3.Connection) -> int:
            conn.executemany(
                "INSERT INTO samples (ts, device_address, device_name, floor_id, area_id, x, y, accuracy,"
                " method, status, anchors, ranges) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                rows,
            )
            if purge_before is None:
                return 0
            return conn.execute("DELETE FROM samples WHERE ts < ?", (purge_before,)).rowcount

        # Insert and purge share one transaction, so a failure never half-applies
        # a batch (which the recorder would then write twice on retry).
        deleted = self._write(txn)
        if deleted:
            self._vacuum()
        return deleted

    def insert_marker(self, marker: Marker) -> None:
        row = (
            marker.ts_start,
            marker.ts_end,
            marker.label,
            marker.floor_id,
            _finite_or_none(marker.x),
            _finite_or_none(marker.y),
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
        rows = [(e.ts, e.scanner_address, e.name, e.x, e.y, e.floor_id) for e in entries]
        self._write(
            lambda conn: conn.executemany(
                "INSERT INTO scanner_layout (ts, scanner_address, name, x, y, floor_id) VALUES (?,?,?,?,?,?)",
                rows,
            )
        )

    def purge(self, before: float) -> int:
        """Delete samples older than ``before`` (epoch s) and return the space to the file system."""
        deleted = self._write(lambda conn: conn.execute("DELETE FROM samples WHERE ts < ?", (before,)).rowcount)
        if deleted:
            self._vacuum()
        return deleted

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


class SqliteHistoryBackend(HistoryBackend):
    """
    Position history in a local SQLite file, written from HA's executor.

    A locked database only skips the current batch (the recorder keeps it and
    retries). Any other sqlite or file-system error (corrupt file, disk full,
    unreadable path, a schema from a newer Bermuda) is logged once and
    disables history until the next reload; Bermuda itself carries on.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        path: str | Path | None = None,
        *,
        retention_days: float = DEFAULT_RETENTION_DAYS,
        purge_interval: float = DEFAULT_PURGE_INTERVAL,
        busy_timeout: float = DEFAULT_BUSY_TIMEOUT,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._hass = hass
        self._store = SqliteHistoryStore(path or default_sqlite_path(hass), busy_timeout)
        self._retention = retention_days * _SECONDS_PER_DAY if retention_days and retention_days > 0 else None
        self._purge_interval = purge_interval
        self._clock = clock
        self._last_purge: float | None = None
        self._available = False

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

    async def _run(self, action: str, func: Callable[..., Any], *args: Any) -> tuple[bool, Any]:
        """Run a store call in the executor, turning sqlite/OS errors into a (False, None) result."""
        if not self._available:
            return False, None
        try:
            result = await self._hass.async_add_executor_job(func, *args)
        except sqlite3.Error as err:
            if _is_busy(err):
                _LOGGER_SPAM_LESS.warning(
                    f"history_busy_{self._store.path}",
                    "Position history: database %s is busy (%s); will retry",
                    self._store.path,
                    err,
                )
                return False, None
            await self._disable(action, err)
            return False, None
        except OSError as err:
            await self._disable(action, err)
            return False, None
        return True, result

    async def async_start(self) -> bool:
        if self._store.is_open:
            return self._available
        try:
            await self._hass.async_add_executor_job(self._store.open)
        except (sqlite3.Error, OSError, HistorySchemaError) as err:
            await self._disable("open", err)
            return False
        self._available = True
        _LOGGER.debug("Position history: recording to %s", self._store.path)
        cutoff = self._purge_cutoff_if_due()
        if cutoff is not None:
            await self._run("purge", self._store.purge, cutoff)
        return self._available

    async def async_record(self, samples: Sequence[PositionSample]) -> bool:
        if not samples:
            return self._available
        cutoff = self._purge_cutoff_if_due()
        ok, _purged = await self._run("write samples to", self._store.insert_samples, list(samples), cutoff)
        if not ok and cutoff is not None:
            self._last_purge = None  # try the purge again with the next batch
        return ok

    async def async_record_marker(self, marker: Marker) -> bool:
        ok, _ = await self._run("write a marker to", self._store.insert_marker, marker)
        return ok

    async def async_record_layout(self, entries: Sequence[LayoutEntry]) -> bool:
        if not entries:
            return self._available
        ok, _ = await self._run("write the scanner layout to", self._store.insert_layout, list(entries))
        return ok

    async def async_stop(self) -> None:
        self._available = False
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
    are dropped (with a rate-limited warning).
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
        self._layout: dict[str, tuple] = {}
        self._layout_pending: list[LayoutEntry] = []
        self._flush_lock = asyncio.Lock()
        self._flush_task: asyncio.Task | None = None
        self._unsub_timer: CALLBACK_TYPE | None = None
        self._running = False
        self.written = 0
        self.dropped = 0

    @property
    def running(self) -> bool:
        """True while samples are being accepted."""
        return self._running and self.backend.available

    @property
    def buffered(self) -> int:
        return len(self._buffer)

    @property
    def stats(self) -> dict[str, Any]:
        """Counters for diagnostics."""
        return {
            "running": self.running,
            "buffered": len(self._buffer),
            "written": self.written,
            "dropped": self.dropped,
        }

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
        """Stop accepting samples, flush everything buffered, then stop the backend."""
        self._running = False
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None
        if self._flush_task is not None and not self._flush_task.done():
            await self._flush_task
        self._flush_task = None
        await self.async_flush()
        if self._buffer:
            _LOGGER.warning("Position history: %d samples could not be written before shutdown", len(self._buffer))
            self.dropped += len(self._buffer)
            self._buffer.clear()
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
        if not self.running or not self._should_record(sample):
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
        Offer the current scanner layout: ``{address: (x, y, floor_id[, name])}``.

        Only scanners whose position changed since the last call are queued.
        Returns True if anything was queued.
        """
        if not self.running:
            return False
        stamp = time.time() if ts is None else ts
        queued = False
        for address, value in anchors.items():
            x, y, floor_id = value[0], value[1], value[2]
            name = value[3] if len(value) > 3 else None
            key = (x, y, floor_id, name)
            if self._layout.get(address) == key or _finite_or_none(x) is None or _finite_or_none(y) is None:
                continue
            self._layout[address] = key
            self._layout_pending.append(LayoutEntry(stamp, address, name, float(x), float(y), floor_id))
            queued = True
        return queued

    async def async_record_marker(self, marker: Marker) -> bool:
        """Write a ground-truth marker now (not buffered). Returns True once it is stored."""
        if not self.running:
            return False
        async with self._flush_lock:
            return bool(await self._call(self.backend.async_record_marker(marker)))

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
        except Exception:  # noqa: BLE001 - a broken backend must never take Bermuda down
            _LOGGER.exception("Position history: backend %s failed", type(self.backend).__name__)
            return None

    async def async_flush(self) -> int:
        """Write everything buffered, in batches. Returns the number of samples written."""
        written = 0
        async with self._flush_lock:
            if self._layout_pending and self.backend.available:
                pending, self._layout_pending = self._layout_pending, []
                if await self._call(self.backend.async_record_layout(pending)) is False and self.backend.available:
                    self._layout_pending = pending + self._layout_pending
            while self._buffer and self.backend.available:
                batch = [self._buffer.popleft() for _ in range(min(self._batch_size, len(self._buffer)))]
                result = await self._call(self.backend.async_record(batch))
                if result:
                    written += len(batch)
                    continue
                if result is False and self.backend.available:
                    # Transient: keep the batch at the front and retry on the next flush.
                    self._buffer.extendleft(reversed(batch))
                    while len(self._buffer) > self._max_buffer:
                        self._buffer.popleft()
                        self.dropped += 1
                else:
                    # The backend raised (never retry what may be poison data) or gave up.
                    self.dropped += len(batch)
                break
            if not self.backend.available and self._buffer:
                self.dropped += len(self._buffer)
                self._buffer.clear()
        self.written += written
        return written
