"""Sensor platform for Bermuda BLE Trilateration."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from bluetooth_data_tools import monotonic_time_coarse
from homeassistant.components.sensor import RestoreSensor, SensorEntity
from homeassistant.components.sensor.const import SensorDeviceClass, SensorStateClass
from homeassistant.const import (
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    STATE_UNAVAILABLE,
    EntityCategory,
    UnitOfLength,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .const import (
    _LOGGER,
    ADDR_TYPE_IBEACON,
    ADDR_TYPE_PRIVATE_BLE_DEVICE,
    CONF_TRILAT_ENABLED,
    DEFAULT_TRILAT_ENABLED,
    SIGNAL_DEVICE_NEW,
    SIGNAL_SCANNERS_CHANGED,
    TRILAT_DEADBAND_M,
    TRILAT_STALE_AFTER,
)
from .entity import BermudaEntity, BermudaGlobalEntity, async_remove_suffixed_entities
from .positioning import PUBLISHED_STATUSES, STATUS_STALE, area_floors, has_rooms

if TYPE_CHECKING:
    from collections.abc import Mapping

    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from . import BermudaConfigEntry
    from .coordinator import BermudaDataUpdateCoordinator

POSITION_UNIQUE_ID_SUFFIX = "_position"
"""unique_id suffix of the (experimental) Position sensor, see BermudaSensorPosition."""
POSITION_AREA_UNIQUE_ID_SUFFIX = "_position_area"
"""unique_id suffix of the Position area sensor (room from room shapes), see BermudaSensorPositionArea."""


@callback
def _remove_position_entities(
    hass: HomeAssistant, entry: BermudaConfigEntry, suffix: str = POSITION_UNIQUE_ID_SUFFIX
) -> None:
    """
    Remove this entry's Position (or, by ``suffix``, Position area) sensors from the entity registry.

    Called at setup when the feature is off, so that turning it off (which
    reloads the entry) does not leave every device with an orphaned,
    "unavailable" entity.
    """
    async_remove_suffixed_entities(hass, entry, "sensor", suffix, "Feature is off")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BermudaConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Setup sensor platform."""
    coordinator: BermudaDataUpdateCoordinator = entry.runtime_data.coordinator

    created_devices: list[str] = []  # list of already-created devices
    created_scanners: dict[str, list[str]] = {}  # list of scanner:address for created entities

    trilat_enabled = bool(coordinator.options.get(CONF_TRILAT_ENABLED, DEFAULT_TRILAT_ENABLED))
    if not trilat_enabled:
        _remove_position_entities(hass, entry)
    # The Position area sensor needs trilateration and at least one room shape.
    rooms_enabled = trilat_enabled and has_rooms(coordinator.options, area_floors(ar.async_get(hass)))
    if not rooms_enabled:
        _remove_position_entities(hass, entry, POSITION_AREA_UNIQUE_ID_SUFFIX)

    @callback
    def device_new(address: str) -> None:
        """
        Create entities for newly-found device.

        Called from the data co-ordinator when it finds a new device that needs
        to have sensors created. Not called directly, but via the dispatch
        facility from HA.
        """
        # if len(scanners) == 0:
        #     # Bail out until we get called with some scanners to work with!
        #     return
        # for scanner in scanners:
        #     if (
        #         coordinator.devices[scanner]._is_remote_scanner is None  # usb/HCI scanner's are fine.
        #         or (
        #             coordinator.devices[scanner]._is_remote_scanner  # usb/HCI scanner's are fine.
        #             and coordinator.devices[scanner].address_wifi_mac is None
        #         )
        #     ):
        #         # This scanner doesn't have a wifi mac yet, bail out
        #         # until they are all filled out.
        #         return

        if address not in created_devices:
            entities = []
            entities.append(BermudaSensor(coordinator, entry, address))
            if coordinator.have_floors:
                entities.append(BermudaSensorFloor(coordinator, entry, address))
            entities.append(BermudaSensorRange(coordinator, entry, address))
            entities.append(BermudaSensorScanner(coordinator, entry, address))
            entities.append(BermudaSensorRssi(coordinator, entry, address))
            entities.append(BermudaSensorAreaLastSeen(coordinator, entry, address))
            entities.append(BermudaSensorAreaSwitchReason(coordinator, entry, address))
            if trilat_enabled:
                entities.append(BermudaSensorPosition(coordinator, entry, address))
            if rooms_enabled:
                entities.append(BermudaSensorPositionArea(coordinator, entry, address))

            # _LOGGER.debug("Sensor received new_device signal for %s", address)
            # We set update before add to False because we are being
            # call(back(ed)) from the update, so causing it to call another would be... bad.
            async_add_entities(entities, False)
            created_devices.append(address)
        else:
            # We've already created this one.
            # _LOGGER.debug("Ignoring duplicate creation request for %s", address)
            pass
        # Get the per-scanner entities set up to match
        create_scanner_entities()
        # tell the co-ord we've done it.
        coordinator.sensor_created(address)

    def create_scanner_entities():
        # These are per-proxy entities on each device, and scanners may come and
        # go over time. So we need to maintain our matrix of which ones we have already
        # spun-up so we don't duplicate any.

        # A scanner whose wifi mac hasn't resolved yet is skipped rather than
        # blocking everyone: this used to `return` here, which meant a SINGLE
        # such scanner anywhere in the whole system silently froze entity
        # creation for every device against every OTHER scanner too, forever
        # (until that one scanner resolved, which some device types - a kiosk
        # or panel acting as a BLE scanner rather than an ESPHome/Shelly proxy
        # - never do). Measured in production: two such scanners had frozen
        # backfill for the entire install, capping every tracked device's
        # registered scanners at whatever existed the moment those two
        # appeared - worst for whichever device was tracked most recently.
        # Safe to skip just the unresolved one: unique_id already falls back
        # to `.address` when `address_wifi_mac` is None (see
        # BermudaSensorScannerRange.unique_id below), so nothing here actually
        # depended on waiting.
        unresolved_scanners = {
            scanner.address
            for scanner in coordinator.get_scanners
            if scanner.is_remote_scanner is None  # usb/HCI scanner's are fine.
            or (scanner.is_remote_scanner and scanner.address_wifi_mac is None)
        }

        entities = []
        for scanner in coordinator.scanner_list:
            if scanner in unresolved_scanners:
                continue
            for address in created_devices:
                if address not in created_scanners.get(scanner, []):
                    _LOGGER.debug(
                        "Creating Scanner %s entities for %s",
                        scanner,
                        address,
                    )
                    entities.append(BermudaSensorScannerRange(coordinator, entry, address, scanner))
                    entities.append(BermudaSensorScannerRangeRaw(coordinator, entry, address, scanner))
                    created_entry = created_scanners.setdefault(scanner, [])
                    created_entry.append(address)
        # _LOGGER.debug("Sensor received new_device signal for %s", address)
        # We set update before add to False because we are being
        # call(back(ed)) from the update, so causing it to call another would be... bad.
        if entities:
            async_add_entities(entities, False)

    @callback
    def scanners_changed() -> None:
        """Callback for event from coordinator advising that the roster of scanners has changed."""
        create_scanner_entities()

    # Connect device_new to a signal so the coordinator can call it
    _LOGGER.debug("Registering device_new and scanners_changed callbacks")
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_DEVICE_NEW, device_new))
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_SCANNERS_CHANGED, scanners_changed))

    # Create Global Bermuda entities
    async_add_entities(
        (
            BermudaTotalProxyCount(coordinator, entry),
            BermudaActiveProxyCount(coordinator, entry),
            BermudaTotalDeviceCount(coordinator, entry),
            BermudaVisibleDeviceCount(coordinator, entry),
        )
    )


