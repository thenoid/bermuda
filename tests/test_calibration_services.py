"""The calibration helper services: capture over time, persist, status, solve, apply and clear."""

from __future__ import annotations

import asyncio
import math
import random
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import floor_registry as fr
from homeassistant.setup import async_setup_component
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.bermuda import calibration_capture
from custom_components.bermuda.calibration_capture import storage_key
from custom_components.bermuda.const import (
    CONF_ATTENUATION,
    CONF_MAX_RADIUS,
    CONF_REF_POWER,
    CONF_RSSI_OFFSETS,
    CONF_SCANNER_IDENTITIES,
    CONF_SCANNER_POSITIONS,
    DOMAIN,
    NAME,
)

from custom_components.bermuda.trilateration import DEFAULT_PARAMS, SolverParams

from .const import MOCK_CONFIG

TRACKED = "11:22:33:44:55:66"
SCANNERS = {
    "aa:00:00:00:00:01": (0.0, 0.0),
    "aa:00:00:00:00:02": (12.0, 0.0),
    "aa:00:00:00:00:03": (12.0, 9.0),
    "aa:00:00:00:00:04": (0.0, 9.0),
    "aa:00:00:00:00:05": (6.0, 4.5),
}
UNPLACED = "aa:00:00:00:00:09"
OFFLINE = "ee:00:00:00:00:01"
POSITIONS = {address: {"x": x, "y": y, "unique_id": address} for address, (x, y) in SCANNERS.items()}
REF_POWER = -59.0
TRUE_N = 2.5
TRUE_OFFSETS = {
    "aa:00:00:00:00:01": 4.0,
    "aa:00:00:00:00:02": -3.0,
    "aa:00:00:00:00:03": 0.0,
    "aa:00:00:00:00:04": 6.0,
    "aa:00:00:00:00:05": -5.0,
}
BASE_OPTIONS = {
    CONF_SCANNER_POSITIONS: POSITIONS,
    CONF_ATTENUATION: 3.5,
    CONF_REF_POWER: REF_POWER,
    CONF_MAX_RADIUS: 40.0,
    # A scanner that is offline right now: its offset must survive an apply.
    CONF_RSSI_OFFSETS: {OFFLINE: 7, "aa:00:00:00:00:03": 2},
    CONF_SCANNER_IDENTITIES: {OFFLINE: OFFLINE, "aa:00:00:00:00:03": "aa:00:00:00:00:03"},
}


def _model_rssi(point, address, rng=None, sigma=0.0):
    x, y = SCANNERS[address]
    d = max(math.hypot(point[0] - x, point[1] - y), 0.5)
    noise = rng.gauss(0, sigma) if rng is not None else 0.0
    return REF_POWER - 10 * TRUE_N * math.log10(d) - TRUE_OFFSETS[address] + noise


def _stored_capture(index, point, rng, floor_id="ground"):
    return {
        "id": f"seed{index}",
        "device": TRACKED,
        "name": "Phone",
        "label": f"spot {index}",
        "x": point[0],
        "y": point[1],
        "floor_id": floor_id,
        "ref_power": REF_POWER,
        "started": "2027-01-01T00:00:00+00:00",
        "duration_s": 60.0,
        "rssi": {a: [round(_model_rssi(point, a, rng, 2.0)) for _ in range(30)] for a in SCANNERS},
        "scanner_unique_ids": {a: a for a in SCANNERS},
    }


def _seed_storage(hass_storage, captures, entry_id="test"):
    key = storage_key(entry_id)
    hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": {"captures": captures}}


async def _setup(hass: HomeAssistant, options=None, *, floors=True, scanners=True):
    if floors:
        fr.async_get(hass).async_create("Ground")  # floor_id "ground"
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=MOCK_CONFIG,
        options=BASE_OPTIONS if options is None else options,
        entry_id="test",
        title=NAME,
    )
    entry.add_to_hass(hass)
    await async_setup_component(hass, DOMAIN, {})
    assert entry.state is ConfigEntryState.LOADED
    coordinator = entry.runtime_data.coordinator
    if scanners:
        _add_scanners(coordinator)
    return entry, coordinator


