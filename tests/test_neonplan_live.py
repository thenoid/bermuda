"""Live NeonPlan reads, ownership of options, lifecycle and privacy."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.json import json_dumps
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bermuda import history_wiring, neonplan_sync, positioning
from custom_components.bermuda.const import (
    CONF_LAYOUT_SOURCE,
    CONF_NEONPLAN_OWNED,
    CONF_NEONPLAN_PLAN,
    CONF_ROOM_POLYGONS,
    CONF_SAVE_AND_CLOSE,
    CONF_SCANNER_POSITIONS,
    CONF_TRILAT_ENABLED,
    DOMAIN,
    SIGNAL_DEVICE_NEW,
)
from custom_components.bermuda.diagnostics import async_get_config_entry_diagnostics

from .const import MOCK_CONFIG

SCANNER = "aa:00:00:00:00:01"
TRACKED = "aa:00:00:00:00:02"
OPTIONS = {CONF_LAYOUT_SOURCE: "neonplan", CONF_TRILAT_ENABLED: True}
STORE = "neonplan3d.building"
TICK = datetime(2027, 1, 1, tzinfo=UTC)


@pytest.fixture
def storage(hass: HomeAssistant, tmp_path: Path) -> Path:
    hass.config.config_dir = str(tmp_path)
    floor = fr.async_get(hass).async_create("Floor 1")
    ar.async_get(hass).async_create("Area A", floor_id=floor.floor_id)
    return Path(hass.config.path(".storage"))


def _write(storage: Path, revision=1, x=13.245, width=19.456, plan_id="main"):
    floor = {
        "name": "Floor 1",
        "rooms": [
            {"name": "Room A", "area_id": "area_a", "points": [[0, 0], [width, 0], [width, 5]]},
            {"name": "Room B", "area_id": None},
        ],
        "placements": [{"entity_id": "sensor.proxy_one", "x": x, "z": -8.765}],
    }
    _write_floor(storage, revision, floor, plan_id)


def _write_floor(storage: Path, revision, floor, plan_id="main"):
    """A deterministic change of stamp, independent of filesystem time resolution."""
    storage.mkdir(exist_ok=True)
    key = STORE
    if plan_id != "main":
        key += f".{plan_id}"
        index = {"plans": [{"id": "main", "name": None}, {"id": plan_id, "name": "Plan B"}]}
        (storage / "neonplan3d.plans").write_text(json.dumps({"data": index}))
    store = {
        "key": key,
        "version": 1,
        "minor_version": 2,
        "data": {"revision": revision, "building": {"floors": [floor]}},
    }
    path = storage / key
    path.write_text(json.dumps(store), encoding="utf-8")
    os.utime(path, (revision, revision))


async def _setup(hass, options):
    entry = MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG, options=options, entry_id="test")
    entry.add_to_hass(hass)
    await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.LOADED
    return entry


def _add_scanner(hass, entry):
    coordinator = entry.runtime_data.coordinator
    device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, "proxy_one")})
    entity = er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, "proxy_one", device_id=device.id, suggested_object_id="proxy_one"
    )
    assert entity.entity_id == "sensor.proxy_one"
    scanner = coordinator._get_or_create_device(SCANNER)
    scanner._is_scanner = True
    scanner._is_remote_scanner = True
    scanner.floor_id = "floor_1"
    scanner.name = "proxy_one"
    scanner.unique_id = SCANNER
    scanner.entry_id = device.id
    coordinator._scanner_list.add(SCANNER)
    coordinator._scanners.add(scanner)
    coordinator._refresh_trilat_anchors()  # as on a real scanner roster rebuild


async def _service(hass, user=None):
    return await hass.services.async_call(
        DOMAIN,
        "sync_layout",
        {},
        blocking=True,
        return_response=True,
        context=Context(user_id=user.id) if user else None,
    )


async def test_manual_default_has_no_timer_reads_or_sync(hass, storage, hass_admin_user, hass_read_only_user, caplog):
    caplog.set_level(logging.INFO)
    with (
        patch.object(neonplan_sync, "async_track_time_interval") as timer,
        patch.object(neonplan_sync, "async_read_layout") as read,
        patch.object(neonplan_sync, "async_list_plans") as plans,
        patch.object(neonplan_sync, "async_plan_mtime") as stat,
    ):
        entry = await _setup(hass, {})
        options = entry.runtime_data.coordinator.options
        assert options[CONF_LAYOUT_SOURCE] == "manual"
        assert options[CONF_NEONPLAN_PLAN] == "main"
        assert options[CONF_NEONPLAN_OWNED] == {}
        with pytest.raises(Unauthorized):
            await _service(hass, hass_read_only_user)
        response = await _service(hass, hass_admin_user)
        assert response["state"] == "manual"
        assert "layout source is manual" in response["problems"][0]
        assert not entry.options
        timer.assert_not_called()
        read.assert_not_awaited()
        plans.assert_not_awaited()
        stat.assert_not_awaited()
        assert "NeonPlan" not in caplog.text


async def test_options_save_reloads_then_automatic_sync_runs_in_place(hass, storage):
    """Use HA's actual options flow and update listener all the way through the reload."""
    await hass.async_add_executor_job(_write, storage)
    entry = await _setup(hass, {})
    original = entry.runtime_data.coordinator
    manager = hass.config_entries.options
    menu = await manager.async_init(entry.entry_id)
    form = await manager.async_configure(menu["flow_id"], user_input={"next_step_id": "layout_source"})
    selection = {CONF_LAYOUT_SOURCE: "neonplan", CONF_NEONPLAN_PLAN: "main"}
    preview = await manager.async_configure(form["flow_id"], user_input=selection)
    assert "1 of 2 rooms matched" in preview["description_placeholders"]["preview"]
    assert not entry.options
    result = await manager.async_configure(preview["flow_id"], user_input={**selection, CONF_SAVE_AND_CLOSE: True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = entry.runtime_data.coordinator
    assert coordinator is not original
    assert entry.options[CONF_NEONPLAN_OWNED] == {"rooms": ["area_a"], "scanners": []}
    assert coordinator._rooms["floor_1"][0].max_x == 19.456
    assert not coordinator.options[CONF_TRILAT_ENABLED]

    await hass.async_add_executor_job(_write, storage, 2, 3.5, 10.125)
    await entry.runtime_data.layout_sync.async_sync(TICK)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.coordinator is coordinator
    assert coordinator._rooms["floor_1"][0].max_x == 10.125
    assert entry.options[CONF_ROOM_POLYGONS]["area_a"]["points"][1] == [10.125, 0]


async def test_background_read_change_detection_and_unload(hass, storage, caplog):
    """Only a changed layout persists, without replacing the coordinator or unrelated options."""
    await hass.async_add_executor_job(_write, storage, 1, 13.245, 19.456, "plan_b")
    options = {**OPTIONS, CONF_NEONPLAN_PLAN: "plan_b", "other": 23}
    caplog.set_level(logging.INFO)
    with (
        patch.object(neonplan_sync, "async_track_time_interval") as timer,
        patch.object(hass.config_entries, "async_schedule_reload") as reload_entry,
    ):
        entry = await _setup(hass, options)
        coordinator = entry.runtime_data.coordinator
        assert coordinator.options[CONF_LAYOUT_SOURCE] == "neonplan"
        assert coordinator.options[CONF_NEONPLAN_PLAN] == "plan_b"
        assert coordinator._rooms["floor_1"][0].max_x == 19.456
        timer.assert_called_once()
        _, poll, interval = timer.call_args.args
        assert interval == timedelta(minutes=1)
        _add_scanner(hass, entry)
        with patch.object(neonplan_sync, "async_read_layout") as read:
            scanner = coordinator.devices[SCANNER]
            device_id, scanner.entry_id = scanner.entry_id, None
            await poll(TICK)  # The address appeared before the scanner's device id.
            assert not coordinator._trilat_anchors
            scanner.entry_id = device_id
            await poll(TICK)  # Resolve the pin from the cached plan.
            assert coordinator._trilat_anchors[SCANNER].x == 13.245
            await poll(TICK)  # no change
            read.assert_not_awaited()
        device = coordinator._get_or_create_device(TRACKED)
        device.position_area_id = "area_a"
        coordinator._room_state[TRACKED] = positioning.RoomState()
        with patch.object(
            hass.config_entries, "async_update_entry", wraps=hass.config_entries.async_update_entry
        ) as save:
            await hass.async_add_executor_job(_write, storage, 2, 13.245, 19.456, "plan_b")
            await poll(TICK)  # revision and mtime only
            save.assert_not_called()
            await hass.async_add_executor_job(_write, storage, 3, 15.321, 19.456, "plan_b")
            await poll(TICK)
            assert coordinator._trilat_anchors[SCANNER].x == 15.321
            assert TRACKED in coordinator._room_state
            save.assert_called_once()
            await hass.async_add_executor_job(_write, storage, 4, 15.321, 22.456, "plan_b")
            await poll(TICK)
            await hass.async_block_till_done()
            assert save.call_count == 2
            assert not coordinator._room_state and device.position_area_id is None
            assert coordinator._rooms["floor_1"][0].max_x == 22.456
            assert entry.options == {
                **options,
                CONF_NEONPLAN_OWNED: {"rooms": ["area_a"], "scanners": [SCANNER]},
                CONF_ROOM_POLYGONS: coordinator.options[CONF_ROOM_POLYGONS],
                CONF_SCANNER_POSITIONS: {SCANNER: {"x": 15.321, "y": -8.765, "unique_id": SCANNER}},
            }
        reload_entry.assert_not_called()
        assert caplog.text.count("NeonPlan layout applied") == 4
        assert "15.321" not in caplog.text and "Room A" not in caplog.text
        # A user edit of just one layout option still gets a reload.
        hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_ROOM_POLYGONS: {}})
        await hass.async_block_till_done()
        reload_entry.assert_called_once_with(entry.entry_id)
        assert await hass.config_entries.async_unload(entry.entry_id)
        timer.return_value.assert_called_once()
        assert not hass.services.has_service(DOMAIN, "sync_layout")


