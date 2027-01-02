"""Position history wired into Bermuda: options, the update loop, record_marker, the options step and secrets."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import voluptuous as vol
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import floor_registry as fr
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMockResponse

from custom_components.bermuda import backup as bermuda_backup
from custom_components.bermuda import history, history_wiring, positioning
from custom_components.bermuda.config_flow import BermudaOptionsFlowHandler
from custom_components.bermuda.const import (
    ADDR_TYPE_PRIVATE_BLE_DEVICE,
    CONF_GEO_ENABLED,
    CONF_GEO_LATITUDE,
    CONF_GEO_LONGITUDE,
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
    CONF_ROOM_POLYGONS,
    CONF_SCANNER_POSITIONS,
    CONF_TRILAT_ENABLED,
    DOMAIN,
    NAME,
)
from custom_components.bermuda.coordinator import BermudaDataUpdateCoordinator
from custom_components.bermuda.diagnostics import async_get_config_entry_diagnostics
from custom_components.bermuda.coordinator import HISTORY_IDLE_GRACE
from custom_components.bermuda.history import HistoryDataError, PositionHistoryRecorder, RangeObs, SqliteHistoryBackend
from custom_components.bermuda.history_influx import (
    ERROR_BUCKET_REQUIRED,
    ERROR_ORG_REQUIRED,
    ERROR_REDIRECT,
    ERROR_TOKEN_NEW_SERVER,
    ERROR_TOKEN_REQUIRED,
    ERROR_URL_CREDENTIALS,
    InfluxHistoryBackend,
)

from . import test_positioning as tp
from .const import MOCK_CONFIG
from .test_history import T0, FakeBackend, _sample

TRACKED = "11:22:33:44:55:66"
OTHER = "11:22:33:44:55:77"
TOKEN = "tok-5ecret-abc123"  # noqa: S105 - a test value
INFLUX_URL = "http://influx.test:8086"
INFLUX_WRITE = f"{INFLUX_URL}/api/v2/write"
INFLUX_OPTIONS = {
    CONF_HISTORY_BACKEND: "influxdb",
    CONF_HISTORY_DEVICES: [TRACKED.upper()],
    CONF_HISTORY_INFLUX_URL: INFLUX_URL,
    CONF_HISTORY_INFLUX_ORG: "home",
    CONF_HISTORY_INFLUX_BUCKET: "bermuda",
    CONF_HISTORY_INFLUX_TOKEN: TOKEN,
    CONF_HISTORY_INFLUX_VERIFY_SSL: False,
}
CORNERS = {
    "aa:00:00:00:00:01": (0.0, 0.0),
    "aa:00:00:00:00:02": (10.0, 0.0),
    "aa:00:00:00:00:03": (10.0, 8.0),
    "aa:00:00:00:00:04": (0.0, 8.0),
}
POSITIONS = {address: {"x": x, "y": y, "unique_id": address} for address, (x, y) in CORNERS.items()}


async def _setup(hass: HomeAssistant, options: dict | None = None):
    entry = MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG, options=options or {}, entry_id="test", title=NAME)
    entry.add_to_hass(hass)
    await async_setup_component(hass, DOMAIN, {})
    return entry, entry.runtime_data.coordinator


@pytest.fixture
def sqlite_path(tmp_path):
    """Send the SQLite history file to a temporary folder."""
    path = tmp_path / "bermuda" / "position_history.sqlite"
    with patch("custom_components.bermuda.history.default_sqlite_path", return_value=str(path)):
        yield path


def _rows(path, sql):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


async def _start_fake(hass, coordinator) -> FakeBackend:
    """Start the coordinator's history with an in-memory backend."""
    backend = FakeBackend()
    recorder = PositionHistoryRecorder(
        hass, backend, devices=history_wiring.history_devices(coordinator.options), flush_interval=999.0
    )
    with patch.object(history_wiring, "build_recorder", return_value=recorder):
        assert await coordinator.async_start_history()
    return backend


# ---------------------------------------------------------------------------- options


async def test_history_options_reach_the_coordinator(hass: HomeAssistant):
    """The options whitelist must not silently drop any history key."""
    options = INFLUX_OPTIONS | {CONF_HISTORY_RETENTION_DAYS: 3, CONF_HISTORY_MAX_SIZE_MB: 50}
    _entry, coordinator = await _setup(hass, options)
    for key, value in options.items():
        assert coordinator.options[key] == value, key
    assert coordinator._history_devices == {TRACKED}
    # InfluxDB starts without a request: the options flow already checked it.
    assert isinstance(coordinator.history_recorder.backend, InfluxHistoryBackend)
    assert coordinator.history_recorder.running


async def test_history_defaults_off_and_nothing_started(hass: HomeAssistant):
    _entry, coordinator = await _setup(hass)
    assert coordinator.options[CONF_HISTORY_BACKEND] == "off"
    assert coordinator.options[CONF_HISTORY_DEVICES] == []
    assert coordinator.options[CONF_HISTORY_RETENTION_DAYS] == 7
    assert coordinator.options[CONF_HISTORY_MAX_SIZE_MB] == 256
    assert coordinator.options[CONF_HISTORY_INFLUX_VERIFY_SSL] is True
    assert coordinator.history_recorder is None
    assert not await coordinator.async_start_history()
    assert coordinator.history_diagnostics() == {"backend": "off", "devices": 0, "running": False}


async def test_influx_without_token_stays_off(hass: HomeAssistant, caplog):
    _entry, coordinator = await _setup(hass, INFLUX_OPTIONS | {CONF_HISTORY_INFLUX_TOKEN: ""})
    assert coordinator.history_recorder is None
    assert "token is missing" in caplog.text


async def test_update_cycle_records_only_with_a_recorder(hass: HomeAssistant):
    """Cheap when off: the update loop does not even call the history step."""
    _entry, coordinator = await _setup(hass, {CONF_TRILAT_ENABLED: True, CONF_SCANNER_POSITIONS: POSITIONS})
    coordinator._waitingfor_load_manufacturer_ids = False
    coordinator._scanner_init_pending = False
    coordinator._trilat_anchors = {"aa:00:00:00:00:01": object()}

    def cycle():
        with (
            patch.object(coordinator, "_refresh_areas_by_min_distance"),
            patch.object(coordinator, "_refresh_positions"),
            patch.object(coordinator, "_refresh_trilat_anchors"),
            patch.object(coordinator, "_record_history_samples") as record,
        ):
            coordinator._async_update_data_internal()
        return record

    assert not cycle().called
    coordinator.history_recorder = object()  # any recorder
    record = cycle()
    record.assert_called_once()
    coordinator.history_recorder = None


# ---------------------------------------------------------------------------- samples and layout


def _add_scanner(coordinator, address, floor_id="ground"):
    scanner = coordinator._get_or_create_device(address)
    scanner._is_scanner = True
    scanner._is_remote_scanner = True
    scanner.name = f"Proxy {address[-2:]}"
    scanner.floor_id = floor_id
    coordinator._scanner_list.add(address)
    coordinator._scanners.add(scanner)
    return scanner


def _give_adverts(coordinator, address, point, scanners, stamp):
    device = coordinator._get_or_create_device(address)
    device.create_sensor = True
    for scanner in scanners:
        distance = math.dist(point, CORNERS[scanner.address])
        device.adverts[(address, scanner.address)] = SimpleNamespace(
            scanner_address=scanner.address,
            device_address=address,
            scanner_device=scanner,
            stamp=stamp,
            rssi_distance=distance,
            rssi=-65.0,
            hist_distance=[distance / 2, distance * 2],  # geometric mean: the distance itself
            hist_distance_by_interval=[distance] * 5,
        )
    device.area_advert = device.adverts[(address, scanners[0].address)]
    return device


