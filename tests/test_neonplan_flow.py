"""Layout source options, including preview, ownership and manual editing."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bermuda import neonplan_sync
from custom_components.bermuda.config_flow import ROOM_AREA, BermudaOptionsFlowHandler
from custom_components.bermuda.const import (
    CONF_LAYOUT_SOURCE,
    CONF_NEONPLAN_OWNED,
    CONF_NEONPLAN_PLAN,
    CONF_ROOM_POLYGONS,
    CONF_SAVE_AND_CLOSE,
    CONF_SCANNER_POSITIONS,
    DOMAIN,
    NAME,
)

from .const import MOCK_CONFIG

SCANNER_ONE = "aa:00:00:00:00:01"
SCANNER_TWO = "aa:00:00:00:00:02"
SHAPE = [[1, 1], [5, 1], [5, 4]]
NEONPLAN = {CONF_LAYOUT_SOURCE: "neonplan", CONF_NEONPLAN_PLAN: "plan_b"}


def _write_store(storage: Path, key: str, data: dict) -> None:
    storage.mkdir(exist_ok=True)
    store = {"version": 1, "minor_version": 2, "key": key, "data": data}
    (storage / key).write_text(json.dumps(store), encoding="utf-8")


def _write_plan(storage: Path, area_id: str, entity_id: str) -> None:
    index = {"plans": [{"id": "main", "name": None}, {"id": "plan_b", "name": "Plan B"}]}
    floor = {
        "name": "Floor 1",
        "rooms": [
            {"area_id": area_id, "name": "Room A", "points": SHAPE},
            {"area_id": None, "name": "Room C\n[<A>](#)", "points": SHAPE},
        ],
        "placements": [{"entity_id": entity_id, "x": 2, "z": 3}],
    }
    for key, data in (
        ("neonplan3d.plans", index),
        ("neonplan3d.building", {"building": {"floors": [{"name": "Floor 1", "rooms": [], "placements": []}]}}),
        ("neonplan3d.building.plan_b", {"building": {"floors": [floor]}, "revision": 1}),
    ):
        _write_store(storage, key, data)


async def test_preview_and_save_selected_plan(hass: HomeAssistant, tmp_path: Path):
    hass.config.config_dir = str(tmp_path)
    floor_id = fr.async_get(hass).async_create("Floor 1").floor_id
    areas = ar.async_get(hass)
    room_a = areas.async_create("Room A", floor_id=floor_id).id
    room_b = areas.async_create("Room B", floor_id=floor_id).id
    saved_shape = {"floor_id": None, "points": [[6, 0], [8, 0], [8, 4]]}
    saved_pin = {"x": 7, "y": 1, "unique_id": SCANNER_TWO}
    options = {
        CONF_SCANNER_POSITIONS: {SCANNER_ONE: {"x": 0, "y": 0}, SCANNER_TWO: saved_pin},
        CONF_ROOM_POLYGONS: {room_a: saved_shape, room_b: saved_shape},
    }
    entry = MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG, options=options, title=NAME)
    entry.add_to_hass(hass)
    scanners = []
    for address, name, area_id in ((SCANNER_ONE, "proxy_one", room_a), (SCANNER_TWO, "proxy_two", room_b)):
        device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, address)})
        scanners.append(
            SimpleNamespace(
                address=address, name=name, unique_id=address, entry_id=device.id, area_id=area_id, floor_id=floor_id
            )
        )
    entity = er.async_get(hass).async_get_or_create("sensor", DOMAIN, "proxy_one", device_id=scanners[0].entry_id)
    await hass.async_add_executor_job(_write_plan, Path(hass.config.path(".storage")), room_a, entity.entity_id)
    coordinator = SimpleNamespace(
        devices={scanner.address: scanner for scanner in scanners},
        scanner_list=[scanner.address for scanner in scanners],
        get_scanners=scanners,
        count_active_devices=lambda: 0,
        count_active_scanners=lambda: len(scanners),
        get_active_scanner_summary=list,
    )
    entry.runtime_data = SimpleNamespace(coordinator=coordinator)
    flow = BermudaOptionsFlowHandler(entry)
    flow.hass = hass
    flow.handler = entry.entry_id
    await flow.async_step_init()
    assert (await flow.async_step_trilat_positions())["description_placeholders"]["override"] == ""
    form = await flow.async_step_layout_source()
    assert form["data_schema"]({}) == {
        CONF_LAYOUT_SOURCE: "manual",
        CONF_NEONPLAN_PLAN: "main",
        CONF_SAVE_AND_CLOSE: False,
    }
    plans = form["data_schema"].schema[CONF_NEONPLAN_PLAN].config["options"]
    assert [option["value"] for option in plans] == ["main", "plan_b"]
    assert plans[1]["label"] == "Plan B"

    form = await flow.async_step_layout_source(NEONPLAN)
    assert form["type"] == FlowResultType.FORM
    assert form["data_schema"]({}) == {**NEONPLAN, CONF_SAVE_AND_CLOSE: False}
    preview = form["description_placeholders"]["preview"]
    assert "1 of 2 rooms matched" in preview
    assert "1 of 2 scanners placed" in preview
    assert "Room C &#91;&lt;A&gt;](#) has no Home Assistant area" in preview
    assert "proxy_two" in preview
    assert "kept from the manual editor" in preview.casefold()
    assert "Room B" in preview
    assert flow.options == options

    # The merge must use the current unpinned rows, not the snapshot taken when the flow opened.
    latest_pin = {**saved_pin, "x": 8}
    hass.config_entries.async_update_entry(
        entry, options={**options, CONF_SCANNER_POSITIONS: {**options[CONF_SCANNER_POSITIONS], SCANNER_TWO: latest_pin}}
    )
    result = await flow.async_step_layout_source({**NEONPLAN, CONF_SAVE_AND_CLOSE: True})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        **NEONPLAN,
        CONF_NEONPLAN_OWNED: {"rooms": [room_a], "scanners": [SCANNER_ONE]},
        CONF_SCANNER_POSITIONS: {SCANNER_ONE: {"x": 2, "y": 3, "unique_id": SCANNER_ONE}, SCANNER_TWO: latest_pin},
        CONF_ROOM_POLYGONS: {room_a: {"floor_id": None, "points": SHAPE}, room_b: saved_shape},
    }
    # The manual editors remain usable. Each warns about the rows owned by the plan.
    for form in (
        await flow.async_step_trilat_positions(),
        await flow.async_step_room_shapes(),
        await flow.async_step_room_shapes({ROOM_AREA: room_a}),
    ):
        assert "NeonPlan 3D overrides" in form["description_placeholders"]["override"]

    # Previewing a plan without those pins or rooms shows what a switch would remove.
    hass.config_entries.async_update_entry(entry, options=dict(result["data"]))
    selection = {**NEONPLAN, CONF_NEONPLAN_PLAN: "main"}
    preview = (await flow.async_step_layout_source(selection))["description_placeholders"]["preview"]
    removed = " ".join(line for line in preview.splitlines() if "No longer in NeonPlan, removed" in line)
    assert "Room A" in removed and "proxy_one" in removed
    assert "Room B" not in removed and "proxy_two" not in removed
    assert room_a in entry.options[CONF_ROOM_POLYGONS]
    assert SCANNER_ONE in entry.options[CONF_SCANNER_POSITIONS]
    result = await flow.async_step_layout_source({**selection, CONF_SAVE_AND_CLOSE: True})
    assert result["data"][CONF_NEONPLAN_OWNED] == {"rooms": [], "scanners": []}
    assert result["data"][CONF_SCANNER_POSITIONS] == {SCANNER_TWO: latest_pin}
    assert result["data"][CONF_ROOM_POLYGONS] == {room_b: saved_shape}


@pytest.mark.parametrize("empty_index", [False, True], ids=["not-installed", "empty-index"])
async def test_no_plans_only_allows_manual(
    hass: HomeAssistant, setup_bermuda_entry: MockConfigEntry, tmp_path, empty_index
):
    hass.config.config_dir = str(tmp_path)
    if empty_index:
        await hass.async_add_executor_job(
            _write_store,
            Path(hass.config.path(".storage")),
            "neonplan3d.plans",
            {"plans": [], "trash": [{"id": "plan_b"}]},
        )
    manager = hass.config_entries.options
    menu = await manager.async_init(setup_bermuda_entry.entry_id)
    assert "layout_source" in menu["menu_options"]
    form = await manager.async_configure(menu["flow_id"], user_input={"next_step_id": "layout_source"})
    assert form["type"] == FlowResultType.FORM
    preview = form["description_placeholders"]["preview"]
    assert "not installed" in preview and "no plans" in preview
    assert "choose another plan" not in preview.casefold()
    assert CONF_NEONPLAN_PLAN not in form["data_schema"].schema
    with pytest.raises(vol.Invalid):
        form["data_schema"]({CONF_LAYOUT_SOURCE: "neonplan"})
    with patch.object(neonplan_sync, "async_read_layout") as read:
        result = await manager.async_configure(
            form["flow_id"], user_input={CONF_LAYOUT_SOURCE: "manual", CONF_SAVE_AND_CLOSE: True}
        )
        assert result["type"] == FlowResultType.CREATE_ENTRY
        read.assert_not_awaited()
    assert setup_bermuda_entry.options == {CONF_LAYOUT_SOURCE: "manual", CONF_NEONPLAN_PLAN: "main"}


async def test_preview_explains_150_corner_room(hass: HomeAssistant, setup_bermuda_entry: MockConfigEntry, tmp_path):
    """An outline that NeonPlan accepts can exceed Bermuda's per-room limit."""
    hass.config.config_dir = str(tmp_path)
    floor_id = fr.async_get(hass).async_create("Floor 1").floor_id
    area = ar.async_get(hass).async_create("Room A", floor_id=floor_id)
    points = [[i / 10, (i % 2) / 10] for i in range(148)] + [[14.7, 3], [0, 3]]
    room = {"area_id": area.id, "name": "Room A", "points": points}
    building = {"floors": [{"name": "Floor 1", "rooms": [room]}]}
    await hass.async_add_executor_job(
        _write_store, Path(hass.config.path(".storage")), "neonplan3d.building", {"building": building, "revision": 1}
    )
    manager = hass.config_entries.options
    menu = await manager.async_init(setup_bermuda_entry.entry_id)
    form = await manager.async_configure(menu["flow_id"], user_input={"next_step_id": "layout_source"})
    form = await manager.async_configure(
        form["flow_id"], user_input={CONF_LAYOUT_SOURCE: "neonplan", CONF_NEONPLAN_PLAN: "main"}
    )
    preview = form["description_placeholders"]["preview"]
    assert "0 of 1 rooms matched" in preview
    assert "Room A has an invalid outline" in preview
    assert "too many corners" in preview and "100 corners" in preview
    assert "room_too_many_points" not in preview


