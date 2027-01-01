"""
Room shapes for Bermuda: which drawn room an estimated position is in.

This module is plain geometry. Like ``trilateration.py`` it must not import
Home Assistant (``scripts/trilat_eval.py`` loads it by file path), so it is
cheap to import and easy to test. The glue that reads the options and writes
results onto devices is in ``positioning.py``.

Rooms
-----
A room is a simple polygon (its outline, at least 3 corners) in the same
global metre frame as the scanner positions, on one floor. Holes are not
supported: a room drawn around another room (an island, a courtyard) also
covers the inner room, so draw such rooms as separate shapes that do not
overlap. Rooms should not overlap; touching along a shared wall is fine.

Classification
--------------
A fix is ``(x, y, accuracy, floor_id)``. The fix is treated as an isotropic
2D Gaussian centred on ``(x, y)``, whose 68% circle is the reported accuracy
(Bermuda aims for the truth to be inside the accuracy circle about 68% of the
time). Each room on the fix's floor gets the probability *mass* of that
Gaussian inside its outline, integrated with a fixed set of
:data:`QUADRATURE_POINTS` points (deterministic, so the same fix always gives
the same answer).

* If the centre of the fix is outside every room (by more than
  :data:`EDGE_TOLERANCE`, which absorbs the wall thickness between rooms that
  were measured inside their walls), the answer is "no room".
* Otherwise the room with the largest mass wins. This is the most probable
  room under a prior that is uniform over floor area; it uses the whole
  accuracy circle, so a fix near a wall with a large accuracy can go to the
  bigger neighbouring room, and small rooms (closets) are only chosen once
  the fix is good enough to tell them apart. That is deliberate: it trades
  some recall in tiny rooms for far fewer false claims.
* The confidence is the mass of the chosen room (0-1): the probability, under
  the accuracy model, that the device is in that room. For "no room" it is the
  mass outside all rooms.

Hysteresis (:class:`RoomTracker`): the published room only changes when the
new room beats the current one by :data:`SWITCH_MARGIN` of mass, when it has
been the best room for :data:`SWITCH_FIXES` fixes in a row, or when the
current room has all but lost the fix (mass below :data:`LEAVE_MASS`, or it is
not on the fix's floor). Going to "no room" always needs the streak (or the
current room losing the fix), because the rooms around a drawn room may not
be drawn at all. Jitter along a wall therefore does not flip the room on
every fix.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

Point = tuple[float, float]

MIN_POINTS = 3
MIN_AREA = 0.25  # m^2. A smaller outline is almost certainly a typo.
MAX_POINTS = 100  # more corners than any room needs; keeps the per-fix cost bounded
EDGE_EPS = 1e-6  # m. Points this close to an edge are on it (so inside)
EDGE_TOLERANCE = 0.3  # m. A fix centre this close outside a room still counts as in a room
OVERLAP_WARN_AREA = 0.2  # m^2. Rooms sharing more than this are reported as overlapping

COVERAGE = 0.68  # fraction of the fix's Gaussian inside its accuracy circle
ACCURACY_TO_SIGMA = 1.0 / math.sqrt(-2.0 * math.log(1.0 - COVERAGE))  # about 1/1.51
MIN_SIGMA = 0.3  # m, floor for the Gaussian's spread (also used without an accuracy)
QUADRATURE_POINTS = 64
SWITCH_MARGIN = 0.15  # mass by which a new room must beat the current one to switch at once
SWITCH_FIXES = 3  # ...or the number of consecutive fixes it must be the best room
LEAVE_MASS = 0.05  # below this mass the current room is left at once

ERROR_FORMAT = "room_points_format"
ERROR_TOO_FEW = "room_too_few_points"
ERROR_TOO_MANY = "room_too_many_points"
ERROR_NOT_FINITE = "room_points_not_finite"
ERROR_DEGENERATE = "room_degenerate"
ERROR_SELF_INTERSECTING = "room_self_intersecting"


def _vogel_offsets(n: int) -> tuple[Point, ...]:
    """
    Unit-sigma offsets of ``n`` equal-weight points that sample a 2D standard Gaussian.

    Radii are the Rayleigh quantiles at ``(k + 0.5) / n``; angles step by the
    golden angle, so the points spread evenly in every direction.
    """
    golden = math.pi * (3.0 - math.sqrt(5.0))
    out = []
    for k in range(n):
        radius = math.sqrt(-2.0 * math.log(1.0 - (k + 0.5) / n))
        out.append((radius * math.cos(k * golden), radius * math.sin(k * golden)))
    return tuple(out)


_OFFSETS = _vogel_offsets(QUADRATURE_POINTS)
_REACH = max(math.hypot(dx, dy) for dx, dy in _OFFSETS)  # in sigmas


class PolygonError(ValueError):
    """An outline that cannot be used. ``code`` is one of the ``ERROR_*`` constants."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail


# --------------------------------------------------------------------------------------
# Text format
# --------------------------------------------------------------------------------------

_PAIR_SPLIT = re.compile(r"[;\n]+")
_NUMBER_SPLIT = re.compile(r"[,\s]+")
_BRACKET_PAIR = re.compile(r"[\])]\s*,\s*[\[(]")
_BRACKET = re.compile(r"[\[\]()]")


def parse_points(text: str) -> list[Point]:
    """
    Parse ``"x,y; x,y; ..."`` (metres) into points.

    Corners are separated by ``;`` or new lines, and the two numbers of a
    corner by a comma and/or spaces, so ``"0,0; 4.2,0; 4.2,3.5; 0,3.5"`` and
    one ``"0 0"`` per line both work. Brackets are ignored, so
    ``[[0, 0], [4.2, 0], ...]`` is accepted too. Raises :class:`PolygonError`.
    """
    if not isinstance(text, str):
        raise PolygonError(ERROR_FORMAT, "expected text")
    # "[[0, 0], [4, 0]]" or "(0,0), (4,0)": the comma between brackets separates corners.
    cleaned = _BRACKET.sub(" ", _BRACKET_PAIR.sub(";", text))
    points: list[Point] = []
    for raw in _PAIR_SPLIT.split(cleaned):
        chunk = raw.strip().strip(",").strip()
        if not chunk:
            continue
        parts = [p for p in _NUMBER_SPLIT.split(chunk) if p]
        if len(parts) != 2:
            raise PolygonError(ERROR_FORMAT, chunk)
        try:
            x, y = float(parts[0]), float(parts[1])
        except ValueError as err:
            raise PolygonError(ERROR_FORMAT, chunk) from err
        points.append((x, y))
    return points


def _fmt(value: float) -> str:
    text = f"{value:.3f}".rstrip("0").rstrip(".")
    return "0" if text in {"-0", ""} else text


def format_points(points: Iterable[Sequence[float]]) -> str:
    """The text format of :func:`parse_points`, eg ``"0,0; 4.2,0; 4.2,3.5"``."""
    return "; ".join(f"{_fmt(float(p[0]))},{_fmt(float(p[1]))}" for p in points)


# --------------------------------------------------------------------------------------
# Geometry
# --------------------------------------------------------------------------------------


def polygon_area(points: Sequence[Point]) -> float:
    """Signed area (shoelace): positive for anticlockwise corners."""
    total = 0.0
    n = len(points)
    for i in range(n):
        x1, y1 = points[i]
        x2, y2 = points[(i + 1) % n]
        total += x1 * y2 - x2 * y1
    return total / 2.0


def _cross(o: Point, a: Point, b: Point) -> float:
    """The cross product (a - o) x (b - o): positive if o, a, b turn anticlockwise."""
    return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])


def _segment_distance_sq(p: Point, a: Point, b: Point) -> float:
    """Squared distance from p to the segment a-b."""
    px, py = p
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    length_sq = dx * dx + dy * dy
    if length_sq <= 0.0:
        return (px - ax) ** 2 + (py - ay) ** 2
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length_sq))
    cx, cy = ax + t * dx, ay + t * dy
    return (px - cx) ** 2 + (py - cy) ** 2