async def test_samples_only_for_chosen_devices_with_fresh_fixes(hass: HomeAssistant):
    _entry, coordinator = await _setup(
        hass, {CONF_TRILAT_ENABLED: True, CONF_SCANNER_POSITIONS: POSITIONS, CONF_HISTORY_DEVICES: [TRACKED.upper()]}
    )
    scanners = [_add_scanner(coordinator, address) for address in CORNERS]
    coordinator._refresh_trilat_anchors()
    backend = await _start_fake(hass, coordinator)
    recorder = coordinator.history_recorder

    now = 5000.0
    tracked = _give_adverts(coordinator, TRACKED, (4.0, 3.0), scanners, now - 0.5)
    _give_adverts(coordinator, OTHER, (6.0, 3.0), scanners, now - 0.5)  # has a fix, but is not chosen
    coordinator._refresh_positions(now)
    assert tracked.position_stamp == now
    with patch("custom_components.bermuda.coordinator.time.time", return_value=T0):
        coordinator._record_history_samples(now)
    assert recorder.buffered == 1

    # No new advert: no new solve, so nothing new is offered even after the recorder's interval.
    coordinator._refresh_positions(now + 40)
    with patch("custom_components.bermuda.coordinator.time.time", return_value=T0 + 40):
        coordinator._record_history_samples(now + 40)
    assert recorder.buffered == 1

    await recorder.async_flush()
    (sample,) = backend.written
    assert sample.ts == T0
    assert sample.device_address == TRACKED
    assert sample.floor_id == "ground"
    assert sample.status == "ok"
    assert sample.anchors == 4
    assert math.dist((sample.x, sample.y), (4.0, 3.0)) < 3.0
    assert {r.scanner_address for r in sample.ranges} == set(CORNERS)
    for r in sample.ranges:
        assert isinstance(r, RangeObs)
        assert r.rssi == -65.0
        assert r.age_s == 0.5
        assert r.weight_mult == 1.0
        assert r.hist_distance_m == pytest.approx(r.distance_m)
    await coordinator.async_stop_history()
    assert backend.stopped


async def test_no_devices_chosen_records_nothing(hass: HomeAssistant, caplog):
    _entry, coordinator = await _setup(hass, {CONF_TRILAT_ENABLED: True, CONF_SCANNER_POSITIONS: POSITIONS})
    scanners = [_add_scanner(coordinator, address) for address in CORNERS]
    coordinator._refresh_trilat_anchors()
    with caplog.at_level(logging.INFO):
        await _start_fake(hass, coordinator)
    assert "no devices are chosen" in caplog.text
    _give_adverts(coordinator, TRACKED, (4.0, 3.0), scanners, 99.5)
    coordinator._refresh_positions(100.0)
    coordinator._record_history_samples(100.0)
    assert coordinator.history_recorder.buffered == 0
    await coordinator.async_stop_history()


def _idle_cycle(coordinator, nowstamp):
    """One update cycle with the expensive steps stubbed out."""
    with (
        patch.object(coordinator, "_refresh_areas_by_min_distance"),
        patch.object(coordinator, "_refresh_positions"),
        patch.object(coordinator, "_refresh_trilat_anchors"),
        patch("custom_components.bermuda.coordinator.monotonic_time_coarse", return_value=nowstamp),
    ):
        coordinator._async_update_data_internal()


def _idle_warnings(caplog):
    return [r for r in caplog.records if r.levelno == logging.WARNING and "no positions are recorded" in r.message]


async def test_history_warns_once_when_trilateration_is_off(hass: HomeAssistant, caplog):
    _entry, coordinator = await _setup(hass, {CONF_HISTORY_DEVICES: [TRACKED.upper()]})
    coordinator._waitingfor_load_manufacturer_ids = False
    coordinator._scanner_init_pending = False
    await _start_fake(hass, coordinator)
    with caplog.at_level(logging.WARNING):
        for i in range(5):
            _idle_cycle(coordinator, 1000.0 + i * 30)
    (warning,) = _idle_warnings(caplog)
    assert "trilateration is turned off" in warning.message
    assert "1 devices" in warning.message
    await coordinator.async_stop_history()


async def test_history_warns_once_when_no_scanner_is_placed(hass: HomeAssistant, caplog):
    _entry, coordinator = await _setup(hass, {CONF_TRILAT_ENABLED: True, CONF_HISTORY_DEVICES: [TRACKED.upper()]})
    coordinator._waitingfor_load_manufacturer_ids = False
    coordinator._scanner_init_pending = False
    await _start_fake(hass, coordinator)
    assert coordinator._trilat_anchors == {}
    with caplog.at_level(logging.WARNING):
        _idle_cycle(coordinator, 1000.0)
        _idle_cycle(coordinator, 1000.0 + HISTORY_IDLE_GRACE / 2)
        assert _idle_warnings(caplog) == [], "scanners may still be connecting after a restart"
        for i in range(4):
            _idle_cycle(coordinator, 1001.0 + HISTORY_IDLE_GRACE + i)
    (warning,) = _idle_warnings(caplog)
    assert "no scanner has a position" in warning.message
    # Fixed (scanners placed): no warning; it comes back only if the problem does.
    coordinator._trilat_anchors = {"aa:00:00:00:00:01": object()}
    _idle_cycle(coordinator, 2000.0)
    assert coordinator._history_idle_warned is False
    await coordinator.async_stop_history()


async def test_history_idle_warning_not_logged_without_devices_or_when_working(hass: HomeAssistant, caplog):
    _entry, coordinator = await _setup(hass)
    coordinator._waitingfor_load_manufacturer_ids = False
    coordinator._scanner_init_pending = False
    await _start_fake(hass, coordinator)  # no devices chosen: only markers, as the info log says
    with caplog.at_level(logging.WARNING):
        _idle_cycle(coordinator, 1000.0 + HISTORY_IDLE_GRACE * 2)
    assert _idle_warnings(caplog) == []
    await coordinator.async_stop_history()

    # Devices chosen, trilateration on and scanners placed: all is well, nothing to warn about.
    coordinator.options[CONF_TRILAT_ENABLED] = True
    coordinator._history_devices = frozenset({TRACKED})
    await _start_fake(hass, coordinator)
    coordinator._trilat_anchors = {"aa:00:00:00:00:01": object()}
    with caplog.at_level(logging.WARNING):
        _idle_cycle(coordinator, 1000.0)
        _idle_cycle(coordinator, 1000.0 + HISTORY_IDLE_GRACE * 2)
    assert _idle_warnings(caplog) == []
    await coordinator.async_stop_history()


async def test_layout_recorded_at_start_and_when_anchors_change(hass: HomeAssistant):
    _entry, coordinator = await _setup(hass, {CONF_TRILAT_ENABLED: True, CONF_SCANNER_POSITIONS: POSITIONS})
    for address in CORNERS:
        _add_scanner(coordinator, address)
    coordinator._refresh_trilat_anchors()
    backend = await _start_fake(hass, coordinator)
    await coordinator.history_recorder.async_flush()
    (layout,) = backend.layouts
    assert {(e.scanner_address, e.x, e.y, e.floor_id, e.name) for e in layout} == {
        (address, x, y, "ground", f"Proxy {address[-2:]}") for address, (x, y) in CORNERS.items()
    }

    # Unchanged anchors add nothing; a moved scanner adds a whole new snapshot.
    coordinator._refresh_trilat_anchors()
    await coordinator.history_recorder.async_flush()
    assert len(backend.layouts) == 1
    moved = "aa:00:00:00:00:02"
    coordinator.options[CONF_SCANNER_POSITIONS] = POSITIONS | {moved: {"x": 11.0, "y": 0.5, "unique_id": moved}}
    coordinator._refresh_trilat_anchors()
    await coordinator.history_recorder.async_flush()
    snapshot = {e.scanner_address: (e.x, e.y) for e in backend.layouts[1]}
    assert snapshot == dict(CORNERS) | {moved: (11.0, 0.5)}
    assert len({e.ts for e in backend.layouts[1]}) == 1, "one snapshot, one time"
    # A removed scanner is left out of the next snapshot; removing them all records an empty one.
    removed = "aa:00:00:00:00:03"
    coordinator.options[CONF_SCANNER_POSITIONS] = {a: p for a, p in POSITIONS.items() if a != removed}
    coordinator._refresh_trilat_anchors()
    await coordinator.history_recorder.async_flush()
    assert {e.scanner_address for e in backend.layouts[2]} == set(CORNERS) - {removed}
    coordinator.options[CONF_SCANNER_POSITIONS] = {}
    coordinator._refresh_trilat_anchors()
    await coordinator.history_recorder.async_flush()
    assert [e.scanner_address for e in backend.layouts[3]] == [""]
    await coordinator.async_stop_history()


