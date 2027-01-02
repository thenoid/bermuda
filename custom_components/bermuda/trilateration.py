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
  few wildly wrong ranges cannot drag the fit far, starts from the centroid (or
  the previous fix), is retried from the circle of the shortest range only if
  that run does not reach a true minimum, and is only accepted when it
  converges to a true minimum (not a saddle), is no worse than the centroid and
  stays near the anchors.
* A display-only EMA (:func:`smooth`) steadies the published position.

Every tunable of a solve (the anchor minimums, whether and when to try LM, the
base noise, the warm-start age limit and the display EMA) is a field of
:class:`SolverParams`, and :func:`solve_ranges` is the one entry point that
applies them. The live pipeline (``positioning.solve_device``), the
calibration's position check (``calibration.evaluate_point``) and the offline
replay (``scripts/trilat_eval.py``) all call it with :data:`DEFAULT_PARAMS`,
so what the tools measure is what runs live. The coordinator holds the live
set as ``solver_params`` and hands it to both the live solve and the
``calibration_solve`` service, so the two can never drift apart.

All per-solve work is O(N) in the number of anchors with a handful of small
lists; the 2x2 normal equations are solved in closed form. :func:`solve` never
raises: inputs too extreme to use give ``insufficient_anchors``, and a failed
refinement falls back to the centroid.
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
LM_STEP_TOL = 0.02  # m, converged once a full Gauss-Newton step would be shorter than this...
LM_DECREMENT_TOL = 1e-4  # ...and would promise a cost drop below this
LM_ESCAPE_STEPS = (0.05, 0.1, 0.2, 0.4, 0.8)  # m, probed along negative curvature at a saddle
LM_RING_STARTS = 8  # LM retry starts probed on the circle of the shortest range
LM_BBOX_MARGIN = 2.0  # m, accepted fixes must lie inside the anchor bbox grown by this
LM_HUBER_C = 1.345  # sigmas, residuals beyond this are down-weighted (Huber loss)
LM_MIN_ANCHORS = 4
LM_MAX_ITER = 20
EMA_ALPHA = 0.35
EMA_RESET_AFTER = 30.0  # s
WARM_START_MAX_AGE = 30.0  # s, an older previous fix is not used as the LM start point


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


@dataclass(frozen=True, slots=True)
class SolverParams:
    """
    The tunables of a solve, in one place. See :func:`solve_ranges`.

    * ``min_anchors``: fewer usable ranges than this give no fix
      (``insufficient_anchors``).
    * ``use_lsq``: try the Levenberg-Marquardt refinement at all (off gives
      the plain weighted centroid, as the replay's centroid configuration).
    * ``lsq_min_anchors``: LM is only tried with at least this many usable
      ranges (and never on collinear anchors).
    * ``sigma0``: base range noise in dB for the LM weights.
    * ``warm_start_max_age``: a previous fix older than this many seconds is
      not used as the LM start point (it no longer says where the device is:
      this is also the stale time and the EMA reset time).
    * ``ema_alpha`` / ``ema_reset_after``: the display smoothing of
      :func:`smooth`.
    """

    min_anchors: int = MIN_ANCHORS
    use_lsq: bool = True
    lsq_min_anchors: int = LM_MIN_ANCHORS
    sigma0: float = SIGMA0_DB
    warm_start_max_age: float = WARM_START_MAX_AGE
    ema_alpha: float = EMA_ALPHA
    ema_reset_after: float = EMA_RESET_AFTER


DEFAULT_PARAMS = SolverParams()
"""The parameters the live pipeline, the calibration and the offline replay use."""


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


