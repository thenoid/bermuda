"""
Glue between Bermuda's devices and the pure-maths trilateration solver.

``trilateration.py`` knows nothing about Home Assistant or Bermuda. This module
turns Bermuda's state into solver input and writes the result back:

``build_anchors(coordinator)``
    Resolves the saved ``CONF_SCANNER_POSITIONS`` (``{address: {"x", "y",
    "unique_id"}}``) onto the scanners that exist now, using
    ``scanner_identity.resolve_scanner_entries``, so a position follows its
    scanner when the scanner's address changes. The coordinator rebuilds the
    anchors whenever its scanner list is rebuilt.

``collect_ranges(device, anchors, nowstamp, options)``
    One range per placed scanner that heard the device recently, gated to the
    floor of the device's current Area winner (TRILATERATION_PLAN.md section 3.3).
    The adverts behind them come from ``solver_adverts``, which the position
    history also uses, so both always see the same advert per scanner.

``solve_device(...)`` / ``apply_fix(...)``
    Runs the solver, applies display smoothing and writes plain floats, ints and
    strings onto the device (never objects: ``BermudaDevice.to_dict`` serialises
    ``vars()``).

``fix_is_stale(stamp, nowstamp)`` / ``shown_status(...)`` / ``has_published_fix(...)``
    The one stale rule and "is this fix published" test, shared by the
    coordinator, the Position and Position area sensors and the map tracker.

``build_rooms(options, areas)`` / ``update_position_area(...)``
    The saved room outlines (``CONF_ROOM_POLYGONS``) grouped by floor, and the
    room a device's published fix is in (rooms.py), written onto the device as
    ``position_area_id`` and ``position_area_confidence``. This never touches
    the device's Area.

Per-device solver state (the warm start and the display smoothing) is kept in a
``TrilatState`` held by the coordinator, never on the device.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from .const import (
    CONF_ATTENUATION,
    CONF_MAX_RADIUS,
    CONF_MAX_VELOCITY,
    CONF_ROOM_POLYGONS,
    CONF_SCANNER_POSITIONS,
    DEFAULT_ATTENUATION,
    DEFAULT_MAX_RADIUS,
    DEFAULT_MAX_VELOCITY,
    TRILAT_EMA_ALPHA,
    TRILAT_EMA_RESET_AFTER,
    TRILAT_LSQ_MIN_ANCHORS,
    TRILAT_MAX_AD_AGE,
    TRILAT_MIN_ANCHORS,
    TRILAT_MIN_HISTORY,
    TRILAT_SIGMA0_DB,
    TRILAT_STALE_AFTER,
)
from .rooms import Room, RoomTracker, rooms_by_floor, rooms_from_mapping
from .scanner_identity import resolve_scanner_entries
from .trilateration import STATUS_COLLINEAR, STATUS_OK, Fix, Obs, SmoothState, smooth, solve

if TYPE_CHECKING:
    from .bermuda_device import BermudaDevice

STATUS_STALE = "stale"
"""Set by the coordinator when a device has had no fresh solve for TRILAT_STALE_AFTER seconds."""

NO_FLOOR = "no_floor"
"""Label used in summaries for scanners whose area has no floor."""

WEIGHT_LOCAL_SCANNER = 0.5
"""Weight multiplier for USB/BlueZ scanners, whose stamps are synthetic and lag by about 3 s."""
WEIGHT_SHORT_HISTORY = 0.5
"""Weight multiplier for an advert with too little history to be smoothed yet (eg just after a MAC rotation)."""
PUBLISHED_STATUSES = frozenset({STATUS_OK, STATUS_COLLINEAR})
"""Statuses whose fix is published (collinear with its inflated accuracy), and so placed in a room."""


@dataclass(frozen=True, slots=True)
class Anchor:
    """A placed scanner: its current address, its x/y in metres and the scanner object."""

    address: str
    x: float
    y: float
    scanner: Any

    @property
    def floor_id(self) -> str | None:
        """The scanner's floor, read live so an area change needs no rebuild."""
        return getattr(self.scanner, "floor_id", None)


@dataclass(slots=True)
class TrilatState:
    """Per-device solver state, kept by the coordinator between cycles."""

    advert_stamp: float = 0.0  # newest advert stamp seen at the last solve
    prev: Fix | None = None  # last raw (unsmoothed) fix, for the least-squares warm start
    display: SmoothState | None = None  # display smoothing


