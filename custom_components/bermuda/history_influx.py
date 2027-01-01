"""
InfluxDB backend for Bermuda's position history.

Writes line protocol to the InfluxDB v2 write API (``POST /api/v2/write``,
``Authorization: Token ...``), which InfluxDB 2.x and 3.x both serve, using
Home Assistant's shared aiohttp session. No client library is needed.

Measurements (all timestamps in ms):

``bermuda_position``
    tags ``device`` (address), ``name``, ``floor``, ``method``, ``status``;
    fields ``x``, ``y``, ``accuracy`` (m), ``anchors`` (int), ``area`` (area id).
``bermuda_range``
    one point per scanner behind a fix: tags ``device``, ``scanner``; fields
    ``distance``, ``age``, ``weight``, ``rssi``, ``hist_distance``.
``bermuda_marker``
    tags ``label``, ``floor``, ``area``, ``device``; fields ``text`` (the
    label again, handy for Grafana annotations), ``x``, ``y``, ``note``,
    ``duration_s``. The point's time is the marker's start.
``bermuda_scanner``
    the scanner layout: tags ``scanner``, ``name``, ``floor``; fields ``x``, ``y``.
    Written as whole snapshots: every placed scanner, at the same time, each
    time the layout changes (a scanner missing from the latest one was removed).
    An empty layout writes no point, so removing every scanner position is not
    visible here; only the SQLite backend records that.
``bermuda_check``
    one point (field ``ok``) each time the options flow checks the settings.

Empty or missing tags and fields are left out. InfluxDB overwrites a point
that has the same measurement, tags and time, so writing a batch again after
a partial failure never duplicates data: retries are safe.

Failures:

* a timeout, a network error, HTTP 408, 429 or 5xx is retried in place with a
  short backoff; if it keeps failing the batch is handed back to the recorder
  (which keeps it and tries again at the next flush, dropping the oldest
  samples with a rate-limited warning if its buffer fills up);
* HTTP 401/403 (bad token), 404 (unknown org or bucket), a redirect (3xx)
  and TLS errors disable the backend with one clear log message, until
  Bermuda is reloaded. Redirects are never followed: aiohttp would turn a
  302 into a GET to, say, a proxy's sign-in page, whose 2xx would count as
  written while nothing is stored, and would send a 307/308's body to a
  host nobody configured. The settings check reports where the server
  redirects to, so the final URL can be entered instead;
* any other 4xx means the data itself was refused: only the request that got
  it is lost. A batch is sent in chunks of whole samples, so the other chunks
  of the batch are still written and only the samples of the refused chunk
  are counted as rejected. The status decides, even if the reply's body
  cannot be read (eg it times out);
* if a chunk fails transiently after earlier chunks of the batch were written
  or refused, only that chunk and the ones after it are handed back
  (:meth:`InfluxHistoryBackend.unwritten`): a refused chunk is never sent again.

Markers are written with a single short request (no in-place retries), so
``record_marker`` answers within a few seconds; the recorder queues a marker
that could not be written and sends it with the next flush.

Once Home Assistant is stopping (:meth:`InfluxHistoryBackend.begin_shutdown`)
nothing is retried any more, and all writes together get at most
``SHUTDOWN_BUDGET`` seconds, a request already in flight (or a retry already
waiting) included; whatever is not written by then is dropped by the recorder
with a log line.

The token is never logged, and log messages show the URL without any
credentials or query string. A URL with a user name or password is refused
(the token is the only credential; aiohttp refuses to send both).
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from enum import Enum
from typing import TYPE_CHECKING, Any, NamedTuple

import aiohttp
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from yarl import URL

from .const import _LOGGER, _LOGGER_SPAM_LESS
from .history import (
    SHUTDOWN_BUDGET,
    HistoryBackend,
    HistoryDataError,
    LayoutEntry,
    Marker,
    PositionSample,
    RangeObs,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from homeassistant.core import HomeAssistant

MEASUREMENT_POSITION = "bermuda_position"
MEASUREMENT_RANGE = "bermuda_range"
MEASUREMENT_MARKER = "bermuda_marker"
MEASUREMENT_LAYOUT = "bermuda_scanner"

WRITE_PATH = "/api/v2/write"
DEFAULT_TIMEOUT = 10.0  # s per request
SHUTDOWN_TIMEOUT = 5.0  # s per request once Home Assistant is stopping (no retries then)
# SHUTDOWN_BUDGET (from history.py): s all writes together may take once Home Assistant is stopping.
MARKER_TIMEOUT = 3.0  # s for a marker's single request
DEFAULT_RETRY_DELAYS: tuple[float, ...] = (1.0, 4.0)  # s to wait before the 2nd and 3rd attempt
DEFAULT_MAX_LINES = 5000  # lines per request, as InfluxDB recommends

# Config-flow validation results (translation keys under options.error).
ERROR_INVALID_URL = "influx_invalid_url"
ERROR_CANNOT_CONNECT = "influx_cannot_connect"
ERROR_INVALID_AUTH = "influx_invalid_auth"
ERROR_NOT_FOUND = "influx_not_found"
ERROR_SSL = "influx_ssl"
ERROR_ORG_REQUIRED = "influx_org_required"
ERROR_BUCKET_REQUIRED = "influx_bucket_required"
ERROR_TOKEN_REQUIRED = "influx_token_required"  # noqa: S105 - a translation key, not a token
ERROR_REJECTED = "influx_rejected"
ERROR_REDIRECT = "influx_redirect"
ERROR_URL_CREDENTIALS = "influx_url_credentials"
ERROR_TOKEN_NEW_SERVER = "influx_token_new_server"  # noqa: S105 - a translation key, not a token

# The point the config-flow check writes (see async_validate_influx).
MEASUREMENT_CHECK = "bermuda_check"

# Escaping, as in the official client libraries.
_ESCAPE_MEASUREMENT = str.maketrans({"\\": "\\\\", ",": r"\,", " ": r"\ ", "\n": r"\n", "\r": r"\r", "\t": r"\t"})
_ESCAPE_KEY = str.maketrans({"\\": "\\\\", ",": r"\,", "=": r"\=", " ": r"\ ", "\n": r"\n", "\r": r"\r", "\t": r"\t"})
_ESCAPE_STRING = str.maketrans({"\\": "\\\\", '"': r"\"", "\n": r"\n", "\r": r"\r"})


def escape_measurement(value: str) -> str:
    """Escape a measurement name for line protocol."""
    return value.translate(_ESCAPE_MEASUREMENT)


def escape_key(value: str) -> str:
    """Escape a tag key, tag value or field key for line protocol."""
    return value.translate(_ESCAPE_KEY)


def format_field(value: Any) -> str | None:
    """A field value in line protocol, or None if it cannot be written (None, NaN, inf)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return f"{value}i"
    if isinstance(value, float):
        return repr(value) if math.isfinite(value) else None
    return '"' + str(value).translate(_ESCAPE_STRING) + '"'


