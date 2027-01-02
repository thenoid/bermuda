"""Constants for Bermuda BLE Trilateration."""

# Base component constants
from __future__ import annotations

import logging
from enum import Enum
from typing import Final

from homeassistant.const import Platform

from . import geo
from .log_spam_less import BermudaLogSpamLess

NAME = "Bermuda BLE Trilateration"
DOMAIN = "bermuda"
DOMAIN_DATA = f"{DOMAIN}_data"
# Version gets updated by github workflow during release.
# The version in the repository should always be 0.0.0 to reflect
# that the component has been checked out from git, not pulled from
# an officially built release. HACS will use the git tag (or the zip file,
# either way it works).
VERSION = "0.0.0"

ATTRIBUTION = "Data provided by http://jsonplaceholder.typicode.com/"
ISSUE_URL = "https://github.com/agittins/bermuda/issues"
PROJECT_URL = "https://github.com/agittins/bermuda"

# Icons
ICON = "mdi:format-quote-close"
ICON_DEFAULT_AREA: Final = "mdi:land-plots-marker"
ICON_DEFAULT_FLOOR: Final = "mdi:selection-marker"  # "mdi:floor-plan"
# Issue/repair translation keys. If you change these you MUST also update the key in the translations/xx.json files.
REPAIR_SCANNER_WITHOUT_AREA = "scanner_without_area"

# Device classes
BINARY_SENSOR_DEVICE_CLASS = "connectivity"

# Platforms
PLATFORMS = [
    Platform.SENSOR,
    Platform.DEVICE_TRACKER,
    Platform.NUMBER,
    # Platform.BUTTON,
    # Platform.SWITCH,
    # Platform.BINARY_SENSOR
]

# Should probably retreive this from the component, but it's in "DOMAIN" *shrug*
DOMAIN_PRIVATE_BLE_DEVICE = "private_ble_device"

# Signal names we are using:
SIGNAL_DEVICE_NEW = f"{DOMAIN}-device-new"
SIGNAL_SCANNERS_CHANGED = f"{DOMAIN}-scanners-changed"
SIGNAL_ROOMS_AVAILABLE = f"{DOMAIN}-rooms-available"
# The saved scanner positions or room shapes changed without an entry reload.
SIGNAL_LAYOUT_CHANGED = f"{DOMAIN}-layout-changed"

UPDATE_INTERVAL = 1.05  # Seconds between bluetooth data processing cycles
# Note: this is separate from the CONF_UPDATE_INTERVAL which allows the
# user to indicate how often sensors should update. We need to check bluetooth
# stats often to get good responsiveness for beacon approaches and to make
# the smoothing algo's easier. But sensor updates should bear in mind how
# much data it generates for databases and browser traffic.

LOGSPAM_INTERVAL = 22
# Some warnings, like not having an area assigned to a scanner, are important for
# users to see and act on, but we don't want to spam them on every update. This
# value in seconds is how long we wait between emitting a particular error message
# when encountering it - primarily for our update loop.

DISTANCE_TIMEOUT = 30  # seconds to wait before marking a sensor distance measurement
# as unknown/none/stale/away. Separate from device_tracker.
DISTANCE_INFINITE = 999  # arbitrary distance for infinite/unknown rssi range

AREA_MAX_AD_AGE: Final = max(DISTANCE_TIMEOUT / 3, UPDATE_INTERVAL * 2)
# Adverts older than this can not win an area contest.

# Beacon-handling constants. Source devices are tracked by MAC-address and are the
# originators of beacon-like data. We then create a "meta-device" for the beacon's
# uuid. Other non-static-mac protocols should use this method as well, by adding their
# own BEACON_ types.
METADEVICE_TYPE_IBEACON_SOURCE: Final = "beacon source"  # The source-device sending a beacon packet (MAC-tracked)
METADEVICE_IBEACON_DEVICE: Final = "beacon device"  # The meta-device created to track the beacon
METADEVICE_TYPE_PRIVATE_BLE_SOURCE: Final = "private_ble_src"  # current (random) MAC of a private ble device
METADEVICE_PRIVATE_BLE_DEVICE: Final = "private_ble_device"  # meta-device create to track private ble device