def finite_float(value: Any) -> float | None:
    """Return ``value`` as a finite float, or None if it is not one (booleans are not numbers here)."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def parse_position(value: Any) -> tuple[float, float] | None:
    """Return ``(x, y)`` from a saved ``{"x": .., "y": ..}`` entry, or None if it is not a valid position."""
    if not isinstance(value, Mapping):
        return None
    x = finite_float(value.get("x"))
    y = finite_float(value.get("y"))
    if x is None or y is None:
        return None
    return x, y


def resolve_positions(stored: Mapping[str, Any] | None, scanners: Iterable[Any]) -> dict[str, tuple[Any, float, float]]:
    """
    Return ``{current scanner address: (scanner, x, y)}`` for every saved position that resolves.

    Entries are matched by address, then by the stored ``unique_id`` (see
    scanner_identity.py). Entries that match no current scanner, or whose x/y
    are not finite numbers, are left out (and left alone in storage).
    """
    result: dict[str, tuple[Any, float, float]] = {}
    if not isinstance(stored, Mapping):
        return result
    for key, match in resolve_scanner_entries(stored, scanners).items():
        if (xy := parse_position(stored[key])) is not None:
            result[match.address] = (match.scanner, xy[0], xy[1])
    return result


def build_anchors(coordinator: Any) -> dict[str, Anchor]:
    """Return ``{scanner address: Anchor}`` for the coordinator's current, placed scanners."""
    resolved = resolve_positions(coordinator.options.get(CONF_SCANNER_POSITIONS), coordinator.get_scanners)
    return {address: Anchor(address, x, y, scanner) for address, (scanner, x, y) in resolved.items()}


def area_floor_id(device: Any) -> str | None:
    """Return the floor of the scanner that won the device's Area, or None."""
    area_advert = getattr(device, "area_advert", None)
    if area_advert is None:
        return None
    return getattr(area_advert.scanner_device, "floor_id", None)


def solver_adverts(
    device: BermudaDevice | Any,
    anchors: Mapping[str, Anchor],
    nowstamp: float,
    options: Mapping[str, Any],
) -> dict[str, Any]:
    """
    Return ``{scanner address: advert}``: the advert per placed scanner that the solver ranges from.

    The selection rules are those of :func:`collect_ranges` (floor gate,
    ``max_radius``, age, a smoothed advert preferred). The position history
    reads each range's raw RSSI and hist_distance from these adverts, so it
    must never choose them any other way.
    """
    gated = any(anchor.floor_id is not None for anchor in anchors.values())
    if gated and getattr(device, "area_advert", None) is None:
        return {}
    floor_id = area_floor_id(device)
    global_max_radius = options.get(CONF_MAX_RADIUS, DEFAULT_MAX_RADIUS)

    def max_radius_of(anchor: Anchor) -> float:
        return getattr(anchor.scanner, "max_radius", 0) or global_max_radius

    def usable(advert: Any) -> bool:
        anchor = anchors.get(advert.scanner_address)
        return (
            anchor is not None
            and (not gated or anchor.floor_id == floor_id)
            and advert.rssi_distance <= max_radius_of(anchor)
        )

    return device.freshest_adverts_by_scanner(
        TRILAT_MAX_AD_AGE, nowstamp, min_history=TRILAT_MIN_HISTORY, accept=usable
    )


def collect_ranges(
    device: BermudaDevice | Any,
    anchors: Mapping[str, Anchor],
    nowstamp: float,
    options: Mapping[str, Any],
) -> dict[str, Obs]:
    """
    Return ``{scanner address: Obs}``: at most one range per placed scanner.

    The adverts come from :func:`solver_adverts`. Per TRILATERATION_PLAN.md section 3.3:

    * only scanners that are anchors;
    * floor gate: only anchors on the floor of the device's Area winner
      (:func:`area_floor_id`), and none at all without an Area winner. When no
      anchor has a floor (a home without floors) every anchor is used;
    * the distance must be within the scanner's ``max_radius`` (or the global
      CONF_MAX_RADIUS), as for Area selection;
    * one advert per scanner, from ``device.freshest_adverts_by_scanner``
      among the adverts passing the filters above: not older than
      TRILAT_MAX_AD_AGE, with a distance, and a smoothed advert preferred over
      a fresher unsmoothed one (metadevices hold one advert per source address
      per scanner). Filtering first means an out-of-radius smoothed advert
      never hides a fresh in-radius one (plan section 3.3);
    * the weight is halved for USB/BlueZ scanners, and halved for an advert
      with fewer than TRILAT_MIN_HISTORY smoothed samples (no smoothed advert
      for that scanner was available);
    * the age is clamped to ``[0, TRILAT_MAX_AD_AGE]``.
    """
    ranges: dict[str, Obs] = {}
    for address, advert in solver_adverts(device, anchors, nowstamp, options).items():
        anchor = anchors[address]
        weight = 1.0
        if not getattr(anchor.scanner, "is_remote_scanner", True):
            weight *= WEIGHT_LOCAL_SCANNER
        if len(advert.hist_distance_by_interval) < TRILAT_MIN_HISTORY:
            weight *= WEIGHT_SHORT_HISTORY
        age = min(max(nowstamp - advert.stamp, 0.0), TRILAT_MAX_AD_AGE)
        ranges[address] = Obs(anchor.x, anchor.y, advert.rssi_distance, age, weight)
    return ranges