async def test_missing_selection_cannot_replace_layout_and_manual_keeps_it(hass: HomeAssistant, tmp_path: Path):
    """A plan can go away while its preview is open. Never silently save a different one."""
    hass.config.config_dir = str(tmp_path)
    saved = {
        **NEONPLAN,
        CONF_SCANNER_POSITIONS: {SCANNER_TWO: {"x": 3, "y": 4}},
        CONF_ROOM_POLYGONS: {"room_b": {"floor_id": None, "points": SHAPE}},
    }
    entry = MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG, options=saved, title=NAME)
    entry.add_to_hass(hass)
    flow = BermudaOptionsFlowHandler(entry)
    flow.hass = hass
    flow.handler = entry.entry_id
    flow.coordinator = SimpleNamespace(get_scanners=[])
    storage = Path(hass.config.path(".storage"))
    await hass.async_add_executor_job(storage.mkdir)
    await hass.async_add_executor_job((storage / "neonplan3d.building").write_text, "invalid JSON")
    form = await flow.async_step_layout_source({**NEONPLAN, CONF_SAVE_AND_CLOSE: True})
    assert form["type"] == FlowResultType.FORM
    assert "missing" in form["description_placeholders"]["preview"]
    assert flow.options == saved

    form = await flow.async_step_layout_source({**form["data_schema"]({}), CONF_SAVE_AND_CLOSE: True})
    assert form["type"] == FlowResultType.FORM
    assert "cannot read" in form["description_placeholders"]["preview"]
    assert flow.options == saved

    with patch.object(neonplan_sync, "async_read_layout") as read:
        result = await flow.async_step_layout_source({CONF_LAYOUT_SOURCE: "manual", CONF_SAVE_AND_CLOSE: True})
        assert result["data"] == {**saved, CONF_LAYOUT_SOURCE: "manual"}
        read.assert_not_awaited()


