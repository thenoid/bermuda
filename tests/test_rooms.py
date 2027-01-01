"""Unit tests for rooms.py: parsing, point-in-polygon, validation, the room classifier and its hysteresis."""

from __future__ import annotations

import math
import random

import pytest

from custom_components.bermuda import rooms
from custom_components.bermuda.rooms import (
    PolygonError,
    RoomTracker,
    classify,
    distance_to_polygon,
    format_points,
    make_room,
    overlap_area,
    overlapping,
    parse_points,
    point_in_polygon,
    room_masses,
    rooms_by_floor,
    rooms_from_mapping,
)

SQUARE = [(0.0, 0.0), (4.0, 0.0), (4.0, 4.0), (0.0, 4.0)]
# An L: a 6 x 6 square with its top-right 4 x 4 quadrant cut away (concave corner at (2, 2)).
ELL = [(0.0, 0.0), (6.0, 0.0), (6.0, 2.0), (2.0, 2.0), (2.0, 6.0), (0.0, 6.0)]


def _rect(area_id, x0, y0, x1, y1, floor_id="ground"):
    return make_room(area_id, floor_id, [(x0, y0), (x1, y0), (x1, y1), (x0, y1)])


# --- text format ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "0,0; 4.2,0; 4.2,3.5; 0,3.5",
        "0,0;4.2,0;4.2,3.5;0,3.5;",
        "0 0\n4.2 0\n4.2 3.5\n0 3.5\n",
        "0, 0\n4.2, 0\n4.2, 3.5\n0, 3.5",
        "[[0, 0], [4.2, 0], [4.2, 3.5], [0, 3.5]]",
        "(0,0), (4.2,0), (4.2,3.5), (0,3.5)",
    ],
)
def test_parse_points_formats(text):
    assert parse_points(text) == [(0.0, 0.0), (4.2, 0.0), (4.2, 3.5), (0.0, 3.5)]


@pytest.mark.parametrize("text", ["0,0; 4", "0,0; a,b; 1,1", "1,2,3", None])
def test_parse_points_rejects_bad_text(text):
    with pytest.raises(PolygonError) as err:
        parse_points(text)
    assert err.value.code == rooms.ERROR_FORMAT


def test_format_round_trips():
    text = format_points([(0, 0), (4.2, 0), (4.25, 3.5), (-1.125, 3.5)])
    assert text == "0,0; 4.2,0; 4.25,3.5; -1.125,3.5"
    assert parse_points(text) == [(0.0, 0.0), (4.2, 0.0), (4.25, 3.5), (-1.125, 3.5)]
    assert format_points([(-0.0001, 0)]) == "0,0"


# --- validation ----------------------------------------------------------------------


def test_make_room_drops_repeats_and_the_closing_corner():
    room = make_room("a", None, [(0, 0), (0, 0), (4, 0), (4, 4), (0, 4), (0, 0)])
    assert room.points == tuple(SQUARE)
    assert room.area == pytest.approx(16.0)
    assert (room.min_x, room.min_y, room.max_x, room.max_y) == (0.0, 0.0, 4.0, 4.0)


@pytest.mark.parametrize(
    ("points", "code"),
    [
        ([(0, 0), (1, 1)], rooms.ERROR_TOO_FEW),
        ([(0, 0), (1, 1), (0, 0)], rooms.ERROR_TOO_FEW),
        ([(0, 0), (math.inf, 0), (1, 1)], rooms.ERROR_NOT_FINITE),
        ([(0, 0), (math.nan, 0), (1, 1)], rooms.ERROR_NOT_FINITE),
        ([(0, 0), ("x", 0), (1, 1)], rooms.ERROR_FORMAT),
        ([(0, 0), (True, 0), (1, 1)], rooms.ERROR_FORMAT),
        ([(0, 0), (1, 0, 0), (1, 1)], rooms.ERROR_FORMAT),
        ([(0, 0), (1, 0), (2, 0)], rooms.ERROR_DEGENERATE),  # all on one line
        ([(0, 0), (0.3, 0), (0.3, 0.3), (0, 0.3)], rooms.ERROR_DEGENERATE),  # 0.09 m^2
        ([(0, 0), (4, 4), (4, 0), (0, 4)], rooms.ERROR_SELF_INTERSECTING),  # a bow tie
        ([(0, 0), (4, 0), (2, 0), (2, 3)], rooms.ERROR_SELF_INTERSECTING),  # folds back on itself
        ([(0, 0), (4, 0), (4, 4), (2, 0), (0, 4)], rooms.ERROR_SELF_INTERSECTING),  # a corner touches an edge
        ([(i, i % 2) for i in range(rooms.MAX_POINTS + 1)], rooms.ERROR_TOO_MANY),
    ],
)
def test_make_room_rejects_unusable_outlines(points, code):
    with pytest.raises(PolygonError) as err:
        make_room("a", None, points)
    assert err.value.code == code