def newest_advert_stamp(device: Any) -> float:
    """Return the newest advert stamp a device has (0 if none)."""
    newest = 0.0
    for advert in device.adverts.values():
        stamp = advert.stamp
        if stamp is not None and stamp > newest:
            newest = stamp
    return newest


def solve_device(
    device: Any,
    anchors: Mapping[str, Anchor],
    nowstamp: float,
    options: Mapping[str, Any],
    state: TrilatState,
) -> Fix:
    """
    Solve one device's position, update ``state`` and write the result onto the device.

    The weighted centroid is the default; least-squares refinement is requested
    when at least TRILAT_LSQ_MIN_ANCHORS ranges are available, and the solver
    itself only runs it when those anchors are well spread (not collinear) and
    keeps it only if it beats the centroid.
    """
    floor_id = area_floor_id(device)
    ranges = collect_ranges(device, anchors, nowstamp, options)
    fix = solve(
        list(ranges.values()),
        n_att=options.get(CONF_ATTENUATION, DEFAULT_ATTENUATION),
        v_max=options.get(CONF_MAX_VELOCITY, DEFAULT_MAX_VELOCITY),
        min_anchors=TRILAT_MIN_ANCHORS,
        use_lsq=len(ranges) >= TRILAT_LSQ_MIN_ANCHORS,
        prev=state.prev,
        sigma0=TRILAT_SIGMA0_DB,
    )
    if fix.x is not None and fix.y is not None:
        state.prev = fix
        state.display = smooth(
            state.display,
            fix.x,
            fix.y,
            nowstamp,
            floor_id,
            alpha=TRILAT_EMA_ALPHA,
            reset_after=TRILAT_EMA_RESET_AFTER,
        )
    apply_fix(
        device,
        fix,
        display=state.display if fix.x is not None else None,
        ranges=ranges,
        floor_id=floor_id,
        nowstamp=nowstamp,
    )
    return fix


def apply_fix(
    device: Any,
    fix: Fix,
    *,
    display: SmoothState | None,
    ranges: Mapping[str, Obs],
    floor_id: str | None,
    nowstamp: float,
) -> None:
    """
    Write a fix onto the device as plain values.

    ``position_x``/``position_y`` are the display-smoothed coordinates (None
    without a fix); ``position_accuracy`` is the solver's, unsmoothed.
    ``position_ranges`` keeps the raw ranges behind this fix as
    ``((scanner address, distance m, age s, weight multiplier), ...)`` for
    history logging (the order of ``history.RangeObs``).
    """
    if display is not None and fix.x is not None:
        device.position_x = float(display.x)
        device.position_y = float(display.y)
    else:
        device.position_x = None
        device.position_y = None
    device.position_accuracy = None if fix.accuracy is None else float(fix.accuracy)
    device.position_anchors = int(fix.n)
    device.position_method = str(fix.method)
    device.position_status = str(fix.status)
    device.position_floor_id = floor_id
    device.position_stamp = float(nowstamp)
    device.position_ranges = tuple(
        (str(address), float(obs.d), float(obs.age), float(obs.weight_mult)) for address, obs in ranges.items()
    )


def clear_fix(device: Any) -> None:
    """Reset a device's position attributes to their never-solved values (status None), eg once it is untracked."""
    clear_position_area(device)
    device.position_x = None
    device.position_y = None
    device.position_accuracy = None
    device.position_anchors = None
    device.position_method = None
    device.position_status = None
    device.position_floor_id = None
    device.position_stamp = None
    device.position_ranges = ()


def fix_is_stale(stamp: float | None, nowstamp: float) -> bool:
    """
    True if a fix solved at ``stamp`` has had no fresh solve for more than TRILAT_STALE_AFTER seconds.

    The one stale rule: the coordinator applies it when it sets status
    ``stale``, and every position entity applies it again when it renders, so
    a fix reads as stale even in a cycle where the position step did not run.
    """
    return stamp is not None and nowstamp - stamp > TRILAT_STALE_AFTER


def shown_status(device: Any, nowstamp: float) -> str | None:
    """The device's position status as the entities show it: ``stale`` once :func:`fix_is_stale`."""
    if fix_is_stale(getattr(device, "position_stamp", None), nowstamp):
        return STATUS_STALE
    return getattr(device, "position_status", None)


def has_published_fix(device: Any, nowstamp: float) -> bool:
    """True if the device's fix is published now: solved, not stale, a PUBLISHED_STATUSES status, and x/y set."""
    return (
        getattr(device, "position_stamp", None) is not None
        and shown_status(device, nowstamp) in PUBLISHED_STATUSES
        and getattr(device, "position_x", None) is not None
        and getattr(device, "position_y", None) is not None
    )