def _rounded(value: Any, digits: int) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return round(number, digits) if math.isfinite(number) else None


def _timestamp_ms(ts: Any) -> int:
    number = _rounded(ts, 3)
    if number is None:
        msg = f"timestamp must be a finite number, not {ts!r}"
        raise HistoryDataError(msg)
    return round(number * 1000)


def format_line(measurement: str, tags: Mapping[str, Any], fields: Mapping[str, Any], ts: float) -> str | None:
    """
    One point in line protocol, or None if it has no writable field.

    Tags that are None or empty are left out (InfluxDB refuses empty tag
    values); tags are sorted by key, as InfluxDB prefers.
    """
    field_parts = []
    for key, value in fields.items():
        encoded = format_field(value)
        if encoded is not None:
            field_parts.append(f"{escape_key(key)}={encoded}")
    if not field_parts:
        return None
    tag_parts = "".join(
        f",{escape_key(key)}={escape_key(str(value))}"
        for key, value in sorted(tags.items())
        if value is not None and str(value) != ""
    )
    return f"{escape_measurement(measurement)}{tag_parts} {','.join(field_parts)} {_timestamp_ms(ts)}"


def sample_lines(sample: PositionSample) -> list[str]:
    """The ``bermuda_position`` point and one ``bermuda_range`` point per range of a sample."""
    if not isinstance(sample.device_address, str) or not sample.device_address:
        msg = f"device_address must be a non-empty string, not {sample.device_address!r}"
        raise HistoryDataError(msg)
    lines = []
    position = format_line(
        MEASUREMENT_POSITION,
        {
            "device": sample.device_address,
            "name": sample.device_name,
            "floor": sample.floor_id,
            "method": sample.method,
            "status": sample.status,
        },
        {
            "x": _rounded(sample.x, 3),
            "y": _rounded(sample.y, 3),
            "accuracy": _rounded(sample.accuracy, 3),
            "anchors": int(sample.anchors or 0),
            "area": sample.area_id,
        },
        sample.ts,
    )
    if position is not None:
        lines.append(position)
    for item in sample.ranges:
        r = RangeObs(*item)
        line = format_line(
            MEASUREMENT_RANGE,
            {"device": sample.device_address, "scanner": r.scanner_address},
            {
                "distance": _rounded(r.distance_m, 3),
                "age": _rounded(r.age_s, 2),
                "weight": _rounded(r.weight_mult, 3),
                "rssi": _rounded(r.rssi, 1),
                "hist_distance": _rounded(r.hist_distance_m, 3),
            },
            sample.ts,
        )
        if line is not None:
            lines.append(line)
    return lines


