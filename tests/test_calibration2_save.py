"""Saving per-scanner RSSI offsets in the calibration2_scanners options step."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bermuda.config_flow import BermudaOptionsFlowHandler
from custom_components.bermuda.const import CONF_DEVICES
from custom_components.bermuda.const import CONF_RSSI_OFFSETS
from custom_components.bermuda.const import CONF_SAVE_AND_CLOSE
from custom_components.bermuda.const import CONF_SCANNER_IDENTITIES
from custom_components.bermuda.const import CONF_SCANNER_INFO
from custom_components.bermuda.const import DOMAIN
from custom_components.bermuda.const import NAME

from .const import MOCK_CONFIG

SCANNER_A = "aa:bb:cc:dd:ee:01"
SCANNER_B = "aa:bb:cc:dd:ee:02"
OFFLINE = "99:88:77:66:55:44"
# An ESPHome proxy that now reports its BLE MAC, with its WiFi MAC as unique_id.
PROXY_BLE = "aa:bb:cc:dd:ee:14"
PROXY_WIFI = "aa:bb:cc:dd:ee:12"


def _scanners():
    return [
        SimpleNamespace(address=SCANNER_A, name="Scanner A", unique_id=SCANNER_A, hist_rssi=[-60]),
        SimpleNamespace(address=SCANNER_B, name="Scanner B", unique_id=SCANNER_B, hist_rssi=[-70]),
        SimpleNamespace(
            address=PROXY_BLE,
            name="Proxy",
            unique_id=PROXY_WIFI,
            address_ble_mac=PROXY_BLE,
            address_wifi_mac=PROXY_WIFI,
            hist_rssi=[-65],
        ),
    ]


async def _flow(hass: HomeAssistant, options: dict) -> BermudaOptionsFlowHandler:
    scanners = _scanners()
    coordinator = SimpleNamespace(
        devices={scanner.address: scanner for scanner in scanners},
        scanner_list=[scanner.address for scanner in scanners],
        get_scanners=scanners,
        count_active_devices=lambda: 0,
        count_active_scanners=lambda: len(scanners),
        get_active_scanner_summary=list,
    )
    config_entry = MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG, options=options, entry_id="cal2", title=NAME)
    config_entry.add_to_hass(hass)
    config_entry.runtime_data = SimpleNamespace(coordinator=coordinator)
    flow = BermudaOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.handler = config_entry.entry_id
    await flow.async_step_init()
    return flow


def _defaults(result) -> dict:
    return next(key.default() for key in result["data_schema"].schema if key.schema == CONF_SCANNER_INFO)


def _submit(scanner_info, save=True):
    return {CONF_DEVICES: "device-id", CONF_SCANNER_INFO: scanner_info, CONF_SAVE_AND_CLOSE: save}


async def test_save_merges_and_keeps_offline_scanners(hass: HomeAssistant):
    flow = await _flow(
        hass, {CONF_RSSI_OFFSETS: {OFFLINE: 9, SCANNER_A: -20}, CONF_SCANNER_IDENTITIES: {OFFLINE: OFFLINE}}
    )
    result = await flow.async_step_calibration2_scanners(
        user_input=_submit({"Scanner A": 3, "Scanner B": 0, "Proxy": 2.5})
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_RSSI_OFFSETS] == {OFFLINE: 9, SCANNER_A: 3, SCANNER_B: 0, PROXY_BLE: 2.5}
    assert result["data"][CONF_SCANNER_IDENTITIES] == {
        OFFLINE: OFFLINE,
        SCANNER_A: SCANNER_A,
        SCANNER_B: SCANNER_B,
        PROXY_BLE: PROXY_WIFI,
    }


async def test_save_tolerates_missing_and_renamed_rows(hass: HomeAssistant):
    """A deleted or renamed row is not a KeyError: it keeps the saved value."""
    flow = await _flow(hass, {CONF_RSSI_OFFSETS: {SCANNER_A: -20, SCANNER_B: 4}})
    result = await flow.async_step_calibration2_scanners(
        user_input=_submit({"Scanner B": 6, "Renamed Scanner A": 1, "Proxy": 200})
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    # Proxy is clipped to the sensible range, see #497.
    assert result["data"][CONF_RSSI_OFFSETS] == {SCANNER_A: -20, SCANNER_B: 6, PROXY_BLE: 127}


async def test_save_without_scanner_info_keeps_everything(hass: HomeAssistant):
    flow = await _flow(hass, {CONF_RSSI_OFFSETS: {SCANNER_A: -20}})
    result = await flow.async_step_calibration2_scanners(user_input={CONF_SAVE_AND_CLOSE: True})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_RSSI_OFFSETS] == {SCANNER_A: -20}


# 10**400 is a finite int that float() cannot convert (OverflowError, not ValueError).
@pytest.mark.parametrize(
    "bad",
    [
        "abc",
        None,
        [1],
        True,
        float("nan"),
        float("inf"),
        pytest.param(10**400, id="huge-int"),
        pytest.param(-(10**400), id="huge-negative-int"),
    ],
)
@pytest.mark.parametrize("save", [True, False])
async def test_invalid_offset_is_a_form_error(hass: HomeAssistant, bad, save):
    options = {CONF_RSSI_OFFSETS: {SCANNER_A: -20}}
    flow = await _flow(hass, options)
    result = await flow.async_step_calibration2_scanners(user_input=_submit({"Scanner A": bad, "Scanner B": 1}, save))
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {CONF_SCANNER_INFO: "invalid_rssi_offset"}
    assert flow.options[CONF_RSSI_OFFSETS] == {SCANNER_A: -20}


async def test_non_mapping_scanner_info_is_a_form_error(hass: HomeAssistant):
    flow = await _flow(hass, {})
    result = await flow.async_step_calibration2_scanners(user_input=_submit(["not", "a", "dict"]))
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {CONF_SCANNER_INFO: "invalid_rssi_offset"}


async def test_numeric_strings_are_accepted(hass: HomeAssistant):
    flow = await _flow(hass, {})
    result = await flow.async_step_calibration2_scanners(user_input=_submit({"Scanner A": "-4", "Scanner B": "1.5"}))
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_RSSI_OFFSETS] == {SCANNER_A: -4, SCANNER_B: 1.5}


async def test_offset_follows_scanner_after_address_change(hass: HomeAssistant):
    """The form shows an offset saved under the proxy's old address, and saving re-keys it."""
    old_address = PROXY_WIFI  # pre-ESPHome-2025.3 key, saved before identities were stored
    flow = await _flow(hass, {CONF_RSSI_OFFSETS: {old_address: 7, OFFLINE: 9}})

    result = await flow.async_step_calibration2_scanners()
    assert _defaults(result) == {"Proxy": 7, "Scanner A": 0, "Scanner B": 0}

    result = await flow.async_step_calibration2_scanners(user_input=_submit(_defaults(result)))
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_RSSI_OFFSETS] == {PROXY_BLE: 7, SCANNER_A: 0, SCANNER_B: 0, OFFLINE: 9}
    assert result["data"][CONF_SCANNER_IDENTITIES][PROXY_BLE] == PROXY_WIFI


async def test_refresh_without_device_does_not_raise(hass: HomeAssistant):
    """Submitting without a device selected used to hit an unbound local."""
    flow = await _flow(hass, {})
    result = await flow.async_step_calibration2_scanners(user_input={CONF_SCANNER_INFO: {"Scanner A": 2}})
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {}
    assert _defaults(result)["Scanner A"] == 2