def _add_scanners(coordinator):
    for address in [*SCANNERS, UNPLACED]:
        scanner = coordinator._get_or_create_device(address)
        scanner._is_scanner = True
        scanner._is_remote_scanner = True
        scanner.name = f"Proxy {address[-2:]}"
        scanner.floor_id = "ground"
        coordinator._scanner_list.add(address)
        coordinator._scanners.add(scanner)
    coordinator._refresh_scanner_rssi_offsets()


class FakeStream:
    """A tracked device whose (stand-in) adverts get a fresh stamp and RSSI on every tick."""

    def __init__(self, coordinator, point, scanners=(*SCANNERS, UNPLACED)):
        self.point = point
        self.scanner_devices = {a: coordinator.devices[a] for a in scanners}
        self.device = coordinator._get_or_create_device(TRACKED)
        self.device.name = "Phone"
        self.stamp = 0.0

    def tick(self, stamp):
        for address, scanner in self.scanner_devices.items():
            rssi = _model_rssi(self.point, address) if address in SCANNERS else -90
            self.device.adverts[(TRACKED, address)] = SimpleNamespace(
                device_address=TRACKED, scanner_address=address, scanner_device=scanner, stamp=stamp, rssi=rssi
            )


@pytest.fixture
def quiet_update_loop():
    """Keep the coordinator's refreshes (and so its listeners) running, but with no real advert processing."""
    with patch("custom_components.bermuda.coordinator.BermudaDataUpdateCoordinator._async_update_data_internal"):
        yield


async def _settle():
    """
    Let timers' jobs run without hass.async_block_till_done().

    A waiting capture is a service call that lasts until the capture ends, and
    block_till_done would wait for it (in real time) too.
    """
    for _ in range(20):
        await asyncio.sleep(0)


async def _tick(hass, stream, stamp, seconds=1.1):
    stream.tick(stamp)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await _settle()


async def _call(hass, service, data=None, **kwargs):
    return await hass.services.async_call(DOMAIN, service, data or {}, blocking=True, return_response=True, **kwargs)


# --- capture ------------------------------------------------------------------------


async def test_capture_accumulates_over_time_and_persists(hass: HomeAssistant, hass_storage, quiet_update_loop):
    entry, coordinator = await _setup(hass)
    stream = FakeStream(coordinator, (3.0, 2.0))
    start = calibration_capture.monotonic_time_coarse()

    started = await _call(
        hass,
        "calibration_capture",
        {"device": TRACKED, "x": 3.0, "y": 2.0, "floor": "Ground", "duration_s": 10, "label": "desk", "wait": False},
    )
    assert started["status"] == "capturing"
    assert started["floor_id"] == "ground"

    # Stale readings from before the capture started are not taken.
    await _tick(hass, stream, start - 5)
    status = await _call(hass, "calibration_status")
    assert status["active"][0]["samples"] == 0

    for i in range(1, 6):
        await _tick(hass, stream, start + i)
    # A cycle with nothing new adds nothing.
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=1.1))
    await hass.async_block_till_done()

    status = await _call(hass, "calibration_status")
    assert status["captures"] == []
    (active,) = status["active"]
    assert active["device"] == TRACKED
    assert active["scanners"] == len(SCANNERS) + 1
    assert active["samples"] == 5 * (len(SCANNERS) + 1)
    assert 0 <= active["remaining_s"] <= 10
    assert status["placed_scanners"] == len(SCANNERS)

    # The capture's own timer ends it, and the spot is stored.
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await hass.async_block_till_done()
    status = await _call(hass, "calibration_status")
    assert status["active"] == []
    (capture,) = status["captures"]
    assert capture["label"] == "desk"
    assert capture["samples"] == 5 * (len(SCANNERS) + 1)
    assert capture["floor_id"] == "ground"

    stored = hass_storage[storage_key(entry.entry_id)]["data"]["captures"]
    assert len(stored) == 1
    assert stored[0]["ref_power"] == REF_POWER  # the device has no ref_power of its own: the global one
    assert stored[0]["rssi"]["aa:00:00:00:00:01"] == [round(_model_rssi((3.0, 2.0), "aa:00:00:00:00:01"))] * 5
    assert stored[0]["scanner_unique_ids"]["aa:00:00:00:00:02"] == "aa:00:00:00:00:02"

    # The listener is gone once the capture is over.
    stream.tick(start + 20)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=1.1))
    await hass.async_block_till_done()
    assert (await _call(hass, "calibration_status"))["captures"][0]["samples"] == 5 * (len(SCANNERS) + 1)

    # Captures survive a reload (a new coordinator reads them back from the Store).
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.coordinator is not coordinator
    status = await _call(hass, "calibration_status")
    assert [c["id"] for c in status["captures"]] == [capture["id"]]


