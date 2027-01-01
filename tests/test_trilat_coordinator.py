"""Trilateration plumbing in the coordinator: options, the per-cycle step, dump_devices and diagnostics."""

from __future__ import annotations

import json
import math
import random
import time
from types import MethodType, SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from bluetooth_data_tools import monotonic_time_coarse
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers.json import json_dumps
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bermuda import positioning
from custom_components.bermuda.bermuda_device import BermudaDevice
from custom_components.bermuda.const import (
    CONF_ATTENUATION,
    CONF_MAX_RADIUS,
    CONF_MAX_VELOCITY,
    CONF_SCANNER_POSITIONS,
    CONF_TRILAT_ENABLED,
    DOMAIN,
    NAME,
    TRILAT_STALE_AFTER,
)
from custom_components.bermuda.coordinator import BermudaDataUpdateCoordinator
from custom_components.bermuda.diagnostics import async_get_config_entry_diagnostics

from .const import MOCK_CONFIG

OPTIONS = {CONF_MAX_RADIUS: 20.0, CONF_ATTENUATION: 3.0, CONF_MAX_VELOCITY: 3.0, CONF_TRILAT_ENABLED: True}
CORNERS = {
    "aa:00:00:00:00:01": (0.0, 0.0),
    "aa:00:00:00:00:02": (10.0, 0.0),
    "aa:00:00:00:00:03": (10.0, 8.0),
    "aa:00:00:00:00:04": (0.0, 8.0),
}
POSITIONS = {address: {"x": x, "y": y, "unique_id": address} for address, (x, y) in CORNERS.items()}
TRACKED = "11:22:33:44:55:66"


async def _setup(hass: HomeAssistant, options: dict | None = None) -> BermudaDataUpdateCoordinator:
    entry = MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG, options=options or {}, entry_id="test", title=NAME)
    entry.add_to_hass(hass)
    await async_setup_component(hass, DOMAIN, {})
    return entry.runtime_data.coordinator


# --- options -------------------------------------------------------------------


async def test_trilat_options_reach_the_coordinator(hass: HomeAssistant):
    """The options whitelist must not silently drop the trilateration keys."""
    coordinator = await _setup(hass, {CONF_TRILAT_ENABLED: True, CONF_SCANNER_POSITIONS: POSITIONS})
    assert coordinator.options[CONF_TRILAT_ENABLED] is True
    assert coordinator.options[CONF_SCANNER_POSITIONS] == POSITIONS


async def test_trilat_options_default_off(hass: HomeAssistant):
    coordinator = await _setup(hass)
    assert coordinator.options[CONF_TRILAT_ENABLED] is False
    assert coordinator.options[CONF_SCANNER_POSITIONS] == {}
    assert coordinator._trilat_anchors == {}


# --- the update loop hook --------------------------------------------------------


async def _run_update_cycle(coordinator, anchors=None):
    coordinator._waitingfor_load_manufacturer_ids = False
    coordinator._scanner_init_pending = False
    if anchors is not None:
        coordinator._trilat_anchors = anchors
    calls = MagicMock()
    with (
        patch.object(coordinator, "_refresh_areas_by_min_distance", calls.areas),
        patch.object(coordinator, "_refresh_positions", calls.positions),
    ):
        if anchors is not None:
            # The test harness's own adapter may cause a scanner-list rebuild: keep the given anchors.
            with patch.object(coordinator, "_refresh_trilat_anchors"):
                coordinator._async_update_data_internal()
        else:
            coordinator._async_update_data_internal()
    return calls


async def test_update_cycle_skips_positions_when_disabled(hass: HomeAssistant):
    coordinator = await _setup(hass, {CONF_SCANNER_POSITIONS: POSITIONS})
    calls = await _run_update_cycle(coordinator, anchors={"aa:00:00:00:00:01": object()})
    calls.areas.assert_called_once_with()
    calls.positions.assert_not_called()


async def test_update_cycle_skips_positions_without_placed_scanners(hass: HomeAssistant):
    coordinator = await _setup(hass, {CONF_TRILAT_ENABLED: True})
    calls = await _run_update_cycle(coordinator)
    assert coordinator._trilat_anchors == {}
    calls.positions.assert_not_called()