METADEVICE_SOURCETYPES: Final = {METADEVICE_TYPE_IBEACON_SOURCE, METADEVICE_TYPE_PRIVATE_BLE_SOURCE}
METADEVICE_DEVICETYPES: Final = {METADEVICE_IBEACON_DEVICE, METADEVICE_PRIVATE_BLE_DEVICE}

# Bluetooth Device Address Type - classify MAC addresses
BDADDR_TYPE_UNKNOWN: Final = "bd_addr_type_unknown"  # uninitialised
BDADDR_TYPE_OTHER: Final = "bd_addr_other"  # Default 48bit MAC
BDADDR_TYPE_RANDOM_RESOLVABLE: Final = "bd_addr_random_resolvable"
BDADDR_TYPE_RANDOM_UNRESOLVABLE: Final = "bd_addr_random_unresolvable"
BDADDR_TYPE_RANDOM_STATIC: Final = "bd_addr_random_static"
BDADDR_TYPE_NOT_MAC48: Final = "bd_addr_not_mac48"
# Non-bluetooth address types - for our metadevice entries
ADDR_TYPE_IBEACON: Final = "addr_type_ibeacon"
ADDR_TYPE_PRIVATE_BLE_DEVICE: Final = "addr_type_private_ble_device"


class IrkTypes(Enum):
    """
    Enum of IRK Types.

    Values used to mark if a device matches a known IRK, or is yet to be checked.
    Since IRK's are 16-bytes (128bits) long and the spec requires that IRKs be validated
    against https://doi.org/10.6028/NIST.SP.800-22r1a we can be confident that our use of
    some short ints must not be capable of matching any valid IRK as they would fail
    most of the required tests (such as longest run of ones)

    If the irk field does not match any of these values, then it is a valid IRK.
    """

    ADRESS_NOT_EVALUATED = bytes.fromhex("0000")  # default
    NOT_RESOLVABLE_ADDRESS = bytes.fromhex("0001")  # address is not a resolvable private address.
    NO_KNOWN_IRK_MATCH = bytes.fromhex("0002")  # none of the known keys match this address.

    @classmethod
    def unresolved(cls) -> list[bytes]:
        return [bytes(k.value) for k in IrkTypes.__members__.values()]


# Device entry pruning. Letting the gathered list of devices grow forever makes the
# processing loop slower. It doesn't seem to have as much impact on memory, but it
# would certainly use up more, and gets worse in high "traffic" areas.
#
# Pruning ignores tracked devices (ie, ones we keep sensors for) and scanners. It also
# avoids pruning the most recent IRK for a known private device.
#
# IRK devices typically change their MAC every 15 minutes, so 96 addresses/day.
#
# Accoring to the backend comments, BlueZ times out adverts at 180 seconds, and HA
# expires adverts at 195 seconds to avoid churning.
#
PRUNE_MAX_COUNT = 1000  # How many device entries to allow at maximum
PRUNE_TIME_INTERVAL = 180  # Every 3m, prune stale devices
# ### Note about timeouts: Bluez and HABT cache for 180 or 195 seconds. Setting
# timeouts below that may result in prune/create/prune churn, but as long as
# we only re-create *fresh* devices the risk is low.
PRUNE_TIME_DEFAULT = 86400  # Max age of regular device entries (1day)
PRUNE_TIME_UNKNOWN_IRK = 240  # Resolvable Private addresses change often, prune regularly.
# see Bluetooth Core Spec, Vol3, Part C, Appendix A, Table A.1: Defined GAP timers
PRUNE_TIME_KNOWN_IRK: Final[int] = 16 * 60  # spec "recommends" 15 min max address age. Round up to 16 :-)

PRUNE_TIME_REDACTIONS: Final[int] = 10 * 60  # when to discard redaction data

SAVEOUT_COOLDOWN = 10  # seconds to delay before re-trying config entry save.

DOCS = {}


