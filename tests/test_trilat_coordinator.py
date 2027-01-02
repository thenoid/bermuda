"""Trilateration plumbing in the coordinator: options, the per-cycle step, dump_devices and diagnostics."""

from __future__ import annotations

import json
import math
import random
import statistics
import time
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bluetooth_data_tools import monotonic_time_coarse
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers.json import json_dumps
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockEntityPlatform

from custom_components.bermuda import device_tracker, history_wiring, positioning, sensor
from custom_components.bermuda.bermuda_advert import BermudaAdvert
from custom_components.bermuda.bermuda_device import BermudaDevice
from custom_components.bermuda.const import (
    CONF_ATTENUATION,
    CONF_FLOOR_VOTE,
    CONF_GEO_ENABLED,
    CONF_GEO_LATITUDE,
    CONF_GEO_LONGITUDE,
    CONF_HISTORY_DEVICES,
    CONF_MAP_PANEL,
    CONF_MAX_RADIUS,
    CONF_MAX_VELOCITY,
    CONF_ROOM_POLYGONS,
    CONF_SCANNER_POSITIONS,
    CONF_TRILAT_ENABLED,
    DOMAIN,
    NAME,
    TRILAT_STALE_AFTER,
    TRILAT_STEP_WARN,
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
    assert coordinator.options[CONF_MAP_PANEL] is False
    assert coordinator.options[CONF_SCANNER_POSITIONS] == {}
    assert coordinator._trilat_anchors == {}


async def test_map_panel_option_reaches_coordinator_only(hass: HomeAssistant):
    """Retain the sidebar setting without adding it to trilateration diagnostics."""
    coordinator = await _setup(hass, {CONF_MAP_PANEL: True})
    assert coordinator.options[CONF_MAP_PANEL] is True
    diagnostics = await async_get_config_entry_diagnostics(hass, coordinator.config_entry)
    assert not any(key.startswith("map_") for key in diagnostics["trilateration"])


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


async def test_update_cycle_runs_positions_without_placed_scanners(hass: HomeAssistant):
    """The step still runs with no placed scanners (it only ages old fixes then), see below."""
    coordinator = await _setup(hass, {CONF_TRILAT_ENABLED: True})
    calls = await _run_update_cycle(coordinator)
    assert coordinator._trilat_anchors == {}
    assert [name for name, _args, _kwargs in calls.mock_calls] == ["areas", "positions"]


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
        solver_params=positioning.DEFAULT_PARAMS,
        trilat_last_step_duration=None,
        # Every device's position is wanted (as if each had an enabled Position entity).
        _positions_wanted=frozenset(devices),
    )
    coordinator._trilat_anchors = positioning.build_anchors(coordinator)
    return coordinator


def _corner_scanners():
    return [_scanner(address) for address in CORNERS]


def _adverts_for(point, scanners, stamp):
    return [_advert(s, math.dist(point, CORNERS[s.address]), stamp) for s in scanners]


def test_refresh_positions_solves_with_the_coordinators_solver_params():
    """The live solve uses coordinator.solver_params (which calibration_solve also uses)."""
    now = 1000.0
    scanners = _corner_scanners()
    tracked = _stand_in_device(TRACKED, _adverts_for((3, 3), scanners, now - 1), scanners[0])
    coordinator = _stand_in_coordinator({TRACKED: tracked}, scanners, POSITIONS)
    coordinator.solver_params = positioning.SolverParams(min_anchors=len(scanners) + 1)

    BermudaDataUpdateCoordinator._refresh_positions(coordinator, now)
    assert tracked.position_status == "insufficient_anchors"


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


