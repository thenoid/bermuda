"""BermudaEntity class."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

from bluetooth_data_tools import monotonic_time_coarse
from homeassistant.core import callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    _LOGGER,
    ADDR_TYPE_IBEACON,
    ADDR_TYPE_PRIVATE_BLE_DEVICE,
    ATTRIBUTION,
    CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    DOMAIN_PRIVATE_BLE_DEVICE,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from . import BermudaConfigEntry
    from .coordinator import BermudaDataUpdateCoordinator
    # from . import BermudaDevice


@callback
def async_remove_suffixed_entities(
    hass: HomeAssistant, entry: BermudaConfigEntry, domain: str, suffix: str, reason: str
) -> None:
    """
    Remove this entry's ``domain`` entities whose unique_id ends in ``suffix`` from the entity registry.

    Called at platform setup when an opt-in entity is turned off, so that
    turning it off (which reloads the entry) does not leave every device with
    an orphaned, "unavailable" entity.
    """
    registry = er.async_get(hass)
    for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (
            entity_entry.domain == domain
            and entity_entry.platform == DOMAIN
            and entity_entry.unique_id.endswith(suffix)
        ):
            _LOGGER.debug("%s, removing %s", reason, entity_entry.entity_id)
            registry.async_remove(entity_entry.entity_id)


class BermudaEntity(CoordinatorEntity):
    """
    Co-ordinator for Bermuda data.

    Gathers the device infor for receivers and transmitters, calculates
    distances etc.
    """

    def __init__(
        self,
        coordinator: BermudaDataUpdateCoordinator,
        config_entry: BermudaConfigEntry,
        address: str,
    ) -> None:
        super().__init__(coordinator)
        self.coordinator = coordinator
        self.config_entry = config_entry
        self.address = address
        self._device = coordinator.devices[address]
        self._lastname = self._device.name  # So we can track when we get a new name
        self.ar = ar.async_get(coordinator.hass)
        self.dr = dr.async_get(coordinator.hass)
        self.devreg_init_done = False

        self.bermuda_update_interval = config_entry.options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
        self.bermuda_last_state: Any = 0
        self.bermuda_last_stamp: float = 0

    def _cached_ratelimit(self, statevalue: Any, fast_falling=True, fast_rising=False, interval=None):
        """
        Uses the CONF_UPDATE_INTERVAL and other logic to return either the given statevalue
        or an older, cached value. Helps to reduce excess sensor churn without compromising latency.

        Mostly suitable for MEASUREMENTS, but should work with strings, too.
        If interval is specified the cache will use that (in seconds), otherwise the deafult is
        the CONF_UPPDATE_INTERVAL (typically suitable for fast-close slow-far sensors)
        """
        if interval is not None:
            self.bermuda_update_interval = interval

        nowstamp = monotonic_time_coarse()
        if (
            (self.bermuda_last_stamp < nowstamp - self.bermuda_update_interval)  # Cache is stale
            or (self._device.ref_power_changed > nowstamp - 2)  # ref power changed in last 2sec
            or (self.bermuda_last_state is None)  # Nothing compares to you.
            or (statevalue is None)  # or you.
            or (fast_falling and statevalue < self.bermuda_last_state)  # (like Distance)
            or (fast_rising and statevalue > self.bermuda_last_state)  # (like RSSI)
        ):
            # Publish the new value and update cache
            self.bermuda_last_stamp = nowstamp
            self.bermuda_last_state = statevalue
            return statevalue
        else:
            # Send the cached value, don't update cache
            return self.bermuda_last_state

    @callback
    def _handle_coordinator_update(self) -> None:
        """
        Handle updated data from the co-ordinator.

        Any specific things we want to do during an update cycle
        """
        if not self.devreg_init_done and self.device_entry:
            self._device.name_by_user = self.device_entry.name_by_user
            self.devreg_init_done = True
        if self._device.name != self._lastname:
            self._lastname = self._device.name
            if self.device_entry:
                # We have a new name locally, so let's update the device registry.
                self.dr.async_update_device(self.device_entry.id, name=self._device.name)
        self.async_write_ha_state()

    @property
    def unique_id(self):
        """Return a unique ID to use for this entity."""
        return self._device.unique_id

    @property
    def device_info(self):
        """
        Implementing this creates an entry in the device registry.

        This is responsible for linking Bermuda entities to devices,
        and also for matching up to device entries for other integrations.
        """
        # Match up our entity with any existing device entries.
        # For scanners we use ethernet MAC, which looks like they are
        # normally stored lowercased, otherwise we use our btmac, which
        # seem to be stored uppercased.
        # existing_device_id = None
        domain_name = DOMAIN
        model = None

        if self._device.is_scanner:
            # ESPHome proxies prior to 2025.3 report their WIFI MAC for any address,
            # except for received iBeacons.
            connections = {
                # Keeps the distance_to entities the same across pre/post 2025.3
                (dr.CONNECTION_NETWORK_MAC, (self._device.address_wifi_mac or self._device.address).lower()),
                # Ensures we can also match the Bluetooth integration entities.
                (dr.CONNECTION_BLUETOOTH, (self._device.address_ble_mac or self._device.address).upper()),
            }
        elif self._device.address_type == ADDR_TYPE_IBEACON:
            # ibeacon doesn't (yet) actually set a "connection", but
            # this "matches" what it stores for identifier.
            connections = {("ibeacon", self._device.address.lower())}
            model = f"iBeacon: {self._device.address.lower()}"
        elif self._device.address_type == ADDR_TYPE_PRIVATE_BLE_DEVICE:
            # Private BLE Device integration doesn't specify "connection" tuples,
            # so we use what it defines for the "identifier" instead.
            connections = {("private_ble_device", self._device.address.lower())}
            # We don't set the model since the Private BLE integration should have
            # already named it nicely.
            # model = f"IRK: {self._device.address.lower()[:4]}"
            # We look up and use the device from the registry so we get
            # the private_ble_device device congealment!
            # The "connection" is actually being used as the "identifiers" tuple
            # here.
            # dr_device = self.devreg.async_get_device(connection)
            # if dr_device is not None:
            #    existing_device_id = dr_device.id
            domain_name = DOMAIN_PRIVATE_BLE_DEVICE
        else:
            connections = {(dr.CONNECTION_BLUETOOTH, self._device.address.upper())}
            # No need to set model, since MAC address will be shown via connection.
            # model = f"Bermuda: {self._device.address.lower()}"

        device_info = {
            "identifiers": {(domain_name, self._device.unique_id)},
            "connections": connections,
            "name": self._device.name,
        }
        if model is not None:
            device_info["model"] = model
        # if existing_device_id is not None:
        #    device_info['id'] = existing_device_id

        return device_info

    @property
    def device_state_attributes(self):
        """Return the state attributes."""
        return {
            "attribution": ATTRIBUTION,
            "id": str(self.coordinator.data.get("id")),
            "integration": DOMAIN,
        }


class ShownView(Protocol):
    """A derived, immutable view of a device that an entity publishes."""

    def shown(self) -> tuple:
        """The values as published (rounded), to tell whether anything visible changed."""
        ...


class BermudaViewEntity[ViewT: ShownView](BermudaEntity):
    """
    Base for entities that publish a view derived from the device.

    Used by the Position and Position area sensors and the map tracker.

    The one rate limit they share, kept apart from ``_cached_ratelimit``'s
    state: a view replaces the published one at once when
    :meth:`_publish_at_once` says so (eg the fix moved past the deadband, or
    the room changed), otherwise only once ``bermuda_update_interval`` has
    passed and anything shown changed. It is applied once per coordinator
    update, so state and attributes always agree; subclasses read the
    published view with :meth:`_current_view`.
    """

    def __init__(
        self,
        coordinator: BermudaDataUpdateCoordinator,
        config_entry: BermudaConfigEntry,
        address: str,
    ) -> None:
        super().__init__(coordinator, config_entry, address)
        self._published_view: ViewT | None = None
        self._published_view_stamp: float = 0.0

    async def async_added_to_hass(self) -> None:
        """
        Tell the coordinator this device's position is used, for as long as the entity exists.

        Only devices with such an entity (or chosen for the position history)
        are solved. A disabled entity is never added, and disabling one removes
        it, so this follows the entity registry without reading it every cycle.
        """
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.async_add_position_consumer(self.address))

    def _build_view(self, nowstamp: float) -> ViewT:
        """The view of the device now (``nowstamp`` is monotonic, as the device's stamps)."""
        raise NotImplementedError

    def _publish_at_once(self, last: ViewT, new: ViewT) -> bool:
        """True if ``new`` must replace the published ``last`` without waiting for the update interval."""
        raise NotImplementedError

    def _ratelimited_view(self) -> ViewT:
        """Return the view to publish now, replacing the published view if it should change."""
        nowstamp = monotonic_time_coarse()
        new = self._build_view(nowstamp)
        last = self._published_view
        if (
            last is None
            or self._publish_at_once(last, new)
            or (nowstamp - self._published_view_stamp >= self.bermuda_update_interval and new.shown() != last.shown())
        ):
            self._published_view = new
            self._published_view_stamp = nowstamp
            return new
        return last

    def _current_view(self) -> ViewT:
        """The published view (computed on first use)."""
        if self._published_view is None:
            return self._ratelimited_view()
        return self._published_view

    @callback
    def _handle_coordinator_update(self) -> None:
        """Rate-limit once per coordinator update, so state and attributes always agree."""
        self._ratelimited_view()
        super()._handle_coordinator_update()


class BermudaGlobalEntity(CoordinatorEntity):
    """Holds all Bermuda global data under one entity type/device."""

    def __init__(
        self,
        coordinator: BermudaDataUpdateCoordinator,
        config_entry: BermudaConfigEntry,
    ) -> None:
        super().__init__(coordinator)
        self.coordinator = coordinator
        self.config_entry = config_entry
        self._cache_ratelimit_value = None
        self._cache_ratelimit_stamp: float = 0
        self._cache_ratelimit_interval = 60

    @callback
    def _handle_coordinator_update(self) -> None:
        """
        Handle updated data from the co-ordinator.

        (we don't need to implement this, but if we want to do anything special we can)
        """
        self.async_write_ha_state()

    def _cached_ratelimit(self, statevalue: Any, interval: int | None = None):
        """A simple way to rate-limit sensor updates."""
        if interval is not None:
            self._cache_ratelimit_interval = interval
        nowstamp = monotonic_time_coarse()

        if nowstamp > self._cache_ratelimit_stamp + self._cache_ratelimit_interval:
            self._cache_ratelimit_stamp = nowstamp
            self._cache_ratelimit_value = statevalue
            return statevalue
        else:
            return self._cache_ratelimit_value

    @property
    def device_info(self):
        """Implementing this creates an entry in the device registry."""
        return {
            "identifiers": {(DOMAIN, "BERMUDA_GLOBAL")},
            "name": "Bermuda Global",
        }