class BermudaSensor(BermudaEntity, SensorEntity):
    """bermuda Sensor class."""

    @property
    def unique_id(self):
        """
        "Uniquely identify this sensor so that it gets stored in the entity_registry,
        and can be maintained / renamed etc by the user.
        """
        return self._device.unique_id

    @property
    def has_entity_name(self) -> bool:
        """
        Indicate that our name() method only returns the entity's name,
        so that HA should prepend the device name for the user.
        """
        return True

    @property
    def name(self):
        """Return the name of the sensor."""
        return "Area"

    @property
    def native_value(self):
        """Return the state of the sensor."""
        # return self.coordinator.data.get("body")
        return self._device.area_name

    @property
    def icon(self):
        """Provide a custom icon for particular entities."""
        # TODO: This is ugly doing a check on name, and is a kludge
        # because I originally was a bit reckless with the multiple
        # inheritance here. So all the sensors should be restructured
        # a bit to clean up this and other properties.
        if self.name == "Area":
            return self._device.area_icon
        if self.name == "Area Last Seen":
            return self._device.area_last_seen_icon
        if self.name == "Floor":
            return self._device.floor_icon
        return super().icon
        # return "mdi:floor-plan" or "mdi:map-marker-distance" or "mdi:signal-distance-variant"

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Declare if entity should be automatically enabled on adding."""
        return self.name in ["Area", "Distance", "Floor"]

    @property
    def device_class(self):
        """Return de device class of the sensor."""
        # There isn't one for "Area Names" so we'll arbitrarily define our own.
        return "bermuda__custom_device_class"

    @property
    def extra_state_attributes(self) -> Mapping[str, Any] | None:
        """Provide state_attributes for the sensor entity."""
        # By default, it's the device's MAC
        current_mac = self._device.address
        # But metadevices have source_devices
        if self._device.address_type in [
            ADDR_TYPE_IBEACON,
            ADDR_TYPE_PRIVATE_BLE_DEVICE,
        ]:
            # Check the current sources and find the latest
            current_mac: str = STATE_UNAVAILABLE
            _best_stamp = 0
            for source_ad in self._device.adverts.values():
                if source_ad.stamp > _best_stamp:  # It's a valid ad
                    current_mac = source_ad.device_address
                    _best_stamp = source_ad.stamp

        # Limit how many attributes we list - prefer new sensors instead
        # since oft-changing attribs cause more db writes than sensors
        # "last_seen": self.coordinator.dt_mono_to_datetime(self._device.last_seen),
        attribs = {}
        if self.name in ["Area", "Floor"]:
            attribs["area_id"] = self._device.area_id
            attribs["area_name"] = self._device.area_name
            attribs["floor_id"] = self._device.floor_id
            attribs["floor_name"] = self._device.floor_name
            attribs["floor_level"] = self._device.floor_level
        attribs["current_mac"] = current_mac

        return attribs


class BermudaSensorFloor(BermudaSensor):
    """Sensor for the Floor of the current Area."""

    @property
    def unique_id(self):
        return f"{self._device.unique_id}_floor"

    @property
    def name(self):
        return "Floor"

    @property
    def native_value(self):
        # Don't use area_scanner.name because it comes from the advert
        # entry. Instead refer to the BermudaDevice, which takes trouble
        # to use user-given names etc.
        return self._device.floor_name


class BermudaSensorScanner(BermudaSensor):
    """Sensor for name of nearest detected scanner."""

    @property
    def unique_id(self):
        return f"{self._device.unique_id}_scanner"

    @property
    def name(self):
        return "Nearest Scanner"

    @property
    def native_value(self):
        # Don't use area_scanner.name because it comes from the advert
        # entry. Instead refer to the BermudaDevice, which takes trouble
        # to use user-given names etc.
        if self._device.area_advert is not None:
            return self.coordinator.devices[self._device.area_advert.scanner_address].name
        return None


class BermudaSensorRssi(BermudaSensor):
    """Sensor for RSSI of closest scanner."""

    @property
    def unique_id(self):
        """Return unique id for the entity."""
        return f"{self._device.unique_id}_rssi"

    @property
    def name(self):
        return "Nearest RSSI"

    @property
    def native_value(self):
        return self._cached_ratelimit(self._device.area_rssi, fast_falling=False, fast_rising=True)

    @property
    def device_class(self):
        return SensorDeviceClass.SIGNAL_STRENGTH

    @property
    def native_unit_of_measurement(self):
        return SIGNAL_STRENGTH_DECIBELS_MILLIWATT

    @property
    def state_class(self):
        """These are graphable measurements."""
        return SensorStateClass.MEASUREMENT


class BermudaSensorRange(BermudaSensor):
    """Extra sensor for range-to-closest-area."""

    @property
    def unique_id(self):
        """
        "Uniquely identify this sensor so that it gets stored in the entity_registry,
        and can be maintained / renamed etc by the user.
        """
        return f"{self._device.unique_id}_range"

    @property
    def name(self):
        return "Distance"

    @property
    def native_value(self):
        """Return the native value of the sensor."""
        distance = self._device.area_distance
        if distance is not None:
            return self._cached_ratelimit(round(distance, 1))
        return None

    @property
    def device_class(self):
        return SensorDeviceClass.DISTANCE

    @property
    def native_unit_of_measurement(self):
        """Results are in metres."""
        return UnitOfLength.METERS

    @property
    def state_class(self):
        """Measurement should result in graphed results."""
        return SensorStateClass.MEASUREMENT


class BermudaSensorScannerRange(BermudaSensorRange):
    """Create sensors for range to each scanner. Extends closest-range class."""

    def __init__(
        self,
        coordinator: BermudaDataUpdateCoordinator,
        config_entry,
        address: str,
        scanner_address: str,
    ) -> None:
        super().__init__(coordinator, config_entry, address)
        self.coordinator = coordinator
        self.config_entry = config_entry
        self._device = coordinator.devices[address]
        self._scanner = coordinator.devices[scanner_address]

    @property
    def unique_id(self):
        # Retaining legacy wifi mac for unique_id
        return f"{self._device.unique_id}_{self._scanner.address_wifi_mac or self._scanner.address}_range"

    @property
    def name(self):
        return f"Distance to {self._scanner.name}"

    @property
    def native_value(self):
        """
        Expose distance to given scanner.

        Don't break if that scanner's never heard of us!
        """
        distance = None
        if (scanner := self._device.get_scanner(self._scanner.address)) is not None:
            distance = scanner.rssi_distance
        if distance is not None:
            return self._cached_ratelimit(round(distance, 3))
        return None

    @property
    def extra_state_attributes(self) -> Mapping[str, Any] | None:
        """We need to reimplement this, since the attributes need to be scanner-specific."""
        devscanner = self._device.get_scanner(self._scanner.address)
        if devscanner is not None:
            return {
                "area_id": self._scanner.area_id,
                "area_name": self._scanner.area_name,
                "area_scanner_mac": self._scanner.address,
                "area_scanner_name": self._scanner.name,
            }
        else:
            return None


class BermudaSensorScannerRangeRaw(BermudaSensorScannerRange):
    """Provides un-filtered latest distances per-scanner."""

    @property
    def unique_id(self):
        # Using address_wifi_mac as a legacy action, because esphome changed from
        # sending WIFI MAC to BLE MAC as its source address, in ESPHome 2025.3.0
        #
        return f"{self._device.unique_id}_{self._scanner.address_wifi_mac or self._scanner.address}_range_raw"

    @property
    def name(self):
        return f"Unfiltered Distance to {self._scanner.name}"

    @property
    def native_value(self):
        """
        Expose distance to given scanner.

        Don't break if that scanner's never heard of us!
        """
        devscanner = self._device.get_scanner(self._scanner.address)
        distance = getattr(devscanner, "rssi_distance_raw", None)
        if distance is not None:
            return round(distance, 3)
        return None


class BermudaSensorAreaSwitchReason(BermudaSensor):
    """Sensor for area switch reason."""

    # _attr_entity_registry_enabled_default = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Declare if entity should be automatically enabled on adding."""
        return False

    @property
    def name(self):
        return "Area Switch Diagnostic"

    @property
    def unique_id(self):
        return f"{self._device.unique_id}_area_switch_reason"

    @property
    def native_value(self):
        if self._device.diag_area_switch is not None:
            return self._device.diag_area_switch[:255]
        return None

    @property
    def extra_state_attributes(self) -> Mapping[str, Any] | None:
        """Add the floor vote's full per-floor scores as of the last switch (CONF_FLOOR_VOTE only)."""
        attribs = dict(super().extra_state_attributes or {})
        floors = getattr(self._device, "diag_area_switch_floors", None)
        if floors is not None:
            attribs["floor_vote"] = floors
        return attribs