# ---------------------------------------------------------------------------- record_marker


async def test_record_marker_with_history_off_is_a_clear_error(hass: HomeAssistant):
    await _setup(hass)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "record_marker", {"label": "sofa"}, blocking=True)
    assert err.value.translation_key == "history_off"


async def test_record_marker_resolves_names_and_duration(hass: HomeAssistant):
    floor = fr.async_get(hass).async_create("First Floor")
    area = ar.async_get(hass).async_create("Living Room")
    _entry, coordinator = await _setup(hass, {CONF_HISTORY_DEVICES: [TRACKED.upper()]})
    device = coordinator._get_or_create_device(TRACKED)
    device.create_sensor = True
    device.name = "Alex Phone"
    backend = await _start_fake(hass, coordinator)

    with patch("custom_components.bermuda.coordinator.time.time", return_value=T0):
        response = await hass.services.async_call(
            DOMAIN,
            "record_marker",
            {
                "label": "sofa",
                "x": 3.2,
                "y": "4.5",
                "floor": "First Floor",
                "area": "living room",
                "duration_s": 60,
                "device": "alex phone",
                "note": "phone in pocket",
            },
            blocking=True,
            return_response=True,
        )
    (marker,) = backend.markers
    assert marker.label == "sofa"
    assert (marker.x, marker.y) == (3.2, 4.5)
    assert marker.floor_id == floor.floor_id
    assert marker.area_id == area.id
    assert marker.device_address == TRACKED
    assert marker.note == "phone in pocket"
    assert (marker.ts_start, marker.ts_end) == (T0, T0 + 60)
    assert response["ts_end"] == T0 + 60
    assert response["floor_id"] == floor.floor_id

    # By id, open-ended, and a bare "walking" break.
    await hass.services.async_call(
        DOMAIN, "record_marker", {"label": "hall", "floor": floor.floor_id, "area": area.id}, blocking=True
    )
    await hass.services.async_call(DOMAIN, "record_marker", {"label": "walking", "device": TRACKED}, blocking=True)
    assert backend.markers[1].ts_end is None
    assert backend.markers[1].floor_id == floor.floor_id
    assert (backend.markers[2].x, backend.markers[2].area_id, backend.markers[2].device_address) == (
        None,
        None,
        TRACKED,
    )
    await coordinator.async_stop_history()


@pytest.mark.parametrize(
    ("data", "key"),
    [
        ({"label": "a", "x": 1.0}, "marker_needs_x_and_y"),
        ({"label": "a", "floor": "Attic"}, "marker_unknown_floor"),
        ({"label": "a", "area": "Narnia"}, "marker_unknown_area"),
        ({"label": "a", "device": "nobody"}, "marker_unknown_device"),
    ],
)
async def test_record_marker_validation(hass: HomeAssistant, data, key):
    _entry, coordinator = await _setup(hass)
    backend = await _start_fake(hass, coordinator)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "record_marker", data, blocking=True)
    assert err.value.translation_key == key
    assert backend.markers == []
    await coordinator.async_stop_history()


async def test_record_marker_schema_rejects_non_finite_numbers(hass: HomeAssistant):
    """x, y and duration_s go through util.finite_number: no huge ints, NaN, infinities or booleans."""
    _entry, coordinator = await _setup(hass)
    backend = await _start_fake(hass, coordinator)
    bad_values = [10**400, float("nan"), float("inf"), -float("inf"), "nan", True]
    for field in ("x", "y", "duration_s"):
        for value in bad_values:
            data = {"label": "a", "x": 1.0, "y": 1.0} | {field: value}
            with pytest.raises(vol.Invalid):
                await hass.services.async_call(DOMAIN, "record_marker", data, blocking=True)
    assert backend.markers == []
    # The same fields with ordinary numbers go through.
    await hass.services.async_call(
        DOMAIN, "record_marker", {"label": "a", "x": "1.5", "y": 2, "duration_s": 60}, blocking=True
    )
    assert [(m.x, m.y) for m in backend.markers] == [(1.5, 2.0)]
    await coordinator.async_stop_history()


async def test_record_marker_when_queued_refused_or_not_running(hass: HomeAssistant):
    _entry, coordinator = await _setup(hass)
    backend = await _start_fake(hass, coordinator)

    # Saved at once.
    response = await hass.services.async_call(
        DOMAIN, "record_marker", {"label": "a"}, blocking=True, return_response=True
    )
    assert response["status"] == "saved"
    assert "warning" not in response

    # Not written now (eg InfluxDB down): queued for the next flush, and the caller is told.
    backend.marker_fail_next = 1
    response = await hass.services.async_call(
        DOMAIN, "record_marker", {"label": "b"}, blocking=True, return_response=True
    )
    assert response["status"] == "queued"
    assert "queued" in response["warning"]
    assert coordinator.history_recorder.pending_markers == 1
    await coordinator.history_recorder.async_flush()
    assert [m.label for m in backend.markers] == ["a", "b"]

    # Refused outright (bad data): an error, nothing queued.
    async def refuse(_marker):
        msg = "refused"
        raise HistoryDataError(msg)

    backend.async_record_marker = refuse
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(DOMAIN, "record_marker", {"label": "c"}, blocking=True)
    assert err.value.translation_key == "marker_not_saved"
    assert coordinator.history_recorder.pending_markers == 0

    coordinator.options[CONF_HISTORY_BACKEND] = "sqlite"
    backend._available = False  # eg disabled after an error
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "record_marker", {"label": "a"}, blocking=True)
    assert err.value.translation_key == "history_not_running"
    await coordinator.async_stop_history()


async def test_record_marker_to_sqlite(hass: HomeAssistant, sqlite_path):
    entry, coordinator = await _setup(hass, {CONF_HISTORY_BACKEND: "sqlite", CONF_HISTORY_RETENTION_DAYS: 2})
    assert isinstance(coordinator.history_recorder.backend, SqliteHistoryBackend)
    assert coordinator.history_recorder.backend.path == sqlite_path
    await hass.services.async_call(
        DOMAIN, "record_marker", {"label": "sofa", "x": 1, "y": 2, "duration_s": 90}, blocking=True
    )
    rows = _rows(sqlite_path, "SELECT label, x, y, ts_end - ts_start FROM markers")
    assert rows == [("sofa", 1.0, 2.0, pytest.approx(90.0))]
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_record_marker_to_influx(hass: HomeAssistant, aioclient_mock):
    aioclient_mock.post(INFLUX_WRITE, status=204)
    entry, _coordinator = await _setup(hass, INFLUX_OPTIONS)
    await hass.services.async_call(
        DOMAIN, "record_marker", {"label": "sofa", "x": 1, "y": 2, "duration_s": 60}, blocking=True
    )
    (call,) = aioclient_mock.mock_calls
    body = call[2].decode()
    assert body.startswith("bermuda_marker,label=sofa ")
    assert "duration_s=60.0" in body
    assert await hass.config_entries.async_unload(entry.entry_id)


# ---------------------------------------------------------------------------- lifecycle


async def test_unload_flushes_the_buffer(hass: HomeAssistant, sqlite_path):
    entry, coordinator = await _setup(hass, {CONF_HISTORY_BACKEND: "sqlite", CONF_HISTORY_DEVICES: [TRACKED.upper()]})
    recorder = coordinator.history_recorder
    assert recorder.record(_sample(addr=TRACKED))
    assert not recorder.record(_sample(addr=OTHER))  # not chosen
    assert _rows(sqlite_path, "SELECT COUNT(*) FROM samples") == [(0,)]
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert coordinator.history_recorder is None
    assert not recorder.running
    assert _rows(sqlite_path, "SELECT device_address FROM samples") == [(TRACKED,)]