def marker_line(marker: Marker) -> str:
    """The ``bermuda_marker`` point for a marker (it always has at least the ``text`` field)."""
    duration = None
    if marker.ts_end is not None:
        duration = _rounded(float(marker.ts_end) - float(marker.ts_start), 3)
    line = format_line(
        MEASUREMENT_MARKER,
        {"label": marker.label, "floor": marker.floor_id, "area": marker.area_id, "device": marker.device_address},
        {
            "text": str(marker.label),
            "x": _rounded(marker.x, 3),
            "y": _rounded(marker.y, 3),
            "note": marker.note or None,
            "duration_s": duration,
        },
        marker.ts_start,
    )
    if line is None:  # pragma: no cover - "text" is always present
        msg = "marker has no fields"
        raise HistoryDataError(msg)
    return line


def layout_lines(entries: Iterable[LayoutEntry]) -> list[str]:
    """
    One ``bermuda_scanner`` point per placed scanner.

    Entries come as whole snapshots (all points of one share a time, see
    LayoutEntry); the marker entry of an empty snapshot has no point.
    """
    lines = []
    for entry in entries:
        if not entry.scanner_address:
            continue
        line = format_line(
            MEASUREMENT_LAYOUT,
            {"scanner": entry.scanner_address, "name": entry.name, "floor": entry.floor_id},
            {"x": _rounded(entry.x, 3), "y": _rounded(entry.y, 3)},
            entry.ts,
        )
        if line is not None:
            lines.append(line)
    return lines


def safe_url(url: str) -> str:
    """The URL for log messages: no user, password, query or fragment."""
    try:
        return str(URL(url).with_user(None).with_query(None).with_fragment(None))
    except (TypeError, ValueError):
        return "<invalid url>"


def write_url(url: str) -> str:
    """The write endpoint under a base URL (which may have a path prefix, eg behind a proxy)."""
    return str(URL(url.strip()).with_query(None).with_fragment(None)).rstrip("/") + WRITE_PATH


def url_error(url: Any) -> str | None:
    """
    Why ``url`` cannot be the InfluxDB address (an ``ERROR_*`` key), or None if it can.

    It must be an absolute http(s) URL with a host, and without a user name or
    password: the token is the only credential, and aiohttp refuses a request
    that has both (it raises ValueError).
    """
    if not isinstance(url, str) or not url.strip():
        return ERROR_INVALID_URL
    try:
        parsed = URL(url.strip())
    except (TypeError, ValueError):
        return ERROR_INVALID_URL
    if parsed.scheme not in ("http", "https") or not parsed.host:
        return ERROR_INVALID_URL
    if parsed.user is not None or parsed.password is not None:
        return ERROR_URL_CREDENTIALS
    return None


def is_valid_url(url: Any) -> bool:
    """True for an absolute http(s) URL with a host and no user name or password."""
    return url_error(url) is None


def server_origin(url: Any) -> tuple[str, str, int | None] | None:
    """``(scheme, host, port)`` of a URL, the port filled in for http(s); None if it has none (eg empty)."""
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        parsed = URL(url.strip())
    except (TypeError, ValueError):
        return None
    if not parsed.is_absolute() or not parsed.host:
        return None
    return (parsed.scheme.lower(), parsed.host.lower(), parsed.port)


def redirect_target(request_url: str, location: str | None) -> str:
    """
    Where a redirect points, for a log line or the options form: no credentials or query.

    A relative ``Location`` is resolved against the request's URL, and the
    write path is taken off, so a redirect to InfluxDB's own write endpoint
    shows the base URL to enter instead.
    """
    if not location:
        return "no address given"
    try:
        target = URL(request_url).join(URL(location))
    except (TypeError, ValueError):
        return "an invalid address"
    return safe_url(str(target)).removesuffix(WRITE_PATH)