async def test_update_cycle_runs_positions_after_area_selection(hass: HomeAssistant):
    coordinator = await _setup(hass, {CONF_TRILAT_ENABLED: True, CONF_SCANNER_POSITIONS: POSITIONS})
    calls = await _run_update_cycle(coordinator, anchors={"aa:00:00:00:00:01": object()})
    assert [name for name, _args, _kwargs in calls.mock_calls] == ["areas", "positions"]


def test_anchors_are_rebuilt_with_the_scanner_list():
    coordinator = SimpleNamespace(
        _scanner_init_pending=True,
        _rebuild_scanner_list=MagicMock(side_effect=[True, False]),
        _refresh_scanner_rssi_offsets=MagicMock(),
        _refresh_trilat_anchors=MagicMock(),
    )
    BermudaDataUpdateCoordinator._refresh_scanners(coordinator)  # rebuilt
    BermudaDataUpdateCoordinator._refresh_scanners(coordinator)  # quick exit
    coordinator._refresh_trilat_anchors.assert_called_once_with()


# --- _refresh_positions with stand-ins ------------------------------------------


def _scanner(address, floor_id="ground"):
    return SimpleNamespace(
        address=address, name=f"Scanner {address[-2:]}", floor_id=floor_id, is_remote_scanner=True, max_radius=0
    )


def _advert(scanner, distance, stamp, source=TRACKED):
    return SimpleNamespace(
        scanner_address=scanner.address,
        device_address=source,
        scanner_device=scanner,
        stamp=stamp,
        rssi_distance=distance,
        hist_distance_by_interval=[distance] * 5,
        to_dict=lambda: {"scanner": scanner.address},
    )


def _stand_in_device(address, adverts, area_scanner, create_sensor=True):
    device = SimpleNamespace(
        address=address,
        create_sensor=create_sensor,
        adverts={(a.device_address, a.scanner_address): a for a in adverts},
        area_advert=SimpleNamespace(scanner_device=area_scanner),
        position_stamp=None,
        position_status=None,
    )
    device.freshest_adverts_by_scanner = MethodType(BermudaDevice.freshest_adverts_by_scanner, device)
    return device


def _stand_in_coordinator(devices, scanners, positions):
    coordinator = SimpleNamespace(
        devices=devices,
        options=OPTIONS | {CONF_SCANNER_POSITIONS: positions},
        get_scanners=scanners,
        _trilat_state={},
        trilat_last_step_duration=None,
    )
    coordinator._trilat_anchors = positioning.build_anchors(coordinator)
    return coordinator


def _corner_scanners():
    return [_scanner(address) for address in CORNERS]


def _adverts_for(point, scanners, stamp):
    return [_advert(s, math.dist(point, CORNERS[s.address]), stamp) for s in scanners]


def test_refresh_positions_solves_only_tracked_devices_with_new_adverts():
    now = 1000.0
    scanners = _corner_scanners()
    tracked = _stand_in_device(TRACKED, _adverts_for((3, 3), scanners, now - 1), scanners[0])
    untracked = _stand_in_device("22:22:22:22:22:22", _adverts_for((3, 3), scanners, now - 1), scanners[0], False)
    coordinator = _stand_in_coordinator({TRACKED: tracked, untracked.address: untracked}, scanners, POSITIONS)

    BermudaDataUpdateCoordinator._refresh_positions(coordinator, now)
    assert tracked.position_status == "ok"
    assert tracked.position_stamp == now
    assert untracked.position_status is None
    assert set(coordinator._trilat_state) == {TRACKED}
    assert coordinator.trilat_last_step_duration is not None

    # Nothing new heard: no re-solve, the previous fix ages.
    with patch.object(positioning, "solve_device") as solve_device:
        BermudaDataUpdateCoordinator._refresh_positions(coordinator, now + 5)
    solve_device.assert_not_called()
    assert tracked.position_stamp == now
    assert tracked.position_status == "ok"

    # ...and becomes stale once it is old enough.
    BermudaDataUpdateCoordinator._refresh_positions(coordinator, now + TRILAT_STALE_AFTER + 1)
    assert tracked.position_status == positioning.STATUS_STALE

    # A new advert brings a fresh solve.
    for advert in tracked.adverts.values():
        advert.stamp = now + TRILAT_STALE_AFTER + 1.5
    BermudaDataUpdateCoordinator._refresh_positions(coordinator, now + TRILAT_STALE_AFTER + 2)
    assert tracked.position_status == "ok"