def _on_segment(p: Point, a: Point, b: Point) -> bool:
    """True if a point already known to be collinear with a-b lies within its bounding box."""
    return (
        min(a[0], b[0]) - EDGE_EPS <= p[0] <= max(a[0], b[0]) + EDGE_EPS
        and min(a[1], b[1]) - EDGE_EPS <= p[1] <= max(a[1], b[1]) + EDGE_EPS
    )


def segments_intersect(a: Point, b: Point, c: Point, d: Point) -> bool:
    """True if segments a-b and c-d share any point (touching and collinear overlap included)."""
    d1 = _cross(c, d, a)
    d2 = _cross(c, d, b)
    d3 = _cross(a, b, c)
    d4 = _cross(a, b, d)
    eps = EDGE_EPS
    if ((d1 > eps and d2 < -eps) or (d1 < -eps and d2 > eps)) and (
        (d3 > eps and d4 < -eps) or (d3 < -eps and d4 > eps)
    ):
        return True
    return (
        (abs(d1) <= eps and _on_segment(a, c, d))
        or (abs(d2) <= eps and _on_segment(b, c, d))
        or (abs(d3) <= eps and _on_segment(c, a, b))
        or (abs(d4) <= eps and _on_segment(d, a, b))
    )


def is_simple(points: Sequence[Point]) -> bool:
    """True if the outline never crosses or touches itself (apart from neighbouring edges meeting at a corner)."""
    n = len(points)
    edges = [(points[i], points[(i + 1) % n]) for i in range(n)]
    for i in range(n):
        a, b = edges[i]
        # Neighbouring edges share a corner; they must not fold back over each other.
        nxt = edges[(i + 1) % n][1]
        if abs(_cross(a, b, nxt)) <= EDGE_EPS and (
            (b[0] - a[0]) * (nxt[0] - b[0]) + (b[1] - a[1]) * (nxt[1] - b[1]) < 0
        ):
            return False
        for j in range(i + 2, n):
            if i == 0 and j == n - 1:
                continue  # the last edge neighbours the first
            if segments_intersect(a, b, *edges[j]):
                return False
    return True


def _inside_crossing(x: float, y: float, points: Sequence[Point]) -> bool:
    """Even-odd crossing test, half-open on y so vertices are counted once. Edge points may go either way."""
    inside = False
    n = len(points)
    xj, yj = points[n - 1]
    for i in range(n):
        xi, yi = points[i]
        if (yi > y) != (yj > y) and x < xj + (y - yj) * (xi - xj) / (yi - yj):
            inside = not inside
        xj, yj = xi, yi
    return inside


def point_in_polygon(x: float, y: float, points: Sequence[Point], tol: float = EDGE_EPS) -> bool:
    """True if ``(x, y)`` is inside the outline or on its boundary (within ``tol`` metres)."""
    if len(points) < MIN_POINTS:
        return False
    tol_sq = tol * tol
    n = len(points)
    for i in range(n):
        if _segment_distance_sq((x, y), points[i], points[(i + 1) % n]) <= tol_sq:
            return True
    return _inside_crossing(x, y, points)


def distance_to_boundary(x: float, y: float, points: Sequence[Point]) -> float:
    """Distance in metres from ``(x, y)`` to the nearest edge of the outline."""
    n = len(points)
    best = math.inf
    for i in range(n):
        best = min(best, _segment_distance_sq((x, y), points[i], points[(i + 1) % n]))
    return math.sqrt(best)


def distance_to_polygon(x: float, y: float, points: Sequence[Point]) -> float:
    """Distance in metres from ``(x, y)`` to the room: 0 inside or on the boundary."""
    if point_in_polygon(x, y, points):
        return 0.0
    return distance_to_boundary(x, y, points)