def weighted_centroid(obs: list[Obs], v_max: float) -> tuple[float, float, float] | None:
    """
    Return ``(x, y, accuracy)`` for the range-weighted centroid of the anchors.

    Nearer and fresher anchors weigh more. The accuracy is a heuristic: the
    weighted RMS disagreement between the fix-to-anchor distances and the
    reported ranges, floored at 1.5 m.

    Returns None when there is no usable centroid: ``obs`` is empty, or the
    inputs are so extreme (ranges or ages near the float limit, huge weight
    multipliers) that the weights sum to zero or overflow, or the result is
    not finite.
    """
    sw = sx = sy = 0.0
    weights = [_centroid_weight(o, v_max) for o in obs]
    for o, w in zip(obs, weights, strict=True):
        sw += w
        sx += w * o.x
        sy += w * o.y
    if not (sw > 0 and math.isfinite(sw)):
        return None
    cx = sx / sw
    cy = sy / sw
    if not (math.isfinite(cx) and math.isfinite(cy)):
        return None
    se = 0.0
    for o, w in zip(obs, weights, strict=True):
        err = math.hypot(cx - o.x, cy - o.y) - o.d
        se += w * err * err
    accuracy = max(CENTROID_MIN_ACCURACY, math.sqrt(se / sw))
    if not math.isfinite(accuracy):
        return None
    return cx, cy, accuracy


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


def _gn_step_length(a: float, b: float, c: float, g1: float, g2: float) -> float:
    """Length of the full (undamped) Gauss-Newton step -A^-1 g: the model's distance to the minimum."""
    det = a * c - b * b
    if not det > 0:
        return math.inf
    return math.hypot(c * g1 - b * g2, a * g2 - b * g1) / det


def _near_minimum(a: float, b: float, c: float, g1: float, g2: float) -> bool:
    """
    First-order convergence test at the current point.

    Both the distance to the minimum and the cost drop that a full
    Gauss-Newton step predicts must be small. The length of the damped step
    just taken is not enough: near an anchor, or just outside the hull, heavy
    damping makes steps short long before the minimum is reached.
    """
    return _gn_step_length(a, b, c, g1, g2) < LM_STEP_TOL and _decrement(a, b, c, g1, g2) < LM_DECREMENT_TOL