async def test_removing_the_entry_deletes_the_history_file_only(hass: HomeAssistant, sqlite_path, caplog):
    """Unloading (or switching history off) keeps the file; removing Bermuda deletes it, and nothing else."""
    entry, coordinator = await _setup(hass, {CONF_HISTORY_BACKEND: "sqlite", CONF_HISTORY_DEVICES: [TRACKED.upper()]})
    assert coordinator.history_recorder.record(_sample(addr=TRACKED))
    await coordinator.history_recorder.async_flush()
    folder = sqlite_path.parent
    keep = [folder / "walkthrough.sqlite", folder / "position_history.sqlite.bak"]
    for path in keep:
        path.write_bytes(b"mine")
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert sqlite_path.exists()
    # As left behind by a crash (never touch these while the file is open: -shm is memory-mapped).
    for name in ("-wal", "-shm"):
        (folder / (sqlite_path.name + name)).write_bytes(b"")
    with caplog.at_level(logging.INFO):
        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
    assert sorted(p.name for p in folder.iterdir()) == sorted(p.name for p in keep)
    assert f"Deleted the position history file {sqlite_path}" in caplog.text


async def test_removing_the_entry_survives_a_file_that_cannot_be_deleted(hass: HomeAssistant, sqlite_path, caplog):
    entry, _coordinator = await _setup(hass)
    with patch("custom_components.bermuda.history.remove_sqlite_files", side_effect=PermissionError("read-only")):
        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
    assert "Could not delete the position history file" in caplog.text
    assert "read-only" in caplog.text
    # Without a file there is nothing to delete, and nothing to log.
    assert history.remove_sqlite_files(sqlite_path) == []


async def test_backup_checkpoints_the_file_and_pauses_writes(hass: HomeAssistant, sqlite_path):
    """During a backup the file on disk is complete on its own and does not change; writes wait, then go out."""
    _entry, coordinator = await _setup(hass, {CONF_HISTORY_BACKEND: "sqlite", CONF_HISTORY_DEVICES: [TRACKED.upper()]})
    recorder = coordinator.history_recorder
    assert recorder.record(_sample(addr=TRACKED, ts=T0))

    await bermuda_backup.async_pre_backup(hass)
    # Flushed and checkpointed: the main file alone (as a backup copies it) holds the sample.
    wal = sqlite_path.with_name(sqlite_path.name + "-wal")
    assert not wal.exists() or wal.stat().st_size == 0
    copy = sqlite_path.with_name("copy.sqlite")
    copy.write_bytes(sqlite_path.read_bytes())
    assert _rows(copy, "SELECT COUNT(*) FROM samples") == [(1,)]
    before = sqlite_path.read_bytes()

    # Nothing is written while the backup runs; samples and markers wait.
    assert recorder.record(_sample(addr=TRACKED, ts=T0 + 60, x=5.0))
    assert await recorder.async_flush() == 0
    assert await recorder.async_record_marker(history.Marker(T0 + 61, None, "sofa", None, 1.0, 1.0)) == "queued"
    assert recorder.running
    assert recorder.buffered == 1
    assert sqlite_path.read_bytes() == before
    assert not wal.exists() or wal.stat().st_size == 0

    await bermuda_backup.async_post_backup(hass)
    await recorder._flush_task  # what waited goes out straight away, not at the next timer tick
    assert _rows(sqlite_path, "SELECT COUNT(*) FROM samples") == [(2,)]
    assert _rows(sqlite_path, "SELECT label FROM markers") == [("sofa",)]
    assert recorder.stats["dropped"] == 0
    await coordinator.async_stop_history()


async def test_backup_pause_ends_by_itself_and_hooks_never_raise(hass: HomeAssistant, sqlite_path, caplog):
    _entry, coordinator = await _setup(hass, {CONF_HISTORY_BACKEND: "sqlite"})
    backend = coordinator.history_recorder.backend
    await bermuda_backup.async_pre_backup(hass)
    assert backend.paused
    # The backup's end is never signalled: the scheduled safety resume ends the pause.
    # Fired directly rather than waited for, so the test does not depend on the host's speed.
    handle = backend._resume_handle
    assert handle is not None
    assert handle.when() - hass.loop.time() == pytest.approx(history.BACKUP_MAX_PAUSE, abs=60)
    handle.cancel()
    backend._resume_after_timeout()
    assert "paused for a backup that did not end" in caplog.text
    # The backup of this hass has its own safety resume (for backends started during it).
    assert backend.paused
    shared = hass.data[history._BACKUP_IN_PROGRESS].handle
    assert shared.when() - hass.loop.time() == pytest.approx(history.BACKUP_MAX_PAUSE, abs=60)
    shared.cancel()
    history._backup_timed_out(hass)
    assert not history.backup_in_progress(hass)
    assert not backend.paused
    assert "a backup did not end within 3600 s" in caplog.text
    await bermuda_backup.async_post_backup(hass)  # late: harmless

    # A history that fails to prepare does not stop the backup.
    with patch.object(coordinator.history_recorder, "async_pre_backup", side_effect=RuntimeError("boom")):
        await bermuda_backup.async_pre_backup(hass)
    with patch.object(coordinator.history_recorder, "post_backup", side_effect=RuntimeError("boom")):
        await bermuda_backup.async_post_backup(hass)
    assert caplog.text.count("RuntimeError: boom") == 2
    await coordinator.async_stop_history()


async def test_backup_leaves_influx_and_off_alone(hass: HomeAssistant, aioclient_mock):
    aioclient_mock.post(INFLUX_WRITE, status=204)
    _entry, coordinator = await _setup(hass, INFLUX_OPTIONS)
    recorder = coordinator.history_recorder
    assert recorder.record(_sample(addr=TRACKED))
    await bermuda_backup.async_pre_backup(hass)
    assert aioclient_mock.call_count == 0  # no flush for a backend without a local file
    assert recorder.buffered == 1
    # The backup pause is for SQLite only: InfluxDB keeps writing while it runs.
    assert history.backup_in_progress(hass)
    assert not hass.data[history._BACKUP_IN_PROGRESS].sqlite, "a backup that never ends would not be logged"
    assert await recorder.async_flush() == 1
    assert aioclient_mock.call_count == 1
    await bermuda_backup.async_post_backup(hass)
    assert not history.backup_in_progress(hass)
    await coordinator.async_stop_history()
    # History off: nothing to do.
    await bermuda_backup.async_pre_backup(hass)
    await bermuda_backup.async_post_backup(hass)


async def test_history_reloaded_during_a_backup_waits_for_its_end(hass: HomeAssistant, sqlite_path):
    """An options reload between the backup's start and end: the new SQLite history does not touch the file."""
    entry, coordinator = await _setup(hass, {CONF_HISTORY_BACKEND: "sqlite", CONF_HISTORY_DEVICES: [TRACKED.upper()]})
    assert coordinator.history_recorder.record(_sample(addr=TRACKED, ts=T0))
    await bermuda_backup.async_pre_backup(hass)
    wal = sqlite_path.with_name(sqlite_path.name + "-wal")
    before = sqlite_path.read_bytes()

    assert await hass.config_entries.async_reload(entry.entry_id)
    coordinator = entry.runtime_data.coordinator
    recorder = coordinator.history_recorder
    assert recorder is not None
    assert recorder.running
    assert recorder.backend.paused, "created during the backup: paused though it took no part in its preparation"
    assert not recorder.backend._store.is_open, "not even opened until the backup is over"
    assert recorder.record(_sample(addr=TRACKED, ts=T0 + 60, x=5.0))
    assert await recorder.async_flush() == 0
    assert await recorder.async_record_marker(history.Marker(T0 + 61, None, "sofa", None, 1.0, 1.0)) == "queued"
    assert sqlite_path.read_bytes() == before
    assert not wal.exists() or wal.stat().st_size == 0

    await bermuda_backup.async_post_backup(hass)
    assert not recorder.backend.paused
    await recorder._flush_task
    assert _rows(sqlite_path, "SELECT COUNT(*) FROM samples") == [(2,)]
    assert _rows(sqlite_path, "SELECT label FROM markers") == [("sofa",)]
    assert recorder.stats["dropped"] == 0
    await coordinator.async_stop_history()


