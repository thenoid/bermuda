"""
Fit Bermuda's path-loss model to RSSI captured at known spots.

This is the maths behind the calibration helper services (see
``calibration_capture.py`` for the Home Assistant side). It is plain Python:
it must not import Home Assistant, so it is cheap to import and easy to test.

What is fitted
--------------
Bermuda turns an RSSI reading into a distance with the log-distance model
(``util.rssi_to_metres``)::

    rssi_raw + offset_j = ref_power - 10 * n * log10(distance)

where ``offset_j`` is the per-scanner ``CONF_RSSI_OFFSETS`` value of scanner
``j``, ``ref_power`` is the transmitting device's RSSI at 1 m and ``n`` is the
global ``CONF_ATTENUATION``. A *capture point* is a spot with known x/y/floor
where a device sat for a while, with the raw RSSI (before the offset; this is
what ``BermudaAdvert.rssi`` and ``hist_rssi`` hold) that every scanner
reported. With the scanners' positions the true distance of every
(spot, scanner) *pair* is known, so each pair gives one linear equation in the
unknowns ``n`` and ``offset_j``::

    offset_j + 10 * n * log10(d) = ref_power - rssi_raw

This module solves those equations by weighted linear least squares:

* **one observation per pair.** The samples a scanner reported at one spot are
  strongly correlated (same walls, same multipath), so they are reduced to
  their median, and the pair is weighted ``m / (m + 5)`` for ``m`` samples: a
  pair with a handful of samples counts for less, but sixty samples do not
  count as sixty independent observations. Pairs with fewer than
  ``min_samples`` samples are dropped;
* **robust.** A pair can be badly off (the phone in a pocket on the far side
  of a body, a scanner behind a fridge). The fit is iteratively reweighted
  with Huber weights (residuals beyond ``1.345`` robust sigmas, estimated from
  the median absolute residual, are down-weighted), so a few such pairs do not
  drag ``n`` or the offsets;
* **same floor only.** The layout has no heights, so the true distance of a
  spot and a scanner on different floors is unknown (a spot right above a
  scanner would count as 0.5 m away), and a floor or ceiling adds a large
  loss the model does not have. Such a pair would put the floor's loss into
  that scanner's offset and push ``n`` up for everyone, so cross-floor pairs
  are never used (they are counted in ``excluded_other_floor``). Live
  positioning uses only same-floor scanners too, so that is also where
  accuracy matters;
* **distances are floored at 0.5 m**, where the far-field model stops being
  meaningful anyway.

Identifiability, and why the offsets are regularised
----------------------------------------------------
``ref_power`` and the offsets only ever appear as ``ref_power - offset_j``.
Adding 3 dB to the device's ``ref_power`` and to every offset changes no
distance at all, so the data alone cannot say whether "the scanners all read
3 dB low" or "this phone transmits 3 dB weaker than its ``ref_power`` says".
This module keeps each capture point's ``ref_power`` fixed (the services pass
the ref_power Bermuda uses for that device now) and fits the offsets against
it, so the offsets also absorb any
error in the calibrating device's ``ref_power``. The fitted
``common_shift_db`` (the median change of the offsets) makes that visible:
if every offset moved by about the same amount, the calibrating device's
``ref_power`` is probably off by that much instead.

A second trade-off is between ``n`` and the offsets: only the *spread* of
distances that a scanner was heard at tells ``n`` apart from that scanner's
offset. A scanner heard at a single spot is explained by its offset alone. To
keep such scanners (and the whole problem) well posed, the fitted offsets are
pulled toward their current values with a ridge penalty of ``regularization``
pair-equivalents per scanner: with the default 0.25, a scanner heard at one
spot moves about 80% of the way to the value that spot implies, and a scanner
heard at ten spots is barely affected. The penalty is on each offset's change
*relative to the common shift* of all offsets (a free, unpenalised unknown):
in a typical home the scanners' mean log-distance is similar, so ``n`` and the
common level of the offsets are strongly correlated, and a penalty on the
absolute offsets would push a ref_power error into ``n``. Scanners without
data keep their current offset. ``n`` is only fitted with captures at two or
more spots whose distances to the same scanner differ (:data:`MIN_LOG_SPREAD`).

Because the offsets have their own unknown per scanner, the normal equations
have an "arrow" shape: each offset couples only to ``n`` and the common shift.
They are solved by eliminating the offsets (a Schur complement) and solving
the remaining 2x2 system, which is O(pairs) per iteration, instead of a dense
solve.

Predicted improvement
---------------------
:func:`evaluate_positions` re-solves the position of every capture point with
``trilateration.solve_ranges`` (same-floor placed scanners and the same solver
parameters as the live pipeline) from distances computed with the current and the proposed parameters,
and reports the error against the true spot. That is measured on the data the
fit was made from, so it is optimistic; :func:`calibrate` also reports a
leave-one-spot-out figure (each spot evaluated with parameters fitted without
it), which is the honest estimate of what the new parameters do at a spot
that was not captured.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .trilateration import DEFAULT_PARAMS, Obs, SolverParams, solve_ranges
from .util import finite_float

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

MIN_DISTANCE_M = 0.5
"""True distances are floored here before taking the log."""
DEFAULT_MIN_SAMPLES = 3
"""Pairs with fewer RSSI samples than this are not used."""
DEFAULT_REGULARIZATION = 0.25
"""Ridge weight pulling each fitted offset toward its current value, in pair-equivalents."""
SAMPLE_WEIGHT_HALF = 5
"""A pair with this many samples gets half the weight of one with very many."""
HUBER_K = 1.345
"""Residuals beyond this many robust sigmas are down-weighted."""
MAD_TO_SIGMA = 1.4826
"""Median absolute residual to standard deviation, for Gaussian residuals (1 / Phi^-1(3/4))."""
MIN_SCALE_DB = 1.0
"""Floor for the robust residual scale, so clean data does not mark every pair an outlier."""
MIN_LOG_SPREAD = 0.03
"""Minimum within-scanner standard deviation of log10(distance) needed to fit ``n`` (about +-7%)."""
ATTENUATION_BOUNDS = (1.0, 8.0)
"""A fitted ``n`` outside this range is clamped (and the offsets refitted at the clamp)."""
PLAUSIBLE_ATTENUATION = (1.5, 5.0)
"""A fitted ``n`` outside this range is reported with a warning."""
LARGE_COMMON_SHIFT_DB = 3.0
"""A median offset change bigger than this is reported as a likely ref_power error."""
MAX_ITER = 50
TOL = 1e-6

ERROR_NO_POINTS = "no_points"
ERROR_NO_PAIRS = "no_pairs"
ERROR_TOO_FEW_POINTS = "too_few_points"
ERROR_NO_DISTANCE_SPREAD = "no_distance_spread"


class CalibrationError(ValueError):
    """The captures cannot support the requested fit. ``code`` is one of the ERROR_* constants."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class Placement:
    """
    A scanner's position in metres and its floor (None in a home without floors).

    ``max_radius`` is the scanner's own range limit in metres; 0 means it uses
    the global one, as in the live pipeline.
    """

    x: float
    y: float
    floor_id: str | None
    max_radius: float = 0.0


