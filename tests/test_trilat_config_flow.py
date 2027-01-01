"""The trilat_positions options step: preview, merge-on-save and validation."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bermuda.config_flow import BermudaOptionsFlowHandler
from custom_components.bermuda.const import CONF_MAP_PANEL
from custom_components.bermuda.const import CONF_SAVE_AND_CLOSE
from custom_components.bermuda.const import CONF_SCANNER_POSITIONS
from custom_components.bermuda.const import CONF_TRILAT_ENABLED
from custom_components.bermuda.const import DOMAIN
from custom_components.bermuda.const import NAME

from .const import MOCK_CONFIG

SCANNER_A = "aa:bb:cc:dd:ee:01"
SCANNER_B = "aa:bb:cc:dd:ee:02"
SCANNER_C = "aa:bb:cc:dd:ee:03"
UPSTAIRS = "aa:bb:cc:dd:ee:05"
OFFLINE = "99:88:77:66:55:44"
# An ESPHome proxy that now reports its BLE MAC, with its WiFi MAC as unique_id.
PROXY_BLE = "aa:bb:cc:dd:ee:14"
PROXY_WIFI = "aa:bb:cc:dd:ee:12"


def _scanner(address, name, floor="Ground", area="Lounge", **extra):
    return SimpleNamespace(
        address=address,
        name=name,
        unique_id=extra.pop("unique_id", address),
        area_name=area,
        floor_name=floor,
        floor_id=None if floor is None else floor.lower(),
        **extra,
    )


def _scanners():
    return [
        _scanner(SCANNER_A, "Scanner A"),
        _scanner(SCANNER_B, "Scanner B", area="Kitchen"),
        _scanner(SCANNER_C, "Scanner C", area="Hall"),
        _scanner(UPSTAIRS, "Upstairs", floor="First", area="Bedroom"),
        _scanner(
            PROXY_BLE,
            "Proxy",
            area="Study",
            unique_id=PROXY_WIFI,
            address_ble_mac=PROXY_BLE,
            address_wifi_mac=PROXY_WIFI,
        ),
    ]


async def _flow(hass: HomeAssistant, options: dict, scanners=None) -> BermudaOptionsFlowHandler:
    scanners = _scanners() if scanners is None else scanners
    coordinator = SimpleNamespace(
        devices={scanner.address: scanner for scanner in scanners},
        scanner_list=[scanner.address for scanner in scanners],
        get_scanners=scanners,
        count_active_devices=lambda: 0,
        count_active_scanners=lambda: len(scanners),
        get_active_scanner_summary=list,
    )
    config_entry = MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG, options=options, entry_id="trilat", title=NAME)
    config_entry.add_to_hass(hass)
    config_entry.runtime_data = SimpleNamespace(coordinator=coordinator)
    flow = BermudaOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.handler = config_entry.entry_id
    result = await flow.async_step_init()
    assert "trilat_positions" in result["menu_options"]
    return flow


def _default(result, key=CONF_SCANNER_POSITIONS):
    return next(k.default() for k in result["data_schema"].schema if k.schema == key)


def _submit(positions, save=False, enabled=True):
    return {CONF_TRILAT_ENABLED: enabled, CONF_SCANNER_POSITIONS: positions, CONF_SAVE_AND_CLOSE: save}


def _preview_rows(result) -> dict[str, list[str]]:
    rows = {}
    for line in result["description_placeholders"]["suffix"].splitlines():
        cells = [c.strip() for c in line.strip("|").split("|")]
        if line.startswith("|") and len(cells) == 4 and cells[0] not in {"Scanner", "---"}:
            rows[cells[0]] = cells[1:]
    return rows


async def test_form_shows_saved_positions_and_preview(hass: HomeAssistant):
    flow = await _flow(hass, {CONF_SCANNER_POSITIONS: {SCANNER_A: {"x": 1, "y": 2, "unique_id": SCANNER_A}}})
    result = await flow.async_step_trilat_positions()
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "trilat_positions"
    assert _default(result) == {
        "Proxy": None,
        "Scanner A": {"x": 1.0, "y": 2.0},
        "Scanner B": None,
        "Scanner C": None,
        "Upstairs": None,
    }
    assert _default(result, CONF_TRILAT_ENABLED) is False
    assert _default(result, CONF_MAP_PANEL) is False
    rows = _preview_rows(result)
    assert rows["Scanner A"] == ["Lounge", "Ground", "placed"]
    assert rows["Upstairs"] == ["Bedroom", "First", "unplaced"]


async def test_submit_previews_without_saving(hass: HomeAssistant):
    saved = {SCANNER_A: {"x": 1, "y": 2, "unique_id": SCANNER_A}}
    flow = await _flow(hass, {CONF_SCANNER_POSITIONS: saved})
    result = await flow.async_step_trilat_positions(
        user_input=_submit({"Scanner A": {"x": 1, "y": 2}, "Scanner B": {"x": "4.5", "y": 0}})
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {}
    assert flow.options[CONF_SCANNER_POSITIONS] == saved
    assert CONF_TRILAT_ENABLED not in flow.options
    assert _default(result)["Scanner B"] == {"x": 4.5, "y": 0.0}
    assert _default(result, CONF_TRILAT_ENABLED) is True
    assert _preview_rows(result)["Scanner B"][2] == "placed"


async def test_map_panel_preview_and_save(hass: HomeAssistant):
    """Preview retains the selected checkbox and saves it only on Save and Close."""
    flow = await _flow(hass, {})
    submitted = {**_submit({}), CONF_MAP_PANEL: True}
    preview = await flow.async_step_trilat_positions(user_input=submitted)
    assert _default(preview, CONF_MAP_PANEL) is True
    assert CONF_MAP_PANEL not in flow.options
    saved = await flow.async_step_trilat_positions(user_input={**submitted, CONF_SAVE_AND_CLOSE: True})
    assert saved["type"] == FlowResultType.CREATE_ENTRY
    assert saved["data"][CONF_MAP_PANEL] is True
    assert saved["data"][CONF_TRILAT_ENABLED] is True


async def test_map_panel_saved_setting_can_be_cleared(hass: HomeAssistant):
    flow = await _flow(hass, {CONF_MAP_PANEL: True})
    assert _default(await flow.async_step_trilat_positions(), CONF_MAP_PANEL) is True
    result = await flow.async_step_trilat_positions(user_input={**_submit({}, save=True), CONF_MAP_PANEL: False})
    assert result["data"][CONF_MAP_PANEL] is False


async def test_per_floor_warning_below_three_placed_scanners(hass: HomeAssistant):
    flow = await _flow(hass, {})
    result = await flow.async_step_trilat_positions(
        user_input=_submit({"Scanner A": {"x": 0, "y": 0}, "Scanner B": {"x": 5, "y": 0}, "Upstairs": {"x": 1, "y": 1}})
    )
    suffix = result["description_placeholders"]["suffix"]
    assert "**Ground**: 2 of 4 scanners placed." in suffix
    assert "Trilateration unavailable on floor Ground" in suffix
    assert "Trilateration unavailable on floor First" in suffix

    result = await flow.async_step_trilat_positions(
        user_input=_submit(
            {"Scanner A": {"x": 0, "y": 0}, "Scanner B": {"x": 5, "y": 0}, "Scanner C": {"x": 0, "y": 5}}
        )
    )
    suffix = result["description_placeholders"]["suffix"]
    assert "**Ground**: 3 of 4 scanners placed." in suffix
    assert "unavailable on floor Ground" not in suffix


async def test_save_merges_keeps_offline_scanners_and_stores_unique_id(hass: HomeAssistant):
    offline = {"x": 9, "y": 9, "unique_id": OFFLINE}
    flow = await _flow(
        hass,
        {
            CONF_SCANNER_POSITIONS: {OFFLINE: offline, SCANNER_A: {"x": 1, "y": 1, "unique_id": SCANNER_A}},
            "other_option": 5,
        },
    )
    result = await flow.async_step_trilat_positions(
        user_input=_submit({"Scanner A": {"x": 2, "y": 3}, "Proxy": {"x": -1.5, "y": 4}, "Scanner B": None}, save=True)
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_TRILAT_ENABLED] is True
    assert result["data"]["other_option"] == 5
    assert result["data"][CONF_SCANNER_POSITIONS] == {
        OFFLINE: offline,
        SCANNER_A: {"x": 2.0, "y": 3.0, "unique_id": SCANNER_A},
        PROXY_BLE: {"x": -1.5, "y": 4.0, "unique_id": PROXY_WIFI},
    }


async def test_null_deletes_a_position(hass: HomeAssistant):
    flow = await _flow(hass, {CONF_SCANNER_POSITIONS: {SCANNER_A: {"x": 1, "y": 1}, SCANNER_B: {"x": 2, "y": 2}}})
    result = await flow.async_step_trilat_positions(user_input=_submit({"Scanner A": None, "Scanner B": ""}, save=True))
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_SCANNER_POSITIONS] == {}


async def test_deleted_and_renamed_rows_keep_saved_positions(hass: HomeAssistant):
    saved = {SCANNER_A: {"x": 1, "y": 1, "unique_id": SCANNER_A}, SCANNER_B: {"x": 2, "y": 2, "unique_id": SCANNER_B}}
    flow = await _flow(hass, {CONF_SCANNER_POSITIONS: saved})
    result = await flow.async_step_trilat_positions(
        user_input=_submit({"Renamed Scanner A": {"x": 7, "y": 7}, "Scanner B": {"x": 3, "y": 3}}, save=True)
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_SCANNER_POSITIONS] == {
        SCANNER_A: {"x": 1, "y": 1, "unique_id": SCANNER_A},
        SCANNER_B: {"x": 3.0, "y": 3.0, "unique_id": SCANNER_B},
    }


async def test_save_without_positions_field_keeps_everything(hass: HomeAssistant):
    saved = {SCANNER_A: {"x": 1, "y": 1, "unique_id": SCANNER_A}, OFFLINE: {"x": 2, "y": 2}}
    flow = await _flow(hass, {CONF_SCANNER_POSITIONS: saved, CONF_MAP_PANEL: True})
    result = await flow.async_step_trilat_positions(user_input={CONF_TRILAT_ENABLED: True, CONF_SAVE_AND_CLOSE: True})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_MAP_PANEL] is True
    assert result["data"][CONF_SCANNER_POSITIONS] == {
        SCANNER_A: {"x": 1.0, "y": 1.0, "unique_id": SCANNER_A},
        OFFLINE: {"x": 2, "y": 2},
    }


@pytest.mark.parametrize(
    "bad",
    [
        "abc",
        5,
        [1, 2],
        {"x": 1},
        {"x": "abc", "y": 1},
        {"x": float("nan"), "y": 1},
        {"x": float("inf"), "y": 1},
        {"x": True, "y": 1},
        {"x": 10**400, "y": 1},  # too large for a float: used to raise OverflowError
    ],
)
@pytest.mark.parametrize("save", [True, False])
async def test_invalid_position_is_a_form_error(hass: HomeAssistant, bad, save):
    saved = {SCANNER_A: {"x": 1, "y": 1}}
    flow = await _flow(hass, {CONF_SCANNER_POSITIONS: saved})
    result = await flow.async_step_trilat_positions(
        user_input=_submit({"Scanner A": {"x": 0, "y": 0}, "Scanner B": bad}, save=save)
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {CONF_SCANNER_POSITIONS: "invalid_scanner_position"}
    assert "**Scanner B**" in result["description_placeholders"]["suffix"]
    assert flow.options[CONF_SCANNER_POSITIONS] == saved
    # What the user typed is shown again, so it can be corrected.
    assert _default(result)["Scanner B"] == bad


async def test_non_mapping_submission_is_a_form_error(hass: HomeAssistant):
    flow = await _flow(hass, {})
    result = await flow.async_step_trilat_positions(user_input=_submit(["not", "a", "dict"], save=True))
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {CONF_SCANNER_POSITIONS: "invalid_scanner_position"}
    assert CONF_SCANNER_POSITIONS not in flow.options


async def test_position_follows_scanner_after_address_change(hass: HomeAssistant):
    """A position saved under the proxy's old (WiFi MAC) address is shown, and saving re-keys it."""
    flow = await _flow(hass, {CONF_SCANNER_POSITIONS: {PROXY_WIFI: {"x": 6, "y": 7}, OFFLINE: {"x": 0, "y": 0}}})
    result = await flow.async_step_trilat_positions()
    assert _default(result)["Proxy"] == {"x": 6.0, "y": 7.0}

    result = await flow.async_step_trilat_positions(user_input=_submit(_default(result), save=True))
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_SCANNER_POSITIONS] == {
        PROXY_BLE: {"x": 6.0, "y": 7.0, "unique_id": PROXY_WIFI},
        OFFLINE: {"x": 0, "y": 0},
    }