class _LogModel:
    """The weighted, Huber-robust log-range cost of :func:`lm_refine`, set up once per solve."""

    __slots__ = ("c", "count", "eps2", "half_k", "k", "ld", "sw", "sx", "sy")

    def __init__(self, obs: list[Obs], n_att: float, sigma0: float, v_max: float) -> None:
        self.k = k = 10.0 * n_att / math.log(10.0)
        self.half_k = 0.5 * k
        self.eps2 = eps2 = LM_EPS * LM_EPS
        self.c = LM_HUBER_C
        self.count = len(obs)
        self.sx = [o.x for o in obs]
        self.sy = [o.y for o in obs]
        self.ld = [math.log(o.d * o.d + eps2) for o in obs]
        self.sw = []  # sqrt of each base weight, so z_i = r_i * sw_i is in sigmas
        for o in obs:
            drift = k * v_max * max(o.age, 0.0) / max(o.d, CENTROID_MIN_RANGE)
            self.sw.append(math.sqrt(o.weight_mult / (sigma0 * sigma0 + drift * drift)))

    def evaluate(self, px: float, py: float, *, normal: bool) -> tuple[float, float, float, float, float, float]:
        """Return (cost, a, b, cc, g1, g2): Huber cost and, if asked, J'WJ and J'Wr."""
        k, half_k, eps2, c = self.k, self.half_k, self.eps2, self.c
        sx, sy, ld, sw = self.sx, self.sy, self.ld, self.sw
        cost = a = b = cc = g1 = g2 = 0.0
        for i in range(self.count):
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

    def cost(self, px: float, py: float) -> float:
        """Huber cost at a point."""
        return self.evaluate(px, py, normal=False)[0]

    def hessian(self, px: float, py: float) -> tuple[float, float, float]:
        """
        The cost's true Hessian ``[[a, b], [b, c]]``, second-order residual terms included.

        Each residual's Hessian is ``k (I / q - 2 d d' / q^2)``. Inside the
        Huber threshold a term contributes ``w (J J' + r H_r)``; beyond it the
        loss is linear in ``|r|``, so only ``c sw sign(r) H_r``.
        """
        k, half_k, eps2, c = self.k, self.half_k, self.eps2, self.c
        sx, sy, ld, sw = self.sx, self.sy, self.ld, self.sw
        ha = hb = hc = 0.0
        for i in range(self.count):
            dx = px - sx[i]
            dy = py - sy[i]
            q = dx * dx + dy * dy + eps2
            q2 = q * q
            r = half_k * (math.log(q) - ld[i])
            rxx = k * (1.0 / q - 2.0 * dx * dx / q2)
            rxy = -2.0 * k * dx * dy / q2
            ryy = k * (1.0 / q - 2.0 * dy * dy / q2)
            if abs(r * sw[i]) <= c:
                w = sw[i] * sw[i]
                jx = k * dx / q
                jy = k * dy / q
                ha += w * (jx * jx + r * rxx)
                hb += w * (jx * jy + r * rxy)
                hc += w * (jy * jy + r * ryy)
            else:
                s = c * sw[i] * math.copysign(1.0, r)
                ha += s * rxx
                hb += s * rxy
                hc += s * ryy
        return ha, hb, hc

    def escape_saddle(self, px: float, py: float, cost: float) -> tuple[float, float] | None:
        """
        Look for a lower-cost point along the true Hessian's most negative direction.

        Gauss-Newton drops the residuals' second derivatives, so it cannot
        tell a minimum from a saddle. Near an anchor the low-cost valley is a
        ring around it, and the pull of the far anchors makes the inner side
        of that ring a saddle where LM would otherwise stop. Returns the best
        lower-cost point probed, or None at a true minimum.
        """
        ha, hb, hc = self.hessian(px, py)
        lo, _ = _sym2_eig(ha, hb, hc)
        if not lo < 0:
            return None
        # Eigenvector for lo: take the better-conditioned row of (H - lo I) e = 0.
        if abs(ha - lo) >= abs(hc - lo):
            ex, ey = -hb, ha - lo
        else:
            ex, ey = hc - lo, -hb
        norm = math.hypot(ex, ey)
        if not norm > 0:  # H = lo I: every direction is equally negative
            ex, ey, norm = 1.0, 0.0, 1.0
        ex /= norm
        ey /= norm
        best = None
        for t in LM_ESCAPE_STEPS:
            for tx, ty in ((px + t * ex, py + t * ey), (px - t * ex, py - t * ey)):
                if (tc := self.cost(tx, ty)) < cost:
                    best, cost = (tx, ty), tc
        return best


