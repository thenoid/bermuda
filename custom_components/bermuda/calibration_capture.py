"""
The calibration helper services: capture RSSI at known spots, then fit and apply.

The maths is in ``calibration.py``; this module is the Home Assistant side.

``bermuda.calibration_capture``
    The user stands with a tracked device at a spot whose x/y/floor they know.
    For ``duration_s`` seconds every new advert the coordinator has for that
    device is sampled after each update cycle (a coordinator listener that
    lives only as long as the capture; nothing sleeps and no extra work is
    done in the update loop when no capture runs). The raw RSSI (without the
    scanner's offset) is kept per scanner. When the time is up the spot is
    stored with ``homeassistant.helpers.storage.Store``, so captures survive
    restarts, and (by default) the service returns a summary.
``bermuda.calibration_status``
    The stored spots and any capture in progress.
``bermuda.calibration_solve``
    Fits the global attenuation and per-scanner offsets (in the executor) and
    returns them with per-scanner statistics and the predicted position error
    before and after. Each spot is fitted against the ref_power Bermuda uses
    for its device now (the one stored with the spot if the device is gone).
    With ``apply: true`` the offsets are merged into ``CONF_RSSI_OFFSETS`` the
    way the options flow saves them
    (``scanner_identity.merge_scanner_values``: offline scanners keep their
    offsets, unique_ids are recorded in ``CONF_SCANNER_IDENTITIES``), the
    attenuation goes into ``CONF_ATTENUATION``, and the entry options are
    updated, which reloads the entry exactly like an options save.
``bermuda.calibration_clear``
    Deletes one stored spot, or all of them.

All four are admin-only: they reveal the home's layout and change options.

Saving: ``Store.async_save`` logs a failed write and returns normally, so the
store used here records whether its last write reached the disk. A capture
whose save failed is reported with ``persisted: false`` and a warning, stays
usable in memory, and the save is retried every ``SAVE_RETRY_INTERVAL``
seconds (and with any later save) until it succeeds.
Captured samples are keyed by scanner address with the scanner's unique_id
alongside, so a spot captured before a scanner changed address still counts.
"""

from __future__ import annotations

import asyncio
import math
import uuid
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from bluetooth_data_tools import monotonic_time_coarse
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import calibration, positioning
from .const import (
    _LOGGER,
    CONF_ATTENUATION,
    CONF_MAX_RADIUS,
    CONF_MAX_VELOCITY,
    CONF_REF_POWER,
    CONF_RSSI_OFFSETS,
    CONF_SCANNER_IDENTITIES,
    CONF_SCANNER_POSITIONS,
    DEFAULT_ATTENUATION,
    DEFAULT_MAX_RADIUS,
    DEFAULT_MAX_VELOCITY,
    DEFAULT_REF_POWER,
    DOMAIN,
    DOMAIN_PRIVATE_BLE_DEVICE,
)
from .scanner_identity import merge_scanner_values, normalise_address, resolve_scanner_entries, scanner_unique_id
from .util import mac_norm

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from datetime import datetime

    from homeassistant.config_entries import ConfigEntry

STORAGE_VERSION = 1
SERVICE_CAPTURE = "calibration_capture"
SERVICE_STATUS = "calibration_status"
SERVICE_SOLVE = "calibration_solve"
SERVICE_CLEAR = "calibration_clear"

DEFAULT_DURATION = 60.0
MIN_DURATION = 5.0
MAX_DURATION = 600.0
OFFSET_LIMIT = 127  # as the options flow clamps offsets
SAVE_RETRY_INTERVAL = 60.0  # s between attempts to save captures after a failed save

ATTR_DEVICE = "device"
ATTR_X = "x"
ATTR_Y = "y"
ATTR_FLOOR = "floor"
ATTR_DURATION = "duration_s"
ATTR_LABEL = "label"
ATTR_WAIT = "wait"
ATTR_APPLY = "apply"
ATTR_SAME_FLOOR_ONLY = "same_floor_only"
ATTR_FIT_ATTENUATION = "fit_attenuation"
ATTR_CAPTURE_ID = "capture_id"

