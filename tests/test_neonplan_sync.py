"""Read-only NeonPlan store access, registry matching and shared preview problems."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr

from custom_components.bermuda import neonplan, neonplan_sync, rooms
from custom_components.bermuda.const import CONF_NEONPLAN_OWNED, CONF_ROOM_POLYGONS, CONF_SCANNER_POSITIONS, DOMAIN
from custom_components.bermuda.neonplan_sync import async_list_plans, async_plan_mtime, async_read_layout, map_layout

MAIN = "neonplan3d.building"
INDEX = "neonplan3d.plans"
POINTS = [[0.25, 0.0], [5, 0], [5, 3], [0, 3]]
BLE = "aa:bb:cc:dd:ee:03"
WIFI = "aa:bb:cc:dd:ee:01"


@pytest.fixture
async def strings(hass):
    return await neonplan_sync.async_layout_strings(hass)


@pytest.fixture
async def storage(hass: HomeAssistant, tmp_path):
    """Populate real Store envelopes in an isolated HA config directory."""
    hass.config.config_dir = str(tmp_path)
    await hass.async_add_executor_job(Path(hass.config.path(".storage")).mkdir)

    async def write(key, data):
        store = {"version": 1, "minor_version": 2, "key": key, "data": data}
        path = Path(hass.config.path(".storage", key))
        await hass.async_add_executor_job(
            path.write_bytes, data if isinstance(data, bytes) else json.dumps(store).encode()
        )
        return path

    return write


def _plan(**floor):
    return {"revision": 2, "building": {"floors": [{"name": "Floor 1", **floor}]}}


def _scanner(name="proxy_one", address=BLE, **extra):
    return SimpleNamespace(name=name, address=address, **extra)


def _entity(hass, config_entry, label, **kwargs):
    device = dr.async_get(hass).async_get_or_create(config_entry_id=config_entry.entry_id, name=label, **kwargs)
    return er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, label, config_entry=config_entry, device_id=device.id
    )


async def test_read_missing_main_and_secondary(hass, storage, caplog, strings):
    coordinator = SimpleNamespace(get_scanners=[])
    assert await async_list_plans(hass) == ("not_installed", [])
    result = await async_read_layout(hass, coordinator, "main", {})
    assert result.state == "not_installed"
    assert "not installed" in result.sentences(strings)[0]
    assert result.mtime_ns is None
    assert await async_plan_mtime(hass, "main") is None
    assert not caplog.records

    path = await storage(MAIN, _plan(rooms=[{"name": "Room A"}]))
    before = await hass.async_add_executor_job(path.read_bytes)
    assert await async_list_plans(hass) == ("ok", [("main", "Home")])
    result = await async_read_layout(hass, coordinator, "main", {})
    assert result.state == "ok"
    assert result.sentences(strings) == ["Room A has no Home Assistant area."]
    assert result.mtime_ns == await async_plan_mtime(hass, "main")
    assert result.mtime_ns is not None
    main_stamp = result.mtime_ns
    assert await hass.async_add_executor_job(path.read_bytes) == before

    await storage(
        INDEX, {"plans": [{"id": "second", "name": "Plan B"}, {"id": "main", "name": None}], "trash": [{"id": "old"}]}
    )
    assert await async_list_plans(hass) == ("ok", [("main", "Home"), ("second", "Plan B")])
    result = await async_read_layout(hass, coordinator, "second", {})
    assert result.state == "no_plan"
    assert "missing" in result.sentences(strings)[0]
    await storage(f"{MAIN}.second", _plan(rooms=[{"name": "Room B"}]))
    result = await async_read_layout(hass, coordinator, "second", {})
    assert result.plan_id == "second"
    assert result.sentences(strings) == ["Room B has no Home Assistant area."]
    assert result.mtime_ns == await async_plan_mtime(hass, "second")

    # A plan in the bin still has a file. It is no longer selectable or usable.
    await storage(f"{MAIN}.old", _plan())
    trashed = await async_read_layout(hass, coordinator, "old", {})
    assert trashed.state == "no_plan"
    assert trashed.mtime_ns == await async_plan_mtime(hass, "old")

    # Restoring touches only the index. The next poll must notice even
    # though the building file was never rewritten.
    index = await storage(INDEX, {"plans": [{"id": "main"}, {"id": "old", "name": "Plan C"}]})
    await hass.async_add_executor_job(os.utime, index, (1, 1))
    assert await async_plan_mtime(hass, "old") != trashed.mtime_ns
    restored = await async_read_layout(hass, coordinator, "old", {})
    assert restored.state == "ok"
    assert restored.mtime_ns == await async_plan_mtime(hass, "old")
    assert main_stamp == await async_plan_mtime(hass, "main")


@pytest.mark.parametrize(
    "invalid", [b"{not json", b"\xff", pytest.param(b"[" * 2000, id="deep"), b"[]", {"building": {"floors": {}}}]
)
async def test_corrupt_store_is_unreadable(hass, storage, invalid, strings):
    await storage(MAIN, invalid)
    result = await async_read_layout(hass, SimpleNamespace(get_scanners=[]), "main", {})
    assert result.state == "unreadable"
    assert "cannot read" in result.response(strings)["problems"][0]
    await storage(INDEX, invalid)
    assert await async_list_plans(hass) == ("unreadable", [])


async def test_oversize_and_unsafe_store(hass, storage, monkeypatch):
    coordinator = SimpleNamespace(get_scanners=[])
    monkeypatch.setattr(neonplan_sync, "_MAX_STORE_BYTES", 32)
    await storage(MAIN, _plan())
    assert (await async_read_layout(hass, coordinator, "main", {})).state == "unreadable"
    assert (await async_read_layout(hass, coordinator, "../other", {})).state == "unreadable"
    assert await async_plan_mtime(hass, "../other") == -1


async def test_shapes_missing_areas_and_kept_rows(hass, storage, strings):
    floor = fr.async_get(hass).async_create("Floor 1")
    areas = ar.async_get(hass)
    first = areas.async_create("Room A", floor_id=floor.floor_id).id
    other = areas.async_create("Room B", floor_id=floor.floor_id).id
    no_floor = areas.async_create("Room C").id
    saved = {"floor_id": floor.floor_id, "points": [[1, 0], [4, 2], [3, 3]]}
    options = {CONF_ROOM_POLYGONS: {first: saved, other: saved}}
    await storage(
        MAIN,
        _plan(
            ha_floor=floor.floor_id,
            rooms=[
                {"name": "Room A", "area_id": first, "points": POINTS},
                {"name": "Room C", "area_id": no_floor, "points": POINTS},
                {"name": "Room D", "area_id": "missing", "points": POINTS},
                {"name": "Room E", "area_id": first, "points": POINTS},
                {"name": "Room F", "area_id": "room_f", "points": POINTS[:2]},
            ],
            outdoor=[
                {
                    "name": "Area G",
                    "area_id": areas.async_create("Area G", floor_id=floor.floor_id).id,
                    "points": POINTS,
                }
            ],
        ),
    )
    result = await async_read_layout(hass, SimpleNamespace(get_scanners=[]), "main", options)
    assert result.rooms_matched == 2
    assert result.rooms_total == 6
    # NeonPlan's floor link cannot supply a missing area floor or freeze a matched shape's floor.
    assert result.polygons == {
        first: {"floor_id": None, "points": POINTS},
        other: saved,
        "area_g": {"floor_id": None, "points": POINTS},
    }
    assert result.owned == {"rooms": ["area_g", first], "scanners": []}
    assert options[CONF_ROOM_POLYGONS][first] == saved
    assert set(result.sentences(strings)) == {
        f"Room E shares area {first} with another room. Only the first valid shape is used.",
        "Room F has an invalid outline. There are too few corners. A room needs at least 3 distinct corners.",
        "The Home Assistant area for Room C has no floor.",
        "Room D links to an unknown Home Assistant area (missing).",
        "Room shapes kept from the manual editor: Room B.",
    }


async def test_owned_outlines_survive_unusable_area_links(hass, storage, strings):
    """A bad outline or a registry problem does not mean the user unlinked a room."""
    floor = fr.async_get(hass).async_create("Floor 1")
    areas = ar.async_get(hass)
    first = areas.async_create("Room A", floor_id=floor.floor_id).id
    no_floor = areas.async_create("Room B").id
    saved = {"floor_id": floor.floor_id, "points": [[1, 0], [4, 2], [3, 3]]}
    options = {
        CONF_ROOM_POLYGONS: {first: saved, no_floor: saved, "room_c": saved},
        CONF_SCANNER_POSITIONS: {},
        CONF_NEONPLAN_OWNED: {"rooms": [first, no_floor, "room_c"], "scanners": []},
    }
    await storage(
        MAIN,
        _plan(
            rooms=[
                {"name": "Room A", "area_id": first, "points": [[0, 0], [1, 1], [2, 2]]},
                {"name": "Room B", "area_id": no_floor, "points": POINTS},
            ],
            outdoor=[{"name": "Room C", "area_id": "room_c", "points": POINTS}],
        ),
    )
    result = await async_read_layout(hass, SimpleNamespace(get_scanners=[]), "main", options)
    assert result.rooms_matched == 0
    assert result.layout_options() == options
    assert set(result.sentences(strings)) == {
        "Room A has an invalid outline. The outline is too small or its corners lie on a line.",
        "The Home Assistant area for Room B has no floor.",
        "Room C links to an unknown Home Assistant area (room_c).",
    }


async def test_polygon_reasons_are_translated_in_preview_and_response(strings):
    """A reason code is an internal detail. Both user-facing summaries explain it."""
    reasons = {
        rooms.ERROR_FORMAT: "One or more corners have invalid coordinates.",
        rooms.ERROR_NOT_FINITE: "Each corner needs two finite coordinates.",
        rooms.ERROR_SELF_INTERSECTING: "The outline crosses itself.",
        rooms.ERROR_TOO_MANY: "There are too many corners. Bermuda supports up to 100 corners per room.",
    }
    summary = neonplan_sync.LayoutSummary(
        "ok",
        "main",
        problems=[neonplan.Problem("invalid_polygon", {"name": "Room A", "reason": code}) for code in reasons],
    )
    expected = [f"Room A has an invalid outline. {text}" for text in reasons.values()]
    assert summary.sentences(strings) == expected
    assert summary.response(strings)["problems"] == expected


async def test_incomplete_lists_do_not_imply_deletion(hass, monkeypatch):
    """A truncated or malformed collection protects its rows without freezing unrelated changes."""
    monkeypatch.setattr(neonplan, "MAX_ITEMS", 1)
    coordinator = SimpleNamespace(get_scanners=[_scanner()])
    options = {
        CONF_ROOM_POLYGONS: {"room_a": {"floor_id": "floor_1", "points": POINTS}},
        CONF_SCANNER_POSITIONS: {BLE: {"x": 1, "y": 2}},
        CONF_NEONPLAN_OWNED: {"rooms": ["room_a"], "scanners": [BLE]},
    }
    layout = neonplan.parse_building({"floors": [{"rooms": "bad", "furniture": [{}, {}]}]})
    summary = map_layout(hass, coordinator, "main", options, layout)
    assert summary.layout_options() == options
    assert {p.code for p in summary.problems} == {"invalid_data", "limit_exceeded", "unpinned"}

    layout = neonplan.parse_building({"floors": [{"rooms": "bad", "placements": []}]})
    summary = map_layout(hass, coordinator, "main", options, layout)
    assert summary.owned == {"rooms": ["room_a"], "scanners": []}
    assert summary.polygons == options[CONF_ROOM_POLYGONS]
    assert not summary.positions


async def test_relink_moves_ownership_without_removing_manual_shapes(hass, storage, strings):
    floor = fr.async_get(hass).async_create("Floor 1")
    areas = ar.async_get(hass)
    first, second, manual = [
        areas.async_create(name, floor_id=floor.floor_id).id for name in ("Room A", "Room B", "Room C")
    ]
    saved = {"floor_id": floor.floor_id, "points": POINTS}
    options = {
        CONF_ROOM_POLYGONS: {first: saved, manual: saved},
        CONF_NEONPLAN_OWNED: {"rooms": [first], "scanners": []},
    }
    await storage(MAIN, _plan(rooms=[{"name": "Room A", "area_id": second, "points": POINTS}]))
    result = await async_read_layout(hass, SimpleNamespace(get_scanners=[]), "main", options)
    assert result.polygons == {second: {"floor_id": None, "points": POINTS}, manual: saved}
    assert result.owned == {"rooms": [second], "scanners": []}
    assert set(result.sentences(strings)) == {
        "No longer in NeonPlan, removed: Room A.",
        "Room shapes kept from the manual editor: Room C.",
    }


@pytest.mark.parametrize("pinned", [False, True])
async def test_owned_scanner_returns_under_new_address(hass, storage, mock_bermuda_entry, strings, pinned):
    """The old address matches only through the stored unique_id. Wait for discovery before deciding."""
    floor = fr.async_get(hass).async_create("Floor 1")
    area = ar.async_get(hass).async_create("Room A", floor_id=floor.floor_id).id
    entity = _entity(hass, mock_bermuda_entry, "proxy_one", identifiers={(DOMAIN, "proxy_one")})
    old_key = "aa:bb:cc:dd:ee:09"
    options = {
        CONF_SCANNER_POSITIONS: {old_key: {"x": 7, "y": 8, "unique_id": WIFI}},
        CONF_ROOM_POLYGONS: {area: {"floor_id": None, "points": POINTS}},
        CONF_NEONPLAN_OWNED: {"rooms": [area], "scanners": [old_key]},
    }
    coordinator = SimpleNamespace(get_scanners=[])
    room = {"name": "Room A", "area_id": area, "points": POINTS}
    await storage(MAIN, _plan(rooms=[room]))
    offline = await async_read_layout(hass, coordinator, "main", options)
    assert offline.layout_options() == options
    assert not offline.problems

    coordinator.get_scanners.append(_scanner(entry_id=entity.device_id, unique_id=WIFI, floor_id=floor.floor_id))
    pin = {"entity_id": entity.entity_id, "x": 1, "z": 2}
    await storage(MAIN, _plan(rooms=[{**room, "area_id": None}], placements=[pin] if pinned else []))
    result = await async_read_layout(hass, coordinator, "main", offline.layout_options())
    assert result.polygons == {}
    assert result.positions == ({BLE: {"x": 1, "y": 2, "unique_id": WIFI}} if pinned else {})
    assert result.owned == {"rooms": [], "scanners": [BLE] if pinned else []}
    expected = {"Room A has no Home Assistant area."}
    if pinned:
        expected.add("No longer in NeonPlan, removed: Room A.")
    else:
        expected.update({"No longer in NeonPlan, removed: Room A, proxy_one.", "proxy_one is not pinned in NeonPlan."})
    assert set(result.response(strings)["problems"]) == expected
    assert old_key in options[CONF_SCANNER_POSITIONS]


@pytest.mark.parametrize("match", ["entry", "connection", "identifier"])
async def test_proxy_device_resolution_and_address_migration(hass, storage, mock_bermuda_entry, match, strings):
    floor = fr.async_get(hass).async_create("Floor 1", aliases={"Level 1"})
    area = ar.async_get(hass).async_create("Room A", floor_id=floor.floor_id)
    entity = _entity(
        hass,
        mock_bermuda_entry,
        "proxy_one",
        **{
            "entry": {"identifiers": {(DOMAIN, "proxy_one")}},
            "connection": {"connections": {("mac", "AA-BB-CC-DD-EE-01")}},
            "identifier": {"identifiers": {(DOMAIN, "AABBCCDDEE01")}},
        }[match],
    )
    scanner = _scanner(
        entry_id=entity.device_id if match == "entry" else "bluetooth_id", unique_id=WIFI, area_id=area.id
    )
    coordinator = SimpleNamespace(get_scanners=[scanner])
    manual = {"x": 7, "y": 8}
    options = {CONF_SCANNER_POSITIONS: {WIFI: manual, "offline": manual}}
    await storage(MAIN, _plan(name="lEVEL 1", furniture=[{"entity": entity.entity_id, "x": 12.75, "z": -3.5, "y": 9}]))
    result = await async_read_layout(hass, coordinator, "main", options)
    assert result.positions == {BLE: {"x": 12.75, "y": -3.5, "unique_id": WIFI}, "offline": manual}
    assert result.owned == {"rooms": [], "scanners": [BLE]}
    assert options[CONF_SCANNER_POSITIONS] == {WIFI: manual, "offline": manual}
    assert result.response(strings) == {
        "state": "ok",
        "plan_id": "main",
        "rooms_total": 0,
        "rooms_matched": 0,
        "scanners_placed": 1,
        "scanners_total": 1,
        "problems": ["Scanner positions kept from the manual editor: offline."],
    }


@pytest.mark.parametrize(
    ("link", "name", "mismatch"),
    [
        ("floor_1", "Level A", None),  # Matching link, different name.
        # A conflicting link takes precedence even if the displayed names match.
        (
            "floor_2",
            "Floor 1",
            "proxy_one is pinned on Floor 1 in NeonPlan. That floor links to Floor 2, "
            "but Home Assistant places the scanner on Floor 1.",
        ),
        ("deleted", "lEvEl 1", None),  # Stale link, matching alias.
        ("deleted", "Level B", "proxy_one is pinned on Level B in NeonPlan but is on Floor 1 in Home Assistant."),
        (None, "fLOOR 1", None),
    ],
)
async def test_pin_prefers_a_valid_ha_floor_link(hass, storage, mock_bermuda_entry, strings, link, name, mismatch):
    floors = fr.async_get(hass)
    first = floors.async_create("Floor 1", aliases={"Level 1"})
    floors.async_create("Floor 2")
    entity = _entity(hass, mock_bermuda_entry, "proxy_one", identifiers={(DOMAIN, "proxy_one")})
    scanner = _scanner(entry_id=entity.device_id, floor_id=first.floor_id)
    pin = {"entity_id": entity.entity_id, "x": 2, "z": 3}
    await storage(MAIN, _plan(name=name, ha_floor=link, placements=[pin]))
    result = await async_read_layout(hass, SimpleNamespace(get_scanners=[scanner]), "main", {})
    assert result.scanners_placed == 1
    if mismatch:
        assert [problem.code for problem in result.problems] == ["floor_mismatch"]
        assert result.sentences(strings) == [mismatch]
    else:
        assert not result.problems


@pytest.mark.parametrize(("floor_id", "label"), [("plan_level", "plan_level"), (None, "an unnamed floor")])
async def test_blank_floor_name_in_both_pin_problems(hass, storage, mock_bermuda_entry, strings, floor_id, label):
    floor = fr.async_get(hass).async_create("Floor 1")
    entity = _entity(hass, mock_bermuda_entry, "proxy_one", identifiers={(DOMAIN, "proxy_one")})
    scanner = _scanner(entry_id=entity.device_id, floor_id=floor.floor_id)
    await storage(
        MAIN,
        _plan(
            id=floor_id,
            name="   ",
            placements=[{"x": 0, "z": 0}],
            furniture=[{"entity": entity.entity_id, "x": 1, "z": 2}],
        ),
    )
    result = await async_read_layout(hass, SimpleNamespace(get_scanners=[scanner]), "main", {})
    assert result.sentences(strings) == [
        f"A pin on {label} has no entity.",
        f"proxy_one is pinned on {label} in NeonPlan but is on Floor 1 in Home Assistant.",
    ]
    if not floor_id:
        translated = result.sentences({**strings, "unnamed_floor": "Floor X"})
        assert all("Floor X" in line for line in translated)


async def test_pin_problems_and_manual_positions(hass, storage, mock_bermuda_entry, strings):
    floor = fr.async_get(hass).async_create("Floor 2")
    first = _entity(hass, mock_bermuda_entry, "proxy_one", identifiers={(DOMAIN, "proxy_one")})
    other = _entity(hass, mock_bermuda_entry, "other", identifiers={(DOMAIN, "other")})
    second = _entity(hass, mock_bermuda_entry, "proxy_two", identifiers={(DOMAIN, "proxy_two")})
    scanners = [
        _scanner(entry_id=first.device_id, floor_id=floor.floor_id),
        _scanner("proxy_two", "aa:bb:cc:dd:ee:04", entry_id=second.device_id),
        _scanner("proxy_three", "aa:bb:cc:dd:ee:05"),
        _scanner("proxy_four", "aa:bb:cc:dd:ee:06"),
    ]
    manual = {"x": 2.25, "y": 3}
    options = {CONF_SCANNER_POSITIONS: {scanners[2].address: manual}}
    duplicate = er.async_get(hass).async_get_or_create("sensor", DOMAIN, "duplicate", device_id=second.device_id)
    await storage(
        MAIN,
        _plan(
            placements=[
                {"entity_id": first.entity_id, "x": 1, "z": 2},
                {"entity_id": first.entity_id, "x": 4, "z": 5},
                {"entity_id": second.entity_id, "x": 0, "z": 3},
                {"entity_id": duplicate.entity_id, "x": 7, "z": 6},
                {"entity_id": other.entity_id, "x": 4, "z": 6},
                {"entity_id": "sensor.unknown", "x": 1, "z": 3},
                {"x": 1, "z": 3},
                {"entity_id": "sensor.invalid", "x": None, "z": 3},
            ]
        ),
    )
    result = await async_read_layout(hass, SimpleNamespace(get_scanners=scanners), "main", options)
    assert result.scanners_placed == 2
    assert result.scanners_total == 4
    assert result.positions[BLE] == {"x": 1, "y": 2, "unique_id": BLE}
    assert result.positions[scanners[1].address]["x"] == 0
    assert result.positions[scanners[2].address] == manual
    assert result.owned == {"rooms": [], "scanners": [BLE, scanners[1].address]}
    assert set(result.sentences(strings)) == {
        f"{first.entity_id} is pinned more than once. Only its first valid pin is used.",
        "A pin on Floor 1 has no entity.",
        "The pin for sensor.invalid has an invalid position.",
        "proxy_one is pinned on Floor 1 in NeonPlan but is on Floor 2 in Home Assistant.",
        "proxy_two has no Home Assistant floor. Check its area assignment.",
        "proxy_two is pinned through multiple entities. Only its first pin is used.",
        f"{other.entity_id} does not belong to a Bermuda scanner.",
        "The pin for sensor.unknown refers to an unknown Home Assistant entity.",
        "2 scanners are not pinned in NeonPlan: proxy_four, proxy_three.",
        "Scanner positions kept from the manual editor: proxy_three.",
    }


async def test_remap_uses_new_scanners_without_repeating_problems(hass, mock_bermuda_entry, strings):
    entity = _entity(hass, mock_bermuda_entry, "proxy_one", identifiers={(DOMAIN, "proxy_one")})
    floor = fr.async_get(hass).async_create("Floor 1")
    layout = neonplan.parse_building(
        {
            "floors": [
                {"name": "FLOOR 1", "placements": [{"entity_id": entity.entity_id, "x": 1, "z": 2}], "rooms": "bad"}
            ]
        }
    )
    coordinator = SimpleNamespace(get_scanners=[])
    before = map_layout(hass, coordinator, "main", {}, layout)
    assert before.sentences(strings) == [
        "NeonPlan has invalid data in rooms.",
        f"{entity.entity_id} does not belong to a Bermuda scanner.",
    ]
    coordinator.get_scanners.append(_scanner(entry_id=entity.device_id, floor_id=floor.floor_id))
    after = map_layout(hass, coordinator, "main", {}, layout)
    assert after.scanners_placed == 1
    assert after.sentences(strings) == ["NeonPlan has invalid data in rooms."]
    assert len(before.problems) == 2 and len(layout.problems) == 1


async def test_ambiguous_mac_does_not_override_a_direct_match(hass, mock_bermuda_entry, strings):
    floor = fr.async_get(hass).async_create("Floor 1")
    entity = _entity(hass, mock_bermuda_entry, "proxy_one", identifiers={(DOMAIN, WIFI)})
    scanner = _scanner(unique_id=WIFI, floor_id=floor.floor_id)
    other = _scanner("proxy_two", "aa:bb:cc:dd:ee:04", address_wifi_mac=WIFI)
    coordinator = SimpleNamespace(devices={s.address: s for s in (scanner, other)}, scanner_list=[BLE, other.address])
    plan_floor = {"name": "Floor 1", "placements": [{"entity_id": entity.entity_id, "x": 1, "z": 2}]}
    layout = neonplan.parse_building({"floors": [plan_floor, *([{}] * neonplan.MAX_FLOORS)]})
    result = map_layout(hass, coordinator, "main", {}, layout)
    assert result.positions == {}
    assert result.sentences(strings) == [
        "NeonPlan has too many entries in floors. Some were skipped.",
        f"{entity.entity_id} matches more than one Bermuda scanner. Its pin was skipped.",
        "2 scanners are not pinned in NeonPlan: proxy_one, proxy_two.",
    ]
    scanner.entry_id = entity.device_id
    result = map_layout(hass, coordinator, "main", {}, layout)
    assert result.positions == {BLE: {"x": 1, "y": 2, "unique_id": WIFI}}
    assert result.sentences(strings)[-1] == "proxy_two is not pinned in NeonPlan."