def test_fixes_go_stale_when_every_anchor_disappears():
    """With no placed scanners left, nothing is solved, but the last fix still ages to stale."""
    now = 1000.0
    scanners = _corner_scanners()
    tracked = _stand_in_device(TRACKED, _adverts_for((3, 3), scanners, now - 1), scanners[0])
    coordinator = _stand_in_coordinator({TRACKED: tracked}, scanners, POSITIONS)
    BermudaDataUpdateCoordinator._refresh_positions(coordinator, now)
    assert tracked.position_status == "ok"

    coordinator._trilat_anchors = {}  # eg every placed scanner went away in a rebuild
    with patch.object(positioning, "solve_device") as solve_device:
        for later in (5.0, TRILAT_STALE_AFTER + 1):
            for advert in tracked.adverts.values():
                advert.stamp = now + later - 0.5  # the device is still heard
            BermudaDataUpdateCoordinator._refresh_positions(coordinator, now + later)
            assert tracked.position_status == ("ok" if later < TRILAT_STALE_AFTER else positioning.STATUS_STALE)
    solve_device.assert_not_called()

    # Once the scanners are placed again, the next advert is solved.
    coordinator._trilat_anchors = positioning.build_anchors(coordinator)
    BermudaDataUpdateCoordinator._refresh_positions(coordinator, now + TRILAT_STALE_AFTER + 2)
    assert tracked.position_status == "ok"
    assert tracked.position_stamp == now + TRILAT_STALE_AFTER + 2


def test_untracked_device_has_its_position_cleared():
    """A device that stops being tracked must not keep showing a frozen fix in diagnostics and dumps."""
    now = 1000.0
    scanners = _corner_scanners()
    device = BermudaDevice(TRACKED, MagicMock())
    device.create_sensor = True
    for advert in _adverts_for((3, 3), scanners, now - 1):
        device.adverts[(advert.device_address, advert.scanner_address)] = advert
    device.area_advert = SimpleNamespace(scanner_device=scanners[0])
    coordinator = _stand_in_coordinator({TRACKED: device}, scanners, POSITIONS)
    BermudaDataUpdateCoordinator._refresh_positions(coordinator, now)
    assert device.position_status == "ok"
    assert positioning.status_histogram(coordinator.devices.values()) == {"ok": 1}

    device.create_sensor = False
    BermudaDataUpdateCoordinator._refresh_positions(coordinator, now + 1)
    assert coordinator._trilat_state == {}
    fresh = BermudaDevice("22:22:22:22:22:22", MagicMock())
    position = {key: value for key, value in vars(device).items() if key.startswith("position_")}
    assert position == {key: value for key, value in vars(fresh).items() if key.startswith("position_")}
    assert device.position_status is None
    assert device.position_ranges == ()
    assert positioning.status_histogram(coordinator.devices.values()) == {}

    # Tracked again: solved from scratch.
    device.create_sensor = True
    BermudaDataUpdateCoordinator._refresh_positions(coordinator, now + 2)
    assert device.position_status == "ok"


def test_refresh_positions_forgets_pruned_devices():
    now = 1000.0
    scanners = _corner_scanners()
    tracked = _stand_in_device(TRACKED, _adverts_for((3, 3), scanners, now - 1), scanners[0])
    coordinator = _stand_in_coordinator({TRACKED: tracked}, scanners, POSITIONS)
    coordinator._trilat_state["gone"] = positioning.TrilatState()
    BermudaDataUpdateCoordinator._refresh_positions(coordinator, now)
    assert set(coordinator._trilat_state) == {TRACKED}


def test_only_devices_whose_position_is_wanted_are_solved():
    """
    A tracked device with no enabled position entity (and not in the history) is
    not solved; once it has one it is; when that goes, its fix and state go too.
    """
    now = 1000.0
    scanners = _corner_scanners()
    wanted = _stand_in_device(TRACKED, _adverts_for((3, 3), scanners, now - 1), scanners[0])
    other = "22:22:22:22:22:22"
    unwanted = _stand_in_device(other, _adverts_for((6, 4), scanners, now - 1), scanners[0])
    coordinator = _stand_in_coordinator({TRACKED: wanted, other: unwanted}, scanners, POSITIONS)
    coordinator._positions_wanted = frozenset({TRACKED})

    with patch.object(positioning, "solve_device", wraps=positioning.solve_device) as solve_device:
        BermudaDataUpdateCoordinator._refresh_positions(coordinator, now)
    assert [call.args[0] for call in solve_device.call_args_list] == [wanted]
    assert (wanted.position_status, unwanted.position_status) == ("ok", None)
    assert set(coordinator._trilat_state) == {TRACKED}

    # Its Position sensor is enabled: solved from the next cycle.
    coordinator._positions_wanted = frozenset({TRACKED, other})
    BermudaDataUpdateCoordinator._refresh_positions(coordinator, now + 1)
    assert unwanted.position_status == "ok"

    # ...and disabled again: the fix is cleared and the state forgotten, as for an untracked device.
    coordinator._positions_wanted = frozenset({TRACKED})
    with patch.object(positioning, "clear_fix", wraps=positioning.clear_fix) as clear_fix:
        BermudaDataUpdateCoordinator._refresh_positions(coordinator, now + 2)
    clear_fix.assert_called_once_with(unwanted)
    assert set(coordinator._trilat_state) == {TRACKED}