# Translation keys (translations/en.json "exceptions").
ERR_CAPTURE_NOT_FOUND = "calibration_capture_not_found"
ERR_DEVICE_BUSY = "calibration_device_busy"
ERR_DEVICE_NOT_FOUND = "calibration_device_not_found"
ERR_FIT_FAILED = "calibration_fit_failed"
ERR_FLOOR_NOT_FOUND = "calibration_floor_not_found"
ERR_FLOOR_REQUIRED = "calibration_floor_required"
ERR_INTERRUPTED = "calibration_interrupted"
ERR_NO_CAPTURES = "calibration_no_captures"
ERR_NO_POSITIONS = "calibration_no_positions"
ERR_NO_POSITIONS_ON_FLOOR = "calibration_no_positions_on_floor"
ERR_NO_SAMPLES = "calibration_no_samples"


class _CaptureStore(Store[dict[str, Any]]):
    """
    A Store that remembers whether its last write reached the disk.

    ``Store.async_save`` logs a failed write (``WriteError``,
    ``SerializationError``) and returns as if it had worked. ``last_write_ok``
    is True or False after a write, and None when no write ran (eg if the
    Store internals change, in which case a save is trusted as before).
    """

    last_write_ok: bool | None = None

    async def _async_write_data(self, *args: Any, **kwargs: Any) -> None:
        try:
            await super()._async_write_data(*args, **kwargs)
        except BaseException:
            self.last_write_ok = False
            raise
        self.last_write_ok = True


def storage_key(entry_id: str) -> str:
    """The Store key for an entry's captures."""
    return f"{DOMAIN}.calibration.{entry_id}"


def _finite_float(value: Any) -> float:
    number = vol.Coerce(float)(value)
    if not math.isfinite(number):
        msg = "must be a finite number"
        raise vol.Invalid(msg)
    return number


CAPTURE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DEVICE): cv.string,
        vol.Required(ATTR_X): _finite_float,
        vol.Required(ATTR_Y): _finite_float,
        vol.Optional(ATTR_FLOOR): vol.Any(None, cv.string),
        vol.Optional(ATTR_DURATION, default=DEFAULT_DURATION): vol.All(
            _finite_float, vol.Range(min=MIN_DURATION, max=MAX_DURATION)
        ),
        vol.Optional(ATTR_LABEL, default=""): vol.Any(None, cv.string),
        vol.Optional(ATTR_WAIT, default=True): cv.boolean,
    }
)
SOLVE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_APPLY, default=False): cv.boolean,
        vol.Optional(ATTR_SAME_FLOOR_ONLY, default=True): cv.boolean,
        vol.Optional(ATTR_FIT_ATTENUATION, default=True): cv.boolean,
    }
)
CLEAR_SCHEMA = vol.Schema({vol.Optional(ATTR_CAPTURE_ID): cv.string})


def _validation_error(key: str, **placeholders: Any) -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders={k: str(v) for k, v in placeholders.items()},
    )