def placed_per_floor(anchors: Mapping[str, Anchor]) -> dict[str, int]:
    """Return ``{floor_id or NO_FLOOR: number of placed scanners}``, sorted by floor."""
    counts = Counter(anchor.floor_id or NO_FLOOR for anchor in anchors.values())
    return dict(sorted(counts.items()))


def status_histogram(devices: Iterable[Any]) -> dict[str, int]:
    """Return ``{position_status: count}`` over devices that have been solved at least once."""
    counts = Counter(status for device in devices if (status := getattr(device, "position_status", None)) is not None)
    return dict(sorted(counts.items()))


# --- room shapes -------------------------------------------------------------------------


@dataclass(slots=True)
class RoomState:
    """Per-device room state, kept by the coordinator: the hysteresis and the fix it last placed."""

    tracker: RoomTracker = field(default_factory=RoomTracker)
    stamp: float | None = None  # position_stamp of the fix last classified


def saved_rooms(options: Mapping[str, Any], areas: Mapping[str, str | None] | None = None) -> dict[str, Room]:
    """
    The valid saved room outlines, ``{area_id: Room}``. Invalid entries are skipped.

    ``areas`` is ``{area_id: the area's floor_id}`` for the areas that exist
    now. When given, shapes of areas that no longer exist are skipped (they
    would otherwise report a bare area_id), and a room saved without a floor
    of its own takes its area's current floor, so moving an area to another
    floor moves its shape too. A floor saved on the room overrides the area's.
    """
    rooms = rooms_from_mapping(options.get(CONF_ROOM_POLYGONS))
    if areas is None:
        return rooms
    out: dict[str, Room] = {}
    for area_id, room in rooms.items():
        if area_id not in areas:
            continue
        area_floor = areas[area_id]
        out[area_id] = replace(room, floor_id=area_floor) if room.floor_id is None and area_floor else room
    return out


def build_rooms(
    options: Mapping[str, Any], areas: Mapping[str, str | None] | None = None
) -> dict[str | None, tuple[Room, ...]]:
    """The valid saved room outlines, ``{floor_id: rooms on that floor}`` (see :func:`saved_rooms`)."""
    return rooms_by_floor(saved_rooms(options, areas).values())


def has_rooms(options: Mapping[str, Any], areas: Mapping[str, str | None] | None = None) -> bool:
    """True if at least one valid room outline is saved (for an area that exists, when ``areas`` is given)."""
    return bool(saved_rooms(options, areas))


def area_floors(area_registry: Any) -> dict[str, str | None]:
    """``{area_id: floor_id}`` for every area in Home Assistant's area registry."""
    return {area.id: area.floor_id for area in area_registry.async_list_areas()}


def clear_position_area(device: Any) -> None:
    """The device is in no drawn room (no fix, stale fix, untracked)."""
    device.position_area_id = None
    device.position_area_confidence = None


def update_position_area(
    device: Any,
    rooms: Mapping[str | None, tuple[Room, ...]],
    state: RoomState,
    nowstamp: float,
) -> None:
    """
    Place the device's published fix in a drawn room on its floor, with hysteresis (rooms.RoomTracker).

    Only a published fix (:func:`has_published_fix`: status ok or collinear,
    with x/y, not stale) is placed; anything else clears the room and the
    hysteresis. A fix is classified once: later cycles without a new solve
    leave the result alone. Uses the display-smoothed x/y, which the Position
    sensor also shows, and only rooms on the floor whose scanners gave the fix.
    """
    stamp = getattr(device, "position_stamp", None)
    if not has_published_fix(device, nowstamp):
        if state.stamp is not None or getattr(device, "position_area_id", None) is not None:
            state.tracker.reset()
            state.stamp = None
            clear_position_area(device)
        return
    if stamp == state.stamp:
        return
    state.stamp = stamp
    floor_id = device.position_floor_id
    guess = state.tracker.update(
        rooms.get(floor_id, ()), device.position_x, device.position_y, device.position_accuracy, floor_id
    )
    device.position_area_id = guess.area_id
    device.position_area_confidence = round(float(guess.confidence), 3)


def room_layout(rooms: Mapping[str | None, Iterable[Room]], scanner_area_ids: Iterable[str | None]) -> dict:
    """
    The rooms in the shape ``PositionHistoryRecorder.record_rooms`` takes.

    ``{area_id: (floor_id, points, has_scanner)}``, where ``has_scanner`` says
    whether any scanner is in that area, so the evaluation script can score
    rooms with and without a scanner separately.
    """
    with_scanner = {area_id for area_id in scanner_area_ids if area_id}
    return {
        room.area_id: (room.floor_id, room.points, room.area_id in with_scanner)
        for floor_rooms in rooms.values()
        for room in floor_rooms
    }