async def test_switching_to_manual_keeps_a_sync_that_finished_while_form_open(hass: HomeAssistant, tmp_path: Path):
    hass.config.config_dir = str(tmp_path)
    await hass.async_add_executor_job(_write_plan, Path(hass.config.path(".storage")), "room_a", "sensor.proxy_one")
    entry = MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG, options=NEONPLAN, title=NAME)
    entry.add_to_hass(hass)
    flow = BermudaOptionsFlowHandler(entry)
    flow.hass = hass
    flow.handler = entry.entry_id
    flow.coordinator = SimpleNamespace(get_scanners=[])
    form = await flow.async_step_layout_source()
    assert form["data_schema"]({})[CONF_LAYOUT_SOURCE] == "neonplan"
    synced = {
        **NEONPLAN,
        CONF_SCANNER_POSITIONS: {SCANNER_ONE: {"x": 1, "y": 2, "unique_id": SCANNER_ONE}},
        CONF_ROOM_POLYGONS: {"room_a": {"floor_id": None, "points": SHAPE}},
    }
    owned = {"rooms": ["room_a"], "scanners": [SCANNER_ONE]}
    hass.config_entries.async_update_entry(entry, options={**synced, CONF_NEONPLAN_OWNED: owned})
    result = await flow.async_step_layout_source({CONF_LAYOUT_SOURCE: "manual", CONF_SAVE_AND_CLOSE: True})
    assert result["data"] == {**synced, CONF_LAYOUT_SOURCE: "manual"}