async def test_sqlite_history_started_during_a_backup_resumes_at_the_safety_timeout(
    hass: HomeAssistant, tmp_path, caplog
):
    """A backend started mid-backup creates no file until the backup ends, or its safety timeout passes."""
    await bermuda_backup.async_pre_backup(hass)  # history off: only the backup of this hass is noted
    assert history.backup_in_progress(hass)
    path = tmp_path / "new" / "position_history.sqlite"
    backend = SqliteHistoryBackend(hass, path)
    recorder = PositionHistoryRecorder(hass, backend, flush_interval=999.0)
    assert await recorder.async_start()
    assert recorder.running
    assert recorder.record(_sample(ts=T0))
    assert await recorder.async_flush() == 0
    assert not path.parent.exists(), "neither the folder nor the file is created during the backup"

    # The backup's end is never signalled: the safety timeout ends the pause (fired directly).
    handle = hass.data[history._BACKUP_IN_PROGRESS].handle
    assert handle.when() - hass.loop.time() == pytest.approx(history.BACKUP_MAX_PAUSE, abs=60)
    handle.cancel()
    history._backup_timed_out(hass)
    assert "a backup did not end within 3600 s" in caplog.text
    assert not backend.paused
    assert await recorder.async_flush() == 1
    assert _rows(path, "SELECT COUNT(*) FROM samples") == [(1,)]
    await bermuda_backup.async_post_backup(hass)  # late: harmless
    await recorder.async_stop()


async def test_sqlite_history_started_during_a_backup_that_cannot_open_disables(hass: HomeAssistant, tmp_path, caplog):
    """The deferred open fails like an open at start: history is disabled, logged once."""
    blocker = tmp_path / "file"
    blocker.write_text("not a folder")
    history.begin_backup(hass)
    backend = SqliteHistoryBackend(hass, blocker / "position_history.sqlite")
    recorder = PositionHistoryRecorder(hass, backend, flush_interval=999.0)
    assert await recorder.async_start()
    history.end_backup(hass)
    assert recorder.record(_sample(ts=T0))
    assert await recorder.async_flush() == 0
    assert not recorder.running
    assert caplog.text.count("Position history disabled: could not open") == 1
    await recorder.async_stop()


def _backup_timers(hass: HomeAssistant) -> list[asyncio.TimerHandle]:
    """The position history's backup safety timers still scheduled on the loop."""
    names = {"_backup_timed_out", "_resume_after_timeout"}
    return [
        handle
        for handle in hass.loop._scheduled  # noqa: SLF001 - no public view of the loop's timers
        if not handle.cancelled() and getattr(handle._callback, "__name__", None) in names  # noqa: SLF001
    ]


def _history_records(caplog) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.module in {"history", "backup"}]


async def test_backup_waits_for_a_history_file_being_opened(hass: HomeAssistant, tmp_path, monkeypatch):
    """
    A SQLite history opening its file (in the executor) when a backup starts: the backup waits for the open.

    The open cannot be stopped half-way (it may create the file or update its
    schema), so pre_backup waits for it before the copy. Once open, the
    backend writes nothing (not even its start-up purge) until the backup ends.
    """
    backend = SqliteHistoryBackend(hass, tmp_path / "hist.sqlite", clock=lambda: T0)
    store = backend._store
    started, release = threading.Event(), threading.Event()
    real_open, real_insert = store.open, store.insert_samples
    purges: list[float] = []
    cutoffs: list[float | None] = []

    def held_open():
        started.set()
        assert release.wait(5), "the test never released the open"
        real_open()

    def noted_insert(samples, cutoff):
        cutoffs.append(cutoff)
        return real_insert(samples, cutoff)

    monkeypatch.setattr(store, "open", held_open)
    monkeypatch.setattr(store, "purge", purges.append)
    monkeypatch.setattr(store, "insert_samples", noted_insert)
    start = hass.async_create_task(backend.async_start())
    assert await hass.async_add_executor_job(started.wait, 5)
    pre = hass.async_create_task(bermuda_backup.async_pre_backup(hass))
    try:
        done, _ = await asyncio.wait([pre], timeout=0.05)
        assert not done, "the backup went ahead while the file was being opened"
        assert history.backup_in_progress(hass), "new opens are held off already"
        assert hass.data[history._BACKUP_IN_PROGRESS].sqlite, "a SQLite history is concerned"
    finally:
        release.set()
    await pre
    assert await start is True
    assert store.is_open
    assert purges == [], "no purge during the backup"
    assert await backend.async_record([_sample(ts=T0)]) is False
    assert cutoffs == []

    await bermuda_backup.async_post_backup(hass)
    assert await backend.async_record([_sample(ts=T0)]) is True
    assert cutoffs == [T0 - history.DEFAULT_RETENTION_DAYS * 86400.0], "the skipped purge runs with the next write"
    assert history._OPENING not in hass.data
    await backend.async_stop()
    assert not _backup_timers(hass)


async def test_history_off_backup_logs_nothing_and_leaves_no_timer(hass: HomeAssistant, caplog):
    """With history off a backup only notes itself: no log, even if its end is never signalled."""
    caplog.set_level(logging.DEBUG)
    _entry, coordinator = await _setup(hass)
    assert coordinator.history_recorder is None
    caplog.clear()

    await bermuda_backup.async_pre_backup(hass)
    assert history.backup_in_progress(hass)
    assert not hass.data[history._BACKUP_IN_PROGRESS].sqlite
    await bermuda_backup.async_post_backup(hass)
    assert not history.backup_in_progress(hass)
    assert not _backup_timers(hass)

    # A backup whose end never comes: the safety timeout (fired directly) ends it quietly.
    await bermuda_backup.async_pre_backup(hass)
    (timer,) = _backup_timers(hass)
    timer.cancel()
    history._backup_timed_out(hass)
    assert not history.backup_in_progress(hass)
    await bermuda_backup.async_post_backup(hass)  # late: harmless
    assert _history_records(caplog) == []


async def test_backup_timers_are_gone_after_an_unload_and_the_backup_end(hass: HomeAssistant, sqlite_path):
    """Bermuda unloaded during a backup: its backend's timer goes with it, the backup's own with its end."""
    entry, coordinator = await _setup(hass, {CONF_HISTORY_BACKEND: "sqlite"})
    await bermuda_backup.async_pre_backup(hass)
    assert hass.data[history._BACKUP_IN_PROGRESS].sqlite
    assert len(_backup_timers(hass)) == 2, "the backend's safety resume and the backup's"
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert coordinator.history_recorder is None
    assert [t._callback.__name__ for t in _backup_timers(hass)] == ["_backup_timed_out"]  # noqa: SLF001
    await bermuda_backup.async_post_backup(hass)
    assert not _backup_timers(hass)
    assert not history.backup_in_progress(hass)


async def test_home_assistant_stop_flushes(hass: HomeAssistant, sqlite_path):
    _entry, coordinator = await _setup(hass, {CONF_HISTORY_BACKEND: "sqlite", CONF_HISTORY_DEVICES: [TRACKED.upper()]})
    assert coordinator._history_unsub_stop is not None
    listeners = hass.bus.async_listeners()[EVENT_HOMEASSISTANT_STOP]
    recorder = coordinator.history_recorder
    recorder.record(_sample(addr=TRACKED))
    await coordinator._async_history_on_stop(SimpleNamespace())
    assert coordinator.history_recorder is None
    assert hass.bus.async_listeners()[EVENT_HOMEASSISTANT_STOP] == listeners - 1
    assert _rows(sqlite_path, "SELECT COUNT(*) FROM samples") == [(1,)]
    await coordinator.async_stop_history()  # idempotent