@dataclass(frozen=True, slots=True)
class CapturePoint:
    """
    RSSI captured with a device at a known spot.

    ``rssi`` maps scanner address to the raw RSSI samples (no offset applied)
    that scanner reported; ``ref_power`` is the device's effective 1 m RSSI
    when it was captured.
    """

    x: float
    y: float
    floor_id: str | None
    ref_power: float
    rssi: Mapping[str, Sequence[float]]
    label: str = ""


@dataclass(frozen=True, slots=True)
class Pair:
    """One (capture point, scanner) observation, reduced to its median RSSI."""

    point: int
    scanner: str
    log_d: float  # log10 of the true distance, floored at MIN_DISTANCE_M
    rssi: float  # median raw RSSI
    samples: int
    spread: float  # standard deviation of the samples, dB
    ref_power: float
    weight: float

    @property
    def target(self) -> float:
        """The left-hand side the model explains: ``ref_power - rssi = offset + 10 n log10(d)``."""
        return self.ref_power - self.rssi


@dataclass(frozen=True, slots=True)
class PairSelection:
    """The usable pairs, and counts of what was left out and why."""

    pairs: tuple[Pair, ...]
    other_floor: int
    too_few_samples: int
    unplaced: tuple[str, ...]  # scanners heard at some spot that have no position