def test_refresh_positions_cost_follows_the_wanted_devices_not_the_tracked_ones():
    """200 tracked devices hearing 10 scanners, 2 of them with a position entity: 2 solves per cycle."""
    rng = random.Random(7)
    now = 1000.0
    coords = {f"aa:00:00:00:01:{i:02x}": (rng.uniform(0, 20), rng.uniform(0, 15)) for i in range(10)}
    scanners = [_scanner(address) for address in coords]
    positions = {address: {"x": x, "y": y} for address, (x, y) in coords.items()}
    devices = {}
    for index in range(200):
        address = f"11:22:33:44:{index // 256:02x}:{index % 256:02x}"
        point = (rng.uniform(0, 20), rng.uniform(0, 15))
        adverts = [_advert(s, math.dist(point, coords[s.address]), now - 1, address) for s in scanners]
        devices[address] = _stand_in_device(address, adverts, scanners[0])
    coordinator = _stand_in_coordinator(devices, scanners, positions)
    coordinator._positions_wanted = frozenset(list(devices)[:2])
    with patch.object(positioning, "solve_device", wraps=positioning.solve_device) as solve_device:
        BermudaDataUpdateCoordinator._refresh_positions(coordinator, now)
    assert solve_device.call_count == 2
    assert set(coordinator._trilat_state) == coordinator._positions_wanted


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
    """The plan's 50 ms step budget, for 50 devices each hearing 10 same-floor scanners (about 3 ms here)."""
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

    cpu_times = []
    for _ in range(7):
        coordinator._trilat_state = {}  # so every device is solved again
        cpu_started = time.thread_time()
        BermudaDataUpdateCoordinator._refresh_positions(coordinator, now)
        cpu_times.append(time.thread_time() - cpu_started)
        assert coordinator.trilat_last_step_duration is not None

    assert {device.position_status for device in devices.values()} <= {"ok", "not_converged"}
    assert all(device.position_anchors == 10 for device in devices.values())
    # The median CPU time of several full steps, so neither a busy CI host nor one
    # slow run makes this flaky, against the TRILAT_STEP_WARN budget.
    assert statistics.median(cpu_times) < TRILAT_STEP_WARN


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
        "geo_enabled": False,
        "geo_anchor_saved": False,
        "placed_scanners": 4,
        "placed_scanners_per_floor": {"ground": 3, "upstairs": 1},
        "last_step_ms": 1.2,
        "status_histogram": {"insufficient_anchors": 1, "ok": 1},
    }
    assert "10.0" not in json.dumps(data)

    data = BermudaDataUpdateCoordinator.trilat_diagnostics(coordinator, redact=False)
    assert data["anchors"]["aa:00:00:00:00:03"] == {"name": "Scanner 03", "x": 10.0, "y": 8.0, "floor_id": "ground"}