async def test_capture_waits_and_returns_a_summary(hass: HomeAssistant, quiet_update_loop):
    _entry, coordinator = await _setup(hass)
    stream = FakeStream(coordinator, (6.0, 6.0))
    start = calibration_capture.monotonic_time_coarse()
    # A device registry id works as well as an address.
    device_entry = dr.async_get(hass).async_get_or_create(
        config_entry_id="test", identifiers={(DOMAIN, TRACKED)}, name="Phone"
    )

    task = asyncio.get_running_loop().create_task(
        _call(hass, "calibration_capture", {"device": device_entry.id, "x": 6, "y": 6, "floor": "ground"})
    )
    await _settle()
    for i in range(1, 4):
        await _tick(hass, stream, start + i)
    assert not task.done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    summary = await asyncio.wait_for(task, 5)

    assert summary["status"] == "done"
    assert summary["stored"] is True
    assert summary["persisted"] is True
    assert "warning" not in summary
    assert summary["id"]
    assert summary["samples"] == 3 * (len(SCANNERS) + 1)
    assert summary["scanners"][UNPLACED]["placed"] is False
    assert summary["scanners"]["aa:00:00:00:00:01"] == {
        "name": "Proxy 01",
        "samples": 3,
        "placed": True,
        "same_floor": True,
    }


async def test_capture_that_cannot_be_saved_says_so(hass: HomeAssistant, hass_storage, quiet_update_loop, caplog):
    """
    Store.async_save logs a failed write and returns normally: the failure must still reach the caller.

    The save is then retried until it works.
    """
    entry, coordinator = await _setup(hass)
    stream = FakeStream(coordinator, (6.0, 6.0))
    start = calibration_capture.monotonic_time_coarse()
    key = storage_key(entry.entry_id)
    with patch.object(Store, "_async_write_data", side_effect=WriteError("disk full")):
        task = asyncio.get_running_loop().create_task(
            _call(hass, "calibration_capture", {"device": TRACKED, "x": 6, "y": 6, "floor": "ground", "duration_s": 5})
        )
        await _settle()
        await _tick(hass, stream, start + 1)
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
        summary = await asyncio.wait_for(task, 5)
        # Usable for a solve in this run, but the user is told it is not on disk (yet).
        assert summary["status"] == "done"
        assert summary["stored"] is True
        assert summary["persisted"] is False
        assert "restart" in summary["warning"]
        assert "saving is retried" in caplog.text
        status = await _call(hass, "calibration_status")
        assert [c["id"] for c in status["captures"]] == [summary["id"]]
        assert status["persisted"] is False
        assert key not in hass_storage
        # Still failing at the first retry: it keeps trying.
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=calibration_capture.SAVE_RETRY_INTERVAL + 7))
        await _settle()
        assert key not in hass_storage
    # The disk is back: the next retry saves the capture.
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2 * calibration_capture.SAVE_RETRY_INTERVAL + 8))
    await hass.async_block_till_done()
    assert [c["id"] for c in hass_storage[key]["data"]["captures"]] == [summary["id"]]
    assert (await _call(hass, "calibration_status"))["persisted"] is True
    assert coordinator.calibration._unsub_save_retry is None


