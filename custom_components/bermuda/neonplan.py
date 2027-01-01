"""
Read the layout fields of a NeonPlan 3D building, independently of HA.

Coordinates are metres in a single frame across all floors. NeonPlan x/z
become Bermuda x/y (right/down). A pin's vertical height, y, is irrelevant.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import rooms

if TYPE_CHECKING:
    from collections.abc import Iterator

MAIN_PLAN = "main"
PLANS_KEY = "neonplan3d.plans"
_BUILDING_KEY = "neonplan3d.building"
_PLAN_ID = re.compile(r"[a-z0-9_]{1,32}")
MAX_PLANS = 50
MAX_FLOORS = 20
# Bound the work even for a damaged store. Check polygons as a whole, never
# truncate their corners to fit Bermuda's own limit.
MAX_ROOMS = 200
MAX_ITEMS = 1000
MAX_COORD = 1000


@dataclass(frozen=True, slots=True)
class Room:
    """A valid outline linked to a Home Assistant area."""

    area_id: str
    name: str
    floor_name: str
    points: tuple[rooms.Point, ...]


@dataclass(frozen=True, slots=True)
class Placement:
    """A pin or linked piece of furniture."""

    entity_id: str
    x: float
    y: float
    floor_name: str


@dataclass(frozen=True, slots=True)
class Problem:
    """A preview issue without raw geometry."""

    code: str
    params: dict[str, str]


@dataclass(slots=True)
class Layout:
    """Usable rows, issues, and the room count including skipped rooms."""

    rooms: list[Room] = field(default_factory=list)
    # Include links with invalid outlines. A bad edit should not delete the last usable shape.
    linked_areas: set[str] = field(default_factory=set)
    placements: list[Placement] = field(default_factory=list)
    problems: list[Problem] = field(default_factory=list)
    rooms_total: int = 0

    def complete(self, *fields: str) -> bool:
        """An omitted row proves deletion only if we could inspect all the relevant lists."""
        return not any(
            issue.code in {"invalid_data", "limit_exceeded"} and issue.params["field"] in fields
            for issue in self.problems
        )


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) and len(value) <= 255 else ""


def building_key(plan_id: str) -> str:
    """Return a store key for a NeonPlan plan id, never an arbitrary file path."""
    if not isinstance(plan_id, str) or not _PLAN_ID.fullmatch(plan_id):
        msg = "Invalid NeonPlan plan id"
        raise ValueError(msg)
    return _BUILDING_KEY if plan_id == MAIN_PLAN else f"{_BUILDING_KEY}.{plan_id}"


def list_plans(index_data: Any) -> list[tuple[str, str]]:
    """Read active plans from the index's data. A missing index implies just the main plan."""
    if index_data is None:
        return [(MAIN_PLAN, "Home")]
    entries = index_data.get("plans") if isinstance(index_data, dict) else None
    if not isinstance(entries, list):
        return []
    plans = {}
    for entry in entries[:MAX_PLANS]:
        plan_id = entry.get("id") if isinstance(entry, dict) else None
        if isinstance(plan_id, str) and _PLAN_ID.fullmatch(plan_id):
            name = _text(entry.get("name")) or ("Home" if plan_id == MAIN_PLAN else plan_id)
            plans.setdefault(plan_id, name)
    return sorted(plans.items(), key=lambda item: item[0] != MAIN_PLAN)


def unwrap_building(store: Any) -> dict[str, Any] | None:
    """Get the building from an HA Store envelope, or None for an unusable store."""
    data = store.get("data") if isinstance(store, dict) else None
    building = data.get("building") if isinstance(data, dict) else None
    if not isinstance(building, dict) or not isinstance(building.get("floors"), list):
        return None
    return building


def _records(data: dict, key: str, remaining: dict[str, int], problems: list[Problem]) -> Iterator[dict]:
    """Charge all rows, even malformed ones, against the building-wide budget for this field."""
    rows = data.get(key, [])
    if not isinstance(rows, list):
        problems.append(Problem("invalid_data", {"field": key}))
        return
    limit = remaining[key]
    remaining[key] = max(0, limit - len(rows))
    if len(rows) > limit:
        problems.append(Problem("limit_exceeded", {"field": key}))
    for row in rows[:limit]:
        if isinstance(row, dict):
            yield row
        else:
            problems.append(Problem("invalid_data", {"field": key}))


def _coordinate(value: Any) -> bool:
    # Range check before float conversion excludes NaN, infinities and huge ints.
    return isinstance(value, int | float) and not isinstance(value, bool) and -MAX_COORD <= value <= MAX_COORD


def _outline(points: Any) -> tuple[rooms.Point, ...]:
    if not isinstance(points, list):
        raise rooms.PolygonError(rooms.ERROR_FORMAT)
    if len(points) > rooms.MAX_POINTS + 1:  # allow a repeated closing corner
        raise rooms.PolygonError(rooms.ERROR_TOO_MANY)
    for point in points:
        if not isinstance(point, list | tuple) or len(point) != 2 or not all(map(_coordinate, point)):
            raise rooms.PolygonError(rooms.ERROR_FORMAT)
    return rooms.normalise_points(points)


def parse_building(building: Any) -> Layout:
    """Extract usable rows, keeping the first valid outline per area and pin per entity."""
    layout = Layout()
    problems = layout.problems
    if not isinstance(building, dict) or "floors" not in building:
        problems.append(Problem("invalid_data", {"field": "floors"}))
        return layout

    remaining = {
        "floors": MAX_FLOORS,
        "rooms": MAX_ROOMS,
        "outdoor": MAX_ROOMS,
        "placements": MAX_ITEMS,
        "furniture": MAX_ITEMS,
    }
    areas: set[str] = set()
    entities: set[str] = set()
    for floor in _records(building, "floors", remaining, problems):
        floor_name = _text(floor.get("name"))
        for key in ("rooms", "outdoor"):
            for row in _records(floor, key, remaining, problems):
                name = _text(row.get("name"))
                if key == "outdoor" and not name:
                    continue  # scenery
                layout.rooms_total += 1
                area_id = _text(row.get("area_id"))
                name = name or area_id or _text(row.get("id")) or "?"
                if not area_id:
                    problems.append(Problem("room_no_area", {"name": name}))
                    continue
                layout.linked_areas.add(area_id)
                if area_id in areas:
                    problems.append(Problem("duplicate_area", {"name": name, "area_id": area_id}))
                    continue
                try:
                    points = _outline(row.get("points"))
                except rooms.PolygonError as err:
                    problems.append(Problem("invalid_polygon", {"name": name, "reason": err.code}))
                    continue
                areas.add(area_id)
                layout.rooms.append(Room(area_id, name, floor_name, points))

        for key, link in (("placements", "entity_id"), ("furniture", "entity")):
            for row in _records(floor, key, remaining, problems):
                entity_id = _text(row.get(link))
                if not entity_id or entity_id == "none":
                    if key == "placements":
                        problems.append(Problem("placement_no_entity", {"floor": floor_name}))
                    continue
                if entity_id in entities:
                    problems.append(Problem("duplicate_entity", {"entity_id": entity_id}))
                    continue
                x, z = row.get("x"), row.get("z")
                if not (_coordinate(x) and _coordinate(z)):
                    problems.append(Problem("invalid_position", {"entity_id": entity_id}))
                    continue
                entities.add(entity_id)
                layout.placements.append(Placement(entity_id, float(x), float(z), floor_name))
    return layout
