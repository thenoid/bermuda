"""
Pure-Python 2D trilateration for Bermuda.

This module is plain math. It must not import Home Assistant or numpy, so it
stays cheap to import on the event loop and trivially testable. The
Home-Assistant-aware glue (collecting ranges from adverts, placing scanners,
writing results onto devices) lives elsewhere.

Model
-----
Each observation is one scanner ("anchor") at a known ``(x, y)`` in metres,
reporting a range ``d`` in metres that is ``age`` seconds old.

* The default estimator is a weighted centroid of the anchor positions. It is a
  convex combination, so it can never mirror-flip or diverge, at the price of a
  bias toward the interior of the anchor hull.
* An optional refinement runs a weighted Levenberg-Marquardt fit in the log
  (dB) domain, where RSSI noise is roughly Gaussian. It uses a Huber loss so a
  few wildly wrong ranges cannot drag the fit far, and is only accepted when it
  converges, is no worse than the centroid and stays near the anchors.
* A display-only EMA (:func:`smooth`) steadies the published position.

All per-solve work is O(N) in the number of anchors with a handful of small
lists; the 2x2 normal equations are solved in closed form.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import NamedTuple

STATUS_OK = "ok"
STATUS_INSUFFICIENT = "insufficient_anchors"
STATUS_COLLINEAR = "collinear"
STATUS_NOT_CONVERGED = "not_converged"

METHOD_CENTROID = "centroid"
METHOD_LSQ = "lsq"
METHOD_NONE = "none"

MIN_ANCHORS = 3
SIGMA0_DB = 6.0  # base range noise, dB
CENTROID_MIN_ACCURACY = 1.5  # m, floor for the heuristic centroid accuracy
CENTROID_MIN_RANGE = 0.5  # m, ranges are floored here in the centroid weights
COLLINEAR_SPREAD = 1.0  # m, sqrt(lambda_min) of the anchor scatter below this is "collinear"
LM_EPS = 0.3  # m, softening distance in the log residual (avoids ln(0) on an anchor)
LM_LAMBDA0 = 1e-2
LM_STEP_TOL = 0.05  # m, converged once a step is shorter than this
LM_DECREMENT_TOL = 1e-4  # ...or once a further step promises less cost drop than this
LM_BBOX_MARGIN = 2.0  # m, accepted fixes must lie inside the anchor bbox grown by this
LM_HUBER_C = 1.345  # sigmas, residuals beyond this are down-weighted (Huber loss)
LM_MIN_ANCHORS = 4
LM_MAX_ITER = 20
EMA_ALPHA = 0.35
EMA_RESET_AFTER = 30.0  # s


@dataclass(frozen=True, slots=True)
class Obs:
    """One range observation from an anchor at a known position."""

    x: float
    y: float
    d: float
    age: float
    weight_mult: float = 1.0


@dataclass(frozen=True, slots=True)
class Fix:
    """The result of a solve. ``x``/``y``/``accuracy`` are None without a fix."""

    x: float | None
    y: float | None
    accuracy: float | None
    n: int
    method: str
    status: str
    iterations: int = 0


class LMResult(NamedTuple):
    """Outcome of :func:`lm_refine`."""

    x: float
    y: float
    cost: float
    start_cost: float
    converged: bool
    iterations: int
    accuracy: float | None


def _usable(o: Obs) -> bool:
    """An observation the solver can use at all."""
    return (
        math.isfinite(o.x)
        and math.isfinite(o.y)
        and math.isfinite(o.d)
        and o.d >= 0
        and math.isfinite(o.age)
        and math.isfinite(o.weight_mult)
        and o.weight_mult > 0
    )


def _centroid_weight(o: Obs, v_max: float) -> float:
    """Centroid weight m / (d^2 (1 + (v age / d)^2)), with d floored so it never divides by zero."""
    d = max(o.d, CENTROID_MIN_RANGE)
    drift = v_max * max(o.age, 0.0) / d
    return o.weight_mult / (d * d * (1.0 + drift * drift))


def weighted_centroid(obs: list[Obs], v_max: float) -> tuple[float, float, float]:
    """
    Return ``(x, y, accuracy)`` for the range-weighted centroid of the anchors.

    Nearer and fresher anchors weigh more. The accuracy is a heuristic: the
    weighted RMS disagreement between the fix-to-anchor distances and the
    reported ranges, floored at 1.5 m. ``obs`` must not be empty.
    """
    sw = sx = sy = 0.0
    weights = [_centroid_weight(o, v_max) for o in obs]
    for o, w in zip(obs, weights, strict=True):
        sw += w
        sx += w * o.x
        sy += w * o.y
    cx = sx / sw
    cy = sy / sw
    se = 0.0
    for o, w in zip(obs, weights, strict=True):
        err = math.hypot(cx - o.x, cy - o.y) - o.d
        se += w * err * err
    return cx, cy, max(CENTROID_MIN_ACCURACY, math.sqrt(se / sw))


def _sym2_eig(a: float, b: float, c: float) -> tuple[float, float]:
    """Eigenvalues ``(min, max)`` of the symmetric matrix [[a, b], [b, c]]."""
    mean = 0.5 * (a + c)
    rad = math.hypot(0.5 * (a - c), b)
    return mean - rad, mean + rad


def anchor_spread(obs: list[Obs]) -> tuple[float, float]:
    """
    Return ``(lambda_min, lambda_max)`` of the weighted anchor scatter, in m^2.

    Weights are each observation's ``weight_mult``, so the result describes the
    geometry alone, not how near the device is to any one anchor.
    ``sqrt(lambda_min)`` is the spread across the best-fit line through the
    anchors: near zero means the anchors are collinear (or coincident).
    """
    sw = sx = sy = 0.0
    for o in obs:
        sw += o.weight_mult
        sx += o.weight_mult * o.x
        sy += o.weight_mult * o.y
    if sw <= 0:
        return 0.0, 0.0
    mx = sx / sw
    my = sy / sw
    sxx = sxy = syy = 0.0
    for o in obs:
        dx = o.x - mx
        dy = o.y - my
        sxx += o.weight_mult * dx * dx
        sxy += o.weight_mult * dx * dy
        syy += o.weight_mult * dy * dy
    lo, hi = _sym2_eig(sxx / sw, sxy / sw, syy / sw)
    return max(lo, 0.0), max(hi, 0.0)


def _bbox(obs: list[Obs], margin: float) -> tuple[float, float, float, float]:
    return (
        min(o.x for o in obs) - margin,
        max(o.x for o in obs) + margin,
        min(o.y for o in obs) - margin,
        max(o.y for o in obs) + margin,
    )


def _inside(x: float, y: float, box: tuple[float, float, float, float]) -> bool:
    return box[0] <= x <= box[1] and box[2] <= y <= box[3]


def _decrement(a: float, b: float, c: float, g1: float, g2: float) -> float:
    """Cost drop a full Gauss-Newton step would still promise: g'A^-1 g / 2."""
    det = a * c - b * b
    if not det > 0:
        return math.inf
    return 0.5 * (c * g1 * g1 - 2.0 * b * g1 * g2 + a * g2 * g2) / det