async def test_placements_carry_each_scanners_own_max_radius(hass: HomeAssistant, quiet_update_loop):
    """The solve's position error uses the same per-scanner max_radius as the live pipeline."""
    _entry, coordinator = await _setup(hass)
    coordinator.devices["aa:00:00:00:00:02"].set_max_radius(4.5)
    placements = coordinator.calibration._placements()
    assert placements["aa:00:00:00:00:02"].max_radius == 4.5
    assert placements["aa:00:00:00:00:01"].max_radius == 0  # falls back to the global one


async def test_capture_with_nothing_heard_stores_nothing(hass: HomeAssistant, hass_storage, quiet_update_loop):
    entry, coordinator = await _setup(hass)
    FakeStream(coordinator, (1.0, 1.0))
    task = asyncio.get_running_loop().create_task(
        _call(hass, "calibration_capture", {"device": TRACKED, "x": 1, "y": 1, "floor": "ground", "duration_s": 5})
    )
    await _settle()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
    with pytest.raises(HomeAssistantError) as err:
        await asyncio.wait_for(task, 5)
    assert err.value.translation_key == "calibration_no_samples"
    assert (await _call(hass, "calibration_status"))["captures"] == []


async def test_capture_interrupted_by_a_reload(hass: HomeAssistant, quiet_update_loop):
    entry, coordinator = await _setup(hass)
    FakeStream(coordinator, (1.0, 1.0))
    task = asyncio.get_running_loop().create_task(
        _call(hass, "calibration_capture", {"device": TRACKED, "x": 1, "y": 1, "floor": "ground"})
    )
    await _settle()
    assert await hass.config_entries.async_unload(entry.entry_id)
    with pytest.raises(HomeAssistantError) as err:
        await asyncio.wait_for(task, 5)
    assert err.value.translation_key == "calibration_interrupted"


async def test_capture_errors(hass: HomeAssistant, quiet_update_loop):
    _entry, coordinator = await _setup(hass)
    FakeStream(coordinator, (1.0, 1.0))
    base = {"device": TRACKED, "x": 1, "y": 1, "floor": "ground", "wait": False}

    async def error_key(data):
        with pytest.raises(ServiceValidationError) as err:
            await _call(hass, "calibration_capture", data)
        return err.value.translation_key

    assert await error_key(base | {"device": "99:99:99:99:99:99"}) == "calibration_device_not_found"
    assert await error_key({k: v for k, v in base.items() if k != "floor"}) == "calibration_floor_required"
    assert await error_key(base | {"floor": "Attic"}) == "calibration_floor_not_found"
    second = fr.async_get(hass).async_create("Upstairs")
    assert await error_key(base | {"floor": second.floor_id}) == "calibration_no_positions_on_floor"

    # Non-finite coordinates and out-of-range durations are rejected by the schema.
    with pytest.raises(Exception):  # noqa: B017, PT011
        await _call(hass, "calibration_capture", base | {"x": "nan"})
    with pytest.raises(Exception):  # noqa: B017, PT011
        await _call(hass, "calibration_capture", base | {"duration_s": 1})

    await _call(hass, "calibration_capture", base)
    assert await error_key(base) == "calibration_device_busy"


async def test_capture_and_solve_need_scanner_positions(hass: HomeAssistant, hass_storage, quiet_update_loop):
    rng = random.Random(1)
    _seed_storage(hass_storage, [_stored_capture(0, (2, 2), rng)])
    _entry, coordinator = await _setup(hass, {})
    FakeStream(coordinator, (1.0, 1.0))
    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "calibration_capture", {"device": TRACKED, "x": 1, "y": 1, "floor": "ground"})
    assert err.value.translation_key == "calibration_no_positions"
    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "calibration_solve")
    assert err.value.translation_key == "calibration_no_positions"


async def test_floorless_home_needs_no_floor(hass: HomeAssistant, quiet_update_loop):
    _entry, coordinator = await _setup(hass, floors=False)
    for address in SCANNERS:
        coordinator.devices[address].floor_id = None
    FakeStream(coordinator, (1.0, 1.0))
    started = await _call(hass, "calibration_capture", {"device": TRACKED, "x": 1, "y": 1, "wait": False})
    assert started["floor_id"] is None


