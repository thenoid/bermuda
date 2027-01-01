"""Register Bermuda's opt-in, read-only floor plan."""

from __future__ import annotations

from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

from homeassistant.components import frontend, panel_custom
from homeassistant.components.http import StaticPathConfig
from homeassistant.helpers.translation import async_get_translations

from .const import _LOGGER, CONF_MAP_PANEL, CONF_TRILAT_ENABLED, DOMAIN, VERSION
from .map_websocket import async_close_subscriptions, async_register_commands

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from . import BermudaConfigEntry

PANEL_PATH = "bermuda-map"
STATIC_URL = "/bermuda_static/map"
DATA_REGISTERED = "bermuda_map_registered"
DATA_FRONTEND_HASH = "bermuda_map_frontend_hash"


def _frontend_hash(directory: Path) -> str:
    """Version the panel assets even when a development install keeps VERSION at 0.0.0."""
    digest = sha256()
    for asset in sorted((*directory.glob("*.js"), *directory.glob("*.css"))):
        digest.update(asset.read_bytes())
    return digest.hexdigest()[:10]


async def async_setup_panel(hass: HomeAssistant, entry: BermudaConfigEntry) -> None:
    """The sidebar follows the entry lifetime, but HTTP routes and WS commands survive reloads."""
    options = entry.runtime_data.coordinator.options
    if not (options[CONF_TRILAT_ENABLED] and options[CONF_MAP_PANEL]):
        return
    if hass.http is None:
        _LOGGER.warning("Bermuda map needs the Home Assistant HTTP integration")
        return
    if frontend.async_panel_exists(hass, PANEL_PATH):
        _LOGGER.warning("Cannot show Bermuda map because the sidebar path %s is already in use", PANEL_PATH)
        return

    if not hass.data.get(DATA_REGISTERED):
        directory = Path(__file__).with_name("frontend")
        hass.data[DATA_FRONTEND_HASH] = await hass.async_add_executor_job(_frontend_hash, directory)
        # Relative imports don't inherit the entry module's query string. Allow revalidation.
        await hass.http.async_register_static_paths([StaticPathConfig(STATIC_URL, str(directory), cache_headers=False)])
        async_register_commands(hass)
        hass.data[DATA_REGISTERED] = True

    # Custom panels don't get the integration's translations in hass.localize.
    labels = await async_get_translations(hass, hass.config.language, "common", [DOMAIN])
    prefix = f"component.{DOMAIN}.common.map_"
    strings = {key.removeprefix(prefix): text for key, text in labels.items() if key.startswith(prefix)}
    await panel_custom.async_register_panel(
        hass,
        frontend_url_path=PANEL_PATH,
        webcomponent_name="bermuda-map-panel",
        sidebar_title=strings["title"],
        sidebar_icon="mdi:floor-plan",
        module_url=f"{STATIC_URL}/bermuda-map-panel.js?v={VERSION}-{hass.data[DATA_FRONTEND_HASH]}",
        config={"strings": strings},
        require_admin=True,
    )
    entry.async_on_unload(partial(frontend.async_remove_panel, hass, PANEL_PATH))
    entry.async_on_unload(partial(async_close_subscriptions, entry))