def _round(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(float(value), digits)


def _offset_value(value: float) -> float | int:
    """An offset as the options flow stores it: clamped, one decimal, int when whole."""
    value = round(max(min(float(value), OFFSET_LIMIT), -OFFSET_LIMIT), 1)
    return int(value) if value.is_integer() else value


@dataclass(slots=True)
class CaptureSession:
    """A capture in progress for one device."""

    device_address: str
    name: str
    x: float
    y: float
    floor_id: str | None
    label: str
    duration: float
    ref_power: float
    started: str  # ISO UTC
    started_utc: datetime
    started_stamp: float  # monotonic, comparable to advert stamps
    future: asyncio.Future
    rssi: dict[str, list[int]] = field(default_factory=dict)
    unique_ids: dict[str, str] = field(default_factory=dict)
    last_stamp: dict[tuple[str, str], float] = field(default_factory=dict)
    unsub_listener: Callable[[], None] | None = None
    unsub_timer: Callable[[], None] | None = None

    @property
    def samples(self) -> int:
        return sum(len(v) for v in self.rssi.values())


class CalibrationManager:
    """Owns the stored capture points and the running captures for one config entry."""

    def __init__(self, hass: HomeAssistant, coordinator: Any, entry: ConfigEntry) -> None:
        self._hass = hass
        self._coordinator = coordinator
        self._entry = entry
        self._store = _CaptureStore(hass, STORAGE_VERSION, storage_key(entry.entry_id))
        self._captures: list[dict[str, Any]] | None = None
        self._unsaved = False  # the last save failed: the stored list differs from the one in memory
        self._unsub_save_retry: Callable[[], None] | None = None
        self._load_lock = asyncio.Lock()
        self._sessions: dict[str, CaptureSession] = {}

    # --- registration and lifecycle ------------------------------------------------

    @callback
    def async_register_services(self) -> None:
        """Register the calibration services (replacing those of a previous entry setup)."""
        hass = self._hass
        async_register_admin_service(
            hass, DOMAIN, SERVICE_CAPTURE, self.async_service_capture, CAPTURE_SCHEMA, SupportsResponse.OPTIONAL
        )
        async_register_admin_service(
            hass, DOMAIN, SERVICE_STATUS, self.async_service_status, vol.Schema({}), SupportsResponse.ONLY
        )
        async_register_admin_service(
            hass, DOMAIN, SERVICE_SOLVE, self.async_service_solve, SOLVE_SCHEMA, SupportsResponse.OPTIONAL
        )
        async_register_admin_service(
            hass, DOMAIN, SERVICE_CLEAR, self.async_service_clear, CLEAR_SCHEMA, SupportsResponse.OPTIONAL
        )

    @callback
    def async_shutdown(self) -> None:
        """
        The entry is unloading: remove the services and stop any running captures.

        The samples of a running capture are discarded (its caller is told). The
        services come back with the next setup.
        """
        for service in (SERVICE_CAPTURE, SERVICE_STATUS, SERVICE_SOLVE, SERVICE_CLEAR):
            self._hass.services.async_remove(DOMAIN, service)
        if self._unsub_save_retry is not None:
            self._unsub_save_retry()
            self._unsub_save_retry = None
        if self._unsaved:
            _LOGGER.warning(
                "Calibration captures could not be saved; the spots captured since the last successful save are lost"
            )
        for session in list(self._sessions.values()):
            self._stop_session(session)
            if not session.future.done():
                session.future.set_result(self._session_summary(session, stored=False, status="interrupted"))

    async def async_load(self) -> list[dict[str, Any]]:
        """Load the stored captures once; later calls return the in-memory list."""
        async with self._load_lock:
            if self._captures is None:
                data = await self._store.async_load()
                raw = data.get("captures") if isinstance(data, dict) else None
                captures = []
                for item in raw if isinstance(raw, list) else []:
                    if (capture := _parse_capture(item)) is not None:
                        captures.append(capture)
                    else:
                        _LOGGER.warning("Ignoring an unreadable stored calibration capture: %r", item)
                self._captures = captures
        return self._captures

    async def _async_save(self) -> bool:
        """
        Save the captures. Returns True if they reached the disk.

        On failure (logged) the captures stay in memory and the save is
        retried every SAVE_RETRY_INTERVAL seconds until it works.
        """
        self._store.last_write_ok = None
        try:
            await self._store.async_save({"captures": list(self._captures or [])})
        except (OSError, HomeAssistantError) as err:
            _LOGGER.debug("Calibration captures save raised %s", type(err).__name__)
            saved = False
        else:
            saved = self._store.last_write_ok is not False
        if saved:
            if self._unsaved:
                _LOGGER.info("Calibration captures saved after an earlier failure")
            self._unsaved = False
            if self._unsub_save_retry is not None:
                self._unsub_save_retry()
                self._unsub_save_retry = None
            return True
        self._unsaved = True
        _LOGGER.warning(
            "Could not save the calibration captures (see the error above); they are kept in memory"
            " and saving is retried every %.0f s",
            SAVE_RETRY_INTERVAL,
        )
        if self._unsub_save_retry is None:
            self._unsub_save_retry = async_call_later(self._hass, SAVE_RETRY_INTERVAL, self._async_retry_save)
        return False

    async def _async_retry_save(self, _now: datetime) -> None:
        self._unsub_save_retry = None
        if self._unsaved:
            await self._async_save()

    # --- capture -------------------------------------------------------------------

    def _resolve_device(self, value: str) -> Any:
        """Find a Bermuda device by address (MAC, iBeacon id, IRK) or by device registry id."""
        devices = self._coordinator.devices
        text = value.strip()
        for key in (text.lower(), mac_norm(text)):
            if (device := devices.get(key)) is not None:
                return device
        entry = dr.async_get(self._hass).async_get(text)
        if entry is None:
            return None
        wanted = {
            str(ident).lower() for domain, ident in entry.identifiers if domain in {DOMAIN, DOMAIN_PRIVATE_BLE_DEVICE}
        }
        wanted |= {str(conn).lower() for _type, conn in entry.connections}
        for device in devices.values():
            if str(getattr(device, "unique_id", None) or "").lower() in wanted or device.address.lower() in wanted:
                return device
        return None

    def _resolve_floor(self, value: str | None, placements: Mapping[str, calibration.Placement]) -> str | None:
        """
        Turn the floor given (id or name) into a floor id; None is "no floor".

        Whether a floor is needed depends on where the placed scanners are, not
        on the floor registry: scanners in areas without a floor pair with
        spots without a floor (as positioning does for a device whose area has
        no floor), so omitting the floor is fine while any placed scanner is
        floorless, even in a home that has floors elsewhere.
        """
        if value is None or not str(value).strip():
            if placements and all(p.floor_id is not None for p in placements.values()):
                raise _validation_error(ERR_FLOOR_REQUIRED)
            return None
        floors = fr.async_get(self._hass)
        text = str(value).strip()
        if (floor := floors.async_get_floor(text)) is not None:
            return floor.floor_id
        if (floor := floors.async_get_floor_by_name(text)) is not None:
            return floor.floor_id
        raise _validation_error(ERR_FLOOR_NOT_FOUND, floor=text)

    def _placements(self) -> dict[str, calibration.Placement]:
        resolved = positioning.resolve_positions(
            self._coordinator.options.get(CONF_SCANNER_POSITIONS), self._coordinator.get_scanners
        )
        return {
            address: calibration.Placement(
                x, y, getattr(scanner, "floor_id", None), float(getattr(scanner, "max_radius", 0) or 0)
            )
            for address, (scanner, x, y) in resolved.items()
        }

    async def async_service_capture(self, call: ServiceCall) -> ServiceResponse:
        """Start a capture; with ``wait`` (the default) return its summary once it is done."""
        await self.async_load()
        device = self._resolve_device(call.data[ATTR_DEVICE])
        if device is None:
            raise _validation_error(ERR_DEVICE_NOT_FOUND, device=call.data[ATTR_DEVICE])
        if device.address in self._sessions:
            raise _validation_error(ERR_DEVICE_BUSY, name=device.name)
        placements = self._placements()
        if not placements:
            raise _validation_error(ERR_NO_POSITIONS)
        floor_id = self._resolve_floor(call.data.get(ATTR_FLOOR), placements)
        if not any(p.floor_id == floor_id for p in placements.values()):
            raise _validation_error(ERR_NO_POSITIONS_ON_FLOOR, floor=floor_id or "-")

        started = dt_util.utcnow()
        session = CaptureSession(
            device_address=device.address,
            name=str(device.name),
            x=call.data[ATTR_X],
            y=call.data[ATTR_Y],
            floor_id=floor_id,
            label=call.data.get(ATTR_LABEL) or "",
            duration=call.data[ATTR_DURATION],
            ref_power=self._ref_power(device),
            started=started.isoformat(),
            started_utc=started,
            started_stamp=monotonic_time_coarse(),
            future=self._hass.loop.create_future(),
        )
        self._sessions[device.address] = session
        # Sampled after every update cycle, only while this capture runs.
        session.unsub_listener = self._coordinator.async_add_listener(partial(self._sample, session))

        async def _on_timer(_now: datetime) -> None:
            await self._async_finish(session)

        session.unsub_timer = async_call_later(self._hass, session.duration, _on_timer)
        _LOGGER.info(
            "Calibration capture for %s started at x=%.2f y=%.2f floor %s for %.0f s",
            session.name,
            session.x,
            session.y,
            floor_id,
            session.duration,
        )
        if not call.data[ATTR_WAIT]:
            return self._session_summary(session, stored=False, status="capturing")
        summary = await session.future
        if summary["status"] == "interrupted":
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key=ERR_INTERRUPTED)
        if not summary["stored"]:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key=ERR_NO_SAMPLES,
                translation_placeholders={"name": session.name},
            )
        return summary

    @callback
    def _sample(self, session: CaptureSession) -> None:
        """Take every raw RSSI reading of the device that is newer than the last one taken from that advert."""
        device = self._coordinator.devices.get(session.device_address)
        if device is None:
            return
        for advert in list(device.adverts.values()):
            stamp = getattr(advert, "stamp", None)
            rssi = getattr(advert, "rssi", None)
            if stamp is None or rssi is None:
                continue
            key = (advert.device_address, advert.scanner_address)
            if stamp <= session.last_stamp.get(key, session.started_stamp):
                continue
            session.last_stamp[key] = stamp
            scanner = advert.scanner_address
            session.rssi.setdefault(scanner, []).append(round(rssi))
            if (uid := scanner_unique_id(advert.scanner_device)) is not None:
                session.unique_ids[scanner] = uid

    def _stop_session(self, session: CaptureSession) -> None:
        if session.unsub_listener is not None:
            session.unsub_listener()
            session.unsub_listener = None
        if session.unsub_timer is not None:
            session.unsub_timer()
            session.unsub_timer = None
        if self._sessions.get(session.device_address) is session:
            del self._sessions[session.device_address]

    async def _async_finish(self, session: CaptureSession) -> None:
        session.unsub_timer = None  # it has fired
        if self._sessions.get(session.device_address) is not session:
            return  # shut down meanwhile
        self._sample(session)
        self._stop_session(session)
        stored = False
        if session.samples:
            capture = {
                "id": uuid.uuid4().hex,
                "device": session.device_address,
                "name": session.name,
                "label": session.label,
                "x": session.x,
                "y": session.y,
                "floor_id": session.floor_id,
                "ref_power": session.ref_power,
                "started": session.started,
                "duration_s": session.duration,
                "rssi": session.rssi,
                "scanner_unique_ids": session.unique_ids,
            }
            captures = await self.async_load()
            captures.append(capture)
            # On failure the spot stays in memory for this run (and saving is retried).
            persisted = await self._async_save()
            stored = True
            summary = self._session_summary(
                session, stored=True, status="done", capture_id=capture["id"], persisted=persisted
            )
        else:
            summary = self._session_summary(session, stored=False, status="done")
        _LOGGER.info(
            "Calibration capture for %s finished: %d samples from %d scanners%s",
            session.name,
            session.samples,
            len(session.rssi),
            "" if stored else ", nothing stored",
        )
        if not session.future.done():
            session.future.set_result(summary)

    def _name(self, address: str) -> str:
        device = self._coordinator.devices.get(address)
        return str(device.name) if device is not None else address

    def _session_summary(
        self,
        session: CaptureSession,
        *,
        stored: bool,
        status: str,
        capture_id: str | None = None,
        persisted: bool | None = None,
    ) -> dict[str, Any]:
        """
        Describe a capture for a service response.

        ``stored`` means the spot is in the list the solve uses; ``persisted``
        (False only when saving failed) means it also survives a restart.
        """
        placements = self._placements()
        scanners = {}
        for address, samples in sorted(session.rssi.items()):
            placement = placements.get(address)
            scanners[address] = {
                "name": self._name(address),
                "samples": len(samples),
                "placed": placement is not None,
                "same_floor": placement is not None and placement.floor_id == session.floor_id,
            }
        summary: dict[str, Any] = {
            "status": status,
            "stored": stored,
            "id": capture_id,
            "device": session.device_address,
            "name": session.name,
            "label": session.label,
            "x": session.x,
            "y": session.y,
            "floor_id": session.floor_id,
            "duration_s": session.duration,
            "samples": session.samples,
            "scanners": scanners,
        }
        if persisted is not None:
            summary["persisted"] = persisted
        if persisted is False:
            summary["warning"] = (
                "The spot could not be saved to disk (see the log). It can be used until Home Assistant restarts"
                " or Bermuda reloads; saving is retried every minute."
            )
        return summary

    # --- status and clear ------------------------------------------------------------

    async def async_service_status(self, call: ServiceCall) -> ServiceResponse:
        captures = await self.async_load()
        now = dt_util.utcnow()
        active = []
        for session in self._sessions.values():
            elapsed = (now - session.started_utc).total_seconds()
            active.append(
                {
                    "device": session.device_address,
                    "name": session.name,
                    "label": session.label,
                    "x": session.x,
                    "y": session.y,
                    "floor_id": session.floor_id,
                    "elapsed_s": round(elapsed, 1),
                    "remaining_s": round(max(session.duration - elapsed, 0.0), 1),
                    "scanners": len(session.rssi),
                    "samples": session.samples,
                }
            )
        return {
            "captures": [
                {
                    "id": c["id"],
                    "device": c["device"],
                    "name": c["name"],
                    "label": c["label"],
                    "x": c["x"],
                    "y": c["y"],
                    "floor_id": c["floor_id"],
                    "started": c["started"],
                    "duration_s": c["duration_s"],
                    "scanners": len(c["rssi"]),
                    "samples": sum(len(v) for v in c["rssi"].values()),
                }
                for c in captures
            ],
            "active": active,
            "placed_scanners": len(self._placements()),
            # False while the last save failed (it is being retried).
            "persisted": not self._unsaved,
        }

    async def async_service_clear(self, call: ServiceCall) -> ServiceResponse:
        captures = await self.async_load()
        capture_id = call.data.get(ATTR_CAPTURE_ID)
        if capture_id:
            keep = [c for c in captures if c["id"] != capture_id]
            if len(keep) == len(captures):
                raise _validation_error(ERR_CAPTURE_NOT_FOUND, capture_id=capture_id)
        else:
            keep = []
        removed = len(captures) - len(keep)
        captures[:] = keep
        persisted = await self._async_save()
        return {"removed": removed, "remaining": len(keep), "persisted": persisted}

    # --- solve ---------------------------------------------------------------------

    def _ref_power(self, device: Any) -> float:
        """The 1 m RSSI Bermuda uses for a device: its own setting, or the global default."""
        own = getattr(device, "ref_power", 0) or 0
        return float(own or self._coordinator.options.get(CONF_REF_POWER, DEFAULT_REF_POWER))

    def _capture_points(self, captures: list[dict[str, Any]]) -> list[calibration.CapturePoint]:
        """
        Turn stored captures into CapturePoints keyed by the scanners' current addresses.

        The ref_power is the one Bermuda uses for the device *now* (the one the
        new offsets will be combined with), falling back to the one stored with
        the capture when the device is not known any more. So changing the
        device's ref_power and solving again moves the offsets accordingly.
        """
        scanners = list(self._coordinator.get_scanners)
        points = []
        for c in captures:
            device = self._coordinator.devices.get(c["device"])
            ref_power = c["ref_power"] if device is None else self._ref_power(device)
            rssi = c["rssi"]
            matches = resolve_scanner_entries(rssi, scanners, unique_ids=c.get("scanner_unique_ids") or {})
            remapped: dict[str, list[float]] = {}
            for key, samples in rssi.items():
                address = matches[key].address if key in matches else (normalise_address(key) or key)
                remapped.setdefault(address, []).extend(samples)
            points.append(
                calibration.CapturePoint(
                    x=c["x"], y=c["y"], floor_id=c["floor_id"], ref_power=ref_power, rssi=remapped, label=c["id"]
                )
            )
        return points

    async def async_service_solve(self, call: ServiceCall) -> ServiceResponse:
        captures = await self.async_load()
        if not captures:
            raise _validation_error(ERR_NO_CAPTURES)
        placements = self._placements()
        if not placements:
            raise _validation_error(ERR_NO_POSITIONS)
        options = self._coordinator.options
        scanners = list(self._coordinator.get_scanners)
        current_offsets = {s.address: float(getattr(s, "rssi_offset", 0) or 0) for s in scanners}
        current_attenuation = float(options.get(CONF_ATTENUATION, DEFAULT_ATTENUATION))
        points = self._capture_points(captures)
        kwargs = {
            "current_attenuation": current_attenuation,
            "current_offsets": current_offsets,
            "fit_attenuation": call.data[ATTR_FIT_ATTENUATION],
            "same_floor_only": call.data[ATTR_SAME_FLOOR_ONLY],
            "max_radius": float(options.get(CONF_MAX_RADIUS, DEFAULT_MAX_RADIUS)),
            "v_max": float(options.get(CONF_MAX_VELOCITY, DEFAULT_MAX_VELOCITY)),
        }
        try:
            # Pure CPU work (the leave-one-out refits take a while with many spots): keep it off the loop.
            report = await self._hass.async_add_executor_job(
                lambda: calibration.calibrate(points, placements, **kwargs)
            )
        except calibration.CalibrationError as err:
            raise _validation_error(ERR_FIT_FAILED, message=str(err)) from err

        response = self._report_response(report, captures, placements)
        response["applied"] = False
        if call.data[ATTR_APPLY]:
            self._apply(report.fit, scanners)
            response["applied"] = True
        return response

    def _apply(self, result: calibration.FitResult, scanners: list[Any]) -> None:
        """Merge the fitted offsets and attenuation into the entry options; the update listener reloads."""
        entry = self._entry
        options = dict(entry.options)
        updates = {address: _offset_value(offset) for address, offset in result.offsets.items()}
        merged, identities = merge_scanner_values(
            options.get(CONF_RSSI_OFFSETS) or {},
            updates,
            scanners,
            unique_ids=options.get(CONF_SCANNER_IDENTITIES) or {},
        )
        options[CONF_RSSI_OFFSETS] = merged
        options[CONF_SCANNER_IDENTITIES] = identities
        if result.attenuation_fitted:
            options[CONF_ATTENUATION] = round(result.attenuation, 2)
        _LOGGER.info(
            "Applying calibration: attenuation %s, offsets for %d scanners", options.get(CONF_ATTENUATION), len(updates)
        )
        self._hass.config_entries.async_update_entry(entry, options=options)

    def _report_response(
        self,
        report: calibration.CalibrationReport,
        captures: list[dict[str, Any]],
        placements: dict[str, calibration.Placement],
    ) -> dict[str, Any]:
        result = report.fit

        def summary(errors: tuple[calibration.PointError, ...]) -> dict[str, Any] | None:
            if not errors:
                return None
            s = calibration.summarize(errors)
            return {
                "points": s.points,
                "fixed": s.fixed,
                "median_m": _round(s.median_m),
                "mean_m": _round(s.mean_m),
                "max_m": _round(s.max_m),
            }

        by_id = {c["id"]: c for c in captures}
        cross = {e.point: e for e in report.cross_validated}
        points = []
        for before, after in zip(report.current, report.proposed, strict=True):
            capture = by_id.get(before.label, {})
            held_out = cross.get(before.point)
            points.append(
                {
                    "id": before.label,
                    "label": capture.get("label", ""),
                    "floor_id": capture.get("floor_id"),
                    "anchors": after.anchors,
                    "current_error_m": _round(before.error_m),
                    "proposed_error_m": _round(after.error_m),
                    "cross_validated_error_m": None if held_out is None else _round(held_out.error_m),
                }
            )
        return {
            "attenuation": {
                "current": _round(result.current_attenuation),
                "proposed": _round(result.attenuation),
                "fitted": result.attenuation_fitted,
            },
            "scanners": {
                address: {
                    "name": self._name(address),
                    "floor_id": placements[address].floor_id if address in placements else None,
                    "current_offset": _round(s.current_offset, 1),
                    "proposed_offset": _offset_value(s.offset),
                    "change_db": _round(s.offset - s.current_offset, 1),
                    "spots": s.spots,
                    "samples": s.samples,
                    "residual_rms_db": _round(s.residual_rms_db, 1),
                    "residual_max_db": _round(s.residual_max_db, 1),
                    "sample_spread_db": _round(s.sample_spread_db, 1),
                }
                for address, s in result.scanners.items()
            },
            "scanners_without_data": [
                {"address": a, "name": self._name(a), "floor_id": placements[a].floor_id} for a in result.without_data
            ],
            "unplaced_scanners": [{"address": a, "name": self._name(a)} for a in result.unplaced],
            "points_used": result.points,
            "pairs_used": result.pairs,
            "samples_used": result.samples,
            "excluded_pairs": {
                "other_floor": result.excluded_other_floor,
                "too_few_samples": result.excluded_few_samples,
            },
            "residual_rms_db": {
                "current": _round(result.residual_rms_current_db, 1),
                "proposed": _round(result.residual_rms_db, 1),
            },
            "common_shift_db": _round(result.common_shift_db, 1),
            "position_error": {
                "current": summary(report.current),
                "proposed": summary(report.proposed),
                "proposed_cross_validated": summary(report.cross_validated),
                "points": points,
            },
            "warnings": list(result.warnings),
        }


