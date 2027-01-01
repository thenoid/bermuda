"""The NeonPlan reader only needs plain dictionaries from the stores."""

import math

import pytest

from custom_components.bermuda import neonplan as np
from custom_components.bermuda import rooms

POINTS = [[-2, 1], [3, 1], [3, 4], [-2, 4]]
ROOM = {"name": "Room A", "area_id": "room_a", "points": POINTS}
PIN = {"entity_id": "sensor.proxy_one", "x": -1, "y": 2.5, "z": 3}


def test_plans_and_building_stores():
    index = {
        "plans": [
            {"id": "p2", "name": "Plan B"},
            {"id": "main", "name": None},
            {"id": "p1", "name": "Plan A"},
            {"id": "p1", "name": "Duplicate"},
            None,
            {"id": []},
            {"id": "../x"},
        ],
        "trash": [{"id": "p3", "name": "Plan C"}],
        "locate_plan": "p1",
    }
    assert np.list_plans(index) == [("main", "Home"), ("p2", "Plan B"), ("p1", "Plan A")]
    assert np.list_plans(None) == [("main", "Home")]
    assert np.list_plans({"plans": "bad"}) == []
    assert np.list_plans({"plans": [{"id": "main", "name": "Plan A"}]}) == [("main", "Plan A")]
    assert np.PLANS_KEY == "neonplan3d.plans"
    assert np.building_key("main") == "neonplan3d.building"
    assert np.building_key("p2") == "neonplan3d.building.p2"
    for bad in ["", "../x", "p/2", "p2\n", "x" * 200, None, 42]:
        with pytest.raises(ValueError):
            np.building_key(bad)
    building = {"floors": []}
    assert np.unwrap_building({"version": 1, "data": {"revision": 2, "building": building}}) == building
    for bad in [None, [], {}, {"data": 3}, {"data": {"building": []}}, {"data": {"building": {"floors": "bad"}}}]:
        assert np.unwrap_building(bad) is None


def test_shared_frame_including_outdoor_and_furniture():
    floor = {
        "name": "Floor 1",
        "rooms": [{**ROOM, "points": [*POINTS, POINTS[0]]}],
        "placements": [PIN],
        "outdoor": [{"area_id": "area_a", "points": POINTS}],  # no name
        "unknown": True,
    }
    other = {
        "name": "Floor 2",
        "elevation": 3.5,
        "outdoor": [{"name": "Area B", "area_id": "area_b", "points": POINTS}],
        "furniture": [{"entity": "sensor.proxy_two", "x": -1, "z": 3}, {"entity": "none"}, {"entity": None}, {}],
    }
    parsed = np.parse_building({"floors": [floor, other]})
    expected = tuple((x, y) for x, y in POINTS)
    assert parsed.rooms_total == 2
    assert parsed.rooms == [
        np.Room("room_a", "Room A", "Floor 1", expected),
        np.Room("area_b", "Area B", "Floor 2", expected),
    ]
    assert parsed.placements == [
        np.Placement("sensor.proxy_one", -1, 3, "Floor 1"),
        np.Placement("sensor.proxy_two", -1, 3, "Floor 2"),
    ]
    assert not parsed.problems


def test_missing_links_and_duplicates_keep_first_usable_rows():
    floor = {
        "name": "Floor 1",
        "rooms": [{**ROOM, "area_id": None}, {**ROOM, "points": []}, ROOM],
        "placements": [{"x": 2, "z": 2}, {"entity_id": "sensor.proxy_one"}, PIN],
    }
    other = {
        "name": "Floor 2",
        "outdoor": [ROOM, {"name": "Area B", "points": POINTS}],
        "furniture": [{"entity": "sensor.proxy_one", "x": 6, "z": 9}],
    }
    parsed = np.parse_building({"floors": [floor, other]})
    assert parsed.rooms_total == 5
    assert [room.floor_name for room in parsed.rooms] == ["Floor 1"]
    assert parsed.placements == [np.Placement("sensor.proxy_one", -1, 3, "Floor 1")]
    assert parsed.problems == [
        np.Problem("room_no_area", {"name": "Room A"}),
        np.Problem("invalid_polygon", {"name": "Room A", "reason": rooms.ERROR_TOO_FEW}),
        np.Problem("placement_no_entity", {"floor": "Floor 1"}),
        np.Problem("invalid_position", {"entity_id": "sensor.proxy_one"}),
        np.Problem("duplicate_area", {"name": "Room A", "area_id": "room_a"}),
        np.Problem("room_no_area", {"name": "Area B"}),
        np.Problem("duplicate_entity", {"entity_id": "sensor.proxy_one"}),
    ]


def test_malformed_data_skips_bad_rows():
    for building in [None, "bad", [42], {}, {"floors": {}}, {"floors": [False]}]:
        assert np.parse_building(building).problems[0].code == "invalid_data"
    floor = {
        "name": ["bad"],
        "rooms": [False, {"name": [], "area_id": []}, ROOM],
        "outdoor": 42,
        "placements": [None, {"entity_id": []}, PIN],
        "furniture": {},
    }
    parsed = np.parse_building({"floors": [floor]})
    assert [room.area_id for room in parsed.rooms] == ["room_a"]
    assert [pin.entity_id for pin in parsed.placements] == ["sensor.proxy_one"]
    assert {p.code for p in parsed.problems} == {"invalid_data", "room_no_area", "placement_no_entity"}


def test_bad_numbers_are_never_coordinates():
    for value in [math.nan, math.inf, -math.inf, True, 1001, -(10**500), "3", None, [], {}]:
        floor = {
            "rooms": [{**ROOM, "points": [[0, value], [1, 0], [1, 1]]}],
            "placements": [{**PIN, "x": value}, {**PIN, "z": value}],
        }
        parsed = np.parse_building({"floors": [floor]})
        assert not parsed.rooms and not parsed.placements
        assert [issue.code for issue in parsed.problems] == ["invalid_polygon", "invalid_position", "invalid_position"]


@pytest.mark.parametrize(
    ("points", "reason"),
    [
        ([None], rooms.ERROR_FORMAT),
        ([{}], rooms.ERROR_FORMAT),
        ([[0, 1], [1, 2]], rooms.ERROR_TOO_FEW),
        ([[0, 0], [4, 4], [0, 4], [4, 0]], rooms.ERROR_SELF_INTERSECTING),
        ([[0, 0]] * 100_000, rooms.ERROR_TOO_MANY),
    ],
)
def test_bad_outline_reason(points, reason):
    parsed = np.parse_building({"floors": [{"rooms": [{**ROOM, "points": points}]}]})
    assert not parsed.rooms
    assert parsed.linked_areas == {"room_a"}
    assert parsed.problems == [np.Problem("invalid_polygon", {"name": "Room A", "reason": reason})]


def test_caps_before_processing_rows():
    assert len(np.list_plans({"plans": [{"id": f"p{i}"} for i in range(500)]})) == np.MAX_PLANS
    floor = {"rooms": [ROOM] * 100_000, "placements": [PIN] * 100_000}
    # The work bound applies across floors even when everything hits the limit.
    parsed = np.parse_building({"floors": [floor] * 100_000})
    assert parsed.rooms_total == np.MAX_ROOMS
    assert sum(issue.code == "duplicate_entity" for issue in parsed.problems) == np.MAX_ITEMS - 1
    assert {p.params["field"] for p in parsed.problems if p.code == "limit_exceeded"} == {
        "floors",
        "rooms",
        "placements",
    }