def lm_refine(
    obs: list[Obs],
    x0: tuple[float, float],
    *,
    n_att: float,
    sigma0: float,
    v_max: float,
    max_iter: int = LM_MAX_ITER,
) -> LMResult:
    """
    Refine a position by weighted Levenberg-Marquardt in the log domain.

    With ``k = 10 n / ln 10`` the residual of anchor ``i`` is, in dB,
    ``r_i = (k/2) ln((|x - s_i|^2 + eps^2) / (d_i^2 + eps^2))``, which is
    ``k ln(|x - s_i| / d_i)`` softened within ``eps`` (0.3 m) of the anchor so a
    zero range or a device sitting on an anchor never divides by zero. Each
    residual has variance ``sigma0^2 + (k v age / d)^2`` and weight
    ``m_i / sigma_i^2``; a Huber loss down-weights residuals beyond 1.345
    sigma, so a few bad ranges among many anchors only pull the fit linearly.

    Steps solve ``(J'WJ + lambda diag(J'WJ)) delta = -J'Wr`` in closed form,
    starting at lambda = 1e-2. Lambda follows Nielsen's schedule: on an
    accepted step it shrinks by up to 3x depending on how well the quadratic
    model predicted the cost drop, and on a rejected step it grows by 2x, 4x,
    8x... This wastes far fewer evaluations than a plain x10 / /10 schedule,
    because the log residual's curvature makes full Gauss-Newton steps
    overshoot.

    It stops after ``max_iter`` attempts (accepted or rejected), or as
    converged once a step is shorter than 0.05 m or the cost drop a further
    full Gauss-Newton step promises is below 1e-4 (the point is then within
    about 0.015 sigma of the minimum, however flat the valley).
    ``accuracy`` is ``sqrt(lambda_max((J'WJ)^-1))`` in metres at the final
    point (with the Huber weights), inflated by ``sqrt(reduced chi^2)`` when
    that exceeds 1, or None if the normal matrix is singular.
    """
    k = 10.0 * n_att / math.log(10.0)
    eps2 = LM_EPS * LM_EPS
    sx = [o.x for o in obs]
    sy = [o.y for o in obs]
    ld = [math.log(o.d * o.d + eps2) for o in obs]
    sw = []  # sqrt of each base weight, so z_i = r_i * sw_i is in sigmas
    for o in obs:
        drift = k * v_max * max(o.age, 0.0) / max(o.d, CENTROID_MIN_RANGE)
        sw.append(math.sqrt(o.weight_mult / (sigma0 * sigma0 + drift * drift)))
    count = len(obs)
    half_k = 0.5 * k
    c = LM_HUBER_C

    def evaluate(px: float, py: float, *, normal: bool) -> tuple[float, float, float, float, float, float]:
        """Return (cost, a, b, cc, g1, g2): Huber cost and, if asked, J'WJ and J'Wr."""
        cost = a = b = cc = g1 = g2 = 0.0
        for i in range(count):
            dx = px - sx[i]
            dy = py - sy[i]
            q = dx * dx + dy * dy + eps2
            r = half_k * (math.log(q) - ld[i])
            z = abs(r * sw[i])
            if z <= c:
                cost += 0.5 * z * z
                rw = 1.0
            else:
                cost += c * z - 0.5 * c * c
                rw = c / z
            if normal:
                w = sw[i] * sw[i] * rw
                jx = k * dx / q
                jy = k * dy / q
                a += w * jx * jx
                b += w * jx * jy
                cc += w * jy * jy
                g1 += w * jx * r
                g2 += w * jy * r
        return cost, a, b, cc, g1, g2

    x, y = x0
    cost, a, b, cc, g1, g2 = evaluate(x, y, normal=True)
    start_cost = cost
    lam = LM_LAMBDA0
    nu = 2.0
    converged = False
    iterations = 0
    while iterations < max_iter:
        iterations += 1
        # Marquardt damping scales the diagonal; a tiny floor keeps a flat
        # direction (all anchors far away on one side) solvable.
        da = lam * max(a, 1e-12)
        dc = lam * max(cc, 1e-12)
        a_d = a + da
        c_d = cc + dc
        det = a_d * c_d - b * b
        if not det > 0:  # only on non-finite input
            break
        step_x = (-c_d * g1 + b * g2) / det
        step_y = (b * g1 - a_d * g2) / det
        step = math.hypot(step_x, step_y)
        new_cost = evaluate(x + step_x, y + step_y, normal=False)[0]
        # Reduction the local quadratic model predicted for this step.
        predicted = 0.5 * (step_x * (da * step_x - g1) + step_y * (dc * step_y - g2))
        if new_cost < cost:
            # predicted > 0 for any non-zero LM step; the floor guards round-off.
            rho = (cost - new_cost) / max(predicted, 1e-300)
            x += step_x
            y += step_y
            cost, a, b, cc, g1, g2 = evaluate(x, y, normal=True)
            lam = max(lam * max(1.0 / 3.0, 1.0 - (2.0 * rho - 1.0) ** 3), 1e-9)
            nu = 2.0
            if step < LM_STEP_TOL or _decrement(a, b, cc, g1, g2) < LM_DECREMENT_TOL:
                converged = True
                break
        elif step < LM_STEP_TOL:
            # Even a short step no longer helps: we are at the minimum.
            converged = True
            break
        else:
            lam *= nu
            nu *= 2.0
    lo, _ = _sym2_eig(a, b, cc)
    accuracy = None
    if lo > 0:
        # Scale by the reduced chi-squared when the ranges disagree more than
        # sigma0 predicts, so a poor fit does not report a tight radius.
        chi2 = 2.0 * cost / max(count - 2, 1)
        accuracy = math.sqrt(max(chi2, 1.0) / lo)
    return LMResult(x, y, cost, start_cost, converged, iterations, accuracy)


