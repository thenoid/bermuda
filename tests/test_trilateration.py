"""Tests for the pure-math trilateration solver (custom_components/bermuda/trilateration.py)."""

from __future__ import annotations

import math
import random
import statistics
import time

import pytest

from custom_components.bermuda import trilateration as tri
from custom_components.bermuda.trilateration import Fix, Obs, SmoothState

# Bermuda's default attenuation and max velocity.
N_ATT = 3.0
V_MAX = 3.0

CORNERS = [(0.0, 0.0), (12.0, 0.0), (12.0, 10.0), (0.0, 10.0)]
GRID_12 = [(float(x), float(y)) for x in (0, 6, 12, 18) for y in (0, 5, 10)]


def _obs(anchors, px, py, *, scale=None, age=0.0):
    """Noise-free observations of a device at (px, py); ``scale`` multiplies each range."""
    scale = scale or [1.0] * len(anchors)
    return [Obs(ax, ay, math.hypot(px - ax, py - ay) * s, age) for (ax, ay), s in zip(anchors, scale, strict=True)]


def _noisy_obs(rng, anchors, px, py, sigma_db=6.0, n=N_ATT):
    """Observations with log-normal range noise d * exp(N(0, sigma ln10 / 10n))."""
    s = sigma_db * math.log(10) / (10 * n)
    return [Obs(ax, ay, math.hypot(px - ax, py - ay) * math.exp(rng.gauss(0, s)), 0.0) for ax, ay in anchors]


def _in_box(x, y, anchors, margin=0.0):
    xs = [a[0] for a in anchors]
    ys = [a[1] for a in anchors]
    return min(xs) - margin <= x <= max(xs) + margin and min(ys) - margin <= y <= max(ys) + margin


def _p(values, q):
    values = sorted(values)
    return values[int(q * len(values))]


# --- exact recovery -------------------------------------------------------------------------


@pytest.mark.parametrize("truth", [(3.0, 4.0), (6.0, 5.0), (10.5, 1.5), (1.0, 9.0), (11.0, 8.0)])
def test_exact_recovery_four_corners(truth):
    """Noise-free ranges: LM lands within 5 cm, the centroid stays inside the hull."""
    obs = _obs(CORNERS, *truth)
    lsq = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    assert (lsq.method, lsq.status, lsq.n) == (tri.METHOD_LSQ, tri.STATUS_OK, 4)
    assert math.hypot(lsq.x - truth[0], lsq.y - truth[1]) <= 0.05
    assert lsq.accuracy is not None
    assert lsq.accuracy > 0

    cen = tri.solve(obs, n_att=N_ATT, v_max=V_MAX)
    assert (cen.method, cen.status, cen.iterations) == (tri.METHOD_CENTROID, tri.STATUS_OK, 0)
    assert _in_box(cen.x, cen.y, CORNERS)
    assert cen.accuracy >= tri.CENTROID_MIN_ACCURACY