async def test_poll_follows_area_floor_without_rewriting_the_layout(hass, storage, caplog):
    """A registry move changes the live rooms, even though the saved shape stays the same."""
    await hass.async_add_executor_job(_write, storage)
    entry = await _setup(hass, OPTIONS)
    coordinator = entry.runtime_data.coordinator
    poll = entry.runtime_data.layout_sync.async_sync
    assert entry.options[CONF_ROOM_POLYGONS]["area_a"]["floor_id"] is None
    assert coordinator._rooms["floor_1"][0].area_id == "area_a"
    device = coordinator._get_or_create_device(TRACKED)
    device.position_area_id = "area_a"
    coordinator._room_state[TRACKED] = positioning.RoomState()

    floor = fr.async_get(hass).async_create("Floor 2")
    ar.async_get(hass).async_update("area_a", floor_id=floor.floor_id)
    await hass.async_block_till_done()
    caplog.clear()
    caplog.set_level(logging.INFO)
    with (
        patch.object(neonplan_sync, "async_read_layout") as read,
        patch.object(coordinator, "apply_layout", wraps=coordinator.apply_layout) as apply,
        patch.object(hass.config_entries, "async_update_entry", wraps=hass.config_entries.async_update_entry) as save,
        patch.object(positioning, "build_rooms", wraps=positioning.build_rooms) as build,
    ):
        assert (await poll(TICK)).rooms_matched == 1
        assert "floor_1" not in coordinator._rooms
        assert coordinator._rooms[floor.floor_id][0].area_id == "area_a"
        assert not coordinator._room_state and device.position_area_id is None
        for _ in range(3):
            await poll(TICK)
        build.assert_called_once()
        read.assert_not_awaited()
        apply.assert_not_called()
        save.assert_not_called()
    assert "NeonPlan" not in caplog.text


