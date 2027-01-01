"""Tests for the trilateration adapter (positioning.py), using stand-in devices and adverts."""

from __future__ import annotations

import json
import math
from types import MethodType, SimpleNamespace

import pytest

from custom_components.bermuda import positioning
from custom_components.bermuda.bermuda_device import BermudaDevice
from custom_components.bermuda.const import (
    CONF_ATTENUATION,
    CONF_MAX_RADIUS,
    CONF_MAX_VELOCITY,
    CONF_SCANNER_POSITIONS,
    TRILAT_MAX_AD_AGE,
)
from custom_components.bermuda.trilateration import DEFAULT_PARAMS, STATUS_INSUFFICIENT, STATUS_OK

TRILAT_EMA_ALPHA = DEFAULT_PARAMS.ema_alpha

NOW = 1000.0
OPTIONS = {CONF_MAX_RADIUS: 20.0, CONF_ATTENUATION: 3.0, CONF_MAX_VELOCITY: 3.0}

# A 10 x 8 m room with a scanner in each corner, on the ground floor.
CORNERS = {
    "aa:00:00:00:00:01": (0.0, 0.0),
    "aa:00:00:00:00:02": (10.0, 0.0),
    "aa:00:00:00:00:03": (10.0, 8.0),
    "aa:00:00:00:00:04": (0.0, 8.0),
}


def _scanner(address, floor_id="ground", *, remote=True, max_radius=0, unique_id=None, **extra):
    return SimpleNamespace(
        address=address,
        name=f"Scanner {address[-2:]}",
        floor_id=floor_id,
        is_remote_scanner=remote,
        max_radius=max_radius,
        unique_id=unique_id or address,
        **extra,
    )


def _advert(scanner, distance, stamp=NOW - 0.5, history=5, source="11:22:33:44:55:66"):
    return SimpleNamespace(
        scanner_address=scanner.address,
        device_address=source,
        scanner_device=scanner,
        stamp=stamp,
        rssi_distance=distance,
        hist_distance_by_interval=[distance] * history,
    )


def _device(adverts, area_scanner=None):
    """A stand-in tracked device using the real freshest_adverts_by_scanner."""
    device = SimpleNamespace(
        adverts={(advert.device_address, advert.scanner_address): advert for advert in adverts},
        area_advert=None if area_scanner is None else SimpleNamespace(scanner_device=area_scanner),
    )
    device.freshest_adverts_by_scanner = MethodType(BermudaDevice.freshest_adverts_by_scanner, device)
    return device


def _positions(scanners, coords):
    return {
        s.address: {"x": coords[s.address][0], "y": coords[s.address][1], "unique_id": s.unique_id} for s in scanners
    }


def _anchors(scanners, positions):
    return positioning.build_anchors(
        SimpleNamespace(options={CONF_SCANNER_POSITIONS: positions}, get_scanners=scanners)
    )


def _corner_setup(**scanner_kwargs):
    scanners = [_scanner(address, **scanner_kwargs) for address in CORNERS]
    return scanners, _anchors(scanners, _positions(scanners, CORNERS))


def _ranges_to(point, scanners):
    return {s.address: math.dist(point, CORNERS[s.address]) for s in scanners}


def test_build_anchors_resolves_saved_positions():
    scanners, anchors = _corner_setup()
    assert set(anchors) == set(CORNERS)
    anchor = anchors["aa:00:00:00:00:03"]
    assert (anchor.x, anchor.y, anchor.floor_id) == (10.0, 8.0, "ground")
    # The floor is read live from the scanner, so an area change needs no rebuild.
    scanners[2].floor_id = "upstairs"
    assert anchor.floor_id == "upstairs"


def test_build_anchors_skips_invalid_and_offline_entries():
    scanners = [_scanner(address) for address in CORNERS]
    positions = _positions(scanners, CORNERS)
    positions["aa:00:00:00:00:02"] = {"x": "abc", "y": 1}
    positions["aa:00:00:00:00:03"] = {"x": float("nan"), "y": 1}
    positions["aa:00:00:00:00:04"] = {"x": True, "y": 1}
    positions["99:88:77:66:55:44"] = {"x": 1, "y": 1, "unique_id": "99:88:77:66:55:44"}  # offline
    assert set(_anchors(scanners, positions)) == {"aa:00:00:00:00:01"}
    assert _anchors(scanners, None) == {}
    assert _anchors(scanners, {"aa:00:00:00:00:01": "junk"}) == {}