def _all_collinear(points: Sequence[Point]) -> bool:
    """True if every corner lies on one line (within 1 cm), ie the outline has no width."""
    first = points[0]
    far = max(points, key=lambda p: (p[0] - first[0]) ** 2 + (p[1] - first[1]) ** 2)
    length = math.hypot(far[0] - first[0], far[1] - first[1])
    if length <= EDGE_EPS:
        return True
    return all(abs(_cross(first, far, p)) / length <= 0.01 for p in points)


def normalise_points(points: Iterable[Sequence[Any]]) -> tuple[Point, ...]:
    """
    Validate an outline and return it as a tuple of float pairs.

    Repeated consecutive corners and a closing corner equal to the first are
    dropped. Raises :class:`PolygonError` for fewer than 3 corners, numbers
    that are not finite, an outline with (almost) no area, or one that crosses
    itself.
    """
    out: list[Point] = []
    for point in points:
        if isinstance(point, str | bytes) or len(point) != 2:
            raise PolygonError(ERROR_FORMAT, str(point))
        try:
            x, y = float(point[0]), float(point[1])
        except (TypeError, ValueError) as err:
            raise PolygonError(ERROR_FORMAT, str(point)) from err
        if isinstance(point[0], bool) or isinstance(point[1], bool):
            raise PolygonError(ERROR_FORMAT, str(point))
        if not (math.isfinite(x) and math.isfinite(y)):
            raise PolygonError(ERROR_NOT_FINITE, str(point))
        if out and abs(out[-1][0] - x) <= EDGE_EPS and abs(out[-1][1] - y) <= EDGE_EPS:
            continue
        out.append((x, y))
    if len(out) > 1 and abs(out[0][0] - out[-1][0]) <= EDGE_EPS and abs(out[0][1] - out[-1][1]) <= EDGE_EPS:
        out.pop()
    if len(out) < MIN_POINTS:
        raise PolygonError(ERROR_TOO_FEW)
    if len(out) > MAX_POINTS:
        raise PolygonError(ERROR_TOO_MANY)
    if _all_collinear(out):
        raise PolygonError(ERROR_DEGENERATE)
    if not is_simple(out):
        raise PolygonError(ERROR_SELF_INTERSECTING)
    if abs(polygon_area(out)) < MIN_AREA:
        raise PolygonError(ERROR_DEGENERATE)
    return tuple(out)


# --------------------------------------------------------------------------------------
# Rooms
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Room:
    """A drawn room. Build with :func:`make_room`, which validates the outline and fills in the bounding box."""

    area_id: str
    floor_id: str | None
    points: tuple[Point, ...]
    min_x: float
    min_y: float
    max_x: float
    max_y: float
    area: float  # m^2

    def contains(self, x: float, y: float, tol: float = EDGE_EPS) -> bool:
        """True if ``(x, y)`` is inside the room or within ``tol`` of its outline."""
        if x < self.min_x - tol or x > self.max_x + tol or y < self.min_y - tol or y > self.max_y + tol:
            return False
        if tol <= EDGE_EPS:
            return point_in_polygon(x, y, self.points)
        return point_in_polygon(x, y, self.points) or distance_to_boundary(x, y, self.points) <= tol

    def distance(self, x: float, y: float) -> float:
        """Distance in metres to the room (0 inside)."""
        return distance_to_polygon(x, y, self.points)


def make_room(area_id: str, floor_id: str | None, points: Iterable[Sequence[Any]]) -> Room:
    """Validate ``points`` (see :func:`normalise_points`) and build a :class:`Room`. Raises PolygonError."""
    pts = normalise_points(points)
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return Room(
        area_id=str(area_id),
        floor_id=floor_id,
        points=pts,
        min_x=min(xs),
        min_y=min(ys),
        max_x=max(xs),
        max_y=max(ys),
        area=abs(polygon_area(pts)),
    )


