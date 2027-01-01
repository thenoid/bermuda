"""The room_shapes / room_shape_edit options steps: preview, staging, merge-on-save, delete and validation."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import floor_registry as fr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bermuda.config_flow import ROOM_AREA, ROOM_FLOOR, ROOM_POINTS, BermudaOptionsFlowHandler
from custom_components.bermuda.const import CONF_ROOM_POLYGONS, CONF_SAVE_AND_CLOSE, CONF_TRILAT_ENABLED, DOMAIN, NAME

from .const import MOCK_CONFIG

KITCHEN_POINTS = [[0.0, 0.0], [4.0, 0.0], [4.0, 3.0], [0.0, 3.0]]


async def _areas(hass: HomeAssistant) -> dict[str, str]:
    """Two floors; a kitchen and lounge (with scanners) and a closet (none) downstairs; a bedroom upstairs."""
    floors = fr.async_get(hass)
    ground = floors.async_create("Ground").floor_id
    first = floors.async_create("First").floor_id
    areas = ar.async_get(hass)
    return {
        "kitchen": areas.async_create("Kitchen", floor_id=ground).id,
        "lounge": areas.async_create("Lounge", floor_id=ground).id,
        "closet": areas.async_create("Master Closet", floor_id=ground).id,
        "bedroom": areas.async_create("Bedroom", floor_id=first).id,
        "porch": areas.async_create("Front Porch").id,  # no floor
        "ground": ground,
        "first": first,
    }


async def _flow(hass: HomeAssistant, options: dict, ids: dict[str, str]) -> BermudaOptionsFlowHandler:
    scanners = [
        SimpleNamespace(address="aa:00:00:00:00:01", name="Kitchen proxy", area_id=ids["kitchen"]),
        SimpleNamespace(address="aa:00:00:00:00:02", name="Lounge proxy", area_id=ids["lounge"]),
        SimpleNamespace(address="aa:00:00:00:00:03", name="Bedroom proxy", area_id=ids["bedroom"]),
    ]
    coordinator = SimpleNamespace(
        devices={s.address: s for s in scanners},
        scanner_list=[s.address for s in scanners],
        count_active_devices=lambda: 0,
        count_active_scanners=lambda: len(scanners),
        get_active_scanner_summary=list,
    )
    entry = MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG, options=options, entry_id="rooms", title=NAME)
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(coordinator=coordinator)
    flow = BermudaOptionsFlowHandler(entry)
    flow.hass = hass
    flow.handler = entry.entry_id
    result = await flow.async_step_init()
    assert "room_shapes" in result["menu_options"]
    return flow


def _suggested(result, key):
    return next(k.description["suggested_value"] for k in result["data_schema"].schema if k.schema == key)


def _area_options(result) -> dict[str, str]:
    selector = next(v for k, v in result["data_schema"].schema.items() if k.schema == ROOM_AREA)
    return {option["value"]: option["label"] for option in selector.config["options"]}


def _preview(result) -> str:
    return result["description_placeholders"]["suffix"]


async def _edit(flow, area_id, points, floor=None):
    result = await flow.async_step_room_shapes(user_input={ROOM_AREA: area_id, CONF_SAVE_AND_CLOSE: False})
    assert result["step_id"] == "room_shape_edit"
    data = {ROOM_POINTS: points}
    if floor is not None:
        data[ROOM_FLOOR] = floor
    return await flow.async_step_room_shape_edit(user_input=data)


async def test_form_lists_areas_and_previews_shapes_per_floor(hass: HomeAssistant):
    ids = await _areas(hass)
    saved = {ids["kitchen"]: {"floor_id": ids["ground"], "points": KITCHEN_POINTS}}
    flow = await _flow(hass, {CONF_ROOM_POLYGONS: saved, CONF_TRILAT_ENABLED: True}, ids)
    result = await flow.async_step_room_shapes()
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "room_shapes"
    options = _area_options(result)
    assert options[ids["kitchen"]] == "Kitchen (Ground): shape"
    assert options[ids["closet"]] == "Master Closet (Ground): no shape, no scanner"
    assert options[ids["porch"]] == "Front Porch (no floor): no shape, no scanner"
    preview = _preview(result)
    assert "**Ground**: 1 of 3 areas have a shape." in preview
    assert "**First**: 0 of 1 areas have a shape." in preview
    assert "|Kitchen|4 corners, 12.0 m²|yes|" in preview
    assert "|Master Closet|none|no|" in preview
    assert "Trilateration is off" not in preview


async def test_edit_shows_current_shape_then_stages_without_saving(hass: HomeAssistant):
    ids = await _areas(hass)
    saved = {ids["kitchen"]: {"floor_id": ids["ground"], "points": KITCHEN_POINTS}}
    flow = await _flow(hass, {CONF_ROOM_POLYGONS: saved}, ids)
    result = await flow.async_step_room_shapes(user_input={ROOM_AREA: ids["kitchen"]})
    assert result["step_id"] == "room_shape_edit"
    assert result["description_placeholders"]["area"] == "Kitchen"
    assert _suggested(result, ROOM_POINTS) == "0,0; 4,0; 4,3; 0,3"
    assert _suggested(result, ROOM_FLOOR) == ids["ground"]

    result = await _edit(flow, ids["closet"], "4,0; 5.5,0; 5.5,2; 4,2")
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "room_shapes"
    assert "Staged **Master Closet**: 4 corners, 3.0 m² (not saved yet)." in _preview(result)
    assert "|Master Closet|4 corners, 3.0 m²|no|" in _preview(result)
    assert flow.options[CONF_ROOM_POLYGONS] == saved, "nothing is saved until Save and Close"
    # The staged notice is shown once.
    assert "Staged" not in _preview(await flow.async_step_room_shapes())


async def test_save_merges_edits_and_keeps_other_rooms(hass: HomeAssistant):
    ids = await _areas(hass)
    gone = {"floor_id": ids["ground"], "points": [[20, 20], [22, 20], [22, 22]]}
    saved = {
        ids["kitchen"]: {"floor_id": ids["ground"], "points": KITCHEN_POINTS},
        "deleted_area": gone,
    }
    flow = await _flow(hass, {CONF_ROOM_POLYGONS: saved, "other_option": 5}, ids)
    await _edit(flow, ids["closet"], "4,0; 5.5,0; 5.5,2; 4,2")
    await _edit(flow, ids["bedroom"], "0 0\n5 0\n5 4\n0 4")
    result = await flow.async_step_room_shapes(user_input={CONF_SAVE_AND_CLOSE: True})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"]["other_option"] == 5
    assert result["data"][CONF_ROOM_POLYGONS] == {
        ids["kitchen"]: {"floor_id": ids["ground"], "points": KITCHEN_POINTS},
        "deleted_area": gone,  # an area that no longer exists keeps its shape until deleted
        # The area's own floor is not stored, so the shape follows the area to another floor.
        ids["closet"]: {"floor_id": None, "points": [[4.0, 0.0], [5.5, 0.0], [5.5, 2.0], [4.0, 2.0]]},
        ids["bedroom"]: {"floor_id": None, "points": [[0.0, 0.0], [5.0, 0.0], [5.0, 4.0], [0.0, 4.0]]},
    }


async def test_empty_points_delete_a_room(hass: HomeAssistant):
    ids = await _areas(hass)
    saved = {
        ids["kitchen"]: {"floor_id": ids["ground"], "points": KITCHEN_POINTS},
        ids["lounge"]: {"floor_id": ids["ground"], "points": [[4, 0], [9, 0], [9, 3], [4, 3]]},
    }
    flow = await _flow(hass, {CONF_ROOM_POLYGONS: saved}, ids)
    result = await _edit(flow, ids["kitchen"], "   ")
    assert result["step_id"] == "room_shapes"
    assert "Removed the shape of **Kitchen** (not saved yet)." in _preview(result)
    result = await flow.async_step_room_shapes(user_input={CONF_SAVE_AND_CLOSE: True})
    assert result["data"][CONF_ROOM_POLYGONS] == {ids["lounge"]: saved[ids["lounge"]]}


@pytest.mark.parametrize(
    ("points", "error"),
    [
        ("0,0; 4,0", "room_too_few_points"),
        ("0,0; 4,x; 4,3", "room_points_format"),
        ("0,0; 4,0; 4", "room_points_format"),
        ("0,0; inf,0; 4,3", "room_points_not_finite"),
        ("0,0; 1,0; 2,0", "room_degenerate"),
        ("0,0; 4,4; 4,0; 0,4", "room_self_intersecting"),
    ],
)
async def test_invalid_points_are_a_form_error(hass: HomeAssistant, points, error):
    ids = await _areas(hass)
    flow = await _flow(hass, {}, ids)
    result = await _edit(flow, ids["kitchen"], points)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "room_shape_edit"
    assert result["errors"] == {ROOM_POINTS: error}
    assert _suggested(result, ROOM_POINTS) == points, "what the user typed is shown again"
    result = await flow.async_step_room_shapes(user_input={CONF_SAVE_AND_CLOSE: True})
    assert result["data"][CONF_ROOM_POLYGONS] == {}


async def test_area_without_floor_needs_a_floor(hass: HomeAssistant):
    ids = await _areas(hass)
    flow = await _flow(hass, {}, ids)
    result = await _edit(flow, ids["porch"], "0,-3; 4,-3; 4,0; 0,0")
    assert result["errors"] == {ROOM_FLOOR: "room_floor_required"}
    result = await flow.async_step_room_shape_edit(
        user_input={ROOM_POINTS: "0,-3; 4,-3; 4,0; 0,0", ROOM_FLOOR: ids["ground"]}
    )
    assert result["step_id"] == "room_shapes"
    result = await flow.async_step_room_shapes(user_input={CONF_SAVE_AND_CLOSE: True})
    assert result["data"][CONF_ROOM_POLYGONS][ids["porch"]]["floor_id"] == ids["ground"]


async def test_floor_can_be_overridden(hass: HomeAssistant):
    ids = await _areas(hass)
    flow = await _flow(hass, {}, ids)
    await _edit(flow, ids["kitchen"], "0,0; 4,0; 4,3", floor=ids["first"])
    result = await flow.async_step_room_shapes(user_input={CONF_SAVE_AND_CLOSE: True})
    assert result["data"][CONF_ROOM_POLYGONS][ids["kitchen"]]["floor_id"] == ids["first"]


async def test_area_floor_is_not_stored_and_overrides_are_flagged(hass: HomeAssistant):
    """Picking the area's own floor stores no floor; a different floor is an override, shown in the preview."""
    ids = await _areas(hass)
    flow = await _flow(hass, {}, ids)
    await _edit(flow, ids["kitchen"], "0,0; 4,0; 4,3; 0,3", floor=ids["ground"])
    result = await _edit(flow, ids["lounge"], "4,0; 8,0; 8,3; 4,3", floor=ids["first"])
    preview = _preview(result)
    assert "|Kitchen|4 corners, 12.0 m²|yes|" in preview
    assert "|Lounge|4 corners, 12.0 m² (floor set on the shape; the area is on Ground)|yes|" in preview
    result = await flow.async_step_room_shapes(user_input={CONF_SAVE_AND_CLOSE: True})
    saved = result["data"][CONF_ROOM_POLYGONS]
    assert saved[ids["kitchen"]]["floor_id"] is None
    assert saved[ids["lounge"]]["floor_id"] == ids["first"]
    # Re-opening the override pre-fills its own floor; picking the area's floor clears the override.
    flow = await _flow(hass, {CONF_ROOM_POLYGONS: saved}, ids)
    result = await flow.async_step_room_shapes(user_input={ROOM_AREA: ids["lounge"]})
    assert _suggested(result, ROOM_FLOOR) == ids["first"]
    await flow.async_step_room_shape_edit(user_input={ROOM_POINTS: "4,0; 8,0; 8,3; 4,3", ROOM_FLOOR: ids["ground"]})
    result = await flow.async_step_room_shapes(user_input={CONF_SAVE_AND_CLOSE: True})
    assert result["data"][CONF_ROOM_POLYGONS][ids["lounge"]]["floor_id"] is None