def _lm_run(model: _LogModel, x0: tuple[float, float], max_iter: int) -> LMResult:
    """Run LM on a prepared model; see :func:`lm_refine`."""
    x, y = x0
    cost, a, b, cc, g1, g2 = model.evaluate(x, y, normal=True)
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
        new_cost = model.cost(x + step_x, y + step_y)
        # Reduction the local quadratic model predicted for this step.
        predicted = 0.5 * (step_x * (da * step_x - g1) + step_y * (dc * step_y - g2))
        if new_cost < cost:
            # predicted > 0 for any non-zero LM step; the floor guards round-off.
            # rho >= 1 already gives the largest shrink, and capping it keeps
            # the cube below from overflowing.
            rho = min((cost - new_cost) / max(predicted, 1e-300), 1.0)
            x += step_x
            y += step_y
            cost, a, b, cc, g1, g2 = model.evaluate(x, y, normal=True)
            lam = max(lam * max(1.0 / 3.0, 1.0 - (2.0 * rho - 1.0) ** 3), 1e-9)
            nu = 2.0
        else:
            lam *= nu
            nu *= 2.0
        if _near_minimum(a, b, cc, g1, g2):
            escape = model.escape_saddle(x, y, cost)
            if escape is None:
                converged = True
                break
            x, y = escape
            cost, a, b, cc, g1, g2 = model.evaluate(x, y, normal=True)
            lam = LM_LAMBDA0
            nu = 2.0
    lo, _ = _sym2_eig(a, b, cc)
    accuracy = None
    if lo > 0:
        # Scale by the reduced chi-squared when the ranges disagree more than
        # sigma0 predicts, so a poor fit does not report a tight radius.
        chi2 = 2.0 * cost / max(model.count - 2, 1)
        accuracy = math.sqrt(max(chi2, 1.0) / lo)
    return LMResult(x, y, cost, start_cost, converged, iterations, accuracy)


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
    converged at a proper minimum: a full Gauss-Newton step from the current
    point would be shorter than ``LM_STEP_TOL`` *and* promise a cost drop
    below 1e-4, and the cost's true Hessian shows no descent direction there.
    At a Gauss-Newton stationary point that is really a saddle, it steps
    along the negative curvature and carries on (this is what happens on the
    inner side of the ring of low cost around a near anchor). A short damped
    step alone is never convergence.

    ``accuracy`` is ``sqrt(lambda_max((J'WJ)^-1))`` in metres at the final
    point (with the Huber weights), inflated by ``sqrt(reduced chi^2)`` when
    that exceeds 1, or None if the normal matrix is singular.
    """
    return _lm_run(_LogModel(obs, n_att, sigma0, v_max), x0, max_iter)


def _prev_xy(prev: object) -> tuple[float, float] | None:
    """
    Extract a finite warm-start point from a previous Fix or ``(x, y)``.

    Anything else (None, a Fix without a position, a pair holding None or
    non-numbers, a sequence of the wrong length) gives None: a bad hint only
    costs the warm start, never the solve.
    """
    if prev is None:
        return None
    try:
        if isinstance(prev, Fix):
            px, py = prev.x, prev.y
        else:
            px, py = prev  # type: ignore[misc]
        if isinstance(px, bool) or isinstance(py, bool):
            return None
        px = float(px)  # type: ignore[arg-type]
        py = float(py)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    if math.isfinite(px) and math.isfinite(py):
        return px, py
    return None


def _lm_start(
    model: _LogModel,
    *,
    centroid: tuple[float, float],
    centroid_cost: float,
    prev: object,
    box: tuple[float, float, float, float],
) -> tuple[float, float]:
    """Pick the LM starting point: ``prev`` when it lies near the anchors and costs less than the centroid."""
    warm = _prev_xy(prev)
    if warm is not None and _inside(warm[0], warm[1], box) and model.cost(*warm) < centroid_cost:
        return warm
    return centroid


def _ring_start(model: _LogModel, obs: list[Obs]) -> tuple[float, float]:
    """
    The lowest-cost of ``LM_RING_STARTS`` points on the circle of the shortest range round its anchor.

    The centroid is pulled hard toward a near anchor, often onto the wrong side
    of that circle, where LM has to crawl round it (or stop at the saddle
    there). A start on the circle skips that, so it is the retry when the
    first run does not converge.
    """
    near = min(obs, key=lambda o: o.d)
    ring = [
        (near.x + near.d * math.cos(ang), near.y + near.d * math.sin(ang))
        for ang in (2.0 * math.pi * j / LM_RING_STARTS for j in range(LM_RING_STARTS))
    ]
    return min(ring, key=lambda pt: model.cost(*pt))


def _no_fix(n: int) -> Fix:
    return Fix(None, None, None, n, METHOD_NONE, STATUS_INSUFFICIENT)


def _usable_obs(obs: object) -> list[Obs]:
    """The observations the solver can use; anything malformed (or ``obs`` not being a list) is dropped."""
    try:
        items = list(obs)  # type: ignore[call-overload]
    except TypeError:
        return []
    good = []
    for o in items:
        try:
            if _usable(o):
                good.append(o)
        except (TypeError, AttributeError, ArithmeticError):
            continue
    return good


_SOLVE_ERRORS = (ArithmeticError, ValueError, TypeError)
"""What the solver's last-resort guards catch (the explicit checks should make them unreachable)."""


def solve(
    obs: list[Obs],
    *,
    n_att: float,
    v_max: float,
    min_anchors: int = MIN_ANCHORS,
    use_lsq: bool = False,
    prev: Fix | tuple[float, float] | None = None,
    sigma0: float = SIGMA0_DB,
    lsq_min_anchors: int = LM_MIN_ANCHORS,
) -> Fix:
    """
    Estimate a 2D position from range observations. Never raises.

    Observations with non-finite or missing values, negative ranges or
    non-positive weights (or that are not observations at all) are dropped.
    Then:

    * fewer than ``min_anchors`` left, or values so extreme that the centroid
      over- or underflows: ``insufficient_anchors``, no position;
    * anchors (nearly) on a line: the centroid, status ``collinear``, accuracy
      inflated to at least half the anchor spread along the line; LM is never
      tried;
    * otherwise the weighted centroid (method ``centroid``, status ``ok``).

    With ``use_lsq`` and at least ``lsq_min_anchors`` anchors, the centroid is refined by
    :func:`lm_refine`, started from ``prev`` when that lies near the anchors
    and costs less than the centroid, else from the centroid. Only if that run
    does not converge is it retried from the best of a few points on the
    circle of the shortest range (see :func:`_ring_start`). A converged run is
    never at a saddle: :func:`lm_refine` only reports convergence where the
    true Hessian has no negative curvature. The LM result (method ``lsq``) is
    accepted only if it converged, its cost is no worse than the centroid's,
    and it lies inside the anchor bounding box grown by 2 m. If it did not
    converge (or the refinement failed outright) the centroid is returned with
    status ``not_converged``; if it converged somewhere unacceptable the
    centroid is returned with status ``ok``. ``iterations`` counts every LM
    iteration run.

    A bad ``prev`` (None values, wrong shape) is ignored. An error in the
    refinement never discards the centroid.
    """
    good = _usable_obs(obs)
    n = len(good)
    try:
        if n == 0 or n < min_anchors:
            return _no_fix(n)
        base = _centroid_fix(good, v_max)
    except _SOLVE_ERRORS:
        # Defence in depth: a solve runs for every device on every update and must not raise.
        return _no_fix(n)
    if base.status != STATUS_OK or not use_lsq or n < lsq_min_anchors:
        return base
    centroid = (base.x, base.y, base.accuracy)
    try:
        return _refine(centroid, good, n_att=n_att, v_max=v_max, prev=prev, sigma0=sigma0)  # type: ignore[arg-type]
    except _SOLVE_ERRORS:
        return Fix(base.x, base.y, base.accuracy, n, METHOD_CENTROID, STATUS_NOT_CONVERGED)


def warm_start(
    prev: Fix | tuple[float, float] | None, prev_age: float, params: SolverParams = DEFAULT_PARAMS
) -> Fix | tuple[float, float] | None:
    """
    The warm-start rule: ``prev`` if it is at most ``params.warm_start_max_age`` seconds old, else None.

    A negative (from the future), non-finite or non-numeric age also drops it.
    """
    try:
        fresh = 0.0 <= prev_age <= params.warm_start_max_age
    except TypeError:
        return None
    return prev if fresh else None


def solve_ranges(
    obs: list[Obs],
    *,
    n_att: float,
    v_max: float,
    params: SolverParams = DEFAULT_PARAMS,
    prev: Fix | tuple[float, float] | None = None,
    prev_age: float = 0.0,
) -> Fix:
    """
    Solve with ``params``: the one entry point for the live pipeline, the calibration and the replay.

    ``prev`` is the previous raw fix for the LM warm start and ``prev_age``
    how many seconds ago it was solved; it is used only under the
    :func:`warm_start` rule. Everything else is :func:`solve`, which also
    applies the LM gates (``params.use_lsq``, ``params.lsq_min_anchors``,
    not collinear). Never raises.
    """
    return solve(
        obs,
        n_att=n_att,
        v_max=v_max,
        min_anchors=params.min_anchors,
        use_lsq=params.use_lsq,
        lsq_min_anchors=params.lsq_min_anchors,
        prev=warm_start(prev, prev_age, params),
        sigma0=params.sigma0,
    )


def _centroid_fix(good: list[Obs], v_max: float) -> Fix:
    """The centroid stage of :func:`solve`: ok, collinear, or no fix."""
    n = len(good)
    centroid = weighted_centroid(good, v_max)
    if centroid is None:
        return _no_fix(n)
    cx, cy, c_acc = centroid
    lo, hi = anchor_spread(good)
    if math.sqrt(lo) < COLLINEAR_SPREAD:
        return Fix(cx, cy, max(c_acc, math.sqrt(hi) / 2.0), n, METHOD_CENTROID, STATUS_COLLINEAR)
    return Fix(cx, cy, c_acc, n, METHOD_CENTROID, STATUS_OK)


def _refine(
    centroid: tuple[float, float, float],
    good: list[Obs],
    *,
    n_att: float,
    v_max: float,
    prev: object,
    sigma0: float,
) -> Fix:
    """The LM stage of :func:`solve`, refining an ok centroid ``(x, y, accuracy)``."""
    n = len(good)
    cx, cy, c_acc = centroid
    if not n_att > 0:
        return Fix(cx, cy, c_acc, n, METHOD_CENTROID, STATUS_OK)
    box = _bbox(good, LM_BBOX_MARGIN)
    model = _LogModel(good, n_att, sigma0, v_max)
    centroid_cost = model.cost(cx, cy)
    start = _lm_start(model, centroid=(cx, cy), centroid_cost=centroid_cost, prev=prev, box=box)
    res = _lm_run(model, start, LM_MAX_ITER)
    iterations = res.iterations
    if not res.converged:
        # Convergence already means a true minimum (escape_saddle found no
        # descent direction there), so only a run that did not converge is retried.
        retry = _lm_run(model, _ring_start(model, good), LM_MAX_ITER)
        iterations += retry.iterations
        if retry.converged:
            res = retry
    if not res.converged:
        return Fix(cx, cy, c_acc, n, METHOD_CENTROID, STATUS_NOT_CONVERGED, iterations)
    if (
        res.accuracy is not None
        and math.isfinite(res.accuracy)
        and res.cost <= centroid_cost
        and _inside(res.x, res.y, box)
    ):
        return Fix(res.x, res.y, res.accuracy, n, METHOD_LSQ, STATUS_OK, iterations)
    return Fix(cx, cy, c_acc, n, METHOD_CENTROID, STATUS_OK, iterations)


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
) -> SmoothState | None:
    """
    Blend a new fix into the displayed position with an EMA.

    ``x_t = alpha * x_new + (1 - alpha) * x_{t-1}``. The filter restarts at the
    new fix when there is no previous state, the previous one is more than
    ``reset_after`` seconds old (or from the future), or the floor changed.
    This smooths the display only; report accuracy unsmoothed. Returns the new
    state, whose ``x``/``y`` are the values to publish.

    NaN or infinity is never carried forward: a non-finite fix (or stamp)
    leaves ``state`` unchanged (which may be None), a non-finite previous
    state is discarded, and a blend that overflows restarts at the new fix.
    """
    if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(stamp)):
        return state
    if (
        state is None
        or not (math.isfinite(state.x) and math.isfinite(state.y) and math.isfinite(state.stamp))
        or state.floor_id != floor_id
        or not 0 <= stamp - state.stamp <= reset_after
    ):
        return SmoothState(x, y, stamp, floor_id)
    keep = 1.0 - alpha
    sx = alpha * x + keep * state.x
    sy = alpha * y + keep * state.y
    if not (math.isfinite(sx) and math.isfinite(sy)):
        return SmoothState(x, y, stamp, floor_id)
    return SmoothState(sx, sy, stamp, floor_id)
