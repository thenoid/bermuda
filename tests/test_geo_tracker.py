"""Tests for the opt-in map tracker (BermudaGeoTracker), its options step and the untouched BermudaDeviceTracker.

The entity is built against SimpleNamespace stand-ins for the coordinator and
device, as in tests/test_position_sensor.py, with the clock the shared rate
limit reads patched so the tests are deterministic.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from homeassistant.components.device_tracker import BaseScannerEntity, TrackerEntity
from homeassistant.components.device_tracker.const import SourceType
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockEntityPlatform

from custom_components.bermuda import device_tracker, geo, history_wiring, sensor
from custom_components.bermuda import entity as entity_module
from custom_components.bermuda.config_flow import BermudaOptionsFlowHandler
from custom_components.bermuda.const import (
    CONF_GEO_ENABLED,
    CONF_GEO_LATITUDE,
    CONF_ROOM_POLYGONS,
    CONF_GEO_LONGITUDE,
    CONF_GEO_ROTATION,
    CONF_GEO_Y_DOWN,
    CONF_SCANNER_POSITIONS,
    CONF_TRILAT_ENABLED,
    CONF_UPDATE_INTERVAL,
    DOMAIN,
    NAME,
    RETIRED_OPTION_KEYS,
    SIGNAL_DEVICE_NEW,
    TRILAT_STALE_AFTER,
)
from custom_components.bermuda.coordinator import BermudaDataUpdateCoordinator
from custom_components.bermuda.diagnostics import async_get_config_entry_diagnostics

from .const import MOCK_CONFIG

DEVICE_ADDRESS = "aa:bb:cc:dd:ee:01"
UPDATE_INTERVAL = 10.0
T0 = 1000.0
HOME_LAT = 45.0
HOME_LON = 7.0
ON = {CONF_TRILAT_ENABLED: True, CONF_GEO_ENABLED: True}


class Clock:
    """A settable stand-in for monotonic_time_coarse."""

    def __init__(self, now: float = T0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> Clock:
    clock = Clock()
    # The rate limit shared with the Position sensors lives in entity.py.
    monkeypatch.setattr(entity_module, "monotonic_time_coarse", clock)
    return clock


@pytest.fixture
async def home(hass: HomeAssistant):
    """Put HA's home at a known place."""
    await hass.config.async_update(latitude=HOME_LAT, longitude=HOME_LON)


def _device(**position):
    """A device stand-in with a fresh, good fix unless overridden."""
    fields = {
        "position_x": 0.0,
        "position_y": 0.0,
        "position_accuracy": 1.0,
        "position_anchors": 4,
        "position_method": "centroid",
        "position_status": "ok",
        "position_floor_id": None,
        "position_stamp": T0,
        "zone": "home",
        "area_advert": None,
        "area_name": "Kitchen",
    }
    fields.update(position)
    return SimpleNamespace(name="Test Device", unique_id=DEVICE_ADDRESS, **fields)


def _coordinator(hass, devices, options=None):
    return SimpleNamespace(
        hass=hass,
        devices=devices,
        have_floors=False,
        options=dict(options or {}),
        device_tracker_created=lambda address: None,
        async_add_position_consumer=lambda address: lambda: None,  # no solving here
    )


def _entry(coordinator):
    return SimpleNamespace(
        entry_id="test_entry",
        runtime_data=SimpleNamespace(coordinator=coordinator),
        options={CONF_UPDATE_INTERVAL: UPDATE_INTERVAL},
        async_on_unload=lambda cb: None,
    )


def _entity(hass, device, options=None) -> device_tracker.BermudaGeoTracker:
    coordinator = _coordinator(hass, {DEVICE_ADDRESS: device}, ON | (options or {}))
    entity = device_tracker.BermudaGeoTracker(coordinator, _entry(coordinator), DEVICE_ADDRESS)
    entity.hass = hass
    entity.writes = 0

    def write_ha_state():
        entity.writes += 1

    entity.async_write_ha_state = write_ha_state
    return entity


def _published(entity):
    """Run one coordinator update (the production path) and return (latitude, longitude, accuracy)."""
    entity._handle_coordinator_update()
    return entity.latitude, entity.longitude, entity.location_accuracy