async def test_poll_remaps_a_missing_area_as_its_registry_entry_is_fixed(hass, storage):
    """A new area and then a floor assignment update the summary without another plan save."""
    room = {"name": "Room B", "area_id": "area_b", "points": [[0, 0], [3, 0], [3, 3]]}
    await hass.async_add_executor_job(_write_floor, storage, 1, {"name": "Floor 1", "rooms": [room]})
    entry = await _setup(hass, OPTIONS)
    coordinator = entry.runtime_data.coordinator
    poll = entry.runtime_data.layout_sync.async_sync
    assert not coordinator._rooms
    with (
        patch.object(neonplan_sync, "async_read_layout") as read,
        patch.object(coordinator, "apply_layout", wraps=coordinator.apply_layout) as apply,
        patch.object(hass.config_entries, "async_update_entry", wraps=hass.config_entries.async_update_entry) as save,
    ):
        assert [problem.code for problem in (await poll(TICK)).problems] == ["unknown_area"]
        areas = ar.async_get(hass)
        area = areas.async_create("Area B")
        assert [problem.code for problem in (await poll(TICK)).problems] == ["area_no_floor"]
        apply.assert_not_called()
        save.assert_not_called()
        areas.async_update(area.id, floor_id="floor_1")
        summary = await poll(TICK)
        await hass.async_block_till_done()
        assert summary.rooms_matched == 1 and not summary.problems
        assert coordinator._rooms["floor_1"][0].area_id == area.id
        assert entry.options[CONF_ROOM_POLYGONS][area.id] == {"floor_id": None, "points": room["points"]}
        assert entry.runtime_data.coordinator is coordinator
        read.assert_not_awaited()
        apply.assert_called_once()
        save.assert_called_once()