@dataclass(frozen=True, slots=True)
class ScannerFit:
    """Per-scanner result. Residuals are in dB under the proposed parameters, over this scanner's pairs."""

    address: str
    spots: int
    samples: int
    current_offset: float
    offset: float
    residual_rms_db: float
    residual_max_db: float
    sample_spread_db: float  # pooled standard deviation of the raw samples around each spot's median


@dataclass(frozen=True, slots=True)
class FitResult:
    """The fitted parameters and their diagnostics."""

    attenuation: float
    current_attenuation: float
    attenuation_fitted: bool
    offsets: dict[str, float]  # proposed offsets, for the scanners that had data only
    scanners: dict[str, ScannerFit]
    without_data: tuple[str, ...]  # placed scanners with no usable pair (they keep their offset)
    unplaced: tuple[str, ...]
    points: int
    pairs: int
    samples: int
    excluded_other_floor: int
    excluded_few_samples: int
    residual_rms_current_db: float
    residual_rms_db: float
    common_shift_db: float
    iterations: int
    converged: bool
    warnings: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PointError:
    """Position error at one capture point. ``error_m`` is None when the solver gave no fix."""

    point: int
    label: str
    error_m: float | None
    anchors: int
    status: str


@dataclass(frozen=True, slots=True)
class ErrorSummary:
    """Position error over a set of capture points."""

    points: int
    fixed: int
    median_m: float | None
    mean_m: float | None
    max_m: float | None


@dataclass(frozen=True, slots=True)
class CalibrationReport:
    """Everything :func:`calibrate` found."""

    fit: FitResult
    current: tuple[PointError, ...]
    proposed: tuple[PointError, ...]
    cross_validated: tuple[PointError, ...]


def _clean_samples(samples: Sequence[float]) -> list[float]:
    return [v for v in (finite_float(s) for s in samples) if v is not None]


def select_pairs(
    points: Sequence[CapturePoint],
    placements: Mapping[str, Placement],
    *,
    min_samples: int = DEFAULT_MIN_SAMPLES,
) -> PairSelection:
    """
    Turn capture points into pairs, one per (point, placed scanner) with enough samples.

    A pair is used only when the scanner's floor is the point's floor (None
    matches None, for homes without floors): there are no heights, so the
    distance across floors is unknown. Cross-floor pairs are counted in
    ``other_floor``.
    """
    pairs: list[Pair] = []
    other_floor = too_few = 0
    unplaced: set[str] = set()
    for index, point in enumerate(points):
        for scanner, raw in point.rssi.items():
            samples = _clean_samples(raw)
            if not samples:
                continue
            placement = placements.get(scanner)
            if placement is None:
                unplaced.add(scanner)
                continue
            if placement.floor_id != point.floor_id:
                other_floor += 1
                continue
            if len(samples) < max(1, min_samples):
                too_few += 1
                continue
            distance = max(math.hypot(point.x - placement.x, point.y - placement.y), MIN_DISTANCE_M)
            count = len(samples)
            pairs.append(
                Pair(
                    point=index,
                    scanner=scanner,
                    log_d=math.log10(distance),
                    rssi=statistics.median(samples),
                    samples=count,
                    spread=statistics.pstdev(samples) if count > 1 else 0.0,
                    ref_power=point.ref_power,
                    weight=count / (count + SAMPLE_WEIGHT_HALF),
                )
            )
    return PairSelection(tuple(pairs), other_floor, too_few, tuple(sorted(unplaced)))