async def _setup_and_fire(hass, options):
    coordinator = _coordinator(hass, {DEVICE_ADDRESS: _device()}, options)
    added: list = []

    def capture(entities, update_before_add=False):
        added.extend(entities)

    await device_tracker.async_setup_entry(hass, _entry(coordinator), capture)
    async_dispatcher_send(hass, SIGNAL_DEVICE_NEW, DEVICE_ADDRESS)
    await hass.async_block_till_done()
    return added


# --- gating and entity shape -------------------------------------------------


@pytest.mark.parametrize(
    "options",
    [{}, {CONF_TRILAT_ENABLED: True}, {CONF_GEO_ENABLED: True}, {CONF_TRILAT_ENABLED: False, CONF_GEO_ENABLED: True}],
)
async def test_no_map_tracker_unless_trilat_and_geo_are_both_on(hass: HomeAssistant, options):
    added = await _setup_and_fire(hass, options)
    assert [type(e) for e in added] == [device_tracker.BermudaDeviceTracker]


async def test_map_tracker_created_when_both_on_and_disabled_by_default(hass: HomeAssistant):
    added = await _setup_and_fire(hass, ON)
    assert [type(e) for e in added] == [device_tracker.BermudaDeviceTracker, device_tracker.BermudaGeoTracker]
    entity = added[1]
    assert entity.unique_id == f"{DEVICE_ADDRESS}_geo"
    assert entity.entity_registry_enabled_default is False
    assert entity.translation_key == "geo"
    assert entity.source_type == SourceType.GPS
    assert entity.force_update is False
    assert isinstance(entity, TrackerEntity)


async def test_existing_tracker_is_unchanged(hass: HomeAssistant):
    """The always-on tracker stays a coordinate-free BaseScannerEntity (#761 / d2b8f37)."""
    cls = device_tracker.BermudaDeviceTracker
    assert issubclass(cls, BaseScannerEntity)
    assert not issubclass(cls, TrackerEntity)
    assert cls._attr_source_type == SourceType.BLUETOOTH_LE
    for name in ("latitude", "longitude", "location_accuracy"):
        assert not hasattr(cls, name)

    added = await _setup_and_fire(hass, ON)
    tracker = added[0]
    tracker.hass = hass
    assert tracker.unique_id == DEVICE_ADDRESS
    assert tracker._attr_name == "Bermuda Tracker"
    assert tracker.is_connected is True
    assert tracker.extra_state_attributes == {"scanner": None, "area": "Kitchen"}
    assert "latitude" not in tracker.state_attributes
    assert "gps_accuracy" not in tracker.state_attributes


async def _setup_coordinator(hass: HomeAssistant, options: dict) -> BermudaDataUpdateCoordinator:
    entry = MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG, options=options, entry_id="test", title=NAME)
    entry.add_to_hass(hass)
    await async_setup_component(hass, DOMAIN, {})
    return entry.runtime_data.coordinator


async def test_geo_options_reach_coordinator_options(hass: HomeAssistant):
    """The options whitelist must not silently drop the map output keys."""
    options = ON | {
        CONF_GEO_LATITUDE: -33.9,
        CONF_GEO_LONGITUDE: 151.2,
        CONF_GEO_ROTATION: 30.0,
        CONF_GEO_Y_DOWN: False,
    }
    coordinator = await _setup_coordinator(hass, options)
    for key, value in options.items():
        assert coordinator.options[key] == value, key


async def test_saved_geo_scale_loads_and_is_dropped_on_the_next_save(hass: HomeAssistant):
    """geo_scale is retired: options saved by an earlier build still load, and the next save drops it."""
    coordinator = await _setup_coordinator(hass, ON | {"geo_scale": 0.5, CONF_GEO_ROTATION: 30.0})
    assert "geo_scale" not in coordinator.options
    assert coordinator.options[CONF_GEO_ROTATION] == 30.0
    flow = await _flow(hass, ON | {"geo_scale": 0.5})
    assert "geo_scale" not in flow.options
    result = await flow.async_step_map_output(_form())
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert "geo_scale" not in result["data"]
    assert result["data"][CONF_TRILAT_ENABLED] is True
    assert "geo_scale" in RETIRED_OPTION_KEYS