def test_trilat_diagnostics_with_map_output_and_room_shapes_is_exact():
    """Map output (anchor saved) and room shapes together: booleans and counts only, nothing else."""
    scanners = _corner_scanners()
    coordinator = _stand_in_coordinator({"a": SimpleNamespace(position_status="ok")}, scanners, POSITIONS)
    coordinator.options |= {CONF_GEO_ENABLED: True, CONF_GEO_LATITUDE: -33.8567844, CONF_GEO_LONGITUDE: 151.2152967}
    coordinator._rooms = positioning.build_rooms(
        {
            CONF_ROOM_POLYGONS: {
                "kitchen": {"floor_id": "ground", "points": [[0, 0], [4.321, 0], [4.321, 3.5]]},
                "pantry": {"floor_id": "ground", "points": [[5, 0], [7, 0], [7, 2]]},
                "porch": {"floor_id": None, "points": [[0, -3], [4, -3], [4, -1]]},
            }
        }
    )
    data = BermudaDataUpdateCoordinator.trilat_diagnostics(coordinator, redact=True)
    assert data == {
        "enabled": True,
        "saved_positions": 4,
        "geo_enabled": True,
        "geo_anchor_saved": True,
        "placed_scanners": 4,
        "placed_scanners_per_floor": {"ground": 4},
        "last_step_ms": None,
        "status_histogram": {"ok": 1},
        "room_shapes_per_floor": {positioning.NO_FLOOR: 1, "ground": 2},
    }
    text = json.dumps(data)
    assert not [secret for secret in ("-33.85", "151.21", "4.321") if secret in text]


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
    coordinator.async_add_position_consumer(TRACKED)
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


# --- which devices are solved: the position entities and the history ------------------


async def test_position_consumers_are_counted_per_device(hass: HomeAssistant):
    coordinator = await _setup(hass, {CONF_TRILAT_ENABLED: True})
    assert coordinator._positions_wanted == frozenset()
    remove_sensor = coordinator.async_add_position_consumer(TRACKED)
    remove_tracker = coordinator.async_add_position_consumer(TRACKED)
    assert coordinator._positions_wanted == {TRACKED}
    remove_sensor()
    remove_sensor()  # a second call changes nothing
    assert coordinator._positions_wanted == {TRACKED}, "the map tracker still shows it"
    remove_tracker()
    assert coordinator._positions_wanted == frozenset()
    assert coordinator._position_consumers == {}


async def test_position_entities_register_while_added_to_hass(hass: HomeAssistant):
    """
    The Position sensor, Position area sensor and map tracker make their device
    solved while they exist in HA (a disabled entity is never added, and
    disabling or removing one removes it).
    """
    coordinator = await _setup(hass, {CONF_TRILAT_ENABLED: True, CONF_GEO_ENABLED: True})
    entry = hass.config_entries.async_get_entry("test")
    device = _tracked(coordinator, "22:22:22:22:22:22")
    coordinator._position_consumers.clear()  # _tracked registered one for the other tests; count from zero
    coordinator._update_positions_wanted()
    registry = er.async_get(hass)
    entities = {
        "sensor": [
            sensor.BermudaSensorPosition(coordinator, entry, device.address),
            sensor.BermudaSensorPositionArea(coordinator, entry, device.address),
        ],
        "device_tracker": [device_tracker.BermudaGeoTracker(coordinator, entry, device.address)],
    }
    for domain, domain_entities in entities.items():
        for entity in domain_entities:
            # Enabled registry entries, as if the user had enabled the (disabled-by-default) entities.
            registry.async_get_or_create(domain, DOMAIN, entity.unique_id)
        await MockEntityPlatform(hass, domain=domain, platform_name=DOMAIN).async_add_entities(domain_entities)
    await hass.async_block_till_done()
    assert coordinator._position_consumers == {device.address: 3}
    assert coordinator._positions_wanted == {device.address}

    for domain_entities in entities.values():
        for entity in domain_entities:
            await entity.async_remove()
    await hass.async_block_till_done()
    assert coordinator._positions_wanted == frozenset()


async def test_history_devices_are_solved_only_while_the_recorder_runs(hass: HomeAssistant):
    coordinator = await _setup(hass, {CONF_TRILAT_ENABLED: True, CONF_HISTORY_DEVICES: [TRACKED.upper()]})
    assert coordinator._positions_wanted == frozenset(), "no recorder: nothing records them"
    recorder = MagicMock()
    recorder.async_start = AsyncMock(return_value=True)
    recorder.async_stop = AsyncMock()
    with patch.object(history_wiring, "build_recorder", return_value=recorder):
        assert await coordinator.async_start_history()
    assert coordinator._positions_wanted == {TRACKED}
    await coordinator.async_stop_history()
    assert coordinator._positions_wanted == frozenset()