async def test_manual_scanner_editor_keeps_owned_key_after_address_change(hass: HomeAssistant):
    old_address = "aa:00:00:00:00:03"
    owned = {"rooms": [], "scanners": [old_address]}
    pinned = {"x": 1, "y": 2, "unique_id": old_address}
    options = {**NEONPLAN, CONF_NEONPLAN_OWNED: owned, CONF_SCANNER_POSITIONS: {old_address: pinned}}
    entry = MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG, options=options, title=NAME)
    entry.add_to_hass(hass)
    flow = BermudaOptionsFlowHandler(entry)
    flow.hass = hass
    flow.handler = entry.entry_id
    devices = {
        SCANNER_ONE: SimpleNamespace(address=SCANNER_ONE, name="proxy_one", unique_id=old_address),
        SCANNER_TWO: SimpleNamespace(address=SCANNER_TWO, name="proxy_two", unique_id=SCANNER_TWO),
    }
    flow.coordinator = SimpleNamespace(devices=devices, scanner_list=list(devices))
    result = await flow.async_step_trilat_positions(
        {
            CONF_SCANNER_POSITIONS: {"proxy_one": {"x": 1, "y": 2}, "proxy_two": {"x": 3, "y": 4}},
            CONF_SAVE_AND_CLOSE: True,
        }
    )
    assert result["data"][CONF_NEONPLAN_OWNED] == owned
    assert result["data"][CONF_SCANNER_POSITIONS] == {
        old_address: pinned,
        SCANNER_TWO: {"x": 3, "y": 4, "unique_id": SCANNER_TWO},
    }
