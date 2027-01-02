"""Admin-only websocket commands for Bermuda's live map."""

from __future__ import annotations

from hashlib import sha256
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from bluetooth_data_tools import monotonic_time_coarse
from homeassistant.components import websocket_api
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from . import positioning
from .area_selection import FLOOR_VOTE_ROSTER_MAX_AGE
from .const import (
    ADDR_TYPE_PRIVATE_BLE_DEVICE,
    CONF_MAP_PANEL,
    CONF_TRILAT_ENABLED,
    DEFAULT_MAP_PANEL,
    DEFAULT_TRILAT_ENABLED,
    DOMAIN,
    SIGNAL_LAYOUT_CHANGED,
    VERSION,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from . import BermudaConfigEntry
    from .bermuda_device import BermudaDevice
    from .coordinator import BermudaDataUpdateCoordinator

MAX_DEVICES = 50
# Sent as the "error" of a final subscription event. The panel retries after
# "reloading" and stops after "not_enabled".
CLOSE_NOT_ENABLED = "not_enabled"
CLOSE_RELOADING = "reloading"


@callback
def async_register_commands(hass: HomeAssistant) -> None:
    """Register both map commands once, when the panel is first enabled."""
    websocket_api.async_register_command(hass, websocket_layout)
    websocket_api.async_register_command(hass, websocket_subscribe)


@callback
def async_close_subscriptions(entry: BermudaConfigEntry) -> None:
    """
    Notify remaining clients and release all map consumers on entry unload.

    Saving any option reloads the entry, and the entry options already hold the
    new values here. Clients are told to reconnect unless the map was turned
    off or the entry is being disabled.
    """
    options = entry.options
    enabled = options.get(CONF_TRILAT_ENABLED, DEFAULT_TRILAT_ENABLED) and options.get(
        CONF_MAP_PANEL, DEFAULT_MAP_PANEL
    )
    code = CLOSE_RELOADING if enabled and entry.disabled_by is None else CLOSE_NOT_ENABLED
    for close in tuple(entry.runtime_data.map_subscriptions):
        close(code)


def _enabled_entry(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg_id: int
) -> BermudaConfigEntry | None:
    """Commands survive reloads, so look up the loaded entry on each request."""
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        options = entry.runtime_data.coordinator.options
        if options[CONF_TRILAT_ENABLED] and options[CONF_MAP_PANEL]:
            return entry
    connection.send_error(
        msg_id,
        CLOSE_NOT_ENABLED,
        "The Bermuda map is not enabled.",
        translation_domain=DOMAIN,
        translation_key="map_not_enabled",
    )
    return None


def _devices(coordinator: BermudaDataUpdateCoordinator) -> dict[str, BermudaDevice]:
    """Map selectable addresses to devices, keeping Private BLE identity keys out of the browser."""
    devices = {}
    for device in coordinator.devices.values():
        if not device.create_sensor or device.is_scanner:
            continue
        address = device.address
        if device.address_type == ADDR_TYPE_PRIVATE_BLE_DEVICE:
            address = "private-" + sha256(address.encode()).hexdigest()[:24]
        devices[address] = device
    return devices


def _floor_id(coordinator: BermudaDataUpdateCoordinator, floor_id: str | None) -> str | None:
    """Show items on a deleted floor with those that have no floor, so the map still draws them."""
    return floor_id if floor_id is not None and coordinator.fr.async_get_floor(floor_id) else None


def _layout(coordinator: BermudaDataUpdateCoordinator) -> dict[str, Any]:
    """Use the solver's scanner identities and the Position area sensor's room rules."""
    now = monotonic_time_coarse()
    scanners = []
    for anchor in positioning.build_anchors(coordinator).values():
        scanner = anchor.scanner
        age = max(0.0, now - scanner.last_seen) if scanner.last_seen else None
        scanners.append(
            {
                "address": anchor.address,
                "name": scanner.name,
                "x": anchor.x,
                "y": anchor.y,
                "floor_id": _floor_id(coordinator, anchor.floor_id),
                "online": age is not None and age <= FLOOR_VOTE_ROSTER_MAX_AGE,
                "last_seen_s": age,
            }
        )
    shapes = positioning.saved_rooms(coordinator.options, positioning.area_floors(coordinator.ar))
    rooms = [
        {
            "area_id": area_id,
            "name": coordinator.ar.async_get_area(area_id).name,
            "floor_id": _floor_id(coordinator, room.floor_id),
            "points": room.points,
        }
        for area_id, room in shapes.items()
    ]

    used = {item["floor_id"] for item in scanners + rooms}
    floors = [
        {"floor_id": floor.floor_id, "name": floor.name, "level": floor.level}
        for floor in coordinator.fr.async_list_floors()
        if floor.floor_id in used
    ]
    floors.sort(key=lambda f: (f["level"] is None, f["level"], f["name"].casefold()))
    if None in used:
        floors.append({"floor_id": None, "name": "Unassigned", "level": None})

    devices = []
    for address, device in _devices(coordinator).items():
        # The default name can contain the raw address, even for Private BLE.
        name = device.name
        if device.address != address and device.address in name.casefold():
            name = address
        devices.append({"address": address, "name": name, "published": positioning.has_published_fix(device, now)})
    return {
        "floors": floors,
        "rooms": rooms,
        "scanners": scanners,
        "devices": devices,
        "units": "ft" if coordinator.hass.config.units == US_CUSTOMARY_SYSTEM else "m",
        "version": VERSION,
    }


@websocket_api.websocket_command({"type": f"{DOMAIN}/map/layout"})
@websocket_api.require_admin
@callback
def websocket_layout(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Return the placed scanners, rooms and tracked devices."""
    if entry := _enabled_entry(hass, connection, msg["id"]):
        connection.send_result(msg["id"], _layout(entry.runtime_data.coordinator))


def _position(coordinator: BermudaDataUpdateCoordinator, address: str, device_id: str, now: float) -> dict[str, Any]:
    """Return only published fixes, including when a device is untracked or its fix ages out."""
    device = coordinator.devices.get(device_id)
    if device and not device.create_sensor:
        device = None
    published = positioning.has_published_fix(device, now)
    area = coordinator.ar.async_get_area(device.position_area_id) if published and device.position_area_id else None
    return {
        "address": address,
        "status": positioning.shown_status(device, now),
        "floor_id": _floor_id(coordinator, device.position_floor_id) if device else None,
        "x": device.position_x if published else None,
        "y": device.position_y if published else None,
        "accuracy": device.position_accuracy if published else None,
        "area": area.name if area else None,
        "anchors": [{"address": scanner, "distance": distance} for scanner, distance, _, _ in device.position_ranges]
        if published
        else [],
    }


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/map/subscribe", vol.Required("addresses"): list})
@websocket_api.require_admin
@callback
def websocket_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """
    Send an initial snapshot then one event per coordinator update, and say when the layout changes.

    An open page subscribes with no addresses before any device is picked, so it
    still hears about layout changes and reloads. Then no update is sent.
    """
    msg_id = msg["id"]
    if not (entry := _enabled_entry(hass, connection, msg_id)):
        return
    coordinator = entry.runtime_data.coordinator
    subscriptions = entry.runtime_data.map_subscriptions
    devices = _devices(coordinator)
    addresses = msg["addresses"]
    if (
        len(addresses) > MAX_DEVICES
        or any(not isinstance(a, str) or a not in devices for a in addresses)
        or len(set(addresses)) != len(addresses)
    ):
        connection.send_error(
            msg_id,
            websocket_api.ERR_INVALID_FORMAT,
            "Choose up to 50 distinct tracked devices from the Bermuda map.",
            translation_domain=DOMAIN,
            translation_key="map_invalid_devices",
        )
        return
    selected = {address: devices[address].address for address in addresses}

    @callback
    def send_snapshot(*, always: bool = False) -> None:
        # The account can lose its administrator role while the page is open.
        if not connection.user.is_admin:
            close()
            return
        if not selected and not always:
            return
        now = monotonic_time_coarse()
        connection.send_event(
            msg_id,
            {"devices": [_position(coordinator, address, device_id, now) for address, device_id in selected.items()]},
        )

    @callback
    def layout_changed() -> None:
        # A layout sync applies new positions and rooms without reloading the entry.
        connection.send_event(msg_id, {"layout_changed": True})

    @callback
    def unsubscribe() -> None:
        if close in subscriptions:
            subscriptions.remove(close)
            for remove in removers:
                remove()

    @callback
    def close(code: str = CLOSE_NOT_ENABLED) -> None:
        unsubscribe()
        # A later unsubscribe from the client should succeed without retaining the old coordinator.
        connection.subscriptions[msg_id] = lambda: None
        connection.send_event(msg_id, {"devices": [], "error": code})

    removers = [coordinator.async_add_position_consumer(device_id) for device_id in selected.values()]
    removers.append(coordinator.async_add_listener(send_snapshot))
    removers.append(async_dispatcher_connect(hass, SIGNAL_LAYOUT_CHANGED, layout_changed))
    subscriptions.add(close)
    connection.subscriptions[msg_id] = unsubscribe
    connection.send_result(msg_id)
    send_snapshot(always=True)