def test_rooms_from_mapping_skips_bad_entries():
    stored = {
        "kitchen": {"floor_id": "ground", "points": [[0, 0], [4, 0], [4, 3]]},
        "hall": {"floor_id": "", "points": [[0, 0], [1, 0], [1, 1]]},
        "bad": {"floor_id": "ground", "points": [[0, 0], [1, 1]]},
        "worse": {"floor_id": "ground", "points": "nope"},
        "worst": None,
    }
    result = rooms_from_mapping(stored)
    assert set(result) == {"kitchen", "hall"}
    assert result["hall"].floor_id is None
    assert rooms_from_mapping(None) == {}
    assert rooms_from_mapping([1, 2]) == {}
    by_floor = rooms_by_floor(result.values())
    assert [r.area_id for r in by_floor["ground"]] == ["kitchen"]
    assert [r.area_id for r in by_floor[None]] == ["hall"]


# --- point in polygon ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("x", "y", "inside"),
    [
        (2.0, 2.0, True),
        (0.0, 0.0, True),  # a corner
        (4.0, 4.0, True),  # the opposite corner
        (4.0, 1.0, True),  # on an edge
        (2.0, 0.0, True),  # on the bottom edge
        (4.0 + 1e-3, 1.0, False),
        (-1.0, 2.0, False),
        (2.0, 5.0, False),
        (5.0, 0.0, False),  # level with the bottom edge, outside it
    ],
)
def test_point_in_convex_polygon(x, y, inside):
    assert point_in_polygon(x, y, SQUARE) is inside
    assert point_in_polygon(x, y, list(reversed(SQUARE))) is inside, "winding does not matter"


@pytest.mark.parametrize(
    ("x", "y", "inside"),
    [
        (1.0, 1.0, True),
        (5.0, 1.0, True),  # the foot of the L
        (1.0, 5.0, True),  # the upright of the L
        (4.0, 4.0, False),  # in the notch
        (3.0, 3.0, False),  # in the notch, near the concave corner
        (2.0, 2.0, True),  # the concave corner itself
        (2.0, 4.0, True),  # on the inner edge
        (4.0, 2.0, True),  # on the inner edge
        (2.0 + 1e-3, 4.0, False),
        (6.0, 2.0, True),  # a vertex level with the concave corner
        (7.0, 2.0, False),  # a ray through two vertices
    ],
)
def test_point_in_concave_polygon(x, y, inside):
    assert point_in_polygon(x, y, ELL) is inside


def test_point_in_polygon_agrees_with_grid_area():
    """Sampling the L on a fine grid gives its area (20 m^2): no systematic edge errors."""
    rng = random.Random(7)
    hits = sum(point_in_polygon(rng.uniform(0, 6), rng.uniform(0, 6), ELL) for _ in range(20000))
    assert hits / 20000 * 36 == pytest.approx(20.0, rel=0.03)


def test_distance_to_polygon():
    assert distance_to_polygon(2, 2, SQUARE) == 0.0
    assert distance_to_polygon(4, 2, SQUARE) == 0.0
    assert distance_to_polygon(6, 2, SQUARE) == pytest.approx(2.0)
    assert distance_to_polygon(7, 8, SQUARE) == pytest.approx(5.0)  # to the corner (4, 4)
    assert distance_to_polygon(4, 4, ELL) == pytest.approx(2.0)  # from the notch to the inner edges
    room = make_room("a", None, ELL)
    assert room.distance(3, 3) == pytest.approx(1.0)
    assert room.contains(2.2, 2.2) is False
    assert room.contains(2.2, 2.2, tol=0.3) is True
    assert room.contains(9, 9, tol=0.3) is False


def test_holes_are_not_supported_an_enclosing_room_covers_the_inner_one():
    """Documented limitation: a room drawn around another also contains it."""
    outer = _rect("outer", 0, 0, 10, 10)
    inner = _rect("inner", 4, 4, 6, 6)
    assert outer.contains(5, 5) and inner.contains(5, 5)
    assert overlapping(outer, [inner]) == {"inner": pytest.approx(4.0, rel=0.05)}


# --- overlaps ------------------------------------------------------------------------


def test_rooms_sharing_a_wall_do_not_overlap():
    a = _rect("a", 0, 0, 4, 4)
    b = _rect("b", 4, 0, 8, 4)
    assert overlap_area(a, b) == 0.0
    assert overlapping(a, [a, b]) == {}