def _weighted_solve(
    pairs: Sequence[Pair],
    robust: Sequence[float],
    prior: Mapping[str, float],
    n0: float,
    *,
    fit_n: bool,
    regularization: float,
) -> tuple[float, dict[str, float]]:
    """
    One weighted, ridge-regularised least-squares solve. Returns ``(n, {scanner: offset})``.

    Minimises ``sum w (o_j + 10 n log10(d) - target)^2 + lam sum_j (o_j - p_j - c)^2``
    over ``n``, the offsets ``o_j`` and a free common shift ``c``: the ridge
    keeps the offsets' *differences* near the current ones, but leaves their
    common level to the data (see the module docstring).
    """
    sums: dict[str, list[float]] = {}  # scanner -> [sum w, sum w*x, sum w*y]
    s_xx = s_xy = 0.0
    for pair, h in zip(pairs, robust, strict=True):
        w = pair.weight * h
        x = 10.0 * pair.log_d
        y = pair.target
        acc = sums.setdefault(pair.scanner, [0.0, 0.0, 0.0])
        acc[0] += w
        acc[1] += w * x
        acc[2] += w * y
        s_xx += w * x * x
        s_xy += w * x * y

    # With o_j = (b_j - swx_j n + lam c) / m_j, where b_j = swy_j + lam p_j and
    # m_j = sw_j + lam, the n and c equations become a 2x2 system:
    #   n (s_xx - sum swx_j^2/m_j) + c (lam sum swx_j/m_j)     = s_xy - sum swx_j b_j/m_j
    #   n (sum swx_j/m_j)          + c (sum sw_j/m_j)          = sum b_j/m_j - sum p_j
    lam = max(regularization, 0.0)
    a_nn = s_xx + 1e-9 * max(s_xx, 1.0)  # a numerical guard only
    a_nc = a_cn = a_cc = 0.0
    r_n = s_xy
    r_c = 0.0
    for scanner, (sw, swx, swy) in sums.items():
        p_j = prior.get(scanner, 0.0)
        m_j = sw + lam
        b_j = swy + lam * p_j
        a_nn -= swx * swx / m_j
        a_nc += lam * swx / m_j
        r_n -= swx * b_j / m_j
        a_cn += swx / m_j
        a_cc += sw / m_j
        r_c += b_j / m_j - p_j
    if fit_n:
        det = a_nn * a_cc - a_nc * a_cn
        if not det > 1e-12 * max(a_cc, 1.0):
            raise CalibrationError(ERROR_NO_DISTANCE_SPREAD, _MSG_NO_SPREAD)
        n = (r_n * a_cc - a_nc * r_c) / det
        c = (a_nn * r_c - a_cn * r_n) / det
    else:
        n = n0
        c = (r_c - a_cn * n) / a_cc
    offsets = {
        scanner: (swy + lam * prior.get(scanner, 0.0) - swx * n + lam * c) / (sw + lam)
        for scanner, (sw, swx, swy) in sums.items()
    }
    return n, offsets


def _residuals(pairs: Sequence[Pair], n: float, offsets: Mapping[str, float]) -> list[float]:
    """Model residuals in dB; positive means the scanner heard the device weaker than the model says."""
    return [p.target - offsets.get(p.scanner, 0.0) - 10.0 * n * p.log_d for p in pairs]


def _huber_weights(residuals: Sequence[float], k: float) -> list[float]:
    if not residuals or not math.isfinite(k):
        return [1.0] * len(residuals)
    scale = max(MIN_SCALE_DB, MAD_TO_SIGMA * statistics.median(abs(e) for e in residuals))
    limit = k * scale
    return [1.0 if abs(e) <= limit else limit / abs(e) for e in residuals]


def _irls(
    pairs: Sequence[Pair],
    prior: Mapping[str, float],
    n0: float,
    *,
    fit_n: bool,
    regularization: float,
    huber_k: float,
) -> tuple[float, dict[str, float], int, bool]:
    """Iteratively reweighted least squares with Huber weights. Returns ``(n, offsets, iterations, converged)``."""
    robust = [1.0] * len(pairs)
    n, offsets = _weighted_solve(pairs, robust, prior, n0, fit_n=fit_n, regularization=regularization)
    for iteration in range(1, MAX_ITER + 1):
        robust = _huber_weights(_residuals(pairs, n, offsets), huber_k)
        new_n, new_offsets = _weighted_solve(pairs, robust, prior, n0, fit_n=fit_n, regularization=regularization)
        change = max([abs(new_n - n), *(abs(new_offsets[s] - offsets[s]) for s in offsets)])
        n, offsets = new_n, new_offsets
        if change < TOL:
            return n, offsets, iteration, True
    return n, offsets, MAX_ITER, False