HIST_KEEP_COUNT = 10  # How many old timestamps, rssi, etc to keep for each device/scanner pairing.

# Config entry DATA entries

CONFDATA_SCANNERS = "scanners"
DOCS[CONFDATA_SCANNERS] = "Persisted set of known scanners (proxies)"

# Configuration and options

CONF_DEVICES = "configured_devices"
DOCS[CONF_DEVICES] = "Identifies which bluetooth devices we wish to expose"

CONF_SCANNERS = "configured_scanners"


CONF_MAX_RADIUS, DEFAULT_MAX_RADIUS = "max_area_radius", 20
DOCS[CONF_MAX_RADIUS] = "For simple area-detection, max radius from receiver"

CONF_MAX_VELOCITY, DEFAULT_MAX_VELOCITY = "max_velocity", 3
DOCS[CONF_MAX_VELOCITY] = (
    "In metres per second - ignore readings that imply movement away faster than",
    "this limit. 3m/s (10km/h) is good.",  # fmt: skip
)

CONF_DEVTRACK_TIMEOUT, DEFAULT_DEVTRACK_TIMEOUT = "devtracker_nothome_timeout", 30
DOCS[CONF_DEVTRACK_TIMEOUT] = "Timeout in seconds for setting devices as `Not Home` / `Away`."  # fmt: skip

CONF_ATTENUATION, DEFAULT_ATTENUATION = "attenuation", 3
DOCS[CONF_ATTENUATION] = "Factor for environmental signal attenuation."
CONF_REF_POWER, DEFAULT_REF_POWER = "ref_power", -55.0
DOCS[CONF_REF_POWER] = "Default RSSI for signal at 1 metre."

CONF_SAVE_AND_CLOSE = "save_and_close"
CONF_SCANNER_INFO = "scanner_info"
CONF_RSSI_OFFSETS = "rssi_offsets"
# {scanner address: scanner unique_id}, saved alongside CONF_RSSI_OFFSETS so an
# offset still finds its scanner after the scanner's address changes (eg ESPHome
# 2025.3 switching from the WiFi MAC to the BLE MAC). See scanner_identity.py.
CONF_SCANNER_IDENTITIES = "scanner_identities"

CONF_FLOOR_VOTE, DEFAULT_FLOOR_VOTE = "floor_vote", False
DOCS[CONF_FLOOR_VOTE] = (
    "Choose the floor first, from how well each floor's group of scanners hears"
    " the device, then pick the area among that floor's scanners. See area_selection.py."
)

CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL = "update_interval", 10
DOCS[CONF_UPDATE_INTERVAL] = (
    "Maximum time between sensor updates in seconds. Smaller intervals",
    "means more data, bigger database.",  # fmt: skip
)

CONF_SMOOTHING_SAMPLES, DEFAULT_SMOOTHING_SAMPLES = "smoothing_samples", 20
DOCS[CONF_SMOOTHING_SAMPLES] = (
    "How many samples to average distance smoothing. Bigger numbers"
    " make for slower distance increases. 10 or 20 seems good."
)

# Trilateration (experimental, opt-in). See TRILATERATION_PLAN.md and positioning.py.
CONF_TRILAT_ENABLED, DEFAULT_TRILAT_ENABLED = "trilat_enabled", False
DOCS[CONF_TRILAT_ENABLED] = "Estimate an x/y position for tracked devices from placed scanners (experimental)."
CONF_MAP_PANEL, DEFAULT_MAP_PANEL = "map_panel", False
DOCS[CONF_MAP_PANEL] = "Show Bermuda map in the sidebar for administrators when trilateration is enabled."
CONF_LAYOUT_SOURCE: Final = "layout_source"
DEFAULT_LAYOUT_SOURCE: Final = "manual"
LAYOUT_SOURCE_NEONPLAN: Final = "neonplan"
DOCS[CONF_LAYOUT_SOURCE] = "Source of scanner positions and room outlines, manual or NeonPlan 3D."
CONF_NEONPLAN_PLAN, DEFAULT_NEONPLAN_PLAN = "neonplan_plan", "main"
DOCS[CONF_NEONPLAN_PLAN] = "The plan id to read when NeonPlan 3D supplies the layout."
CONF_NEONPLAN_OWNED = "neonplan_owned"
# Keyed exactly as the two saved mappings, so a sync can remove just the rows it supplied.
DOCS[CONF_NEONPLAN_OWNED] = "Scanner position keys and room area ids managed by NeonPlan 3D."