class _Outcome(Enum):
    OK = "ok"
    RETRY = "retry"  # transient: timeout, network error, 408, 429, 5xx
    FATAL = "fatal"  # the backend has been disabled (auth, not found, TLS)
    BAD_DATA = "bad_data"  # the server refused the data itself


class InfluxHistoryBackend(HistoryBackend):
    """Position history in InfluxDB, over HTTP with Home Assistant's shared aiohttp session."""

    def __init__(
        self,
        hass: HomeAssistant,
        url: str,
        org: str,
        bucket: str,
        token: str,
        *,
        verify_ssl: bool = True,
        timeout: float = DEFAULT_TIMEOUT,
        retry_delays: Sequence[float] = DEFAULT_RETRY_DELAYS,
        max_lines: int = DEFAULT_MAX_LINES,
        shutdown_budget: float = SHUTDOWN_BUDGET,
        marker_timeout: float = MARKER_TIMEOUT,
    ) -> None:
        self._hass = hass
        self._url = url.strip()
        self._log_url = safe_url(self._url)
        self._write_url = write_url(self._url)
        self._params = {"org": org, "bucket": bucket, "precision": "ms"}
        self._bucket = bucket
        # The only place the token lives: never logged, never part of a repr.
        self._headers = {"Authorization": f"Token {token}", "Content-Type": "text/plain; charset=utf-8"}
        self._verify_ssl = verify_ssl
        self._timeout = timeout
        self._retry_delays = tuple(retry_delays)
        self._max_lines = max(1, int(max_lines))
        self._session: aiohttp.ClientSession | None = None
        self._available = False
        self._shutting_down = False
        self._shutdown_budget = shutdown_budget
        self._marker_timeout = marker_timeout
        # Loop time by which every write must be over, once shutting down.
        self._deadline: float | None = None
        # The timeout scopes of the writes in progress, cut short by begin_shutdown().
        self._scopes: set[asyncio.Timeout] = set()
        self.rejected = 0  # samples the server refused, or that could not be encoded
        # After async_record returned False: the samples of that batch still to be written.
        self._unwritten: list[PositionSample] | None = None

    def __repr__(self) -> str:
        """Identify the backend without its token."""
        return f"InfluxHistoryBackend({self._log_url}, bucket={self._bucket!r})"

    @property
    def available(self) -> bool:
        return self._available

    @property
    def url(self) -> str:
        """The server URL without credentials, for diagnostics."""
        return self._log_url

    async def async_start(self) -> bool:
        """Get the shared session. No request is made: the options flow already checked the server."""
        if self._session is None:
            self._session = async_get_clientsession(self._hass, verify_ssl=self._verify_ssl)
        self._available = True
        self._shutting_down = False
        self._deadline = None
        _LOGGER.debug("Position history: recording to InfluxDB at %s, bucket %s", self._log_url, self._bucket)
        return True

    def begin_shutdown(self) -> None:
        """
        Fail fast from now on: no more retries, and every write ends within ``SHUTDOWN_BUDGET`` seconds.

        A request or a retry back-off already in progress is cut short at the
        deadline too, so stopping Home Assistant is never held up for long.
        """
        if self._shutting_down:
            return
        self._shutting_down = True
        self._deadline = self._hass.loop.time() + self._shutdown_budget
        for scope in self._scopes:
            when = scope.when()
            if when is None or when > self._deadline:
                scope.reschedule(self._deadline)

    async def async_stop(self) -> None:
        # The session is Home Assistant's shared one: never close it here.
        self._available = False

    def _disable(self, reason: str) -> None:
        if self._available:
            _LOGGER.error(
                "Position history disabled: InfluxDB at %s %s. Bermuda carries on without history;"
                " fix the settings in Bermuda's options (Position history) to re-enable it",
                self._log_url,
                reason,
            )
        self._available = False

    async def _post_once(self, body: bytes, request_timeout: float | None = None) -> tuple[_Outcome, str]:
        """One write request. Returns the outcome and a short description for the log."""
        assert self._session is not None  # noqa: S101 - set by async_start
        timeout = self._timeout if request_timeout is None else request_timeout
        if self._shutting_down:
            timeout = min(timeout, SHUTDOWN_TIMEOUT)
        status: int | None = None
        detail = ""
        try:
            # asyncio's timeout as well as aiohttp's: it bounds the whole exchange, reply included.
            async with (
                asyncio.timeout(timeout),
                self._session.post(
                    self._write_url,
                    params=self._params,
                    data=body,
                    headers=self._headers,
                    timeout=aiohttp.ClientTimeout(total=timeout),
                    # Never followed: see the module docstring.
                    allow_redirects=False,
                ) as resp,
            ):
                status = resp.status
                if 200 <= status < 300:
                    return _Outcome.OK, ""
                if 300 <= status < 400:
                    # For a redirect, the detail is where it points (see _classify).
                    detail = redirect_target(self._write_url, resp.headers.get("Location"))
                else:
                    try:
                        detail = (await resp.text())[:200]
                    except (aiohttp.ClientError, TimeoutError, UnicodeDecodeError):
                        detail = ""
        except TimeoutError:
            if status is None:
                return _Outcome.RETRY, f"timed out after {timeout:.0f} s"
            # The answer came; only reading its body timed out. The status decides.
        except aiohttp.ClientSSLError as err:
            self._disable(f"failed the TLS/SSL check ({type(err).__name__}); check the URL and 'Verify SSL'")
            return _Outcome.FATAL, ""
        except aiohttp.ClientError as err:
            if status is None:
                return _Outcome.RETRY, f"{type(err).__name__}: {err}"
        except ValueError as err:
            # aiohttp refused to make the request at all (eg a URL with a user name or
            # password next to the token). Only the type: the message could quote a header.
            self._disable(
                f"cannot be written to: the request was refused before it was sent ({type(err).__name__})."
                " Check the URL (no user name or password in it: the token is sent separately)"
            )
            return _Outcome.FATAL, ""
        return self._classify(status, detail)

    def _classify(self, status: int, detail: str) -> tuple[_Outcome, str]:
        """The outcome of a non-2xx response; disables the backend for redirects, auth and not-found errors."""
        if 300 <= status < 400:
            self._disable(
                f"answered with a redirect (HTTP {status} to {detail}). Bermuda does not follow"
                " redirects: enter the final address as the URL"
            )
            return _Outcome.FATAL, ""
        if status in (401, 403):
            self._disable(f"refused the token (HTTP {status}); it needs write access to bucket {self._bucket!r}")
            return _Outcome.FATAL, ""
        if status == 404:
            self._disable(f"does not know this organisation or bucket (HTTP 404: {detail})")
            return _Outcome.FATAL, ""
        if status in _RETRY_STATUSES or status >= 500:
            return _Outcome.RETRY, f"HTTP {status} {detail}".strip()
        return _Outcome.BAD_DATA, f"HTTP {status} {detail}".strip()

    def _chunks(self, groups: Sequence[Sequence[str]]) -> list[tuple[list[str], int]]:
        """
        Pack groups of lines (one group per sample) into chunks of at most ``max_lines`` lines.

        A group is never split, so a refused chunk maps onto whole samples;
        a group longer than ``max_lines`` gets a chunk of its own. Returns
        ``(lines, groups in the chunk)`` pairs.
        """
        chunks: list[tuple[list[str], int]] = []
        lines: list[str] = []
        count = 0
        for group in groups:
            if lines and len(lines) + len(group) > self._max_lines:
                chunks.append((lines, count))
                lines, count = [], 0
            lines.extend(group)
            count += 1
        if lines:
            chunks.append((lines, count))
        return chunks

    async def _write_groups(self, groups: Sequence[Sequence[str]]) -> int | None:
        """
        Write groups of lines in chunks; None once every chunk is written or refused.

        A chunk the server refuses (4xx) is logged and counted in
        :attr:`rejected` (by group), and the remaining chunks are still sent.
        On a transient failure, or once the backend is disabled, returns how
        many groups were done (written or refused) before the chunk that
        failed: only the groups from there on need writing again.
        """
        done = 0
        for lines, count in self._chunks(groups):
            try:
                if not await self._write_chunk("\n".join(lines).encode("utf-8"), len(lines)):
                    return done
            except HistoryDataError as err:
                self.rejected += count
                _LOGGER_SPAM_LESS.warning(
                    f"history_refused_{self._log_url}",
                    "Position history: %s; those %d samples are skipped (%d rejected so far)",
                    err,
                    count,
                    self.rejected,
                )
            done += count
        return None

    def _time_left(self) -> float | None:
        """Seconds left before the shutdown deadline, or None while not shutting down."""
        if self._deadline is None:
            return None
        return self._deadline - self._hass.loop.time()

    async def _write_chunk(
        self, body: bytes, count: int, *, retry: bool = True, request_timeout: float | None = None
    ) -> bool:
        """
        Send one request body, retrying transient failures unless ``retry`` is False or HA is stopping.

        Returns True once written and False if not (transient, or the backend
        was disabled). Raises HistoryDataError if the server refused the data.
        Once shutting down the whole call, retries included, ends by the
        shutdown deadline (see :meth:`begin_shutdown`).
        """
        left = self._time_left()
        if left is not None and left <= 0:
            self._log_shutdown_drop(count)
            return False
        detail = ""
        try:
            async with asyncio.timeout_at(self._deadline) as scope:
                self._scopes.add(scope)
                try:
                    attempt = 0
                    while True:
                        if not self._available:
                            return False
                        outcome, detail = await self._post_once(body, request_timeout)
                        if outcome is _Outcome.OK:
                            return True
                        if outcome is _Outcome.FATAL:
                            return False
                        if outcome is _Outcome.BAD_DATA:
                            msg = f"InfluxDB at {self._log_url} refused {count} lines ({detail})"
                            raise HistoryDataError(msg)
                        # Checked again after every attempt: begin_shutdown() may have run meanwhile.
                        if not retry or self._shutting_down or attempt >= len(self._retry_delays):
                            break
                        await asyncio.sleep(self._retry_delays[attempt])
                        attempt += 1
                finally:
                    self._scopes.discard(scope)
        except TimeoutError:
            # Only the shutdown deadline raises here: request timeouts are handled in _post_once.
            self._log_shutdown_drop(count)
            return False
        _LOGGER_SPAM_LESS.warning(
            f"history_influx_retry_{self._log_url}",
            "Position history: InfluxDB at %s is not accepting writes (%s); will try again",
            self._log_url,
            detail,
        )
        return False

    def _log_shutdown_drop(self, count: int) -> None:
        _LOGGER_SPAM_LESS.warning(
            f"history_influx_shutdown_{self._log_url}",
            "Position history: InfluxDB at %s did not take the last %d lines within %.0f s of shutdown;"
            " they are dropped",
            self._log_url,
            count,
            self._shutdown_budget,
        )

    def unwritten(self, samples: Sequence[PositionSample]) -> Sequence[PositionSample]:
        """The samples of the last batch from the chunk that failed on: never the written or refused ones."""
        return samples if self._unwritten is None else self._unwritten

    async def async_record(self, samples: Sequence[PositionSample]) -> bool:
        self._unwritten = None
        if not self._available:
            return False
        groups: list[list[str]] = []
        grouped: list[PositionSample] = []  # the sample behind each group
        bad = 0
        for sample in samples:
            try:
                lines = sample_lines(sample)
            except (HistoryDataError, TypeError, ValueError, AttributeError):
                bad += 1
                continue
            if lines:
                groups.append(lines)
                grouped.append(sample)
        if bad:
            self.rejected += bad
            _LOGGER_SPAM_LESS.warning(
                f"history_rejected_{self._log_url}",
                "Position history: skipped samples that could not be stored (%d so far)",
                self.rejected,
            )
        if not groups:
            return True
        done = await self._write_groups(groups)
        if done is None:
            return True
        self._unwritten = grouped[done:]
        return False

    async def async_record_marker(self, marker: Marker) -> bool:
        """One short request, never retried here: the recorder queues a marker that was not written."""
        if not self._available:
            return False
        return await self._write_chunk(
            marker_line(marker).encode("utf-8"), 1, retry=False, request_timeout=self._marker_timeout
        )

    async def async_record_layout(self, entries: Sequence[LayoutEntry]) -> bool:
        if not self._available:
            return False
        lines = layout_lines(entries)
        for start in range(0, len(lines), self._max_lines):
            chunk = lines[start : start + self._max_lines]
            # A refused layout raises (the recorder offers those scanners again later).
            if not await self._write_chunk("\n".join(chunk).encode("utf-8"), len(chunk)):
                return False
        return True