async def test_shape_of_a_deleted_area_can_be_removed(hass: HomeAssistant):
    """A shape whose area no longer exists is listed (so the select accepts it) and can be cleared."""
    ids = await _areas(hass)
    gone = {"floor_id": ids["ground"], "points": [[20, 20], [22, 20], [22, 22]]}
    saved = {ids["kitchen"]: {"floor_id": None, "points": KITCHEN_POINTS}, "deleted_area": gone}
    flow = await _flow(hass, {CONF_ROOM_POLYGONS: saved}, ids)
    result = await flow.async_step_room_shapes()
    assert "belongs to an area that no longer exists, so it is not used" in _preview(result)
    assert _area_options(result)["deleted_area"] == "deleted_area (deleted area): shape"
    # The form's own schema accepts the orphan (a SelectSelector rejects unlisted values).
    assert result["data_schema"]({ROOM_AREA: "deleted_area"})[ROOM_AREA] == "deleted_area"
    result = await flow.async_step_room_shapes(user_input={ROOM_AREA: "deleted_area"})
    assert result["step_id"] == "room_shape_edit"
    assert result["description_placeholders"]["area"] == "deleted_area"
    assert _suggested(result, ROOM_POINTS) == "20,20; 22,20; 22,22"
    result = await flow.async_step_room_shape_edit(user_input={ROOM_POINTS: ""})
    assert result["step_id"] == "room_shapes"
    assert "deleted_area" not in _area_options(result)
    assert "no longer exists" not in _preview(result)
    result = await flow.async_step_room_shapes(user_input={CONF_SAVE_AND_CLOSE: True})
    assert result["data"][CONF_ROOM_POLYGONS] == {ids["kitchen"]: saved[ids["kitchen"]]}