async def test_floors_exist_but_the_scanners_areas_have_none(hass: HomeAssistant, hass_storage, quiet_update_loop):
    """A home with floors whose placed scanners sit in floorless areas (say outdoors) can still calibrate them."""
    floorless = ["aa:00:00:00:00:01", "aa:00:00:00:00:02", "aa:00:00:00:00:03"]
    rng = random.Random(8)
    _seed_storage(hass_storage, [_stored_capture(i, spot, rng, floor_id=None) for i, spot in enumerate(SPOTS)])
    _entry, coordinator = await _setup(hass, floors=True)
    for address in SCANNERS:
        coordinator.devices[address].floor_id = None
    FakeStream(coordinator, (1.0, 1.0))
    base = {"device": TRACKED, "x": 1, "y": 1, "duration_s": 5, "wait": False}
    # Omitted, empty or null all mean "no floor"; a real floor has no placed scanner on it.
    for index, floor in enumerate((None, "", "  ")):
        data = base if index == 0 else base | {"floor": floor}
        started = await _call(hass, "calibration_capture", data)
        assert started["floor_id"] is None
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6 * (index + 1)))
        await _settle()
    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "calibration_capture", base | {"floor": "ground"})
    assert err.value.translation_key == "calibration_no_positions_on_floor"

    # A mixed home: some placed scanners on a floor, some not. Both kinds of spot work.
    for address in SCANNERS:
        coordinator.devices[address].floor_id = None if address in floorless else "ground"
    assert (await _call(hass, "calibration_capture", base))["floor_id"] is None
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=30))
    await _settle()
    assert (await _call(hass, "calibration_capture", base | {"floor": "Ground"}))["floor_id"] == "ground"
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=40))
    await _settle()

    # The floorless spots calibrate the floorless scanners; the others keep their offsets.
    result = await _call(hass, "calibration_solve", {"fit_attenuation": False})
    assert set(result["scanners"]) == set(floorless)
    for address in floorless:
        assert result["scanners"][address]["spots"] == len(SPOTS)
    assert {s["address"] for s in result["scanners_without_data"]} == set(SCANNERS) - set(floorless)
    assert result["excluded_pairs"]["other_floor"] == len(SPOTS) * (len(SCANNERS) - len(floorless))
    assert any("different floors were not used" in w for w in result["warnings"])
    # same_floor_only is gone: cross-floor pairs cannot be mixed in any more.
    with pytest.raises(vol.Invalid):
        await _call(hass, "calibration_solve", {"same_floor_only": False})


async def test_services_are_admin_only(hass: HomeAssistant, hass_read_only_user, quiet_update_loop):
    _entry, coordinator = await _setup(hass)
    FakeStream(coordinator, (1.0, 1.0))
    capture = {"device": TRACKED, "x": 1, "y": 1, "floor": "ground", "wait": False}
    for service, data in (
        ("calibration_capture", capture),
        ("calibration_status", None),
        ("calibration_solve", None),
        ("calibration_clear", None),
        # Admin-only too, for consistency: the walkthrough is done by an administrator.
        ("record_marker", {"label": "sofa"}),
        ("dump_devices", None),
    ):
        with pytest.raises(Unauthorized):
            await _call(hass, service, data, context=Context(user_id=hass_read_only_user.id))
    assert (await _call(hass, "calibration_status"))["active"] == []


# --- solve, apply and clear -----------------------------------------------------------


SPOTS = [(1.5, 1.5), (10.0, 2.0), (11.0, 8.0), (2.0, 7.5), (6.0, 2.0), (6.5, 7.0), (4.0, 4.0), (9.0, 5.0)]