# --- the real step inside a real update cycle -----------------------------------------


class _FixedAdvert(BermudaAdvert):
    """
    A real BermudaAdvert (so calculate_data and area selection accept it) holding a
    fixed, already-smoothed reading: its own calculate_data is a no-op.
    """

    def __init__(self, device_address, scanner, distance, stamp):
        self.device_address = device_address
        self.scanner_address = scanner.address
        self.scanner_device = scanner
        self.scanner_sends_stamps = True
        self.stamp = stamp
        self.rssi = -60.0
        self.rssi_distance = distance
        self.hist_distance_by_interval = [distance] * 5

    def calculate_data(self):
        """Keep the fixed reading."""


def _run_real_cycle(coordinator):
    """Run _async_update_data_internal for real, keeping the test's own scanners (no HA scanners exist)."""
    coordinator._waitingfor_load_manufacturer_ids = False
    coordinator._scanner_init_pending = False
    with patch.object(coordinator, "_refresh_scanners"):
        assert coordinator._async_update_data_internal() is True


def _tracked(coordinator, address=TRACKED):
    device = coordinator._get_or_create_device(address)
    device.create_sensor = True
    device.create_all_done = True  # no entity creation in these tests
    coordinator.async_add_position_consumer(address)  # as its enabled Position sensor would
    return device


async def test_real_refresh_positions_runs_in_the_update_cycle(hass: HomeAssistant):
    """With the option on, the real update cycle solves a tracked device and times the step."""
    coordinator = await _setup(hass, {CONF_TRILAT_ENABLED: True, CONF_SCANNER_POSITIONS: POSITIONS})
    scanners = [_add_scanner(coordinator, address, "ground") for address in CORNERS]
    coordinator._refresh_trilat_anchors()
    device = _tracked(coordinator)
    truth = (4.0, 3.0)
    now = monotonic_time_coarse()
    for scanner in scanners:
        device.adverts[(TRACKED, scanner.address)] = _FixedAdvert(
            TRACKED, scanner, math.dist(truth, CORNERS[scanner.address]), now - 0.5
        )
    device.area_advert = device.adverts[(TRACKED, scanners[0].address)]

    with (
        patch.object(coordinator, "_refresh_areas_by_min_distance"),
        patch.object(coordinator, "_refresh_positions", wraps=coordinator._refresh_positions) as refresh,
    ):
        _run_real_cycle(coordinator)
    refresh.assert_called_once()
    assert device.position_status == "ok"
    assert device.position_anchors == 4
    assert device.position_floor_id == "ground"
    # Exact ranges to four corners: least squares runs in the real cycle and lands on the spot.
    assert device.position_method == "lsq"
    assert math.dist((device.position_x, device.position_y), truth) < 0.05
    assert coordinator.trilat_last_step_duration is not None
    assert set(coordinator._trilat_state) == {TRACKED}


async def test_update_cycle_ages_fixes_to_stale_without_placed_scanners(hass: HomeAssistant):
    """The loop used to skip the step when no scanner was placed, so an old fix stayed "ok" for ever."""
    coordinator = await _setup(hass, {CONF_TRILAT_ENABLED: True})
    assert coordinator._trilat_anchors == {}
    device = _tracked(coordinator)
    device.position_status = "ok"
    device.position_stamp = monotonic_time_coarse() - TRILAT_STALE_AFTER - 1
    with patch.object(coordinator, "_refresh_areas_by_min_distance"):
        _run_real_cycle(coordinator)
    assert device.position_status == positioning.STATUS_STALE


# --- floor vote and trilateration together ---------------------------------------------

