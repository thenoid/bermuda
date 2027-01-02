"""The calibration maths: fit attenuation and per-scanner offsets from spots with known positions."""

from __future__ import annotations

import math
import random
import statistics

import pytest

from custom_components.bermuda import calibration as cal
from custom_components.bermuda import trilateration as tri
from custom_components.bermuda.util import rssi_to_metres

REF_POWER = -59.0
TRUE_N = 2.6


def _layout(rng, count=12, floor="ground", width=20.0, depth=15.0, prefix="aa"):
    return {
        f"{prefix}:00:00:00:00:{i:02x}": cal.Placement(rng.uniform(0, width), rng.uniform(0, depth), floor)
        for i in range(count)
    }


def _capture(
    rng,
    x,
    y,
    placements,
    offsets,
    *,
    floor="ground",
    n=TRUE_N,
    ref_power=REF_POWER,
    samples=40,
    sample_sigma=4.0,
    pair_sigma=1.5,
    floor_loss=0.0,
    bias=None,
):
    """RSSI a device at (x, y) would produce: the log-distance model plus noise, raw (before the offset)."""
    rssi = {}
    for address, p in placements.items():
        d = max(math.hypot(x - p.x, y - p.y), cal.MIN_DISTANCE_M)
        mean = ref_power - 10 * n * math.log10(d) - offsets.get(address, 0.0) + rng.gauss(0, pair_sigma)
        if p.floor_id != floor:
            mean -= floor_loss
        if bias is not None:
            mean += bias.get(address, 0.0)
        rssi[address] = [round(mean + rng.gauss(0, sample_sigma)) for _ in range(samples)]
    return cal.CapturePoint(x, y, floor, REF_POWER, rssi)


def _spots(rng, placements, offsets, count=12, **kwargs):
    return [_capture(rng, rng.uniform(0, 20), rng.uniform(0, 15), placements, offsets, **kwargs) for _ in range(count)]


def _true_offsets(rng, placements, spread=6.0):
    return {address: rng.uniform(-spread, spread) for address in placements}


def test_model_distance_matches_bermuda():
    assert cal.model_distance(-70, -55, 3, 2.5) == pytest.approx(rssi_to_metres(-70 + 3, -55, 2.5))


def test_recovers_attenuation_and_offsets_from_noisy_captures():
    rng = random.Random(7)
    placements = _layout(rng)
    truth = _true_offsets(rng, placements)
    points = _spots(rng, placements, truth)

    result = cal.fit(points, placements, current_attenuation=3.5, current_offsets={})

    assert result.attenuation == pytest.approx(TRUE_N, abs=0.15)
    assert max(abs(result.offsets[a] - truth[a]) for a in placements) < 1.5
    assert result.residual_rms_db < result.residual_rms_current_db
    assert result.points == 12
    assert result.pairs == 12 * 12
    assert result.without_data == ()
    assert result.converged
    stats = result.scanners[next(iter(placements))]
    assert stats.spots == 12
    assert stats.samples == 12 * 40
    assert 2.5 < stats.sample_spread_db < 5.5  # the 4 dB sample noise
    assert stats.residual_max_db >= stats.residual_rms_db > 0


def test_fixed_attenuation_fits_offsets_only_and_one_spot_is_enough():
    rng = random.Random(3)
    placements = _layout(rng, count=6)
    truth = _true_offsets(rng, placements)
    points = [_capture(rng, 5, 5, placements, truth, pair_sigma=0.0)]

    with pytest.raises(cal.CalibrationError) as err:
        cal.fit(points, placements, current_attenuation=TRUE_N)
    assert err.value.code == cal.ERROR_TOO_FEW_POINTS

    result = cal.fit(points, placements, current_attenuation=TRUE_N, fit_attenuation=False, regularization=0)
    assert result.attenuation == TRUE_N
    assert not result.attenuation_fitted
    assert max(abs(result.offsets[a] - truth[a]) for a in placements) < 1.5