async def test_geo_options_default_off(hass: HomeAssistant):
    defaults = await _setup_coordinator(hass, {})
    assert defaults.options[CONF_GEO_ENABLED] is False
    assert defaults.options[CONF_GEO_LATITUDE] is None
    assert defaults.options[CONF_GEO_LONGITUDE] is None
    assert defaults.options[CONF_GEO_ROTATION] == 0.0
    assert defaults.options[CONF_GEO_Y_DOWN] is True
    assert "geo_scale" not in defaults.options


async def test_anchor_defaults_to_ha_home(hass: HomeAssistant, home):
    frame = device_tracker.geo_frame(hass, {})
    assert frame == geo.GeoFrame(HOME_LAT, HOME_LON)
    saved = device_tracker.geo_frame(hass, {CONF_GEO_LATITUDE: 1.5, CONF_GEO_LONGITUDE: 2.5})
    assert (saved.latitude, saved.longitude) == (1.5, 2.5)
    # Follows HA's home location when no anchor is saved.
    await hass.config.async_update(latitude=10.0, longitude=20.0)
    assert device_tracker.geo_frame(hass, {}).latitude == 10.0


async def test_diagnostics_and_redacted_dump_never_show_the_anchor(hass: HomeAssistant):
    """The anchor is the home's GPS position: redacted output must not carry it (nor the scanner layout)."""
    lat, lon = -33.8567844, 151.2152967
    scanner_x = 12.345
    options = ON | {
        CONF_GEO_LATITUDE: lat,
        CONF_GEO_LONGITUDE: lon,
        CONF_SCANNER_POSITIONS: {"aa:bb:cc:dd:ee:ff": {"x": scanner_x, "y": 6.789}},
        CONF_ROOM_POLYGONS: {"kitchen": {"floor_id": "ground", "points": [[0, 0], [4.321, 0], [4.321, 3.5]]}},
    }
    coordinator = await _setup_coordinator(hass, options)
    coordinator._get_or_create_device("11:22:33:44:55:66").create_sensor = True
    secrets = (str(lat), str(lon), str(scanner_x), "4.321")

    diagnostics = await async_get_config_entry_diagnostics(hass, hass.config_entries.async_get_entry("test"))
    text = json.dumps(diagnostics, default=str)
    assert diagnostics["devices"]  # the device dump (with its options) is there
    assert not [secret for secret in secrets if secret in text]
    assert diagnostics["trilateration"]["geo_enabled"] is True
    assert diagnostics["trilateration"]["geo_anchor_saved"] is True

    def dump(redact):
        return coordinator.service_dump_devices(ServiceCall(hass, DOMAIN, "dump_devices", {"redact": redact}))

    redacted = await dump(True)
    redacted_options = next(iter(redacted.values()))["options"]
    assert redacted_options[CONF_GEO_LATITUDE] == history_wiring.MASKED
    assert redacted_options[CONF_SCANNER_POSITIONS] == history_wiring.MASKED
    assert redacted_options[CONF_ROOM_POLYGONS] == history_wiring.MASKED
    assert redacted_options[CONF_GEO_ENABLED] is True  # the rest of the options stay
    assert not [secret for secret in secrets if secret in json.dumps(redacted, default=str)]
    # The shared options themselves are untouched, and an unredacted (admin) dump still has them.
    assert coordinator.options[CONF_GEO_LATITUDE] == lat
    assert next(iter((await dump(False)).values()))["options"][CONF_GEO_LATITUDE] == lat


async def test_no_saved_anchor_is_reported_as_unsaved(hass: HomeAssistant):
    coordinator = await _setup_coordinator(hass, {})
    data = coordinator.trilat_diagnostics(redact=True)
    assert data["geo_enabled"] is False
    assert data["geo_anchor_saved"] is False


# --- latitude/longitude, accuracy, stale, deadband ----------------------------