def test_unique_id_fallback_after_address_change():
    """A position saved under a scanner's old address still resolves, keyed by its new address."""
    wifi, old_ble, new_ble = "aa:bb:cc:dd:ee:12", "aa:bb:cc:dd:ee:14", "aa:bb:cc:dd:ee:16"
    positions = {old_ble: {"x": 3.0, "y": 4.0, "unique_id": wifi}}
    proxy = _scanner(new_ble, unique_id=wifi, address_ble_mac=new_ble, address_wifi_mac=wifi)
    anchors = _anchors([proxy], positions)
    assert list(anchors) == [new_ble]
    assert (anchors[new_ble].x, anchors[new_ble].y) == (3.0, 4.0)
    # A legacy entry keyed by the WiFi MAC (no unique_id stored) also resolves.
    anchors = _anchors([proxy], {wifi: {"x": 1.0, "y": 2.0}})
    assert list(anchors) == [new_ble]


def test_metadevice_gets_one_observation_per_scanner():
    """A metadevice holds an advert per source address per scanner; only one range per scanner is used."""
    scanners, anchors = _corner_setup()
    adverts = []
    for scanner in scanners:
        adverts.append(_advert(scanner, 5.0, stamp=NOW - 2, source="source_old"))
        adverts.append(_advert(scanner, 4.0, stamp=NOW - 1, source="source_new"))
    ranges = positioning.collect_ranges(_device(adverts, scanners[0]), anchors, NOW, OPTIONS)
    assert set(ranges) == set(CORNERS)
    assert all(obs.d == 4.0 and obs.age == 1.0 and obs.weight_mult == 1.0 for obs in ranges.values())


def test_rotated_address_prefers_smoothed_advert_and_downweights_otherwise():
    scanners, anchors = _corner_setup()
    settled = _advert(scanners[0], 5.0, stamp=NOW - 2, history=3, source="old_mac")
    rotated = _advert(scanners[0], 2.0, stamp=NOW - 0.5, history=1, source="new_mac")
    lone_fresh = _advert(scanners[1], 3.0, history=1)
    ranges = positioning.collect_ranges(_device([settled, rotated, lone_fresh], scanners[0]), anchors, NOW, OPTIONS)
    assert ranges[scanners[0].address].d == 5.0
    assert ranges[scanners[0].address].weight_mult == 1.0
    # No smoothed advert for this scanner: use the fresh one at half weight.
    assert ranges[scanners[1].address].weight_mult == positioning.WEIGHT_SHORT_HISTORY


@pytest.mark.parametrize("per_scanner_cap", [False, True])
def test_rotation_guard_filters_by_radius_before_choosing(per_scanner_cap):
    """
    A settled advert beyond max_radius used to win the rotation guard and then be
    dropped, losing the scanner although a fresh in-radius advert was there.
    """
    scanners, anchors = _corner_setup()
    options = OPTIONS
    if per_scanner_cap:
        scanners[0].max_radius = 6.0
        settled_distance = 7.0
    else:
        settled_distance = OPTIONS[CONF_MAX_RADIUS] + 5.0
    settled = _advert(scanners[0], settled_distance, stamp=NOW - 2, history=5, source="old_mac")
    rotated = _advert(scanners[0], 4.0, stamp=NOW - 0.5, history=1, source="new_mac")
    others = [_advert(s, 5.0) for s in scanners[1:]]
    ranges = positioning.collect_ranges(_device([settled, rotated, *others], scanners[0]), anchors, NOW, options)
    assert set(ranges) == set(CORNERS)
    assert ranges[scanners[0].address].d == 4.0
    assert ranges[scanners[0].address].weight_mult == positioning.WEIGHT_SHORT_HISTORY


def test_other_floor_anchors_are_excluded():
    scanners, anchors = _corner_setup()
    upstairs = _scanner("aa:00:00:00:00:05", floor_id="upstairs")
    anchors |= _anchors([upstairs], {upstairs.address: {"x": 5.0, "y": 4.0}})
    adverts = [_advert(s, 4.0) for s in [*scanners, upstairs]]

    ranges = positioning.collect_ranges(_device(adverts, area_scanner=scanners[0]), anchors, NOW, OPTIONS)
    assert set(ranges) == set(CORNERS)

    ranges = positioning.collect_ranges(_device(adverts, area_scanner=upstairs), anchors, NOW, OPTIONS)
    assert set(ranges) == {upstairs.address}


def test_no_area_winner_gives_no_ranges_when_the_home_has_floors():
    scanners, anchors = _corner_setup()
    adverts = [_advert(s, 4.0) for s in scanners]
    assert positioning.collect_ranges(_device(adverts), anchors, NOW, OPTIONS) == {}