async def test_duplicate_scanner_names_get_distinct_rows(hass: HomeAssistant):
    scanners = [_scanner(SCANNER_A, "Proxy"), _scanner(SCANNER_B, "Proxy")]
    flow = await _flow(hass, {}, scanners)
    result = await flow.async_step_trilat_positions()
    assert list(_default(result)) == [f"Proxy [{SCANNER_A}]", f"Proxy [{SCANNER_B}]"]
    result = await flow.async_step_trilat_positions(
        user_input=_submit({f"Proxy [{SCANNER_B}]": {"x": 1, "y": 1}}, save=True)
    )
    assert list(result["data"][CONF_SCANNER_POSITIONS]) == [SCANNER_B]


async def test_trilat_positions_through_the_options_flow(hass: HomeAssistant, setup_bermuda_entry: MockConfigEntry):
    """The menu entry and the step work through Home Assistant's options flow manager."""
    result = await hass.config_entries.options.async_init(setup_bermuda_entry.entry_id)
    assert "trilat_positions" in result["menu_options"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "trilat_positions"}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "trilat_positions"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input=_submit({}, save=True, enabled=True)
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert setup_bermuda_entry.options[CONF_TRILAT_ENABLED] is True
    assert setup_bermuda_entry.options[CONF_MAP_PANEL] is False
    assert setup_bermuda_entry.options[CONF_SCANNER_POSITIONS] == {}