def test_refresh_positions_forgets_pruned_devices():
    now = 1000.0
    scanners = _corner_scanners()
    tracked = _stand_in_device(TRACKED, _adverts_for((3, 3), scanners, now - 1), scanners[0])
    coordinator = _stand_in_coordinator({TRACKED: tracked}, scanners, POSITIONS)
    coordinator._trilat_state["gone"] = positioning.TrilatState()
    BermudaDataUpdateCoordinator._refresh_positions(coordinator, now)
    assert set(coordinator._trilat_state) == {TRACKED}


def test_refresh_positions_warns_when_slow():
    scanners = _corner_scanners()
    coordinator = _stand_in_coordinator({}, scanners, POSITIONS)
    with (
        patch("custom_components.bermuda.coordinator.time.perf_counter", side_effect=[0.0, 0.2]),
        patch("custom_components.bermuda.coordinator._LOGGER_SPAM_LESS") as spam_less,
    ):
        BermudaDataUpdateCoordinator._refresh_positions(coordinator, 1000.0)
    spam_less.warning.assert_called_once()
    assert spam_less.warning.call_args.args[0] == "trilat_step_slow"
    assert coordinator.trilat_last_step_duration == pytest.approx(0.2)


def test_refresh_positions_performance_50_devices_10_scanners():
    """A loose budget (5x the 50 ms warning) for 50 devices each hearing 10 same-floor scanners."""
    rng = random.Random(42)
    now = 1000.0
    coords = {f"aa:00:00:00:01:{i:02x}": (rng.uniform(0, 20), rng.uniform(0, 15)) for i in range(10)}
    scanners = [_scanner(address) for address in coords]
    positions = {address: {"x": x, "y": y} for address, (x, y) in coords.items()}
    devices = {}
    for index in range(50):
        address = f"11:22:33:44:{index // 256:02x}:{index % 256:02x}"
        point = (rng.uniform(0, 20), rng.uniform(0, 15))
        adverts = [
            _advert(s, math.dist(point, coords[s.address]) * math.exp(rng.gauss(0, 0.3)), now - 1, address)
            for s in scanners
        ]
        devices[address] = _stand_in_device(address, adverts, scanners[0])
    coordinator = _stand_in_coordinator(devices, scanners, positions)
    coordinator.options[CONF_MAX_RADIUS] = 100.0  # keep every range, so each device uses all 10 scanners

    cpu_started = time.thread_time()
    BermudaDataUpdateCoordinator._refresh_positions(coordinator, now)
    cpu_elapsed = time.thread_time() - cpu_started

    assert {device.position_status for device in devices.values()} <= {"ok", "not_converged"}
    assert all(device.position_anchors == 10 for device in devices.values())
    assert coordinator.trilat_last_step_duration is not None
    # CPU time rather than the recorded wall time, so a busy CI host does not make this flaky.
    assert cpu_elapsed < 0.25


# --- dump_devices and diagnostics -------------------------------------------------


async def test_dump_devices_strips_positions_when_redacted():
    position = {"position_x": 1.5, "position_y": 2.5, "position_status": "ok", "position_ranges": (("a", 1.0, 0.5),)}
    device = SimpleNamespace(to_dict=lambda: {"name": "phone", **position})
    coordinator = SimpleNamespace(devices={TRACKED: device}, redact_data=lambda data: data)
    dump = BermudaDataUpdateCoordinator.service_dump_devices

    def call(redact):
        return ServiceCall(SimpleNamespace(), DOMAIN, "dump_devices", {"redact": redact})

    assert (await dump(coordinator, call(False)))[TRACKED] == {"name": "phone", **position}
    assert (await dump(coordinator, call(True)))[TRACKED] == {"name": "phone"}


def test_trilat_diagnostics_has_counts_and_no_coordinates_when_redacted():
    scanners = _corner_scanners()
    scanners[3].floor_id = "upstairs"
    devices = {
        "a": SimpleNamespace(position_status="ok"),
        "b": SimpleNamespace(position_status="insufficient_anchors"),
        "c": SimpleNamespace(position_status=None),
    }
    coordinator = _stand_in_coordinator(devices, scanners, POSITIONS | {"99:88:77:66:55:44": {"x": 1, "y": 1}})
    coordinator.trilat_last_step_duration = 0.0012

    data = BermudaDataUpdateCoordinator.trilat_diagnostics(coordinator, redact=True)
    assert data == {
        "enabled": True,
        "saved_positions": 5,
        "placed_scanners": 4,
        "placed_scanners_per_floor": {"ground": 3, "upstairs": 1},
        "last_step_ms": 1.2,
        "status_histogram": {"insufficient_anchors": 1, "ok": 1},
    }
    assert "10.0" not in json.dumps(data)

    data = BermudaDataUpdateCoordinator.trilat_diagnostics(coordinator, redact=False)
    assert data["anchors"]["aa:00:00:00:00:03"] == {"name": "Scanner 03", "x": 10.0, "y": 8.0, "floor_id": "ground"}