def _within_scanner_log_spread(pairs: Sequence[Pair]) -> float:
    """Weighted standard deviation of log10(distance) around each scanner's own mean."""
    groups: dict[str, list[Pair]] = {}
    for pair in pairs:
        groups.setdefault(pair.scanner, []).append(pair)
    total_w = ss = 0.0
    for group in groups.values():
        sw = sum(p.weight for p in group)
        mean = sum(p.weight * p.log_d for p in group) / sw
        ss += sum(p.weight * (p.log_d - mean) ** 2 for p in group)
        total_w += sw
    return math.sqrt(ss / total_w) if total_w > 0 else 0.0


def _rms(values: Sequence[float]) -> float:
    return math.sqrt(sum(v * v for v in values) / len(values)) if values else 0.0


_MSG_NO_SPREAD = (
    "The captured spots are all at about the same distance from each scanner, so the attenuation cannot be "
    "told apart from the offsets. Capture more spots, some near a scanner and some far from it, or solve with "
    "the attenuation fixed."
)


def fit(
    points: Sequence[CapturePoint],
    placements: Mapping[str, Placement],
    *,
    current_attenuation: float,
    current_offsets: Mapping[str, float] | None = None,
    fit_attenuation: bool = True,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    regularization: float = DEFAULT_REGULARIZATION,
    huber_k: float = HUBER_K,
) -> FitResult:
    """
    Fit the global attenuation and per-scanner offsets to the capture points.

    ``placements`` are the positioned scanners by address; ``current_offsets``
    the offsets in use now (missing scanners count as 0). With
    ``fit_attenuation=False``, ``n`` stays at ``current_attenuation`` and only
    the offsets are fitted (one spot is then enough). ``huber_k=math.inf``
    gives plain least squares. Only same-floor (spot, scanner) pairs are used
    (see :func:`select_pairs`); a warning says how many cross-floor pairs were
    left out. Raises :class:`CalibrationError` when the data
    cannot support the fit.
    """
    if not points:
        raise CalibrationError(ERROR_NO_POINTS, "There are no capture points yet.")
    prior = {address: float(v) for address, v in (current_offsets or {}).items() if finite_float(v) is not None}
    selection = select_pairs(points, placements, min_samples=min_samples)
    pairs = selection.pairs
    if not pairs:
        raise CalibrationError(
            ERROR_NO_PAIRS,
            "None of the captures has enough samples from a placed scanner on the same floor. "
            "Check that the scanners have positions and the capture floors are right.",
        )
    used_points = {p.point for p in pairs}
    if fit_attenuation:
        if len(used_points) < 2:
            raise CalibrationError(
                ERROR_TOO_FEW_POINTS,
                "Fitting the attenuation needs captures at two or more spots; solve with the attenuation fixed "
                "to fit only the offsets.",
            )
        if _within_scanner_log_spread(pairs) < MIN_LOG_SPREAD:
            raise CalibrationError(ERROR_NO_DISTANCE_SPREAD, _MSG_NO_SPREAD)

    n0 = float(current_attenuation)
    warnings: list[str] = []
    if selection.other_floor:
        warnings.append(
            f"{selection.other_floor} pair(s) of a spot and a scanner on different floors were not used: "
            "scanner positions have no height, so their distance (and the floor's loss) is unknown."
        )
    n, offsets, iterations, converged = _irls(
        pairs, prior, n0, fit_n=fit_attenuation, regularization=regularization, huber_k=huber_k
    )
    lo, hi = ATTENUATION_BOUNDS
    if fit_attenuation and not lo <= n <= hi:
        clamped = min(max(n, lo), hi)
        warnings.append(f"The fitted attenuation {n:.2f} is implausible and was limited to {clamped:.1f}.")
        n, offsets, more, converged = _irls(
            pairs, prior, clamped, fit_n=False, regularization=regularization, huber_k=huber_k
        )
        iterations += more
    elif fit_attenuation and not PLAUSIBLE_ATTENUATION[0] <= n <= PLAUSIBLE_ATTENUATION[1]:
        warnings.append(f"The fitted attenuation {n:.2f} is unusual (typical indoor values are 2 to 4).")
    if not converged:
        warnings.append("The robust fit did not fully converge; the result may be slightly off.")

    residuals = _residuals(pairs, n, offsets)
    current_residuals = _residuals(pairs, n0, prior)
    by_scanner: dict[str, list[tuple[Pair, float]]] = {}
    for pair, residual in zip(pairs, residuals, strict=True):
        by_scanner.setdefault(pair.scanner, []).append((pair, residual))
    scanners: dict[str, ScannerFit] = {}
    for address, items in sorted(by_scanner.items()):
        total = sum(p.samples for p, _ in items)
        pooled = math.sqrt(sum(p.samples * p.spread**2 for p, _ in items) / total) if total else 0.0
        scanners[address] = ScannerFit(
            address=address,
            spots=len(items),
            samples=total,
            current_offset=prior.get(address, 0.0),
            offset=offsets[address],
            residual_rms_db=_rms([r for _, r in items]),
            residual_max_db=max(abs(r) for _, r in items),
            sample_spread_db=pooled,
        )
    single = sum(1 for s in scanners.values() if s.spots == 1)
    if single:
        warnings.append(
            f"{single} scanner(s) were heard at only one spot; their offsets are less certain. "
            "Capturing more spots near them helps."
        )
    common_shift = statistics.median(s.offset - s.current_offset for s in scanners.values())
    if abs(common_shift) > LARGE_COMMON_SHIFT_DB:
        warnings.append(
            f"The offsets moved by {common_shift:+.1f} dB on average. The calibrating device's reference power "
            "(ref_power) is probably off by about that much; the new offsets make up for it, which also shifts "
            "every other device's distances."
        )
    return FitResult(
        attenuation=n,
        current_attenuation=n0,
        attenuation_fitted=fit_attenuation,
        offsets=dict(offsets),
        scanners=scanners,
        without_data=tuple(sorted(a for a in placements if a not in scanners)),
        unplaced=selection.unplaced,
        points=len(used_points),
        pairs=len(pairs),
        samples=sum(p.samples for p in pairs),
        excluded_other_floor=selection.other_floor,
        excluded_few_samples=selection.too_few_samples,
        residual_rms_current_db=_rms(current_residuals),
        residual_rms_db=_rms(residuals),
        common_shift_db=common_shift,
        iterations=iterations,
        converged=converged,
        warnings=tuple(warnings),
    )