async def test_overlaps_and_trilateration_off_are_warned_about(hass: HomeAssistant):
    ids = await _areas(hass)
    saved = {ids["kitchen"]: {"floor_id": ids["ground"], "points": KITCHEN_POINTS}}
    flow = await _flow(hass, {CONF_ROOM_POLYGONS: saved}, ids)
    # Overlaps the kitchen by a 1 x 3 strip: allowed, but warned about.
    result = await _edit(flow, ids["lounge"], "3,0; 8,0; 8,3; 3,3")
    assert result["step_id"] == "room_shapes"
    preview = _preview(result)
    assert "**Kitchen** overlaps **Lounge** by about 3.0 m²." in preview
    assert "Trilateration is off, so the Position area sensors are not created." in preview
    # Touching along the wall is fine; the same room upstairs does not overlap.
    await _edit(flow, ids["lounge"], "4,0; 8,0; 8,3; 4,3")
    result = await _edit(flow, ids["bedroom"], "0,0; 4,0; 4,3; 0,3")
    assert "overlaps" not in _preview(result)


async def test_room_shapes_through_the_options_flow(hass: HomeAssistant, setup_bermuda_entry: MockConfigEntry):
    """The menu entry and both steps work through Home Assistant's options flow manager."""
    ids = await _areas(hass)
    manager = hass.config_entries.options
    result = await manager.async_init(setup_bermuda_entry.entry_id)
    assert "room_shapes" in result["menu_options"]
    result = await manager.async_configure(result["flow_id"], user_input={"next_step_id": "room_shapes"})
    assert result["step_id"] == "room_shapes"
    result = await manager.async_configure(result["flow_id"], user_input={ROOM_AREA: ids["closet"]})
    assert result["step_id"] == "room_shape_edit"
    result = await manager.async_configure(result["flow_id"], user_input={ROOM_POINTS: "4,0; 5.5,0; 5.5,2; 4,2"})
    assert result["step_id"] == "room_shapes"
    result = await manager.async_configure(result["flow_id"], user_input={CONF_SAVE_AND_CLOSE: True})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert setup_bermuda_entry.options[CONF_ROOM_POLYGONS] == {
        ids["closet"]: {"floor_id": None, "points": [[4.0, 0.0], [5.5, 0.0], [5.5, 2.0], [4.0, 2.0]]}
    }
    # The reloaded coordinator has the option (whitelisted) and the room.
    coordinator = setup_bermuda_entry.runtime_data.coordinator
    assert coordinator.options[CONF_ROOM_POLYGONS] == setup_bermuda_entry.options[CONF_ROOM_POLYGONS]
    assert [room.area_id for room in coordinator._rooms[ids["ground"]]] == [ids["closet"]]