def _prev_xy(prev: Fix | tuple[float, float] | None) -> tuple[float, float] | None:
    """Extract a finite warm-start point from a previous Fix or ``(x, y)``."""
    if prev is None:
        return None
    if isinstance(prev, Fix):
        if prev.x is None or prev.y is None:
            return None
        px, py = prev.x, prev.y
    else:
        px, py = prev
    if math.isfinite(px) and math.isfinite(py):
        return px, py
    return None


def solve(
    obs: list[Obs],
    *,
    n_att: float,
    v_max: float,
    min_anchors: int = MIN_ANCHORS,
    use_lsq: bool = False,
    prev: Fix | tuple[float, float] | None = None,
    sigma0: float = SIGMA0_DB,
) -> Fix:
    """
    Estimate a 2D position from range observations.

    Observations with non-finite values, negative ranges or non-positive
    weights are dropped. Then:

    * fewer than ``min_anchors`` left: ``insufficient_anchors``, no position;
    * anchors (nearly) on a line: the centroid, status ``collinear``, accuracy
      inflated to at least half the anchor spread along the line; LM is never
      tried;
    * otherwise the weighted centroid (method ``centroid``, status ``ok``).

    With ``use_lsq`` and at least 4 anchors, the centroid is refined by
    :func:`lm_refine`, warm-started from ``prev`` when that lies near the
    anchors. The LM result (method ``lsq``) is accepted only if it converged,
    its cost is no worse than the centroid's, and it lies inside the anchor
    bounding box grown by 2 m. If it did not converge the centroid is returned
    with status ``not_converged``; if it converged somewhere unacceptable the
    centroid is returned with status ``ok``.
    """
    good = [o for o in obs if _usable(o)]
    n = len(good)
    if n == 0 or n < min_anchors:
        return Fix(None, None, None, n, METHOD_NONE, STATUS_INSUFFICIENT)

    cx, cy, c_acc = weighted_centroid(good, v_max)
    lo, hi = anchor_spread(good)
    if math.sqrt(lo) < COLLINEAR_SPREAD:
        return Fix(cx, cy, max(c_acc, math.sqrt(hi) / 2.0), n, METHOD_CENTROID, STATUS_COLLINEAR)

    if not use_lsq or n < LM_MIN_ANCHORS or not n_att > 0:
        return Fix(cx, cy, c_acc, n, METHOD_CENTROID, STATUS_OK)

    box = _bbox(good, LM_BBOX_MARGIN)
    start = _prev_xy(prev)
    if start is None or not _inside(start[0], start[1], box):
        start = (cx, cy)
    res = lm_refine(good, start, n_att=n_att, sigma0=sigma0, v_max=v_max, max_iter=LM_MAX_ITER)
    if not res.converged:
        return Fix(cx, cy, c_acc, n, METHOD_CENTROID, STATUS_NOT_CONVERGED, res.iterations)
    if start == (cx, cy):
        centroid_cost = res.start_cost
    else:
        centroid_cost = lm_refine(good, (cx, cy), n_att=n_att, sigma0=sigma0, v_max=v_max, max_iter=0).cost
    if res.accuracy is not None and res.cost <= centroid_cost and _inside(res.x, res.y, box):
        return Fix(res.x, res.y, res.accuracy, n, METHOD_LSQ, STATUS_OK, res.iterations)
    return Fix(cx, cy, c_acc, n, METHOD_CENTROID, STATUS_OK, res.iterations)


@dataclass(frozen=True, slots=True)
class SmoothState:
    """Display-smoothing state for one device, kept by the caller between solves."""

    x: float
    y: float
    stamp: float
    floor_id: str | None


def smooth(
    state: SmoothState | None,
    x: float,
    y: float,
    stamp: float,
    floor_id: str | None,
    *,
    alpha: float = EMA_ALPHA,
    reset_after: float = EMA_RESET_AFTER,
) -> SmoothState:
    """
    Blend a new fix into the displayed position with an EMA.

    ``x_t = alpha * x_new + (1 - alpha) * x_{t-1}``. The filter restarts at the
    new fix when there is no previous state, the previous one is more than
    ``reset_after`` seconds old (or from the future), or the floor changed.
    This smooths the display only; report accuracy unsmoothed. Returns the new
    state, whose ``x``/``y`` are the values to publish.
    """
    if state is None or state.floor_id != floor_id or not 0 <= stamp - state.stamp <= reset_after:
        return SmoothState(x, y, stamp, floor_id)
    keep = 1.0 - alpha
    return SmoothState(alpha * x + keep * state.x, alpha * y + keep * state.y, stamp, floor_id)
