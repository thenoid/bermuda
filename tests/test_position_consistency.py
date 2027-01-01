"""
The Position sensor, the Position area sensor and the map tracker agree: one stale rule, one rate limit, one cleanup.

SimpleNamespace stand-ins for the coordinator, entry and device (as in
tests/test_position_sensor.py), with the clock of the shared rate limit patched.
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant

from custom_components.bermuda import device_tracker, positioning, sensor
from custom_components.bermuda import entity as entity_module
from custom_components.bermuda.const import (
    CONF_GEO_ENABLED,
    CONF_TRILAT_ENABLED,
    CONF_UPDATE_INTERVAL,
    TRILAT_STALE_AFTER,
)
from custom_components.bermuda.coordinator import BermudaDataUpdateCoordinator

DEVICE_ADDRESS = "aa:bb:cc:dd:ee:01"
UPDATE_INTERVAL = 10.0
T0 = 1000.0
PACKAGE = Path(sensor.__file__).parent
POSITION_ENTITIES = (sensor.BermudaSensorPosition, sensor.BermudaSensorPositionArea, device_tracker.BermudaGeoTracker)


class Clock:
    def __init__(self, now: float = T0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(entity_module, "monotonic_time_coarse", clock)
    return clock


def _device(**fields):
    values = {
        "position_x": 2.0,
        "position_y": 2.0,
        "position_accuracy": 1.5,
        "position_anchors": 4,
        "position_method": "centroid",
        "position_status": "ok",
        "position_floor_id": "ground",
        "position_stamp": T0,
        "position_area_id": "kitchen",
        "position_area_confidence": 0.9,
        "zone": "home",
        "area_advert": None,
        "area_name": "Kitchen",
    }
    values.update(fields)
    return SimpleNamespace(name="Test Device", unique_id=DEVICE_ADDRESS, create_sensor=True, **values)


def _entities(hass, device):
    coordinator = SimpleNamespace(
        hass=hass,
        devices={DEVICE_ADDRESS: device},
        have_floors=False,
        options={CONF_TRILAT_ENABLED: True, CONF_GEO_ENABLED: True},
    )
    entry = SimpleNamespace(
        entry_id="test_entry",
        runtime_data=SimpleNamespace(coordinator=coordinator),
        options={CONF_UPDATE_INTERVAL: UPDATE_INTERVAL},
        async_on_unload=lambda cb: None,
    )
    entities = [cls(coordinator, entry, DEVICE_ADDRESS) for cls in POSITION_ENTITIES]
    for entity in entities:
        entity.hass = hass
        entity.async_write_ha_state = lambda: None
    return entities


def _shows_a_fix(entities) -> list[bool]:
    position, area, geo = entities
    for entity in entities:
        entity._handle_coordinator_update()
    return [position.native_value is not None, area.native_value is not None, geo.latitude is not None]


def test_all_position_entities_share_one_rate_limit():
    for cls in POSITION_ENTITIES:
        assert issubclass(cls, entity_module.BermudaViewEntity), cls.__name__
        # None of them keeps a rate limit of its own.
        own = {name for name in vars(cls) if "ratelimit" in name or name == "_handle_coordinator_update"}
        assert not own, (cls.__name__, own)


@pytest.mark.parametrize(
    ("age", "expected"),
    [(0.0, True), (TRILAT_STALE_AFTER, True), (TRILAT_STALE_AFTER + 0.5, False)],
)
async def test_one_stale_rule_for_every_entity_and_the_coordinator(hass: HomeAssistant, clock, age, expected):
    device = _device()
    entities = _entities(hass, device)
    clock.now = T0 + age
    assert _shows_a_fix(entities) == [expected] * 3
    assert positioning.fix_is_stale(device.position_stamp, clock.now) is not expected
    # The coordinator marks the same fix stale at the same moment.
    coordinator = SimpleNamespace(
        devices={DEVICE_ADDRESS: device},
        _trilat_anchors={},
        _trilat_state={},
        trilat_last_step_duration=None,
        _positions_wanted=frozenset({DEVICE_ADDRESS}),
    )
    BermudaDataUpdateCoordinator._refresh_positions(coordinator, clock.now)
    assert (device.position_status == positioning.STATUS_STALE) is not expected


@pytest.mark.parametrize("status", ["ok", "collinear", "not_converged", "insufficient_anchors", "stale", None])
async def test_the_same_statuses_are_published_everywhere(hass: HomeAssistant, clock, status):
    entities = _entities(hass, _device(position_status=status))
    assert _shows_a_fix(entities) == [status in positioning.PUBLISHED_STATUSES] * 3


async def test_no_fix_without_a_solve_or_coordinates(hass: HomeAssistant, clock):
    assert _shows_a_fix(_entities(hass, _device(position_stamp=None))) == [False] * 3
    assert _shows_a_fix(_entities(hass, _device(position_x=None))) == [False] * 3


def test_shown_status_and_published_fix_helpers():
    assert not positioning.fix_is_stale(None, T0)
    assert positioning.shown_status(_device(), T0 + TRILAT_STALE_AFTER + 1) == positioning.STATUS_STALE
    assert positioning.shown_status(_device(position_status="not_converged"), T0) == "not_converged"
    assert positioning.has_published_fix(_device(), T0)
    assert not positioning.has_published_fix(_device(position_y=None), T0)
    assert not positioning.has_published_fix(SimpleNamespace(), T0)


def test_opt_in_entities_are_cleaned_up_with_the_shared_helper():
    """Each platform removes its turned-off opt-in entities with entity.async_remove_suffixed_entities only."""
    for module in ("sensor.py", "device_tracker.py"):
        tree = ast.parse((PACKAGE / module).read_text(encoding="utf-8"))
        calls = {
            node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", None)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
        }
        assert "async_remove_suffixed_entities" in calls, module
        assert "async_remove" not in calls, f"{module} removes registry entries by hand"


def test_published_statuses_have_one_definition():
    """No module keeps its own copy of the published statuses or the stale test."""
    for path in PACKAGE.glob("*.py"):
        if path.name == "positioning.py":
            continue
        text = path.read_text(encoding="utf-8")
        assert "PUBLISHED_STATUSES =" not in text, path.name
        assert "> TRILAT_STALE_AFTER" not in text, path.name