async def test_fix_becomes_latitude_longitude_and_accuracy(hass: HomeAssistant, home, clock):
    # y down (the default) with north up: -y is north, +x is east.
    device = _device(position_x=10.0, position_y=-20.0, position_accuracy=2.34)
    lat, lon, accuracy = _published(_entity(hass, device))
    expected = geo.local_to_geo(geo.GeoFrame(HOME_LAT, HOME_LON), 10.0, -20.0)
    assert (lat, lon) == expected
    assert lat > HOME_LAT
    assert lon > HOME_LON
    assert accuracy == 2.3


async def test_frame_options_apply(hass: HomeAssistant, home, clock):
    options = {CONF_GEO_LATITUDE: 50.0, CONF_GEO_LONGITUDE: 8.0, CONF_GEO_ROTATION: 90, CONF_GEO_Y_DOWN: False}
    lat, lon, _ = _published(_entity(hass, _device(position_x=0.0, position_y=10.0), options))
    # Up faces east, so +y is 10 m east of the anchor.
    assert lat == pytest.approx(50.0, abs=1e-7)
    assert lon == pytest.approx(8.0 + 10 / geo.metres_per_degree(50.0)[1], abs=1e-7)


@pytest.mark.parametrize("status", ["insufficient_anchors", "not_converged", None])
async def test_no_usable_fix_has_no_coordinates(hass: HomeAssistant, home, clock, status):
    lat, lon, accuracy = _published(_entity(hass, _device(position_status=status)))
    assert (lat, lon, accuracy) == (None, None, 0)


async def test_stationary_device_follows_a_moved_ha_home(hass: HomeAssistant, home, clock):
    """With no anchor saved, moving HA's home moves the dot even while the published fix is unchanged."""
    device = _device(position_x=0.0, position_y=0.0)
    entity = _entity(hass, device)
    assert _published(entity)[:2] == (HOME_LAT, HOME_LON)
    view = entity._current_view()
    await hass.config.async_update(latitude=10.0, longitude=20.0)
    clock.now = T0 + 1
    device.position_stamp = clock.now
    assert _published(entity)[:2] == (10.0, 20.0)
    assert entity._current_view() is view  # the deadband kept the same published view


async def test_saved_anchor_ignores_a_moved_ha_home(hass: HomeAssistant, home, clock):
    device = _device(position_x=0.0, position_y=0.0)
    entity = _entity(hass, device, {CONF_GEO_LATITUDE: 50.0, CONF_GEO_LONGITUDE: 8.0})
    assert _published(entity)[:2] == (50.0, 8.0)
    await hass.config.async_update(latitude=10.0, longitude=20.0)
    assert _published(entity)[:2] == (50.0, 8.0)


async def test_collinear_fix_is_shown(hass: HomeAssistant, home, clock):
    lat, _lon, accuracy = _published(_entity(hass, _device(position_status="collinear", position_accuracy=6.0)))
    assert lat == HOME_LAT
    assert accuracy == 6.0


async def test_stale_fix_drops_the_coordinates(hass: HomeAssistant, home, clock):
    device = _device()
    entity = _entity(hass, device)
    assert _published(entity)[0] == HOME_LAT

    clock.now = T0 + TRILAT_STALE_AFTER - 1
    assert _published(entity)[0] == HOME_LAT

    clock.now = T0 + TRILAT_STALE_AFTER + 1
    assert _published(entity) == (None, None, 0)
    assert entity.extra_state_attributes["status"] == "stale"


async def test_deadband_shared_with_position_sensor(hass: HomeAssistant, home, clock):
    device = _device(position_x=1.0, position_y=1.0, position_accuracy=1.0)
    entity = _entity(hass, device)
    first = _published(entity)

    clock.now = T0 + 1
    device.position_stamp = clock.now
    device.position_x = 1.2  # inside max(TRILAT_DEADBAND_M, accuracy / 2) = 0.5 m
    assert _published(entity) == first

    clock.now = T0 + 2
    device.position_stamp = clock.now
    device.position_x = 2.0
    moved = _published(entity)
    assert moved[1] > first[1]
    assert isinstance(entity, sensor.BermudaPositionEntity)