@pytest.mark.parametrize(
    ("anchors", "truth"),
    [
        pytest.param(CORNERS, (12.37, 10.21), id="corners-just-outside-a-corner"),
        pytest.param(GRID_12, (18.37, 10.21), id="grid-just-outside-a-corner"),
        pytest.param(CORNERS, (-0.3, 0.4), id="corners-beside-an-anchor"),
        pytest.param(CORNERS, (11.6, 9.5), id="corners-inside-near-an-anchor"),
        pytest.param(GRID_12, (11.6, -0.3), id="grid-edge-near-an-anchor"),
    ],
)
def test_exact_recovery_near_an_anchor(anchors, truth):
    """
    Noise-free ranges near an anchor or just outside the hull: LM must not stop short.

    LM used to call any step shorter than 5 cm convergence, and stopped 0.6-0.9 m
    short here with status ok.
    """
    fix = tri.solve(_obs(anchors, *truth), n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    assert (fix.method, fix.status) == (tri.METHOD_LSQ, tri.STATUS_OK)
    assert math.hypot(fix.x - truth[0], fix.y - truth[1]) < 0.05


@pytest.mark.parametrize(("anchors", "truth"), [(GRID_12, (18.37, 10.21)), (CORNERS, (-0.3, 0.4))])
def test_lm_refine_from_the_centroid_does_not_stop_at_the_ring_saddle(anchors, truth):
    """From the centroid, LM reaches the inner side of the ring round the near anchor, a saddle; it must go on."""
    obs = _obs(anchors, *truth)
    cx, cy, _ = tri.weighted_centroid(obs, V_MAX)
    res = tri.lm_refine(obs, (cx, cy), n_att=N_ATT, sigma0=tri.SIGMA0_DB, v_max=V_MAX)
    assert res.converged
    assert math.hypot(res.x - truth[0], res.y - truth[1]) < 0.05


def test_lm_refine_escapes_a_symmetric_saddle():
    """
    Symmetrically inconsistent ranges make the centre a saddle with zero gradient.

    LM used to report it as converged after one iteration; it must find one of
    the two (mirror-image) minima instead.
    """
    anchors = [*CORNERS, (6.0, 0.0), (6.0, 10.0)]
    obs = _obs(anchors, 6.0, 5.0, scale=[2.5, 0.4, 2.5, 0.4, 1.0, 1.0])
    res = tri.lm_refine(obs, (6.0, 5.0), n_att=N_ATT, sigma0=tri.SIGMA0_DB, v_max=V_MAX)
    assert res.converged
    assert res.cost < res.start_cost - 0.1
    assert math.hypot(res.x - 6.0, res.y - 5.0) > 1.0


def test_convergence_needs_a_small_gauss_newton_step_and_decrement():
    # Zero gradient: at the minimum.
    assert tri._near_minimum(2.0, 0.0, 2.0, 0.0, 0.0)
    # Tiny cost decrement, but the model puts the minimum 5 cm away (flat valley).
    assert tri._gn_step_length(1e-3, 0.0, 1.0, 5e-5, 0.0) == pytest.approx(0.05)
    assert tri._decrement(1e-3, 0.0, 1.0, 5e-5, 0.0) < tri.LM_DECREMENT_TOL
    assert not tri._near_minimum(1e-3, 0.0, 1.0, 5e-5, 0.0)
    # Minimum 1 mm away, but a large promised cost drop (very steep): not yet.
    assert tri._gn_step_length(1e4, 0.0, 1e4, 10.0, 0.0) == pytest.approx(1e-3)
    assert not tri._near_minimum(1e4, 0.0, 1e4, 10.0, 0.0)
    # Singular normal matrix: never converged.
    assert tri._gn_step_length(0.0, 0.0, 0.0, 1.0, 0.0) == math.inf
    assert not tri._near_minimum(0.0, 0.0, 0.0, 0.0, 0.0)


def test_three_anchors_never_use_lsq():
    """LM needs at least 4 anchors; with 3 the centroid is returned even when asked for lsq."""
    obs = _obs(CORNERS[:3], 8.0, 3.0)
    fix = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    assert (fix.method, fix.status, fix.n, fix.iterations) == (tri.METHOD_CENTROID, tri.STATUS_OK, 3, 0)


def test_invalid_attenuation_skips_lsq():
    obs = _obs(CORNERS, 4.0, 4.0)
    fix = tri.solve(obs, n_att=0, v_max=V_MAX, use_lsq=True)
    assert fix.method == tri.METHOD_CENTROID


# --- noise regression bars ------------------------------------------------------------------


def test_lognormal_noise_regression_bars():
    """sigma = 6 dB, 500 trials in the 4-corner layout. Regression bars, not accuracy claims."""
    rng = random.Random(0)
    err_lsq, err_cen = [], []
    for _ in range(500):
        px, py = rng.uniform(0, 12), rng.uniform(0, 10)
        obs = _noisy_obs(rng, CORNERS, px, py)
        lsq = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
        cen = tri.solve(obs, n_att=N_ATT, v_max=V_MAX)
        err_lsq.append(math.hypot(lsq.x - px, lsq.y - py))
        err_cen.append(math.hypot(cen.x - px, cen.y - py))
        assert _in_box(cen.x, cen.y, CORNERS)
        assert _in_box(lsq.x, lsq.y, CORNERS, tri.LM_BBOX_MARGIN)
    assert statistics.median(err_lsq) <= 2.5
    assert _p(err_cen, 0.9) <= 5.0


def test_many_anchors_with_a_few_bad_ranges():
    """A 12-anchor floor with two badly wrong ranges per solve: LM beats the centroid.

    This is the reference home's shape (3-5 scanners per room, a dozen per
    floor), where the Huber loss keeps a couple of bad proxies from dragging
    the fit.
    """
    rng = random.Random(7)
    err_lsq, err_cen, lsq_used = [], [], 0
    for _ in range(300):
        px, py = rng.uniform(0, 18), rng.uniform(0, 10)
        obs = _noisy_obs(rng, GRID_12, px, py, sigma_db=3.0)
        for i in rng.sample(range(len(obs)), 2):
            o = obs[i]
            obs[i] = Obs(o.x, o.y, o.d * rng.choice((3.0, 1 / 3)), o.age)
        lsq = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
        cen = tri.solve(obs, n_att=N_ATT, v_max=V_MAX)
        lsq_used += lsq.method == tri.METHOD_LSQ
        err_lsq.append(math.hypot(lsq.x - px, lsq.y - py))
        err_cen.append(math.hypot(cen.x - px, cen.y - py))
    assert lsq_used >= 0.9 * 300
    assert statistics.median(err_lsq) < statistics.median(err_cen)
    assert statistics.median(err_lsq) <= 1.5
    assert _p(err_lsq, 0.9) <= 4.0


def test_many_anchors_exact_and_cheap():
    """16 anchors recover exactly, and a solve stays well under a millisecond-scale budget."""
    anchors = [(float(x), float(y)) for x in (0, 5, 10, 15) for y in (0, 4, 8, 12)]
    obs = _obs(anchors, 7.3, 5.1)
    start = time.perf_counter()
    for _ in range(50):
        fix = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    per_solve = (time.perf_counter() - start) / 50
    assert fix.method == tri.METHOD_LSQ
    assert fix.n == 16
    assert math.hypot(fix.x - 7.3, fix.y - 5.1) <= 0.05
    assert per_solve < 0.01  # generous: about 0.1 ms on a laptop


# --- gating ---------------------------------------------------------------------------------


def test_two_anchors_are_insufficient():
    fix = tri.solve(_obs(CORNERS[:2], 5.0, 5.0), n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    assert fix == Fix(None, None, None, 2, tri.METHOD_NONE, tri.STATUS_INSUFFICIENT)


def test_no_anchors_does_not_raise():
    assert tri.solve([], n_att=N_ATT, v_max=V_MAX) == Fix(None, None, None, 0, tri.METHOD_NONE, tri.STATUS_INSUFFICIENT)
    # min_anchors=0 must still not divide by zero.
    assert tri.solve([], n_att=N_ATT, v_max=V_MAX, min_anchors=0).status == tri.STATUS_INSUFFICIENT


def test_unusable_observations_are_dropped():
    good = _obs(CORNERS[:3], 4.0, 4.0)
    bad = [
        Obs(math.nan, 0.0, 1.0, 0.0),
        Obs(0.0, math.inf, 1.0, 0.0),
        Obs(1.0, 1.0, -1.0, 0.0),
        Obs(1.0, 1.0, math.nan, 0.0),
        Obs(1.0, 1.0, 2.0, math.nan),
        Obs(1.0, 1.0, 2.0, 0.0, weight_mult=0.0),
        Obs(1.0, 1.0, 2.0, 0.0, weight_mult=math.inf),
    ]
    fix = tri.solve(good[:2] + bad, n_att=N_ATT, v_max=V_MAX)
    assert (fix.n, fix.status) == (2, tri.STATUS_INSUFFICIENT)
    fix = tri.solve(good + bad, n_att=N_ATT, v_max=V_MAX)
    assert (fix.n, fix.status) == (3, tri.STATUS_OK)


def test_min_anchors_is_respected():
    obs = _obs(CORNERS, 4.0, 4.0)
    assert tri.solve(obs, n_att=N_ATT, v_max=V_MAX, min_anchors=5).status == tri.STATUS_INSUFFICIENT


@pytest.mark.parametrize(
    "anchors",
    [
        [(0.0, 0.0), (5.0, 0.0), (10.0, 0.0), (15.0, 0.0)],  # a hallway
        [(0.0, 0.0), (5.0, 0.4), (10.0, -0.3), (15.0, 0.2)],  # nearly a line
        [(2.0, 2.0), (2.0, 2.0), (2.0, 2.0)],  # one spot
    ],
)
def test_collinear_anchors(anchors):
    """Collinear anchors give a centroid with inflated accuracy and never try LM."""
    obs = _obs(anchors, 6.0, 3.0)
    fix = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    assert (fix.method, fix.status, fix.iterations) == (tri.METHOD_CENTROID, tri.STATUS_COLLINEAR, 0)
    _, hi = tri.anchor_spread(obs)
    assert fix.accuracy >= math.sqrt(hi) / 2
    assert fix.accuracy >= tri.CENTROID_MIN_ACCURACY
    assert _in_box(fix.x, fix.y, anchors)


def test_anchor_spread():
    lo, hi = tri.anchor_spread([Obs(0, 0, 1, 0), Obs(4, 0, 1, 0), Obs(4, 2, 1, 0), Obs(0, 2, 1, 0)])
    assert lo == pytest.approx(1.0)  # half-height of the rectangle, squared
    assert hi == pytest.approx(4.0)
    assert tri.anchor_spread([]) == (0.0, 0.0)
    assert tri.anchor_spread([Obs(1, 1, 1, 0, weight_mult=0.0)]) == (0.0, 0.0)


# --- robustness -----------------------------------------------------------------------------


@pytest.mark.parametrize("factor", [10.0, 0.1])
@pytest.mark.parametrize("truth", [(3.0, 3.0), (6.0, 5.0), (9.0, 8.0)])
def test_single_outlier_range(truth, factor):
    """One range off by 10x: the centroid stays in the hull; LM falls back or stays in the box."""
    anchors = [*CORNERS, (6.0, 0.0), (6.0, 10.0)]
    scale = [1.0] * len(anchors)
    scale[1] = factor
    obs = _obs(anchors, *truth, scale=scale)
    cen = tri.solve(obs, n_att=N_ATT, v_max=V_MAX)
    assert _in_box(cen.x, cen.y, anchors)
    lsq = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    assert lsq.method == tri.METHOD_CENTROID or _in_box(lsq.x, lsq.y, anchors, tri.LM_BBOX_MARGIN)


def test_huber_loss_limits_outlier_pull(monkeypatch):
    """With one range 10x too long, the Huber loss keeps LM nearer the truth than plain least squares."""
    anchors = [*CORNERS, (6.0, 0.0), (6.0, 10.0)]
    obs = _obs(anchors, 6.0, 5.0, scale=[1.0, 10.0, 1.0, 1.0, 1.0, 1.0])
    robust = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    monkeypatch.setattr(tri, "LM_HUBER_C", math.inf)
    plain = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    assert robust.method == plain.method == tri.METHOD_LSQ
    assert math.hypot(robust.x - 6.0, robust.y - 5.0) < 0.5 * math.hypot(plain.x - 6.0, plain.y - 5.0)


@pytest.mark.parametrize("truth", [(0.0, 0.0), (12.0, 10.0), (12.0, 0.0)])
def test_zero_range_and_on_anchor(truth):
    """A device on an anchor (d = 0) must not divide by zero anywhere."""
    obs = _obs(CORNERS, *truth)
    for use_lsq in (False, True):
        fix = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=use_lsq)
        assert fix.status == tri.STATUS_OK
        assert all(math.isfinite(v) for v in (fix.x, fix.y, fix.accuracy))
        assert math.hypot(fix.x - truth[0], fix.y - truth[1]) < (0.3 if use_lsq else 1.0)
    zero = [Obs(0, 0, 0.0, 0.0), Obs(12, 0, 0.0, 0.0), Obs(12, 10, 0.0, 0.0), Obs(0, 10, 0.0, 5.0)]
    fix = tri.solve(zero, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    assert all(math.isfinite(v) for v in (fix.x, fix.y, fix.accuracy))


def test_stale_observations_weigh_less():
    fresh = Obs(0, 0, 4.0, 0.0)
    stale = Obs(0, 0, 4.0, 10.0)
    assert tri._centroid_weight(stale, V_MAX) < tri._centroid_weight(fresh, V_MAX)
    # Without velocity, age is irrelevant.
    assert tri._centroid_weight(stale, 0.0) == tri._centroid_weight(fresh, 0.0)

    # Device near anchor 0, but anchor 0's reading is old: the fix moves away from it.
    truth = (2.0, 2.0)
    obs = _obs(CORNERS, *truth)
    aged = [Obs(o.x, o.y, o.d, 20.0) if i == 0 else o for i, o in enumerate(obs)]
    now = tri.solve(obs, n_att=N_ATT, v_max=V_MAX)
    old = tri.solve(aged, n_att=N_ATT, v_max=V_MAX)
    assert math.hypot(old.x, old.y) > math.hypot(now.x, now.y)
    # LM fits the (here consistent) ranges wherever they agree, so age does not
    # move it off the truth, but the stale anchor's lower weight widens the radius.
    now = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    old = tri.solve(aged, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    assert now.method == old.method == tri.METHOD_LSQ
    assert math.hypot(now.x - 2, now.y - 2) < 0.05
    assert math.hypot(old.x - 2, old.y - 2) < 0.05
    assert old.accuracy > now.accuracy

    # With a wrong stale range, the LM fit trusts the fresh anchors.
    scale = [3.0, 1.0, 1.0, 1.0]
    wrong = _obs(CORNERS, *truth, scale=scale)
    wrong_fresh = tri.solve(wrong, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    wrong_stale = tri.solve(
        [Obs(o.x, o.y, o.d, 20.0) if i == 0 else o for i, o in enumerate(wrong)],
        n_att=N_ATT,
        v_max=V_MAX,
        use_lsq=True,
    )
    assert math.hypot(wrong_stale.x - 2, wrong_stale.y - 2) < math.hypot(wrong_fresh.x - 2, wrong_fresh.y - 2)


def test_weight_mult_scales_influence():
    obs = _obs(CORNERS, 3.0, 3.0)
    base = tri.solve(obs, n_att=N_ATT, v_max=V_MAX)
    damped = tri.solve(
        [Obs(o.x, o.y, o.d, o.age, 0.5) if i == 0 else o for i, o in enumerate(obs)], n_att=N_ATT, v_max=V_MAX
    )
    assert math.hypot(damped.x, damped.y) > math.hypot(base.x, base.y)


# --- LM behaviour ---------------------------------------------------------------------------


def test_warm_start_converges_fast():
    """A device walking 0.3 m per solve: warm-starting from the last fix converges in <= 4 iterations."""
    rng = random.Random(42)
    px, py = 2.0, 2.0
    prev = tri.solve(_noisy_obs(rng, GRID_12, px, py, sigma_db=1.0), n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    warm_total = cold_total = 0
    for _ in range(40):
        px, py = px + 0.3, py + 0.15
        obs = _noisy_obs(rng, GRID_12, px, py, sigma_db=1.0)
        cold = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
        warm = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=True, prev=prev)
        assert warm.method == tri.METHOD_LSQ
        assert warm.iterations <= 4
        assert math.hypot(warm.x - cold.x, warm.y - cold.y) < 0.1
        warm_total += warm.iterations
        cold_total += cold.iterations
        prev = warm
    assert warm_total < cold_total


def test_warm_start_forms():
    obs = _obs(CORNERS, 5.0, 6.0)
    cold = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    for prev in (
        (5.0, 6.0),
        Fix(5.0, 6.0, 1.0, 4, tri.METHOD_LSQ, tri.STATUS_OK),
        Fix(None, None, None, 0, tri.METHOD_NONE, tri.STATUS_INSUFFICIENT),  # ignored
        (math.nan, 1.0),  # ignored
        (500.0, 500.0),  # far away and costlier than the centroid: ignored (the box rule has its own test)
    ):
        warm = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=True, prev=prev)
        assert warm.method == tri.METHOD_LSQ
        assert math.hypot(warm.x - 5.0, warm.y - 6.0) <= 0.05
        assert warm.iterations <= cold.iterations
    on_target = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=True, prev=(5.0, 6.0))
    assert on_target.iterations == 1


def test_not_converged_falls_back_to_centroid(monkeypatch):
    obs = _obs(CORNERS, 2.0, 7.0)
    monkeypatch.setattr(tri, "LM_MAX_ITER", 1)
    fix = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    cen = tri.solve(obs, n_att=N_ATT, v_max=V_MAX)
    # One capped run from the centroid, then one capped retry from the ring.
    assert (fix.method, fix.status, fix.iterations) == (tri.METHOD_CENTROID, tri.STATUS_NOT_CONVERGED, 2)
    assert (fix.x, fix.y, fix.accuracy) == (cen.x, cen.y, cen.accuracy)


def test_lsq_outside_the_box_falls_back_to_centroid():
    """Ranges consistent with a spot far outside the anchors: LM goes there, the centroid is kept."""
    obs = _obs(CORNERS, 16.0, 5.0)
    res = tri.lm_refine(obs, (10.0, 5.0), n_att=N_ATT, sigma0=tri.SIGMA0_DB, v_max=V_MAX)
    assert res.converged
    assert not _in_box(res.x, res.y, CORNERS, tri.LM_BBOX_MARGIN)
    fix = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    cen = tri.solve(obs, n_att=N_ATT, v_max=V_MAX)
    assert (fix.method, fix.status) == (tri.METHOD_CENTROID, tri.STATUS_OK)
    assert fix.iterations > 0
    assert (fix.x, fix.y, fix.accuracy) == (cen.x, cen.y, cen.accuracy)


def test_lm_accuracy_grows_when_ranges_disagree():
    """Ranges that no single point explains well give a wider accuracy radius."""
    anchors = [*CORNERS, (6.0, 0.0), (6.0, 10.0)]
    clean = tri.solve(_obs(anchors, 6.0, 5.0), n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    messy = tri.solve(
        _obs(anchors, 6.0, 5.0, scale=[2.5, 0.4, 2.5, 0.4, 1.0, 1.0]), n_att=N_ATT, v_max=V_MAX, use_lsq=True
    )
    assert clean.method == messy.method == tri.METHOD_LSQ
    # The centre is a saddle here (see test_lm_refine_escapes_a_symmetric_saddle);
    # at the true minimum the inflation is about 1.4x.
    assert messy.accuracy > 1.3 * clean.accuracy


def test_lm_refine_with_non_finite_start():
    res = tri.lm_refine(_obs(CORNERS, 3.0, 3.0), (math.nan, math.nan), n_att=N_ATT, sigma0=tri.SIGMA0_DB, v_max=V_MAX)
    assert not res.converged
    assert res.accuracy is None


def test_lm_accuracy_shrinks_with_more_anchors():
    few = tri.solve(_obs(CORNERS, 6.0, 5.0), n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    many = tri.solve(
        _obs([*CORNERS, (6.0, 0.0), (6.0, 10.0), (0.0, 5.0), (12.0, 5.0)], 6.0, 5.0),
        n_att=N_ATT,
        v_max=V_MAX,
        use_lsq=True,
    )
    assert many.accuracy < few.accuracy


@pytest.mark.parametrize(
    "obs",
    [
        pytest.param([Obs(x, y, 1e200, 0.0) for x, y in CORNERS], id="huge-ranges"),
        pytest.param([Obs(x, y, 3.0, 1e300) for x, y in CORNERS], id="huge-ages"),
        pytest.param([Obs(x, y, 3.0, 0.0, weight_mult=1e308) for x, y in CORNERS], id="huge-weights"),
        pytest.param([Obs(x * 1e300, y * 1e300, 3.0, 0.0) for x, y in CORNERS], id="huge-coordinates"),
    ],
)
@pytest.mark.parametrize("use_lsq", [False, True])
def test_extreme_finite_inputs_give_no_fix(obs, use_lsq):
    """Finite but extreme inputs used to divide by zero, or return inf/NaN as a fix."""
    assert tri.weighted_centroid(obs, V_MAX) is None
    fix = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=use_lsq)
    assert fix == Fix(None, None, None, 4, tri.METHOD_NONE, tri.STATUS_INSUFFICIENT)


def test_extreme_input_among_good_ones_stays_finite():
    obs = [*_obs(CORNERS[1:], 6.0, 5.0), Obs(1e200, 0.0, 1e200, 0.0)]
    for use_lsq in (False, True):
        fix = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=use_lsq)
        assert all(math.isfinite(v) for v in (fix.x, fix.y, fix.accuracy))


def test_solve_never_raises(monkeypatch):
    """A solve runs for every device on every update: an arithmetic error is no fix, not a crash."""

    def boom(*_args, **_kwargs):
        raise OverflowError

    monkeypatch.setattr(tri, "weighted_centroid", boom)
    fix = tri.solve(_obs(CORNERS, 3.0, 3.0), n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    assert fix == Fix(None, None, None, 4, tri.METHOD_NONE, tri.STATUS_INSUFFICIENT)


@pytest.mark.parametrize(
    "prev",
    [
        (None, None),
        (1.0, None),
        ("a", "b"),
        (1.0,),
        (1.0, 2.0, 3.0),
        (True, False),
        object(),
        5.0,
        Fix(math.inf, 1.0, None, 0, tri.METHOD_NONE, tri.STATUS_INSUFFICIENT),
    ],
)
def test_bad_warm_start_is_ignored(prev):
    """A malformed prev used to raise TypeError, or throw the fix away; it is just no warm start."""
    obs = _obs(CORNERS, 5.0, 6.0)
    cold = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    assert tri._prev_xy(prev) is None
    assert tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=True, prev=prev) == cold


def test_prev_xy_accepts_numbers():
    assert tri._prev_xy((1, 2)) == (1.0, 2.0)
    assert tri._prev_xy([1.5, "2.5"]) == (1.5, 2.5)
    assert tri._prev_xy(Fix(3.0, 4.0, 1.0, 4, tri.METHOD_LSQ, tri.STATUS_OK)) == (3.0, 4.0)


@pytest.mark.parametrize(
    "bad",
    [
        Obs(None, 0.0, 1.0, 0.0),  # type: ignore[arg-type]
        Obs(0.0, None, 1.0, 0.0),  # type: ignore[arg-type]
        Obs(0.0, 0.0, None, 0.0),  # type: ignore[arg-type]
        Obs(0.0, 0.0, 1.0, None),  # type: ignore[arg-type]
        Obs(0.0, 0.0, 1.0, 0.0, None),  # type: ignore[arg-type]
        Obs("1", 0.0, 1.0, 0.0),  # type: ignore[arg-type]
        Obs(10**400, 0.0, 1.0, 0.0),
        None,
        (1.0, 2.0, 3.0, 0.0),
    ],
)
def test_malformed_observations_are_dropped(bad):
    """An Obs holding None (or not an Obs at all) used to raise TypeError from the up-front filter."""
    good = _obs(CORNERS, 4.0, 4.0)
    for use_lsq in (False, True):
        assert tri.solve([*good, bad], n_att=N_ATT, v_max=V_MAX, use_lsq=use_lsq) == tri.solve(
            good, n_att=N_ATT, v_max=V_MAX, use_lsq=use_lsq
        )
    assert tri.solve([*good[:2], bad], n_att=N_ATT, v_max=V_MAX).status == tri.STATUS_INSUFFICIENT


@pytest.mark.parametrize("obs", [None, 5, iter([])])
def test_observations_that_are_not_a_list(obs):
    assert tri.solve(obs, n_att=N_ATT, v_max=V_MAX) == Fix(
        None, None, None, 0, tri.METHOD_NONE, tri.STATUS_INSUFFICIENT
    )


@pytest.mark.parametrize("error", [OverflowError, ValueError, TypeError, ZeroDivisionError])
def test_lm_stage_error_keeps_the_centroid(monkeypatch, error):
    """An error while refining used to throw the valid centroid away as insufficient_anchors."""
    obs = _obs(CORNERS, 3.0, 4.0)
    cen = tri.solve(obs, n_att=N_ATT, v_max=V_MAX)

    def boom(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(tri, "_lm_run", boom)
    fix = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    assert fix == Fix(cen.x, cen.y, cen.accuracy, 4, tri.METHOD_CENTROID, tri.STATUS_NOT_CONVERGED)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"n_att": None},
        {"n_att": "3"},
        {"sigma0": None},
    ],
)
def test_bad_lm_parameters_keep_the_centroid(kwargs):
    obs = _obs(CORNERS, 3.0, 4.0)
    cen = tri.solve(obs, n_att=N_ATT, v_max=V_MAX)
    fix = tri.solve(obs, **({"n_att": N_ATT, "v_max": V_MAX, "use_lsq": True} | kwargs))
    assert (fix.x, fix.y, fix.accuracy, fix.method) == (cen.x, cen.y, cen.accuracy, tri.METHOD_CENTROID)
    assert fix.status == tri.STATUS_NOT_CONVERGED