CONF_SCANNER_POSITIONS = "scanner_positions"
# {scanner address: {"x": metres, "y": metres, "unique_id": scanner unique_id}}, in one
# global frame for all floors. The unique_id lets a position follow its scanner after
# the scanner's address changes, see scanner_identity.py.
DOCS[CONF_SCANNER_POSITIONS] = "Per-scanner x/y coordinates in metres, keyed by scanner address."

CONF_ROOM_POLYGONS = "room_polygons"
# {area_id: {"floor_id": floor id or None, "points": [[x, y], ...]}}: each room's outline in
# metres, in the same frame as CONF_SCANNER_POSITIONS. Drives the (separate, disabled by
# default) Position area sensor; it never changes the Area sensor. See rooms.py.
DOCS[CONF_ROOM_POLYGONS] = "Per-area room outlines (metres), for the Position area sensor."

# Trilateration tuning. Module constants rather than options, to keep the support surface small.
# The solver's own tunables (anchor minimums, when to try least squares, sigma0, the
# warm-start age and the display EMA) live in trilateration.SolverParams / DEFAULT_PARAMS,
# the one set the live pipeline, the calibration and scripts/trilat_eval.py all use.
# These are the ones for collecting ranges and publishing the result.
TRILAT_MAX_AD_AGE: Final = 6.0  # s. Must stay above the ~3 s synthetic age of USB/BlueZ stamps.
TRILAT_MIN_HISTORY: Final = 3  # adverts with fewer smoothed samples than this are down-weighted
TRILAT_DEADBAND_M: Final = 0.5  # m. Minimum move for the position entity to publish
TRILAT_STALE_AFTER: Final = float(DISTANCE_TIMEOUT)  # s without a fresh solve before status is "stale"
TRILAT_STEP_WARN: Final = 0.05  # s. Warn if one cycle's position step takes longer than this

# Position history (opt-in, off by default). See history.py and docs/trilateration-walkthrough.md.
CONF_HISTORY_BACKEND = "history_backend"
HISTORY_BACKEND_OFF: Final = "off"
HISTORY_BACKEND_SQLITE: Final = "sqlite"
HISTORY_BACKEND_INFLUXDB: Final = "influxdb"
HISTORY_BACKENDS: Final = (HISTORY_BACKEND_OFF, HISTORY_BACKEND_SQLITE, HISTORY_BACKEND_INFLUXDB)
DEFAULT_HISTORY_BACKEND = HISTORY_BACKEND_OFF
DOCS[CONF_HISTORY_BACKEND] = "Where to record estimated positions and raw ranges: off, an SQLite file or InfluxDB."
# Device addresses to record. Empty (the default) records no device: with hundreds of
# devices, recording everything would reach the size cap within days.
CONF_HISTORY_DEVICES = "history_devices"
DOCS[CONF_HISTORY_DEVICES] = "Devices whose positions are recorded to the position history."
CONF_HISTORY_RETENTION_DAYS, DEFAULT_HISTORY_RETENTION_DAYS = "history_retention_days", 7
DOCS[CONF_HISTORY_RETENTION_DAYS] = "SQLite history: samples older than this many days are deleted."
# The file goes into every Home Assistant backup, so the default cap is modest.
CONF_HISTORY_MAX_SIZE_MB, DEFAULT_HISTORY_MAX_SIZE_MB = "history_max_size_mb", 256
HISTORY_MAX_SIZE_MB_MIN, HISTORY_MAX_SIZE_MB_MAX = 10, 10_240  # the options form's bounds
DOCS[CONF_HISTORY_MAX_SIZE_MB] = "SQLite history: the oldest samples are deleted once the file reaches this size."
CONF_HISTORY_INFLUX_URL = "history_influx_url"
CONF_HISTORY_INFLUX_ORG = "history_influx_org"
CONF_HISTORY_INFLUX_BUCKET = "history_influx_bucket"
CONF_HISTORY_INFLUX_TOKEN = "history_influx_token"  # noqa: S105 - the option's name, not a secret
CONF_HISTORY_INFLUX_VERIFY_SSL, DEFAULT_HISTORY_INFLUX_VERIFY_SSL = "history_influx_verify_ssl", True
# A checkbox of the options form only (never saved): remove the saved token.
CONF_HISTORY_INFLUX_CLEAR_TOKEN = "history_influx_clear_token"  # noqa: S105 - a field name, not a secret
DOCS[CONF_HISTORY_INFLUX_URL] = "InfluxDB (v2 write API) base URL, eg http://influxdb.local:8086."
# Option keys whose values must never be logged or dumped.
HISTORY_SECRET_KEYS: Final = (CONF_HISTORY_INFLUX_TOKEN,)