def _parse_capture(item: Any) -> dict[str, Any] | None:
    """Validate one stored capture, returning a clean copy or None."""
    if not isinstance(item, dict):
        return None
    x = positioning.finite_float(item.get("x"))
    y = positioning.finite_float(item.get("y"))
    ref_power = positioning.finite_float(item.get("ref_power"))
    rssi = item.get("rssi")
    if x is None or y is None or ref_power is None or not isinstance(rssi, dict) or not item.get("id"):
        return None
    clean_rssi = {
        str(address): [v for v in samples if positioning.finite_float(v) is not None]
        for address, samples in rssi.items()
        if isinstance(samples, list)
    }
    unique_ids = item.get("scanner_unique_ids")
    return {
        "id": str(item["id"]),
        "device": str(item.get("device", "")),
        "name": str(item.get("name", "")),
        "label": str(item.get("label") or ""),
        "x": x,
        "y": y,
        "floor_id": item.get("floor_id"),
        "ref_power": ref_power,
        "started": str(item.get("started", "")),
        "duration_s": positioning.finite_float(item.get("duration_s")) or 0.0,
        "rssi": clean_rssi,
        "scanner_unique_ids": {str(k): str(v) for k, v in unique_ids.items()} if isinstance(unique_ids, dict) else {},
    }


async def async_remove_store(hass: HomeAssistant, entry_id: str) -> None:
    """Delete an entry's stored captures (the entry is being removed)."""
    await Store(hass, STORAGE_VERSION, storage_key(entry_id)).async_remove()
