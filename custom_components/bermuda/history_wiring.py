"""
Glue between the coordinator, its options and the position history (history.py).

Kept out of coordinator.py so the update loop only needs a couple of calls:

``build_recorder(hass, options)``
    The recorder and backend the options ask for, or None when history is off.
``history_devices(options)``
    The allowlist, lower-cased. Empty by default: nothing is recorded until
    the user picks devices.
``sample_from_device(device, ts, nowstamp, anchors, options)``
    A :class:`history.PositionSample` from a device's last fix, including its
    raw per-scanner ranges plus, per range, the advert's raw RSSI and the
    alternative ``hist_distance`` estimate (from the advert the solver used).
``layout_from_anchors(anchors)``
    The placed scanners in the shape ``PositionHistoryRecorder.record_layout`` takes.
``mask_secrets(options)``
    A copy of the options that is safe to show (the InfluxDB token masked).
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from .const import (
    _LOGGER,
    CONF_HISTORY_BACKEND,
    CONF_HISTORY_DEVICES,
    CONF_HISTORY_INFLUX_BUCKET,
    CONF_HISTORY_INFLUX_ORG,
    CONF_HISTORY_INFLUX_TOKEN,
    CONF_HISTORY_INFLUX_URL,
    CONF_HISTORY_INFLUX_VERIFY_SSL,
    CONF_HISTORY_MAX_SIZE_MB,
    CONF_HISTORY_RETENTION_DAYS,
    DEFAULT_HISTORY_BACKEND,
    DEFAULT_HISTORY_INFLUX_VERIFY_SSL,
    DEFAULT_HISTORY_MAX_SIZE_MB,
    DEFAULT_HISTORY_RETENTION_DAYS,
    HISTORY_BACKEND_INFLUXDB,
    HISTORY_BACKEND_SQLITE,
    HISTORY_SECRET_KEYS,
)
from .history import HistoryBackend, PositionHistoryRecorder, PositionSample, RangeObs, SqliteHistoryBackend
from .history_influx import InfluxHistoryBackend
from .positioning import solver_adverts

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from homeassistant.core import HomeAssistant

MASKED = "**REDACTED**"


def backend_kind(options: Mapping[str, Any]) -> str:
    """The configured backend: ``off``, ``sqlite`` or ``influxdb``."""
    return str(options.get(CONF_HISTORY_BACKEND) or DEFAULT_HISTORY_BACKEND)


def history_devices(options: Mapping[str, Any]) -> frozenset[str]:
    """The addresses to record, lower-cased. Empty means record nothing."""
    devices = options.get(CONF_HISTORY_DEVICES) or ()
    if isinstance(devices, str):
        devices = (devices,)
    return frozenset(str(address).lower() for address in devices if address)


def _positive(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) and number > 0 else default


def build_backend(hass: HomeAssistant, options: Mapping[str, Any]) -> HistoryBackend | None:
    """The backend the options ask for, or None if history is off (or the kind is unknown)."""
    kind = backend_kind(options)
    if kind == HISTORY_BACKEND_SQLITE:
        return SqliteHistoryBackend(
            hass,
            retention_days=_positive(options.get(CONF_HISTORY_RETENTION_DAYS), DEFAULT_HISTORY_RETENTION_DAYS),
            max_size_mb=_positive(options.get(CONF_HISTORY_MAX_SIZE_MB), DEFAULT_HISTORY_MAX_SIZE_MB),
        )
    if kind == HISTORY_BACKEND_INFLUXDB:
        url = options.get(CONF_HISTORY_INFLUX_URL) or ""
        bucket = options.get(CONF_HISTORY_INFLUX_BUCKET) or ""
        token = options.get(CONF_HISTORY_INFLUX_TOKEN) or ""
        if not url or not bucket or not token:
            _LOGGER.warning(
                "Position history is set to InfluxDB but its URL, bucket or token is missing;"
                " history stays off. Complete the settings in Bermuda's options (Position history)"
            )
            return None
        return InfluxHistoryBackend(
            hass,
            url,
            options.get(CONF_HISTORY_INFLUX_ORG) or "",
            bucket,
            token,
            verify_ssl=bool(options.get(CONF_HISTORY_INFLUX_VERIFY_SSL, DEFAULT_HISTORY_INFLUX_VERIFY_SSL)),
        )
    return None


def build_recorder(hass: HomeAssistant, options: Mapping[str, Any]) -> PositionHistoryRecorder | None:
    """A recorder for the configured backend, limited to the chosen devices; None if history is off."""
    backend = build_backend(hass, options)
    if backend is None:
        return None
    return PositionHistoryRecorder(hass, backend, devices=history_devices(options))


def geometric_mean(values: Iterable[Any]) -> float | None:
    """The geometric mean of the positive, finite values, or None if there are none."""
    total = 0.0
    count = 0
    for value in values:
        if isinstance(value, bool):
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number) and number > 0:
            total += math.log(number)
            count += 1
    return math.exp(total / count) if count else None


def _finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def sample_ranges(
    device: Any, nowstamp: float, anchors: Mapping[str, Any], options: Mapping[str, Any]
) -> tuple[RangeObs, ...]:
    """
    The ranges behind the device's last fix as RangeObs, with the advert's raw RSSI and hist_distance mean.

    ``device.position_ranges`` holds ``(scanner, distance, age[, weight])``;
    the RSSI (raw, before the scanner's offset) and the geometric mean of the
    advert's recent ``hist_distance`` come from the advert the solver used for
    that range: :func:`positioning.solver_adverts`, with the solver's anchors
    and options. Call it in the cycle of the fix (same ``nowstamp``).
    """
    position_ranges = getattr(device, "position_ranges", None) or ()
    if not position_ranges:
        return ()
    adverts = {}
    if hasattr(device, "freshest_adverts_by_scanner"):
        adverts = solver_adverts(device, anchors, nowstamp, options)
    out = []
    for item in position_ranges:
        address, distance, age = item[0], item[1], item[2]
        weight = item[3] if len(item) > 3 else 1.0
        advert = adverts.get(address)
        rssi = hist = None
        if advert is not None:
            rssi = _finite(getattr(advert, "rssi", None))
            hist = geometric_mean(getattr(advert, "hist_distance", None) or ())
        out.append(RangeObs(address, distance, age, weight, rssi, hist))
    return tuple(out)


def sample_from_device(
    device: Any, ts: float, nowstamp: float, anchors: Mapping[str, Any], options: Mapping[str, Any]
) -> PositionSample:
    """
    A history sample from the device's last fix. ``ts`` is wall-clock epoch seconds.

    ``anchors`` and ``options`` must be the ones the fix was solved with (see sample_ranges).
    """
    return PositionSample(
        ts=ts,
        device_address=device.address,
        device_name=getattr(device, "name", None),
        floor_id=getattr(device, "position_floor_id", None) or getattr(device, "floor_id", None),
        area_id=getattr(device, "area_id", None),
        x=device.position_x,
        y=device.position_y,
        accuracy=device.position_accuracy,
        method=device.position_method,
        status=device.position_status,
        anchors=int(device.position_anchors or 0),
        ranges=sample_ranges(device, nowstamp, anchors, options),
    )


def layout_from_anchors(anchors: Mapping[str, Any]) -> dict[str, tuple]:
    """``{scanner address: (x, y, floor_id, name)}`` from the coordinator's trilateration anchors."""
    return {
        address: (anchor.x, anchor.y, anchor.floor_id, getattr(anchor.scanner, "name", None))
        for address, anchor in anchors.items()
    }


def mask_secrets(options: Mapping[str, Any], keys: Iterable[str] = HISTORY_SECRET_KEYS) -> dict[str, Any]:
    """A copy of ``options`` with the value of every key in ``keys`` that is set masked (default: the secrets)."""
    keys = frozenset(keys)
    return {key: (MASKED if key in keys and value else value) for key, value in options.items()}