# --- end to end with the real coordinator ------------------------------------------


def _add_scanner(coordinator, address, floor_id):
    scanner = coordinator._get_or_create_device(address)
    scanner._is_scanner = True
    scanner._is_remote_scanner = True
    scanner.name = f"Proxy {address[-2:]}"
    scanner.floor_id = floor_id
    coordinator._scanner_list.add(address)
    coordinator._scanners.add(scanner)
    return scanner


async def test_positioned_device_in_dump_devices(hass: HomeAssistant):
    """With 3+ placed same-floor scanners, a tracked device's position shows up in dump_devices."""
    upstairs = "aa:00:00:00:00:09"
    positions = POSITIONS | {upstairs: {"x": 5.0, "y": 4.0, "unique_id": upstairs}}
    coordinator = await _setup(hass, {CONF_TRILAT_ENABLED: True, CONF_SCANNER_POSITIONS: positions})
    scanners = [_add_scanner(coordinator, address, "ground") for address in CORNERS]
    scanners.append(_add_scanner(coordinator, upstairs, "upstairs"))
    coordinator._refresh_trilat_anchors()
    assert set(coordinator._trilat_anchors) == {*CORNERS, upstairs}

    now = monotonic_time_coarse()
    device = coordinator._get_or_create_device(TRACKED)
    device.create_sensor = True
    truth = (4.0, 3.0)
    for scanner in scanners:
        xy = CORNERS.get(scanner.address, (5.0, 4.0))
        advert = _advert(scanner, math.dist(truth, xy), now - 0.5)
        device.adverts[(TRACKED, scanner.address)] = advert
    device.area_advert = device.adverts[(TRACKED, scanners[0].address)]

    coordinator._refresh_positions(now)

    dump = await hass.services.async_call(
        DOMAIN, "dump_devices", {"addresses": TRACKED}, blocking=True, return_response=True
    )
    # Through Home Assistant's JSON encoder, as a service response would be.
    out = json.loads(json_dumps(dump))[TRACKED]
    assert out["position_status"] == "ok"
    assert out["position_anchors"] == 4  # the upstairs scanner is not used
    assert out["position_floor_id"] == "ground"
    assert math.dist((out["position_x"], out["position_y"]), truth) < 3.0
    assert out["position_accuracy"] > 0
    assert {r[0] for r in out["position_ranges"]} == set(CORNERS)

    redacted = await hass.services.async_call(
        DOMAIN, "dump_devices", {"addresses": TRACKED, "redact": True}, blocking=True, return_response=True
    )
    (redacted_device,) = redacted.values()
    assert not [key for key in redacted_device if key.startswith("position_")]
    assert redacted_device["name"]  # the rest of the dump is still there

    entry = hass.config_entries.async_get_entry("test")
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["trilateration"]["status_histogram"] == {"ok": 1}
    assert diagnostics["trilateration"]["placed_scanners_per_floor"] == {"ground": 4, "upstairs": 1}
    assert "anchors" not in diagnostics["trilateration"]
    assert not [
        key for key in diagnostics["devices"][next(iter(diagnostics["devices"]))] if key.startswith("position_")
    ]


async def test_disabled_trilateration_leaves_devices_untouched(hass: HomeAssistant):
    """With the option off, the update loop never writes position data."""
    coordinator = await _setup(hass, {CONF_SCANNER_POSITIONS: POSITIONS})
    for address in CORNERS:
        _add_scanner(coordinator, address, "ground")
    coordinator._refresh_trilat_anchors()
    device = coordinator._get_or_create_device(TRACKED)
    device.create_sensor = True
    coordinator._waitingfor_load_manufacturer_ids = False
    coordinator._scanner_init_pending = False
    with patch.object(coordinator, "_refresh_areas_by_min_distance"):
        coordinator._async_update_data_internal()
    assert device.position_status is None
    assert device.position_ranges == ()
    assert coordinator._trilat_state == {}