# Map output (opt-in, off by default): a separate latitude/longitude device_tracker per
# device, fed by trilateration. See geo.py for the frame conventions and device_tracker.py.
CONF_GEO_ENABLED, DEFAULT_GEO_ENABLED = "geo_enabled", False
DOCS[CONF_GEO_ENABLED] = "Also publish each estimated position as latitude/longitude, for HA's map (experimental)."
# Latitude/longitude of the frame's (0, 0). Unset (None, the default) uses HA's home location.
CONF_GEO_LATITUDE = "geo_latitude"
CONF_GEO_LONGITUDE = "geo_longitude"
CONF_GEO_ROTATION, DEFAULT_GEO_ROTATION = "geo_rotation", geo.DEFAULT_ROTATION
DOCS[CONF_GEO_ROTATION] = "Compass bearing of 'up' on the floorplan, in degrees clockwise from true north."
CONF_GEO_Y_DOWN, DEFAULT_GEO_Y_DOWN = "geo_y_down", geo.DEFAULT_Y_DOWN
DOCS[CONF_GEO_Y_DOWN] = "True if y grows down the floorplan (image-style), False if it grows up."
# Option keys that locate the home or describe its layout (the map anchor is the home's
# GPS position). Masked in redacted dumps and diagnostics: redact_data() leaves numbers alone.
LOCATION_OPTION_KEYS: Final = (
    CONF_GEO_LATITUDE,
    CONF_GEO_LONGITUDE,
    CONF_SCANNER_POSITIONS,
    CONF_ROOM_POLYGONS,
    CONF_NEONPLAN_OWNED,
)
# Option keys that earlier builds saved but nothing reads any more. The coordinator's
# whitelist already ignores them; the options flow drops them, so the next save removes them.
# geo_scale: positions are always metres (the solver needs them in metres), so a map scale
# other than 1 could only ever be wrong.
RETIRED_OPTION_KEYS: Final = ("geo_scale",)
# The InfluxDB server's address, organisation (often an email address or a name) and bucket.
# Not secrets, but masked in redacted dumps and diagnostics too: those get posted publicly.
HISTORY_SERVER_KEYS: Final = (CONF_HISTORY_INFLUX_URL, CONF_HISTORY_INFLUX_ORG, CONF_HISTORY_INFLUX_BUCKET)
# Every option key a redacted dump or the diagnostics masks (the secrets are masked always).
REDACTED_OPTION_KEYS: Final = LOCATION_OPTION_KEYS + HISTORY_SERVER_KEYS

# Defaults
DEFAULT_NAME = DOMAIN

_LOGGER: logging.Logger = logging.getLogger(__package__)
_LOGGER_SPAM_LESS = BermudaLogSpamLess(_LOGGER, LOGSPAM_INTERVAL)


STARTUP_MESSAGE = f"""
-------------------------------------------------------------------
{NAME}
Version: {VERSION}
This is a custom integration!
If you have any issues with this you need to open an issue here:
{ISSUE_URL}
-------------------------------------------------------------------
"""
