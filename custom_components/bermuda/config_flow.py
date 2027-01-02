"""Adds config flow for Bermuda BLE Trilateration."""

from __future__ import annotations

import math
from html import escape
from typing import TYPE_CHECKING

import voluptuous as vol
from bluetooth_data_tools import monotonic_time_coarse
from homeassistant import config_entries
from homeassistant.config_entries import OptionsFlowWithConfigEntry
from homeassistant.core import callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers.selector import (
    BooleanSelector,
    DeviceSelector,
    DeviceSelectorConfig,
    FloorSelector,
    FloorSelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    ObjectSelector,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from . import neonplan_sync
from .const import (
    ADDR_TYPE_IBEACON,
    ADDR_TYPE_PRIVATE_BLE_DEVICE,
    BDADDR_TYPE_RANDOM_RESOLVABLE,
    CONF_ATTENUATION,
    CONF_DEVICES,
    CONF_DEVTRACK_TIMEOUT,
    CONF_FLOOR_VOTE,
    CONF_GEO_ENABLED,
    CONF_GEO_LATITUDE,
    CONF_GEO_LONGITUDE,
    CONF_GEO_ROTATION,
    CONF_GEO_Y_DOWN,
    CONF_HISTORY_BACKEND,
    CONF_HISTORY_DEVICES,
    CONF_HISTORY_INFLUX_BUCKET,
    CONF_HISTORY_INFLUX_CLEAR_TOKEN,
    CONF_HISTORY_INFLUX_ORG,
    CONF_HISTORY_INFLUX_TOKEN,
    CONF_HISTORY_INFLUX_URL,
    CONF_HISTORY_INFLUX_VERIFY_SSL,
    CONF_HISTORY_MAX_SIZE_MB,
    CONF_HISTORY_RETENTION_DAYS,
    CONF_LAYOUT_SOURCE,
    CONF_MAP_PANEL,
    CONF_MAX_RADIUS,
    CONF_MAX_VELOCITY,
    CONF_NEONPLAN_OWNED,
    CONF_NEONPLAN_PLAN,
    CONF_REF_POWER,
    CONF_ROOM_POLYGONS,
    CONF_RSSI_OFFSETS,
    CONF_SAVE_AND_CLOSE,
    CONF_SCANNER_IDENTITIES,
    CONF_SCANNER_INFO,
    CONF_SCANNER_POSITIONS,
    CONF_SCANNERS,
    CONF_SMOOTHING_SAMPLES,
    CONF_TRILAT_ENABLED,
    CONF_UPDATE_INTERVAL,
    DEFAULT_ATTENUATION,
    DEFAULT_DEVTRACK_TIMEOUT,
    DEFAULT_FLOOR_VOTE,
    DEFAULT_GEO_ENABLED,
    DEFAULT_GEO_ROTATION,
    DEFAULT_GEO_Y_DOWN,
    DEFAULT_HISTORY_BACKEND,
    DEFAULT_HISTORY_INFLUX_VERIFY_SSL,
    DEFAULT_HISTORY_MAX_SIZE_MB,
    DEFAULT_HISTORY_RETENTION_DAYS,
    DEFAULT_LAYOUT_SOURCE,
    DEFAULT_MAP_PANEL,
    DEFAULT_MAX_RADIUS,
    DEFAULT_MAX_VELOCITY,
    DEFAULT_NEONPLAN_PLAN,
    DEFAULT_REF_POWER,
    DEFAULT_SMOOTHING_SAMPLES,
    DEFAULT_TRILAT_ENABLED,
    DEFAULT_UPDATE_INTERVAL,
    DISTANCE_INFINITE,
    DOMAIN,
    DOMAIN_PRIVATE_BLE_DEVICE,
    HISTORY_BACKEND_INFLUXDB,
    HISTORY_BACKEND_OFF,
    HISTORY_BACKENDS,
    HISTORY_MAX_SIZE_MB_MAX,
    HISTORY_MAX_SIZE_MB_MIN,
    LAYOUT_SOURCE_NEONPLAN,
    NAME,
    PROJECT_URL,
    RETIRED_OPTION_KEYS,
)
from .geo import (
    GEO_MAX_ABS_LATITUDE,
    valid_latitude,
    valid_longitude,
    valid_rotation,
)
from .history import default_sqlite_path
from .history_influx import (
    ERROR_BUCKET_REQUIRED,
    ERROR_ORG_REQUIRED,
    ERROR_TOKEN_NEW_SERVER,
    ERROR_TOKEN_REQUIRED,
    async_validate_influx,
    server_origin,
    url_error,
)
from .positioning import resolve_positions
from .rooms import PolygonError, format_points, make_room, overlapping, parse_points
from .scanner_identity import (
    merge_scanner_values,
    normalise_address,
    remap_to_current_scanners,
    resolve_scanner_entries,
    scanner_unique_id,
)
from .trilateration import DEFAULT_PARAMS
from .util import finite_float, finite_number, mac_redact, rssi_to_metres

if TYPE_CHECKING:
    from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
    from homeassistant.config_entries import ConfigFlowResult

    from . import BermudaConfigEntry
    from .bermuda_device import BermudaDevice
    from .coordinator import BermudaDataUpdateCoordinator

# from homeassistant import data_entry_flow


# One scanner's position, in metres. Extra keys (eg a pasted unique_id) are dropped.
_POSITION_SCHEMA = vol.Schema(
    {vol.Required("x"): finite_number, vol.Required("y"): finite_number}, extra=vol.REMOVE_EXTRA
)


def finite_position(value) -> tuple[float, float] | None:
    """Return ``(x, y)`` if ``value`` is a valid position row, else None."""
    try:
        xy = _POSITION_SCHEMA(value)
    except vol.Invalid:
        return None
    return xy["x"], xy["y"]


# Fields of the room_shapes / room_shape_edit steps (not options themselves).
ROOM_AREA = "room_area"
ROOM_POINTS = "room_points"
ROOM_FLOOR = "room_floor"

# from homeassistant.helpers.aiohttp_client import async_create_clientsession


class BermudaFlowHandler(config_entries.ConfigFlow, domain=DOMAIN):
    """Config flow for bermuda."""

    VERSION = 1
    # CONNECTION_CLASS = config_entries.CONN_CLASS_CLOUD_POLL

    def __init__(self) -> None:
        """Initialize."""
        self._errors = {}

    async def async_step_bluetooth(self, discovery_info: BluetoothServiceInfoBleak) -> ConfigFlowResult:
        """
        Support automatic initiation of setup through bluetooth discovery.
        (we still show a confirmation form to the user, though)
        This is triggered by discovery matchers set in manifest.json,
        and since we track any BLE advert, we're being a little cheeky by listing any.
        """
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")

        # Create a unique ID so that we don't get multiple discoveries appearing.
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()

        return self.async_show_form(step_id="user", description_placeholders={"name": NAME, "url": PROJECT_URL})

    async def async_step_user(self, user_input=None):
        """
        Handle a flow initialized by the user.

        We don't need any config for base setup, so we just activate
        (but only for one instance)
        """
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")

        if user_input is not None:
            # create the integration!
            return self.async_create_entry(title=NAME, data={"source": "user"}, description=NAME)

        return self.async_show_form(step_id="user", description_placeholders={"name": NAME, "url": PROJECT_URL})

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return BermudaOptionsFlowHandler(config_entry)

    # async def _show_config_form(self, user_input):  # pylint: disable=unused-argument
    #     """Show the configuration form to edit location data."""
    #     return self.async_show_form(
    #         step_id="user",
    #         data_schema=vol.Schema(
    #             {vol.Required(CONF_USERNAME): str, vol.Required(CONF_PASSWORD): str}
    #         ),
    #         errors=self._errors,
    #     )


class BermudaOptionsFlowHandler(OptionsFlowWithConfigEntry):
    """Config flow options handler for bermuda."""

    def __init__(self, config_entry: BermudaConfigEntry) -> None:
        """Initialize HACS options flow."""
        super().__init__(config_entry)
        # Keys nothing reads any more are not carried into the next save.
        for key in RETIRED_OPTION_KEYS:
            self.options.pop(key, None)
        self.coordinator: BermudaDataUpdateCoordinator
        self.devices: dict[str, BermudaDevice]
        self._last_ref_power = None
        self._last_device = None
        self._last_scanner = None
        self._last_attenuation = None
        self._last_scanner_info = None
        # Room shapes staged in this flow (CONF_ROOM_POLYGONS), saved together by room_shapes.
        self._room_pending: dict[str, dict] | None = None
        self._room_editing: str | None = None
        self._room_notice = ""

    async def async_step_init(self, user_input=None):  # pylint: disable=unused-argument
        """Manage the options."""
        self.coordinator = self.config_entry.runtime_data.coordinator
        self.devices = self.coordinator.devices

        messages = {}
        active_devices = self.coordinator.count_active_devices()
        active_scanners = self.coordinator.count_active_scanners()

        messages["device_counter_active"] = f"{active_devices}"
        messages["device_counter_devices"] = f"{len(self.devices)}"
        messages["scanner_counter_active"] = f"{active_scanners}"
        messages["scanner_counter_scanners"] = f"{len(self.coordinator.scanner_list)}"

        if len(self.coordinator.scanner_list) == 0:
            messages["status"] = (
                "You need to configure some bluetooth scanners before Bermuda will have anything to work with. "
                "Any one of esphome bluetooth_proxy, Shelly bluetooth proxy or local bluetooth adaptor should get "
                "you started."
            )
        elif active_devices == 0:
            messages["status"] = (
                "No bluetooth devices are actively being reported from your scanners. "
                "You will need to solve this before Bermuda can be of much help."
            )
        else:
            messages["status"] = "You have at least some active devices, this is good."

        # Build a markdown table of scanners so the user can see what's up.
        scanner_table = "\n\nStatus of scanners:\n\n|Scanner|Address|Last advertisement|\n|---|---|---:|\n"
        # Use emoji to indicate if age is "good"
        for scanner in self.coordinator.get_active_scanner_summary():
            age = int(scanner.get("last_stamp_age", 999))
            if age < 2:
                status = '<ha-icon icon="mdi:check-circle-outline"></ha-icon>'
            elif age < 10:
                status = '<ha-icon icon="mdi:alert-outline"></ha-icon>'
            else:
                status = '<ha-icon icon="mdi:skull-crossbones"></ha-icon>'
            # Remove centre octets from mac for condensed, privatised display
            shortmac = mac_redact(scanner.get("address", "ERR"))
            scanner_table += (
                f"| {scanner.get('name', 'NAME_ERR')}| [{shortmac}]"
                f"| {status} {(scanner.get('last_stamp_age', DISTANCE_INFINITE)):.2f} seconds ago.|\n"
            )
        messages["status"] += scanner_table

        # return await self.async_step_globalopts()
        return self.async_show_menu(
            step_id="init",
            menu_options=[
                "globalopts",
                "selectdevices",
                "calibration1_global",
                "calibration2_scanners",
                "layout_source",
                "trilat_positions",
                "room_shapes",
                "position_history",
                "map_output",
            ],
            description_placeholders=messages,
        )

    async def async_step_globalopts(self, user_input=None):
        """Handle global options flow."""
        if user_input is not None:
            self.options.update(user_input)
            return await self._update_options()

        data_schema = {
            vol.Required(
                CONF_MAX_RADIUS,
                default=self.options.get(CONF_MAX_RADIUS, DEFAULT_MAX_RADIUS),
            ): vol.Coerce(float),
            vol.Required(
                CONF_MAX_VELOCITY,
                default=self.options.get(CONF_MAX_VELOCITY, DEFAULT_MAX_VELOCITY),
            ): vol.Coerce(float),
            vol.Required(
                CONF_DEVTRACK_TIMEOUT,
                default=self.options.get(CONF_DEVTRACK_TIMEOUT, DEFAULT_DEVTRACK_TIMEOUT),
            ): vol.Coerce(int),
            vol.Required(
                CONF_UPDATE_INTERVAL,
                default=self.options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL),
            ): vol.Coerce(float),
            vol.Required(
                CONF_SMOOTHING_SAMPLES,
                default=self.options.get(CONF_SMOOTHING_SAMPLES, DEFAULT_SMOOTHING_SAMPLES),
            ): vol.Coerce(int),
            vol.Required(
                CONF_ATTENUATION,
                default=self.options.get(CONF_ATTENUATION, DEFAULT_ATTENUATION),
            ): vol.Coerce(float),
            vol.Required(
                CONF_REF_POWER,
                default=self.options.get(CONF_REF_POWER, DEFAULT_REF_POWER),
            ): vol.Coerce(float),
            vol.Required(
                CONF_FLOOR_VOTE,
                default=self.options.get(CONF_FLOOR_VOTE, DEFAULT_FLOOR_VOTE),
            ): bool,
        }

        return self.async_show_form(step_id="globalopts", data_schema=vol.Schema(data_schema))

    async def async_step_selectdevices(self, user_input=None):
        """Handle a flow initialized by the user."""
        if user_input is not None:
            self.options.update(user_input)
            return await self._update_options()

        # Grab the co-ordinator's device list so we can build a selector from it.
        self.devices = self.config_entry.runtime_data.coordinator.devices
        options_list = self._device_options_list(self.options.get(CONF_DEVICES, []))

        data_schema = {
            vol.Optional(
                CONF_DEVICES,
                default=self.options.get(CONF_DEVICES, []),
            ): SelectSelector(SelectSelectorConfig(options=options_list, multiple=True)),
        }

        return self.async_show_form(step_id="selectdevices", data_schema=vol.Schema(data_schema))

    def _device_options_list(self, saved: list[str], *, tracked_only: bool = False) -> list[SelectOptionDict]:
        """
        Build the device picker's options from the coordinator's devices.

        iBeacons (and, with ``tracked_only``, Private BLE Devices) come first,
        then ordinary devices, then random MACs seen in the last two hours,
        then any ``saved`` address that is not currently known. With
        ``tracked_only`` only devices Bermuda tracks (that have sensors) are
        listed; otherwise Private BLE Devices are left out, as they are set up
        automatically.
        """
        # Where we store the options before building the selector
        options_list = []
        options_metadevices = []  # These will be first in the list
        options_otherdevices = []  # These will be last.
        options_randoms = []  # Random MAC addresses - very last!

        for device in self.devices.values():
            # Iterate through all the discovered devices to build the options list

            name = device.name

            if device.is_scanner:
                # We don't "track" scanner devices, per se
                continue
            if tracked_only and not device.create_sensor:
                continue
            if device.address_type == ADDR_TYPE_PRIVATE_BLE_DEVICE:
                if tracked_only:
                    options_metadevices.append(
                        SelectOptionDict(value=device.address.upper(), label=f"Private BLE: {name}")
                    )
                # Private BLE Devices get configured automagically, skip
                continue
            if device.address_type == ADDR_TYPE_IBEACON:
                # This is an iBeacon meta-device
                if len(device.metadevice_sources) > 0:
                    source_mac = f"[{device.metadevice_sources[0].upper()}]"
                else:
                    source_mac = ""

                options_metadevices.append(
                    SelectOptionDict(
                        value=device.address.upper(),
                        label=f"iBeacon: {device.address.upper()} {source_mac} "
                        f"{name if device.address.upper() != name.upper() else ''}",
                    )
                )
                continue

            if device.address_type == BDADDR_TYPE_RANDOM_RESOLVABLE:
                # This is a random MAC, we should tag it as such

                if device.last_seen < monotonic_time_coarse() - (60 * 60 * 2):  # two hours
                    # A random MAC we haven't seen for a while is not much use, skip
                    continue

                options_randoms.append(
                    SelectOptionDict(
                        value=device.address.upper(),
                        label=f"[{device.address.upper()}] {name} (Random MAC)",
                    )
                )
                continue

            # Default, unremarkable devices, just pop them in the list.
            options_otherdevices.append(
                SelectOptionDict(
                    value=device.address.upper(),
                    label=f"[{device.address.upper()}] {name}",
                )
            )

        # build the final list with "preferred" devices first.
        options_metadevices.sort(key=lambda item: item["label"])
        options_otherdevices.sort(key=lambda item: item["label"])
        options_randoms.sort(key=lambda item: item["label"])
        options_list.extend(options_metadevices)
        options_list.extend(options_otherdevices)
        options_list.extend(options_randoms)

        for address in saved:
            # Now check for any configured devices that weren't discovered, and add them
            if not next(
                (item for item in options_list if item["value"] == address.upper()),
                False,
            ):
                options_list.append(SelectOptionDict(value=address.upper(), label=f"[{address}] (saved)"))
        return options_list

    async def async_step_position_history(self, user_input=None):
        """
        Choose where estimated positions are recorded (off, an SQLite file or InfluxDB) and for which devices.

        The device list is empty by default: nothing is recorded until devices
        are chosen. The InfluxDB token is never shown: leave its field empty to
        keep the saved one, or tick "remove the saved token"; choosing Off
        removes it too. The saved token is kept only while the URL points to
        the same server (scheme, host and port) it was saved with, or is
        emptied: it is never sent to a new server, which needs its token
        entered again. Clearing the URL, organisation or bucket field clears
        the saved value (the form leaves an emptied field out of its input).
        Choosing InfluxDB checks the settings by writing one ``bermuda_check``
        point before saving (see history_influx.async_validate_influx).
        """
        self.devices = self.config_entry.runtime_data.coordinator.devices
        errors: dict[str, str] = {}
        influx_message = ""
        saved_token = self.options.get(CONF_HISTORY_INFLUX_TOKEN) or ""
        values = {
            CONF_HISTORY_BACKEND: self.options.get(CONF_HISTORY_BACKEND, DEFAULT_HISTORY_BACKEND),
            CONF_HISTORY_DEVICES: list(self.options.get(CONF_HISTORY_DEVICES) or []),
            CONF_HISTORY_RETENTION_DAYS: self.options.get(CONF_HISTORY_RETENTION_DAYS, DEFAULT_HISTORY_RETENTION_DAYS),
            CONF_HISTORY_MAX_SIZE_MB: self.options.get(CONF_HISTORY_MAX_SIZE_MB, DEFAULT_HISTORY_MAX_SIZE_MB),
            CONF_HISTORY_INFLUX_URL: self.options.get(CONF_HISTORY_INFLUX_URL) or "",
            CONF_HISTORY_INFLUX_ORG: self.options.get(CONF_HISTORY_INFLUX_ORG) or "",
            CONF_HISTORY_INFLUX_BUCKET: self.options.get(CONF_HISTORY_INFLUX_BUCKET) or "",
            CONF_HISTORY_INFLUX_VERIFY_SSL: self.options.get(
                CONF_HISTORY_INFLUX_VERIFY_SSL, DEFAULT_HISTORY_INFLUX_VERIFY_SSL
            ),
        }

        if user_input is not None:
            text_keys = (CONF_HISTORY_INFLUX_URL, CONF_HISTORY_INFLUX_ORG, CONF_HISTORY_INFLUX_BUCKET)
            for key in values:
                if key in user_input:
                    values[key] = user_input[key]
                elif key in text_keys:
                    # These fields are only pre-filled (suggested), so an emptied field is left out.
                    values[key] = ""
            for key in text_keys:
                values[key] = str(values[key] or "").strip()
            values[CONF_HISTORY_DEVICES] = [str(address) for address in values[CONF_HISTORY_DEVICES] or []]
            values[CONF_HISTORY_INFLUX_VERIFY_SSL] = bool(values[CONF_HISTORY_INFLUX_VERIFY_SSL])
            token = str(user_input.get(CONF_HISTORY_INFLUX_TOKEN) or "").strip()
            new_server = False
            if not token and not user_input.get(CONF_HISTORY_INFLUX_CLEAR_TOKEN):
                new_origin = server_origin(values[CONF_HISTORY_INFLUX_URL])
                if new_origin is None or new_origin == server_origin(self.options.get(CONF_HISTORY_INFLUX_URL)):
                    token = saved_token
                else:
                    # Never hand one server's token to another one.
                    new_server = bool(saved_token)
            if values[CONF_HISTORY_BACKEND] == HISTORY_BACKEND_OFF:
                token = ""  # history off: do not keep a credential around
            for key, low, high in (
                (CONF_HISTORY_RETENTION_DAYS, 1, 3650),
                (CONF_HISTORY_MAX_SIZE_MB, HISTORY_MAX_SIZE_MB_MIN, HISTORY_MAX_SIZE_MB_MAX),
            ):
                number = finite_float(values[key])
                if number is None or not low <= number <= high:
                    errors[key] = "history_invalid_number"
                else:
                    values[key] = int(number) if number.is_integer() else number
            if values[CONF_HISTORY_BACKEND] not in HISTORY_BACKENDS:
                errors[CONF_HISTORY_BACKEND] = "history_invalid_backend"
            elif values[CONF_HISTORY_BACKEND] == HISTORY_BACKEND_INFLUXDB and not errors:
                if url_problem := url_error(values[CONF_HISTORY_INFLUX_URL]):
                    errors[CONF_HISTORY_INFLUX_URL] = url_problem
                elif not values[CONF_HISTORY_INFLUX_ORG]:
                    errors[CONF_HISTORY_INFLUX_ORG] = ERROR_ORG_REQUIRED
                elif not values[CONF_HISTORY_INFLUX_BUCKET]:
                    errors[CONF_HISTORY_INFLUX_BUCKET] = ERROR_BUCKET_REQUIRED
                elif not token:
                    errors[CONF_HISTORY_INFLUX_TOKEN] = ERROR_TOKEN_NEW_SERVER if new_server else ERROR_TOKEN_REQUIRED
                elif check := await async_validate_influx(
                    self.hass,
                    values[CONF_HISTORY_INFLUX_URL],
                    values[CONF_HISTORY_INFLUX_ORG],
                    values[CONF_HISTORY_INFLUX_BUCKET],
                    token,
                    verify_ssl=values[CONF_HISTORY_INFLUX_VERIFY_SSL],
                ):
                    errors["base"] = check.error
                    influx_message = check.message
            if not errors:
                self.options.update(values)
                if token:
                    self.options[CONF_HISTORY_INFLUX_TOKEN] = token
                else:
                    self.options.pop(CONF_HISTORY_INFLUX_TOKEN, None)
                return await self._update_options()

        data_schema = {
            vol.Required(CONF_HISTORY_BACKEND, default=values[CONF_HISTORY_BACKEND]): SelectSelector(
                SelectSelectorConfig(
                    options=list(HISTORY_BACKENDS),
                    translation_key=CONF_HISTORY_BACKEND,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(CONF_HISTORY_DEVICES, default=values[CONF_HISTORY_DEVICES]): SelectSelector(
                SelectSelectorConfig(
                    options=self._device_options_list(values[CONF_HISTORY_DEVICES], tracked_only=True),
                    multiple=True,
                )
            ),
            vol.Required(CONF_HISTORY_RETENTION_DAYS, default=values[CONF_HISTORY_RETENTION_DAYS]): NumberSelector(
                NumberSelectorConfig(min=1, max=3650, step=1, mode=NumberSelectorMode.BOX, unit_of_measurement="d")
            ),
            vol.Required(CONF_HISTORY_MAX_SIZE_MB, default=values[CONF_HISTORY_MAX_SIZE_MB]): NumberSelector(
                NumberSelectorConfig(
                    min=HISTORY_MAX_SIZE_MB_MIN,
                    max=HISTORY_MAX_SIZE_MB_MAX,
                    step=1,
                    mode=NumberSelectorMode.BOX,
                    unit_of_measurement="MB",
                )
            ),
            vol.Optional(
                CONF_HISTORY_INFLUX_URL, description={"suggested_value": values[CONF_HISTORY_INFLUX_URL]}
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.URL)),
            vol.Optional(
                CONF_HISTORY_INFLUX_ORG, description={"suggested_value": values[CONF_HISTORY_INFLUX_ORG]}
            ): TextSelector(),
            vol.Optional(
                CONF_HISTORY_INFLUX_BUCKET, description={"suggested_value": values[CONF_HISTORY_INFLUX_BUCKET]}
            ): TextSelector(),
            # Never pre-filled: the saved token stays on the server side.
            vol.Optional(CONF_HISTORY_INFLUX_TOKEN): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
        }
        if saved_token:
            data_schema[vol.Optional(CONF_HISTORY_INFLUX_CLEAR_TOKEN, default=False)] = BooleanSelector()
        data_schema |= {
            vol.Optional(
                CONF_HISTORY_INFLUX_VERIFY_SSL, default=values[CONF_HISTORY_INFLUX_VERIFY_SSL]
            ): BooleanSelector(),
        }
        return self.async_show_form(
            step_id="position_history",
            data_schema=vol.Schema(data_schema),
            errors=errors,
            description_placeholders={
                "path": default_sqlite_path(self.hass),
                "token_state": "saved" if saved_token else "not set",
                "influx_message": influx_message,
            },
        )

    async def async_step_map_output(self, user_input=None):
        """
        Opt-in map output: a latitude/longitude tracker per device, and where the home's x/y frame sits on the globe.

        The anchor latitude/longitude are optional: leave both empty to use
        HA's home location. Rotation is normalised to [0, 360).
        """
        # The selectors below already bound latitude and longitude in the UI, so
        # the geo_invalid_* errors are a backstop for input that skips the form schema.
        errors: dict[str, str] = {}
        values = {
            CONF_GEO_ENABLED: bool(self.options.get(CONF_GEO_ENABLED, DEFAULT_GEO_ENABLED)),
            CONF_GEO_LATITUDE: self.options.get(CONF_GEO_LATITUDE),
            CONF_GEO_LONGITUDE: self.options.get(CONF_GEO_LONGITUDE),
            CONF_GEO_ROTATION: self.options.get(CONF_GEO_ROTATION, DEFAULT_GEO_ROTATION),
            CONF_GEO_Y_DOWN: bool(self.options.get(CONF_GEO_Y_DOWN, DEFAULT_GEO_Y_DOWN)),
        }

        if user_input is not None:
            values[CONF_GEO_ENABLED] = bool(user_input.get(CONF_GEO_ENABLED, values[CONF_GEO_ENABLED]))
            values[CONF_GEO_Y_DOWN] = bool(user_input.get(CONF_GEO_Y_DOWN, values[CONF_GEO_Y_DOWN]))
            # An empty optional field is absent from user_input: that clears the anchor.
            raw_lat = user_input.get(CONF_GEO_LATITUDE)
            raw_lon = user_input.get(CONF_GEO_LONGITUDE)
            lat, lon = valid_latitude(raw_lat), valid_longitude(raw_lon)
            if raw_lat is not None and lat is None:
                errors[CONF_GEO_LATITUDE] = "geo_invalid_latitude"
            if raw_lon is not None and lon is None:
                errors[CONF_GEO_LONGITUDE] = "geo_invalid_longitude"
            if not errors and (raw_lat is None) != (raw_lon is None):
                errors["base"] = "geo_anchor_incomplete"
            rotation = valid_rotation(user_input.get(CONF_GEO_ROTATION, values[CONF_GEO_ROTATION]))
            if rotation is None:
                errors[CONF_GEO_ROTATION] = "geo_invalid_rotation"
            values[CONF_GEO_LATITUDE], values[CONF_GEO_LONGITUDE] = lat, lon
            values[CONF_GEO_ROTATION] = values[CONF_GEO_ROTATION] if rotation is None else rotation
            if not errors:
                self.options.update(values)
                return await self._update_options()

        def suggested(key):
            return {} if values[key] is None else {"suggested_value": values[key]}

        data_schema = {
            vol.Required(CONF_GEO_ENABLED, default=values[CONF_GEO_ENABLED]): BooleanSelector(),
            vol.Optional(CONF_GEO_LATITUDE, description=suggested(CONF_GEO_LATITUDE)): NumberSelector(
                NumberSelectorConfig(
                    min=-GEO_MAX_ABS_LATITUDE, max=GEO_MAX_ABS_LATITUDE, step="any", mode=NumberSelectorMode.BOX
                )
            ),
            vol.Optional(CONF_GEO_LONGITUDE, description=suggested(CONF_GEO_LONGITUDE)): NumberSelector(
                NumberSelectorConfig(min=-180, max=180, step="any", mode=NumberSelectorMode.BOX)
            ),
            # No min/max on rotation: any finite angle is accepted and normalised to [0, 360).
            vol.Required(CONF_GEO_ROTATION, default=values[CONF_GEO_ROTATION]): NumberSelector(
                NumberSelectorConfig(step="any", mode=NumberSelectorMode.BOX, unit_of_measurement="°")
            ),
            vol.Required(CONF_GEO_Y_DOWN, default=values[CONF_GEO_Y_DOWN]): BooleanSelector(),
        }
        return self.async_show_form(
            step_id="map_output",
            data_schema=vol.Schema(data_schema),
            errors=errors,
            description_placeholders={
                "home_latitude": f"{self.hass.config.latitude}",
                "home_longitude": f"{self.hass.config.longitude}",
                # A neutral value: the sentence around it is worded in en.json.
                "trilat_state": "on" if self.options.get(CONF_TRILAT_ENABLED, DEFAULT_TRILAT_ENABLED) else "off",
            },
        )

    async def async_step_calibration1_global(self, user_input=None):
        # FIXME: This is ridiculous. But I can't yet find a better way.
        _ugly_token_hack = {
            # These are work-arounds for (broken?) placeholder substitutions.
            # I've not been able to find out why, but just having <details> in the
            # en.json will cause placeholders to break, due to *something* treating
            # the html elements as placeholders.
            "details": "<details>",
            "details_end": "</details>",
            "summary": "<summary>",
            "summary_end": "</summary>",
        }

        if user_input is not None:
            if user_input[CONF_SAVE_AND_CLOSE]:
                # Update the running options (this propagates to coordinator etc)
                self.options.update(
                    {
                        CONF_ATTENUATION: user_input[CONF_ATTENUATION],
                        CONF_REF_POWER: user_input[CONF_REF_POWER],
                    }
                )
                # Ideally, we'd like to just save out the config entry and return to the main menu.
                # Unfortunately, doing so seems to break the chosen device (for at least 15 seconds or so)
                # until it gets re-invigorated. My guess is that the link between coordinator and the
                # sensor entity might be getting broken, but not entirely sure.
                # For now disabling the return-to-menu and instead we finish out the flow.

                # Previous block for returning to menu:
                # # Let's update the options - but we don't want to call create entry as that will close the flow.
                # # This will save out the config entry:
                # self.hass.config_entries.async_update_entry(self.config_entry, options=self.options)
                # Reset last device so that the next step doesn't think it exists.
                # self._last_device = None
                # return await self.async_step_init()

                # Current block for finishing the flow:
                return await self._update_options()

            self._last_ref_power = user_input[CONF_REF_POWER]
            self._last_attenuation = user_input[CONF_ATTENUATION]
            self._last_device = user_input[CONF_DEVICES]
            self._last_scanner = user_input[CONF_SCANNERS]

        # TODO: Switch this to be a device selector when devices are made for scanners
        scanner_options = [
            SelectOptionDict(
                value=scanner,
                label=self.coordinator.devices[scanner].name if scanner in self.coordinator.devices else scanner,
            )
            for scanner in self.coordinator.scanner_list
        ]
        data_schema = {
            vol.Required(
                CONF_DEVICES,
                default=self._last_device if self._last_device is not None else vol.UNDEFINED,
            ): DeviceSelector(DeviceSelectorConfig(integration=DOMAIN)),
            vol.Required(
                CONF_SCANNERS,
                default=self._last_scanner if self._last_scanner is not None else vol.UNDEFINED,
            ): SelectSelector(
                SelectSelectorConfig(
                    options=scanner_options,
                    multiple=False,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required(
                CONF_REF_POWER,
                default=self._last_ref_power
                if self._last_ref_power is not None
                else self.options.get(CONF_REF_POWER, DEFAULT_REF_POWER),
            ): vol.Coerce(float),
            vol.Required(
                CONF_ATTENUATION,
                default=self._last_attenuation
                if self._last_attenuation is not None
                else self.options.get(CONF_ATTENUATION, DEFAULT_ATTENUATION),
            ): vol.Coerce(float),
            vol.Optional(CONF_SAVE_AND_CLOSE, default=False): vol.Coerce(bool),
        }
        if user_input is None:
            return self.async_show_form(
                step_id="calibration1_global",
                data_schema=vol.Schema(data_schema),
                description_placeholders=_ugly_token_hack
                | {"suffix": "After you click Submit, the new distances will be shown here."},
            )
        results_str = ""
        device = self._get_bermuda_device_from_registry(user_input[CONF_DEVICES])
        if device is not None:
            scanner = device.get_scanner(user_input[CONF_SCANNERS])
            if scanner is None:
                return self.async_show_form(
                    step_id="calibration1_global",
                    errors={"err_scanner_no_record": "The selected scanner hasn't (yet) seen this device."},
                    data_schema=vol.Schema(data_schema),
                    description_placeholders=_ugly_token_hack
                    | {"suffix": "After you click Submit, the new distances will be shown here."},
                )

            distances = [
                rssi_to_metres(historical_rssi, self._last_ref_power, self._last_attenuation)
                for historical_rssi in scanner.hist_rssi
            ]

            # Build a markdown table showing distance and rssi history for the
            # selected device / scanner combination
            results_str = f"| {device.name} |"
            # Limit the number of columns to what's available up to a max of 5.
            cols = min(5, len(distances), len(scanner.hist_rssi))
            for i in range(cols):
                results_str += f" {i} |"
            results_str += "\n|---|"
            for i in range(cols):  # noqa for unused var i
                results_str += "---:|"

            results_str += "\n| Estimate (m) |"
            for i in range(cols):
                results_str += f" `{distances[i]:>5.2f}`|"
            results_str += "\n| RSSI Actual |"
            for i in range(cols):
                results_str += f" `{scanner.hist_rssi[i]:>5}`|"
            results_str += "\n"

        return self.async_show_form(
            step_id="calibration1_global",
            data_schema=vol.Schema(data_schema),
            description_placeholders=_ugly_token_hack
            | {
                "suffix": (
                    f"Recent distances, calculated using `ref_power = {self._last_ref_power}` "
                    f"and `attenuation = {self._last_attenuation}` (values from new...old):\n\n{results_str}"
                ),
            },
        )

    async def async_step_calibration2_scanners(self, user_input=None):
        """
        Per-scanner calibration of rssi_offset.

        Prompts the user to select a configured device, then adjust the offset
        so that the estimated distance to each proxy is correct (typically by
        placing device at 1m from each proxy in turn).

        Distances are recalculated and displayed each time the user presses
        Submit, and they check "Save and Close" to save the config.

        Saving merges into the saved offsets: scanners that are offline, or rows
        the user deleted or renamed, keep their saved value. Non-numeric values
        are reported as a form error rather than raising.
        """
        errors: dict[str, str] = {}
        if user_input is not None:
            submitted = user_input.get(CONF_SCANNER_INFO, {})
            offsets_by_name = self._parse_rssi_offsets(submitted)
            if offsets_by_name is None:
                errors[CONF_SCANNER_INFO] = "invalid_rssi_offset"
                # Show the user what they typed, so they can correct it.
                self._last_scanner_info = submitted if isinstance(submitted, dict) else None
            elif user_input.get(CONF_SAVE_AND_CLOSE):
                self._save_rssi_offsets(offsets_by_name)
                # Per previous step, returning elsewhere in the flow after updating the entry doesn't
                # seem to work, so we'll just save and close the flow.
                return await self._update_options()
            else:
                # It's a refresh, basically...
                self._last_scanner_info = offsets_by_name
            self._last_device = user_input.get(CONF_DEVICES)

        # Saved offsets follow their scanner if its address has changed.
        saved_offsets = remap_to_current_scanners(
            self.options.get(CONF_RSSI_OFFSETS) or {},
            self._current_scanners(),
            unique_ids=self.options.get(CONF_SCANNER_IDENTITIES) or {},
        )
        rssi_offset_dict = {}

        # Sorted by name so the list is stable and a given scanner is easy to find.
        for scanner in self._scanner_addresses_by_name():
            scanner_name = self.coordinator.devices[scanner].name
            rssi_offset_dict[scanner_name] = saved_offsets.get(normalise_address(scanner), 0)
        scanner_info_default = (
            rssi_offset_dict
            if not self._last_scanner_info
            else {name: self._last_scanner_info.get(name, rssi_offset_dict.get(name, 0)) for name in rssi_offset_dict}
        )
        data_schema = {
            vol.Required(
                CONF_DEVICES,
                default=self._last_device if self._last_device is not None else vol.UNDEFINED,
            ): DeviceSelector(DeviceSelectorConfig(integration=DOMAIN)),
            vol.Required(
                CONF_SCANNER_INFO,
                default=scanner_info_default,
            ): ObjectSelector(),
            vol.Optional(CONF_SAVE_AND_CLOSE, default=False): vol.Coerce(bool),
        }
        if user_input is None:
            return self.async_show_form(
                step_id="calibration2_scanners",
                data_schema=vol.Schema(data_schema),
                description_placeholders={"suffix": "After you click Submit, the new distances will be shown here."},
            )
        device = None
        if isinstance(self._last_device, str):
            device = self._get_bermuda_device_from_registry(self._last_device)
        results_str = ""
        if device is not None and not errors and isinstance(self._last_scanner_info, dict):
            results = {}
            # Gather new estimates for distances using rssi hist and the new offset.
            for scanner in self._scanner_addresses_by_name():
                scanner_name = self.coordinator.devices[scanner].name
                cur_offset = scanner_info_default.get(scanner_name, 0)
                if (scanneradvert := device.get_scanner(scanner)) is not None:
                    results[scanner_name] = [
                        rssi_to_metres(
                            historical_rssi + cur_offset,
                            self.options.get(CONF_REF_POWER, DEFAULT_REF_POWER),
                            self.options.get(CONF_ATTENUATION, DEFAULT_ATTENUATION),
                        )
                        for historical_rssi in scanneradvert.hist_rssi
                    ]
            # Format the results for display (HA has full markdown support!)
            results_str = "| Scanner | 0 | 1 | 2 | 3 | 4 |\n|---|---:|---:|---:|---:|---:|"

            # Nearest scanner (by most recent distance) first. Ties keep their
            # by-name order, and scanners without any history sort last.
            # (the sort key is a tuple, first value places empty history last,
            # second value returns distance (the else 0 has no effect due to first check,
            # but guards against keyError).
            for scanner_name, distances in sorted(
                results.items(), key=lambda item: (not item[1], item[1][0] if item[1] else 0)
            ):
                results_str += f"\n|{scanner_name}|"
                for i in range(5):
                    # We round to 2 places (1cm) and pad to fit nn.nn
                    try:
                        results_str += f" `{distances[i]:>6.2f}`|"
                    except IndexError:
                        results_str += "`-`|"
            results_str += "\n\n"

        return self.async_show_form(
            step_id="calibration2_scanners",
            data_schema=vol.Schema(data_schema),
            description_placeholders={"suffix": results_str},
            errors=errors,
        )

    async def _layout_override(self) -> str:
        if self.options.get(CONF_LAYOUT_SOURCE) != LAYOUT_SOURCE_NEONPLAN:
            return ""
        strings = await neonplan_sync.async_layout_strings(self.hass)
        return strings["override"] + "\n\n"

    @staticmethod
    def _layout_preview(summary: neonplan_sync.LayoutSummary, strings: dict[str, str]) -> str:
        counts = strings["preview"].format(
            rooms_matched=summary.rooms_matched,
            rooms_total=summary.rooms_total,
            scanners_placed=summary.scanners_placed,
            scanners_total=summary.scanners_total,
        )
        lines = []
        for problem in summary.sentences(strings):
            # A name in a plan should not create HTML, links or extra rows in the Markdown preview.
            line = escape(" ".join(problem.splitlines()), quote=False).replace("[", "&#91;")
            lines.append(f"- {line}")
        return counts + "\n\n" + "\n".join(lines) if lines else counts

    async def _save_layout(self, source: str, plan_id: str, summary: neonplan_sync.LayoutSummary | None = None):
        # A sync may have updated the layout since HA copied the options when opening this flow.
        self.options.clear()
        self.options.update({k: v for k, v in self.config_entry.options.items() if k not in RETIRED_OPTION_KEYS})
        self.options.update({CONF_LAYOUT_SOURCE: source, CONF_NEONPLAN_PLAN: plan_id})
        if summary is not None:
            self.options.update(summary.layout_options())
        else:
            # Switching to Manual adopts the current rows without carrying over their ownership.
            self.options.pop(CONF_NEONPLAN_OWNED, None)
        return await self._update_options()

    async def async_step_layout_source(self, user_input=None):
        """Preview or save the selected plan. Never apply a different plan if the selection disappeared."""
        values = {**self.config_entry.options, **(user_input or {})}
        source = values.get(CONF_LAYOUT_SOURCE, DEFAULT_LAYOUT_SOURCE)
        plan_id = values.get(CONF_NEONPLAN_PLAN, DEFAULT_NEONPLAN_PLAN)
        save = user_input is not None and user_input.get(CONF_SAVE_AND_CLOSE)
        if save and source == DEFAULT_LAYOUT_SOURCE:
            return await self._save_layout(source, plan_id)

        state, plans = await neonplan_sync.async_list_plans(self.hass)
        sources = [DEFAULT_LAYOUT_SOURCE]
        if plans:
            sources.append(LAYOUT_SOURCE_NEONPLAN)
            if plan_id not in dict(plans):
                if source == LAYOUT_SOURCE_NEONPLAN:
                    state = "no_plan"
                plan_id = plans[0][0]
        else:
            source = DEFAULT_LAYOUT_SOURCE
            if state == "ok":
                state = "not_installed"

        summary = None
        if state == "ok" and source == LAYOUT_SOURCE_NEONPLAN:
            options = self.config_entry.options
            summary = await neonplan_sync.async_read_layout(self.hass, self.coordinator, plan_id, options)
            if summary.layout is not None and options is not self.config_entry.options:
                # A sync finished during the file read. Merge the new plan with the latest saved rows.
                summary = neonplan_sync.map_layout(
                    self.hass, self.coordinator, plan_id, self.config_entry.options, summary.layout
                )
            state = summary.state

        preview = ""
        if state != "ok":
            preview = (await neonplan_sync.async_layout_strings(self.hass))[state]
        elif summary is not None:
            if save:
                return await self._save_layout(source, plan_id, summary)
            preview = self._layout_preview(summary, await neonplan_sync.async_layout_strings(self.hass))

        schema: dict = {
            vol.Required(CONF_LAYOUT_SOURCE, default=source): SelectSelector(
                SelectSelectorConfig(options=sources, translation_key=CONF_LAYOUT_SOURCE)
            ),
        }
        if plans:
            schema[vol.Required(CONF_NEONPLAN_PLAN, default=plan_id)] = SelectSelector(
                SelectSelectorConfig(
                    options=[SelectOptionDict(value=key, label=name) for key, name in plans],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )
        schema[vol.Optional(CONF_SAVE_AND_CLOSE, default=False)] = BooleanSelector()
        return self.async_show_form(
            step_id="layout_source", data_schema=vol.Schema(schema), description_placeholders={"preview": preview}
        )

    async def async_step_trilat_positions(self, user_input=None):
        """
        Enable trilateration and place each scanner at x/y metres (experimental).

        The positions are edited in one ObjectSelector keyed by scanner name, the
        same UI as the RSSI offsets in calibration2: a form with two fields per
        scanner would be very long in a large install, and its labels could not be
        translated because they are scanner names. A placed scanner's row is
        ``{x: .., y: ..}``, an unplaced one is ``null``.

        Submit without "Save and Close" re-renders the form with a preview table
        (name, area, floor, placed or not) and a warning for each floor with fewer
        placed scanners than the solver's minimum (DEFAULT_PARAMS.min_anchors).
        Saving merges into the saved
        positions (scanner_identity.merge_scanner_values): offline scanners and
        rows the user deleted keep their saved position, ``null`` removes one, and
        a value that is not a pair of finite numbers is a form error.
        """
        errors: dict[str, str] = {}
        rows = self._position_rows()
        saved = resolve_positions(self.options.get(CONF_SCANNER_POSITIONS) or {}, rows.values())
        form_rows: dict[str, dict[str, float] | None] = {
            label: (
                {"x": saved[scanner.address][1], "y": saved[scanner.address][2]} if scanner.address in saved else None
            )
            for label, scanner in rows.items()
        }
        enabled = self.options.get(CONF_TRILAT_ENABLED, DEFAULT_TRILAT_ENABLED)
        map_panel = self.options.get(CONF_MAP_PANEL, DEFAULT_MAP_PANEL)
        problem = ""

        if user_input is not None:
            enabled = bool(user_input.get(CONF_TRILAT_ENABLED, enabled))
            map_panel = bool(user_input.get(CONF_MAP_PANEL, map_panel))
            submitted = user_input.get(CONF_SCANNER_POSITIONS, form_rows)
            updates, problem = self._parse_positions(submitted, rows)
            if updates is None:
                errors[CONF_SCANNER_POSITIONS] = "invalid_scanner_position"
                if isinstance(submitted, dict):
                    # Show the user what they typed, so they can correct it.
                    form_rows = {label: submitted.get(label, value) for label, value in form_rows.items()}
            else:
                positions = self.options.get(CONF_SCANNER_POSITIONS) or {}
                if self.options.get(CONF_LAYOUT_SOURCE) == LAYOUT_SOURCE_NEONPLAN:
                    # Only sync may move a pinned row to a scanner's new address.
                    # Moving it here would separate the saved row from its ownership key.
                    owned = neonplan_sync.owned_keys(self.options, "scanners")
                    for key, match in resolve_scanner_entries(positions, rows.values()).items():
                        if key in owned:
                            updates.pop(match.scanner.address, None)
                merged, _ids = merge_scanner_values(positions, updates, rows.values())
                if user_input.get(CONF_SAVE_AND_CLOSE):
                    self.options.update(
                        {CONF_TRILAT_ENABLED: enabled, CONF_MAP_PANEL: map_panel, CONF_SCANNER_POSITIONS: merged}
                    )
                    return await self._update_options()
                # Preview: show the pending (unsaved) positions.
                pending = resolve_positions(merged, rows.values())
                form_rows = {
                    label: (
                        {"x": pending[scanner.address][1], "y": pending[scanner.address][2]}
                        if scanner.address in pending
                        else None
                    )
                    for label, scanner in rows.items()
                }

        placed = {
            scanner.address for label, scanner in rows.items() if finite_position(form_rows.get(label)) is not None
        }
        data_schema = {
            vol.Optional(CONF_TRILAT_ENABLED, default=enabled): vol.Coerce(bool),
            vol.Optional(CONF_MAP_PANEL, default=map_panel): BooleanSelector(),
            vol.Required(CONF_SCANNER_POSITIONS, default=form_rows): ObjectSelector(),
            vol.Optional(CONF_SAVE_AND_CLOSE, default=False): vol.Coerce(bool),
        }
        return self.async_show_form(
            step_id="trilat_positions",
            data_schema=vol.Schema(data_schema),
            description_placeholders={
                "override": await self._layout_override(),
                "suffix": problem + self._positions_preview(rows, placed),
            },
            errors=errors,
        )

    def _position_rows(self) -> dict[str, BermudaDevice]:
        """Return ``{row label: scanner}`` for the current scanners, sorted by name; duplicate names get the address."""
        scanners = sorted(self._current_scanners(), key=lambda device: (str(device.name).casefold(), device.address))
        name_counts: dict[str, int] = {}
        for scanner in scanners:
            name_counts[str(scanner.name)] = name_counts.get(str(scanner.name), 0) + 1
        return {
            (
                str(scanner.name) if name_counts[str(scanner.name)] == 1 else f"{scanner.name} [{scanner.address}]"
            ): scanner
            for scanner in scanners
        }

    @staticmethod
    def _parse_positions(submitted, rows: dict) -> tuple[dict[str, dict | None] | None, str]:
        """
        Validate submitted ``{row label: {x, y} | null}`` rows.

        Returns ``(updates, "")`` with ``updates`` as ``{scanner address: {"x", "y",
        "unique_id"} | None}`` for merge_scanner_values, where None deletes. Rows
        for labels that are not current scanners are ignored. On an invalid row it
        returns ``(None, message)`` naming the row.
        """
        if not isinstance(submitted, dict):
            return None, "Scanner positions must map each scanner name to an `x` and `y` in metres, or `null`.\n\n"
        updates: dict[str, dict | None] = {}
        for label, raw in submitted.items():
            scanner = rows.get(label)
            if scanner is None:
                continue
            if (
                raw is None
                or raw == ""
                or (isinstance(raw, dict) and all(raw.get(k) in (None, "") for k in ("x", "y")))
            ):
                updates[scanner.address] = None
                continue
            try:
                xy = _POSITION_SCHEMA(raw)
            except vol.Invalid:
                return (
                    None,
                    f"The position for **{label}** must have a numeric `x` and `y` in metres, or be `null`.\n\n",
                )
            updates[scanner.address] = {"x": xy["x"], "y": xy["y"], "unique_id": scanner_unique_id(scanner)}
        return updates, ""

    @staticmethod
    def _positions_preview(rows: dict, placed: set[str]) -> str:
        """Markdown table of scanners (name, area, floor, placed) plus per-floor anchor counts and warnings."""
        table = "|Scanner|Area|Floor|Position|\n|---|---|---|---|\n"
        floors: dict[str, list[int]] = {}  # floor label: [placed, total]
        for label, scanner in sorted(
            rows.items(), key=lambda item: (str(getattr(item[1], "floor_name", None) or "~"), item[0].casefold())
        ):
            floor = getattr(scanner, "floor_name", None) or getattr(scanner, "floor_id", None) or "(no floor)"
            area = getattr(scanner, "area_name", None) or "(no area)"
            is_placed = scanner.address in placed
            table += f"|{label}|{area}|{floor}|{'placed' if is_placed else 'unplaced'}|\n"
            counts = floors.setdefault(floor, [0, 0])
            counts[0] += int(is_placed)
            counts[1] += 1
        summary = "\n"
        min_anchors = DEFAULT_PARAMS.min_anchors
        for floor, (n_placed, n_total) in sorted(floors.items()):
            summary += f"- **{floor}**: {n_placed} of {n_total} scanners placed."
            if n_placed < min_anchors:
                summary += (
                    f' <ha-icon icon="mdi:alert-outline"></ha-icon> Trilateration unavailable on floor {floor}'
                    f" (needs at least {min_anchors} placed scanners)."
                )
            summary += "\n"
        return table + summary

    async def async_step_room_shapes(self, user_input=None):
        """
        Draw rooms (areas) as outlines, for the Position area sensor (experimental).

        Pick an area to edit its outline in the next step (room_shape_edit),
        which returns here; edits are staged in the flow and listed in the
        preview (areas with and without a shape per floor, whether each has a
        scanner, and overlaps) until "Save and Close" saves them all at once.
        Saving merges: only edited rooms change, and an empty outline deletes
        a room's shape. The Area sensor is never affected.
        """
        if self._room_pending is None:
            saved = self.options.get(CONF_ROOM_POLYGONS) or {}
            self._room_pending = {
                str(area_id): dict(entry) for area_id, entry in saved.items() if isinstance(entry, dict)
            }
        if user_input is not None:
            if user_input.get(CONF_SAVE_AND_CLOSE):
                self.options[CONF_ROOM_POLYGONS] = self._room_pending
                return await self._update_options()
            if area_id := user_input.get(ROOM_AREA):
                self._room_editing = str(area_id)
                return await self.async_step_room_shape_edit()
        areas = self._room_areas()
        # Shapes whose area was deleted are listed too, so they can be removed.
        choices = {area_id: label for area_id, (label, _area) in areas.items()}
        choices.update((area_id, f"{area_id} (deleted area): shape") for area_id in self._orphan_rooms())
        notice, self._room_notice = self._room_notice, ""
        data_schema = {
            vol.Optional(ROOM_AREA): SelectSelector(
                SelectSelectorConfig(
                    options=[SelectOptionDict(value=area_id, label=label) for area_id, label in choices.items()],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(CONF_SAVE_AND_CLOSE, default=False): vol.Coerce(bool),
        }
        return self.async_show_form(
            step_id="room_shapes",
            data_schema=vol.Schema(data_schema),
            description_placeholders={
                "override": await self._layout_override(),
                "suffix": notice + self._rooms_preview(),
            },
        )

    async def async_step_room_shape_edit(self, user_input=None):
        """
        Enter one room's outline as ``x,y; x,y; ...`` corners in metres, or leave it empty to delete it.

        The floor defaults to the area's floor and is saved on the room only
        when it differs (an override); otherwise the room follows its area if
        the area is later moved to another floor. The outline must have at
        least 3 corners, finite numbers, a real area and no crossing edges;
        overlaps with other rooms on the floor are allowed but warned about.
        """
        if self._room_pending is None or self._room_editing is None:
            return await self.async_step_room_shapes()
        area_id = self._room_editing
        area = ar.async_get(self.hass).async_get_area(area_id)
        area_name = area.name if area is not None else area_id
        default_floor = area.floor_id if area is not None else None
        current = self._room_pending.get(area_id) or {}
        errors: dict[str, str] = {}
        text = format_points(current.get("points") or ())
        floor_id = current.get("floor_id") or default_floor
        detail = ""

        if user_input is not None:
            text = str(user_input.get(ROOM_POINTS) or "").strip()
            floor_id = user_input.get(ROOM_FLOOR) or default_floor
            if not text:
                if self._room_pending.pop(area_id, None) is not None:
                    self._room_notice = f"Removed the shape of **{area_name}** (not saved yet).\n\n"
                self._room_editing = None
                return await self.async_step_room_shapes()
            try:
                room = make_room(area_id, floor_id, parse_points(text))
            except PolygonError as err:
                errors[ROOM_POINTS] = err.code
                detail = f"Problem: `{err.detail}`\n\n" if err.detail and err.detail != err.code else ""
            else:
                if floor_id is None and fr.async_get(self.hass).async_list_floors():
                    errors[ROOM_FLOOR] = "room_floor_required"
                else:
                    self._room_pending[area_id] = {
                        "floor_id": None if floor_id == default_floor else floor_id,
                        "points": [[x, y] for x, y in room.points],
                    }
                    self._room_notice = (
                        f"Staged **{area_name}**: {len(room.points)} corners, {room.area:.1f} m² (not saved yet).\n\n"
                    )
                    self._room_editing = None
                    return await self.async_step_room_shapes()

        data_schema = {
            vol.Optional(ROOM_POINTS, description={"suggested_value": text}): TextSelector(
                TextSelectorConfig(multiline=True)
            ),
            vol.Optional(ROOM_FLOOR, description={"suggested_value": floor_id}): FloorSelector(FloorSelectorConfig()),
        }
        return self.async_show_form(
            step_id="room_shape_edit",
            data_schema=vol.Schema(data_schema),
            errors=errors,
            description_placeholders={"override": await self._layout_override(), "area": area_name, "suffix": detail},
        )

    def _room_areas(self) -> dict[str, tuple[str, object]]:
        """``{area_id: (dropdown label, area)}`` for every HA area, by floor then name."""
        floors = fr.async_get(self.hass)
        pending = self._room_pending or {}
        with_scanner = self._scanner_area_ids()
        out: dict[str, tuple[str, object]] = {}
        for area in sorted(
            ar.async_get(self.hass).async_list_areas(),
            key=lambda a: (self._floor_label(floors, a.floor_id), a.name.casefold()),
        ):
            tags = ["shape" if area.id in pending else "no shape"]
            if area.id not in with_scanner:
                tags.append("no scanner")
            out[area.id] = (f"{area.name} ({self._floor_label(floors, area.floor_id)}): {', '.join(tags)}", area)
        return out

    def _orphan_rooms(self) -> list[str]:
        """Area ids with a (staged) shape whose area no longer exists, sorted."""
        existing = {area.id for area in ar.async_get(self.hass).async_list_areas()}
        return sorted(area_id for area_id in (self._room_pending or {}) if area_id not in existing)

    @staticmethod
    def _floor_label(floors, floor_id: str | None) -> str:
        if floor_id is None:
            return "no floor"
        floor = floors.async_get_floor(floor_id)
        return floor.name if floor is not None else floor_id

    def _scanner_area_ids(self) -> set[str]:
        return {area_id for scanner in self._current_scanners() if (area_id := getattr(scanner, "area_id", None))}

    def _rooms_preview(self) -> str:
        """
        Markdown: per floor, the areas with and without a shape and whether each has a scanner, then warnings.

        Warnings: rooms overlapping another room on the same floor, shapes of
        areas that no longer exist, and trilateration being off.
        """
        pending = self._room_pending or {}
        areas = {area_id: area for area_id, (_label, area) in self._room_areas().items()}
        floors = fr.async_get(self.hass)
        with_scanner = self._scanner_area_ids()
        rooms = {}
        for area_id, entry in pending.items():
            area = areas.get(area_id)
            floor_id = entry.get("floor_id") or (area.floor_id if area is not None else None)
            try:
                rooms[area_id] = make_room(area_id, floor_id, entry.get("points") or ())
            except (PolygonError, TypeError):
                continue
        by_floor: dict[str, list[str]] = {}
        for area_id, area in areas.items():
            floor_id = pending.get(area_id, {}).get("floor_id") or area.floor_id
            by_floor.setdefault(self._floor_label(floors, floor_id), []).append(area_id)
        lines = []
        for floor_label, area_ids in sorted(by_floor.items()):
            drawn = [a for a in area_ids if a in rooms]
            lines.append(f"**{floor_label}**: {len(drawn)} of {len(area_ids)} areas have a shape.\n")
            lines.append("|Area|Shape|Scanner|\n|---|---|---|")
            for area_id in sorted(area_ids, key=lambda a: areas[a].name.casefold()):
                room = rooms.get(area_id)
                shape = f"{len(room.points)} corners, {room.area:.1f} m²" if room is not None else "none"
                if room is not None and room.floor_id != areas[area_id].floor_id:
                    area_floor = self._floor_label(floors, areas[area_id].floor_id)
                    shape += f" (floor set on the shape; the area is on {area_floor})"
                scanner = "yes" if area_id in with_scanner else "no"
                lines.append(f"|{areas[area_id].name}|{shape}|{scanner}|")
            lines.append("")
        warnings = []
        for area_id, room in sorted(rooms.items()):
            name = areas[area_id].name if area_id in areas else area_id
            for other_id, shared in sorted(overlapping(room, rooms.values()).items()):
                if other_id > area_id:
                    other = areas[other_id].name if other_id in areas else other_id
                    warnings.append(f"**{name}** overlaps **{other}** by about {shared:.1f} m².")
            if area_id not in areas:
                warnings.append(
                    f"The shape for area `{area_id}` belongs to an area that no longer exists, so it is not used."
                    " Pick it in the list and clear its outline to remove it."
                )
        if rooms and not self.options.get(CONF_TRILAT_ENABLED, DEFAULT_TRILAT_ENABLED):
            warnings.append("Trilateration is off, so the Position area sensors are not created.")
        if warnings:
            lines.append("")
            lines.extend(f'- <ha-icon icon="mdi:alert-outline"></ha-icon> {warning}' for warning in warnings)
        return "\n".join(lines) + "\n"

    def _current_scanners(self) -> list:
        """Return the current scanner devices (those in the coordinator's scanner list)."""
        return [
            device for address in self.coordinator.scanner_list if (device := self.coordinator.devices.get(address))
        ]

    def _parse_rssi_offsets(self, submitted) -> dict[str, float | int] | None:
        """
        Validate the submitted {scanner name: offset} rows for the current scanners.

        Returns the offsets clipped to +/-127 (fixes #497), keyed by scanner name, or
        None if the submission is not a mapping or any current scanner's value is not
        a finite number. Rows for names that are not current scanners are ignored, and
        scanners without a row are simply absent.
        """
        if not isinstance(submitted, dict):
            return None
        names = {device.name for device in self._current_scanners()}
        offsets: dict[str, float | int] = {}
        for name, raw in submitted.items():
            if name not in names:
                continue
            if isinstance(raw, bool):
                return None
            try:
                val = float(raw)
            except (TypeError, ValueError, OverflowError):
                return None
            if not math.isfinite(val):
                return None
            val = max(min(val, 127), -127)
            offsets[name] = int(val) if val.is_integer() else val
        return offsets

    def _save_rssi_offsets(self, offsets_by_name: dict[str, float | int]) -> None:
        """
        Merge validated offsets into self.options, keyed by scanner address.

        Offsets for scanners that are offline or have no row are kept. A scanner's
        offset saved under an older address is re-keyed to its current address, and
        the scanner's unique_id is recorded in CONF_SCANNER_IDENTITIES so the offset
        can be found again if the address changes later.
        """
        scanners = self._current_scanners()
        updates = {
            device.address: offsets_by_name[device.name] for device in scanners if device.name in offsets_by_name
        }
        merged, identities = merge_scanner_values(
            self.options.get(CONF_RSSI_OFFSETS) or {},
            updates,
            scanners,
            unique_ids=self.options.get(CONF_SCANNER_IDENTITIES) or {},
        )
        self.options.update({CONF_RSSI_OFFSETS: merged, CONF_SCANNER_IDENTITIES: identities})

    def _scanner_addresses_by_name(self) -> list[str]:
        """Return the scanner addresses, sorted (case-insensitively) by scanner name."""
        return sorted(
            self.coordinator.scanner_list,
            key=lambda address: str(self.coordinator.devices[address].name).casefold(),
        )

    def _get_bermuda_device_from_registry(self, registry_id: str) -> BermudaDevice | None:
        """
        Given a device registry device id, return the associated MAC address.

        Returns None if the id can not be resolved to a mac.
        """
        devreg = dr.async_get(self.hass)
        device = devreg.async_get(registry_id)
        device_address = None
        if device is not None:
            for connection in device.connections:
                if connection[0] in {
                    DOMAIN_PRIVATE_BLE_DEVICE,
                    dr.CONNECTION_BLUETOOTH,
                    "ibeacon",
                }:
                    device_address = connection[1]
                    break
            if device_address is not None:
                return self.coordinator.devices[device_address.lower()]
        # We couldn't match the HA device id to a bermuda device mac.
        return None

    async def _update_options(self):
        """Update config entry options."""
        return self.async_create_entry(title=NAME, data=self.options)