class BermudaSensorAreaLastSeen(BermudaSensor, RestoreSensor):
    """Sensor for name of last seen area."""

    @property
    def unique_id(self):
        return f"{self._device.unique_id}_area_last_seen"

    @property
    def name(self):
        return "Area Last Seen"

    @property
    def native_value(self):
        return self._device.area_last_seen

    async def async_added_to_hass(self) -> None:
        """Restore last saved value before adding to HASS."""
        await super().async_added_to_hass()
        if (sensor_data := await self.async_get_last_sensor_data()) is not None:
            self._attr_native_value = str(sensor_data.native_value)
            self._device.area_last_seen = str(sensor_data.native_value)


ATTR_X = "x"
ATTR_Y = "y"
ATTR_ANCHORS = "anchors"
POSITION_PUBLISHED_STATUSES = PUBLISHED_STATUSES
"""Statuses whose fix is published (collinear with its inflated accuracy)."""


@dataclass(frozen=True, slots=True)
class PositionView:
    """
    What the Position sensor shows, derived from the device's ``position_*`` attributes.

    ``x``, ``y`` and ``accuracy`` are kept unrounded for the deadband test; they
    are None whenever there is no publishable fix.
    """

    x: float | None
    y: float | None
    accuracy: float | None
    floor_id: str | None
    anchors: int | None
    method: str | None
    status: str | None

    @property
    def has_fix(self) -> bool:
        """True if this view carries a publishable fix."""
        return self.x is not None and self.y is not None and self.accuracy is not None

    @property
    def state(self) -> float | None:
        """The sensor state: the accuracy in metres, to the nearest 0.5 m."""
        if not self.has_fix:
            return None
        return round(self.accuracy * 2) / 2

    def shown(self) -> tuple:
        """The values as published (rounded), to tell whether anything visible changed."""
        return (
            self.state,
            None if self.x is None else round(self.x, 1),
            None if self.y is None else round(self.y, 1),
            self.floor_id,
            self.anchors,
            self.method,
            self.status,
        )