async def test_poll_claims_matching_rows_then_removes_and_relinks_rooms(hass, storage):
    """The first sync changes only ownership. Subsequent edits remove only owned shapes."""
    for name in ("Area B", "Area C", "Area D"):
        ar.async_get(hass).async_create(name, floor_id="floor_1")
    room_a = {"name": "Room A", "area_id": "area_a", "points": [[0, 0], [3, 0], [3, 3]]}
    room_b = {"name": "Room B", "area_id": "area_b", "points": [[4, 0], [7, 0], [7, 3]]}
    manual_shape = {"floor_id": None, "points": [[8, 0], [11, 0], [11, 3]]}
    shapes = {
        "area_a": {"floor_id": None, "points": room_a["points"]},
        "area_b": {"floor_id": None, "points": room_b["points"]},
        "area_d": manual_shape,
    }
    positions = {SCANNER: {"x": 1, "y": 2, "unique_id": SCANNER}}
    options = {**OPTIONS, CONF_SCANNER_POSITIONS: positions, CONF_ROOM_POLYGONS: shapes}
    entry = await _setup(hass, options)
    coordinator = entry.runtime_data.coordinator
    poll = entry.runtime_data.layout_sync.async_sync
    _add_scanner(hass, entry)
    floor = {"name": "Floor 1", "rooms": [room_b, room_a]}
    with patch.object(hass.config_entries, "async_schedule_reload") as reload_entry:
        await hass.async_add_executor_job(_write_floor, storage, 1, floor)
        summary = await poll(TICK)
        await hass.async_block_till_done()
        assert summary.owned == {"rooms": ["area_a", "area_b"], "scanners": []}
        assert entry.options == {**options, CONF_NEONPLAN_OWNED: summary.owned}
        assert coordinator.options[CONF_NEONPLAN_OWNED] == summary.owned

        # Room A disappears and Room B now links to a different HA area.
        floor["rooms"] = [{**room_b, "area_id": "area_c"}]
        await hass.async_add_executor_job(_write_floor, storage, 2, floor)
        summary = await poll(TICK)
        await hass.async_block_till_done()
        assert summary.owned == {"rooms": ["area_c"], "scanners": []}
        assert entry.options == {
            **options,
            CONF_NEONPLAN_OWNED: summary.owned,
            CONF_ROOM_POLYGONS: {"area_c": shapes["area_b"], "area_d": manual_shape},
        }
        assert [room.area_id for room in coordinator._rooms["floor_1"]] == ["area_c", "area_d"]
        assert coordinator._trilat_anchors[SCANNER].x == 1
        reload_entry.assert_not_called()