async def test_solve_returns_a_proposal_and_apply_merges_options(hass: HomeAssistant, hass_storage, quiet_update_loop):
    rng = random.Random(42)
    captures = [_stored_capture(i, spot, rng) for i, spot in enumerate(SPOTS)]
    # One spot heard by a scanner that has no position, and one with too few samples.
    captures[0]["rssi"][UNPLACED] = [-80] * 10
    captures[1]["rssi"]["aa:00:00:00:00:01"] = [-70, -71]
    _seed_storage(hass_storage, captures)
    entry, coordinator = await _setup(hass)

    result = await _call(hass, "calibration_solve")
    assert result["applied"] is False
    assert result["attenuation"]["current"] == 3.5
    assert result["attenuation"]["proposed"] == pytest.approx(TRUE_N, abs=0.2)
    assert set(result["scanners"]) == set(SCANNERS)
    for address, stats in result["scanners"].items():
        assert stats["proposed_offset"] == pytest.approx(TRUE_OFFSETS[address], abs=1.5)
        assert stats["name"] == f"Proxy {address[-2:]}"
        assert stats["spots"] >= 7
        assert stats["residual_rms_db"] >= 0
    assert result["scanners"]["aa:00:00:00:00:03"]["current_offset"] == 2
    assert result["unplaced_scanners"] == [{"address": UNPLACED, "name": "Proxy 09"}]
    assert result["scanners_without_data"] == []
    assert result["excluded_pairs"] == {"other_floor": 0, "too_few_samples": 1}
    assert result["residual_rms_db"]["proposed"] < result["residual_rms_db"]["current"]
    errors = result["position_error"]
    assert errors["proposed"]["median_m"] < errors["current"]["median_m"]
    assert errors["proposed_cross_validated"]["points"] == len(SPOTS)
    assert len(errors["points"]) == len(SPOTS)
    assert errors["points"][0]["label"] == "spot 0"

    # Nothing was written.
    assert entry.options == BASE_OPTIONS

    result = await _call(hass, "calibration_solve", {"apply": True})
    assert result["applied"] is True
    await hass.async_block_till_done()
    options = entry.options
    assert options[CONF_ATTENUATION] == result["attenuation"]["proposed"]
    offsets = options[CONF_RSSI_OFFSETS]
    assert offsets[OFFLINE] == 7  # the offline scanner keeps its offset
    for address in SCANNERS:
        assert offsets[address] == result["scanners"][address]["proposed_offset"]
        assert options[CONF_SCANNER_IDENTITIES][address] == address
    assert options[CONF_SCANNER_IDENTITIES][OFFLINE] == OFFLINE
    assert UNPLACED not in offsets
    assert options[CONF_SCANNER_POSITIONS] == POSITIONS  # the rest of the options are untouched
    # ...and the entry was reloaded, as an options save does.
    assert entry.state is ConfigEntryState.LOADED
    new_coordinator = entry.runtime_data.coordinator
    assert new_coordinator is not coordinator
    assert new_coordinator.options[CONF_ATTENUATION] == options[CONF_ATTENUATION]


async def test_solve_uses_the_coordinators_solver_params(hass: HomeAssistant, hass_storage, quiet_update_loop):
    """calibration_solve predicts the error of the solver the live pipeline runs (coordinator.solver_params)."""
    rng = random.Random(43)
    _seed_storage(hass_storage, [_stored_capture(i, spot, rng) for i, spot in enumerate(SPOTS)])
    _entry, coordinator = await _setup(hass)
    assert coordinator.solver_params is DEFAULT_PARAMS

    result = await _call(hass, "calibration_solve")
    assert result["position_error"]["proposed"]["fixed"] == len(SPOTS)

    # A solver that needs more anchors than any spot has: the same fit, but no spot gets a fix.
    coordinator.solver_params = SolverParams(min_anchors=len(SCANNERS) + 1)
    strict = await _call(hass, "calibration_solve")
    assert strict["attenuation"] == result["attenuation"]
    for key in ("current", "proposed", "proposed_cross_validated"):
        assert strict["position_error"][key]["fixed"] == 0
    assert all(p["proposed_error_m"] is None for p in strict["position_error"]["points"])


async def test_solve_with_fixed_attenuation_and_fit_errors(hass: HomeAssistant, hass_storage, quiet_update_loop):
    rng = random.Random(3)
    _seed_storage(hass_storage, [_stored_capture(0, (3, 3), rng)])
    entry, _coordinator = await _setup(hass)

    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "calibration_solve")
    assert err.value.translation_key == "calibration_fit_failed"
    assert "two or more spots" in err.value.translation_placeholders["message"]

    result = await _call(hass, "calibration_solve", {"fit_attenuation": False, "apply": True})
    assert result["attenuation"] == {"current": 3.5, "proposed": 3.5, "fitted": False}
    await hass.async_block_till_done()
    assert entry.options[CONF_ATTENUATION] == 3.5


