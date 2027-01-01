"""Tests for the (experimental) Position sensor and its rate limiting.

The entity is built against SimpleNamespace stand-ins for the coordinator and
device (as in tests/test_sensor.py), with the clock the entity reads patched
so the tests are deterministic. The disable path is exercised with a real
config entry, setup and reload.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockEntityPlatform

from custom_components.bermuda import sensor
from custom_components.bermuda import entity as entity_module
from custom_components.bermuda.const import (
    CONF_TRILAT_ENABLED,
    CONF_UPDATE_INTERVAL,
    DOMAIN,
    SIGNAL_DEVICE_NEW,
    TRILAT_STALE_AFTER,
)

from .const import MOCK_CONFIG

DEVICE_ADDRESS = "aa:bb:cc:dd:ee:01"
UPDATE_INTERVAL = 10.0
T0 = 1000.0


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


def _device(**position):
    """A device stand-in with a fresh, good fix unless overridden."""
    fields = {
        "position_x": 1.0,
        "position_y": 1.0,
        "position_accuracy": 1.0,
        "position_anchors": 4,
        "position_method": "centroid",
        "position_status": "ok",
        "position_floor_id": None,
        "position_stamp": T0,
    }
    fields.update(position)
    return SimpleNamespace(name="Test Device", unique_id=DEVICE_ADDRESS, **fields)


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


def _entity(hass, device) -> sensor.BermudaSensorPosition:
    coordinator = _coordinator(hass, {DEVICE_ADDRESS: device})
    entity = sensor.BermudaSensorPosition(coordinator, _entry(coordinator), DEVICE_ADDRESS)
    # Not added to hass: count the state writes a coordinator update asks for instead.
    entity.writes = 0

    def write_ha_state():
        entity.writes += 1

    entity.async_write_ha_state = write_ha_state
    return entity


def _published(entity):
    """Run one coordinator update (the production path) and return (state, attributes)."""
    writes = entity.writes
    entity._handle_coordinator_update()
    assert entity.writes == writes + 1
    return entity.native_value, entity.extra_state_attributes


async def _setup_and_fire(hass, options):
    coordinator = _coordinator(hass, {DEVICE_ADDRESS: _device()}, options)
    added: list = []

    def capture(entities, update_before_add=False):
        added.extend(entities)

    await sensor.async_setup_entry(hass, _entry(coordinator), capture)
    async_dispatcher_send(hass, SIGNAL_DEVICE_NEW, DEVICE_ADDRESS)
    await hass.async_block_till_done()
    return [e for e in added if isinstance(e, sensor.BermudaSensorPosition)]


async def test_position_entity_only_when_enabled_and_disabled_by_default(hass: HomeAssistant):
    assert await _setup_and_fire(hass, {}) == []
    assert await _setup_and_fire(hass, {CONF_TRILAT_ENABLED: False}) == []

    positions = await _setup_and_fire(hass, {CONF_TRILAT_ENABLED: True})
    assert len(positions) == 1
    entity = positions[0]
    assert entity.unique_id == f"{DEVICE_ADDRESS}_position"
    assert entity.entity_registry_enabled_default is False
    assert entity.translation_key == "position"
    assert entity.device_class == "distance"
    assert entity.native_unit_of_measurement == "m"
    assert entity.state_class is None


async def test_insufficient_anchors_has_no_state(hass: HomeAssistant, clock):
    device = _device(
        position_x=None,
        position_y=None,
        position_accuracy=None,
        position_anchors=2,
        position_method="none",
        position_status="insufficient_anchors",
    )
    state, attrs = _published(_entity(hass, device))
    assert state is None
    assert attrs["x"] is None
    assert attrs["y"] is None
    assert attrs["status"] == "insufficient_anchors"
    assert attrs["anchors"] == 2


async def test_not_converged_has_no_state_even_with_coordinates(hass: HomeAssistant, clock):
    """Only ok and collinear publish a fix; other statuses hide the coordinates too."""
    state, attrs = _published(_entity(hass, _device(position_status="not_converged")))
    assert state is None
    assert attrs["x"] is None
    assert attrs["status"] == "not_converged"


async def test_collinear_publishes_with_its_accuracy(hass: HomeAssistant, clock):
    device = _device(position_status="collinear", position_accuracy=3.7, position_x=2.0, position_y=0.0)
    state, attrs = _published(_entity(hass, device))
    assert state == 3.5
    assert attrs["x"] == 2.0
    assert attrs["y"] == 0.0
    assert attrs["status"] == "collinear"


async def test_fix_older_than_30s_is_stale(hass: HomeAssistant, clock):
    device = _device()
    entity = _entity(hass, device)
    assert _published(entity)[0] == 1.0

    clock.now = T0 + TRILAT_STALE_AFTER - 1
    assert _published(entity)[0] == 1.0

    # The coordinator has not marked it stale (its status is still "ok"): the entity does.
    clock.now = T0 + TRILAT_STALE_AFTER + 1
    state, attrs = _published(entity)
    assert state is None
    assert attrs["status"] == "stale"
    assert attrs["x"] is None
    assert attrs["y"] is None


async def test_deadband_suppresses_small_move_and_publishes_large_move(hass: HomeAssistant, clock):
    device = _device(position_x=1.0, position_y=1.0, position_accuracy=1.0)
    entity = _entity(hass, device)
    assert _published(entity)[1]["x"] == 1.0

    clock.now = T0 + 1
    device.position_stamp = clock.now
    device.position_x = 1.2  # 0.2 m: inside max(TRILAT_DEADBAND_M, accuracy / 2) = 0.5 m
    assert _published(entity)[1]["x"] == 1.0

    clock.now = T0 + 2
    device.position_stamp = clock.now
    device.position_x = 2.0  # 1 m from the published fix
    assert _published(entity)[1]["x"] == 2.0


async def test_deadband_grows_with_accuracy(hass: HomeAssistant, clock):
    device = _device(position_accuracy=4.0)
    entity = _entity(hass, device)
    _published(entity)

    clock.now = T0 + 1
    device.position_stamp = clock.now
    device.position_x = 2.5  # 1.5 m, inside accuracy / 2 = 2 m
    assert _published(entity)[1]["x"] == 1.0

    device.position_x = 3.5  # 2.5 m
    assert _published(entity)[1]["x"] == 3.5


async def test_small_change_publishes_once_interval_elapsed(hass: HomeAssistant, clock):
    device = _device()
    entity = _entity(hass, device)
    _published(entity)

    clock.now = T0 + 1
    device.position_stamp = clock.now
    device.position_x = 1.2
    device.position_accuracy = 2.0
    state, attrs = _published(entity)  # 0.2 m is inside the 1 m deadband, and the interval has not elapsed
    assert state == 1.0
    assert attrs["x"] == 1.0

    clock.now = T0 + UPDATE_INTERVAL + 1
    device.position_stamp = clock.now
    state, attrs = _published(entity)
    assert state == 2.0
    assert attrs["x"] == 1.2


async def test_status_change_publishes_immediately(hass: HomeAssistant, clock):
    device = _device()
    entity = _entity(hass, device)
    assert _published(entity)[0] == 1.0

    clock.now = T0 + 1
    device.position_stamp = clock.now
    device.position_status = "insufficient_anchors"
    device.position_x = device.position_y = device.position_accuracy = None
    state, attrs = _published(entity)
    assert state is None
    assert attrs["status"] == "insufficient_anchors"

    clock.now = T0 + 2
    device.position_stamp = clock.now
    device.position_status = "ok"
    device.position_x = device.position_y = device.position_accuracy = 1.1
    assert _published(entity)[0] == 1.0
    assert entity.extra_state_attributes["x"] == 1.1


async def test_floor_change_publishes_immediately(hass: HomeAssistant, clock):
    device = _device(position_floor_id="ground")
    entity = _entity(hass, device)
    _published(entity)

    clock.now = T0 + 1
    device.position_stamp = clock.now
    device.position_floor_id = "upstairs"
    device.position_x = 1.1  # a small move, published because the floor changed
    attrs = _published(entity)[1]
    assert attrs["floor_id"] == "upstairs"
    assert attrs["x"] == 1.1


async def test_attributes_rounded_and_floor_named(hass: HomeAssistant, clock):
    floor = fr.async_get(hass).async_create("First Floor")
    device = _device(
        position_x=1.234,
        position_y=5.678,
        position_accuracy=2.26,
        position_anchors=5,
        position_method="lsq",
        position_floor_id=floor.floor_id,
    )
    state, attrs = _published(_entity(hass, device))
    assert state == 2.5
    assert attrs == {
        "x": 1.2,
        "y": 5.7,
        "floor_id": floor.floor_id,
        "floor_name": "First Floor",
        "anchors": 5,
        "method": "lsq",
        "status": "ok",
    }


async def test_unknown_floor_has_no_name(hass: HomeAssistant, clock):
    attrs = _published(_entity(hass, _device(position_floor_id="gone")))[1]
    assert attrs["floor_id"] == "gone"
    assert attrs["floor_name"] is None


async def test_never_solved_device_has_no_state(hass: HomeAssistant, clock):
    device = _device(
        position_x=None,
        position_y=None,
        position_accuracy=None,
        position_anchors=None,
        position_method=None,
        position_status=None,
        position_stamp=None,
    )
    entity = _entity(hass, device)
    # First access, before any coordinator update, computes the view.
    assert entity.native_value is None
    assert entity.extra_state_attributes["status"] is None


async def test_coordinates_and_anchors_are_never_recorded(hass: HomeAssistant):
    assert {"x", "y", "anchors"} <= sensor.BermudaSensorPosition._unrecorded_attributes
    entity = _entity(hass, _device())
    # The union HA hands to the recorder when the entity is added.
    assert {"x", "y", "anchors"} <= entity._Entity__combined_unrecorded_attributes


async def test_cached_ratelimit_state_untouched(hass: HomeAssistant, clock):
    device = _device()
    entity = _entity(hass, device)
    before = (entity.bermuda_last_state, entity.bermuda_last_stamp, entity.bermuda_update_interval)
    for step in range(5):
        clock.now = T0 + step * UPDATE_INTERVAL
        device.position_stamp = clock.now
        device.position_x = 1.0 + step
        _published(entity)
    assert (entity.bermuda_last_state, entity.bermuda_last_stamp, entity.bermuda_update_interval) == before
    assert entity.bermuda_update_interval == UPDATE_INTERVAL


async def test_disabling_trilat_and_reloading_removes_position_entities(hass: HomeAssistant):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=MOCK_CONFIG,
        options={CONF_TRILAT_ENABLED: True},
        entry_id="test",
        title="Bermuda",
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    position = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DEVICE_ADDRESS}_position",
        config_entry=entry,
        disabled_by=er.RegistryEntryDisabler.INTEGRATION,
    )
    other = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DEVICE_ADDRESS}_range",
        config_entry=entry,
        disabled_by=er.RegistryEntryDisabler.INTEGRATION,
    )

    await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    assert entry.state == ConfigEntryState.LOADED
    assert registry.async_get(position.entity_id) is not None  # kept while enabled

    hass.config_entries.async_update_entry(entry, options={CONF_TRILAT_ENABLED: False})
    await hass.async_block_till_done()
    assert entry.state == ConfigEntryState.LOADED
    assert registry.async_get(position.entity_id) is None
    assert registry.async_get(other.entity_id) is not None  # other entities are left alone


async def test_coordinator_updates_reach_the_state_machine(hass: HomeAssistant, clock):
    """Drive a real added entity through coordinator updates and read what HA publishes."""
    device = _device(is_scanner=False, address=DEVICE_ADDRESS, address_type=None)
    coordinator = _coordinator(hass, {DEVICE_ADDRESS: device})
    coordinator.last_update_success = True
    coordinator.async_add_listener = lambda update_callback, context=None: lambda: None
    entity = sensor.BermudaSensorPosition(coordinator, _entry(coordinator), DEVICE_ADDRESS)
    # Pre-create an enabled registry entry, as if the user had enabled the (disabled-by-default) entity.
    er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, f"{DEVICE_ADDRESS}_position", suggested_object_id="test_device_position"
    )
    platform = MockEntityPlatform(hass, domain="sensor", platform_name=DOMAIN)
    await platform.async_add_entities([entity])
    await hass.async_block_till_done()

    def published():
        state = hass.states.get(entity.entity_id)
        assert state is not None
        return state

    state = published()
    assert state.state == "1.0"
    assert state.attributes["x"] == 1.0
    assert state.attributes["status"] == "ok"

    # A 0.2 m move is inside the deadband: the published state does not change.
    clock.now = T0 + 1
    device.position_stamp = clock.now
    device.position_x = 1.2
    entity._handle_coordinator_update()
    await hass.async_block_till_done()
    assert published().attributes["x"] == 1.0

    # A 1 m move is published on the next coordinator update.
    clock.now = T0 + 2
    device.position_stamp = clock.now
    device.position_x = 2.0
    entity._handle_coordinator_update()
    await hass.async_block_till_done()
    assert published().attributes["x"] == 2.0

    # No new fix for longer than TRILAT_STALE_AFTER: the entity goes stale by itself.
    clock.now = T0 + 2 + TRILAT_STALE_AFTER + 1
    entity._handle_coordinator_update()
    await hass.async_block_till_done()
    state = published()
    assert state.state == "unknown"
    assert state.attributes["status"] == "stale"
    assert state.attributes["x"] is None
