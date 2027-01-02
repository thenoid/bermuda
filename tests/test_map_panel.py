"""Exercise the real custom panel registry without loading hass_frontend."""

import re
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.components import frontend, websocket_api
from homeassistant.config_entries import ConfigEntryState
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bermuda import map_panel
from custom_components.bermuda.const import CONF_MAP_PANEL, CONF_TRILAT_ENABLED, DOMAIN, VERSION

from .const import MOCK_CONFIG

ON = {CONF_TRILAT_ENABLED: True, CONF_MAP_PANEL: True}
COMMANDS = {"bermuda/map/layout", "bermuda/map/subscribe"}


@pytest.fixture
def static_paths(hass):
    register = AsyncMock()
    with patch.object(hass, "http", Mock(async_register_static_paths=register)):
        yield register


async def _setup(hass, options):
    entry = MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG, options=options)
    entry.add_to_hass(hass)
    await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    assert entry.state == ConfigEntryState.LOADED
    return entry


@pytest.mark.parametrize("options", [{}, {CONF_TRILAT_ENABLED: True}, {CONF_MAP_PANEL: True}])
async def test_off_has_no_frontend_or_websocket_registration(hass, static_paths, options):
    await _setup(hass, options)
    static_paths.assert_not_awaited()
    assert map_panel.DATA_FRONTEND_HASH not in hass.data
    assert not frontend.async_panel_exists(hass, "bermuda-map")
    assert COMMANDS.isdisjoint(hass.data.get(websocket_api.DOMAIN, {}))


async def test_panel_and_commands_follow_options_and_unload(hass, static_paths):
    entry = await _setup(hass, {})
    static_paths.assert_not_awaited()

    with patch.object(map_panel, "async_register_commands", wraps=map_panel.async_register_commands) as register:
        for _ in range(2):
            hass.config_entries.async_update_entry(entry, options=ON)
            await hass.async_block_till_done()
            assert entry.state == ConfigEntryState.LOADED
            panel = hass.data[frontend.DATA_PANELS]["bermuda-map"]
            assert panel.component_name == "custom"
            assert panel.require_admin
            assert panel.sidebar_title == "Bermuda map"
            assert panel.sidebar_icon == "mdi:floor-plan"
            assert panel.config["strings"]["pick"] == "Pick devices to show"
            config = panel.config["_panel_custom"]
            assert config["name"] == "bermuda-map-panel"
            path, version = config["module_url"].split("?v=")
            release, asset_hash = version.rsplit("-", 1)
            assert release == VERSION
            assert re.fullmatch(r"[0-9a-f]{10}", asset_hash)
            static_paths.assert_awaited_once()
            (route,) = static_paths.await_args.args[0]
            assert route.cache_headers is False
            assert path == f"{route.url_path}/bermuda-map-panel.js"
            assert Path(route.path).parts[-3:] == ("custom_components", "bermuda", "frontend")
            assert COMMANDS <= hass.data[websocket_api.DOMAIN].keys()
            register.assert_called_once_with(hass)

            hass.config_entries.async_update_entry(entry, options=ON | {CONF_MAP_PANEL: False})
            await hass.async_block_till_done()
            assert entry.state == ConfigEntryState.LOADED
            assert not frontend.async_panel_exists(hass, "bermuda-map")


async def test_reload_reuses_frontend_hash_and_unload_removes_panel(hass, static_paths):
    with patch.object(map_panel, "_frontend_hash", wraps=map_panel._frontend_hash) as compute_hash:
        entry = await _setup(hass, ON)
        panels = hass.data[frontend.DATA_PANELS]
        url = panels["bermuda-map"].config["_panel_custom"]["module_url"]
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert panels["bermuda-map"].config["_panel_custom"]["module_url"] == url
        compute_hash.assert_called_once()

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not frontend.async_panel_exists(hass, "bermuda-map")