@pytest.mark.parametrize("kwargs", [{"v_max": None}, {"min_anchors": None}])
def test_bad_centroid_parameters_give_no_fix(kwargs):
    fix = tri.solve(_obs(CORNERS, 3.0, 4.0), **({"n_att": N_ATT, "v_max": V_MAX, "use_lsq": True} | kwargs))
    assert fix == Fix(None, None, None, 4, tri.METHOD_NONE, tri.STATUS_INSUFFICIENT)


# --- LM starts ------------------------------------------------------------------------------


def _spy_lm_runs(monkeypatch):
    runs = []
    real = tri._lm_run

    def spy(model, x0, max_iter):
        res = real(model, x0, max_iter)
        runs.append((x0, res))
        return res

    monkeypatch.setattr(tri, "_lm_run", spy)
    return runs


def test_no_ring_start_when_the_first_run_converges(monkeypatch):
    """Ring starts slightly worsened noisy accuracy; they are only a retry."""
    runs = _spy_lm_runs(monkeypatch)
    truth = (11.6, 9.5)  # near an anchor, where a ring start would have cost less than the centroid
    obs = _obs(CORNERS, *truth)
    fix = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    cx, cy, _ = tri.weighted_centroid(obs, V_MAX)
    assert [x0 for x0, _res in runs] == [(cx, cy)]
    assert fix.iterations == runs[0][1].iterations
    assert math.hypot(fix.x - truth[0], fix.y - truth[1]) < 0.05