async def test_unusable_backend_leaves_history_off(hass: HomeAssistant, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("not a folder")
    with patch("custom_components.bermuda.history.default_sqlite_path", return_value=str(blocker / "h.sqlite")):
        _entry, coordinator = await _setup(hass, {CONF_HISTORY_BACKEND: "sqlite"})
    assert coordinator.history_recorder is None
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "record_marker", {"label": "a"}, blocking=True)
    assert err.value.translation_key == "history_not_running"


# ---------------------------------------------------------------------------- secrets


async def test_token_never_in_diagnostics_dump_or_logs(hass: HomeAssistant, aioclient_mock, caplog):
    aioclient_mock.post(INFLUX_WRITE, status=401)
    # Distinctive values, so a hit anywhere in the documents below means they leaked.
    org, bucket = "robin@example.org", "bucket-x7q"
    with caplog.at_level(logging.DEBUG):
        entry, coordinator = await _setup(
            hass, INFLUX_OPTIONS | {CONF_HISTORY_INFLUX_ORG: org, CONF_HISTORY_INFLUX_BUCKET: bucket}
        )
        device = coordinator._get_or_create_device(TRACKED)
        device.create_sensor = True
        recorder = coordinator.history_recorder
        recorder.record(_sample(addr=TRACKED))
        await recorder.async_flush()  # 401: disabled, with an error log
        assert not recorder.running

        diagnostics = await async_get_config_entry_diagnostics(hass, entry)
        for redact in (False, True):
            dump = await hass.services.async_call(
                DOMAIN, "dump_devices", {"redact": redact}, blocking=True, return_response=True
            )
            text = json.dumps(dump, default=str)
            assert TOKEN not in text
            assert history_wiring.MASKED in text
            # The server's address, organisation and bucket go only into an unredacted dump.
            leaked = [value for value in ("influx.test", org, bucket) if value in text]
            assert leaked == ([] if redact else ["influx.test", org, bucket])
    assert diagnostics["position_history"]["backend"] == "influxdb"
    assert diagnostics["position_history"]["running"] is False
    # The whole diagnostics document, not just its position_history part.
    text = json.dumps(diagnostics, default=str)
    assert not [value for value in (TOKEN, INFLUX_URL, "influx.test", org, bucket) if value in text]
    assert "refused the token" in caplog.text
    assert TOKEN not in caplog.text
    # Masking works on copies: the live options keep the token.
    assert coordinator.options[CONF_HISTORY_INFLUX_TOKEN] == TOKEN
    assert device.options[CONF_HISTORY_INFLUX_TOKEN] == TOKEN


async def test_diagnostics_never_carry_the_recorded_layout_or_rooms(hass: HomeAssistant, sqlite_path):
    """The history records the scanner layout and room shapes, but diagnostics only show its counters."""
    ar.async_get(hass).async_create("Kitchen")
    scanner_x, corner, lat, lon = 12.345, 4.321, -33.8567844, 151.2152967
    positions = POSITIONS | {"aa:00:00:00:00:01": {"x": scanner_x, "y": 0.0, "unique_id": "aa:00:00:00:00:01"}}
    entry, coordinator = await _setup(
        hass,
        {
            CONF_HISTORY_BACKEND: "sqlite",
            CONF_TRILAT_ENABLED: True,
            CONF_SCANNER_POSITIONS: positions,
            CONF_ROOM_POLYGONS: {"kitchen": {"floor_id": "ground", "points": [[0, 0], [corner, 0], [corner, 3.5]]}},
            CONF_GEO_ENABLED: True,
            CONF_GEO_LATITUDE: lat,
            CONF_GEO_LONGITUDE: lon,
        },
    )
    for address in CORNERS:
        _add_scanner(coordinator, address)
    coordinator._refresh_trilat_anchors()
    await coordinator.history_recorder.async_flush()
    # The file does hold them (for trilat_eval.py)...
    assert (scanner_x,) in _rows(sqlite_path, "SELECT x FROM scanner_layout")
    assert _rows(sqlite_path, "SELECT area_id FROM room_layout") == [("kitchen",)]

    # ...but the diagnostics and the redacted dump do not.
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(diagnostics, default=str)
    assert not [secret for secret in (str(scanner_x), str(corner), str(lat), str(lon)) if secret in text]
    assert set(diagnostics["position_history"]) == {
        "backend",
        "devices",
        "running",
        "buffered",
        "written",
        "dropped",
        "markers_written",
        "markers_pending",
        "markers_dropped",
    }
    assert diagnostics["trilateration"]["room_shapes_per_floor"] == {"ground": 1}
    redacted = await hass.services.async_call(
        DOMAIN, "dump_devices", {"redact": True}, blocking=True, return_response=True
    )
    assert not [
        secret
        for secret in (str(scanner_x), str(corner), str(lat), str(lon))
        if secret in json.dumps(redacted, default=str)
    ]
    await coordinator.async_stop_history()


def test_mask_secrets():
    assert history_wiring.mask_secrets({CONF_HISTORY_INFLUX_TOKEN: "x", "a": 1}) == {
        CONF_HISTORY_INFLUX_TOKEN: history_wiring.MASKED,
        "a": 1,
    }
    assert history_wiring.mask_secrets({CONF_HISTORY_INFLUX_TOKEN: ""}) == {CONF_HISTORY_INFLUX_TOKEN: ""}


def test_helpers():
    assert history_wiring.geometric_mean([2.0, 8.0, None, -1, float("nan"), True, "x"]) == pytest.approx(4.0)
    assert history_wiring.geometric_mean([]) is None
    assert history_wiring.history_devices({CONF_HISTORY_DEVICES: "AA:BB"}) == {"aa:bb"}
    assert history_wiring.history_devices({}) == frozenset()
    backend = history_wiring.build_backend(
        SimpleNamespace(config=SimpleNamespace(path=lambda *p: "/tmp/x.sqlite")),  # noqa: S108
        {CONF_HISTORY_BACKEND: "sqlite", CONF_HISTORY_RETENTION_DAYS: "junk", CONF_HISTORY_MAX_SIZE_MB: -5},
    )
    assert backend._retention == 7 * 86400
    assert backend._max_size_mb == 256
    assert history_wiring.build_backend(None, {CONF_HISTORY_BACKEND: "nonsense"}) is None
    # A device without a solve has no ranges; a range without an advert keeps None extras.
    assert history_wiring.sample_ranges(SimpleNamespace(position_ranges=()), 0.0, {}, {}) == ()
    bare = SimpleNamespace(position_ranges=(("sc", 1.0, 0.5),))
    assert history_wiring.sample_ranges(bare, 0.0, {}, {}) == (RangeObs("sc", 1.0, 0.5, 1.0, None, None),)


def test_history_range_extras_come_from_the_advert_the_solver_used():
    """
    The distance, RSSI and hist_distance of a recorded range all come from one advert.

    Scanner 1 holds a settled advert beyond max_radius (an old MAC of a
    rotating phone) next to a fresh one in radius. The solver ranges from the
    fresh one; the history used to pick the settled one (no radius filter) and
    paired the fresh advert's distance with the settled advert's RSSI and
    hist_distance.
    """
    scanners, anchors = tp._corner_setup()
    settled = tp._advert(scanners[0], 30.0, stamp=tp.NOW - 2, history=5, source="old_mac")
    fresh = tp._advert(scanners[0], 4.0, stamp=tp.NOW - 0.5, history=1, source="new_mac")
    others = [tp._advert(s, 6.0) for s in scanners[1:]]
    for advert, rssi in ((settled, -95.0), (fresh, -60.0), *((other, -70.0) for other in others)):
        advert.rssi = rssi
        advert.hist_distance = list(advert.hist_distance_by_interval)
    device = tp._device([settled, fresh, *others], scanners[0])
    positioning.solve_device(device, anchors, tp.NOW, tp.OPTIONS, positioning.TrilatState())

    ranges = {r.scanner_address: r for r in history_wiring.sample_ranges(device, tp.NOW, anchors, tp.OPTIONS)}
    assert set(ranges) == set(tp.CORNERS)
    first = ranges[scanners[0].address]
    assert (first.distance_m, first.rssi, first.hist_distance_m) == (4.0, -60.0, pytest.approx(4.0))
    assert all(r.rssi == -70.0 and r.hist_distance_m == pytest.approx(6.0) for r in list(ranges.values())[1:])