class InfluxCheck(NamedTuple):
    """Why the InfluxDB settings cannot be used: an error key (under options.error) and the server's message."""

    error: str
    message: str = ""


def _server_message(text: str) -> str:
    """The ``message`` of an InfluxDB JSON error body, else the body itself; short, on one line."""
    message = text
    try:
        data = json.loads(text)
    except ValueError:
        pass
    else:
        if isinstance(data, dict) and isinstance(data.get("message"), str):
            message = data["message"]
    return " ".join(message.split())[:200]


def check_line(ts: float | None = None) -> str:
    """The one point the settings check writes: ``bermuda_check ok=true``, now."""
    line = format_line(MEASUREMENT_CHECK, {}, {"ok": True}, time.time() if ts is None else ts)
    assert line is not None  # noqa: S101 - the field is always there
    return line


async def async_validate_influx(
    hass: HomeAssistant,
    url: str,
    org: str,
    bucket: str,
    token: str,
    *,
    verify_ssl: bool = True,
    request_timeout: float = DEFAULT_TIMEOUT,
) -> InfluxCheck | None:
    """
    Check the InfluxDB settings by writing one point. Returns None if usable, else why not.

    The check writes a single ``bermuda_check ok=true`` point, exactly as the
    history will be written (same endpoint, org, bucket, token and
    precision), so only a 2xx answer counts as success. An empty write is not
    used because the server answers it with HTTP 400, which cannot be told
    apart from a real refusal (for example InfluxDB 2.x refusing a write that
    names no organisation, which would then refuse every history write).

    The organisation is required: InfluxDB 2.x needs it on every write
    (InfluxDB 3 accepts any value and ignores it). A 400 (or other refusal)
    comes back with the server's own message for the form. A redirect is not
    followed (the history would not follow it either): it comes back as
    ERROR_REDIRECT with where it points, so the final URL can be entered.
    """
    if error := url_error(url):
        return InfluxCheck(error)
    if not str(org or "").strip():
        return InfluxCheck(ERROR_ORG_REQUIRED)
    session = async_get_clientsession(hass, verify_ssl=verify_ssl)
    text = ""
    try:
        async with session.post(
            write_url(url),
            params={"org": org, "bucket": bucket, "precision": "ms"},
            data=check_line().encode("utf-8"),
            headers={"Authorization": f"Token {token}", "Content-Type": "text/plain; charset=utf-8"},
            timeout=aiohttp.ClientTimeout(total=request_timeout),
            allow_redirects=False,
        ) as resp:
            status = resp.status
            if 300 <= status < 400:
                # For a redirect, "text" is where it points (see _check_failure).
                text = redirect_target(write_url(url), resp.headers.get("Location"))
            elif not 200 <= status < 300:
                try:
                    text = await resp.text()
                except (aiohttp.ClientError, TimeoutError, UnicodeDecodeError):
                    text = ""
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        _LOGGER.debug("InfluxDB check of %s failed: %s", safe_url(url), type(err).__name__)
        return InfluxCheck(_request_error(err))
    if 200 <= status < 300:
        return None
    _LOGGER.debug("InfluxDB check of %s: HTTP %s", safe_url(url), status)
    return _check_failure(status, text)


