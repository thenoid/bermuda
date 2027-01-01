"""The InfluxDB position-history backend: line protocol, batching, retries and failure handling."""

from __future__ import annotations

import logging

import aiohttp
import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMockResponse

from custom_components.bermuda.history import HistoryDataError, LayoutEntry, Marker, PositionHistoryRecorder, RangeObs
from custom_components.bermuda.history_influx import (
    ERROR_CANNOT_CONNECT,
    ERROR_INVALID_AUTH,
    ERROR_INVALID_URL,
    ERROR_NOT_FOUND,
    ERROR_SSL,
    InfluxHistoryBackend,
    async_validate_influx,
    format_field,
    format_line,
    is_valid_url,
    layout_lines,
    marker_line,
    safe_url,
    sample_lines,
    write_url,
)

from .test_history import T0, _sample

BASE = "http://influx.test:8086"
WRITE = f"{BASE}/api/v2/write"
TOKEN = "s3cr3t-T0KEN-value"  # noqa: S105 - a test value


def _responder(*outcomes):
    """A side_effect that answers each request with the next outcome (the last one repeats)."""
    queue = list(outcomes)

    async def side_effect(method, url, data):
        outcome = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(outcome, BaseException):
            raise outcome
        return AiohttpClientMockResponse(method, url, status=outcome, text=f"status {outcome}")

    return side_effect


async def _backend(hass, **kw) -> InfluxHistoryBackend:
    kw.setdefault("retry_delays", (0.0, 0.0))
    backend = InfluxHistoryBackend(hass, BASE, "home", "bermuda", TOKEN, **kw)
    assert await backend.async_start()
    return backend


def _bodies(aioclient_mock) -> list[str]:
    return [call[2].decode() for call in aioclient_mock.mock_calls]


# ---------------------------------------------------------------------------- line protocol


def test_escaping_of_measurement_tags_and_fields():
    line = format_line(
        "my meas,urement",
        {"z tag": "a,b=c d\\e", "empty": "", "none": None, "a": "new\nline"},
        {"str": 'say "hi" \\ bye', "f": 1.5, "i": 3, "b": True, "nan": float("nan"), "n": None, "k=ey": 2.0},
        T0,
    )
    assert line == (
        r"my\ meas\,urement,a=new\nline,z\ tag=a\,b\=c\ d\\e"
        r' str="say \"hi\" \\ bye",f=1.5,i=3i,b=true,k\=ey=2.0 '
        f"{int(T0 * 1000)}"
    )


def test_field_formatting_and_points_without_fields():
    assert format_field(False) == "false"
    assert format_field(7) == "7i"
    assert format_field(0.1) == "0.1"
    assert format_field(float("inf")) is None
    assert format_field("x") == '"x"'
    assert format_line("m", {"t": "v"}, {"x": None, "y": float("nan")}, T0) is None
    with pytest.raises(HistoryDataError):
        format_line("m", {}, {"x": 1.0}, float("nan"))


def test_sample_lines_position_and_ranges():
    sample = _sample(
        ranges=(("sc 01", 2.34567, 0.123), RangeObs("sc:02", 4.0, 1.0, 0.5, -70.04, 3.21)),
        device_name="Rocky's Phone",
        x=1.23456,
        accuracy=None,
    )
    position, first, second = sample_lines(sample)
    stamp = int(T0 * 1000)
    assert position == (
        r"bermuda_position,device=aa:bb:cc:dd:ee:01,floor=ground,method=centroid,name=Rocky's\ Phone,status=ok"
        f' x=1.235,y=2.0,anchors=3i,area="living_room" {stamp}'
    )
    assert first == rf"bermuda_range,device=aa:bb:cc:dd:ee:01,scanner=sc\ 01 distance=2.346,age=0.12,weight=1.0 {stamp}"
    assert second == (
        "bermuda_range,device=aa:bb:cc:dd:ee:01,scanner=sc:02"
        f" distance=4.0,age=1.0,weight=0.5,rssi=-70.0,hist_distance=3.21 {stamp}"
    )
    with pytest.raises(HistoryDataError):
        sample_lines(_sample(addr=""))


def test_marker_and_layout_lines():
    marker = Marker(T0, T0 + 60, "sofa spot", "ground", 3.2, 4.5, note='phone "in" pocket', area_id="living_room")
    assert marker_line(marker) == (
        r"bermuda_marker,area=living_room,floor=ground,label=sofa\ spot"
        rf' text="sofa spot",x=3.2,y=4.5,note="phone \"in\" pocket",duration_s=60.0 {int(T0 * 1000)}'
    )
    # A "walking" break: no position, no duration; the text field keeps the point valid.
    assert marker_line(Marker(T0, None, "walking", None, None, None)) == (
        f'bermuda_marker,label=walking text="walking" {int(T0 * 1000)}'
    )
    assert layout_lines([LayoutEntry(T0, "aa:01", "Lounge proxy", 1.0, 2.0, "ground")]) == [
        rf"bermuda_scanner,floor=ground,name=Lounge\ proxy,scanner=aa:01 x=1.0,y=2.0 {int(T0 * 1000)}"
    ]


