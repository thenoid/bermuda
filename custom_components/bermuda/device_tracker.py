"""
Create device_tracker entities for Bermuda devices.

Two kinds:

- :class:`BermudaDeviceTracker`, one per device, always: a BaseScannerEntity
  (home/not_home, no latitude/longitude). It deliberately has no coordinates,
  since a GPS-style tracker broke zone and person state (#761, fixed in
  d2b8f37). Do not add coordinates to it.
- :class:`BermudaGeoTracker`, one per device, only when both trilateration and
  map output are on, and disabled by default: a GPS TrackerEntity that puts
  the trilateration fix on HA's map. See geo.py for the frame conventions.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.device_tracker import BaseScannerEntity, TrackerEntity
from homeassistant.components.device_tracker.const import SourceType
from homeassistant.const import ATTR_GPS_ACCURACY, ATTR_LATITUDE, ATTR_LONGITUDE, STATE_HOME, STATE_NOT_HOME
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from . import BermudaConfigEntry, geo
from .const import (
    CONF_GEO_ENABLED,
    CONF_GEO_LATITUDE,
    CONF_GEO_LONGITUDE,
    CONF_GEO_ROTATION,
    CONF_GEO_SCALE,
    CONF_GEO_Y_DOWN,
    CONF_TRILAT_ENABLED,
    DEFAULT_GEO_ENABLED,
    DEFAULT_TRILAT_ENABLED,
    SIGNAL_DEVICE_NEW,
)
from .entity import BermudaEntity, async_remove_suffixed_entities
from .sensor import BermudaPositionEntity, PositionView

if TYPE_CHECKING:
    from collections.abc import Mapping

    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .coordinator import BermudaDataUpdateCoordinator

GEO_UNIQUE_ID_SUFFIX = "_geo"
"""unique_id suffix of the (opt-in) map tracker, see BermudaGeoTracker."""


def geo_output_enabled(options: Mapping[str, Any]) -> bool:
    """True if the map trackers should exist: both trilateration and map output are on."""
    return bool(options.get(CONF_TRILAT_ENABLED, DEFAULT_TRILAT_ENABLED)) and bool(
        options.get(CONF_GEO_ENABLED, DEFAULT_GEO_ENABLED)
    )


def geo_frame(hass: HomeAssistant, options: Mapping[str, Any]) -> geo.GeoFrame | None:
    """The frame from Bermuda's options, anchored at HA's home location unless an anchor is set."""
    return geo.resolve_frame(
        latitude=options.get(CONF_GEO_LATITUDE),
        longitude=options.get(CONF_GEO_LONGITUDE),
        rotation=options.get(CONF_GEO_ROTATION),
        y_down=options.get(CONF_GEO_Y_DOWN),
        scale=options.get(CONF_GEO_SCALE),
        home_latitude=hass.config.latitude,
        home_longitude=hass.config.longitude,
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BermudaConfigEntry,
    async_add_devices: AddEntitiesCallback,
) -> None:
    """Load Device Tracker entities for a config entry."""
    coordinator: BermudaDataUpdateCoordinator = entry.runtime_data.coordinator

    created_devices = []  # list of devices we've already created entities for

    geo_enabled = geo_output_enabled(coordinator.options)
    if not geo_enabled:
        async_remove_suffixed_entities(hass, entry, "device_tracker", GEO_UNIQUE_ID_SUFFIX, "Map output is off")

    @callback
    def device_new(address: str) -> None:
        """
        Create entities for newly-found device.

        Called from the data co-ordinator when it finds a new device that needs
        to have sensors created. Not called directly, but via the dispatch
        facility from HA.
        Make sure you have a full list of scanners ready before calling this.
        """
        if address not in created_devices:
            entities = []
            entities.append(BermudaDeviceTracker(coordinator, entry, address))
            if geo_enabled:
                entities.append(BermudaGeoTracker(coordinator, entry, address))
            # We set update before add to False because we are being
            # call(back(ed)) from the update, so causing it to call another would be... bad.
            async_add_devices(entities, False)
            created_devices.append(address)
        else:
            # _LOGGER.debug(
            #     "Ignoring create request for existing dev_tracker %s", address
            # )
            pass
        # tell the co-ord we've done it.
        coordinator.device_tracker_created(address)

    # Connect device_new to a signal so the coordinator can call it
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_DEVICE_NEW, device_new))

    # Now we must tell the co-ord to do initial refresh, so that it will call our callback.
    # await coordinator.async_config_entry_first_refresh()


class BermudaDeviceTracker(BermudaEntity, BaseScannerEntity):
    """A trackable Bermuda Device."""

    # We switched from BaseTrackerEntity to BaseScannerEntity for in_zone changes
    # and also because Tracker now seems more reliant on the lat/long
    # being present in order to report state correctly).

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_name = "Bermuda Tracker"
    _attr_source_type = SourceType.BLUETOOTH_LE

    @property
    def unique_id(self):
        """Uniquely identify this sensor."""
        return self._device.unique_id

    @property
    def extra_state_attributes(self) -> Mapping[str, Any]:
        """Return extra state attributes for this device."""
        _scannername = self._device.area_advert.name if self._device.area_advert is not None else None
        return {"scanner": _scannername, "area": self._device.area_name}

    @property
    def is_connected(self):
        """Give boolean result for home/not_home."""
        if self._device.zone is None:
            return None
        # if anything other than not home, we are connected.
        return self._device.zone != STATE_NOT_HOME

    @property
    def icon(self) -> str:
        """Return device icon."""
        return "mdi:bluetooth-connect" if self._device.zone == STATE_HOME else "mdi:bluetooth-off"


class BermudaGeoTracker(BermudaPositionEntity, TrackerEntity):
    """
    The trilateration fix as latitude/longitude, for HA's map (opt-in, experimental).

    Separate from :class:`BermudaDeviceTracker`, which stays a coordinate-free
    BaseScannerEntity. Only created when CONF_TRILAT_ENABLED and
    CONF_GEO_ENABLED are both on, and disabled by default.

    - latitude/longitude come from the published (smoothed, deadbanded) fix,
      converted with geo.local_to_geo; location_accuracy is its accuracy in m.
    - With no usable fix (no solve, too few scanners, not converged, or stale
      for TRILAT_STALE_AFTER), latitude/longitude are None, so HA reports the
      state ``unknown`` and the device drops off the map. The last position is
      deliberately *not* kept: a device that has left the house stops being
      heard, and keeping its last fix would show it (and any Person it is
      attached to) at home indefinitely. ``unknown`` is ignored by Person.
    - With a fix, HA works out the zone itself: ``home`` inside the home zone,
      another zone's name, or ``not_home``.
    - Publishing shares the Position sensor's rate limit (BermudaPositionEntity)
      and force_update is off, so an unchanged fix writes no new state.
    - latitude, longitude and gps_accuracy are never stored by the recorder,
      as for the Position sensor's x/y.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "geo"
    _attr_entity_registry_enabled_default = False
    _attr_source_type = SourceType.GPS
    _attr_icon = "mdi:map-marker-radius"
    _unrecorded_attributes = frozenset({ATTR_LATITUDE, ATTR_LONGITUDE, ATTR_GPS_ACCURACY})

    def __init__(
        self,
        coordinator: BermudaDataUpdateCoordinator,
        config_entry: BermudaConfigEntry,
        address: str,
    ) -> None:
        super().__init__(coordinator, config_entry, address)
        self._geo_cache: tuple[PositionView, geo.GeoFrame | None, tuple[float, float] | None] | None = None

    @property
    def unique_id(self):
        """Uniquely identify this entity."""
        return f"{self._device.unique_id}{GEO_UNIQUE_ID_SUFFIX}"

    @property
    def force_update(self) -> bool:
        """Only write a new state when something changed (TrackerEntity forces every write by default)."""
        return False

    def _latlon(self) -> tuple[float, float] | None:
        """
        (latitude, longitude) of the published fix, or None.

        Converted once per published view and frame. The frame is part of the
        cache key because, with no anchor saved, it follows HA's home location:
        when that moves, a device that stands still (so the published view is
        unchanged) must still be shown relative to the new home.
        """
        view = self._position_current()
        frame = geo_frame(self.hass, self.coordinator.options)
        cached = self._geo_cache
        if cached is not None and cached[0] is view and cached[1] == frame:
            return cached[2]
        latlon = None
        if view.has_fix and frame is not None:
            latlon = geo.local_to_geo(frame, view.x, view.y)  # type: ignore[arg-type]
        self._geo_cache = (view, frame, latlon)
        return latlon

    @property
    def latitude(self) -> float | None:
        """Latitude of the fix, or None without one."""
        latlon = self._latlon()
        return None if latlon is None else latlon[0]

    @property
    def longitude(self) -> float | None:
        """Longitude of the fix, or None without one."""
        latlon = self._latlon()
        return None if latlon is None else latlon[1]

    @property
    def location_accuracy(self) -> float:
        """Accuracy of the fix in metres (0 without one, as TrackerEntity expects a number)."""
        view = self._position_current()
        if not view.has_fix or self._latlon() is None:
            return 0
        return round(view.accuracy, 1)  # type: ignore[arg-type]

    @property
    def extra_state_attributes(self) -> Mapping[str, Any]:
        """How the fix was found, as on the Position sensor."""
        view = self._position_current()
        return {"floor_id": view.floor_id, "status": view.status}