def test_overlap_area_of_crossing_rooms():
    a = _rect("a", 0, 0, 4, 4)
    b = _rect("b", 3, 1, 6, 3)  # shares a 1 x 2 strip
    assert overlap_area(a, b) == pytest.approx(2.0, rel=0.05)
    assert overlapping(a, [b]) == {"b": pytest.approx(2.0, rel=0.05)}
    # Only rooms on the same floor count, and slivers are ignored.
    assert overlapping(a, [_rect("c", 3, 1, 6, 3, floor_id="upstairs")]) == {}
    assert overlapping(a, [_rect("d", 3.95, 0, 8, 4)]) == {}
    # Identical rooms overlap completely.
    assert overlap_area(a, _rect("e", 0, 0, 4, 4)) == pytest.approx(16.0)


# --- classification ------------------------------------------------------------------


def test_masses_sum_to_one_inside_a_tiled_floor():
    tiles = [_rect(f"r{i}{j}", i * 5, j * 5, i * 5 + 5, j * 5 + 5) for i in range(4) for j in range(4)]
    masses = room_masses(tiles, 10.3, 9.1, 1.5)
    assert sum(masses.values()) == pytest.approx(1.0)
    assert max(masses, key=masses.get) == "r21"


def test_masses_only_test_reachable_rooms():
    near = _rect("near", 0, 0, 4, 4)
    far = _rect("far", 100, 100, 104, 104)
    assert set(room_masses([near, far], 2, 2, 1.0)) == {"near"}


def test_classify_centre_of_a_room_is_confident():
    bed = _rect("bed", 0, 0, 5, 5)
    guess = classify([bed, _rect("bath", 5, 0, 8, 3)], 2.5, 2.5, 1.5)
    assert guess.area_id == "bed"
    assert guess.confidence > 0.8


def test_classify_outside_every_room_is_no_room():
    bed = _rect("bed", 0, 0, 4, 4)
    guess = classify([bed], 6.0, 2.0, 2.0)
    assert guess.area_id is None
    assert guess.confidence == pytest.approx(guess.outside)
    assert 0 < guess.masses["bed"] < 0.5
    # Just outside the wall (within the tolerance) still counts as the room.
    assert classify([bed], 4.2, 2.0, 1.5).area_id == "bed"
    assert classify([], 1.0, 1.0, 1.0) == rooms.NO_GUESS
    assert classify([bed], math.nan, 1.0, 1.0) == rooms.NO_GUESS


def test_accuracy_circle_overlapping_two_rooms():
    """Near a shared wall the room holding more of the accuracy circle wins, with split confidence."""
    left = _rect("left", 0, 0, 4, 4)
    right = _rect("right", 4, 0, 8, 4)
    guess = classify([left, right], 3.6, 2.0, 2.0)
    assert guess.area_id == "left"
    assert 0.4 < guess.masses["left"] < 0.7
    assert 0.25 < guess.masses["right"] < guess.masses["left"]
    assert guess.confidence == guess.masses["left"]
    # A better fix at the same spot is more sure of it.
    assert classify([left, right], 3.6, 2.0, 0.5).confidence > guess.confidence


def test_small_room_needs_a_good_fix():
    """A closet beside a bedroom is chosen with a tight fix, the bedroom with a loose one (uniform-area prior)."""
    bedroom = _rect("bedroom", 0, 0, 4, 4)
    closet = _rect("closet", 4, 0, 5.5, 2)
    assert classify([bedroom, closet], 4.75, 1.0, 1.0).area_id == "closet"
    loose = classify([bedroom, closet], 4.75, 1.0, 4.0)
    assert loose.area_id == "bedroom"
    # Without the bedroom drawn, the closet is the only room the centre is in.
    assert classify([closet], 4.75, 1.0, 4.0).area_id == "closet"


def test_sigma_for_accuracy():
    assert rooms.sigma_for(None) == rooms.MIN_SIGMA
    assert rooms.sigma_for(0.0) == rooms.MIN_SIGMA
    assert rooms.sigma_for(math.inf) == rooms.MIN_SIGMA
    assert rooms.sigma_for(3.0) == pytest.approx(3.0 / 1.5096, rel=1e-3)


# --- hysteresis ----------------------------------------------------------------------


def test_tracker_holds_the_room_through_jitter_at_a_wall():
    left = _rect("left", 0, 0, 4, 4)
    right = _rect("right", 4, 0, 8, 4)
    tracker = RoomTracker()
    assert tracker.update([left, right], 3.5, 2.0, 2.0, "ground").area_id == "left"
    # Jitter across the wall, never two fixes in a row on the right and never by a wide margin.
    for x in (4.2, 3.9, 4.3, 3.8, 4.2, 3.9):
        published = tracker.update([left, right], x, 2.0, 2.0, "ground")
        assert published.area_id == "left"
        assert published.confidence == pytest.approx(published.masses.get("left", 0.0))
    # Staying on the right for SWITCH_FIXES fixes switches.
    results = [tracker.update([left, right], 4.3, 2.0, 2.0, "ground").area_id for _ in range(rooms.SWITCH_FIXES)]
    assert results == ["left"] * (rooms.SWITCH_FIXES - 1) + ["right"]