def test_urls():
    assert write_url("http://h:8086/") == "http://h:8086/api/v2/write"
    assert write_url(" https://h/influx?x=1 ") == "https://h/influx/api/v2/write"
    assert safe_url("http://user:pw@h:8086/p?token=abc") == "http://h:8086/p"
    assert is_valid_url("https://h:8086")
    assert not is_valid_url("h:8086")
    assert not is_valid_url("ftp://h")
    assert not is_valid_url("")
    assert not is_valid_url(None)


# ---------------------------------------------------------------------------- writes


async def test_write_request_and_batching(hass: HomeAssistant, aioclient_mock):
    aioclient_mock.post(WRITE, side_effect=_responder(204))
    backend = await _backend(hass, max_lines=4)
    samples = [_sample(ts=T0 + i) for i in range(3)]  # 3 lines each: 9 lines, so 3 requests of at most 4
    assert await backend.async_record(samples)
    assert aioclient_mock.call_count == 3
    bodies = _bodies(aioclient_mock)
    assert [len(body.split("\n")) for body in bodies] == [4, 4, 1]
    assert sum(body.count("bermuda_position,") for body in bodies) == 3
    _method, url, _data, headers = aioclient_mock.mock_calls[0]
    assert url.query == {"org": "home", "bucket": "bermuda", "precision": "ms"}
    assert headers["Authorization"] == f"Token {TOKEN}"
    assert headers["Content-Type"].startswith("text/plain")

    assert await backend.async_record_marker(Marker(T0, None, "sofa", None, 1.0, 2.0))
    assert await backend.async_record_layout([LayoutEntry(T0, "aa:01", None, 1.0, 2.0, None)])
    assert await backend.async_record_layout([])
    assert await backend.async_record([])
    assert aioclient_mock.call_count == 5
    assert _bodies(aioclient_mock)[3].startswith("bermuda_marker,")
    await backend.async_stop()
    assert not backend.available
    assert not await backend.async_record(samples)


async def test_bad_samples_are_skipped(hass: HomeAssistant, aioclient_mock, caplog):
    aioclient_mock.post(WRITE, side_effect=_responder(204))
    backend = await _backend(hass)
    assert await backend.async_record([_sample(ts=float("nan")), _sample(addr=None), _sample()])
    assert backend.rejected == 2
    assert _bodies(aioclient_mock)[0].count("bermuda_position,") == 1
    assert "could not be stored" in caplog.text


@pytest.mark.parametrize("failure", [500, 503, 429, TimeoutError(), aiohttp.ClientConnectionError("refused")])
async def test_transient_failure_is_retried(hass: HomeAssistant, aioclient_mock, failure):
    aioclient_mock.post(WRITE, side_effect=_responder(failure, 204))
    backend = await _backend(hass)
    assert await backend.async_record([_sample()])
    assert aioclient_mock.call_count == 2
    assert backend.available


async def test_persistent_5xx_gives_the_batch_back(hass: HomeAssistant, aioclient_mock, caplog):
    aioclient_mock.post(WRITE, side_effect=_responder(502))
    backend = await _backend(hass, retry_delays=(0.0, 0.0, 0.0))
    assert not await backend.async_record([_sample()])
    assert aioclient_mock.call_count == 4  # the first try and three retries
    assert backend.available  # transient: the recorder keeps the batch
    assert "not accepting writes" in caplog.text


async def test_shutdown_does_not_retry(hass: HomeAssistant, aioclient_mock):
    aioclient_mock.post(WRITE, side_effect=_responder(500))
    backend = await _backend(hass)
    backend.begin_shutdown()
    assert not await backend.async_record([_sample()])
    assert aioclient_mock.call_count == 1


@pytest.mark.parametrize(("status", "words"), [(401, "refused the token"), (403, "refused the token"), (404, "bucket")])
async def test_auth_and_not_found_disable(hass: HomeAssistant, aioclient_mock, caplog, status, words):
    aioclient_mock.post(WRITE, side_effect=_responder(status))
    backend = await _backend(hass)
    with caplog.at_level(logging.DEBUG):
        assert not await backend.async_record([_sample()])
        assert not backend.available
        assert aioclient_mock.call_count == 1  # never retried
        assert not await backend.async_record([_sample()])
        assert aioclient_mock.call_count == 1  # and nothing more is sent
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert words in errors[0].getMessage()
    assert "Position history disabled" in errors[0].getMessage()
    assert TOKEN not in caplog.text