def rooms_from_mapping(stored: Mapping[str, Any] | None) -> dict[str, Room]:
    """
    Build rooms from the saved ``{area_id: {"floor_id": .., "points": [[x, y], ...]}}``.

    Entries that are not valid outlines are left out (never raised), so one
    bad entry cannot break the rest.
    """
    rooms: dict[str, Room] = {}
    if not hasattr(stored, "items"):
        return rooms
    for area_id, entry in stored.items():  # type: ignore[union-attr]
        if not hasattr(entry, "get"):
            continue
        floor_id = entry.get("floor_id") or None
        try:
            room = make_room(str(area_id), None if floor_id is None else str(floor_id), entry.get("points") or ())
        except (PolygonError, TypeError):
            continue
        rooms[room.area_id] = room
    return rooms


def rooms_by_floor(rooms: Iterable[Room]) -> dict[str | None, tuple[Room, ...]]:
    """Group rooms by floor_id, each floor's rooms sorted by area_id (so ties break the same way every time)."""
    grouped: dict[str | None, list[Room]] = {}
    for room in rooms:
        grouped.setdefault(room.floor_id, []).append(room)
    return {floor: tuple(sorted(group, key=lambda r: r.area_id)) for floor, group in grouped.items()}


def overlap_area(a: Room, b: Room, grid: int = 40) -> float:
    """
    Approximate area in m^2 that two rooms share, by sampling a ``grid`` x ``grid`` lattice over their common box.

    Rooms that only touch along a wall share (almost) nothing. Meant for
    warnings in the options flow, not for the update loop.
    """
    lo_x, hi_x = max(a.min_x, b.min_x), min(a.max_x, b.max_x)
    lo_y, hi_y = max(a.min_y, b.min_y), min(a.max_y, b.max_y)
    if hi_x - lo_x <= EDGE_EPS or hi_y - lo_y <= EDGE_EPS:
        return 0.0
    step_x = (hi_x - lo_x) / grid
    step_y = (hi_y - lo_y) / grid
    hits = 0
    for i in range(grid):
        px = lo_x + (i + 0.5) * step_x
        for j in range(grid):
            py = lo_y + (j + 0.5) * step_y
            if _inside_crossing(px, py, a.points) and _inside_crossing(px, py, b.points):
                hits += 1
    return hits * step_x * step_y


def overlapping(room: Room, others: Iterable[Room], min_area: float = OVERLAP_WARN_AREA) -> dict[str, float]:
    """``{area_id: shared m^2}`` for the other rooms on ``room``'s floor that it overlaps by ``min_area`` or more."""
    out: dict[str, float] = {}
    for other in others:
        if other.area_id == room.area_id or other.floor_id != room.floor_id:
            continue
        if (shared := overlap_area(room, other)) >= min_area:
            out[other.area_id] = shared
    return out


# --------------------------------------------------------------------------------------
# Classification
# --------------------------------------------------------------------------------------


def sigma_for(accuracy: float | None) -> float:
    """The Gaussian spread (m) for a fix of this accuracy (its 68% radius)."""
    if accuracy is None or not math.isfinite(accuracy) or accuracy <= 0:
        return MIN_SIGMA
    return max(accuracy * ACCURACY_TO_SIGMA, MIN_SIGMA)


def room_masses(rooms: Iterable[Room], x: float, y: float, sigma: float) -> dict[str, float]:
    """
    ``{area_id: mass}``: the share of the fix's Gaussian inside each room.

    Only rooms whose bounding box the quadrature points can reach are
    tested; the others get no entry (mass 0).
    """
    reach = _REACH * sigma
    points = [(x + dx * sigma, y + dy * sigma) for dx, dy in _OFFSETS]
    weight = 1.0 / len(points)
    masses: dict[str, float] = {}
    for room in rooms:
        if room.max_x < x - reach or room.min_x > x + reach or room.max_y < y - reach or room.min_y > y + reach:
            continue
        hits = 0
        for px, py in points:
            if (
                room.min_x <= px <= room.max_x
                and room.min_y <= py <= room.max_y
                and _inside_crossing(px, py, room.points)
            ):
                hits += 1
        if hits:
            masses[room.area_id] = hits * weight
    return masses