@pytest.mark.parametrize("offline", [False, True])
async def test_unpin_after_restoring_saved_ownership(hass, storage, offline):
    """An offline proxy retains ownership until Bermuda can resolve the missing pin."""
    ar.async_get(hass).async_create("Area B", floor_id="floor_1")
    manual = {
        CONF_ROOM_POLYGONS: {"area_b": {"floor_id": None, "points": [[25, 0], [28, 0], [28, 3]]}},
        CONF_SCANNER_POSITIONS: {"aa:00:00:00:00:03": {"x": 12, "y": 4}},
    }
    await hass.async_add_executor_job(_write, storage)
    original = await _setup(hass, {**OPTIONS, **manual})
    _add_scanner(hass, original)
    await original.runtime_data.layout_sync.async_sync(TICK)
    await hass.async_block_till_done()
    saved = json.loads(json_dumps(dict(original.options)))
    assert saved[CONF_NEONPLAN_OWNED] == {"rooms": ["area_a"], "scanners": [SCANNER]}
    assert await hass.config_entries.async_unload(original.entry_id)

    # Recreate from just the persisted options. No scanner has been discovered yet.
    entry = MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG, options=saved, entry_id="restored")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = entry.runtime_data.coordinator
    assert coordinator.options[CONF_NEONPLAN_OWNED] == saved[CONF_NEONPLAN_OWNED]
    assert entry.options == saved
    poll = entry.runtime_data.layout_sync.async_sync
    if not offline:
        _add_scanner(hass, entry)
        await poll(TICK)
        assert SCANNER in coordinator._trilat_anchors

    await hass.async_add_executor_job(_write_floor, storage, 2, {"name": "Floor 1", "rooms": [], "placements": []})
    await poll(TICK)
    if offline:
        assert entry.options[CONF_NEONPLAN_OWNED] == {"rooms": [], "scanners": [SCANNER]}
        assert entry.options[CONF_SCANNER_POSITIONS] == saved[CONF_SCANNER_POSITIONS]
        assert entry.options[CONF_ROOM_POLYGONS] == manual[CONF_ROOM_POLYGONS]
        _add_scanner(hass, entry)
        await poll(TICK)  # The same plan, now with the scanner back online.
    await hass.async_block_till_done()
    assert entry.runtime_data.coordinator is coordinator
    assert entry.options == {**OPTIONS, **manual, CONF_NEONPLAN_OWNED: {"rooms": [], "scanners": []}}
    assert coordinator.options[CONF_SCANNER_POSITIONS] == manual[CONF_SCANNER_POSITIONS]
    assert SCANNER not in coordinator._trilat_anchors


async def test_service_syncs_without_requesting_a_response(hass, storage):
    """A script can run the action without a response variable."""
    await hass.async_add_executor_job(_write, storage)
    entry = await _setup(hass, OPTIONS)
    coordinator = entry.runtime_data.coordinator
    _add_scanner(hass, entry)
    await hass.async_add_executor_job(_write, storage, 2, 6.25, 11)
    await hass.services.async_call(DOMAIN, "sync_layout", {}, blocking=True)
    await hass.async_block_till_done()
    assert entry.runtime_data.coordinator is coordinator
    assert coordinator._trilat_anchors[SCANNER].x == 6.25
    assert coordinator._rooms["floor_1"][0].max_x == 11
    assert entry.options[CONF_SCANNER_POSITIONS][SCANNER]["x"] == 6.25
    assert entry.options[CONF_ROOM_POLYGONS]["area_a"]["points"][1] == [11, 0]