def test_robust_to_outlier_spots():
    rng = random.Random(11)
    placements = _layout(rng)
    truth = _true_offsets(rng, placements)
    # About one pair in eight is 15-25 dB weaker than the model (a body or an appliance in the way).
    points = []
    for _ in range(12):
        bias = {a: -rng.uniform(15, 25) for a in placements if rng.random() < 0.125}
        points.append(_capture(rng, rng.uniform(0, 20), rng.uniform(0, 15), placements, truth, bias=bias))

    robust = cal.fit(points, placements, current_attenuation=3.0)
    plain = cal.fit(points, placements, current_attenuation=3.0, huber_k=math.inf)

    # The outliers mostly land in the offsets (each scanner's level), where plain least squares suffers.
    assert abs(robust.attenuation - TRUE_N) < 0.25
    robust_offsets = sorted(abs(robust.offsets[a] - truth[a]) for a in placements)
    plain_offsets = sorted(abs(plain.offsets[a] - truth[a]) for a in placements)
    assert robust_offsets[len(placements) // 2] < 2.0
    assert sum(robust_offsets) < 0.7 * sum(plain_offsets)
    assert max(robust_offsets) < max(plain_offsets)


def test_regularisation_pulls_sparse_scanners_toward_their_current_offset():
    rng = random.Random(5)
    placements = _layout(rng, count=8)
    truth = _true_offsets(rng, placements, spread=2.0)
    lonely = "bb:00:00:00:00:01"
    placements[lonely] = cal.Placement(25.0, 7.0, "ground")
    truth[lonely] = 8.0
    points = _spots(rng, {k: v for k, v in placements.items() if k != lonely}, truth, count=8, pair_sigma=0.0)
    # The lonely scanner is heard at a single spot only.
    points.append(_capture(rng, 22.0, 7.0, placements, truth, pair_sigma=0.0))
    current = {lonely: 0.0}

    def lonely_offset(regularization):
        result = cal.fit(
            points, placements, current_attenuation=3.0, current_offsets=current, regularization=regularization
        )
        assert result.scanners[lonely].spots == 1
        return result.offsets[lonely]

    free = lonely_offset(1e-9)
    default = lonely_offset(cal.DEFAULT_REGULARIZATION)
    assert free == pytest.approx(truth[lonely], abs=1.5)
    assert 0.0 < default < free  # pulled part of the way back toward the current 0
    assert default > 0.6 * free

    # A very stiff prior keeps the offsets' differences as they are: every offset
    # moves by the same common shift, which the data still decides.
    stiff = cal.fit(points, placements, current_attenuation=3.0, current_offsets=current, regularization=1e6)
    changes = [stiff.offsets[a] - current.get(a, 0.0) for a in placements]
    assert max(changes) - min(changes) < 0.05
    assert stiff.common_shift_db == pytest.approx(changes[0], abs=0.05)

    result = cal.fit(points, placements, current_attenuation=3.0, current_offsets=current)
    assert any("only one spot" in w for w in result.warnings)


def test_scanners_without_data_keep_their_offsets_and_are_reported():
    rng = random.Random(9)
    placements = _layout(rng, count=6)
    truth = _true_offsets(rng, placements)
    points = _spots(rng, placements, truth, count=6)
    silent = "cc:00:00:00:00:01"
    placements[silent] = cal.Placement(1.0, 1.0, "ground")
    unplaced = "dd:00:00:00:00:01"
    points[0].rssi[unplaced] = [-70] * 10

    result = cal.fit(points, placements, current_attenuation=3.0, current_offsets={silent: 4.0})
    assert silent not in result.offsets
    assert result.without_data == (silent,)
    assert result.unplaced == (unplaced,)

    report = cal.calibrate(points, placements, current_attenuation=3.0, current_offsets={silent: 4.0})
    assert report.fit.without_data == (silent,)


def test_cross_floor_pairs_are_never_used():
    """Without heights the distance across floors is unknown, so cross-floor pairs are always left out."""
    rng = random.Random(13)
    ground = _layout(rng, count=8, floor="ground")
    upstairs = _layout(rng, count=8, floor="upstairs", prefix="ab")
    placements = ground | upstairs
    truth = _true_offsets(rng, placements, spread=3.0)
    # Spots on both floors; every cross-floor path loses another 15 dB through the floor.
    points = _spots(rng, placements, truth, count=8, floor="ground", floor_loss=15.0)
    points += _spots(rng, placements, truth, count=8, floor="upstairs", floor_loss=15.0)

    result = cal.fit(points, placements, current_attenuation=3.0)
    assert result.attenuation == pytest.approx(TRUE_N, abs=0.2)
    assert result.excluded_other_floor == 16 * 8
    assert result.pairs == 16 * 8
    assert any("different floors were not used" in w and "128" in w for w in result.warnings)
    # Exactly the fit of the same-floor data alone: the cross-floor samples change nothing.
    same_only = [
        cal.CapturePoint(
            p.x, p.y, p.floor_id, p.ref_power, {a: v for a, v in p.rssi.items() if placements[a].floor_id == p.floor_id}
        )
        for p in points
    ]
    alone = cal.fit(same_only, placements, current_attenuation=3.0)
    assert alone.excluded_other_floor == 0
    assert not any("different floors" in w for w in alone.warnings)
    assert (result.attenuation, result.offsets) == (alone.attenuation, alone.offsets)
    # The option to mix floors in is gone.
    with pytest.raises(TypeError):
        cal.fit(points, placements, current_attenuation=3.0, same_floor_only=False)  # type: ignore[call-arg]


def test_a_spot_right_above_a_scanner_is_not_a_half_metre_pair():
    """The review's probe: a spot directly above a basement scanner used to count as 0.5 m away."""
    placements = {"aa:01": cal.Placement(5.0, 5.0, "basement"), "aa:02": cal.Placement(1.0, 5.0, "first")}
    point = cal.CapturePoint(5.0, 5.0, "first", REF_POWER, {"aa:01": [-80.0] * 5, "aa:02": [-65.0] * 5})
    selection = cal.select_pairs([point], placements)
    assert [p.scanner for p in selection.pairs] == ["aa:02"]
    assert selection.other_floor == 1


def test_floorless_homes_match_none_to_none():
    rng = random.Random(17)
    placements = _layout(rng, count=6, floor=None)
    truth = _true_offsets(rng, placements)
    points = _spots(rng, placements, truth, count=6, floor=None)
    result = cal.fit(points, placements, current_attenuation=3.0)
    assert result.pairs == 36
    assert result.excluded_other_floor == 0


def test_insufficient_data_errors():
    rng = random.Random(19)
    placements = _layout(rng, count=5)
    truth = _true_offsets(rng, placements)

    with pytest.raises(cal.CalibrationError) as err:
        cal.fit([], placements, current_attenuation=3.0)
    assert err.value.code == cal.ERROR_NO_POINTS

    points = _spots(rng, placements, truth, count=3)
    with pytest.raises(cal.CalibrationError) as err:
        cal.fit(points, {}, current_attenuation=3.0)
    assert err.value.code == cal.ERROR_NO_PAIRS

    # Every pair has too few samples.
    few = _spots(rng, placements, truth, count=3, samples=2)
    with pytest.raises(cal.CalibrationError) as err:
        cal.fit(few, placements, current_attenuation=3.0)
    assert err.value.code == cal.ERROR_NO_PAIRS
    assert cal.select_pairs(few, placements).too_few_samples == 15
    assert len(cal.select_pairs(few, placements, min_samples=2).pairs) == 15

    # Two captures at the same spot: no distance spread, so n is not identifiable.
    same_spot = [_capture(rng, 4, 4, placements, truth), _capture(rng, 4, 4, placements, truth)]
    with pytest.raises(cal.CalibrationError) as err:
        cal.fit(same_spot, placements, current_attenuation=3.0)
    assert err.value.code == cal.ERROR_NO_DISTANCE_SPREAD
    # ...but the offsets alone can still be fitted.
    assert cal.fit(same_spot, placements, current_attenuation=3.0, fit_attenuation=False).pairs == 10

    # Junk samples are ignored rather than raising.
    junk = cal.CapturePoint(1, 1, "ground", REF_POWER, {next(iter(placements)): [math.nan, None, "x"]})
    assert cal.select_pairs([junk], placements).pairs == ()


def test_wrong_ref_power_shows_up_as_a_common_shift():
    rng = random.Random(23)
    placements = _layout(rng, count=8)
    truth = dict.fromkeys(placements, 0.0)
    # The device really transmits 6 dB weaker than its ref_power says.
    points = _spots(rng, placements, truth, count=8, ref_power=REF_POWER - 6)
    result = cal.fit(points, placements, current_attenuation=TRUE_N)
    assert result.common_shift_db == pytest.approx(6.0, abs=1.0)
    assert any("ref_power" in w for w in result.warnings)


def test_implausible_attenuation_is_clamped():
    rng = random.Random(29)
    placements = _layout(rng, count=6)
    truth = _true_offsets(rng, placements)
    points = _spots(rng, placements, truth, count=6, n=12.0, sample_sigma=1.0, pair_sigma=0.0)
    result = cal.fit(points, placements, current_attenuation=3.0)
    assert result.attenuation == cal.ATTENUATION_BOUNDS[1]
    assert any("limited" in w for w in result.warnings)


def test_calibrate_predicts_the_position_improvement():
    rng = random.Random(31)
    placements = _layout(rng, count=10)
    truth = _true_offsets(rng, placements, spread=7.0)
    points = _spots(rng, placements, truth, count=10)

    report = cal.calibrate(points, placements, current_attenuation=3.5, current_offsets={}, max_radius=40.0)

    before = cal.summarize(report.current)
    after = cal.summarize(report.proposed)
    held_out = cal.summarize(report.cross_validated)
    assert before.points == after.points == held_out.points == 10
    assert after.fixed == 10
    assert after.median_m < before.median_m
    assert held_out.median_m < before.median_m
    assert after.median_m <= held_out.median_m + 0.5  # in-sample is the optimistic one
    assert {e.status for e in report.proposed} <= {"ok", "not_converged"}
    assert all(e.anchors == 10 for e in report.proposed)


def test_evaluate_uses_same_floor_scanners_and_max_radius_only():
    placements = {
        "aa:01": cal.Placement(0, 0, "ground"),
        "aa:02": cal.Placement(10, 0, "ground"),
        "aa:03": cal.Placement(0, 10, "ground"),
        "aa:04": cal.Placement(5, 5, "upstairs"),
    }
    n = 2.0

    def rssi_at(d):
        return [REF_POWER - 10 * n * math.log10(d)] * 5

    point = cal.CapturePoint(
        3, 3, "ground", REF_POWER, {a: rssi_at(max(math.hypot(3 - p.x, 3 - p.y), 0.5)) for a, p in placements.items()}
    )
    error = cal.evaluate_point(point, 0, placements, attenuation=n, offsets={}, max_radius=20)
    assert error.anchors == 3
    assert error.error_m is not None
    assert error.error_m < 3.0

    # A radius shorter than two of the ranges leaves too few anchors for a fix.
    error = cal.evaluate_point(point, 0, placements, attenuation=n, offsets={}, max_radius=5)
    assert error.error_m is None
    assert error.status == "insufficient_anchors"
    assert cal.summarize([error]) == cal.ErrorSummary(1, 0, None, None, None)

    # A scanner's own max_radius wins over the global one, both ways, like positioning.collect_ranges.
    own = dict(placements)
    own["aa:02"] = cal.Placement(10, 0, "ground", max_radius=5)
    error = cal.evaluate_point(point, 0, own, attenuation=n, offsets={}, max_radius=20)
    assert error.anchors == 2
    assert error.status == "insufficient_anchors"
    own = dict(placements)
    own["aa:02"] = cal.Placement(10, 0, "ground", max_radius=10)
    own["aa:03"] = cal.Placement(0, 10, "ground", max_radius=10)
    error = cal.evaluate_point(point, 0, own, attenuation=n, offsets={}, max_radius=5)
    assert error.anchors == 3
    assert error.error_m is not None


def test_evaluation_solves_with_the_given_solver_params():
    """The position check uses the SolverParams it is given, the same ones the live solve uses."""
    rng = random.Random(41)
    placements = _layout(rng, count=6)
    truth = _true_offsets(rng, placements)
    points = _spots(rng, placements, truth, count=4)
    kwargs = {"attenuation": TRUE_N, "offsets": truth, "max_radius": 40.0}

    default = cal.evaluate_point(points[0], 0, placements, **kwargs)
    assert default.status in {"ok", "not_converged"}
    assert default.anchors == 6
    # More anchors needed than the spot has: no fix, where the default solver has one.
    strict = cal.evaluate_point(points[0], 0, placements, **kwargs, params=tri.SolverParams(min_anchors=7))
    assert strict.error_m is None
    assert strict.status == "insufficient_anchors"
    # The centroid alone (no LM refinement) lands somewhere else.
    centroid = cal.evaluate_point(points[0], 0, placements, **kwargs, params=tri.SolverParams(use_lsq=False))
    assert centroid.error_m is not None
    assert centroid.error_m != pytest.approx(default.error_m, abs=1e-6)

    # calibrate() hands its params to the current, proposed and held-out solves alike.
    report = cal.calibrate(
        points,
        placements,
        current_attenuation=3.5,
        max_radius=40.0,
        params=tri.SolverParams(min_anchors=7),
    )
    for errors in (report.current, report.proposed, report.cross_validated):
        assert len(errors) == len(points)
        assert {e.status for e in errors} == {"insufficient_anchors"}
    default_report = cal.calibrate(points, placements, current_attenuation=3.5, max_radius=40.0)
    assert cal.summarize(default_report.proposed).fixed == len(points)


def test_calibrate_cross_validation_reports_spots_it_cannot_refit():
    rng = random.Random(37)
    placements = _layout(rng, count=5)
    truth = _true_offsets(rng, placements)
    points = _spots(rng, placements, truth, count=2)
    report = cal.calibrate(points, placements, current_attenuation=3.0)
    # Leaving one of two spots out leaves a single spot: n cannot be refitted.
    assert [e.status for e in report.cross_validated] == ["not_enough_data", "not_enough_data"]


# --- the robustness the module docstring promises (each kills a mutant that survived the suite) -----


def test_a_wild_sample_is_absorbed_by_the_pair_median():
    """One sample with the phone in a pocket: the pair's RSSI is the median, not pulled by the outlier."""
    placements = {"aa:01": cal.Placement(0.0, 0.0, "ground")}
    samples = [-70.0] * 9 + [-120.0]
    (pair,) = cal.select_pairs([cal.CapturePoint(3.0, 4.0, "ground", REF_POWER, {"aa:01": samples})], placements).pairs
    assert pair.rssi == -70.0
    assert pair.log_d == pytest.approx(math.log10(5.0))
    assert pair.samples == 10


def test_pairs_are_weighted_by_sample_count_with_diminishing_returns():
    """m / (m + 5): three samples count for much less than sixty, but sixty are not twenty times three."""
    placements = {"aa:01": cal.Placement(0.0, 0.0, "ground")}
    few = cal.CapturePoint(3.0, 4.0, "ground", REF_POWER, {"aa:01": [-64.0] * 3})
    many = cal.CapturePoint(4.0, 3.0, "ground", REF_POWER, {"aa:01": [-70.0] * 60})
    pairs = cal.select_pairs([few, many], placements).pairs
    assert [p.weight for p in pairs] == [3 / 8, 60 / 65]
    # Both spots are 5 m away, so with n fixed the offset is the weighted mean of what each implies.
    result = cal.fit(
        [few, many], placements, current_attenuation=3.0, fit_attenuation=False, huber_k=math.inf, regularization=0.0
    )
    implied = [REF_POWER - rssi - 30.0 * math.log10(5.0) for rssi in (-64.0, -70.0)]
    expected = (3 / 8 * implied[0] + 60 / 65 * implied[1]) / (3 / 8 + 60 / 65)
    assert result.offsets["aa:01"] == pytest.approx(expected, abs=1e-9)


def test_huber_scale_is_the_mad_in_sigmas():
    """The robust sigma is MAD_TO_SIGMA (1.4826) times the median absolute residual."""
    assert cal.MAD_TO_SIGMA == pytest.approx(1 / statistics.NormalDist().inv_cdf(0.75), rel=1e-4)
    residuals = [2.0, -2.0, 2.0, -2.0, 20.0]  # median |residual| 2 dB
    limit = cal.HUBER_K * cal.MAD_TO_SIGMA * 2.0
    assert cal._huber_weights(residuals, cal.HUBER_K) == pytest.approx([1.0, 1.0, 1.0, 1.0, limit / 20.0])


@pytest.mark.parametrize("true_n", [1.3, 6.0])
def test_unusual_fitted_attenuation_is_reported(true_n):
    """A fitted n outside 1.5-5 but inside the clamp bounds is kept, with a warning."""
    rng = random.Random(23)
    placements = _layout(rng)
    truth = _true_offsets(rng, placements, spread=2.0)
    points = _spots(rng, placements, truth, n=true_n, sample_sigma=1.0, pair_sigma=0.5)
    result = cal.fit(points, placements, current_attenuation=3.0)
    assert result.attenuation == pytest.approx(true_n, abs=0.2)
    assert any("is unusual" in w for w in result.warnings), result.warnings
    assert not any("implausible" in w for w in result.warnings)