class BermudaPositionEntity(BermudaEntity):
    """
    Base for entities that publish a device's trilateration fix (Position sensor, map tracker).

    Publishing is rate-limited by :meth:`_position_ratelimit`, which keeps its
    own state and never touches ``_cached_ratelimit``'s. Subclasses read the
    published view with :meth:`_position_current`.
    """

    def __init__(
        self,
        coordinator: BermudaDataUpdateCoordinator,
        config_entry: BermudaConfigEntry,
        address: str,
    ) -> None:
        super().__init__(coordinator, config_entry, address)
        self._position_published: PositionView | None = None
        self._position_published_stamp: float = 0.0

    def _position_view(self, nowstamp: float) -> PositionView:
        """Build the current view from the device, treating a fix older than TRILAT_STALE_AFTER as stale."""
        device = self._device
        status = device.position_status
        stamp = device.position_stamp
        if stamp is not None and nowstamp - stamp > TRILAT_STALE_AFTER:
            status = STATUS_STALE
        x = device.position_x
        y = device.position_y
        accuracy = device.position_accuracy
        if status not in POSITION_PUBLISHED_STATUSES or x is None or y is None or accuracy is None:
            x = y = accuracy = None
        return PositionView(
            x=x,
            y=y,
            accuracy=accuracy,
            floor_id=device.position_floor_id,
            anchors=device.position_anchors,
            method=device.position_method,
            status=status,
        )

    def _position_should_publish(self, last: PositionView, new: PositionView, nowstamp: float) -> bool:
        """Decide whether ``new`` replaces the published ``last``."""
        if new.status != last.status or new.floor_id != last.floor_id or new.has_fix != last.has_fix:
            return True
        if new.has_fix and last.has_fix:
            moved = math.hypot(new.x - last.x, new.y - last.y)  # type: ignore[operator]
            if moved > max(TRILAT_DEADBAND_M, new.accuracy / 2):  # type: ignore[operator]
                return True
        return nowstamp - self._position_published_stamp >= self.bermuda_update_interval and new.shown() != last.shown()

    def _position_ratelimit(self) -> PositionView:
        """
        Return the view to publish now, updating the published view if it should change.

        Publishes when the fix moved by more than max(TRILAT_DEADBAND_M,
        accuracy / 2), when the status, floor or presence of a fix changed, or
        when the update interval has elapsed and anything shown changed.
        Otherwise the previously published view is returned. This reads
        ``bermuda_update_interval`` but never uses or changes the state of
        ``_cached_ratelimit``.
        """
        nowstamp = monotonic_time_coarse()
        new = self._position_view(nowstamp)
        last = self._position_published
        if last is None or self._position_should_publish(last, new, nowstamp):
            self._position_published = new
            self._position_published_stamp = nowstamp
            return new
        return last

    def _position_current(self) -> PositionView:
        """The published view (computed on first use)."""
        if self._position_published is None:
            return self._position_ratelimit()
        return self._position_published

    @callback
    def _handle_coordinator_update(self) -> None:
        """Rate-limit once per coordinator update, so state and attributes always agree."""
        self._position_ratelimit()
        super()._handle_coordinator_update()