def test_no_area_winner_gives_no_ranges_when_only_some_anchors_have_a_floor():
    """Some scanners have a floor, some not: still no ranges at all without an Area winner."""
    scanners, anchors = _corner_setup()
    scanners[1].floor_id = None
    scanners[2].floor_id = None
    adverts = [_advert(s, 4.0) for s in scanners]
    assert positioning.collect_ranges(_device(adverts), anchors, NOW, OPTIONS) == {}


def test_home_without_floors_uses_all_anchors():
    scanners, anchors = _corner_setup(floor_id=None)
    adverts = [_advert(s, 4.0) for s in scanners]
    # Even without an Area winner: there is no floor to gate on.
    assert set(positioning.collect_ranges(_device(adverts), anchors, NOW, OPTIONS)) == set(CORNERS)


def test_max_radius_is_respected():
    scanners, anchors = _corner_setup()
    scanners[0].max_radius = 3.0  # per-scanner cap
    adverts = [
        _advert(scanners[0], 3.5),  # beyond its own cap
        _advert(scanners[1], 3.0),  # within the global cap
        _advert(scanners[2], 4.5),  # beyond the global cap
        _advert(scanners[3], 2.0),
    ]
    options = OPTIONS | {CONF_MAX_RADIUS: 4.0}
    ranges = positioning.collect_ranges(_device(adverts, scanners[3]), anchors, NOW, options)
    assert set(ranges) == {scanners[1].address, scanners[3].address}
    assert all(obs.d <= 4.0 for obs in ranges.values())


def test_unplaced_scanner_is_skipped():
    scanners, anchors = _corner_setup()
    unplaced = _scanner("aa:00:00:00:00:09")
    adverts = [_advert(s, 4.0) for s in [*scanners, unplaced]]
    ranges = positioning.collect_ranges(_device(adverts, scanners[0]), anchors, NOW, OPTIONS)
    assert unplaced.address not in ranges
    assert len(ranges) == 4


def test_local_scanner_weight_and_age_clamps():
    scanners, anchors = _corner_setup()
    scanners[0].is_remote_scanner = False  # USB/BlueZ: synthetic stamps about 3 s old
    adverts = [
        _advert(scanners[0], 4.0, stamp=NOW - 4.0, history=1),
        _advert(scanners[1], 4.0, stamp=NOW + 0.5),  # small future offsets happen
        _advert(scanners[2], 4.0, stamp=NOW - TRILAT_MAX_AD_AGE - 0.1),  # too old
    ]
    ranges = positioning.collect_ranges(_device(adverts, scanners[1]), anchors, NOW, OPTIONS)
    assert set(ranges) == {scanners[0].address, scanners[1].address}
    usb = ranges[scanners[0].address]
    assert usb.age == 4.0
    assert usb.weight_mult == pytest.approx(positioning.WEIGHT_LOCAL_SCANNER * positioning.WEIGHT_SHORT_HISTORY)
    assert ranges[scanners[1].address].age == 0.0


def _tracked_device(adverts, area_scanner):
    device = _device(adverts, area_scanner)
    for attr in ("x", "y", "accuracy", "anchors", "method", "status", "floor_id", "stamp"):
        setattr(device, f"position_{attr}", None)
    device.position_ranges = ()
    return device


def test_solve_device_writes_plain_values():
    scanners, anchors = _corner_setup()
    truth = (4.0, 3.0)
    adverts = [_advert(s, d) for s, d in zip(scanners, _ranges_to(truth, scanners).values(), strict=True)]
    device = _tracked_device(adverts, scanners[0])
    state = positioning.TrilatState()

    fix = positioning.solve_device(device, anchors, NOW, OPTIONS, state)

    assert fix.status == STATUS_OK
    assert device.position_status == STATUS_OK
    # Exact ranges to four well-spread corners: least squares runs and lands on the spot
    # (the centroid alone would be tens of centimetres off).
    assert device.position_method == "lsq"
    assert device.position_anchors == 4
    assert device.position_floor_id == "ground"
    assert device.position_stamp == NOW
    assert math.dist((device.position_x, device.position_y), truth) < 0.05
    obs = [positioning.Obs(*CORNERS[s.address], math.dist(truth, CORNERS[s.address]), 0.5) for s in scanners]
    centroid = positioning.solve_ranges(obs, n_att=3.0, v_max=3.0, params=positioning.SolverParams(use_lsq=False))
    assert math.dist((centroid.x, centroid.y), truth) > 0.2, "the centroid alone is well off here"
    # The accuracy is LM's (covariance-based), not the centroid's heuristic.
    assert device.position_accuracy == positioning.solve_ranges(obs, n_att=3.0, v_max=3.0).accuracy
    assert device.position_accuracy != centroid.accuracy
    assert device.position_accuracy > 0
    assert [r[0] for r in device.position_ranges] == list(CORNERS)
    assert all(isinstance(r[1], float) and r[2] == 0.5 for r in device.position_ranges)
    # Everything written is a primitive that survives a JSON round trip.
    values = {k: v for k, v in vars(device).items() if k.startswith("position_")}
    assert json.loads(json.dumps(values))["position_status"] == STATUS_OK
    assert state.prev is fix
    assert state.prev_stamp == NOW