async def test_conversion_happens_once_per_published_fix(hass: HomeAssistant, home, clock, monkeypatch):
    calls = []
    real = geo.local_to_geo

    def counting(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(geo, "local_to_geo", counting)
    entity = _entity(hass, _device())
    for _ in range(3):
        _published(entity)
        _ = entity.state_attributes
    assert len(calls) == 1


async def test_coordinates_are_never_recorded(hass: HomeAssistant):
    entity = _entity(hass, _device())
    assert {"latitude", "longitude", "gps_accuracy"} <= entity._Entity__combined_unrecorded_attributes


async def test_state_machine_home_not_home_and_unknown(hass: HomeAssistant, home, clock):
    """Drive a real added entity and read what HA publishes, zone handling included."""
    assert await async_setup_component(hass, "zone", {})
    device = _device(is_scanner=False, address=DEVICE_ADDRESS, address_type=None)
    coordinator = _coordinator(hass, {DEVICE_ADDRESS: device}, ON)
    coordinator.last_update_success = True
    coordinator.async_add_listener = lambda update_callback, context=None: lambda: None
    entity = device_tracker.BermudaGeoTracker(coordinator, _entry(coordinator), DEVICE_ADDRESS)
    er.async_get(hass).async_get_or_create(
        "device_tracker", DOMAIN, f"{DEVICE_ADDRESS}_geo", suggested_object_id="test_device_map_position"
    )
    platform = MockEntityPlatform(hass, domain="device_tracker", platform_name=DOMAIN)
    await platform.async_add_entities([entity])
    await hass.async_block_till_done()

    state = hass.states.get(entity.entity_id)
    assert state.state == "home"
    assert state.attributes["latitude"] == HOME_LAT
    assert state.attributes["longitude"] == HOME_LON
    assert state.attributes["gps_accuracy"] == 1.0
    assert state.attributes["source_type"] == "gps"
    assert state.attributes["status"] == "ok"

    # 5 km away (well outside the 100 m home zone): not_home.
    clock.now = T0 + 1
    device.position_stamp = clock.now
    device.position_x = 5000.0
    entity._handle_coordinator_update()
    await hass.async_block_till_done()
    state = hass.states.get(entity.entity_id)
    assert state.state == "not_home"
    last_updated = state.last_updated

    # An unchanged fix writes no new state (TrackerEntity would force one every update).
    entity._handle_coordinator_update()
    await hass.async_block_till_done()
    assert hass.states.get(entity.entity_id).last_updated == last_updated

    # Stale: no coordinates and state unknown (Person ignores unknown trackers).
    clock.now = T0 + 1 + TRILAT_STALE_AFTER + 1
    entity._handle_coordinator_update()
    await hass.async_block_till_done()
    state = hass.states.get(entity.entity_id)
    assert state.state == "unknown"
    assert "latitude" not in state.attributes
    assert state.attributes["status"] == "stale"


# --- registry cleanup ---------------------------------------------------------


@pytest.mark.parametrize("off", [{CONF_GEO_ENABLED: False}, {CONF_TRILAT_ENABLED: False}])
async def test_turning_off_removes_map_trackers(hass: HomeAssistant, off):
    entry = MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG, options=ON, entry_id="test", title=NAME)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    geo_entry = registry.async_get_or_create(
        "device_tracker",
        DOMAIN,
        f"{DEVICE_ADDRESS}_geo",
        config_entry=entry,
        disabled_by=er.RegistryEntryDisabler.INTEGRATION,
    )
    tracker = registry.async_get_or_create(
        "device_tracker",
        DOMAIN,
        DEVICE_ADDRESS,
        config_entry=entry,
        disabled_by=er.RegistryEntryDisabler.INTEGRATION,
    )

    await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    assert entry.state == ConfigEntryState.LOADED
    assert registry.async_get(geo_entry.entity_id) is not None  # kept while on

    hass.config_entries.async_update_entry(entry, options=ON | off)
    await hass.async_block_till_done()
    assert entry.state == ConfigEntryState.LOADED
    assert registry.async_get(geo_entry.entity_id) is None
    assert registry.async_get(tracker.entity_id) is not None  # the usual tracker is left alone


# --- options step ---------------------------------------------------------------