def model_distance(rssi_raw: float, ref_power: float, offset: float, attenuation: float) -> float:
    """The distance Bermuda computes from a raw RSSI (as ``util.rssi_to_metres`` with the offset applied)."""
    return 10 ** ((ref_power - (rssi_raw + offset)) / (10 * attenuation))


def evaluate_point(
    point: CapturePoint,
    index: int,
    placements: Mapping[str, Placement],
    *,
    attenuation: float,
    offsets: Mapping[str, float],
    max_radius: float,
    v_max: float = 3.0,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    params: SolverParams = DEFAULT_PARAMS,
) -> PointError:
    """
    Solve one capture point's position with the given parameters and measure the error.

    Like the live pipeline it uses only placed scanners on the point's floor
    and drops distances beyond the scanner's own ``max_radius`` (or the global
    ``max_radius`` when it has none); each scanner's range comes from
    its median raw RSSI at the spot. It solves with
    ``trilateration.solve_ranges`` and the same solver ``params`` as the live
    pipeline, without a warm start (each spot is solved on its own).
    """
    obs: list[Obs] = []
    for scanner, raw in point.rssi.items():
        placement = placements.get(scanner)
        if placement is None or placement.floor_id != point.floor_id:
            continue
        samples = _clean_samples(raw)
        if len(samples) < max(1, min_samples):
            continue
        distance = model_distance(statistics.median(samples), point.ref_power, offsets.get(scanner, 0.0), attenuation)
        limit = placement.max_radius or max_radius
        if not math.isfinite(distance) or distance > limit:
            continue
        obs.append(Obs(placement.x, placement.y, distance, 0.0))
    result = solve_ranges(obs, n_att=attenuation, v_max=v_max, params=params)
    error = None
    if result.x is not None and result.y is not None:
        error = math.hypot(result.x - point.x, result.y - point.y)
    return PointError(index, point.label, error, result.n, result.status)