def test_solve_device_warm_starts_from_the_previous_fix(monkeypatch):
    """The second solve passes the previous raw fix and its age to the solver's warm-start rule."""
    scanners, anchors = _corner_setup()
    state = positioning.TrilatState()
    calls = []
    real = positioning.solve_ranges

    def spy(obs, **kwargs):
        calls.append(kwargs)
        return real(obs, **kwargs)

    monkeypatch.setattr(positioning, "solve_ranges", spy)
    for now in (NOW, NOW + 2.0):
        adverts = [_advert(s, d, stamp=now - 0.5) for s, d in zip(scanners, _ranges_to((4.0, 3.0), scanners).values())]
        fix = positioning.solve_device(_tracked_device(adverts, scanners[0]), anchors, now, OPTIONS, state)
    assert calls[0]["prev"] is None
    assert calls[1]["prev"] is not None
    assert calls[1]["prev_age"] == 2.0
    # Warm-started on the spot, LM converges in one step.
    assert (fix.method, fix.iterations) == ("lsq", 1)


def test_solve_device_without_enough_anchors():
    scanners, anchors = _corner_setup()
    device = _tracked_device([_advert(scanners[0], 2.0), _advert(scanners[1], 2.0)], scanners[0])
    positioning.solve_device(device, anchors, NOW, OPTIONS, positioning.TrilatState())
    assert device.position_status == STATUS_INSUFFICIENT
    assert device.position_method == "none"
    assert device.position_x is None
    assert device.position_y is None
    assert device.position_accuracy is None
    assert device.position_anchors == 2
    assert len(device.position_ranges) == 2


def test_display_smoothing_blends_and_resets_on_floor_change():
    scanners, anchors = _corner_setup()
    state = positioning.TrilatState()

    def solve_at(point, now, area_scanner=scanners[0]):
        adverts = [
            _advert(s, d, stamp=now - 0.5) for s, d in zip(scanners, _ranges_to(point, scanners).values(), strict=True)
        ]
        device = _tracked_device(adverts, area_scanner)
        fix = positioning.solve_device(device, anchors, now, OPTIONS, state)
        return device, fix

    first, fix1 = solve_at((2.0, 2.0), NOW)
    assert (first.position_x, first.position_y) == (fix1.x, fix1.y)
    second, fix2 = solve_at((8.0, 6.0), NOW + 1)
    assert second.position_x == pytest.approx(TRILAT_EMA_ALPHA * fix2.x + (1 - TRILAT_EMA_ALPHA) * fix1.x)
    assert second.position_accuracy == fix2.accuracy  # accuracy is not smoothed
    # After a long gap the display restarts at the new fix.
    third, fix3 = solve_at((2.0, 2.0), NOW + 60)
    assert (third.position_x, third.position_y) == (fix3.x, fix3.y)
    # A floor change restarts it too (all scanners moved to the new floor together here).
    for scanner in scanners:
        scanner.floor_id = "upstairs"
    fourth, fix4 = solve_at((8.0, 6.0), NOW + 61)
    assert fourth.position_floor_id == "upstairs"
    assert (fourth.position_x, fourth.position_y) == (fix4.x, fix4.y)


def test_summaries():
    scanners, anchors = _corner_setup()
    scanners[3].floor_id = None
    assert positioning.placed_per_floor(anchors) == {"ground": 3, positioning.NO_FLOOR: 1}
    devices = [SimpleNamespace(position_status=s) for s in ("ok", "ok", "stale", None)] + [SimpleNamespace()]
    assert positioning.status_histogram(devices) == {"ok": 2, "stale": 1}


def test_newest_advert_stamp():
    scanners, _anchors_ = _corner_setup()
    device = _device([_advert(scanners[0], 1.0, stamp=5.0), _advert(scanners[1], 1.0, stamp=None)])
    assert positioning.newest_advert_stamp(device) == 5.0
    assert positioning.newest_advert_stamp(_device([])) == 0.0