async def _flow(hass: HomeAssistant, options: dict) -> BermudaOptionsFlowHandler:
    coordinator = SimpleNamespace(
        devices={},
        scanner_list=[],
        get_scanners=[],
        count_active_devices=lambda: 0,
        count_active_scanners=lambda: 0,
        get_active_scanner_summary=list,
    )
    config_entry = MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG, options=options, entry_id="geo", title=NAME)
    config_entry.add_to_hass(hass)
    config_entry.runtime_data = SimpleNamespace(coordinator=coordinator)
    flow = BermudaOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.handler = config_entry.entry_id
    result = await flow.async_step_init()
    assert "map_output" in result["menu_options"]
    return flow


def _form(**overrides):
    values = {CONF_GEO_ENABLED: True, CONF_GEO_ROTATION: 0, CONF_GEO_Y_DOWN: True}
    values.update(overrides)
    return {key: value for key, value in values.items() if value is not None}


async def test_map_output_form_shows_defaults_and_home(hass: HomeAssistant, home):
    flow = await _flow(hass, {CONF_TRILAT_ENABLED: True})
    result = await flow.async_step_map_output()
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "map_output"
    assert result["description_placeholders"]["home_latitude"] == str(HOME_LAT)
    assert result["description_placeholders"]["trilat_state"] == "on"
    off = await (await _flow(hass, {})).async_step_map_output()
    assert off["description_placeholders"]["trilat_state"] == "off"
    schema = {str(key): key for key in result["data_schema"].schema}
    assert schema[CONF_GEO_ENABLED].default() is False
    assert schema[CONF_GEO_Y_DOWN].default() is True
    assert "geo_scale" not in schema
    assert schema[CONF_GEO_LATITUDE].description == {}  # empty: follows HA's home


async def test_map_output_saves_and_normalises(hass: HomeAssistant):
    flow = await _flow(hass, {CONF_TRILAT_ENABLED: True})
    result = await flow.async_step_map_output(
        _form(**{CONF_GEO_LATITUDE: -33.9, CONF_GEO_LONGITUDE: 151.2, CONF_GEO_ROTATION: -90})
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert data[CONF_GEO_ENABLED] is True
    assert (data[CONF_GEO_LATITUDE], data[CONF_GEO_LONGITUDE]) == (-33.9, 151.2)
    assert data[CONF_GEO_ROTATION] == 270.0
    assert data[CONF_TRILAT_ENABLED] is True  # other options kept


async def test_map_output_rotation_is_not_bounded_by_the_form(hass: HomeAssistant):
    """Any finite rotation gets through the real form schema and is normalised."""
    flow = await _flow(hass, {})
    form = await flow.async_step_map_output()
    user_input = form["data_schema"](_form(**{CONF_GEO_ROTATION: 725}))
    result = await flow.async_step_map_output(user_input)
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_GEO_ROTATION] == 5.0


async def test_map_output_empty_anchor_clears_saved_anchor(hass: HomeAssistant):
    flow = await _flow(hass, {CONF_GEO_LATITUDE: 1.0, CONF_GEO_LONGITUDE: 2.0})
    result = await flow.async_step_map_output()
    schema = {str(key): key for key in result["data_schema"].schema}
    assert schema[CONF_GEO_LATITUDE].description == {"suggested_value": 1.0}
    result = await flow.async_step_map_output(_form())
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_GEO_LATITUDE] is None
    assert result["data"][CONF_GEO_LONGITUDE] is None


@pytest.mark.parametrize(
    ("overrides", "errors"),
    [
        ({CONF_GEO_LATITUDE: 95, CONF_GEO_LONGITUDE: 1}, {CONF_GEO_LATITUDE: "geo_invalid_latitude"}),
        ({CONF_GEO_LATITUDE: 1, CONF_GEO_LONGITUDE: 181}, {CONF_GEO_LONGITUDE: "geo_invalid_longitude"}),
        ({CONF_GEO_LATITUDE: 1}, {"base": "geo_anchor_incomplete"}),
        ({CONF_GEO_ROTATION: "north"}, {CONF_GEO_ROTATION: "geo_invalid_rotation"}),
    ],
)
async def test_map_output_validation(hass: HomeAssistant, overrides, errors):
    flow = await _flow(hass, {})
    result = await flow.async_step_map_output(_form(**overrides))
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == errors
    assert CONF_GEO_ENABLED not in flow.options  # nothing saved