class BermudaSensorPosition(BermudaPositionEntity, SensorEntity):
    """
    Estimated x/y position of a device (experimental trilateration).

    The state is the estimate's accuracy in metres; the position itself is in
    the ``x`` and ``y`` attributes (metres, in the frame the scanner positions
    were entered in). Only created when CONF_TRILAT_ENABLED is on, and disabled
    by default. ``x``, ``y`` and ``anchors`` are never stored by the recorder.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "position"
    _attr_entity_registry_enabled_default = False
    _attr_device_class = SensorDeviceClass.DISTANCE
    _attr_native_unit_of_measurement = UnitOfLength.METERS
    _attr_icon = "mdi:map-marker-radius"
    # No state_class: this is not a measurement to graph or build statistics on.
    _unrecorded_attributes = frozenset({ATTR_X, ATTR_Y, ATTR_ANCHORS})

    def __init__(
        self,
        coordinator: BermudaDataUpdateCoordinator,
        config_entry: BermudaConfigEntry,
        address: str,
    ) -> None:
        super().__init__(coordinator, config_entry, address)
        self.fr = fr.async_get(coordinator.hass)

    @property
    def unique_id(self):
        """Return unique id for the entity."""
        return f"{self._device.unique_id}{POSITION_UNIQUE_ID_SUFFIX}"

    @property
    def native_value(self) -> float | None:
        """The accuracy of the estimate in metres, or None without a current fix."""
        return self._position_current().state

    def _floor_name(self, floor_id: str | None) -> str | None:
        if floor_id is None:
            return None
        floor = self.fr.async_get_floor(floor_id)
        return floor.name if floor is not None else None

    @property
    def extra_state_attributes(self) -> Mapping[str, Any] | None:
        """The position (x, y in metres, 0.1 m) and how it was found."""
        view = self._position_current()
        return {
            ATTR_X: None if view.x is None else round(view.x, 1),
            ATTR_Y: None if view.y is None else round(view.y, 1),
            "floor_id": view.floor_id,
            "floor_name": self._floor_name(view.floor_id),
            ATTR_ANCHORS: view.anchors,
            "method": view.method,
            "status": view.status,
        }


ATTR_CONFIDENCE = "confidence"


@dataclass(frozen=True, slots=True)
class PositionAreaView:
    """What the Position area sensor shows."""

    area_id: str | None
    floor_id: str | None
    confidence: float | None


class BermudaSensorPositionArea(BermudaEntity, SensorEntity):
    """
    The drawn room (room shapes) that a device's estimated position is in.

    A separate result from the Area sensor, which it never changes: it lets
    rooms without a scanner be reported. Only created when trilateration is on
    and at least one room shape is saved; disabled by default. The state is
    the area's name, or None without a current fix or outside every drawn
    room. The room changes are already damped by the hysteresis in rooms.py;
    the confidence attribute alone is published at most once per update
    interval.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "position_area"
    _attr_entity_registry_enabled_default = False
    _attr_icon = "mdi:floor-plan"

    def __init__(
        self,
        coordinator: BermudaDataUpdateCoordinator,
        config_entry: BermudaConfigEntry,
        address: str,
    ) -> None:
        super().__init__(coordinator, config_entry, address)
        self.ar = ar.async_get(coordinator.hass)
        self._area_published: PositionAreaView | None = None
        self._area_published_stamp: float = 0.0

    @property
    def unique_id(self):
        """Return unique id for the entity."""
        return f"{self._device.unique_id}{POSITION_AREA_UNIQUE_ID_SUFFIX}"

    def _area_view(self, nowstamp: float) -> PositionAreaView:
        device = self._device
        stamp = getattr(device, "position_stamp", None)
        area_id = getattr(device, "position_area_id", None)
        if (
            area_id is None
            or stamp is None
            or nowstamp - stamp > TRILAT_STALE_AFTER
            or device.position_status not in PUBLISHED_STATUSES
        ):
            return PositionAreaView(None, None, None)
        confidence = getattr(device, "position_area_confidence", None)
        return PositionAreaView(
            area_id=area_id,
            floor_id=device.position_floor_id,
            confidence=None if confidence is None else round(confidence, 2),
        )

    def _area_ratelimit(self) -> PositionAreaView:
        """Publish a room or floor change at once; a confidence change at most once per update interval."""
        nowstamp = monotonic_time_coarse()
        new = self._area_view(nowstamp)
        last = self._area_published
        if (
            last is None
            or (new.area_id, new.floor_id) != (last.area_id, last.floor_id)
            or (new != last and nowstamp - self._area_published_stamp >= self.bermuda_update_interval)
        ):
            self._area_published = new
            self._area_published_stamp = nowstamp
            return new
        return last

    def _area_current(self) -> PositionAreaView:
        if self._area_published is None:
            return self._area_ratelimit()
        return self._area_published

    @callback
    def _handle_coordinator_update(self) -> None:
        """Rate-limit once per coordinator update, so state and attributes always agree."""
        self._area_ratelimit()
        super()._handle_coordinator_update()

    @property
    def native_value(self) -> str | None:
        """The name of the room the position is in, or None."""
        area_id = self._area_current().area_id
        if area_id is None:
            return None
        area = self.ar.async_get_area(area_id)
        return area.name if area is not None else area_id

    @property
    def extra_state_attributes(self) -> Mapping[str, Any] | None:
        """The area id, the floor whose scanners gave the fix and the confidence (0-1)."""
        view = self._area_current()
        return {"area_id": view.area_id, "floor_id": view.floor_id, ATTR_CONFIDENCE: view.confidence}