# The floor vote's motivating house (tests/test_floor_vote.py): a device in a
# first-floor living room, with a basement den proxy 3 m straight below it.
# name: (floor, area, x, y, current distance to the device)
HOUSE = {
    "living 1": ("first", "Living Room", 2.0, 2.0, 4.0),
    "living 2": ("first", "Living Room", 7.0, 2.0, 5.0),
    "living 3": ("first", "Living Room", 4.0, 7.0, 6.0),
    "kitchen": ("first", "Kitchen", 12.0, 4.0, 9.0),
    "dining": ("first", "Dining", 12.0, 10.0, 11.0),
    "office": ("first", "Office", 2.0, 14.0, 14.0),
    "den 1": ("basement", "Den", 4.0, 3.0, 3.0),
    "den 2": ("basement", "Den", 8.0, 3.0, 7.0),
    "gym": ("basement", "Gym", 12.0, 10.0, 9.5),
    "rec room": ("basement", "Rec Room", 2.0, 10.0, 10.0),
}


async def _house(hass: HomeAssistant, options: dict):
    """A real coordinator with the house's floors, areas and placed scanners, and a device in it."""
    floor_reg = fr.async_get(hass)
    area_reg = ar.async_get(hass)
    floors = {
        "first": floor_reg.async_create("First Floor", level=1),
        "basement": floor_reg.async_create("Basement", level=0),
    }
    areas = {}
    for floor, area_name, _x, _y, _d in HOUSE.values():
        if area_name not in areas:
            areas[area_name] = area_reg.async_create(area_name, floor_id=floors[floor].floor_id)

    addresses = {name: f"aa:00:00:00:01:{i:02x}" for i, name in enumerate(HOUSE)}
    positions = {
        addresses[name]: {"x": x, "y": y, "unique_id": addresses[name]} for name, (_f, _a, x, y, _d) in HOUSE.items()
    }
    coordinator = await _setup(hass, options | {CONF_SCANNER_POSITIONS: positions})
    now = monotonic_time_coarse()
    device = _tracked(coordinator)
    scanners = {}
    for name, (floor, area_name, _x, _y, distance) in HOUSE.items():
        scanner = _add_scanner(coordinator, addresses[name], floors[floor].floor_id)
        scanner.name = name
        scanner.area_id = areas[area_name].id
        scanner.area_name = area_name
        scanner.floor_name = floors[floor].name
        scanner.last_seen = now
        scanners[name] = scanner
        device.adverts[(TRACKED, scanner.address)] = _FixedAdvert(TRACKED, scanner, distance, now - 0.5)
    coordinator._refresh_trilat_anchors()
    assert len(coordinator._trilat_anchors) == len(HOUSE)
    return coordinator, device, scanners, floors


async def test_floor_vote_and_trilateration_together(hass: HomeAssistant):
    """
    The living-room-above-den case through a real update cycle with both options on.

    The floor vote puts the device in the Living Room, and the position floor gate
    follows the voted floor (via area_advert): only First Floor anchors are used.
    """
    coordinator, device, scanners, floors = await _house(
        hass, {CONF_MAX_RADIUS: 20.0, CONF_FLOOR_VOTE: True, CONF_TRILAT_ENABLED: True}
    )
    _run_real_cycle(coordinator)

    assert device.area_name == "Living Room"
    assert device.floor_id == floors["first"].floor_id
    assert device.area_advert.scanner_device is scanners["living 1"]
    assert device.position_status == "ok"
    assert device.position_floor_id == floors["first"].floor_id
    first_floor = {s.address for name, s in scanners.items() if HOUSE[name][0] == "first"}
    assert {item[0] for item in device.position_ranges} == first_floor
    assert device.position_anchors == len(first_floor)
    # Inside the First Floor anchors' hull, near the Living Room proxies.
    assert 2.0 <= device.position_x <= 12.0
    assert 2.0 <= device.position_y <= 14.0


async def test_without_the_floor_vote_the_position_follows_the_den(hass: HomeAssistant):
    """The contrast: the old race picks the Den, and the position is solved from Basement anchors."""
    coordinator, device, scanners, floors = await _house(hass, {CONF_MAX_RADIUS: 20.0, CONF_TRILAT_ENABLED: True})
    _run_real_cycle(coordinator)

    assert device.area_name == "Den"
    assert device.area_advert.scanner_device is scanners["den 1"]
    assert device.position_floor_id == floors["basement"].floor_id
    basement = {s.address for name, s in scanners.items() if HOUSE[name][0] == "basement"}
    assert {item[0] for item in device.position_ranges} == basement
