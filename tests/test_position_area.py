"""The Position area sensor: options plumbing, the coordinator step, the positioning glue and the entity.

Follows tests/test_position_sensor.py: SimpleNamespace stand-ins for the
coordinator and device with the entity clock patched, and a real config
entry for the registry cleanup on reload.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockEntityPlatform

from custom_components.bermuda import positioning, sensor
from custom_components.bermuda import entity as entity_module
from custom_components.bermuda.bermuda_device import BermudaDevice
from custom_components.bermuda.const import (
    CONF_ROOM_POLYGONS,
    CONF_TRILAT_ENABLED,
    CONF_UPDATE_INTERVAL,
    DOMAIN,
    NAME,
    SIGNAL_DEVICE_NEW,
    TRILAT_STALE_AFTER,
)
from custom_components.bermuda.coordinator import BermudaDataUpdateCoordinator

from .const import MOCK_CONFIG

DEVICE_ADDRESS = "aa:bb:cc:dd:ee:01"
UPDATE_INTERVAL = 10.0
T0 = 1000.0
ROOMS = {
    "kitchen": {"floor_id": "ground", "points": [[0, 0], [5, 0], [5, 4], [0, 4]]},
    "pantry": {"floor_id": "ground", "points": [[5, 0], [7, 0], [7, 2], [5, 2]]},
    "bedroom": {"floor_id": "upstairs", "points": [[0, 0], [5, 0], [5, 4], [0, 4]]},
}


class Clock:
    """A settable stand-in for monotonic_time_coarse."""

    def __init__(self, now: float = T0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(entity_module, "monotonic_time_coarse", clock)
    return clock


def _fix(**fields):
    """Position attributes of a fresh, published fix in the kitchen, unless overridden."""
    values = {
        "position_x": 2.0,
        "position_y": 2.0,
        "position_accuracy": 1.5,
        "position_anchors": 4,
        "position_method": "centroid",
        "position_status": "ok",
        "position_floor_id": "ground",
        "position_stamp": T0,
        "position_area_id": None,
        "position_area_confidence": None,
    }
    values.update(fields)
    return values


def _device(**fields):
    return SimpleNamespace(name="Test Device", unique_id=DEVICE_ADDRESS, create_sensor=True, **_fix(**fields))


# --- options ---------------------------------------------------------------------------


def _make_areas(hass: HomeAssistant) -> None:
    """The HA areas ROOMS is drawn for (shapes of areas that do not exist are not used)."""
    areas = ar.async_get(hass)
    for name in ("Kitchen", "Pantry", "Bedroom"):
        if areas.async_get_area_by_name(name) is None:
            areas.async_create(name)


async def _setup(hass: HomeAssistant, options: dict) -> MockConfigEntry:
    _make_areas(hass)
    entry = MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG, options=options, entry_id="test", title=NAME)
    entry.add_to_hass(hass)
    await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    return entry


async def test_room_polygons_option_reaches_the_coordinator(hass: HomeAssistant):
    """The options whitelist must not silently drop the room shapes."""
    entry = await _setup(hass, {CONF_TRILAT_ENABLED: True, CONF_ROOM_POLYGONS: ROOMS})
    coordinator = entry.runtime_data.coordinator
    assert coordinator.options[CONF_ROOM_POLYGONS] == ROOMS
    assert {floor: [r.area_id for r in rooms] for floor, rooms in coordinator._rooms.items()} == {
        "ground": ["kitchen", "pantry"],
        "upstairs": ["bedroom"],
    }
    diagnostics = coordinator.trilat_diagnostics(redact=True)
    assert diagnostics["room_shapes_per_floor"] == {"ground": 2, "upstairs": 1}


async def test_room_polygons_default_empty(hass: HomeAssistant):
    entry = await _setup(hass, {})
    coordinator = entry.runtime_data.coordinator
    assert coordinator.options[CONF_ROOM_POLYGONS] == {}
    assert coordinator._rooms == {}
    assert "room_shapes_per_floor" not in coordinator.trilat_diagnostics()


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({CONF_TRILAT_ENABLED: True, CONF_ROOM_POLYGONS: ROOMS}, ["areas", "positions", "rooms"]),
        ({CONF_TRILAT_ENABLED: True}, ["areas", "positions"]),
        ({CONF_ROOM_POLYGONS: ROOMS}, ["areas"]),
    ],
)
async def test_update_cycle_places_rooms_only_with_trilateration_and_rooms(hass: HomeAssistant, options, expected):
    entry = await _setup(hass, options)
    coordinator = entry.runtime_data.coordinator
    coordinator._waitingfor_load_manufacturer_ids = False
    coordinator._scanner_init_pending = False
    calls = MagicMock()
    with (
        patch.object(coordinator, "_refresh_areas_by_min_distance", calls.areas),
        patch.object(coordinator, "_refresh_positions", calls.positions),
        patch.object(coordinator, "_refresh_position_areas", calls.rooms),
        patch.object(coordinator, "_refresh_trilat_anchors"),
    ):
        coordinator._async_update_data_internal()
    assert [name for name, _args, _kwargs in calls.mock_calls] == expected


# --- positioning glue ------------------------------------------------------------------


def _rooms():
    return positioning.build_rooms({CONF_ROOM_POLYGONS: ROOMS})


def test_update_position_area_places_a_published_fix():
    device = _device()
    state = positioning.RoomState()
    positioning.update_position_area(device, _rooms(), state, T0)
    assert device.position_area_id == "kitchen"
    assert 0.5 < device.position_area_confidence <= 1.0
    # A collinear fix is published too, and so placed.
    device = _device(position_status="collinear", position_x=6.0, position_y=1.0, position_accuracy=0.5)
    positioning.update_position_area(device, _rooms(), positioning.RoomState(), T0)
    assert device.position_area_id == "pantry"


def test_update_position_area_uses_only_the_fix_floor():
    device = _device(position_floor_id="upstairs")
    positioning.update_position_area(device, _rooms(), positioning.RoomState(), T0)
    assert device.position_area_id == "bedroom"
    device = _device(position_floor_id="basement")
    positioning.update_position_area(device, _rooms(), positioning.RoomState(), T0)
    assert device.position_area_id is None
    assert device.position_area_confidence == 1.0, "certainly in no drawn room"


@pytest.mark.parametrize(
    "fields",
    [
        {"position_status": "insufficient_anchors", "position_x": None, "position_y": None},
        {"position_status": "not_converged"},
        {"position_status": "stale"},
        {"position_stamp": T0 - TRILAT_STALE_AFTER - 1},
        {"position_stamp": None},
    ],
)
def test_update_position_area_clears_without_a_usable_fix(fields):
    device = _device()
    state = positioning.RoomState()
    rooms = _rooms()
    positioning.update_position_area(device, rooms, state, T0)
    assert device.position_area_id == "kitchen"
    for key, value in fields.items():
        setattr(device, key, value)
    positioning.update_position_area(device, rooms, state, T0)
    assert device.position_area_id is None
    assert device.position_area_confidence is None
    assert state.stamp is None
    assert state.tracker.started is False


def test_update_position_area_classifies_each_fix_once():
    """Cycles without a new solve must not advance the hysteresis."""
    device = _device()
    state = positioning.RoomState()
    rooms = _rooms()
    positioning.update_position_area(device, rooms, state, T0)
    # A fix on the pantry side of the wall, not by a clear margin: only a streak would switch.
    device.position_x, device.position_y, device.position_accuracy = 5.6, 1.0, 2.0
    device.position_stamp = T0 + 1
    for cycle in range(5):
        positioning.update_position_area(device, rooms, state, T0 + 1 + cycle * 0.1)
    assert device.position_area_id == "kitchen"
    assert state.tracker.streak == 1
    for stamp in (T0 + 2, T0 + 3):
        device.position_stamp = stamp
        positioning.update_position_area(device, rooms, state, stamp)
    assert device.position_area_id == "pantry"


def test_room_layout_marks_rooms_with_scanners():
    layout = positioning.room_layout(_rooms(), ["kitchen", None, "bedroom"])
    assert layout["kitchen"][2] is True
    assert layout["pantry"][2] is False
    assert layout["pantry"][0] == "ground"
    assert layout["pantry"][1] == ((5.0, 0.0), (7.0, 0.0), (7.0, 2.0), (5.0, 2.0))


# --- coordinator step ------------------------------------------------------------------


def _stand_in_coordinator(devices):
    # Every device's position is wanted (as if each had an enabled Position entity).
    return SimpleNamespace(
        devices=devices,
        _rooms=_rooms(),
        _room_state={},
        trilat_last_step_duration=None,
        _positions_wanted=frozenset(devices),
    )


def test_refresh_position_areas_places_tracked_devices_and_never_touches_area():
    tracked = _device()
    tracked.area_id = "lounge"
    untracked = _device(position_x=6.0, position_y=1.0)
    untracked.create_sensor = False
    coordinator = _stand_in_coordinator({DEVICE_ADDRESS: tracked, "other": untracked})
    BermudaDataUpdateCoordinator._refresh_position_areas(coordinator, T0)
    assert tracked.position_area_id == "kitchen"
    assert tracked.area_id == "lounge", "the Area is never changed"
    assert untracked.position_area_id is None
    assert set(coordinator._room_state) == {DEVICE_ADDRESS}


def test_refresh_position_areas_time_counts_towards_the_trilateration_step():
    coordinator = _stand_in_coordinator({DEVICE_ADDRESS: _device()})
    coordinator.trilat_last_step_duration = 0.01  # set by _refresh_positions this cycle
    with (
        patch("custom_components.bermuda.coordinator.time.perf_counter", side_effect=[0.0, 0.002]),
        patch("custom_components.bermuda.coordinator._LOGGER_SPAM_LESS") as spam_less,
    ):
        BermudaDataUpdateCoordinator._refresh_position_areas(coordinator, T0)
    assert coordinator.trilat_last_step_duration == pytest.approx(0.012)
    spam_less.warning.assert_not_called()
    # Together over the budget: warned once, by the rooms step.
    coordinator.trilat_last_step_duration = 0.03
    with (
        patch("custom_components.bermuda.coordinator.time.perf_counter", side_effect=[0.0, 0.04]),
        patch("custom_components.bermuda.coordinator._LOGGER_SPAM_LESS") as spam_less,
    ):
        BermudaDataUpdateCoordinator._refresh_position_areas(coordinator, T0 + 1)
    spam_less.warning.assert_called_once()
    assert spam_less.warning.call_args.args[0] == "trilat_rooms_step_slow"
    assert coordinator.trilat_last_step_duration == pytest.approx(0.07)
    # The positions step already warned on its own: no second warning.
    coordinator.trilat_last_step_duration = 0.2
    with (
        patch("custom_components.bermuda.coordinator.time.perf_counter", side_effect=[0.0, 0.01]),
        patch("custom_components.bermuda.coordinator._LOGGER_SPAM_LESS") as spam_less,
    ):
        BermudaDataUpdateCoordinator._refresh_position_areas(coordinator, T0 + 2)
    spam_less.warning.assert_not_called()


def test_build_rooms_skips_deleted_areas_and_follows_the_area_floor():
    options = {
        CONF_ROOM_POLYGONS: {
            "kitchen": {"floor_id": None, "points": [[0, 0], [5, 0], [5, 4], [0, 4]]},
            "pantry": {"floor_id": "upstairs", "points": [[5, 0], [7, 0], [7, 2], [5, 2]]},
            "gone": {"floor_id": "ground", "points": [[9, 0], [12, 0], [12, 2]]},
        }
    }
    # No area map (pure use): everything valid, as saved.
    assert {f: [r.area_id for r in rs] for f, rs in positioning.build_rooms(options).items()} == {
        None: ["kitchen"],
        "ground": ["gone"],
        "upstairs": ["pantry"],
    }
    areas = {"kitchen": "ground", "pantry": "ground"}
    assert {f: [r.area_id for r in rs] for f, rs in positioning.build_rooms(options, areas).items()} == {
        "ground": ["kitchen"],  # the area's floor
        "upstairs": ["pantry"],  # a floor saved on the shape overrides the area's
    }
    # The area moved upstairs: its shape follows.
    moved = positioning.build_rooms(options, {"kitchen": "upstairs", "pantry": "ground"})
    assert [r.area_id for r in moved["upstairs"]] == ["kitchen", "pantry"]
    assert positioning.has_rooms(options, {"kitchen": None})
    assert not positioning.has_rooms(options, {"lounge": "ground"}), "only shapes of deleted areas"


async def test_coordinator_uses_existing_areas_and_their_floors(hass: HomeAssistant):
    floors = fr.async_get(hass)
    ground = floors.async_create("Ground").floor_id
    areas = ar.async_get(hass)
    closet = areas.async_create("Walk-in Closet", floor_id=ground).id
    rooms = {
        closet: {"floor_id": None, "points": [[0, 0], [2, 0], [2, 2], [0, 2]]},
        "deleted_area": {"floor_id": ground, "points": [[5, 0], [7, 0], [7, 2], [5, 2]]},
    }
    entry = await _setup(hass, {CONF_TRILAT_ENABLED: True, CONF_ROOM_POLYGONS: rooms})
    coordinator = entry.runtime_data.coordinator
    assert {f: [r.area_id for r in rs] for f, rs in coordinator._rooms.items()} == {ground: [closet]}


def test_refresh_position_areas_forgets_untracked_and_pruned_devices():
    device = BermudaDevice(DEVICE_ADDRESS, MagicMock())
    device.create_sensor = True
    for key, value in _fix().items():
        setattr(device, key, value)
    coordinator = _stand_in_coordinator({DEVICE_ADDRESS: device})
    coordinator._room_state["gone"] = positioning.RoomState()
    BermudaDataUpdateCoordinator._refresh_position_areas(coordinator, T0)
    assert device.position_area_id == "kitchen"
    assert set(coordinator._room_state) == {DEVICE_ADDRESS}
    device.create_sensor = False
    BermudaDataUpdateCoordinator._refresh_position_areas(coordinator, T0 + 1)
    assert coordinator._room_state == {}
    assert device.position_area_id is None
    assert device.position_area_confidence is None


def test_refresh_position_areas_skips_and_forgets_devices_whose_position_is_not_wanted():
    device = BermudaDevice(DEVICE_ADDRESS, MagicMock())
    device.create_sensor = True
    for key, value in _fix().items():
        setattr(device, key, value)
    coordinator = _stand_in_coordinator({DEVICE_ADDRESS: device})
    coordinator._positions_wanted = frozenset()
    BermudaDataUpdateCoordinator._refresh_position_areas(coordinator, T0)
    assert device.position_area_id is None
    assert coordinator._room_state == {}

    coordinator._positions_wanted = frozenset({DEVICE_ADDRESS})
    BermudaDataUpdateCoordinator._refresh_position_areas(coordinator, T0)
    assert device.position_area_id == "kitchen"
    coordinator._positions_wanted = frozenset()  # its Position area sensor was disabled
    BermudaDataUpdateCoordinator._refresh_position_areas(coordinator, T0 + 1)
    assert coordinator._room_state == {}
    assert device.position_area_id is None


def test_clear_fix_clears_the_position_area():
    device = _device(position_area_id="kitchen", position_area_confidence=0.9)
    positioning.clear_fix(device)
    assert device.position_area_id is None
    assert device.position_area_confidence is None


def test_history_layout_records_rooms_with_scanner_flags():
    recorder = MagicMock()
    coordinator = SimpleNamespace(
        history_recorder=recorder,
        _trilat_anchors={},
        _rooms=_rooms(),
        get_scanners=[SimpleNamespace(area_id="kitchen"), SimpleNamespace(area_id=None)],
    )
    BermudaDataUpdateCoordinator._record_history_layout(coordinator)
    # No placed scanners: an empty layout is offered, so removing every scanner position is recorded.
    recorder.record_layout.assert_called_once_with({})
    rooms = recorder.record_rooms.call_args.args[0]
    assert {area: value[2] for area, value in rooms.items()} == {"kitchen": True, "pantry": False, "bedroom": False}
    # Without shapes an empty set is offered, so deleting every shape is recorded too.
    coordinator._rooms = {}
    recorder.reset_mock()
    BermudaDataUpdateCoordinator._record_history_layout(coordinator)
    recorder.record_rooms.assert_called_once_with({})


# --- the entity ------------------------------------------------------------------------


def _coordinator(hass, devices, options=None):
    return SimpleNamespace(
        hass=hass,
        devices=devices,
        have_floors=False,
        options=dict(options or {}),
        scanner_list=set(),
        get_scanners=[],
        sensor_created=lambda address: None,
        async_add_position_consumer=lambda address: lambda: None,  # no solving here
    )


def _entry(coordinator):
    return SimpleNamespace(
        entry_id="test_entry",
        runtime_data=SimpleNamespace(coordinator=coordinator),
        options={CONF_UPDATE_INTERVAL: UPDATE_INTERVAL},
        async_on_unload=lambda cb: None,
    )


def _entity(hass, device) -> sensor.BermudaSensorPositionArea:
    coordinator = _coordinator(hass, {DEVICE_ADDRESS: device})
    entity = sensor.BermudaSensorPositionArea(coordinator, _entry(coordinator), DEVICE_ADDRESS)
    entity.writes = 0

    def write_ha_state():
        entity.writes += 1

    entity.async_write_ha_state = write_ha_state
    return entity


def _published(entity):
    entity._handle_coordinator_update()
    return entity.native_value, entity.extra_state_attributes


async def _setup_and_fire(hass, options):
    _make_areas(hass)
    coordinator = _coordinator(hass, {DEVICE_ADDRESS: _device()}, options)
    added: list = []

    def capture(entities, update_before_add=False):
        added.extend(entities)

    await sensor.async_setup_entry(hass, _entry(coordinator), capture)
    async_dispatcher_send(hass, SIGNAL_DEVICE_NEW, DEVICE_ADDRESS)
    await hass.async_block_till_done()
    return [e for e in added if isinstance(e, sensor.BermudaSensorPositionArea)]


async def test_entity_only_with_trilateration_and_rooms_and_disabled_by_default(hass: HomeAssistant):
    assert await _setup_and_fire(hass, {}) == []
    assert await _setup_and_fire(hass, {CONF_TRILAT_ENABLED: True}) == []
    assert await _setup_and_fire(hass, {CONF_ROOM_POLYGONS: ROOMS}) == []
    invalid = {"kitchen": {"floor_id": "ground", "points": [[0, 0], [1, 1]]}}
    assert await _setup_and_fire(hass, {CONF_TRILAT_ENABLED: True, CONF_ROOM_POLYGONS: invalid}) == []

    entities = await _setup_and_fire(hass, {CONF_TRILAT_ENABLED: True, CONF_ROOM_POLYGONS: ROOMS})
    assert len(entities) == 1
    entity = entities[0]
    assert entity.unique_id == f"{DEVICE_ADDRESS}_position_area"
    assert entity.entity_registry_enabled_default is False
    assert entity.translation_key == "position_area"
    assert entity.state_class is None


async def test_no_entity_when_every_shape_belongs_to_a_deleted_area(hass: HomeAssistant):
    orphans = {"deleted_area": {"floor_id": "ground", "points": [[0, 0], [5, 0], [5, 4], [0, 4]]}}
    assert await _setup_and_fire(hass, {CONF_TRILAT_ENABLED: True, CONF_ROOM_POLYGONS: orphans}) == []


async def test_state_is_the_area_name_with_attributes(hass: HomeAssistant, clock):
    ar.async_get(hass).async_create("Kitchen")
    device = _device(position_area_id="kitchen", position_area_confidence=0.8765)
    state, attrs = _published(_entity(hass, device))
    assert state == "Kitchen"
    assert attrs == {"area_id": "kitchen", "floor_id": "ground", "confidence": 0.88}
    # An area that was deleted since: its id is shown.
    device = _device(position_area_id="gone", position_area_confidence=0.5)
    assert _published(_entity(hass, device))[0] == "gone"


@pytest.mark.parametrize(
    "fields",
    [
        {"position_area_id": None, "position_area_confidence": 0.9},
        {"position_status": "stale"},
        {"position_status": "insufficient_anchors"},
        {"position_stamp": T0 - TRILAT_STALE_AFTER - 1},
        {"position_stamp": None},
    ],
)
async def test_no_state_without_a_current_fix_or_outside_every_room(hass: HomeAssistant, clock, fields):
    device = _device(position_area_id="kitchen", position_area_confidence=0.9)
    for key, value in fields.items():
        setattr(device, key, value)
    state, attrs = _published(_entity(hass, device))
    assert state is None
    assert attrs == {"area_id": None, "floor_id": None, "confidence": None}


async def test_fix_goes_stale_in_the_entity_by_itself(hass: HomeAssistant, clock):
    device = _device(position_area_id="kitchen", position_area_confidence=0.9)
    entity = _entity(hass, device)
    assert _published(entity)[1]["area_id"] == "kitchen"
    clock.now = T0 + TRILAT_STALE_AFTER + 1
    assert _published(entity)[0] is None


async def test_room_changes_publish_at_once_confidence_per_interval(hass: HomeAssistant, clock):
    device = _device(position_area_id="kitchen", position_area_confidence=0.9)
    entity = _entity(hass, device)
    assert _published(entity)[1]["confidence"] == 0.9
    clock.now = T0 + 1
    device.position_stamp = clock.now
    device.position_area_confidence = 0.7
    assert _published(entity)[1]["confidence"] == 0.9, "held until the update interval"
    device.position_area_id = "pantry"
    assert _published(entity)[1] == {"area_id": "pantry", "floor_id": "ground", "confidence": 0.7}
    clock.now = T0 + 2
    device.position_stamp = clock.now
    device.position_area_confidence = 0.5
    assert _published(entity)[1]["confidence"] == 0.7
    clock.now = T0 + 1 + UPDATE_INTERVAL
    device.position_stamp = clock.now
    assert _published(entity)[1]["confidence"] == 0.5
    # First access before any update computes the view.
    fresh = _entity(hass, _device(position_area_id="kitchen", position_area_confidence=0.9))
    assert fresh.extra_state_attributes["area_id"] == "kitchen"


async def test_turning_rooms_or_trilateration_off_removes_the_entities(hass: HomeAssistant):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=MOCK_CONFIG,
        options={CONF_TRILAT_ENABLED: True, CONF_ROOM_POLYGONS: ROOMS},
        entry_id="test",
        title=NAME,
    )
    entry.add_to_hass(hass)
    _make_areas(hass)
    registry = er.async_get(hass)

    def create(suffix):
        return registry.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{DEVICE_ADDRESS}{suffix}",
            config_entry=entry,
            disabled_by=er.RegistryEntryDisabler.INTEGRATION,
        )

    area = create("_position_area")
    position = create("_position")
    other = create("_range")

    await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    assert entry.state == ConfigEntryState.LOADED
    assert registry.async_get(area.entity_id) is not None  # kept while enabled

    # Rooms deleted, trilateration still on: only the Position area entity goes.
    hass.config_entries.async_update_entry(entry, options={CONF_TRILAT_ENABLED: True, CONF_ROOM_POLYGONS: {}})
    await hass.async_block_till_done()
    assert registry.async_get(area.entity_id) is None
    assert registry.async_get(position.entity_id) is not None

    # Rooms back but trilateration off: both go, other entities stay.
    area = create("_position_area")
    hass.config_entries.async_update_entry(entry, options={CONF_TRILAT_ENABLED: False, CONF_ROOM_POLYGONS: ROOMS})
    await hass.async_block_till_done()
    assert registry.async_get(area.entity_id) is None
    assert registry.async_get(position.entity_id) is None
    assert registry.async_get(other.entity_id) is not None


async def test_coordinator_updates_reach_the_state_machine(hass: HomeAssistant, clock):
    ar.async_get(hass).async_create("Kitchen")
    device = _device(is_scanner=False, position_area_id="kitchen", position_area_confidence=0.9)
    device.address = DEVICE_ADDRESS
    device.address_type = None
    coordinator = _coordinator(hass, {DEVICE_ADDRESS: device})
    coordinator.last_update_success = True
    coordinator.async_add_listener = lambda update_callback, context=None: lambda: None
    entity = sensor.BermudaSensorPositionArea(coordinator, _entry(coordinator), DEVICE_ADDRESS)
    er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, f"{DEVICE_ADDRESS}_position_area", suggested_object_id="test_device_position_area"
    )
    platform = MockEntityPlatform(hass, domain="sensor", platform_name=DOMAIN)
    await platform.async_add_entities([entity])
    await hass.async_block_till_done()
    state = hass.states.get(entity.entity_id)
    assert state.state == "Kitchen"
    assert state.attributes["confidence"] == 0.9
    device.position_area_id = None
    entity._handle_coordinator_update()
    await hass.async_block_till_done()
    assert hass.states.get(entity.entity_id).state == "unknown"


async def test_floor_only_change_publishes_at_once(hass: HomeAssistant, clock):
    """Same room, other floor (the area was moved to another floor): shown at once, not after the interval."""
    device = _device(position_area_id="kitchen", position_area_confidence=0.9)
    entity = _entity(hass, device)
    assert _published(entity)[1]["floor_id"] == "ground"
    clock.now = T0 + 1
    device.position_stamp = clock.now
    device.position_floor_id = "upstairs"
    assert _published(entity)[1] == {"area_id": "kitchen", "floor_id": "upstairs", "confidence": 0.9}
