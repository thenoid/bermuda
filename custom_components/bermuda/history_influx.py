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

Empty or missing tags and fields are left out. InfluxDB overwrites a point
that has the same measurement, tags and time, so writing a batch again after
a partial failure never duplicates data: retries are safe.

Failures:

* a timeout, a network error, HTTP 429 or 5xx is retried in place with a
  short backoff; if it keeps failing the batch is handed back to the recorder
  (which keeps it and tries again at the next flush, dropping the oldest
  samples with a rate-limited warning if its buffer fills up);
* HTTP 401/403 (bad token), 404 (unknown org or bucket) and TLS errors
  disable the backend with one clear log message, until Bermuda is reloaded;
* any other 4xx means the data itself was refused: only that batch is lost.

The token is never logged, and log messages show the URL without any
credentials or query string.
"""

from __future__ import annotations

import asyncio
import math
from enum import Enum
from typing import TYPE_CHECKING, Any

import aiohttp
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from yarl import URL

from .const import _LOGGER, _LOGGER_SPAM_LESS
from .history import HistoryBackend, HistoryDataError, LayoutEntry, Marker, PositionSample, RangeObs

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
DEFAULT_RETRY_DELAYS: tuple[float, ...] = (1.0, 4.0)  # s to wait before the 2nd and 3rd attempt
DEFAULT_MAX_LINES = 5000  # lines per request, as InfluxDB recommends

# Config-flow validation results (translation keys under options.error).
ERROR_INVALID_URL = "influx_invalid_url"
ERROR_CANNOT_CONNECT = "influx_cannot_connect"
ERROR_INVALID_AUTH = "influx_invalid_auth"
ERROR_NOT_FOUND = "influx_not_found"
ERROR_SSL = "influx_ssl"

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
    """One ``bermuda_scanner`` point per placed scanner."""
    lines = []
    for entry in entries:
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


def is_valid_url(url: Any) -> bool:
    """True for an absolute http(s) URL with a host."""
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parsed = URL(url.strip())
    except (TypeError, ValueError):
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.host)


class _Outcome(Enum):
    OK = "ok"
    RETRY = "retry"  # transient: timeout, network error, 429, 5xx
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
        self.rejected = 0  # lines refused by the server (bad data)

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
        _LOGGER.debug("Position history: recording to InfluxDB at %s, bucket %s", self._log_url, self._bucket)
        return True

    def begin_shutdown(self) -> None:
        self._shutting_down = True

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

    async def _post_once(self, body: bytes) -> tuple[_Outcome, str]:
        """One write request. Returns the outcome and a short description for the log."""
        assert self._session is not None  # noqa: S101 - set by async_start
        timeout = SHUTDOWN_TIMEOUT if self._shutting_down else self._timeout
        try:
            async with self._session.post(
                self._write_url,
                params=self._params,
                data=body,
                headers=self._headers,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                status = resp.status
                if 200 <= status < 300:
                    return _Outcome.OK, ""
                try:
                    detail = (await resp.text())[:200]
                except (aiohttp.ClientError, TimeoutError, UnicodeDecodeError):
                    detail = ""
        except TimeoutError:
            return _Outcome.RETRY, f"timed out after {timeout:.0f} s"
        except aiohttp.ClientSSLError as err:
            self._disable(f"failed the TLS/SSL check ({type(err).__name__}); check the URL and 'Verify SSL'")
            return _Outcome.FATAL, ""
        except aiohttp.ClientError as err:
            return _Outcome.RETRY, f"{type(err).__name__}: {err}"
        return self._classify(status, detail)

    def _classify(self, status: int, detail: str) -> tuple[_Outcome, str]:
        """The outcome of a non-2xx response; disables the backend for auth and not-found errors."""
        if status in (401, 403):
            self._disable(f"refused the token (HTTP {status}); it needs write access to bucket {self._bucket!r}")
            return _Outcome.FATAL, ""
        if status == 404:
            self._disable(f"does not know this organisation or bucket (HTTP 404: {detail})")
            return _Outcome.FATAL, ""
        if status == 429 or status >= 500:
            return _Outcome.RETRY, f"HTTP {status} {detail}".strip()
        return _Outcome.BAD_DATA, f"HTTP {status} {detail}".strip()

    async def _write(self, lines: Sequence[str]) -> bool:
        """Write lines in chunks; True once all are written. Raises HistoryDataError if the data is refused."""
        for start in range(0, len(lines), self._max_lines):
            chunk = lines[start : start + self._max_lines]
            if not await self._write_chunk("\n".join(chunk).encode("utf-8"), len(chunk)):
                return False
        return True

    async def _write_chunk(self, body: bytes, count: int) -> bool:
        attempts = 1 if self._shutting_down else len(self._retry_delays) + 1
        detail = ""
        for attempt in range(attempts):
            if attempt:
                await asyncio.sleep(self._retry_delays[attempt - 1])
            if not self._available:
                return False
            outcome, detail = await self._post_once(body)
            if outcome is _Outcome.OK:
                return True
            if outcome is _Outcome.FATAL:
                return False
            if outcome is _Outcome.BAD_DATA:
                self.rejected += count
                msg = f"InfluxDB at {self._log_url} refused {count} lines ({detail})"
                raise HistoryDataError(msg)
        _LOGGER_SPAM_LESS.warning(
            f"history_influx_retry_{self._log_url}",
            "Position history: InfluxDB at %s is not accepting writes (%s); will try again",
            self._log_url,
            detail,
        )
        return False

    async def async_record(self, samples: Sequence[PositionSample]) -> bool:
        if not self._available:
            return False
        lines: list[str] = []
        bad = 0
        for sample in samples:
            try:
                lines.extend(sample_lines(sample))
            except (HistoryDataError, TypeError, ValueError, AttributeError):
                bad += 1
        if bad:
            self.rejected += bad
            _LOGGER_SPAM_LESS.warning(
                f"history_rejected_{self._log_url}",
                "Position history: skipped samples that could not be stored (%d so far)",
                self.rejected,
            )
        if not lines:
            return True
        return await self._write(lines)

    async def async_record_marker(self, marker: Marker) -> bool:
        if not self._available:
            return False
        return await self._write([marker_line(marker)])

    async def async_record_layout(self, entries: Sequence[LayoutEntry]) -> bool:
        if not self._available:
            return False
        lines = layout_lines(entries)
        return await self._write(lines) if lines else True


async def async_validate_influx(
    hass: HomeAssistant,
    url: str,
    org: str,
    bucket: str,
    token: str,
    *,
    verify_ssl: bool = True,
    request_timeout: float = DEFAULT_TIMEOUT,
) -> str | None:
    """
    Check the InfluxDB settings with one empty (zero-point) write. Returns None if usable, else an error key.

    InfluxDB checks the token and the bucket before it looks at the body, so
    an empty write that gets 2xx, or 400 for having no data, proves that the
    server is reachable, the token is accepted and the bucket exists, without
    writing anything.
    """
    if not is_valid_url(url):
        return ERROR_INVALID_URL
    session = async_get_clientsession(hass, verify_ssl=verify_ssl)
    try:
        async with session.post(
            write_url(url),
            params={"org": org, "bucket": bucket, "precision": "ms"},
            data=b"",
            headers={"Authorization": f"Token {token}", "Content-Type": "text/plain; charset=utf-8"},
            timeout=aiohttp.ClientTimeout(total=request_timeout),
        ) as resp:
            status = resp.status
    except aiohttp.ClientSSLError:
        return ERROR_SSL
    except (aiohttp.ClientError, TimeoutError) as err:
        _LOGGER.debug("InfluxDB check of %s failed: %s", safe_url(url), type(err).__name__)
        return ERROR_CANNOT_CONNECT
    if 200 <= status < 300 or status == 400:
        return None
    error = _VALIDATION_ERRORS.get(status, ERROR_CANNOT_CONNECT)
    _LOGGER.debug("InfluxDB check of %s: HTTP %s", safe_url(url), status)
    return error


_VALIDATION_ERRORS = {401: ERROR_INVALID_AUTH, 403: ERROR_INVALID_AUTH, 404: ERROR_NOT_FOUND}