# ---------------------------------------------------------------------------- options step


def _device(address, name, *, create_sensor=True, address_type="public", is_scanner=False):
    return SimpleNamespace(
        address=address,
        name=name,
        create_sensor=create_sensor,
        address_type=address_type,
        is_scanner=is_scanner,
        metadevice_sources=[],
        last_seen=0,
    )


async def _flow(hass: HomeAssistant, options: dict) -> BermudaOptionsFlowHandler:
    devices = {
        TRACKED: _device(TRACKED, "Phone"),
        OTHER: _device(OTHER, "Neighbour TV", create_sensor=False),
        "irk0123": _device("irk0123", "Watch", address_type=ADDR_TYPE_PRIVATE_BLE_DEVICE),
        "aa:00:00:00:00:01": _device("aa:00:00:00:00:01", "Proxy", is_scanner=True),
    }
    coordinator = SimpleNamespace(
        devices=devices,
        scanner_list=["aa:00:00:00:00:01"],
        count_active_devices=lambda: 1,
        count_active_scanners=lambda: 1,
        get_active_scanner_summary=list,
    )
    config_entry = MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG, options=options, entry_id="hist", title=NAME)
    config_entry.add_to_hass(hass)
    config_entry.runtime_data = SimpleNamespace(coordinator=coordinator)
    flow = BermudaOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.handler = config_entry.entry_id
    result = await flow.async_step_init()
    assert "position_history" in result["menu_options"]
    return flow


def _form_input(**overrides):
    data = {
        CONF_HISTORY_BACKEND: "off",
        CONF_HISTORY_DEVICES: [],
        CONF_HISTORY_RETENTION_DAYS: 7.0,
        CONF_HISTORY_MAX_SIZE_MB: 256.0,
        CONF_HISTORY_INFLUX_VERIFY_SSL: True,
    }
    data.update(overrides)
    return data


async def test_options_step_form_lists_tracked_devices_and_hides_token(hass: HomeAssistant):
    flow = await _flow(hass, {CONF_HISTORY_INFLUX_TOKEN: TOKEN, CONF_HISTORY_DEVICES: ["99:99:99:99:99:99"]})
    result = await flow.async_step_position_history()
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "position_history"
    schema = result["data_schema"].schema
    picker = next(v for k, v in schema.items() if k == CONF_HISTORY_DEVICES)
    values = [option["value"] for option in picker.config["options"]]
    # Tracked devices only (Private BLE included), no scanners, plus saved addresses not seen now.
    assert values == ["IRK0123", TRACKED.upper(), "99:99:99:99:99:99"]
    token_key = next(k for k in schema if k == CONF_HISTORY_INFLUX_TOKEN)
    assert token_key.default is vol.UNDEFINED
    assert TOKEN not in json.dumps(result["description_placeholders"])
    assert result["description_placeholders"]["token_state"] == "saved"


async def test_options_step_saves_sqlite(hass: HomeAssistant):
    flow = await _flow(hass, {})
    result = await flow.async_step_position_history(
        _form_input(**{CONF_HISTORY_BACKEND: "sqlite", CONF_HISTORY_DEVICES: [TRACKED.upper()]})
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HISTORY_BACKEND] == "sqlite"
    assert result["data"][CONF_HISTORY_DEVICES] == [TRACKED.upper()]
    assert result["data"][CONF_HISTORY_RETENTION_DAYS] == 7
    assert isinstance(result["data"][CONF_HISTORY_RETENTION_DAYS], int)


async def test_options_step_rejects_bad_numbers(hass: HomeAssistant):
    flow = await _flow(hass, {})
    result = await flow.async_step_position_history(_form_input(**{CONF_HISTORY_RETENTION_DAYS: 0}))
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {CONF_HISTORY_RETENTION_DAYS: "history_invalid_number"}
    # The file goes into every backup: at most 10 GB.
    result = await flow.async_step_position_history(_form_input(**{CONF_HISTORY_MAX_SIZE_MB: 10_241}))
    assert result["errors"] == {CONF_HISTORY_MAX_SIZE_MB: "history_invalid_number"}
    selector = next(v for k, v in result["data_schema"].schema.items() if k == CONF_HISTORY_MAX_SIZE_MB)
    assert (selector.config["min"], selector.config["max"]) == (10, 10_240)


@pytest.mark.parametrize(
    ("status", "error"),
    [(401, "influx_invalid_auth"), (404, "influx_not_found"), (500, "influx_cannot_connect")],
)
async def test_options_step_influx_validation_error(hass: HomeAssistant, aioclient_mock, status, error):
    aioclient_mock.post(INFLUX_WRITE, status=status)
    flow = await _flow(hass, {})
    user_input = _form_input(**{k: v for k, v in INFLUX_OPTIONS.items() if k != CONF_HISTORY_DEVICES})
    result = await flow.async_step_position_history(user_input)
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": error}
    assert flow.options.get(CONF_HISTORY_BACKEND) is None  # nothing saved
    # What the user typed is shown again, except the token.
    schema = result["data_schema"].schema
    url_key = next(k for k in schema if k == CONF_HISTORY_INFLUX_URL)
    assert url_key.description["suggested_value"] == INFLUX_URL


async def test_options_step_influx_400_shows_the_servers_message(hass: HomeAssistant, aioclient_mock):
    async def answer(method, url, data):
        body = '{"code":"invalid","message":"Please provide either orgID or org"}'
        return AiohttpClientMockResponse(method, url, status=400, text=body)

    aioclient_mock.post(INFLUX_WRITE, side_effect=answer)
    flow = await _flow(hass, {})
    user_input = _form_input(**{k: v for k, v in INFLUX_OPTIONS.items() if k != CONF_HISTORY_DEVICES})
    result = await flow.async_step_position_history(user_input)
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "influx_rejected"}
    assert result["description_placeholders"]["influx_message"] == "HTTP 400: Please provide either orgID or org"
    assert flow.options.get(CONF_HISTORY_BACKEND) is None  # nothing saved


def _saved_influx_options():
    return {k: v for k, v in INFLUX_OPTIONS.items() if k != CONF_HISTORY_DEVICES}


async def test_options_step_clearing_a_field_clears_the_saved_value(hass: HomeAssistant):
    """An emptied text field is left out of the form's input: it must clear the saved value, not keep it."""
    flow = await _flow(hass, _saved_influx_options())
    result = await flow.async_step_position_history(_form_input(**{CONF_HISTORY_BACKEND: "sqlite"}))
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HISTORY_INFLUX_URL] == ""
    assert result["data"][CONF_HISTORY_INFLUX_ORG] == ""
    assert result["data"][CONF_HISTORY_INFLUX_BUCKET] == ""
    assert result["data"][CONF_HISTORY_INFLUX_TOKEN] == TOKEN, "the token is only removed on request or with Off"


async def test_options_step_clear_saved_token(hass: HomeAssistant, aioclient_mock):
    flow = await _flow(hass, _saved_influx_options() | {CONF_HISTORY_BACKEND: "sqlite"})
    result = await flow.async_step_position_history()
    schema = result["data_schema"].schema
    clear_key = next(k for k in schema if k == CONF_HISTORY_INFLUX_CLEAR_TOKEN)
    assert clear_key.default() is False
    keep = _form_input(**{CONF_HISTORY_BACKEND: "sqlite"}) | {
        k: INFLUX_OPTIONS[k] for k in (CONF_HISTORY_INFLUX_URL, CONF_HISTORY_INFLUX_ORG, CONF_HISTORY_INFLUX_BUCKET)
    }
    result = await flow.async_step_position_history(keep | {CONF_HISTORY_INFLUX_CLEAR_TOKEN: True})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert CONF_HISTORY_INFLUX_TOKEN not in result["data"]
    assert CONF_HISTORY_INFLUX_CLEAR_TOKEN not in result["data"], "a form field, never saved"
    assert result["data"][CONF_HISTORY_INFLUX_URL] == INFLUX_URL

    # With InfluxDB chosen, clearing the token without typing a new one is a form error.
    flow = await _flow(hass, _saved_influx_options())
    influx = _form_input(**_saved_influx_options())
    del influx[CONF_HISTORY_INFLUX_TOKEN]
    result = await flow.async_step_position_history(influx | {CONF_HISTORY_INFLUX_CLEAR_TOKEN: True})
    assert result["errors"] == {CONF_HISTORY_INFLUX_TOKEN: ERROR_TOKEN_REQUIRED}
    assert aioclient_mock.call_count == 0

    # No saved token: no checkbox.
    flow = await _flow(hass, {})
    result = await flow.async_step_position_history()
    assert CONF_HISTORY_INFLUX_CLEAR_TOKEN not in result["data_schema"].schema