@dataclass(frozen=True, slots=True)
class RoomGuess:
    """
    The room a fix is in (``area_id`` None: outside every room), with its confidence (0-1).

    ``masses`` holds the mass of every room the fix reaches, and ``outside``
    the mass outside all of them, so a tracker can compare candidates.
    """

    area_id: str | None
    confidence: float
    masses: Mapping[str, float]
    outside: float

    def mass_of(self, area_id: str | None) -> float:
        """The mass of a room, or of "outside" for None."""
        if area_id is None:
            return self.outside
        return self.masses.get(area_id, 0.0)


NO_GUESS = RoomGuess(None, 1.0, {}, 1.0)
"""No room to be in (none drawn on the floor): certainly outside every drawn room."""


def classify(rooms: Sequence[Room], x: float, y: float, accuracy: float | None) -> RoomGuess:
    """
    The most probable room for a fix, among ``rooms`` (the rooms on the fix's floor). Stateless.

    See the module docstring: "no room" if the centre is outside every room
    (beyond EDGE_TOLERANCE), else the room with the largest mass; ties go to
    the room nearest the centre, then to the smaller room.
    """
    if not rooms or not (math.isfinite(x) and math.isfinite(y)):
        return NO_GUESS
    masses = room_masses(rooms, x, y, sigma_for(accuracy))
    outside = max(0.0, 1.0 - sum(masses.values()))
    near = [room for room in rooms if room.contains(x, y, EDGE_TOLERANCE)]
    if not near:
        return RoomGuess(None, outside, masses, outside)
    candidates = {room.area_id: room for room in near}
    for room in rooms:
        if room.area_id in masses:
            candidates[room.area_id] = room
    best = min(
        candidates.values(),
        key=lambda room: (-masses.get(room.area_id, 0.0), room.distance(x, y), room.area, room.area_id),
    )
    return RoomGuess(best.area_id, masses.get(best.area_id, 0.0), masses, outside)


class RoomTracker:
    """
    Hysteresis for one device's room (see the module docstring).

    Call :meth:`update` with each new fix and :meth:`reset` when the device
    has no usable fix; the first fix after a reset (or after a floor change)
    is taken as it is.
    """

    __slots__ = ("area_id", "candidate", "floor_id", "started", "streak")

    def __init__(self) -> None:
        self.area_id: str | None = None
        self.floor_id: str | None = None
        self.candidate: str | None = None
        self.streak = 0
        self.started = False

    def reset(self) -> None:
        """Forget the current room (no fix, stale fix)."""
        self.area_id = None
        self.floor_id = None
        self.candidate = None
        self.streak = 0
        self.started = False

    def update(
        self,
        rooms: Sequence[Room],
        x: float,
        y: float,
        accuracy: float | None,
        floor_id: str | None,
    ) -> RoomGuess:
        """Classify a fix and return the room to publish, with the published room's confidence."""
        guess = classify(rooms, x, y, accuracy)
        if not self.started or floor_id != self.floor_id:
            self._switch(guess.area_id, floor_id)
            return guess
        if guess.area_id == self.area_id:
            self.candidate = None
            self.streak = 0
            return guess
        current_mass = guess.mass_of(self.area_id)
        if self.candidate == guess.area_id:
            self.streak += 1
        else:
            self.candidate = guess.area_id
            self.streak = 1
        # A current room that is no longer among ``rooms`` has no mass, so this also covers it.
        current_gone = self.area_id is not None and current_mass < LEAVE_MASS
        # Leaving every room needs the streak: rooms around it may simply not be drawn, so
        # the mass outside all rooms is often large near a wall.
        clear_win = guess.area_id is not None and guess.confidence - current_mass >= SWITCH_MARGIN
        if current_gone or clear_win or self.streak >= SWITCH_FIXES:
            self._switch(guess.area_id, floor_id)
            return guess
        return RoomGuess(self.area_id, current_mass, guess.masses, guess.outside)

    def _switch(self, area_id: str | None, floor_id: str | None) -> None:
        self.area_id = area_id
        self.floor_id = floor_id
        self.candidate = None
        self.streak = 0
        self.started = True
