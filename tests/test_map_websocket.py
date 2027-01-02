"""Exercise Bermuda's map commands through HA's websocket dispatcher, without a network connection."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from custom_components.bermuda import map_websocket
from custom_components.bermuda.bermuda_device import BermudaDevice
from custom_components.bermuda.const import (
    CONF_MAP_PANEL,
    CONF_ROOM_POLYGONS,
    CONF_SCANNER_POSITIONS,
    CONF_TRILAT_ENABLED,
    TRILAT_STALE_AFTER,
    VERSION,
)

NOW = 500.0
PHONE = "aa:00:00:00:00:01"
WATCH = "aa:00:00:00:00:02"
UNTRACKED = "aa:00:00:00:00:03"
SCANNER = "bb:00:00:00:00:01"
LAYOUT = "bermuda/map/layout"
SUBSCRIBE = "bermuda/map/subscribe"


def _device(coordinator, address, name, tracked=True):
    device = BermudaDevice(address, coordinator)
    device.create_sensor = tracked
    device.name = name
    coordinator.devices[address] = device
    return device


@pytest.fixture
async def coordinator(hass, setup_bermuda_entry):
    """Enable the map on a real entry without setting up the frontend."""
    with patch.object(hass, "http", Mock(async_register_static_paths=AsyncMock())):
        hass.config_entries.async_update_entry(
            setup_bermuda_entry, options={CONF_TRILAT_ENABLED: True, CONF_MAP_PANEL: True}
        )
        await hass.async_block_till_done()
    coordinator = setup_bermuda_entry.runtime_data.coordinator
    first = coordinator.fr.async_create("Floor 1", level=1)
    room = coordinator.ar.async_create("Room A", floor_id=first.floor_id)
    phone = _device(coordinator, PHONE, "Demo Phone")
    phone.position_status = "ok"
    phone.position_stamp = NOW
    phone.position_x, phone.position_y, phone.position_accuracy = 0.0, 3.25, 2.0
    phone.position_floor_id = first.floor_id
    phone.position_area_id = room.id
    phone.position_ranges = ((SCANNER, 3.25, 0.3, 1.0),)
    _device(coordinator, WATCH, "Demo Watch")
    _device(coordinator, UNTRACKED, "Demo Beacon", tracked=False)
    with patch.object(map_websocket, "monotonic_time_coarse", return_value=NOW):
        yield coordinator


@pytest.fixture
def client(hass, coordinator):
    """Send messages through the real schema, admin guard, unsubscribe and close paths."""
    messages = []

    def receive(message):
        messages.append(message if isinstance(message, dict) else json.loads(message))

    connection = websocket_api.ActiveConnection(
        Mock(), hass, receive, SimpleNamespace(is_admin=True, name="Demo"), None, None
    )

    def request(command, **payload):
        connection.async_handle({"id": connection.last_id + 1, "type": command, **payload})

    yield connection, request, messages
    connection.async_handle_close()


async def test_only_admins_can_use_map(client, coordinator):
    connection, request, messages = client
    connection.user.is_admin = False
    request(LAYOUT)
    request(SUBSCRIBE, addresses=[PHONE])
    assert [m["error"]["code"] for m in messages] == ["unauthorized", "unauthorized"]
    assert not connection.subscriptions
    assert not coordinator._positions_wanted


async def test_losing_admin_access_ends_updates(client, coordinator):
    connection, request, messages = client
    request(SUBSCRIBE, addresses=[PHONE])
    connection.user.is_admin = False
    coordinator.async_update_listeners()
    assert messages[-1]["event"] == {"devices": [], "error": "not_enabled"}
    assert not coordinator._positions_wanted


async def test_commands_guard_loaded_entry(hass, client, coordinator):
    _, request, messages = client
    assert await hass.config_entries.async_unload(coordinator.config_entry.entry_id)
    request(LAYOUT)
    request(SUBSCRIBE, addresses=[PHONE])
    assert [m["error"]["code"] for m in messages] == ["not_enabled", "not_enabled"]


@pytest.mark.parametrize("option", [CONF_MAP_PANEL, CONF_TRILAT_ENABLED])
async def test_commands_guard_both_options(hass, client, coordinator, option):
    _, request, messages = client
    request(SUBSCRIBE, addresses=[PHONE])
    entry = coordinator.config_entry
    hass.config_entries.async_update_entry(entry, options={**entry.options, option: False})
    await hass.async_block_till_done()
    assert messages[-1]["event"] == {"devices": [], "error": "not_enabled"}
    assert not coordinator._positions_wanted
    messages.clear()
    request(LAYOUT)
    request(SUBSCRIBE, addresses=[PHONE])
    assert [m["error"]["code"] for m in messages] == ["not_enabled", "not_enabled"]
    assert not entry.runtime_data.coordinator._positions_wanted


async def test_layout(client, coordinator):
    _, request, messages = client
    coordinator.fr.async_create("Floor 3", level=2)
    coordinator.fr.async_create("Floor 2", level=2)
    coordinator.fr.async_create("Unused", level=0)
    coordinator.fr.async_create("Floor X")
    coordinator.ar.async_create("Room B", floor_id="floor_3")
    coordinator.ar.async_create("Room C")
    points = [[0, 0], [0, 6], [5, 6], [5, 0]]
    coordinator.options[CONF_ROOM_POLYGONS] = {
        "room_a": {"points": points},
        "room_b": {"floor_id": "floor_2", "points": points},
        # Saved on a floor that was deleted from the floor registry since.
        "room_c": {"floor_id": "gone", "points": points},
        "deleted": {"points": points},
    }
    # The address changed since this scanner was placed, but the identity is stable.
    older = "bb:00:00:00:00:00"
    positions = {}
    for index, floor_id in enumerate(["floor_3", "floor_x", None, "unused", "gone"], start=1):
        address = f"bb:00:00:00:00:{index:02}"
        scanner = _device(coordinator, address, f"Scanner {index}", tracked=False)
        scanner.floor_id = floor_id
        scanner.last_seen = NOW - 1 if index == 1 else NOW - 120
        coordinator.get_scanners.add(scanner)
        if index == 1:
            scanner.unique_id = older
            positions[older] = {"x": 0.0, "y": 5.0, "unique_id": older}
        elif index != 4:
            positions[address] = {"x": index, "y": 0.0}
    coordinator.options[CONF_SCANNER_POSITIONS] = positions
    request(LAYOUT)
    layout = messages[-1]["result"]
    assert layout["floors"] == [
        {"floor_id": "floor_1", "name": "Floor 1", "level": 1},
        {"floor_id": "floor_2", "name": "Floor 2", "level": 2},
        {"floor_id": "floor_3", "name": "Floor 3", "level": 2},
        {"floor_id": "floor_x", "name": "Floor X", "level": None},
        {"floor_id": None, "name": "Unassigned", "level": None},
    ]
    assert layout["rooms"] == [
        {"area_id": "room_a", "name": "Room A", "floor_id": "floor_1", "points": points},
        {"area_id": "room_b", "name": "Room B", "floor_id": "floor_2", "points": points},
        {"area_id": "room_c", "name": "Room C", "floor_id": None, "points": points},
    ]
    scanners = {s["address"]: s for s in layout["scanners"]}
    assert len(scanners) == 4
    assert scanners["bb:00:00:00:00:05"]["floor_id"] is None
    assert scanners[SCANNER] == {
        "address": SCANNER,
        "name": "Scanner 1",
        "floor_id": "floor_3",
        "x": 0,
        "y": 5,
        "online": True,
        "last_seen_s": 1,
    }
    assert scanners["bb:00:00:00:00:02"]["online"] is False
    assert layout["devices"] == [
        {"address": PHONE, "name": "Demo Phone", "published": True},
        {"address": WATCH, "name": "Demo Watch", "published": False},
    ]
    assert layout["units"] == "m"
    assert layout["version"] == VERSION
    assert not coordinator._positions_wanted
    coordinator.hass.config.units = US_CUSTOMARY_SYSTEM
    request(LAYOUT)
    assert messages[-1]["result"]["units"] == "ft"


async def test_subscription_snapshots_and_unsubscribe(client, coordinator):
    connection, request, messages = client
    request(SUBSCRIBE, addresses=[PHONE, WATCH])
    assert coordinator._positions_wanted == {PHONE, WATCH}
    assert len(messages) == 2
    assert messages[0]["success"]
    assert messages[1]["type"] == "event"
    phone, watch = messages[1]["event"]["devices"]
    assert phone == {
        "address": PHONE,
        "x": 0,
        "y": 3.25,
        "accuracy": 2,
        "floor_id": "floor_1",
        "status": "ok",
        "area": "Room A",
        "anchors": [{"address": SCANNER, "distance": 3.25}],
    }
    assert watch["address"] == WATCH
    assert watch["x"] is watch["y"] is watch["area"] is None
    coordinator.devices[PHONE].position_x = 1.5
    coordinator.async_update_listeners()
    assert len(messages) == 3
    assert messages[-1]["event"]["devices"] == [dict(phone, x=1.5), watch]
    coordinator.devices[PHONE].position_stamp -= TRILAT_STALE_AFTER + 1
    coordinator.async_update_listeners()
    assert len(messages) == 4
    stale = messages[-1]["event"]["devices"][0]
    assert stale["status"] == "stale"
    assert stale["x"] is stale["y"] is stale["area"] is stale["accuracy"] is None
    assert not stale["anchors"]
    remove = connection.subscriptions[1]
    request("unsubscribe_events", subscription=1)
    assert messages[-1]["success"]
    remove()  # Safe to call again.
    assert not coordinator._positions_wanted
    assert not coordinator.config_entry.runtime_data.map_subscriptions
    coordinator.async_update_listeners()
    assert len(messages) == 5


async def test_close_releases_only_the_connections_consumers(client, coordinator):
    connection, request, messages = client
    remove_sensor = coordinator.async_add_position_consumer(PHONE)
    request(SUBSCRIBE, addresses=[PHONE, WATCH])
    request(SUBSCRIBE, addresses=[WATCH])
    assert coordinator._position_consumers == {PHONE: 2, WATCH: 2}
    connection.async_handle_close()
    assert coordinator._position_consumers == {PHONE: 1}
    assert not coordinator.config_entry.runtime_data.map_subscriptions
    coordinator.async_update_listeners()
    assert len(messages) == 4
    remove_sensor()


async def test_entry_unload_closes_active_subscriptions(hass, client, coordinator):
    _, request, messages = client
    request(SUBSCRIBE, addresses=[PHONE])
    assert await hass.config_entries.async_unload(coordinator.config_entry.entry_id)
    assert not coordinator._positions_wanted
    # The options still enable the map, so the panel waits for the entry to return.
    assert messages[-1]["event"] == {"devices": [], "error": "reloading"}
    request("unsubscribe_events", subscription=1)
    assert messages[-1]["success"]
    request(LAYOUT)
    assert messages[-1]["error"]["code"] == "not_enabled"


async def test_validate_addresses(client, coordinator):
    connection, request, messages = client
    many = [_device(coordinator, f"cc:00:00:00:00:{n:02x}", f"Device {n}").address for n in range(51)]
    request(SUBSCRIBE)
    invalid_lists = (None, PHONE, [""], [1], [{}], [PHONE, PHONE], [UNTRACKED], ["unknown"], many)
    for invalid in invalid_lists:
        request(SUBSCRIBE, addresses=invalid)
    assert len(messages) == len(invalid_lists) + 1
    assert [m["error"]["code"] for m in messages] == ["invalid_format"] * len(messages), messages
    assert not connection.subscriptions
    assert not coordinator._positions_wanted
    request(SUBSCRIBE, addresses=many[:50])
    assert coordinator._positions_wanted == set(many[:50])


async def test_private_identity_key_stays_on_server(client, coordinator):
    _, request, messages = client
    irk = "ab" * 16
    _device(coordinator, irk, f"bermuda_{irk}")
    request(LAYOUT)
    token = messages[-1]["result"]["devices"][-1]["address"]
    request(SUBSCRIBE, addresses=[token])
    assert messages[-1]["event"]["devices"][0]["address"] == token
    assert coordinator._positions_wanted == {irk}
    assert irk not in json.dumps(messages)


async def test_saving_options_tells_clients_to_reconnect(hass, client, coordinator):
    _, request, messages = client
    request(SUBSCRIBE, addresses=[PHONE])
    entry = coordinator.config_entry
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_ROOM_POLYGONS: {}})
    await hass.async_block_till_done()
    assert messages[-1]["event"] == {"devices": [], "error": "reloading"}
    assert not coordinator._positions_wanted
    reloaded = entry.runtime_data.coordinator
    assert reloaded is not coordinator
    _device(reloaded, PHONE, "Demo Phone")
    request(LAYOUT)
    assert messages[-1]["success"]
    request(SUBSCRIBE, addresses=[PHONE])
    assert messages[-1]["event"]["devices"][0]["address"] == PHONE
    assert reloaded._positions_wanted == {PHONE}


async def test_disabling_the_entry_does_not_ask_clients_to_wait(hass, client, coordinator):
    _, request, messages = client
    request(SUBSCRIBE, addresses=[PHONE])
    assert await hass.config_entries.async_set_disabled_by(coordinator.config_entry.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    assert messages[-1]["event"] == {"devices": [], "error": "not_enabled"}


async def test_layout_changes_reach_open_maps(client, coordinator):
    connection, request, messages = client
    request(SUBSCRIBE, addresses=[PHONE])
    count = len(messages)
    coordinator.apply_layout(
        {
            CONF_SCANNER_POSITIONS: {SCANNER: {"x": 1.0, "y": 2.0}},
            CONF_ROOM_POLYGONS: coordinator.options[CONF_ROOM_POLYGONS],
        }
    )
    assert messages[count:] == [{"id": 1, "type": "event", "event": {"layout_changed": True}}]
    # Moving a drawn room's area to another floor changes the plan too.
    points = [[0, 0], [0, 6], [5, 6], [5, 0]]
    coordinator.options[CONF_ROOM_POLYGONS] = {"room_a": {"points": points}}
    coordinator.refresh_room_floors()
    count = len(messages)
    second = coordinator.fr.async_create("Floor 2", level=2)
    coordinator.ar.async_update("room_a", floor_id=second.floor_id)
    coordinator.refresh_room_floors()
    assert messages[count:] == [{"id": 1, "type": "event", "event": {"layout_changed": True}}]
    count = len(messages)
    # Nothing moved, as on most NeonPlan polls.
    coordinator.refresh_room_floors()
    assert len(messages) == count
    request("unsubscribe_events", subscription=1)
    count = len(messages)
    coordinator.apply_layout({CONF_SCANNER_POSITIONS: {}, CONF_ROOM_POLYGONS: {}})
    assert len(messages) == count


async def test_an_empty_selection_still_hears_layout_changes_and_reloads(hass, client, coordinator):
    connection, request, messages = client
    request(SUBSCRIBE, addresses=[])
    assert messages[0]["success"]
    assert messages[1]["event"] == {"devices": []}
    assert not coordinator._positions_wanted
    # Nothing to send on each update.
    coordinator.async_update_listeners()
    assert len(messages) == 2
    coordinator.apply_layout({CONF_SCANNER_POSITIONS: {SCANNER: {"x": 1.0, "y": 2.0}}, CONF_ROOM_POLYGONS: {}})
    assert messages[-1]["event"] == {"layout_changed": True}
    assert await hass.config_entries.async_unload(coordinator.config_entry.entry_id)
    assert messages[-1]["event"] == {"devices": [], "error": "reloading"}


async def test_an_empty_selection_still_checks_admin_access(client, coordinator):
    connection, request, messages = client
    request(SUBSCRIBE, addresses=[])
    connection.user.is_admin = False
    coordinator.async_update_listeners()
    assert messages[-1]["event"] == {"devices": [], "error": "not_enabled"}
    assert not coordinator.config_entry.runtime_data.map_subscriptions


async def test_positions_on_a_deleted_floor_join_the_unassigned_tab(client, coordinator):
    _, request, messages = client
    coordinator.devices[PHONE].position_floor_id = "gone"
    request(SUBSCRIBE, addresses=[PHONE])
    assert messages[-1]["event"]["devices"][0]["floor_id"] is None