def test_grid_noise_regression_bars():
    """
    sigma = 6 dB on the 12-anchor grid, seeds 0-5. Starting every solve from the
    cheapest ring point (rather than only retrying from it) measured mean 1.526 m,
    p90 2.883 m here; starting from the centroid gives 1.490 m and 2.768 m.
    """
    errors = []
    for seed in range(6):
        rng = random.Random(seed)
        for _ in range(300):
            px, py = rng.uniform(0, 18), rng.uniform(0, 10)
            fix = tri.solve(_noisy_obs(rng, GRID_12, px, py), n_att=N_ATT, v_max=V_MAX, use_lsq=True)
            errors.append(math.hypot(fix.x - px, fix.y - py))
    assert statistics.mean(errors) <= 1.51
    assert _p(errors, 0.9) <= 2.83


def test_ring_start_is_the_retry_when_the_first_run_does_not_converge(monkeypatch):
    """Just outside a corner, LM from the centroid crawls round the near anchor's ring; the ring start gets there."""
    runs = _spy_lm_runs(monkeypatch)
    truth = (12.37, 10.21)
    fix = tri.solve(_obs(CORNERS, *truth), n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    assert len(runs) == 2
    (_, first), (ring_x0, retry) = runs
    assert not first.converged
    assert retry.converged
    assert math.hypot(ring_x0[0] - 12.0, ring_x0[1] - 10.0) == pytest.approx(math.hypot(0.37, 0.21))
    assert (fix.method, fix.status, fix.iterations) == (
        tri.METHOD_LSQ,
        tri.STATUS_OK,
        first.iterations + retry.iterations,
    )
    assert math.hypot(fix.x - truth[0], fix.y - truth[1]) < 0.05


def test_a_converged_run_is_never_at_a_saddle(monkeypatch):
    """
    LM reports convergence only where the true Hessian has no negative
    curvature, so a converged run needs no saddle check and no ring retry.
    """
    anchors = [*CORNERS, (6.0, 0.0), (6.0, 10.0)]
    obs = _obs(anchors, 6.0, 5.0, scale=[2.5, 0.4, 2.5, 0.4, 1.0, 1.0])
    model = tri._LogModel(obs, N_ATT, tri.SIGMA0_DB, V_MAX)
    assert tri._sym2_eig(*model.hessian(6.0, 5.0))[0] < 0  # (6, 5) is a saddle
    runs = _spy_lm_runs(monkeypatch)
    fix = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    assert len(runs) == 1  # started at the saddle (the centroid), and not retried
    assert runs[0][0] == pytest.approx((6.0, 5.0))
    res = runs[0][1]
    assert res.converged
    assert tri._sym2_eig(*model.hessian(res.x, res.y))[0] >= 0
    assert (fix.method, fix.iterations) == (tri.METHOD_LSQ, res.iterations)

    # The same holds for every converged run over noisy solves.
    real = tri._lm_run
    curvature = []

    def spy(model, x0, max_iter):
        res = real(model, x0, max_iter)
        if res.converged:
            curvature.append(tri._sym2_eig(*model.hessian(res.x, res.y))[0])
        return res

    monkeypatch.setattr(tri, "_lm_run", spy)
    rng = random.Random(0)
    for layout in (CORNERS, GRID_12):
        for _ in range(100):
            noisy = _noisy_obs(rng, layout, rng.uniform(0, 18), rng.uniform(0, 10))
            tri.solve(noisy, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    assert len(curvature) > 150
    assert all(lo >= 0 for lo in curvature)


# --- saddle escape directions ---------------------------------------------------------------


def test_escape_saddle_along_either_axis():
    """
    The symmetric saddle and its mirror image (x and y swapped) take the two
    eigenvector formulas; each escape is the other's mirror image.
    """
    anchors = [*CORNERS, (6.0, 0.0), (6.0, 10.0)]
    scale = [2.5, 0.4, 2.5, 0.4, 1.0, 1.0]
    model = tri._LogModel(_obs(anchors, 6.0, 5.0, scale=scale), N_ATT, tri.SIGMA0_DB, V_MAX)
    mirrored = tri._LogModel(_obs([(y, x) for x, y in anchors], 5.0, 6.0, scale=scale), N_ATT, tri.SIGMA0_DB, V_MAX)
    ha, _hb, hc = model.hessian(6.0, 5.0)
    assert ha < hc  # so the two layouts take different branches
    escape = model.escape_saddle(6.0, 5.0, model.cost(6.0, 5.0))
    escape_mirrored = mirrored.escape_saddle(5.0, 6.0, mirrored.cost(5.0, 6.0))
    assert escape is not None
    assert escape_mirrored is not None
    assert escape_mirrored == pytest.approx((escape[1], escape[0]))
    assert model.cost(*escape) < model.cost(6.0, 5.0)


def test_escape_saddle_with_isotropic_negative_curvature(monkeypatch):
    """With H = lo I every direction is equally negative: the escape probes along x."""
    model = tri._LogModel(_obs(CORNERS, 3.0, 5.0), N_ATT, tri.SIGMA0_DB, V_MAX)
    monkeypatch.setattr(tri._LogModel, "hessian", lambda _self, _px, _py: (-1.0, 0.0, -1.0))
    escape = model.escape_saddle(6.0, 5.0, model.cost(6.0, 5.0))
    assert escape is not None
    assert escape[1] == 5.0
    assert escape[0] < 6.0  # toward the truth at x = 3
    # At a true minimum there is nothing to escape.
    monkeypatch.setattr(tri._LogModel, "hessian", lambda _self, _px, _py: (1.0, 0.0, 1.0))
    assert model.escape_saddle(6.0, 5.0, model.cost(6.0, 5.0)) is None


def test_results_are_frozen():
    fix = tri.solve(_obs(CORNERS, 1.0, 1.0), n_att=N_ATT, v_max=V_MAX)
    with pytest.raises(AttributeError):
        fix.x = 3.0  # type: ignore[misc]
    with pytest.raises(AttributeError):
        Obs(0, 0, 1, 0).d = 2  # type: ignore[misc]


# --- display smoothing ----------------------------------------------------------------------


def test_smooth_ema():
    state = tri.smooth(None, 10.0, 0.0, 100.0, "ground")
    assert state == SmoothState(10.0, 0.0, 100.0, "ground")
    state = tri.smooth(state, 0.0, 10.0, 101.0, "ground")
    assert state.x == pytest.approx(0.65 * 10.0)
    assert state.y == pytest.approx(0.35 * 10.0)
    assert state.stamp == 101.0
    # Repeated identical fixes converge on the fix.
    for i in range(30):
        state = tri.smooth(state, 0.0, 10.0, 102.0 + i, "ground")
    assert state.x == pytest.approx(0.0, abs=1e-4)
    assert state.y == pytest.approx(10.0, abs=1e-4)


@pytest.mark.parametrize(
    ("stamp", "floor"),
    [
        (131.0, "ground"),  # more than 30 s since the last fix
        (101.0, "upstairs"),  # floor changed
        (101.0, None),  # floor lost
        (99.0, "ground"),  # clock went backwards
    ],
)
def test_smooth_resets(stamp, floor):
    state = SmoothState(10.0, 10.0, 100.0, "ground")
    assert tri.smooth(state, 0.0, 0.0, stamp, floor) == SmoothState(0.0, 0.0, stamp, floor)


def test_smooth_keeps_state_at_the_gap_limit():
    state = SmoothState(10.0, 10.0, 100.0, None)
    out = tri.smooth(state, 0.0, 0.0, 130.0, None, alpha=0.5)
    assert (out.x, out.y) == (5.0, 5.0)


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_smooth_never_carries_non_finite_values(bad):
    state = SmoothState(1.0, 2.0, 100.0, "ground")
    # A non-finite fix or stamp leaves the state alone.
    assert tri.smooth(state, bad, 0.0, 101.0, "ground") is state
    assert tri.smooth(state, 0.0, bad, 101.0, "ground") is state
    assert tri.smooth(state, 0.0, 0.0, bad, "ground") is state
    assert tri.smooth(None, bad, 0.0, 101.0, "ground") is None
    # A corrupt previous state is dropped, not blended.
    corrupt = SmoothState(bad, 2.0, 100.0, "ground")
    assert tri.smooth(corrupt, 3.0, 4.0, 101.0, "ground") == SmoothState(3.0, 4.0, 101.0, "ground")
    corrupt = SmoothState(1.0, 2.0, bad, "ground")
    assert tri.smooth(corrupt, 3.0, 4.0, 101.0, "ground") == SmoothState(3.0, 4.0, 101.0, "ground")


def test_smooth_restarts_when_the_blend_overflows():
    state = SmoothState(-1e308, 0.0, 100.0, None)
    out = tri.smooth(state, 1e308, 0.0, 101.0, None, alpha=2.0)
    assert out == SmoothState(1e308, 0.0, 101.0, None)


def test_decrement_of_a_singular_matrix_is_infinite():
    assert tri._decrement(0.0, 0.0, 0.0, 1.0, 1.0) == math.inf
    assert tri._decrement(2.0, 0.0, 2.0, 2.0, 0.0) == pytest.approx(1.0)


# --- acceptance gates and pinned values (each kills a mutant that survived the suite) ----------


def test_converged_retry_costlier_than_the_centroid_is_not_accepted(monkeypatch):
    """The ring retry can start (and converge) above the centroid's cost: "no worse than the centroid" must hold."""
    obs = _obs(CORNERS, 3.0, 4.0)
    cen = tri.solve(obs, n_att=N_ATT, v_max=V_MAX)
    model = tri._LogModel(obs, N_ATT, tri.SIGMA0_DB, V_MAX)
    centroid_cost = model.cost(cen.x, cen.y)
    runs = iter(
        [
            tri.LMResult(cen.x, cen.y, centroid_cost, centroid_cost, False, 20, None),  # first run: not converged
            tri.LMResult(6.0, 5.0, centroid_cost + 1.0, centroid_cost + 2.0, True, 7, 1.0),  # retry: worse
        ]
    )
    monkeypatch.setattr(tri, "_lm_run", lambda *_args: next(runs))
    fix = tri.solve(obs, n_att=N_ATT, v_max=V_MAX, use_lsq=True)
    assert (fix.method, fix.status, fix.iterations) == (tri.METHOD_CENTROID, tri.STATUS_OK, 27)
    assert (fix.x, fix.y, fix.accuracy) == (cen.x, cen.y, cen.accuracy)


def _start_setup(truth):
    obs = _obs(CORNERS, *truth)
    model = tri._LogModel(obs, N_ATT, tri.SIGMA0_DB, V_MAX)
    cen = tri.weighted_centroid(obs, V_MAX)
    box = tri._bbox(obs, tri.LM_BBOX_MARGIN)
    return model, (cen[0], cen[1]), model.cost(cen[0], cen[1]), box


def test_warm_start_outside_the_box_is_ignored_even_when_cheaper():
    """Ranges consistent with a spot beyond the box: a prev there beats the centroid's cost, but is not used."""
    model, centroid, centroid_cost, box = _start_setup((16.0, 5.0))
    prev = (16.0, 5.0)
    assert not tri._inside(*prev, box)
    assert model.cost(*prev) < centroid_cost, "the cost check alone would let it through"
    assert tri._lm_start(model, centroid=centroid, centroid_cost=centroid_cost, prev=prev, box=box) == centroid


def test_warm_start_costlier_than_the_centroid_is_ignored():
    model, centroid, centroid_cost, box = _start_setup((3.0, 4.0))
    far = (11.5, 9.5)  # inside the box, far from the spot
    assert tri._inside(*far, box)
    assert model.cost(*far) > centroid_cost
    assert tri._lm_start(model, centroid=centroid, centroid_cost=centroid_cost, prev=far, box=box) == centroid
    near = (3.1, 4.1)
    assert model.cost(*near) < centroid_cost
    assert tri._lm_start(model, centroid=centroid, centroid_cost=centroid_cost, prev=near, box=box) == near


def test_hessian_matches_finite_differences_beyond_the_huber_threshold():
    """The true Hessian, including the Huber tail's curvature term, against central differences of the cost."""
    anchors = [*CORNERS, (6.0, 0.0)]
    obs = _obs(anchors, 4.0, 3.0, scale=[1.0, 1.0, 1.0, 1.0, 4.0])  # the last range is far off
    model = tri._LogModel(obs, N_ATT, tri.SIGMA0_DB, V_MAX)
    px, py = 4.0, 3.0
    zs = []
    for o, sw in zip(obs, model.sw, strict=True):
        r = model.half_k * (math.log((px - o.x) ** 2 + (py - o.y) ** 2 + model.eps2) - math.log(o.d**2 + model.eps2))
        zs.append(abs(r * sw))
    assert zs[-1] > 1.5 * model.c, "one residual must be well into the Huber tail"
    assert all(z < 0.8 * model.c for z in zs[:-1]), "and the others well inside it"
    h = 1e-4
    f = model.cost
    fd_xx = (f(px + h, py) - 2 * f(px, py) + f(px - h, py)) / h**2
    fd_yy = (f(px, py + h) - 2 * f(px, py) + f(px, py - h)) / h**2
    fd_xy = (f(px + h, py + h) - f(px + h, py - h) - f(px - h, py + h) + f(px - h, py - h)) / (4 * h * h)
    ha, hb, hc = model.hessian(px, py)
    assert ha == pytest.approx(fd_xx, rel=1e-3, abs=1e-4)
    assert hb == pytest.approx(fd_xy, rel=1e-3, abs=1e-4)
    assert hc == pytest.approx(fd_yy, rel=1e-3, abs=1e-4)


def test_lm_age_weighting_is_in_db():
    """An aged range's LM variance is sigma0^2 + (k v age / d)^2, with k = 10 n / ln 10 (dB per unit of ln d)."""
    obs = [Obs(0.0, 0.0, 2.0, 1.5), Obs(10.0, 0.0, 4.0, 0.0), Obs(0.0, 10.0, 0.2, 2.0, 0.5)]
    model = tri._LogModel(obs, N_ATT, tri.SIGMA0_DB, V_MAX)
    k = 10 * N_ATT / math.log(10)
    expected = [
        math.sqrt(1.0 / (tri.SIGMA0_DB**2 + (k * V_MAX * 1.5 / 2.0) ** 2)),
        1.0 / tri.SIGMA0_DB,
        math.sqrt(0.5 / (tri.SIGMA0_DB**2 + (k * V_MAX * 2.0 / tri.CENTROID_MIN_RANGE) ** 2)),
    ]
    assert model.sw == pytest.approx(expected, rel=1e-12)


def test_centroid_accuracy_is_the_weighted_rms_range_disagreement():
    """Four anchors at equal range 1 m: the centroid is the middle, and its accuracy the RMS disagreement."""
    obs = [Obs(x, y, 1.0, 0.0) for x, y in ((0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0))]
    cx, cy, accuracy = tri.weighted_centroid(obs, V_MAX)
    assert (cx, cy) == pytest.approx((5.0, 5.0))
    assert accuracy == pytest.approx(math.hypot(5.0, 5.0) - 1.0, rel=1e-12)
    # Below the floor the heuristic is floored at CENTROID_MIN_ACCURACY.
    close = [Obs(x, y, math.hypot(x - 1.0, y - 1.0), 0.0) for x, y in ((0.0, 0.0), (2.0, 0.0), (2.0, 2.0), (0.0, 2.0))]
    assert tri.weighted_centroid(close, V_MAX)[2] == tri.CENTROID_MIN_ACCURACY