def test_tracker_switches_at_once_on_a_clear_move():
    left = _rect("left", 0, 0, 4, 4)
    right = _rect("right", 4, 0, 8, 4)
    tracker = RoomTracker()
    tracker.update([left, right], 1.0, 2.0, 1.5, "ground")
    assert tracker.update([left, right], 7.0, 2.0, 1.5, "ground").area_id == "right"


def test_tracker_resets_on_floor_change_and_reset():
    down = _rect("lounge", 0, 0, 4, 4)
    up = _rect("bedroom", 0, 0, 4, 4, floor_id="upstairs")
    tracker = RoomTracker()
    assert tracker.update([down], 2, 2, 1.0, "ground").area_id == "lounge"
    assert tracker.update([up], 2, 2, 1.0, "upstairs").area_id == "bedroom"
    tracker.reset()
    assert tracker.started is False
    assert tracker.update([down], 2, 2, 1.0, "ground").area_id == "lounge"


def test_tracker_leaving_to_no_room_needs_confirmation():
    room = _rect("porch", 0, 0, 4, 4)
    tracker = RoomTracker()
    tracker.update([room], 3.0, 2.0, 2.0, "ground")
    # Just beyond the tolerance, with a fair share of the circle still in the room: held.
    held = tracker.update([room], 4.5, 2.0, 2.0, "ground")
    assert held.area_id == "porch"
    # Far away, the room has lost the fix: left at once.
    gone = tracker.update([room], 20.0, 2.0, 2.0, "ground")
    assert gone.area_id is None
    assert gone.confidence == pytest.approx(1.0)


def test_tracker_leaves_a_room_that_is_no_longer_drawn():
    a = _rect("a", 0, 0, 4, 4)
    b = _rect("b", 0, 0, 4, 4)
    tracker = RoomTracker()
    tracker.update([a], 2, 2, 1.0, "ground")
    assert tracker.update([b], 2, 2, 1.0, "ground").area_id == "b"


def test_classify_is_fast_enough_for_the_update_loop():
    """A realistic floor (12 rooms) classifies in well under a millisecond on average."""
    import time  # noqa: PLC0415

    floor = [_rect(f"r{i}", (i % 4) * 4, (i // 4) * 4, (i % 4) * 4 + 4, (i // 4) * 4 + 4) for i in range(12)]
    rng = random.Random(3)
    fixes = [(rng.uniform(0, 16), rng.uniform(0, 12), rng.uniform(1.5, 5)) for _ in range(500)]
    started = time.thread_time()
    for x, y, acc in fixes:
        classify(floor, x, y, acc)
    assert (time.thread_time() - started) / len(fixes) < 1e-3


# --- the documented tie-breaks, and leaving a room that is no longer drawn --------------------


def test_equal_mass_goes_to_the_room_nearest_the_centre_then_the_smaller(monkeypatch):
    """classify's tie-break: equal mass, then distance to the centre, then the smaller room (then area_id)."""
    big = _rect("a_big", 0, 0, 10, 10)
    small = _rect("b_small", 4, 4, 6, 6)
    beside = _rect("c_beside", 10, 0, 20, 10)
    monkeypatch.setattr(rooms, "room_masses", lambda rs, *_a: dict.fromkeys((r.area_id for r in rs), 0.4))
    # The centre is in both big and small: the smaller one wins although its id sorts last.
    assert classify([big, small], 5.0, 5.0, 1.0).area_id == "b_small"
    # The centre is in c_beside only (0.1 m outside a_big, within the edge tolerance): the nearer room wins.
    assert classify([big, beside], 10.1, 5.0, 1.0).area_id == "c_beside"


def test_tracker_leaves_a_current_room_that_is_no_longer_among_the_rooms():
    """A current room missing from ``rooms`` has no mass, so the tracker leaves it at once (no streak)."""
    tracker = RoomTracker()
    kitchen, pantry = _rect("kitchen", 0, 0, 4, 4), _rect("pantry", 4, 0, 8, 4)
    assert tracker.update([kitchen, pantry], 2.0, 2.0, 1.0, "ground").area_id == "kitchen"
    assert tracker.update([pantry], 2.0, 2.0, 1.0, "ground").area_id is None