async def test_tls_error_disables(hass: HomeAssistant, aioclient_mock, caplog):
    err = aiohttp.ClientSSLError(aiohttp.client_reqrep.ConnectionKey("h", 443, True, True, None, None, None), OSError())
    aioclient_mock.post(WRITE, side_effect=_responder(err))
    backend = await _backend(hass)
    assert not await backend.async_record([_sample()])
    assert not backend.available
    assert "TLS/SSL" in caplog.text


async def test_refused_data_raises_data_error(hass: HomeAssistant, aioclient_mock):
    aioclient_mock.post(WRITE, side_effect=_responder(400))
    backend = await _backend(hass)
    with pytest.raises(HistoryDataError, match="HTTP 400"):
        await backend.async_record([_sample()])
    assert backend.available
    assert backend.rejected == 3


async def test_recorder_with_influx_401_drops_buffer_and_stops(hass: HomeAssistant, aioclient_mock, caplog):
    aioclient_mock.post(WRITE, side_effect=_responder(401))
    backend = InfluxHistoryBackend(hass, BASE, "home", "bermuda", TOKEN, retry_delays=())
    recorder = PositionHistoryRecorder(hass, backend, flush_interval=999.0)
    assert await recorder.async_start()
    assert recorder.record(_sample())
    await recorder.async_flush()
    assert not recorder.running
    assert recorder.buffered == 0
    assert recorder.dropped == 1
    assert not recorder.record(_sample(ts=T0 + 60))
    await recorder.async_stop()
    assert TOKEN not in caplog.text
    assert TOKEN not in repr(backend)


async def test_recorder_buffer_full_while_influx_is_down(hass: HomeAssistant, aioclient_mock, caplog):
    """Samples pile up while InfluxDB fails; past max_buffer the oldest go, with one warning."""
    aioclient_mock.post(WRITE, side_effect=_responder(503))
    backend = InfluxHistoryBackend(hass, BASE, "home", "bermuda", TOKEN, retry_delays=())
    recorder = PositionHistoryRecorder(hass, backend, flush_interval=999.0, batch_size=5, max_buffer=5)
    assert await recorder.async_start()
    for i in range(4):
        recorder.record(_sample(addr=f"aa:bb:cc:dd:ee:{i:02x}"))
    await recorder.async_flush()
    assert recorder.buffered == 4  # kept for the next try
    for i in range(4, 12):
        recorder.record(_sample(addr=f"aa:bb:cc:dd:ee:{i:02x}"))
    await hass.async_block_till_done()
    assert recorder.buffered <= 5
    assert recorder.dropped >= 7
    assert caplog.text.count("not keeping up") == 1
    backend.begin_shutdown()
    await recorder.async_stop()


# ---------------------------------------------------------------------------- config-flow validation


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (204, None),
        (400, None),  # the server checked token and bucket, then refused the empty body
        (401, ERROR_INVALID_AUTH),
        (403, ERROR_INVALID_AUTH),
        (404, ERROR_NOT_FOUND),
        (500, ERROR_CANNOT_CONNECT),
        (TimeoutError(), ERROR_CANNOT_CONNECT),
        (aiohttp.ClientConnectionError(), ERROR_CANNOT_CONNECT),
    ],
)
async def test_validate_influx(hass: HomeAssistant, aioclient_mock, outcome, expected):
    aioclient_mock.post(WRITE, side_effect=_responder(outcome))
    assert await async_validate_influx(hass, BASE, "home", "bermuda", TOKEN) == expected
    _method, url, data, headers = aioclient_mock.mock_calls[0]
    assert not data  # nothing is written
    assert url.query["bucket"] == "bermuda"
    assert headers["Authorization"] == f"Token {TOKEN}"


async def test_validate_influx_bad_url_and_tls(hass: HomeAssistant, aioclient_mock):
    assert await async_validate_influx(hass, "influx:8086", "o", "b", TOKEN) == ERROR_INVALID_URL
    assert aioclient_mock.call_count == 0
    err = aiohttp.ClientSSLError(aiohttp.client_reqrep.ConnectionKey("h", 443, True, True, None, None, None), OSError())
    aioclient_mock.post(WRITE, side_effect=_responder(err))
    assert await async_validate_influx(hass, BASE, "o", "b", TOKEN, verify_ssl=False) == ERROR_SSL