async def test_options_step_off_removes_the_token(hass: HomeAssistant):
    flow = await _flow(hass, _saved_influx_options())
    result = await flow.async_step_position_history(_form_input(**{CONF_HISTORY_BACKEND: "off"}))
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HISTORY_BACKEND] == "off"
    assert CONF_HISTORY_INFLUX_TOKEN not in result["data"]
    # ...even if one was typed in.
    flow = await _flow(hass, {})
    result = await flow.async_step_position_history(_form_input(**{CONF_HISTORY_INFLUX_TOKEN: "typed"}))
    assert CONF_HISTORY_INFLUX_TOKEN not in result["data"]


async def test_options_step_influx_missing_fields(hass: HomeAssistant, aioclient_mock):
    flow = await _flow(hass, {})
    result = await flow.async_step_position_history(
        _form_input(**{CONF_HISTORY_BACKEND: "influxdb", CONF_HISTORY_INFLUX_URL: "influx:8086"})
    )
    assert result["errors"] == {CONF_HISTORY_INFLUX_URL: "influx_invalid_url"}
    influx = {CONF_HISTORY_BACKEND: "influxdb", CONF_HISTORY_INFLUX_URL: INFLUX_URL}
    result = await flow.async_step_position_history(_form_input(**influx))
    assert result["errors"] == {CONF_HISTORY_INFLUX_ORG: ERROR_ORG_REQUIRED}
    influx[CONF_HISTORY_INFLUX_ORG] = "home"
    result = await flow.async_step_position_history(_form_input(**influx))
    assert result["errors"] == {CONF_HISTORY_INFLUX_BUCKET: ERROR_BUCKET_REQUIRED}
    influx[CONF_HISTORY_INFLUX_BUCKET] = "b"
    result = await flow.async_step_position_history(_form_input(**influx))
    assert result["errors"] == {CONF_HISTORY_INFLUX_TOKEN: ERROR_TOKEN_REQUIRED}
    assert aioclient_mock.call_count == 0


async def test_options_step_influx_saves_and_keeps_saved_token(hass: HomeAssistant, aioclient_mock):
    async def answer(method, url, data):
        return AiohttpClientMockResponse(method, url, status=204)

    aioclient_mock.post(INFLUX_WRITE, side_effect=answer)
    # Saved for the same server (another path and a trailing slash do not make it another one).
    saved = {CONF_HISTORY_INFLUX_TOKEN: TOKEN, CONF_HISTORY_INFLUX_URL: "http://INFLUX.test:8086/old/"}
    flow = await _flow(hass, saved)
    user_input = _form_input(**{k: v for k, v in INFLUX_OPTIONS.items() if k != CONF_HISTORY_INFLUX_TOKEN})
    user_input[CONF_HISTORY_INFLUX_URL] = f"  {INFLUX_URL}  "
    result = await flow.async_step_position_history(user_input)
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HISTORY_INFLUX_TOKEN] == TOKEN  # the empty field kept the saved token
    assert result["data"][CONF_HISTORY_INFLUX_URL] == INFLUX_URL
    assert result["data"][CONF_HISTORY_INFLUX_VERIFY_SSL] is False
    (_method, url, _data, headers) = aioclient_mock.mock_calls[0]
    assert headers["Authorization"] == f"Token {TOKEN}"
    assert url.query["org"] == "home"

    flow = await _flow(hass, saved)
    result = await flow.async_step_position_history(user_input | {CONF_HISTORY_INFLUX_TOKEN: " new-token "})
    assert result["data"][CONF_HISTORY_INFLUX_TOKEN] == "new-token"


@pytest.mark.parametrize(
    "new_url",
    ["http://elsewhere.test:8086", "https://influx.test:8086", "http://influx.test:9999", "http://influx.test"],
)
async def test_options_step_never_sends_the_saved_token_to_another_server(hass: HomeAssistant, aioclient_mock, new_url):
    """A new scheme, host or port needs the token again: the saved one is not sent there."""
    aioclient_mock.post(f"{new_url}/api/v2/write", status=204)
    flow = await _flow(hass, _saved_influx_options())
    user_input = _form_input(**_saved_influx_options())
    del user_input[CONF_HISTORY_INFLUX_TOKEN]
    result = await flow.async_step_position_history(user_input | {CONF_HISTORY_INFLUX_URL: new_url})
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {CONF_HISTORY_INFLUX_TOKEN: ERROR_TOKEN_NEW_SERVER}
    assert aioclient_mock.call_count == 0
    # Typing the token in goes through.
    result = await flow.async_step_position_history(
        user_input | {CONF_HISTORY_INFLUX_URL: new_url, CONF_HISTORY_INFLUX_TOKEN: "other-token"}
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HISTORY_INFLUX_TOKEN] == "other-token"
    assert aioclient_mock.mock_calls[0][3]["Authorization"] == "Token other-token"

    # With SQLite chosen, the old server's token is dropped rather than kept for the new URL.
    flow = await _flow(hass, _saved_influx_options() | {CONF_HISTORY_BACKEND: "sqlite"})
    result = await flow.async_step_position_history(
        user_input | {CONF_HISTORY_BACKEND: "sqlite", CONF_HISTORY_INFLUX_URL: new_url}
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert CONF_HISTORY_INFLUX_TOKEN not in result["data"]


async def test_options_step_url_with_credentials_is_a_form_error(hass: HomeAssistant, aioclient_mock):
    flow = await _flow(hass, {})
    user_input = _form_input(**_saved_influx_options())
    result = await flow.async_step_position_history(
        user_input | {CONF_HISTORY_INFLUX_URL: "http://admin:pw@influx.test:8086"}
    )
    assert result["errors"] == {CONF_HISTORY_INFLUX_URL: ERROR_URL_CREDENTIALS}
    assert aioclient_mock.call_count == 0


async def test_options_step_redirect_shows_where_it_points(hass: HomeAssistant, aioclient_mock):
    async def answer(method, url, data):
        return AiohttpClientMockResponse(method, url, status=302, headers={"Location": "https://sso.test/login?x=1"})

    aioclient_mock.post(INFLUX_WRITE, side_effect=answer)
    flow = await _flow(hass, {})
    result = await flow.async_step_position_history(_form_input(**_saved_influx_options()))
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": ERROR_REDIRECT}
    assert result["description_placeholders"]["influx_message"] == "HTTP 302 to https://sso.test/login"
    assert flow.options.get(CONF_HISTORY_BACKEND) is None  # nothing saved


async def test_dump_devices_masks_token_on_stand_in():
    """service_dump_devices masks the token without touching the shared options dict."""
    options = {CONF_HISTORY_INFLUX_TOKEN: TOKEN, "x": 1}
    device = SimpleNamespace(to_dict=lambda: {"name": "phone", "options": options})
    coordinator = SimpleNamespace(devices={TRACKED: device}, redact_data=lambda data: data)
    call = ServiceCall(SimpleNamespace(), DOMAIN, "dump_devices", {})
    out = await BermudaDataUpdateCoordinator.service_dump_devices(coordinator, call)
    assert out[TRACKED]["options"] == {CONF_HISTORY_INFLUX_TOKEN: history_wiring.MASKED, "x": 1}
    assert options[CONF_HISTORY_INFLUX_TOKEN] == TOKEN