class BermudaGlobalSensor(BermudaGlobalEntity, SensorEntity):
    """bermuda Global Sensor class."""

    _attr_has_entity_name = True

    @property
    def name(self):
        """Return the name of the sensor."""
        return "Area"

    @property
    def device_class(self):
        """Return de device class of the sensor."""
        return "bermuda__custom_device_class"


class BermudaTotalProxyCount(BermudaGlobalSensor):
    """Counts the total number of proxies we have access to."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def unique_id(self):
        """
        "Uniquely identify this sensor so that it gets stored in the entity_registry,
        and can be maintained / renamed etc by the user.
        """
        return "BERMUDA_GLOBAL_PROXY_COUNT"

    @property
    def native_value(self) -> int:
        """Gets the number of proxies we have access to."""
        return self._cached_ratelimit(len(self.coordinator.scanner_list)) or 0

    @property
    def name(self):
        """Gets the name of the sensor."""
        return "Total proxy count"


class BermudaActiveProxyCount(BermudaGlobalSensor):
    """Counts the number of proxies that are active."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def unique_id(self):
        """
        "Uniquely identify this sensor so that it gets stored in the entity_registry,
        and can be maintained / renamed etc by the user.
        """
        return "BERMUDA_GLOBAL_ACTIVE_PROXY_COUNT"

    @property
    def native_value(self) -> int:
        """Gets the number of proxies we have access to."""
        return self._cached_ratelimit(self.coordinator.count_active_scanners()) or 0

    @property
    def name(self):
        """Gets the name of the sensor."""
        return "Active proxy count"


class BermudaTotalDeviceCount(BermudaGlobalSensor):
    """Counts the total number of devices we can see."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def unique_id(self):
        """
        "Uniquely identify this sensor so that it gets stored in the entity_registry,
        and can be maintained / renamed etc by the user.
        """
        return "BERMUDA_GLOBAL_DEVICE_COUNT"

    @property
    def native_value(self) -> int:
        """Gets the amount of devices we have seen."""
        return self._cached_ratelimit(len(self.coordinator.devices)) or 0

    @property
    def name(self):
        """Gets the name of the sensor."""
        return "Total device count"


class BermudaVisibleDeviceCount(BermudaGlobalSensor):
    """Counts the number of devices that are active."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def unique_id(self):
        """
        "Uniquely identify this sensor so that it gets stored in the entity_registry,
        and can be maintained / renamed etc by the user.
        """
        return "BERMUDA_GLOBAL_VISIBLE_DEVICE_COUNT"

    @property
    def native_value(self) -> int:
        """Gets the amount of devices that are active."""
        return self._cached_ratelimit(self.coordinator.count_active_devices()) or 0

    @property
    def name(self):
        """Gets the name of the sensor."""
        return "Visible device count"
