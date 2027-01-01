"""
One owner for the solver's parameters (trilateration.SolverParams / solve_ranges).

The live pipeline (positioning.solve_device), the calibration's position check
(calibration.evaluate_point) and the offline replay (scripts/trilat_eval.py)
must solve the same inputs to the same fix, with the same warm-start rule.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import math
import sys
from pathlib import Path
from types import MethodType, SimpleNamespace

import pytest

from custom_components.bermuda import const, positioning
from custom_components.bermuda import trilateration as tri
from custom_components.bermuda.bermuda_device import BermudaDevice
from custom_components.bermuda.calibration import CapturePoint, Placement, evaluate_point
from custom_components.bermuda.const import CONF_ATTENUATION, CONF_MAX_RADIUS, CONF_MAX_VELOCITY, CONF_SCANNER_POSITIONS

EVAL_PATH = Path(__file__).resolve().parent.parent / "scripts" / "trilat_eval.py"
N_ATT = 3.0
V_MAX = 3.0
REF_POWER = -59.0
NOW = 5000.0
OPTIONS = {CONF_MAX_RADIUS: 30.0, CONF_ATTENUATION: N_ATT, CONF_MAX_VELOCITY: V_MAX}

# Five scanners on one floor, and per-scanner range errors so LM and the centroid disagree.
ANCHORS = {
    "aa:00:00:00:00:01": (0.0, 0.0),
    "aa:00:00:00:00:02": (12.0, 0.0),
    "aa:00:00:00:00:03": (12.0, 10.0),
    "aa:00:00:00:00:04": (0.0, 10.0),
    "aa:00:00:00:00:05": (6.0, 11.0),
}
ERRORS = (1.15, 0.9, 1.05, 0.85, 1.2)
# (seconds after NOW, true spot): the second solve is 10 s after the first (warm start kept),
# the third 45 s after the second (older than WARM_START_MAX_AGE: dropped).
TRACK = ((0.0, (3.0, 4.0)), (10.0, (3.4, 4.2)), (55.0, (3.8, 4.6)))


@pytest.fixture(scope="module")
def ev():
    """The eval script, imported by file path."""
    name = "trilat_eval_solver_params_under_test"
    spec = importlib.util.spec_from_file_location(name, EVAL_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    yield module
    del sys.modules[name]


def _distances(spot):
    return {a: math.dist(spot, xy) * err for (a, xy), err in zip(ANCHORS.items(), ERRORS, strict=True)}


# --- the live path, with stand-in scanners and adverts as in test_positioning.py -------------


def _scanner(address):
    return SimpleNamespace(
        address=address, name=address, floor_id="ground", is_remote_scanner=True, max_radius=0, unique_id=address
    )


SCANNERS = [_scanner(a) for a in ANCHORS]


def _live_anchors():
    positions = {a: {"x": x, "y": y, "unique_id": a} for a, (x, y) in ANCHORS.items()}
    return positioning.build_anchors(
        SimpleNamespace(options={CONF_SCANNER_POSITIONS: positions}, get_scanners=SCANNERS)
    )


def _live_device(distances, now):
    adverts = {
        ("11:22:33:44:55:66", s.address): SimpleNamespace(
            scanner_address=s.address,
            device_address="11:22:33:44:55:66",
            scanner_device=s,
            stamp=now,  # age 0, as the calibration and the replay below
            rssi_distance=distances[s.address],
            hist_distance_by_interval=[distances[s.address]] * 5,
        )
        for s in SCANNERS
    }
    device = SimpleNamespace(adverts=adverts, area_advert=SimpleNamespace(scanner_device=SCANNERS[0]))
    device.freshest_adverts_by_scanner = MethodType(BermudaDevice.freshest_adverts_by_scanner, device)
    return device


def _live_fixes(track=TRACK):
    anchors = _live_anchors()
    state = positioning.TrilatState()
    fixes = []
    for offset, spot in track:
        device = _live_device(_distances(spot), NOW + offset)
        fixes.append(positioning.solve_device(device, anchors, NOW + offset, OPTIONS, state))
    return fixes


# --- the calibration and the replay -------------------------------------------------------------


def _calibration_fix(spot):
    """evaluate_point solves from RSSI: give it the RSSI that maps back to the same distances."""
    rssi = {a: [REF_POWER - 10 * N_ATT * math.log10(d)] for a, d in _distances(spot).items()}
    point = CapturePoint(spot[0], spot[1], "ground", REF_POWER, rssi)
    placements = {a: Placement(x, y, "ground") for a, (x, y) in ANCHORS.items()}
    seen = []
    real = tri.solve_ranges

    def spy(*args, **kwargs):
        seen.append(real(*args, **kwargs))
        return seen[-1]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("custom_components.bermuda.calibration.solve_ranges", spy)
        evaluate_point(point, 0, placements, attenuation=N_ATT, offsets={}, max_radius=30.0, v_max=V_MAX, min_samples=1)
    return seen[0]


def _replay_fixes(ev, track=TRACK, **kwargs):
    layout = ev.Layout()
    for a, (x, y) in ANCHORS.items():
        layout.add(a, 0.0, x, y, "ground")
    samples = [
        ev.Sample(
            ts=NOW + offset,
            device_address="11:22:33:44:55:66",
            device_name="phone",
            floor_id="ground",
            area_id=None,
            x=None,
            y=None,
            accuracy=None,
            method=None,
            status=None,
            anchors=0,
            ranges=tuple((a, d, 0.0, 1.0) for a, d in _distances(spot).items()),
        )
        for offset, spot in track
    ]
    return ev.replay(samples, layout, ev.load_trilateration(), use_lsq=True, n_att=N_ATT, v_max=V_MAX, **kwargs)


def _same(fix_a, fix_b):
    assert (fix_a.method, fix_a.status) == (fix_b.method, fix_b.status)
    assert fix_a.x == pytest.approx(fix_b.x, abs=1e-9)
    assert fix_a.y == pytest.approx(fix_b.y, abs=1e-9)
    assert fix_a.accuracy == pytest.approx(fix_b.accuracy, abs=1e-9)


def test_live_calibration_and_replay_give_identical_fixes(ev):
    live = _live_fixes()
    replayed = _replay_fixes(ev)
    assert [f.method for f in live] == [tri.METHOD_LSQ] * 3
    for fix, sample in zip(live, replayed, strict=True):
        _same(fix, sample)
    # The calibration never warm-starts: it matches the live first (cold) solve.
    _same(_calibration_fix(TRACK[0][1]), live[0])
    # And each is exactly the one entry point with the default parameters.
    cold = tri.solve_ranges(list(_obs(TRACK[0][1])), n_att=N_ATT, v_max=V_MAX)
    _same(cold, live[0])


def _obs(spot):
    for (a, (x, y)), d in zip(ANCHORS.items(), _distances(spot).values(), strict=True):
        assert a
        yield tri.Obs(x, y, d, 0.0)


def test_live_and_replay_apply_the_same_warm_start_rule(ev):
    """A previous fix 10 s old warm-starts the next solve, one 45 s old does not, in both tools."""
    live = _live_fixes()
    obs2 = list(_obs(TRACK[1][1]))
    warm = tri.solve(obs2, n_att=N_ATT, v_max=V_MAX, use_lsq=True, prev=live[0])
    cold = tri.solve(obs2, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    assert (warm.x, warm.y) != (cold.x, cold.y), "the setup must make the warm start visible"
    assert (live[1].x, live[1].y, live[1].iterations) == (warm.x, warm.y, warm.iterations)
    obs3 = list(_obs(TRACK[2][1]))
    cold3 = tri.solve(obs3, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    warm3 = tri.solve(obs3, n_att=N_ATT, v_max=V_MAX, use_lsq=True, prev=live[1])
    assert (warm3.x, warm3.y) != (cold3.x, cold3.y), "the setup must make a kept stale warm start visible"
    assert (live[2].x, live[2].y, live[2].iterations) == (cold3.x, cold3.y, cold3.iterations)
    replayed = _replay_fixes(ev)
    assert (replayed[2].x, replayed[2].y) == pytest.approx((cold3.x, cold3.y), abs=1e-12)


def test_warm_start_rule():
    prev = (1.0, 2.0)
    assert tri.warm_start(prev, 0.0) is prev
    assert tri.warm_start(prev, tri.WARM_START_MAX_AGE) is prev
    assert tri.warm_start(prev, tri.WARM_START_MAX_AGE + 0.1) is None
    assert tri.warm_start(prev, -0.1) is None, "a fix from the future is not trusted"
    assert tri.warm_start(prev, math.nan) is None
    assert tri.warm_start(prev, None) is None  # type: ignore[arg-type]
    assert tri.warm_start(None, 0.0) is None
    assert tri.warm_start(prev, 50.0, tri.SolverParams(warm_start_max_age=60.0)) is prev


def test_lsq_min_anchors_is_the_one_lm_gate():
    """Lowering the LM minimum to 3 really runs LM on 3 anchors (it used to be gated twice)."""
    obs = [tri.Obs(0.0, 0.0, 7.1, 0.0), tri.Obs(12.0, 0.0, 7.9, 0.0), tri.Obs(6.0, 10.0, 5.3, 0.0)]
    default = tri.solve_ranges(obs, n_att=N_ATT, v_max=V_MAX)
    assert default.method == tri.METHOD_CENTROID
    three = tri.solve_ranges(obs, n_att=N_ATT, v_max=V_MAX, params=tri.SolverParams(lsq_min_anchors=3))
    assert three.method == tri.METHOD_LSQ
    off = tri.solve_ranges(list(_obs((3.0, 4.0))), n_att=N_ATT, v_max=V_MAX, params=tri.SolverParams(use_lsq=False))
    assert off.method == tri.METHOD_CENTROID
    four = tri.solve_ranges(list(_obs((3.0, 4.0)))[:4], n_att=N_ATT, v_max=V_MAX)
    assert four.method == tri.METHOD_LSQ
    assert tri.solve_ranges(obs, n_att=N_ATT, v_max=V_MAX, params=tri.SolverParams(min_anchors=4)).status == (
        tri.STATUS_INSUFFICIENT
    )


def test_solver_params_reach_every_caller(ev):
    """The live path and the replay read the solver's parameters, not copies of them."""
    params = tri.SolverParams(sigma0=2.0)
    anchors = _live_anchors()
    device = _live_device(_distances(TRACK[0][1]), NOW)
    live = positioning.solve_device(device, anchors, NOW, OPTIONS, positioning.TrilatState(), params=params)
    direct = tri.solve_ranges(list(_obs(TRACK[0][1])), n_att=N_ATT, v_max=V_MAX, params=params)
    default = tri.solve_ranges(list(_obs(TRACK[0][1])), n_att=N_ATT, v_max=V_MAX)
    assert direct.accuracy != pytest.approx(default.accuracy), "sigma0 must matter in this setup"
    _same(live, direct)
    _same(_replay_fixes(ev, track=TRACK[:1], sigma0=2.0)[0], direct)
    centroid = _replay_fixes(ev, track=TRACK[:1], min_anchors=6)[0]
    assert centroid.status == tri.STATUS_INSUFFICIENT


def test_duplicates_of_the_solver_constants_are_gone(ev):
    for name in (
        "TRILAT_MIN_ANCHORS",
        "TRILAT_LSQ_MIN_ANCHORS",
        "TRILAT_SIGMA0_DB",
        "TRILAT_EMA_ALPHA",
        "TRILAT_EMA_RESET_AFTER",
    ):
        assert not hasattr(const, name), name
    assert not hasattr(ev, "WARM_START_MAX_AGE"), "the replay uses the solver's warm-start rule"
    assert dataclasses.is_dataclass(tri.DEFAULT_PARAMS)
    with pytest.raises(dataclasses.FrozenInstanceError):
        tri.DEFAULT_PARAMS.sigma0 = 1.0  # type: ignore[misc]


def test_replay_refuses_a_solver_without_solve_ranges(ev):
    old = SimpleNamespace(Obs=tri.Obs, solve=tri.solve)
    with pytest.raises(ImportError, match="solve_ranges"):
        ev.replay([], ev.Layout(), old, use_lsq=True)