async def test_solve_uses_captures_from_before_a_scanner_address_change(
    hass: HomeAssistant, hass_storage, quiet_update_loop
):
    """Samples are matched to scanners by unique_id too, like the saved offsets and positions."""
    rng = random.Random(5)
    captures = [_stored_capture(i, spot, rng) for i, spot in enumerate(SPOTS[:4])]
    old = "bb:00:00:00:00:01"
    for capture in captures:
        capture["rssi"][old] = capture["rssi"].pop("aa:00:00:00:00:01")
        capture["scanner_unique_ids"][old] = "aa:00:00:00:00:01"
        del capture["scanner_unique_ids"]["aa:00:00:00:00:01"]
    _seed_storage(hass_storage, captures)
    await _setup(hass)
    result = await _call(hass, "calibration_solve")
    assert result["scanners"]["aa:00:00:00:00:01"]["spots"] == 4
    assert result["unplaced_scanners"] == []


async def test_solve_without_captures(hass: HomeAssistant, quiet_update_loop):
    await _setup(hass)
    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "calibration_solve")
    assert err.value.translation_key == "calibration_no_captures"


async def test_clear_one_or_all(hass: HomeAssistant, hass_storage, quiet_update_loop):
    rng = random.Random(9)
    _seed_storage(
        hass_storage,
        [_stored_capture(0, (1, 1), rng), _stored_capture(1, (5, 5), rng), {"junk": True}],
    )
    entry, _coordinator = await _setup(hass)
    assert [c["id"] for c in (await _call(hass, "calibration_status"))["captures"]] == ["seed0", "seed1"]

    assert await _call(hass, "calibration_clear", {"capture_id": "seed0"}) == {
        "removed": 1,
        "remaining": 1,
        "persisted": True,
    }
    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "calibration_clear", {"capture_id": "seed0"})
    assert err.value.translation_key == "calibration_capture_not_found"
    assert [c["id"] for c in hass_storage[storage_key(entry.entry_id)]["data"]["captures"]] == ["seed1"]

    assert await _call(hass, "calibration_clear") == {"removed": 1, "remaining": 0, "persisted": True}
    assert hass_storage[storage_key(entry.entry_id)]["data"]["captures"] == []
    assert (await _call(hass, "calibration_status"))["captures"] == []


async def test_removing_the_entry_removes_its_captures(hass: HomeAssistant, hass_storage, quiet_update_loop):
    rng = random.Random(11)
    _seed_storage(hass_storage, [_stored_capture(0, (1, 1), rng)])
    entry, _coordinator = await _setup(hass)
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert storage_key(entry.entry_id) not in hass_storage


async def test_solve_uses_the_devices_current_ref_power(hass: HomeAssistant, hass_storage, quiet_update_loop):
    """The offsets are fitted against the ref_power they will be used with: the device's current one."""
    rng = random.Random(13)
    _seed_storage(hass_storage, [_stored_capture(i, spot, rng) for i, spot in enumerate(SPOTS)])
    _entry, coordinator = await _setup(hass)
    device = coordinator._get_or_create_device(TRACKED)
    device.ref_power = REF_POWER - 4  # set after the captures were made

    result = await _call(hass, "calibration_solve")
    for address, stats in result["scanners"].items():
        assert stats["proposed_offset"] == pytest.approx(TRUE_OFFSETS[address] - 4, abs=1.5)
    assert result["attenuation"]["proposed"] == pytest.approx(TRUE_N, abs=0.2)


async def test_services_go_away_with_the_entry(hass: HomeAssistant, quiet_update_loop):
    entry, _coordinator = await _setup(hass)
    assert hass.services.has_service(DOMAIN, "calibration_solve")
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not hass.services.has_service(DOMAIN, "calibration_solve")
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert hass.services.has_service(DOMAIN, "calibration_solve")