def evaluate_positions(
    points: Sequence[CapturePoint],
    placements: Mapping[str, Placement],
    *,
    attenuation: float,
    offsets: Mapping[str, float],
    max_radius: float,
    v_max: float = 3.0,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    params: SolverParams = DEFAULT_PARAMS,
) -> tuple[PointError, ...]:
    """Position error at every capture point with the given parameters (see :func:`evaluate_point`)."""
    return tuple(
        evaluate_point(
            point,
            index,
            placements,
            attenuation=attenuation,
            offsets=offsets,
            max_radius=max_radius,
            v_max=v_max,
            min_samples=min_samples,
            params=params,
        )
        for index, point in enumerate(points)
    )


def summarize(errors: Sequence[PointError]) -> ErrorSummary:
    """Median, mean and maximum position error over the points that got a fix."""
    values = [e.error_m for e in errors if e.error_m is not None]
    if not values:
        return ErrorSummary(len(errors), 0, None, None, None)
    return ErrorSummary(len(errors), len(values), statistics.median(values), statistics.fmean(values), max(values))


def calibrate(
    points: Sequence[CapturePoint],
    placements: Mapping[str, Placement],
    *,
    current_attenuation: float,
    current_offsets: Mapping[str, float] | None = None,
    fit_attenuation: bool = True,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    regularization: float = DEFAULT_REGULARIZATION,
    huber_k: float = HUBER_K,
    max_radius: float = 20.0,
    v_max: float = 3.0,
    cross_validate: bool = True,
    params: SolverParams = DEFAULT_PARAMS,
) -> CalibrationReport:
    """
    Fit the parameters and predict what they do to position error.

    Returns the fit, the per-point position error with the current and the
    proposed parameters, and (with ``cross_validate``) the leave-one-spot-out
    error: each spot solved with parameters fitted on the other spots only.
    A spot whose held-out fit is impossible (too little data left) gets no
    error and status ``not_enough_data``. Raises :class:`CalibrationError`
    like :func:`fit`. Every position is solved with ``params``: pass the
    coordinator's ``solver_params`` so the prediction measures the solver
    the live pipeline runs.
    """
    current_offsets = dict(current_offsets or {})
    fit_kwargs = {
        "current_attenuation": current_attenuation,
        "current_offsets": current_offsets,
        "fit_attenuation": fit_attenuation,
        "min_samples": min_samples,
        "regularization": regularization,
        "huber_k": huber_k,
    }
    eval_kwargs = {"max_radius": max_radius, "v_max": v_max, "min_samples": min_samples, "params": params}
    result = fit(points, placements, **fit_kwargs)
    proposed_offsets = current_offsets | result.offsets
    current = evaluate_positions(
        points, placements, attenuation=current_attenuation, offsets=current_offsets, **eval_kwargs
    )
    proposed = evaluate_positions(
        points, placements, attenuation=result.attenuation, offsets=proposed_offsets, **eval_kwargs
    )
    held_out: list[PointError] = []
    if cross_validate and len(points) > 1:
        for index, point in enumerate(points):
            others = [p for i, p in enumerate(points) if i != index]
            try:
                partial = fit(others, placements, **fit_kwargs)
            except CalibrationError:
                held_out.append(PointError(index, point.label, None, 0, "not_enough_data"))
                continue
            held_out.append(
                evaluate_point(
                    point,
                    index,
                    placements,
                    attenuation=partial.attenuation,
                    offsets=current_offsets | partial.offsets,
                    **eval_kwargs,
                )
            )
    return CalibrationReport(result, current, proposed, tuple(held_out))