async def test_service_forces_read_and_response_and_diagnostics_are_private(hass, storage, hass_admin_user):
    await hass.async_add_executor_job(_write, storage)
    entry = await _setup(hass, OPTIONS)
    _add_scanner(hass, entry)
    # Same mtime, updated contents. The action always reads the file.
    await hass.async_add_executor_job(_write, storage, 1, 12.345)
    response = await _service(hass, hass_admin_user)
    await hass.async_block_till_done()
    assert response == {
        "state": "ok",
        "plan_id": "main",
        "rooms_total": 2,
        "rooms_matched": 1,
        "scanners_total": 1,
        "scanners_placed": 1,
        "problems": ["Room B has no Home Assistant area."],
    }
    assert entry.options[CONF_SCANNER_POSITIONS][SCANNER]["x"] == 12.345
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["trilateration"]["placed_scanners"] == 1
    assert diagnostics["trilateration"]["room_shapes_per_floor"] == {"floor_1": 1}
    redacted = await hass.services.async_call(
        DOMAIN, "dump_devices", {"redact": True}, blocking=True, return_response=True
    )
    for dump in (diagnostics["devices"], redacted):
        assert dump
        for device in dump.values():
            assert device["options"][CONF_NEONPLAN_OWNED] == history_wiring.MASKED
    assert entry.runtime_data.coordinator.options[CONF_NEONPLAN_OWNED] == {"rooms": ["area_a"], "scanners": [SCANNER]}
    text = json_dumps([diagnostics, redacted])
    for private in ("12.345", "-8.765", "19.456", "Room A", "Room B", "sensor.proxy_one"):
        assert private not in text


async def test_missing_then_corrupt_then_restored_preserves_layout(hass, storage, caplog):
    saved = {SCANNER: {"x": 8, "y": 4}}
    owned = {"rooms": [], "scanners": [SCANNER]}
    options = {**OPTIONS, CONF_SCANNER_POSITIONS: saved, CONF_NEONPLAN_OWNED: owned}
    entry = await _setup(hass, options)
    assert entry.runtime_data.coordinator.options[CONF_NEONPLAN_OWNED] == owned
    sync = entry.runtime_data.layout_sync
    assert (await sync.async_sync(TICK)).state == "not_installed"
    assert (await _service(hass))["state"] == "not_installed"
    assert caplog.text.count("not installed") == 1
    await hass.async_add_executor_job(storage.mkdir, 0o755, True, True)
    await hass.async_add_executor_job((storage / STORE).write_text, "{bad")
    assert (await sync.async_sync(TICK)).state == "unreadable"
    assert (await sync.async_sync(TICK)).state == "unreadable"
    assert caplog.text.count("cannot read") == 1
    assert entry.options == options
    # The first usable room arrives after both the platform and a device.
    coordinator = entry.runtime_data.coordinator
    device = coordinator._get_or_create_device(TRACKED)
    device.create_sensor = True
    async_dispatcher_send(hass, SIGNAL_DEVICE_NEW, TRACKED)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    assert not registry.async_get_entity_id("sensor", DOMAIN, f"{TRACKED}_position_area")
    await hass.async_add_executor_job(_write, storage)
    assert (await sync.async_sync(TICK)).state == "ok"
    await hass.async_block_till_done()
    assert entry.options[CONF_SCANNER_POSITIONS] == saved
    assert entry.runtime_data.coordinator is coordinator
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{TRACKED}_position_area")


async def test_user_save_while_reading_wins(hass, storage):
    """A sync in flight cannot restore the plan a user just turned off."""
    entry = await _setup(hass, OPTIONS)
    started = asyncio.Event()
    resume = asyncio.Event()

    async def slow_read(*args):
        started.set()
        await resume.wait()
        return neonplan_sync.LayoutSummary("ok", "main", positions={SCANNER: {"x": 2, "y": 4}})

    with patch.object(neonplan_sync, "async_read_layout", slow_read):
        task = hass.async_create_task(_service(hass))
        await started.wait()
        hass.config_entries.async_update_entry(entry, options={CONF_LAYOUT_SOURCE: "manual"})
        resume.set()
        assert (await task)["state"] == "manual"
        await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.options == {CONF_LAYOUT_SOURCE: "manual"}
    assert entry.runtime_data.coordinator.options[CONF_LAYOUT_SOURCE] == "manual"
