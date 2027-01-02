"""DataUpdateCoordinator for Bermuda bluetooth data."""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import voluptuous as vol
import yaml
from bluetooth_data_tools import monotonic_time_coarse
from habluetooth import BaseHaScanner
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth.api import _get_manager
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.const import MAJOR_VERSION as HA_VERSION_MAJ
from homeassistant.const import MINOR_VERSION as HA_VERSION_MIN
from homeassistant.core import (
    Event,
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized
from homeassistant.helpers import (
    area_registry as ar,
)
from homeassistant.helpers import (
    config_validation as cv,
)
from homeassistant.helpers import (
    device_registry as dr,
)
from homeassistant.helpers import (
    entity_registry as er,
)
from homeassistant.helpers import (
    floor_registry as fr,
)
from homeassistant.helpers import (
    issue_registry as ir,
)
from homeassistant.helpers.device_registry import (
    EVENT_DEVICE_REGISTRY_UPDATED,
    EventDeviceRegistryUpdatedData,
)
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util.dt import get_age, now

from . import area_selection, history_wiring, positioning
from .bermuda_device import BermudaDevice
from .bermuda_irk import BermudaIrkManager
from .calibration_capture import CalibrationManager
from .const import (
    _LOGGER,
    _LOGGER_SPAM_LESS,
    ADDR_TYPE_PRIVATE_BLE_DEVICE,
    BDADDR_TYPE_NOT_MAC48,
    BDADDR_TYPE_RANDOM_RESOLVABLE,
    CONF_ATTENUATION,
    CONF_DEVICES,
    CONF_DEVTRACK_TIMEOUT,
    CONF_FLOOR_VOTE,
    CONF_GEO_ENABLED,
    CONF_GEO_LATITUDE,
    CONF_GEO_LONGITUDE,
    CONF_GEO_ROTATION,
    CONF_GEO_Y_DOWN,
    CONF_HISTORY_BACKEND,
    CONF_HISTORY_DEVICES,
    CONF_HISTORY_INFLUX_BUCKET,
    CONF_HISTORY_INFLUX_ORG,
    CONF_HISTORY_INFLUX_TOKEN,
    CONF_HISTORY_INFLUX_URL,
    CONF_HISTORY_INFLUX_VERIFY_SSL,
    CONF_HISTORY_MAX_SIZE_MB,
    CONF_HISTORY_RETENTION_DAYS,
    CONF_LAYOUT_SOURCE,
    CONF_MAP_PANEL,
    CONF_MAX_RADIUS,
    CONF_MAX_VELOCITY,
    CONF_NEONPLAN_OWNED,
    CONF_NEONPLAN_PLAN,
    CONF_REF_POWER,
    CONF_ROOM_POLYGONS,
    CONF_RSSI_OFFSETS,
    CONF_SCANNER_IDENTITIES,
    CONF_SCANNER_POSITIONS,
    CONF_SMOOTHING_SAMPLES,
    CONF_TRILAT_ENABLED,
    CONF_UPDATE_INTERVAL,
    DEFAULT_ATTENUATION,
    DEFAULT_DEVTRACK_TIMEOUT,
    DEFAULT_FLOOR_VOTE,
    DEFAULT_GEO_ENABLED,
    DEFAULT_GEO_ROTATION,
    DEFAULT_GEO_Y_DOWN,
    DEFAULT_HISTORY_BACKEND,
    DEFAULT_HISTORY_INFLUX_VERIFY_SSL,
    DEFAULT_HISTORY_MAX_SIZE_MB,
    DEFAULT_HISTORY_RETENTION_DAYS,
    DEFAULT_LAYOUT_SOURCE,
    DEFAULT_MAP_PANEL,
    DEFAULT_MAX_RADIUS,
    DEFAULT_MAX_VELOCITY,
    DEFAULT_NEONPLAN_PLAN,
    DEFAULT_REF_POWER,
    DEFAULT_SMOOTHING_SAMPLES,
    DEFAULT_TRILAT_ENABLED,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    DOMAIN_PRIVATE_BLE_DEVICE,
    HISTORY_BACKEND_OFF,
    HISTORY_SECRET_KEYS,
    METADEVICE_IBEACON_DEVICE,
    METADEVICE_TYPE_IBEACON_SOURCE,
    METADEVICE_TYPE_PRIVATE_BLE_SOURCE,
    PRUNE_MAX_COUNT,
    PRUNE_TIME_DEFAULT,
    PRUNE_TIME_INTERVAL,
    PRUNE_TIME_KNOWN_IRK,
    PRUNE_TIME_REDACTIONS,
    PRUNE_TIME_UNKNOWN_IRK,
    REDACTED_OPTION_KEYS,
    REPAIR_SCANNER_WITHOUT_AREA,
    SAVEOUT_COOLDOWN,
    SIGNAL_DEVICE_NEW,
    SIGNAL_LAYOUT_CHANGED,
    SIGNAL_ROOMS_AVAILABLE,
    SIGNAL_SCANNERS_CHANGED,
    TRILAT_STEP_WARN,
    UPDATE_INTERVAL,
)
from .history import MARKER_QUEUED, MARKER_SAVED, Marker
from .scanner_identity import MATCH_ADDRESS, resolve_scanner_entries
from .util import finite_number, mac_explode_formats, mac_norm

if TYPE_CHECKING:
    from habluetooth import BluetoothServiceInfoBleak
    from homeassistant.components.bluetooth import (
        BluetoothChange,
    )
    from homeassistant.components.bluetooth.manager import HomeAssistantBluetoothManager

    from . import BermudaConfigEntry
    from .history import PositionHistoryRecorder

Cancellable = Callable[[], None]

MARKER_MAX_DURATION = 24 * 3600  # s, the longest duration_s record_marker accepts
# s without placed scanners (while history has devices to record) before warning that
# nothing is recorded: remote scanners can take a while to connect after a restart.
HISTORY_IDLE_GRACE = 120.0


# Using "if" instead of "min/max" triggers PLR1730, but when
# split over two lines, ruff removes it, then complains again.
# so we're just disabling it for the whole file.
# https://github.com/astral-sh/ruff/issues/4244
# ruff: noqa: PLR1730


def _load_manufacturer_yaml(file_path: str, key: str) -> list[dict]:
    """Parse one of the bundled Bluetooth SIG yaml files. Blocking, so run it in the executor."""
    # libyaml's CSafeLoader (present in Home Assistant's PyYAML) is about 8x faster
    # than the pure-Python SafeLoader that yaml.safe_load() uses.
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    with Path(file_path).open(encoding="utf-8") as f:
        return yaml.load(f, Loader=loader)[key]  # noqa: S506 - only SafeLoader or CSafeLoader


class BermudaDataUpdateCoordinator(DataUpdateCoordinator):
    """
    Class to manage fetching data from the Bluetooth component.

    Since we are not actually using an external API and only computing local
    data already gathered by the bluetooth integration, the update process is
    very cheap, and the processing process (currently) rather cheap.

    TODO / IDEAS:
    - when we get to establishing a fix, we can apply a path-loss factor to
      a calculated vector based on previously measured losses on that path.
      We could perhaps also fine-tune that with real-time measurements from
      fixed beacons to compensate for environmental factors.
    - An "obstruction map" or "radio map" could provide field strength estimates
      at given locations, and/or hint at attenuation by counting "wall crossings"
      for a given vector/path.

    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: BermudaConfigEntry,
    ) -> None:
        """Initialize."""
        self.platforms = []
        self.config_entry = entry

        self.sensor_interval = entry.options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)

        # set some version flags
        self.hass_version_min_2025_2 = HA_VERSION_MAJ > 2025 or (HA_VERSION_MAJ == 2025 and HA_VERSION_MIN >= 2)
        # when habasescanner.discovered_device_timestamps became a public method.
        self.hass_version_min_2025_4 = HA_VERSION_MAJ > 2025 or (HA_VERSION_MAJ == 2025 and HA_VERSION_MIN >= 4)

        # ##### Redaction Data ###
        #
        # match/replacement pairs for redacting addresses
        self.redactions: dict[str, str] = {}
        # Any remaining MAC addresses will be replaced with this. We define it here
        # so we can compile it once. MAC addresses may have [:_-] separators.
        self._redact_generic_re = re.compile(
            r"(?P<start>[0-9A-Fa-f]{2})[:_-]([0-9A-Fa-f]{2}[:_-]){4}(?P<end>[0-9A-Fa-f]{2})"
        )
        self._redact_generic_sub = r"\g<start>:xx:xx:xx:xx:\g<end>"

        self.stamp_redactions_expiry: float | None = None

        self.update_in_progress: bool = False  # A lock to guard against huge backlogs / slow processing
        self.stamp_last_update: float = 0  # Last time we ran an update, from monotonic_time_coarse()
        self.stamp_last_update_started: float = 0
        self.stamp_last_prune: float = 0  # When we last pruned device list

        self.member_uuids = {}
        self.company_uuids = {}

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=UPDATE_INTERVAL),
        )

        self._waitingfor_load_manufacturer_ids = True
        entry.async_create_background_task(
            hass, self.async_load_manufacturer_ids(), "Load Bluetooth IDs", eager_start=True
        )

        self._manager: HomeAssistantBluetoothManager = _get_manager(hass)  # instance of the bluetooth manager
        self._hascanners: set[BaseHaScanner] = set()  # Links to the backend scanners
        self._hascanner_timestamps: dict[str, dict[str, float]] = {}  # scanner_address, device_address, stamp
        self._scanner_list: set[str] = set()
        self._scanners: set[BermudaDevice] = set()  # Set of all in self.devices that is_scanner=True
        self._floor_roster: dict[str, int] | None = None  # scanners per floor, per cycle, for the floor vote
        self.irk_manager = BermudaIrkManager()

        self.ar = ar.async_get(self.hass)
        self.er = er.async_get(self.hass)
        self.dr = dr.async_get(self.hass)
        self.fr = fr.async_get(self.hass)
        self.have_floors: bool = self.init_floors()

        self._scanners_without_areas: list[str] | None = None  # Tracks any proxies that don't have an area assigned.

        # Track the list of Private BLE devices, noting their entity id
        # and current "last address".
        self.pb_state_sources: dict[str, str | None] = {}

        self.metadevices: dict[str, BermudaDevice] = {}

        self._ad_listener_cancel: Cancellable | None = None

        # Tracks the last stamp that we *actually* saved our config entry. Mostly for debugging,
        # we use a request stamp for tracking our add_job request.
        self.last_config_entry_update: float = 0  # Stamp of last *save-out* of config.data

        # We want to delay the first save-out, since it takes a few seconds for things
        # to stabilise. So set the stamp into the future.
        self.last_config_entry_update_request = (
            monotonic_time_coarse() + SAVEOUT_COOLDOWN
        )  # Stamp for save-out requests

        # AJG 2025-04-23 Disabling, see the commented method below for notes.
        # self.config_entry.async_on_unload(self.hass.bus.async_listen(EVENT_STATE_CHANGED, self.handle_state_changes))

        # First time around we freshen the restored scanner info by
        # forcing a scan of the captured info.
        self._scanner_init_pending = True

        # Scanners whose rssi offset we have announced as found by a fallback
        # (non-address) match, so the INFO log appears once per scanner.
        self._rssi_offset_fallback_logged: set[str] = set()

        self._seed_configured_devices_done = False

        # First time go through the private ble devices to see if there's
        # any there for us to track.
        self._do_private_device_init = True

        # Listen for changes to the device registry and handle them.
        # Primarily for changes to scanners and Private BLE Devices.
        self.config_entry.async_on_unload(
            self.hass.bus.async_listen(EVENT_DEVICE_REGISTRY_UPDATED, self.handle_devreg_changes)
        )

        self.options = {}

        # TODO: This is only here because we haven't set up migration of config
        # entries yet, so some users might not have this defined after an update.
        self.options[CONF_ATTENUATION] = DEFAULT_ATTENUATION
        self.options[CONF_DEVTRACK_TIMEOUT] = DEFAULT_DEVTRACK_TIMEOUT
        self.options[CONF_FLOOR_VOTE] = DEFAULT_FLOOR_VOTE
        self.options[CONF_MAX_RADIUS] = DEFAULT_MAX_RADIUS
        self.options[CONF_MAX_VELOCITY] = DEFAULT_MAX_VELOCITY
        self.options[CONF_REF_POWER] = DEFAULT_REF_POWER
        self.options[CONF_SMOOTHING_SAMPLES] = DEFAULT_SMOOTHING_SAMPLES
        self.options[CONF_UPDATE_INTERVAL] = DEFAULT_UPDATE_INTERVAL
        self.options[CONF_RSSI_OFFSETS] = {}
        self.options[CONF_SCANNER_IDENTITIES] = {}
        self.options[CONF_TRILAT_ENABLED] = DEFAULT_TRILAT_ENABLED
        self.options[CONF_LAYOUT_SOURCE] = DEFAULT_LAYOUT_SOURCE
        self.options[CONF_NEONPLAN_PLAN] = DEFAULT_NEONPLAN_PLAN
        self.options[CONF_NEONPLAN_OWNED] = {}
        self.options[CONF_MAP_PANEL] = DEFAULT_MAP_PANEL
        self.options[CONF_SCANNER_POSITIONS] = {}
        self.options[CONF_ROOM_POLYGONS] = {}
        self.options[CONF_HISTORY_BACKEND] = DEFAULT_HISTORY_BACKEND
        self.options[CONF_HISTORY_DEVICES] = []
        self.options[CONF_HISTORY_RETENTION_DAYS] = DEFAULT_HISTORY_RETENTION_DAYS
        self.options[CONF_HISTORY_MAX_SIZE_MB] = DEFAULT_HISTORY_MAX_SIZE_MB
        self.options[CONF_HISTORY_INFLUX_URL] = ""
        self.options[CONF_HISTORY_INFLUX_ORG] = ""
        self.options[CONF_HISTORY_INFLUX_BUCKET] = ""
        self.options[CONF_HISTORY_INFLUX_TOKEN] = ""
        self.options[CONF_HISTORY_INFLUX_VERIFY_SSL] = DEFAULT_HISTORY_INFLUX_VERIFY_SSL
        self.options[CONF_GEO_ENABLED] = DEFAULT_GEO_ENABLED
        self.options[CONF_GEO_LATITUDE] = None  # None: use HA's home location
        self.options[CONF_GEO_LONGITUDE] = None
        self.options[CONF_GEO_ROTATION] = DEFAULT_GEO_ROTATION
        self.options[CONF_GEO_Y_DOWN] = DEFAULT_GEO_Y_DOWN

        if hasattr(entry, "options"):
            # Firstly, on some calls (specifically during reload after settings changes)
            # we seem to get called with a non-existant config_entry.
            # Anyway... if we DO have one, convert it to a plain dict so we can
            # serialise it properly when it goes into the device and scanner classes.
            for key, val in entry.options.items():
                if key in (
                    CONF_ATTENUATION,
                    CONF_DEVICES,
                    CONF_DEVTRACK_TIMEOUT,
                    CONF_FLOOR_VOTE,
                    CONF_MAX_RADIUS,
                    CONF_MAX_VELOCITY,
                    CONF_REF_POWER,
                    CONF_SMOOTHING_SAMPLES,
                    CONF_RSSI_OFFSETS,
                    CONF_SCANNER_IDENTITIES,
                    CONF_TRILAT_ENABLED,
                    CONF_LAYOUT_SOURCE,
                    CONF_NEONPLAN_PLAN,
                    CONF_NEONPLAN_OWNED,
                    CONF_MAP_PANEL,
                    CONF_SCANNER_POSITIONS,
                    CONF_ROOM_POLYGONS,
                    CONF_HISTORY_BACKEND,
                    CONF_HISTORY_DEVICES,
                    CONF_HISTORY_RETENTION_DAYS,
                    CONF_HISTORY_MAX_SIZE_MB,
                    CONF_HISTORY_INFLUX_URL,
                    CONF_HISTORY_INFLUX_ORG,
                    CONF_HISTORY_INFLUX_BUCKET,
                    CONF_HISTORY_INFLUX_TOKEN,
                    CONF_HISTORY_INFLUX_VERIFY_SSL,
                    CONF_GEO_ENABLED,
                    CONF_GEO_LATITUDE,
                    CONF_GEO_LONGITUDE,
                    CONF_GEO_ROTATION,
                    CONF_GEO_Y_DOWN,
                ):
                    self.options[key] = val

        self.devices: dict[str, BermudaDevice] = {}

        # Trilateration (experimental, off by default). Anchors are the placed scanners,
        # rebuilt with the scanner list; per-device solver state stays here rather than
        # on BermudaDevice so it never reaches dump_devices.
        self._trilat_anchors: dict[str, positioning.Anchor] = {}
        self._trilat_state: dict[str, positioning.TrilatState] = {}
        # The one set of solver parameters for this entry: the live solve and the
        # calibration's position check (calibration_solve) both use it.
        self.solver_params: positioning.SolverParams = positioning.DEFAULT_PARAMS
        self.trilat_last_step_duration: float | None = None  # seconds
        # Only devices whose position is used are solved (see _refresh_positions):
        # count enabled position entities and live map subscriptions per device,
        # plus the position history devices while the recorder runs.
        # _positions_wanted is rebuilt on those changes, never per cycle.
        self._position_consumers: dict[str, int] = {}
        self._positions_wanted: frozenset[str] = frozenset()
        # Room shapes (CONF_ROOM_POLYGONS) by floor, for the Position area sensor, and
        # each tracked device's room hysteresis. Shapes of deleted areas are left out, and
        # a shape without its own floor takes its area's. Keep the registry snapshot used to
        # group the rooms so a live sync can detect floor moves without revalidating every shape.
        self._room_floors = positioning.area_floors(self.ar)
        self._rooms = positioning.build_rooms(self.options, self._room_floors)
        self._room_state: dict[str, positioning.RoomState] = {}
        # Position history (opt-in, off by default): started by async_start_history() at setup.
        self.history_recorder: PositionHistoryRecorder | None = None
        self._history_devices: frozenset[str] = history_wiring.history_devices(self.options)
        self._history_unsub_stop: Cancellable | None = None
        # Since when (monotonic) history has had devices to record but no way to record
        # them, and whether that was logged; see _warn_if_history_idle.
        self._history_idle_since: float | None = None
        self._history_idle_warned = False
        self._refresh_trilat_anchors()
        # self.updaters: dict[str, BermudaPBDUCoordinator] = {}

        # Register the dump_devices service
        hass.services.async_register(
            DOMAIN,
            "dump_devices",
            self.service_dump_devices,
            vol.Schema(
                {
                    vol.Optional("addresses"): cv.string,
                    vol.Optional("configured_devices"): cv.boolean,
                    vol.Optional("redact"): cv.boolean,
                }
            ),
            SupportsResponse.ONLY,
        )

        # Register the record_marker service (ground truth for the position history).
        # Admin-only like dump_devices and the calibration services: markers go into a
        # file or database together with the home's layout, and a non-admin user could
        # otherwise fill it or spoil a walkthrough. The person doing the walkthrough (from
        # the companion app) is an administrator; automations and scripts, which carry no
        # user, are unaffected.
        async_register_admin_service(
            hass,
            DOMAIN,
            "record_marker",
            self.service_record_marker,
            vol.Schema(
                {
                    vol.Required("label"): vol.All(cv.string, vol.Strip, vol.Length(min=1, max=200)),
                    vol.Optional("x"): vol.Any(None, finite_number),
                    vol.Optional("y"): vol.Any(None, finite_number),
                    vol.Optional("floor"): vol.Any(None, cv.string),
                    vol.Optional("area"): vol.Any(None, cv.string),
                    vol.Optional("device"): vol.Any(None, cv.string),
                    vol.Optional("note"): vol.Any(None, cv.string),
                    vol.Optional("duration_s"): vol.Any(
                        None, vol.All(finite_number, vol.Range(min=1, max=MARKER_MAX_DURATION))
                    ),
                }
            ),
            SupportsResponse.OPTIONAL,
        )

        # The calibration helper services (capture RSSI at known spots, fit offsets and attenuation).
        self.calibration = CalibrationManager(hass, self, entry)
        self.calibration.async_register_services()
        entry.async_on_unload(self.calibration.async_shutdown)

        # Register for newly discovered / changed BLE devices
        if self.config_entry is not None:
            self.config_entry.async_on_unload(
                bluetooth.async_register_callback(
                    self.hass,
                    self.async_handle_advert,
                    bluetooth.BluetoothCallbackMatcher(connectable=False),
                    bluetooth.BluetoothScanningMode.ACTIVE,
                )
            )

    @property
    def scanner_list(self):
        return self._scanner_list

    @property
    def get_scanners(self) -> set[BermudaDevice]:
        return self._scanners

    def init_floors(self) -> bool:
        """Check if the system has floors configured, and enable sensors."""
        _have_floors: bool = False
        for area in self.ar.async_list_areas():
            if area.floor_id is not None:
                _have_floors = True
                break
        _LOGGER.debug("Have_floors is %s", _have_floors)
        return _have_floors

    def scanner_list_add(self, scanner_device: BermudaDevice):
        self._scanner_list.add(scanner_device.address)
        self._scanners.add(scanner_device)
        async_dispatcher_send(self.hass, SIGNAL_SCANNERS_CHANGED)

    def scanner_list_del(self, scanner_device: BermudaDevice):
        self._scanner_list.remove(scanner_device.address)
        self._scanners.remove(scanner_device)
        async_dispatcher_send(self.hass, SIGNAL_SCANNERS_CHANGED)

    def get_manufacturer_from_id(self, uuid: int | str) -> tuple[str, bool] | tuple[None, None]:
        """
        An opinionated Bluetooth UUID to Name mapper.

        - uuid must be four hex chars in a string, or an `int`

        Retreives the manufacturer name from the Bluetooth SIG Member UUID listing,
        using a cached copy of https://bitbucket.org/bluetooth-SIG/public/src/main/assigned_numbers/uuids/member_uuids.yaml

        HOWEVER: Bermuda adds some opinionated overrides for the benefit of user clarity:
        - Legal entity names may be overriden with well-known brand names
        - Special-use prefixes may be tagged as such (eg iBeacon etc)
        - Generics can be excluded by setting exclude_generics=True
        """
        if isinstance(uuid, str):
            uuid = int(uuid.replace(":", ""), 16)

        _generic = False
        # Because iBeacon and (soon) GFMD and AppleFindmy etc are common protocols, they
        # don't do a good job of uniquely identifying a manufacturer, so we use them
        # as fallbacks only.
        if uuid == 0x0BA9:
            # allterco robotics, aka...
            _name = "Shelly Devices"
        elif uuid == 0x004C:
            # Apple have *many* UUIDs, but since they don't OEM for others (AFAIK)
            # and only the iBeacon / FindMy adverts seem to be third-partied, match just
            # this one instead of their entire set.
            _name = "Apple Inc."
            _generic = True
        elif uuid == 0x181C:
            _name = "BTHome v1 cleartext"
            _generic = True
        elif uuid == 0x181E:
            _name = "BTHome v1 encrypted"
            _generic = True
        elif uuid == 0xFCD2:
            _name = "BTHome V2"  # Sponsored by Allterco / Shelly
            _generic = True
        elif uuid in self.member_uuids:
            _name = self.member_uuids[uuid]
            # Hardware manufacturers who OEM MAC PHYs etc, or offer the use
            # of their OUIs to third parties (specific known ones can be moved
            # to a case in the above conditions).
            if any(x in _name for x in ["Google", "Realtek"]):
                _generic = True
        elif uuid in self.company_uuids:
            _name = self.company_uuids[uuid]
            _generic = False
        else:
            return (None, None)
        return (_name, _generic)

    async def async_load_manufacturer_ids(self):
        """Import yaml files containing manufacturer name mappings."""
        try:
            # https://bitbucket.org/bluetooth-SIG/public/src/main/assigned_numbers/uuids/member_uuids.yaml
            file_path = self.hass.config.path(
                f"custom_components/{DOMAIN}/manufacturer_identification/member_uuids.yaml"
            )
            mi_yaml = await self.hass.async_add_executor_job(_load_manufacturer_yaml, file_path, "uuids")
            self.member_uuids: dict[int, str] = {member["uuid"]: member["name"] for member in mi_yaml}

            # https://bitbucket.org/bluetooth-SIG/public/src/main/assigned_numbers/company_identifiers/company_identifiers.yaml
            file_path = self.hass.config.path(
                f"custom_components/{DOMAIN}/manufacturer_identification/company_identifiers.yaml"
            )
            ci_yaml = await self.hass.async_add_executor_job(_load_manufacturer_yaml, file_path, "company_identifiers")
            self.company_uuids: dict[int, str] = {member["value"]: member["name"] for member in ci_yaml}
        finally:
            # Ensure that an issue reading these files (which are optional, really) doesn't stop the whole show.
            self._waitingfor_load_manufacturer_ids = False

    @callback
    def handle_devreg_changes(self, ev: Event[EventDeviceRegistryUpdatedData]):
        """
        Update our scanner list if the device registry is changed.

        This catches area changes (on scanners) and any new/changed
        Private BLE Devices.
        """
        if ev.data["action"] == "update":
            _LOGGER.debug("Device registry UPDATE. ev: %s changes: %s", ev, ev.data["changes"])
        else:
            _LOGGER.debug("Device registry has changed. ev: %s", ev)

        device_id = ev.data.get("device_id")

        if ev.data["action"] in {"create", "update"}:
            if device_id is None:
                _LOGGER.error("Received Device Registry create/update without a device_id. ev.data: %s", ev.data)
                return

            # First look for any of our devices that have a stored id on them, it'll be quicker.
            for device in self.devices.values():
                if device.entry_id == device_id:
                    # We matched, most likely a scanner.
                    if device.is_scanner:
                        self._refresh_scanners(force=True)
                        return
            # Didn't match an existing, work through the connections etc.

            # Pull up the device registry entry for the device_id
            if device_entry := self.dr.async_get(ev.data["device_id"]):
                # Work out if it's a device that interests us and respond appropriately.
                for conn_type, _conn_id in device_entry.connections:
                    if conn_type == "private_ble_device":
                        _LOGGER.debug("Trigger updating of Private BLE Devices")
                        self._do_private_device_init = True
                    elif conn_type == "ibeacon":
                        # this was probably us, nothing else to do
                        pass
                    else:
                        for identifier in device_entry.identifiers:
                            # HA device identifiers are expected to be
                            # (domain, id) tuples, but a buggy integration can
                            # register a malformed one (e.g. a bare string that
                            # unpacks into many values). Skip those rather than
                            # letting a ValueError crash the whole handler.
                            if len(identifier) != 2:
                                _LOGGER.debug(
                                    "Ignoring malformed device identifier on %s: %s",
                                    ev.data["device_id"],
                                    identifier,
                                )
                                continue
                            ident_type, ident_id = identifier
                            if ident_type == DOMAIN:
                                # One of our sensor devices!
                                try:
                                    if _device := self.devices[ident_id.lower()]:
                                        _device.name_by_user = device_entry.name_by_user
                                        _device.make_name()
                                except KeyError:
                                    pass
                        # might be a scanner, so let's refresh those
                        _LOGGER.debug("Trigger updating of Scanner Listings")
                        self._scanner_init_pending = True
            else:
                _LOGGER.error(
                    "Received DR update/create but device id does not exist: %s",
                    ev.data["device_id"],
                )

        elif ev.data["action"] == "remove":
            device_found = False
            for scanner in self.get_scanners:
                if scanner.entry_id == device_id:
                    _LOGGER.debug(
                        "Scanner %s removed, trigger update of scanners",
                        scanner.name,
                    )
                    self._scanner_init_pending = True
                    device_found = True
            if not device_found:
                # If we save the private ble device's device_id into devices[].entry_id
                # we could check ev.data["device_id"] against it to decide if we should
                # rescan PBLE devices. But right now we don't, so scan 'em anyway.
                _LOGGER.debug("Opportunistic trigger of update for Private BLE Devices")
                self._do_private_device_init = True
        # The co-ordinator will only get updates if we have created entities already.
        # Since this might not always be the case (say, private_ble_device loads after
        # we do), then we trigger an update here with the expectation that we got a
        # device registry update after the private ble device was created. There might
        # be other corner cases where we need to trigger our own update here, so test
        # carefully and completely if you are tempted to remove / alter this. Bermuda
        # will skip an update cycle if it detects one already in progress.
        # FIXME: self._async_update_data_internal()

    @callback
    def async_handle_advert(
        self,
        service_info: BluetoothServiceInfoBleak,
        change: BluetoothChange,
    ) -> None:
        """
        Handle an incoming advert callback from the bluetooth integration.

        These should come in as adverts are received, rather than on our update schedule.
        The data *should* be as fresh as can be, but actually the backend only sends
        these periodically (mainly when the data changes, I think). So it's no good for
        responding to changing rssi values, but it *is* good for seeding our updates in case
        there are no defined sensors yet (or the defined ones are away).
        """
        # _LOGGER.debug(
        #     "New Advert! change: %s, scanner: %s mac: %s name: %s serviceinfo: %s",
        #     change,
        #     service_info.source,
        #     service_info.address,
        #     service_info.name,
        #     service_info,
        # )

        # If there are no active entities created after Bermuda's
        # initial setup, then no updates will be triggered on the co-ordinator.
        # So let's check if we haven't updated recently, and do so...
        if self.stamp_last_update < monotonic_time_coarse() - (UPDATE_INTERVAL * 2):
            self._async_update_data_internal()

    def _check_all_platforms_created(self, address):
        """Checks if all platforms have finished loading a device's entities."""
        dev = self._get_device(address)
        if dev is not None:
            if all(
                [
                    dev.create_sensor_done,
                    dev.create_tracker_done,
                    dev.create_number_done,
                ]
            ):
                dev.create_all_done = True

    def sensor_created(self, address):
        """Allows sensor platform to report back that sensors have been set up."""
        dev = self._get_device(address)
        if dev is not None:
            dev.create_sensor_done = True
            # _LOGGER.debug("Sensor confirmed created for %s", address)
        else:
            _LOGGER.warning("Very odd, we got sensor_created for non-tracked device")
        self._check_all_platforms_created(address)

    def device_tracker_created(self, address):
        """Allows device_tracker platform to report back that sensors have been set up."""
        dev = self._get_device(address)
        if dev is not None:
            dev.create_tracker_done = True
            # _LOGGER.debug("Device_tracker confirmed created for %s", address)
        else:
            _LOGGER.warning("Very odd, we got sensor_created for non-tracked device")
        self._check_all_platforms_created(address)

    def number_created(self, address):
        """Receives report from number platform that sensors have been set up."""
        dev = self._get_device(address)
        if dev is not None:
            dev.create_number_done = True
        self._check_all_platforms_created(address)

    # def button_created(self, address):
    #     """Receives report from number platform that sensors have been set up."""
    #     dev = self._get_device(address)
    #     if dev is not None:
    #         dev.create_button_done = True
    #     self._check_all_platforms_created(address)

    def count_active_devices(self) -> int:
        """
        Returns the number of bluetooth devices that have recent timestamps.

        Useful as a general indicator of health
        """
        stamp = monotonic_time_coarse() - 10  # seconds
        fresh_count = 0
        for device in self.devices.values():
            if device.last_seen > stamp:
                fresh_count += 1
        return fresh_count

    def count_active_scanners(self, max_age=10) -> int:
        """Returns count of scanners that have recently sent updates."""
        stamp = monotonic_time_coarse() - max_age  # seconds
        fresh_count = 0
        for scanner in self.get_active_scanner_summary():
            if scanner.get("last_stamp", 0) > stamp:
                fresh_count += 1
        return fresh_count

    def get_active_scanner_summary(self) -> list[dict]:
        """
        Returns a list of dicts suitable for seeing which scanners
        are configured in the system and how long it has been since
        each has returned an advertisement.

        Sorted by scanner name, so the list is stable and easy to scan by eye.
        """
        stamp = monotonic_time_coarse()
        return [
            {
                "name": scannerdev.name,
                "address": scannerdev.address,
                "last_stamp": scannerdev.last_seen,
                "last_stamp_age": stamp - scannerdev.last_seen,
            }
            for scannerdev in sorted(self.get_scanners, key=lambda scanner: str(scanner.name).casefold())
        ]

    def _get_device(self, address: str) -> BermudaDevice | None:
        """Search for a device entry based on mac address."""
        # mac_norm tries to return a lower-cased, colon-separated mac address.
        # failing that, it returns the original, lower-cased.
        try:
            return self.devices[mac_norm(address)]
        except KeyError:
            return None

    def _get_or_create_device(self, address: str) -> BermudaDevice:
        mac = mac_norm(address)
        try:
            return self.devices[mac]
        except KeyError:
            self.devices[mac] = device = BermudaDevice(mac, self)
            return device

    async def _async_update_data(self):
        """Implementation of DataUpdateCoordinator update_data function."""
        # return False
        self._async_update_data_internal()

    def _async_update_data_internal(self):
        """
        The primary update loop that processes almost all data in Bermuda.

        This works only with local data, so should be cheap to run
        (no network requests made etc). This function takes care of:

        - gathering all bluetooth adverts since last run and saving them into
          Bermuda's device objects
        - Updating all metadata
        - Performing rssi and statistical calculations
        - Making area determinations
        - (periodically) pruning device entries

        """
        if self._waitingfor_load_manufacturer_ids:
            _LOGGER.debug("Waiting for BT data load...")
            return True
        if self.update_in_progress:
            # Eeep!
            _LOGGER_SPAM_LESS.warning("update_still_running", "Previous update still running, skipping this cycle.")
            return False
        self.update_in_progress = True

        try:  # so we can still clean up update_in_progress
            nowstamp = monotonic_time_coarse()

            # The main "get all adverts from the backend" part.
            result_gather_adverts = self._async_gather_advert_data()

            self.update_metadevices()

            # Calculate per-device data
            #
            # Scanner entries have been loaded up with latest data, now we can
            # process data for all devices over all scanners.
            for device in self.devices.values():
                # Recalculate smoothed distances, last_seen etc
                device.calculate_data()

            self._update_floor_roster(nowstamp)
            self._refresh_areas_by_min_distance()

            # Estimated positions read the area result (for the floor gate), never the reverse.
            if self.options.get(CONF_TRILAT_ENABLED):
                self._refresh_positions(nowstamp)
                if self._rooms:
                    # The Position area sensor's room: a separate result, never the Area.
                    self._refresh_position_areas(nowstamp)
                if self.history_recorder is not None:
                    self._record_history_samples(nowstamp)
            if self.history_recorder is not None and self._history_devices:
                self._warn_if_history_idle(nowstamp)

            # We might need to freshen deliberately on first start if no new scanners
            # were discovered in the first scan update. This is likely if nothing has changed
            # since the last time we booted.
            # if self._do_full_scanner_init:
            #     if not self._refresh_scanners():
            #         # _LOGGER.debug("Failed to refresh scanners, likely config entry not ready.")
            #         # don't fail the update, just try again next time.
            #         # self.last_update_success = False
            #         pass

            # If any *configured* devices have not yet been seen, create device
            # entries for them so they will claim the restored sensors in HA
            # (this prevents them from restoring at startup as "Unavailable" if they
            # are not currently visible, and will instead show as "Unknown" for
            # sensors and "Away" for device_trackers).
            #
            # This isn't working right if it runs once. Bodge it for now (cost is low)
            # and sort it out when moving to device-based restoration (ie using DR/ER
            # to decide what devices to track and deprecating CONF_DEVICES)
            #
            # if not self._seed_configured_devices_done:
            for _source_address in self.options.get(CONF_DEVICES, []):
                self._get_or_create_device(_source_address)
            self._seed_configured_devices_done = True

            # Trigger creation of any new entities
            #
            # The devices are all updated now (and any new scanners and beacons seen have been added),
            # so let's ensure any devices that we create sensors for are set up ready to go.
            for address, device in self.devices.items():
                if device.create_sensor:
                    if not device.create_all_done:
                        _LOGGER.debug("Firing device_new for %s (%s)", device.name, address)
                        # Note that the below should be OK thread-wise, debugger indicates this is being
                        # called by _run in events.py, so pretty sure we are "in the event loop".
                        async_dispatcher_send(self.hass, SIGNAL_DEVICE_NEW, address)

            # Device Pruning (only runs periodically)
            self.prune_devices()

        finally:
            # end of async update
            self.update_in_progress = False

        self.stamp_last_update_started = nowstamp
        self.stamp_last_update = monotonic_time_coarse()
        self.last_update_success = True
        return result_gather_adverts

    def _async_gather_advert_data(self):
        """Perform the gathering of backend Bluetooth Data and updating scanners and devices."""
        nowstamp = monotonic_time_coarse()
        _timestamp_cutoff = nowstamp - min(PRUNE_TIME_DEFAULT, PRUNE_TIME_UNKNOWN_IRK)

        # Pick up scanners that have come or gone, and re-read them all in
        # full if something has asked for that since the last cycle.
        self._refresh_scanners()

        for ha_scanner in self._hascanners:
            # Create / Get the BermudaDevice for this scanner
            scanner_device = self._get_device(ha_scanner.source)

            if scanner_device is None:
                # Looks like a scanner we haven't met, refresh the list.
                self._refresh_scanners(force=True)
                scanner_device = self._get_device(ha_scanner.source)

            if scanner_device is None:
                # Highly unusual. If we can't find an entry for the scanner
                # maybe it's from an integration that's not yet loaded, or
                # perhaps it's an unexpected type that we don't know how to
                # find.
                _LOGGER_SPAM_LESS.error(
                    f"missing_scanner_entry_{ha_scanner.source}",
                    "Failed to find config for scanner %s, this is probably a bug.",
                    ha_scanner.source,
                )
                continue

            scanner_device.async_as_scanner_update(ha_scanner)

            # Now go through the scanner's adverts and send them to our device objects.
            for bledevice, advertisementdata in ha_scanner.discovered_devices_and_advertisement_data.values():
                if adstamp := scanner_device.async_as_scanner_get_stamp(bledevice.address):
                    if adstamp < self.stamp_last_update_started - 3:
                        # skip older adverts that should already have been processed
                        continue
                if advertisementdata.rssi == -127:
                    # BlueZ is pushing bogus adverts for paired but absent devices.
                    continue

                device = self._get_or_create_device(bledevice.address)
                device.process_advertisement(scanner_device, advertisementdata)

        # end of for ha_scanner loop
        return True

    def prune_devices(self, force_pruning=False):
        """
        Scan through all collected devices, and remove those that meet Pruning criteria.

        By default no pruning will be done if it has been performed within the last
        PRUNE_TIME_INTERVAL, unless the force_pruning flag is set to True.
        """
        if self.stamp_last_prune > monotonic_time_coarse() - PRUNE_TIME_INTERVAL and not force_pruning:
            # We ran recently enough, bail out.
            return
        # stamp the run.
        nowstamp = self.stamp_last_prune = monotonic_time_coarse()
        stamp_known_irk = nowstamp - PRUNE_TIME_KNOWN_IRK
        stamp_unknown_irk = nowstamp - PRUNE_TIME_UNKNOWN_IRK

        # Prune redaction data
        if self.stamp_redactions_expiry is not None and self.stamp_redactions_expiry < nowstamp:
            _LOGGER.debug("Clearing redaction data (%d items)", len(self.redactions))
            self.redactions.clear()
            self.stamp_redactions_expiry = None

        # Prune any IRK MACs that have expired
        self.irk_manager.async_prune()

        # Prune devices.
        prune_list: list[str] = []  # list of addresses to be pruned
        prunable_stamps: dict[str, float] = {}  # dict of potential prunees if we need to be more aggressive.

        # An iBeacon nobody tracks and nobody has heard for a day goes, along
        # with its metadevice. Without this, the source-keeper loop below
        # always keeps each beacon's newest source, so every distinct beacon
        # ever heard (a shop, a neighbour, a passing car) stayed in devices and
        # metadevices for good. Once the metadevice is gone its source is an
        # ordinary stale MAC and the sweep below prunes it.
        stale_beacons = [
            address
            for address, metadevice in self.metadevices.items()
            if METADEVICE_IBEACON_DEVICE in metadevice.metadevice_type
            and not metadevice.create_sensor
            and (metadevice.last_seen or 0) < nowstamp - PRUNE_TIME_DEFAULT
        ]
        for address in stale_beacons:
            _LOGGER.debug("Pruning stale untracked iBeacon %s", address)
            del self.metadevices[address]
            self.devices.pop(address, None)

        metadevice_source_keepers = set()
        for metadevice in self.metadevices.values():
            if len(metadevice.metadevice_sources) > 0:
                # Always keep the most recent source, which we keep in index 0.
                # This covers static iBeacon sources, and possibly IRKs that might exceed
                # the spec lifetime but are going stale because they're away for a bit.
                _first = True
                for address in metadevice.metadevice_sources:
                    if _device := self._get_device(address):
                        if _first or _device.last_seen > stamp_known_irk:
                            # The source has been seen within the spec's limits, keep it.
                            metadevice_source_keepers.add(address)
                            _first = False
                        else:
                            # It's too old to be an IRK, and otherwise we'll auto-detect it,
                            # so let's be rid of it.
                            prune_list.append(address)

        for device_address, device in self.devices.items():
            # Prune any devices that haven't been heard from for too long, but only
            # if we aren't actively tracking them and it's a traditional MAC address.
            # We just collect the addresses first, and do the pruning after exiting this iterator
            #
            # Reduced selection criteria - basically if if's not:
            # - a scanner (beacuse we need those!)
            # - any metadevice less than 15 minutes old (PRUNE_TIME_KNOWN_IRK)
            # - a private_ble device (because they will re-create anyway, plus we auto-sensor them
            # - create_sensor
            # then it should be up for pruning. A stale iBeacon that we don't actually track
            # should totally be pruned if it's no longer around.
            if (
                device_address not in metadevice_source_keepers
                and device_address not in self.metadevices
                and device_address not in self.scanner_list
                and (not device.create_sensor)  # Not if we track the device
                and (not device.is_scanner)  # redundant, but whatevs.
                and device.address_type != BDADDR_TYPE_NOT_MAC48
            ):
                if device.address_type == BDADDR_TYPE_RANDOM_RESOLVABLE:
                    # This is an *UNKNOWN* IRK source address, or a known one which is
                    # well and truly stale (ie, not in keepers).
                    # We prune unknown irk's aggressively because they pile up quickly
                    # in high-density situations, and *we* don't need to hang on to new
                    # enrollments because we'll seed them from PBLE.
                    if device.last_seen < stamp_unknown_irk:
                        _LOGGER.debug(
                            "Marking stale (%ds) Unknown IRK address for pruning: [%s] %s",
                            nowstamp - device.last_seen,
                            device_address,
                            device.name,
                        )
                        prune_list.append(device_address)
                    elif device.last_seen < nowstamp - 200:  # BlueZ cache time
                        # It's not stale, but we will prune it if we can't make our
                        # quota of PRUNE_MAX_COUNT we'll shave these off too.

                        # Note that because BlueZ doesn't give us timestamps, we guess them
                        # based on whether the rssi has changed. If we delete our existing
                        # device we have nothing to compare too and will forever churn them.
                        # This can change if we drop support for BlueZ or we find a way to
                        # make stamps (we could also just keep a separate list but meh)
                        prunable_stamps[device_address] = device.last_seen

                elif device.last_seen < nowstamp - PRUNE_TIME_DEFAULT:
                    # It's a static address, and stale.
                    _LOGGER.debug(
                        "Marking old device entry for pruning: %s",
                        device.name,
                    )
                    prune_list.append(device_address)
                else:
                    # Device is static, not tracked, not so old, but we might have to prune it anyway
                    prunable_stamps[device_address] = device.last_seen

            # Do nothing else at this level without excluding the keepers first.

        prune_quota_shortfall = len(self.devices) - len(prune_list) - PRUNE_MAX_COUNT
        if prune_quota_shortfall > 0:
            # We need to find more addresses to prune. Perhaps we live
            # in a busy train station, or are under some sort of BLE-MAC
            # DOS-attack.
            if len(prunable_stamps) > 0:
                # Sort the prunables by timestamp ascending
                sorted_addresses = sorted([(v, k) for k, v in prunable_stamps.items()])
                cutoff_index = min(len(sorted_addresses), prune_quota_shortfall)

                _LOGGER.debug(
                    "Prune quota short by %d. Pruning %d extra devices (down to age %0.2f seconds)",
                    prune_quota_shortfall,
                    cutoff_index,
                    nowstamp - sorted_addresses[cutoff_index - 1][0],
                )
                # pylint: disable-next=unused-variable
                for _stamp, address in sorted_addresses[:cutoff_index]:
                    prune_list.append(address)
            else:
                _LOGGER.warning(
                    "Need to prune another %s devices to make quota, but no extra prunables available",
                    prune_quota_shortfall,
                )
        else:
            _LOGGER.debug(
                "Pruning %d available MACs, we are inside quota by %d.", len(prune_list), prune_quota_shortfall * -1
            )

        # ###############################################
        # Prune_list is now ready to action. It contains no keepers, and is already
        # expanded if necessary to meet quota, as much as we can.

        # Prune the source devices.
        #
        # Note that prune_list can legitimately contain the same address twice:
        # it is appended to from three independent places (the metadevice-source
        # sweep, the main device sweep, and the quota top-up), and those
        # selections overlap. A stale IRK source older than PRUNE_TIME_KNOWN_IRK
        # (960s) satisfies *both* the metadevice sweep's `last_seen >
        # stamp_known_irk` test and the main sweep's `last_seen <
        # stamp_unknown_irk` (240s) test, so it gets appended by each. Deleting
        # it a second time used to raise KeyError, which propagated out of
        # prune_devices and aborted the entire update cycle
        # ("Unexpected error fetching bermuda data").
        #
        # Use pop() rather than del so a repeated address is a no-op, and
        # de-duplicate for the debug log while preserving order.
        for device_address in dict.fromkeys(prune_list):
            _LOGGER.debug("Acting on prune list for %s", device_address)
            self.devices.pop(device_address, None)

        # Clean out the scanners dicts in metadevices and scanners
        # (scanners will have entries if they are also beacons, although
        # their addresses should never get stale, but one day someone will
        # have a beacon that uses randomised source addresses for some reason.
        #
        # Just brute-force all devices, because it was getting a bit hairy
        # ensuring we hit the right ones, and the cost is fairly low and periodic.
        for device in self.devices.values():
            # if (
            #     device.is_scanner
            #     or METADEVICE_PRIVATE_BLE_DEVICE in device.metadevice_type
            #     or METADEVICE_IBEACON_DEVICE in device.metadevice_type
            # ):
            # clean out the metadevice_sources field
            for address in prune_list:
                if address in device.metadevice_sources:
                    device.metadevice_sources.remove(address)

            # clean out the device/scanner advert pairs
            for advert_tuple in list(device.adverts.keys()):
                if device.adverts[advert_tuple].device_address in prune_list:
                    _LOGGER.debug(
                        "Pruning metadevice advert %s aged %ds",
                        advert_tuple,
                        nowstamp - device.adverts[advert_tuple].stamp,
                    )
                    del device.adverts[advert_tuple]

    def discover_private_ble_metadevices(self):
        """
        Access the Private BLE Device integration to find metadevices to track.

        This function sets up the skeleton metadevice entry for Private BLE (IRK)
        devices, ready for update_metadevices to manage.
        """
        if self._do_private_device_init:
            self._do_private_device_init = False
            _LOGGER.debug("Refreshing Private BLE Device list")

            # Iterate through the Private BLE Device integration's entities,
            # and ensure for each "device" we create a source device.
            # pb here means "private ble device"
            pb_entries = self.hass.config_entries.async_entries(DOMAIN_PRIVATE_BLE_DEVICE, include_disabled=False)
            for pb_entry in pb_entries:
                pb_entities = self.er.entities.get_entries_for_config_entry_id(pb_entry.entry_id)
                # This will be a list of entities for a given private ble device,
                # let's pull out the device_tracker one, since it has the state
                # info we need.
                for pb_entity in pb_entities:
                    if pb_entity.domain == Platform.DEVICE_TRACKER:
                        # We found a *device_tracker* entity for the private_ble device.
                        _LOGGER.debug(
                            "Found a Private BLE Device Tracker! %s",
                            pb_entity.entity_id,
                        )

                        # Grab the device entry (for the name, mostly)
                        if pb_entity.device_id is not None:
                            pb_device = self.dr.async_get(pb_entity.device_id)
                        else:
                            pb_device = None

                        # Grab the current state (so we can access the source address attrib)
                        pb_state = self.hass.states.get(pb_entity.entity_id)

                        if pb_state:  # in case it's not there yet
                            pb_source_address = pb_state.attributes.get("current_address", None)
                        else:
                            # Private BLE Device hasn't yet found a source device
                            pb_source_address = None

                        # Get the IRK of the device, which we will use as the address
                        # for the metadevice.
                        # As of 2024.4.0b4 Private_ble appends _device_tracker to the
                        # unique_id of the entity, while we really want to know
                        # the actual IRK, so handle either case by splitting it:
                        _irk = pb_entity.unique_id.split("_")[0]

                        # Create our Meta-Device and tag it up...
                        metadevice = self._get_or_create_device(_irk)
                        # Since user has already configured the Private BLE Device, we
                        # always create sensors for them.
                        metadevice.create_sensor = True

                        # Set a nice name
                        if pb_device:
                            metadevice.name_by_user = pb_device.name_by_user
                            metadevice.name_devreg = pb_device.name
                            metadevice.make_name()

                        # Ensure we track this PB entity so we get source address updates.
                        if pb_entity.entity_id not in self.pb_state_sources:
                            self.pb_state_sources[pb_entity.entity_id] = None  # FIXME: why none?

                        # Add metadevice to list so it gets included in update_metadevices
                        if metadevice.address not in self.metadevices:
                            self.metadevices[metadevice.address] = metadevice

                        if pb_source_address is not None:
                            # We've got a source MAC address!
                            pb_source_address = mac_norm(pb_source_address)

                            # Set up and tag the source device entry
                            source_device = self._get_or_create_device(pb_source_address)
                            source_device.metadevice_type.add(METADEVICE_TYPE_PRIVATE_BLE_SOURCE)

                            # Add source address. Don't remove anything, as pruning takes care of that.
                            if pb_source_address not in metadevice.metadevice_sources:
                                metadevice.metadevice_sources.insert(0, pb_source_address)

                            # Update state_sources so we can track when it changes
                            self.pb_state_sources[pb_entity.entity_id] = pb_source_address

                        else:
                            _LOGGER.debug(
                                "No address available for PB Device %s",
                                pb_entity.entity_id,
                            )

    def register_ibeacon_source(self, source_device: BermudaDevice):
        """
        Create or update the meta-device for tracking an iBeacon.

        This should be called each time we discover a new address advertising
        an iBeacon. This might happen only once at startup, but will also
        happen each time a new MAC address is used by a given iBeacon,
        or each time an existing MAC sends a *new* iBeacon(!)

        This does not update the beacon's details (distance etc), that is done
        in the update_metadevices function after all data has been gathered.
        """
        if METADEVICE_TYPE_IBEACON_SOURCE not in source_device.metadevice_type:
            _LOGGER.error(
                "Only IBEACON_SOURCE devices can be used to see a beacon metadevice. %s is not",
                source_device.name,
            )
        if source_device.beacon_unique_id is None:
            _LOGGER.error("Source device %s is not a valid iBeacon!", source_device.name)
        else:
            metadevice = self._get_or_create_device(source_device.beacon_unique_id)
            if len(metadevice.metadevice_sources) == 0:
                # #### NEW METADEVICE #####
                # (do one-off init stuff here)
                if metadevice.address not in self.metadevices:
                    self.metadevices[metadevice.address] = metadevice

                # Copy over the beacon attributes
                metadevice.name_bt_serviceinfo = source_device.name_bt_serviceinfo
                metadevice.name_bt_local_name = source_device.name_bt_local_name
                metadevice.beacon_unique_id = source_device.beacon_unique_id
                metadevice.beacon_major = source_device.beacon_major
                metadevice.beacon_minor = source_device.beacon_minor
                metadevice.beacon_power = source_device.beacon_power
                metadevice.beacon_uuid = source_device.beacon_uuid

                # Check if we should set up sensors for this beacon
                if metadevice.address.upper() in self.options.get(CONF_DEVICES, []):
                    # This is a meta-device we track. Flag it for set-up:
                    metadevice.create_sensor = True

            # #### EXISTING METADEVICE ####
            # (only do things that might have to change when MAC address cycles etc)

            if source_device.address not in metadevice.metadevice_sources:
                # We have a *new* source device.
                # insert this device as a known source
                metadevice.metadevice_sources.insert(0, source_device.address)

                # If we have a new / better name, use that..
                metadevice.name_bt_serviceinfo = metadevice.name_bt_serviceinfo or source_device.name_bt_serviceinfo
                metadevice.name_bt_local_name = metadevice.name_bt_local_name or source_device.name_bt_local_name

    def update_metadevices(self):
        """
        Create or update iBeacon, Private_BLE and other meta-devices from
        the received advertisements.

        This must be run on each update cycle, after the calculations for each source
        device is done, since we will copy their results into the metadevice.

        Area matching and trilateration will be performed *after* this, as they need
        to consider the full collection of sources, not just the ones of a single
        source device.
        """
        # First seed the Private BLE metadevice skeletons. It will only do anything
        # if the self._do_private_device_init flag is set.
        # FIXME: Can we delete this? pble's should create at realtime as they
        # are detected now.
        self.discover_private_ble_metadevices()

        # iBeacon devices should already have their metadevices created, so nothing more to
        # set up for them.

        for metadevice in self.metadevices.values():
            # Find every known source device and copy their adverts in.

            # Keep track of whether we want to recalculate the name fields at the end.
            _want_name_update = False
            _sources_to_remove = []

            for source_address in metadevice.metadevice_sources:
                # Get the BermudaDevice holding those adverts
                # TODO: Verify it's OK to not create here. Problem is that if we do create,
                # it causes a binge/purge cycle during pruning since it has no adverts on it.
                source_device = self._get_device(source_address)
                if source_device is None:
                    # No ads current in the backend for this one. Not an issue, the mac might be old
                    # or now showing up yet.
                    # _LOGGER_SPAM_LESS.debug(
                    #     f"metaNoAdsFor_{metadevice.address}_{source_address}",
                    #     "Metadevice %s: no adverts for source MAC %s found during update_metadevices",
                    #     metadevice.__repr__(),
                    #     source_address,
                    # )
                    continue

                if (
                    METADEVICE_IBEACON_DEVICE in metadevice.metadevice_type
                    and metadevice.beacon_unique_id != source_device.beacon_unique_id
                ):
                    # This source device no longer has the same ibeacon uuid+maj+min as
                    # the metadevice has.
                    # Some iBeacons (specifically Bluecharms) change uuid on movement.
                    #
                    # This source device has changed its uuid, so we won't track it against
                    # this metadevice any more / for now, and we will also remove
                    # the existing scanner entries on the metadevice, to ensure it goes
                    # `unknown` immediately (assuming no other source devices show up)
                    #
                    # Note that this won't quick-away devices that change their MAC at the
                    # same time as changing their uuid (like manually altering the beacon
                    # in an Android 15+), since the old source device will still be a match.
                    # and will be subject to the nomal DEVTRACK_TIMEOUT.
                    #
                    _LOGGER.debug(
                        "Source %s for metadev %s changed iBeacon identifiers, severing", source_device, metadevice
                    )
                    for key_address, key_scanner in list(metadevice.adverts):
                        if key_address == source_device.address:
                            del metadevice.adverts[(key_address, key_scanner)]
                    if source_device.address in metadevice.metadevice_sources:
                        # Remove this source from the list once we're done iterating on it
                        _sources_to_remove.append(source_device.address)
                    continue  # to next metadevice_source

                # Copy every ADVERT_TUPLE into our metadevice
                for advert_tuple in source_device.adverts:
                    metadevice.adverts[advert_tuple] = source_device.adverts[advert_tuple]

                # Update last_seen if the source is newer.
                if metadevice.last_seen < source_device.last_seen:
                    metadevice.last_seen = source_device.last_seen

                # If not done already, set the source device's ref_power from our own. This will cause
                # the source device and all its scanner entries to update their
                # distance measurements. This won't affect Area wins though, because
                # they are "relative", not absolute.

                # FIXME: This has two potential bugs:
                # - if multiple metadevices share a source, they will
                #   "fight" over their preferred ref_power, if different.
                # - The non-meta device (if tracked) will receive distances
                #   based on the meta device's ref_power.
                # - The non-meta device if tracked will have its own ref_power ignored.
                #
                # None of these are terribly awful, but worth fixing.

                # Note we are setting the ref_power on the source_device, not the
                # individual scanner entries (it will propagate to them though)
                if source_device.ref_power != metadevice.ref_power:
                    source_device.set_ref_power(metadevice.ref_power)

                # anything that isn't already set to something interesting, overwrite
                # it with the new device's data.
                #
                # NOTE: This used to be written as a generic `for key, val in
                # source_device.items(): ...` loop with `val is any([...])`, on the
                # assumption that BermudaDevice's dict-subclassing made attribute
                # access available via .items()/[key]. It doesn't - BermudaDevice
                # stores everything as plain instance attributes, so .items() was
                # always empty and this block was silently a no-op. `is any([...])`
                # was also wrong (any() returns a bool; that's an identity check
                # against True/False, not a membership test). Iterate the specific
                # attributes we actually mean to copy instead.
                for attr in ("name_bt_local_name", "name_bt_serviceinfo", "manufacturer"):
                    val = getattr(source_device, attr)
                    if val not in (None, False) and getattr(metadevice, attr) in (None, False):
                        setattr(metadevice, attr, val)
                        _want_name_update = True

                if _want_name_update:
                    metadevice.make_name()

                # Anything that's VERY interesting, overwrite it regardless of what's already there:
                # INTERESTING:
                for attr in ("beacon_major", "beacon_minor", "beacon_power", "beacon_unique_id", "beacon_uuid"):
                    val = getattr(source_device, attr)
                    if val not in (None, False):
                        setattr(metadevice, attr, val)
                        # _want_name_update = True
            # Done iterating sources, remove any to be dropped
            for source in _sources_to_remove:
                metadevice.metadevice_sources.remove(source)
            if _want_name_update:
                metadevice.make_name()

    def dt_mono_to_datetime(self, stamp) -> datetime:
        """Given a monotonic timestamp, convert to datetime object."""
        age = monotonic_time_coarse() - stamp
        return now() - timedelta(seconds=age)

    def dt_mono_to_age(self, stamp) -> str:
        """Convert monotonic timestamp to age (eg: "6 seconds ago")."""
        return get_age(self.dt_mono_to_datetime(stamp))

    def resolve_area_name(self, area_id) -> str | None:
        """
        Given an area_id, return the current area name.

        Will return None if the area id does *not* resolve to a single
        known area name.
        """
        areas = self.ar.async_get_area(area_id)
        if hasattr(areas, "name"):
            return getattr(areas, "name", "invalid_area")
        return None

    def _refresh_areas_by_min_distance(self):
        """Set area for ALL devices based on closest beacon."""
        area_selection.refresh_areas_by_min_distance(self.devices.values(), self._refresh_area_by_min_distance)

    def _update_floor_roster(self, nowstamp: float) -> None:
        """Count the scanners on each floor, once per cycle, for the floor vote (None while it is off)."""
        self._floor_roster = (
            area_selection.count_scanners_by_floor(self._scanners, nowstamp)
            if self.options.get(CONF_FLOOR_VOTE)
            else None
        )

    # The Area-test results class now lives in area_selection; kept here for existing callers.
    AreaTests = area_selection.AreaTests

    def _refresh_area_by_min_distance(self, device: BermudaDevice):
        """Very basic Area setting by finding closest proxy to a given device."""
        area_selection.refresh_area_by_min_distance(
            device, self.options, floor_roster=getattr(self, "_floor_roster", None)
        )

    def _refresh_scanners(self, force=False):
        """
        Refresh data on existing scanner objects, and rebuild if scannerlist has changed.

        Called on every update cycle, this handles the *fast* updates (such as updating
        timestamps). If it detects that the list of scanners has changed (or is called
        with force=True) then the full list of scanners will be rebuild by calling
        _rebuild_scanners.

        A pending request (startup, or a device registry change that might
        concern a scanner) is served once, as a forced rebuild, and cleared:
        it used to stay set for good, which only went unnoticed because
        force was ignored.
        """
        if self._scanner_init_pending:
            self._scanner_init_pending = False
            force = True
        if self._rebuild_scanner_list(force=force):
            self._refresh_scanner_rssi_offsets()
            self._refresh_trilat_anchors()

    def _refresh_scanner_rssi_offsets(self) -> None:
        """
        Resolve the saved per-scanner RSSI offsets onto the current scanners.

        Offsets are saved keyed by scanner address, with the scanner's unique_id
        alongside in CONF_SCANNER_IDENTITIES. An offset saved under an address the
        scanner no longer uses (eg ESPHome 2025.3 switching from the WiFi MAC to the
        BLE MAC) is found again by unique_id, see scanner_identity.py.

        Runs only when the scanner list was rebuilt (options changes reload the
        whole entry), so the per-advert read is a plain attribute lookup.

        An offset found by a fallback rule rather than by exact address is
        logged once per scanner at INFO: after upgrading, an offset that had
        been silently ignored since the scanner's address changed becomes
        active again, and the user should be able to see why.
        """
        offsets = self.options.get(CONF_RSSI_OFFSETS) or {}
        identities = self.options.get(CONF_SCANNER_IDENTITIES) or {}
        matches = {
            match.address: match
            for match in resolve_scanner_entries(offsets, self._scanners, unique_ids=identities).values()
        }
        for scanner in self._scanners:
            match = matches.get(scanner.address)
            value = offsets[match.key] if match is not None else 0
            try:
                offset = float(value)
            except (TypeError, ValueError, OverflowError):
                _LOGGER.warning("Ignoring invalid rssi offset %r for scanner %s", value, scanner.name)
                offset = 0
            if not math.isfinite(offset):
                offset = 0
            if (
                match is not None
                and match.method != MATCH_ADDRESS
                and offset
                and scanner.address not in self._rssi_offset_fallback_logged
            ):
                self._rssi_offset_fallback_logged.add(scanner.address)
                _LOGGER.info(
                    "Applying rssi offset %s to scanner %s (%s): it was saved under address %s and "
                    "is matched by %s. Re-save the scanner offsets in Bermuda's calibration options "
                    "to store it under the current address",
                    offset,
                    scanner.name,
                    scanner.address,
                    match.key,
                    match.method,
                )
            scanner.rssi_offset = offset

    @callback
    def apply_layout(self, layout: dict[str, dict]) -> None:
        """Apply positions, shapes and ownership together, preserving unrelated tracking state."""
        rooms_changed = self.options[CONF_ROOM_POLYGONS] != layout[CONF_ROOM_POLYGONS]
        self.options.update(layout)
        self._refresh_rooms(shapes_changed=rooms_changed)
        # Also records the new layout (including rooms) when history is on.
        self._refresh_trilat_anchors()
        # An open map fetches the layout once, and this change does not reload the entry.
        async_dispatcher_send(self.hass, SIGNAL_LAYOUT_CHANGED)

    @callback
    def refresh_room_floors(self) -> None:
        """Follow registry moves even when a live sync has no option changes to apply."""
        if self.options[CONF_ROOM_POLYGONS] and self._refresh_rooms(shapes_changed=False):
            self._record_history_layout()
            async_dispatcher_send(self.hass, SIGNAL_LAYOUT_CHANGED)

    def _refresh_rooms(self, *, shapes_changed: bool) -> bool:
        """Reset room tracking only when the effective shapes or their floors change."""
        floors = positioning.area_floors(self.ar)
        if not shapes_changed and floors == self._room_floors:
            return False
        rooms = positioning.build_rooms(self.options, floors)
        self._room_floors = floors
        if rooms == self._rooms:
            return False
        had_rooms = bool(self._rooms)
        self._rooms = rooms
        for address in self._room_state:
            if device := self.devices.get(address):
                positioning.clear_position_area(device)
        self._room_state.clear()
        if rooms and not had_rooms:
            async_dispatcher_send(self.hass, SIGNAL_ROOMS_AVAILABLE)
        return True

    def _refresh_trilat_anchors(self) -> None:
        """
        Resolve the saved scanner positions onto the current scanners.

        Runs at init, when the scanner list is rebuilt and on layout changes.
        A position saved under an address the scanner no longer uses is
        found again by its stored unique_id, see positioning.build_anchors.
        """
        self._trilat_anchors = positioning.build_anchors(self)
        if self._trilat_anchors:
            _LOGGER.debug(
                "Trilateration anchors: %d placed scanners, per floor %s",
                len(self._trilat_anchors),
                positioning.placed_per_floor(self._trilat_anchors),
            )
        self._record_history_layout()

    @callback
    def async_add_position_consumer(self, address: str) -> Callable[[], None]:
        """
        Count a consumer of ``address``'s position, so the device is solved.

        Called by the Position, Position area and map tracker entities when they
        are added to Home Assistant, and by the live map when it subscribes.
        Returns the callback to run on entity removal or unsubscribe.
        """
        self._position_consumers[address] = self._position_consumers.get(address, 0) + 1
        self._update_positions_wanted()
        removed = False

        @callback
        def remove() -> None:
            nonlocal removed
            if removed:
                return
            removed = True
            count = self._position_consumers.get(address, 0) - 1
            if count > 0:
                self._position_consumers[address] = count
            else:
                self._position_consumers.pop(address, None)
            self._update_positions_wanted()

        return remove

    def _update_positions_wanted(self) -> None:
        """Rebuild the set of devices to solve for entities, the live map and position history."""
        wanted = set(self._position_consumers)
        if self.history_recorder is not None:
            wanted.update(self._history_devices)
        self._positions_wanted = frozenset(wanted)

    def _refresh_positions(self, nowstamp: float) -> None:
        """
        Estimate x/y for the tracked devices whose position is used, from their ranges to placed scanners.

        Runs after area selection, whenever trilateration is enabled. Only a
        tracked (create_sensor) device in ``_positions_wanted`` is solved: one
        with an enabled Position, Position area or map tracker entity, a live
        map subscription, or a selection for position history while it records.
        The Position sensors and map trackers are disabled by default, so
        turning trilateration on costs nothing until one is enabled. An open
        Bermuda map subscription also counts as a position consumer, for each
        device it shows, until it is closed. A device is solved only if at
        least one scanner is placed and it has an advert newer than at its
        last solve. Otherwise its previous fix becomes stale after
        TRILAT_STALE_AFTER seconds, even if every placed scanner disappears.
        A device that stops being tracked or wanted has its position cleared. The step is timed, with a (rate-limited)
        warning if it overruns TRILAT_STEP_WARN.
        """
        started = time.perf_counter()
        anchors = self._trilat_anchors
        state_by_device = self._trilat_state
        solved = tracked = 0
        for address in self._positions_wanted:
            device = self.devices.get(address)
            if device is None or not device.create_sensor:
                continue
            tracked += 1
            state = state_by_device.get(address)
            if state is None:
                state = state_by_device[address] = positioning.TrilatState()
            if anchors and (newest := positioning.newest_advert_stamp(device)) > state.advert_stamp:
                state.advert_stamp = newest
                positioning.solve_device(device, anchors, nowstamp, self.options, state, params=self.solver_params)
                solved += 1
            elif device.position_status != positioning.STATUS_STALE and positioning.fix_is_stale(
                device.position_stamp, nowstamp
            ):
                device.position_status = positioning.STATUS_STALE
        if len(state_by_device) > tracked:
            # Forget devices that were pruned, and clear those no longer tracked or
            # wanted, so status_histogram and dump_devices do not show a frozen fix.
            for address in list(state_by_device):
                device = self.devices.get(address)
                if device is None or not device.create_sensor or address not in self._positions_wanted:
                    del state_by_device[address]
                    if device is not None:
                        positioning.clear_fix(device)
        elapsed = time.perf_counter() - started
        self.trilat_last_step_duration = elapsed
        if elapsed > TRILAT_STEP_WARN:
            _LOGGER_SPAM_LESS.warning(
                "trilat_step_slow",
                "Position estimation took %.1f ms this cycle (%d devices solved, %d anchors)",
                elapsed * 1000,
                solved,
                len(anchors),
            )

    def _refresh_position_areas(self, nowstamp: float) -> None:
        """
        Place each solved device's published fix in a drawn room (the Position area sensor).

        Runs after _refresh_positions when room shapes are saved, for the same
        devices (``_positions_wanted``). Reads the position only and never
        changes the device's Area or Floor. Devices that are pruned, or no
        longer tracked or wanted, lose their room state. Its time is added
        to trilat_last_step_duration, and the (rate-limited) TRILAT_STEP_WARN
        warning covers the two steps together.
        """
        started = time.perf_counter()
        placed = 0
        state_by_device = self._room_state
        tracked = 0
        for address in self._positions_wanted:
            device = self.devices.get(address)
            if device is None or not device.create_sensor:
                continue
            tracked += 1
            state = state_by_device.get(address)
            if state is None:
                state = state_by_device[address] = positioning.RoomState()
            before = state.stamp
            positioning.update_position_area(device, self._rooms, state, nowstamp)
            placed += state.stamp is not None and state.stamp != before
        if len(state_by_device) > tracked:
            for address in list(state_by_device):
                device = self.devices.get(address)
                if device is None or not device.create_sensor or address not in self._positions_wanted:
                    del state_by_device[address]
                    if device is not None:
                        positioning.clear_position_area(device)
        elapsed = time.perf_counter() - started
        positions_elapsed = self.trilat_last_step_duration or 0.0
        self.trilat_last_step_duration = positions_elapsed + elapsed
        # _refresh_positions has already warned if it overran on its own.
        if positions_elapsed <= TRILAT_STEP_WARN < self.trilat_last_step_duration:
            _LOGGER_SPAM_LESS.warning(
                "trilat_rooms_step_slow",
                "Position estimation and room placement took %.1f ms this cycle (rooms %.1f ms, %d fixes placed)",
                self.trilat_last_step_duration * 1000,
                elapsed * 1000,
                placed,
            )

    def trilat_diagnostics(self, *, redact: bool = True) -> dict:
        """
        Summarise trilateration for diagnostics.

        Counts only when redacted: coordinates describe the layout of the home,
        and redact_data() does not touch numbers.
        """
        data: dict = {
            "enabled": bool(self.options.get(CONF_TRILAT_ENABLED)),
            "saved_positions": len(self.options.get(CONF_SCANNER_POSITIONS) or {}),
            # Booleans only: the anchor itself is the home's GPS position.
            "geo_enabled": bool(self.options.get(CONF_GEO_ENABLED)),
            "geo_anchor_saved": self.options.get(CONF_GEO_LATITUDE) is not None
            and self.options.get(CONF_GEO_LONGITUDE) is not None,
            "placed_scanners": len(self._trilat_anchors),
            "placed_scanners_per_floor": positioning.placed_per_floor(self._trilat_anchors),
            "last_step_ms": None
            if self.trilat_last_step_duration is None
            else round(self.trilat_last_step_duration * 1000, 3),
            "status_histogram": positioning.status_histogram(self.devices.values()),
        }
        if rooms := getattr(self, "_rooms", None):
            data["room_shapes_per_floor"] = {
                floor_id or positioning.NO_FLOOR: len(floor_rooms)
                for floor_id, floor_rooms in sorted(rooms.items(), key=lambda item: item[0] or "")
            }
        if not redact:
            data["anchors"] = {
                address: {
                    "name": getattr(anchor.scanner, "name", None),
                    "x": anchor.x,
                    "y": anchor.y,
                    "floor_id": anchor.floor_id,
                }
                for address, anchor in self._trilat_anchors.items()
            }
        return data

    # --- position history ----------------------------------------------------------

    async def async_start_history(self) -> bool:
        """
        Start the position history recorder if the options ask for one. Returns True if it is running.

        Called once at setup. Opening the backend does its I/O in the executor
        (SQLite) or does none (InfluxDB), so this never blocks the event loop.
        """
        if self.history_recorder is not None:
            return self.history_recorder.running
        recorder = history_wiring.build_recorder(self.hass, self.options)
        if recorder is None:
            return False
        if not await recorder.async_start():
            # The backend has logged why.
            return False
        self.history_recorder = recorder
        self._update_positions_wanted()  # the history devices are solved now
        self._history_idle_since = None
        self._history_idle_warned = False
        self._history_unsub_stop = self.hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, self._async_history_on_stop)
        if not self._history_devices:
            _LOGGER.info(
                "Position history is on but no devices are chosen, so only markers are recorded."
                " Choose devices in Bermuda's options (Position history)"
            )
        self._record_history_layout()
        return True

    async def async_stop_history(self) -> None:
        """Flush and stop the position history recorder (at unload and when Home Assistant stops)."""
        if self._history_unsub_stop is not None:
            self._history_unsub_stop()
            self._history_unsub_stop = None
        recorder, self.history_recorder = self.history_recorder, None
        self._update_positions_wanted()
        if recorder is not None:
            await recorder.async_stop()

    async def _async_history_on_stop(self, _event: Event) -> None:
        # Config entries are not unloaded when Home Assistant stops, so flush here.
        await self.async_stop_history()

    def _record_history_samples(self, nowstamp: float) -> None:
        """Offer this cycle's fresh fixes of the chosen devices to the recorder. Never does I/O."""
        recorder = self.history_recorder
        if recorder is None or not self._history_devices or not recorder.running:
            return
        wall = time.time()
        for address in self._history_devices:
            device = self.devices.get(address)
            if device is None or device.position_stamp != nowstamp:
                # Not known, or not solved this cycle (no new advert): nothing new to record.
                continue
            recorder.record(
                history_wiring.sample_from_device(device, wall, nowstamp, self._trilat_anchors, self.options)
            )

    def _warn_if_history_idle(self, nowstamp: float) -> None:
        """
        Warn once if devices are chosen for the position history but none can be recorded.

        That is when trilateration is off, or no scanner is placed (after
        HISTORY_IDLE_GRACE seconds, since scanners appear a while after a
        restart). Only markers are recorded then. One warning per recorder
        run; it is logged again only after the situation was fixed and came back.
        """
        if not self.options.get(CONF_TRILAT_ENABLED):
            reason, grace = "trilateration is turned off", 0.0
        elif not self._trilat_anchors:
            reason, grace = "no scanner has a position", HISTORY_IDLE_GRACE
        else:
            self._history_idle_since = None
            self._history_idle_warned = False
            return
        if self._history_idle_warned:
            return
        if self._history_idle_since is None:
            self._history_idle_since = nowstamp
        if nowstamp - self._history_idle_since < grace:
            return
        self._history_idle_warned = True
        _LOGGER.warning(
            "Position history is on for %d devices, but %s, so no positions are recorded (markers still are)."
            " Turn on trilateration and place at least three scanners per floor in Bermuda's options"
            " (Trilateration), or turn Position history off",
            len(self._history_devices),
            reason,
        )

    def _record_history_layout(self) -> None:
        """Offer the placed scanners and room shapes to the recorder, which keeps only the ones that changed."""
        recorder = getattr(self, "history_recorder", None)
        if recorder is None:
            return
        # Both are always offered, even when empty, so a later session that removed every
        # scanner position or shape is recorded as such (the recorder writes only snapshots
        # that changed).
        recorder.record_layout(history_wiring.layout_from_anchors(self._trilat_anchors))
        rooms = getattr(self, "_rooms", None) or {}
        recorder.record_rooms(positioning.room_layout(rooms, (getattr(s, "area_id", None) for s in self.get_scanners)))

    def _resolve_marker_floor(self, value: str | None) -> str | None:
        if not value:
            return None
        if (floor := self.fr.async_get_floor(value)) is None and (
            floor := self.fr.async_get_floor_by_name(value)
        ) is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="marker_unknown_floor",
                translation_placeholders={"floor": value},
            )
        return floor.floor_id

    def _resolve_marker_area(self, value: str | None) -> str | None:
        if not value:
            return None
        if (area := self.ar.async_get_area(value)) is None and (area := self.ar.async_get_area_by_name(value)) is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="marker_unknown_area",
                translation_placeholders={"area": value},
            )
        return area.id

    def _resolve_marker_device(self, value: str | None) -> str | None:
        """A Bermuda device address from an address, a device name or a Home Assistant device id."""
        if not value:
            return None
        if (device := self.devices.get(mac_norm(value))) is not None or (
            device := self.devices.get(value.lower())
        ) is not None:
            return device.address
        wanted = value.casefold()
        for device in self.devices.values():
            if device.create_sensor and wanted in {n.casefold() for n in (device.name, device.name_by_user) if n}:
                return device.address
        if (entry := self.dr.async_get(value)) is not None:
            for domain, ident in entry.identifiers:
                if domain == DOMAIN and (device := self.devices.get(mac_norm(ident))) is not None:
                    return device.address
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="marker_unknown_device",
            translation_placeholders={"device": value},
        )

    async def service_record_marker(self, call: ServiceCall) -> ServiceResponse:
        """
        Record a ground-truth marker ("I am standing here now") into the position history.

        With ``duration_s`` the marker covers the next ``duration_s`` seconds;
        without it, it lasts until the next marker (the evaluation script caps
        such a marker at 5 minutes by default). A marker with no position and
        no area (eg ``label: walking``) marks time that is not scored.
        """
        recorder = self.history_recorder
        if recorder is None or not recorder.running:
            key = (
                "history_off"
                if history_wiring.backend_kind(self.options) == HISTORY_BACKEND_OFF
                else "history_not_running"
            )
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key=key)
        x, y = call.data.get("x"), call.data.get("y")
        if (x is None) != (y is None):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="marker_needs_x_and_y")
        floor_id = self._resolve_marker_floor(call.data.get("floor"))
        area_id = self._resolve_marker_area(call.data.get("area"))
        device_address = self._resolve_marker_device(call.data.get("device"))
        duration = call.data.get("duration_s")
        ts_start = time.time()
        ts_end = None if duration is None else ts_start + duration
        marker = Marker(
            ts_start=ts_start,
            ts_end=ts_end,
            label=call.data["label"],
            floor_id=floor_id,
            x=x,
            y=y,
            note=call.data.get("note") or None,
            device_address=device_address,
            area_id=area_id,
        )
        result = await recorder.async_record_marker(marker)
        if result not in (MARKER_SAVED, MARKER_QUEUED):
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="marker_not_saved")
        _LOGGER.debug("Position history marker %r (%s s): %s", marker.label, duration, result)
        response: dict[str, Any] = {
            # "saved": written now. "queued": the history backend did not answer in
            # time; the marker (with the time of this call) is written with the next flush.
            "status": result,
            "label": marker.label,
            "ts_start": ts_start,
            "ts_end": ts_end,
            "floor_id": floor_id,
            "area_id": area_id,
            "device": device_address,
            "x": x,
            "y": y,
        }
        if result == MARKER_QUEUED:
            response["warning"] = (
                "The position history did not answer in time. The marker is queued"
                " and will be written with the next flush; no need to record it again."
            )
        return response

    def history_diagnostics(self) -> dict:
        """Summarise the position history for diagnostics: counts only, never the URL or token."""
        recorder = self.history_recorder
        data: dict = {
            "backend": history_wiring.backend_kind(self.options),
            "devices": len(self._history_devices),
            "running": False,
        }
        if recorder is not None:
            data.update(recorder.stats)
        return data

    def _rebuild_scanner_list(self, force=False) -> bool:
        """
        Rebuild Bermuda's internal list of scanners.

        Called on every update (via _refresh_scanners) but exits *quickly*
        *unless*:
          - the scanner set has changed or
          - force=True

        With force=True and an unchanged set, every scanner re-reads its
        device registry entries, so an area or name the user has changed is
        picked up without a reload.

        Returns True if the list was rebuilt, False on the quick exit.
        """
        _new_ha_scanners = set[BaseHaScanner]
        # Using new API in 2025.2
        _new_ha_scanners = set(self._manager.async_current_scanners())

        if not force and (_new_ha_scanners is self._hascanners or _new_ha_scanners == self._hascanners):
            # No changes.
            return False

        _LOGGER.debug("Rebuilding scanner list (forced: %s).", force)
        self._hascanners = _new_ha_scanners

        self._async_purge_removed_scanners()

        # So we can raise a single repair listing all area-less scanners:
        _scanners_without_areas: list[str] = []

        # Find active HaBaseScanners in the backend and treat that as our
        # authoritative source of truth.
        #
        for hascanner in self._hascanners:
            scanner_address = mac_norm(hascanner.source)
            bermuda_scanner = self._get_or_create_device(scanner_address)
            bermuda_scanner.async_as_scanner_init(hascanner, force=force)

            if bermuda_scanner.area_id is None:
                _scanners_without_areas.append(f"{bermuda_scanner.name} [{bermuda_scanner.address}]")
        self._async_manage_repair_scanners_without_areas(_scanners_without_areas)
        return True

    def _async_purge_removed_scanners(self):
        """Demotes any devices that are no longer scanners based on new self.hascanners."""
        _scanners = [device.address for device in self.devices.values() if device.is_scanner]
        for ha_scanner in self._hascanners:
            scanner_address = mac_norm(ha_scanner.source)
            if scanner_address in _scanners:
                # This is still an extant HA Scanner, so we'll keep it.
                _scanners.remove(scanner_address)
        # Whatever's left are presumably no longer scanners.
        for address in _scanners:
            _LOGGER.info("Demoting ex-scanner %s", self.devices[address].name)
            self.devices[address].async_as_scanner_nolonger()

    def _async_manage_repair_scanners_without_areas(self, scannerlist: list[str]):
        """
        Raise a repair for any scanners that lack an area assignment.

        This function will take care of ensuring a repair is (re)raised
        or cleared (if the list is empty) when given a list of area-less scanner names.

        scannerlist should contain a friendly string to name each scanner missing an area.
        """
        if self._scanners_without_areas != scannerlist:
            self._scanners_without_areas = scannerlist
            # Clear any existing repair, because it's either resolved now (empty list) or we need to re-issue
            # the repair in order to update the scanner list (re-calling doesn't update it).
            ir.async_delete_issue(self.hass, DOMAIN, REPAIR_SCANNER_WITHOUT_AREA)

            if self._scanners_without_areas and len(self._scanners_without_areas) != 0:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    REPAIR_SCANNER_WITHOUT_AREA,
                    translation_key=REPAIR_SCANNER_WITHOUT_AREA,
                    translation_placeholders={
                        "scannerlist": "".join(f"- {name}\n" for name in self._scanners_without_areas),
                    },
                    severity=ir.IssueSeverity.ERROR,
                    is_fixable=False,
                )

    # *** Not required now that we don't reload for scanners.
    # @callback
    # def async_call_update_entry(self, confdata_scanners) -> None:
    #     """
    #     Call in the event loop to update the scanner entries in our config.

    #     We do this via add_job to ensure it runs in the event loop.
    #     """
    #     # Clear the flag for init and update the stamp
    #     self._do_full_scanner_init = False
    #     self.last_config_entry_update = monotonic_time_coarse()
    #     # Apply new config (will cause reload if there are changes)
    #     self.hass.config_entries.async_update_entry(
    #         self.config_entry,
    #         data={
    #             **self.config_entry.data,
    #             CONFDATA_SCANNERS: confdata_scanners,
    #         },
    #     )

    async def service_dump_devices(self, call: ServiceCall) -> ServiceResponse:  # pylint: disable=unused-argument;
        """Return a dump of beacon advertisements by receiver."""
        # The dump lists every address this installation has heard, with names,
        # areas and timings. Home Assistant lets any signed-in user call any
        # service, so a call that carries a user (from the websocket or REST
        # API) must come from an administrator. Automations, scripts and the
        # diagnostics download carry no user and are unaffected.
        if (user_id := call.context.user_id) is not None:
            user = await self.hass.auth.async_get_user(user_id)
            if user is None or not user.is_admin:
                raise Unauthorized(context=call.context)
        out = {}
        addresses_input = call.data.get("addresses", "")
        redact = call.data.get("redact", False)
        configured_devices = call.data.get("configured_devices", False)

        # Choose filter for device/address selection
        addresses = []
        if addresses_input != "":
            # Specific devices
            addresses += addresses_input.upper().split()
        if configured_devices:
            # configured and scanners
            addresses += self.scanner_list
            addresses += self.options.get(CONF_DEVICES, [])
            # known IRK/Private BLE Devices
            addresses += self.pb_state_sources

        # lowercase all the addresses for matching
        addresses = list(map(str.lower, addresses))

        # Build the dict of devices
        for address, device in self.devices.items():
            if len(addresses) == 0 or address.lower() in addresses:
                out[address] = device.to_dict()

        # Every device dict carries the shared options: never hand out secrets (the
        # InfluxDB token), whether or not the caller asked for redaction.
        masked_options = None
        for device_out in out.values():
            device_options = device_out.get("options") if isinstance(device_out, dict) else None
            if isinstance(device_options, dict) and any(device_options.get(k) for k in HISTORY_SECRET_KEYS):
                if masked_options is None:
                    masked_options = history_wiring.mask_secrets(device_options)
                device_out["options"] = masked_options

        if redact:
            # Positions describe the layout of the home, and redact_data() only
            # rewrites address-like strings, so drop them outright. For the same
            # reason mask the options that locate the home (the map anchor is its
            # GPS position) or lay it out (the scanner positions), and the InfluxDB
            # server's URL, organisation and bucket.
            located_options = None
            for device_out in out.values():
                for key in [k for k in device_out if k.startswith("position_")]:
                    del device_out[key]
                device_options = device_out.get("options") if isinstance(device_out, dict) else None
                if isinstance(device_options, dict) and any(device_options.get(k) for k in REDACTED_OPTION_KEYS):
                    if located_options is None:
                        located_options = history_wiring.mask_secrets(device_options, REDACTED_OPTION_KEYS)
                    device_out["options"] = located_options
            _stamp_redact = monotonic_time_coarse()
            out = cast("ServiceResponse", self.redact_data(out))
            _stamp_redact_elapsed = monotonic_time_coarse() - _stamp_redact
            if _stamp_redact_elapsed > 3:  # It should be fast now.
                _LOGGER.warning("Dump devices redaction took %2f seconds", _stamp_redact_elapsed)
            else:
                _LOGGER.debug("Dump devices redaction took %2f seconds", _stamp_redact_elapsed)
        return out

    def redaction_list_update(self):
        """
        Freshen or create the list of match/replace pairs that we use to
        redact MAC addresses. This gives a set of helpful address replacements
        that still allows identifying device entries without disclosing MAC
        addresses.
        """
        _stamp = monotonic_time_coarse()

        # counter for incrementing replacement names (eg, SCANNER_n). The length
        # of the existing redaction list is a decent enough starting point.
        i = len(self.redactions)

        # SCANNERS
        for non_lower_address in self.scanner_list:
            address = non_lower_address.lower()
            if address not in self.redactions:
                i += 1
                for altmac in mac_explode_formats(address):
                    self.redactions[altmac] = f"{address[:2]}::SCANNER_{i}::{address[-2:]}"
        _LOGGER.debug("Redact scanners: %ss, %d items", monotonic_time_coarse() - _stamp, len(self.redactions))
        # CONFIGURED DEVICES
        for non_lower_address in self.options.get(CONF_DEVICES, []):
            address = non_lower_address.lower()
            if address not in self.redactions:
                i += 1
                if address.count("_") == 2:
                    self.redactions[address] = f"{address[:4]}::CFG_iBea_{i}::{address[32:]}"
                    # Raw uuid in advert
                    self.redactions[address.split("_")[0]] = f"{address[:4]}::CFG_iBea_{i}_{address[32:]}::"
                elif len(address) == 17:
                    for altmac in mac_explode_formats(address):
                        self.redactions[altmac] = f"{address[:2]}::CFG_MAC_{i}::{address[-2:]}"
                else:
                    # Don't know what it is, but not a mac.
                    self.redactions[address] = f"CFG_OTHER_{1}_{address}"
        _LOGGER.debug("Redact confdevs: %ss, %d items", monotonic_time_coarse() - _stamp, len(self.redactions))
        # EVERYTHING ELSE
        for non_lower_address, device in self.devices.items():
            address = non_lower_address.lower()
            if address not in self.redactions:
                # Only add if they are not already there.
                i += 1
                if device.address_type == ADDR_TYPE_PRIVATE_BLE_DEVICE:
                    self.redactions[address] = f"{address[:4]}::IRK_DEV_{i}"
                elif address.count("_") == 2:
                    self.redactions[address] = f"{address[:4]}::OTHER_iBea_{i}::{address[32:]}"
                    # Raw uuid in advert
                    self.redactions[address.split("_")[0]] = f"{address[:4]}::OTHER_iBea_{i}_{address[32:]}::"
                elif len(address) == 17:  # a MAC
                    for altmac in mac_explode_formats(address):
                        self.redactions[altmac] = f"{address[:2]}::OTHER_MAC_{i}::{address[-2:]}"
                else:
                    # Don't know what it is.
                    self.redactions[address] = f"OTHER_{i}_{address}"
        _LOGGER.debug("Redact therest: %ss, %d items", monotonic_time_coarse() - _stamp, len(self.redactions))
        _elapsed = monotonic_time_coarse() - _stamp
        if _elapsed > 0.5:
            _LOGGER.warning("Redaction list update took %.3f seconds, has %d items", _elapsed, len(self.redactions))
        else:
            _LOGGER.debug("Redaction list update took %.3f seconds, has %d items", _elapsed, len(self.redactions))
        self.stamp_redactions_expiry = monotonic_time_coarse() + PRUNE_TIME_REDACTIONS

    def redact_data(self, data, first_recursion=True):
        """
        Wash any collection of data of any MAC addresses.

        Uses the redaction list of substitutions if already created, then
        washes any remaining mac-like addresses. This routine is recursive,
        so if you're changing it bear that in mind!
        """
        if first_recursion:
            # On first/outer call, refresh the redaction list to ensure
            # we don't let any new addresses slip through. Might be expensive
            # on first call, but will be much cheaper for subsequent calls.
            self.redaction_list_update()
            first_recursion = False

        if isinstance(data, str):  # Base Case
            datalower = data.lower()
            # the end of the recursive wormhole, do the actual work:
            if datalower in self.redactions:
                # Full string match, a quick short-circuit
                data = self.redactions[datalower]
            else:
                # Search for any of the redaction strings in the data.
                for find, fix in list(self.redactions.items()):
                    if find in datalower:
                        data = datalower.replace(find, fix)
                        # don't break out because there might be multiple fixes required.
            # redactions done, now replace any remaining MAC addresses
            # We are only looking for xx:xx:xx... format.
            return self._redact_generic_re.sub(self._redact_generic_sub, data)
        elif isinstance(data, dict):
            return {self.redact_data(k, False): self.redact_data(v, False) for k, v in data.items()}
        elif isinstance(data, list):
            return [self.redact_data(v, False) for v in data]
        else:  # Base Case
            return data