def _request_error(err: BaseException) -> str:
    """The form error for a settings check whose request failed without an answer."""
    if isinstance(err, aiohttp.ClientSSLError):
        return ERROR_SSL
    if isinstance(err, ValueError):
        # aiohttp refused to make the request at all (see InfluxHistoryBackend._post_once).
        return ERROR_INVALID_URL
    return ERROR_CANNOT_CONNECT


def _check_failure(status: int, text: str) -> InfluxCheck:
    """
    Why a non-2xx answer to the settings check means the settings cannot be used.

    ``text`` is the answer's body, or for a redirect (3xx) where it points.
    """
    if 300 <= status < 400:
        return InfluxCheck(ERROR_REDIRECT, f"HTTP {status} to {text}")
    message = _server_message(text) or f"HTTP {status}"
    if 400 <= status < 500 and status not in _VALIDATION_ERRORS and status not in _RETRY_STATUSES:
        # The server refused the write itself: every history write would be refused the same way.
        return InfluxCheck(ERROR_REJECTED, f"HTTP {status}: {message}")
    return InfluxCheck(_VALIDATION_ERRORS.get(status, ERROR_CANNOT_CONNECT), message)


_VALIDATION_ERRORS = {401: ERROR_INVALID_AUTH, 403: ERROR_INVALID_AUTH, 404: ERROR_NOT_FOUND}
# 4xx answers that mean "try again later", not "this data is refused".
_RETRY_STATUSES = frozenset({408, 429})
