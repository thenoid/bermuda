"""The InfluxDB position-history backend: line protocol, batching, retries and failure handling."""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import time
from pathlib import Path

import aiohttp
import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMockResponse

from custom_components.bermuda.history import (
    MARKER_QUEUED,
    MARKER_SAVED,
    HistoryDataError,
    LayoutEntry,
    Marker,
    PositionHistoryRecorder,
    RangeObs,
)
from custom_components.bermuda import config_flow, history_influx
from custom_components.bermuda.history_influx import (
    ERROR_CANNOT_CONNECT,
    ERROR_INVALID_AUTH,
    ERROR_INVALID_URL,
    ERROR_NOT_FOUND,
    ERROR_ORG_REQUIRED,
    ERROR_REDIRECT,
    ERROR_REJECTED,
    ERROR_SSL,
    ERROR_URL_CREDENTIALS,
    InfluxCheck,
    InfluxHistoryBackend,
    async_validate_influx,
    format_field,
    format_line,
    is_valid_url,
    layout_lines,
    marker_line,
    redirect_target,
    safe_url,
    sample_lines,
    server_origin,
    url_error,
    write_url,
)

from .test_history import T0, _sample

BASE = "http://influx.test:8086"
WRITE = f"{BASE}/api/v2/write"
TOKEN = "s3cr3t-T0KEN-value"  # noqa: S105 - a test value


def _responder(*outcomes):
    """
    A side_effect that answers each request with the next outcome (the last one repeats).

    An outcome is a status, an exception to raise, or ``"hang"`` (never answer).
    """
    queue = list(outcomes)

    async def side_effect(method, url, data):
        outcome = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome == "hang":
            await asyncio.sleep(60)
        return AiohttpClientMockResponse(method, url, status=outcome, text=f"status {outcome}")

    return side_effect


async def _backend(hass, **kw) -> InfluxHistoryBackend:
    kw.setdefault("retry_delays", (0.0, 0.0))
    backend = InfluxHistoryBackend(hass, BASE, "home", "bermuda", TOKEN, **kw)
    assert await backend.async_start()
    return backend


def _bodies(aioclient_mock) -> list[str]:
    return [call[2].decode() for call in aioclient_mock.mock_calls]


def _spy_allow_redirects(aioclient_mock) -> list:
    """
    Record the ``allow_redirects`` argument of every request (aioclient_mock itself ignores it).

    Call it before the first request: the mock session binds ``match_request`` when it is created.
    """
    seen = []
    original = aioclient_mock.match_request

    async def spy(method, url, **kwargs):
        seen.append(kwargs.get("allow_redirects", "not passed"))
        return await original(method, url, **kwargs)

    aioclient_mock.match_request = spy
    return seen


def _redirect(status, location):
    async def side_effect(method, url, data):
        return AiohttpClientMockResponse(method, url, status=status, headers={"Location": location}, text="moved")

    return side_effect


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
    # The token is the only credential: aiohttp refuses a request with both.
    assert not is_valid_url("http://user:pw@h:8086/")
    assert url_error("http://user@h:8086/") == ERROR_URL_CREDENTIALS
    assert url_error("http://:pw@h:8086/") == ERROR_URL_CREDENTIALS
    assert url_error("ftp://h") == ERROR_INVALID_URL
    assert url_error("https://h:8086/influx") is None
    # The server a token belongs to: scheme, host and port (filled in), never the path.
    assert server_origin("http://H:8086/a") == server_origin(" http://h:8086 ") == ("http", "h", 8086)
    assert server_origin("https://h") == ("https", "h", 443)
    assert server_origin("http://h") != server_origin("https://h")
    assert server_origin("") is None
    assert server_origin("h:8086/x") is None
    assert server_origin(None) is None
    # Where a redirect points: resolved, without credentials, query or the write path.
    assert redirect_target(WRITE, "https://influx.test/api/v2/write?org=x") == "https://influx.test"
    assert redirect_target(WRITE, "/signin?next=1") == "http://influx.test:8086/signin"
    assert redirect_target(WRITE, "https://u:p@sso.test/login") == "https://sso.test/login"
    assert redirect_target(WRITE, None) == "no address given"


# ---------------------------------------------------------------------------- writes


async def test_write_request_and_batching(hass: HomeAssistant, aioclient_mock):
    aioclient_mock.post(WRITE, side_effect=_responder(204))
    backend = await _backend(hass, max_lines=7)
    samples = [_sample(ts=T0 + i) for i in range(3)]  # 3 lines each: 9 lines, in requests of at most 7
    assert await backend.async_record(samples)
    assert aioclient_mock.call_count == 2
    bodies = _bodies(aioclient_mock)
    # A sample's lines are never split over two requests.
    assert [len(body.split("\n")) for body in bodies] == [6, 3]
    assert sum(body.count("bermuda_position,") for body in bodies) == 3
    _method, url, _data, headers = aioclient_mock.mock_calls[0]
    assert url.query == {"org": "home", "bucket": "bermuda", "precision": "ms"}
    assert headers["Authorization"] == f"Token {TOKEN}"
    assert headers["Content-Type"].startswith("text/plain")

    assert await backend.async_record_marker(Marker(T0, None, "sofa", None, 1.0, 2.0))
    assert await backend.async_record_layout([LayoutEntry(T0, "aa:01", None, 1.0, 2.0, None)])
    assert await backend.async_record_layout([])
    assert await backend.async_record([])
    assert aioclient_mock.call_count == 4
    assert _bodies(aioclient_mock)[2].startswith("bermuda_marker,")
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


@pytest.mark.parametrize("status", [301, 302, 307, 308])
async def test_redirect_is_not_followed_and_disables(hass: HomeAssistant, aioclient_mock, caplog, status):
    """
    A redirect is a configuration error: never followed, never counted as written.

    Followed, a 302 to a proxy's sign-in page would answer 2xx to a GET (the
    batch counted as written, nothing stored), and a 307/308 would post the
    positions to a host nobody configured.
    """
    seen = _spy_allow_redirects(aioclient_mock)
    aioclient_mock.post(WRITE, side_effect=_redirect(status, "https://user:pw@sso.test/signin?rd=secret"))
    backend = await _backend(hass)
    with caplog.at_level(logging.DEBUG):
        assert not await backend.async_record([_sample()])
        assert not backend.available
        assert not await backend.async_record([_sample()])
        assert not await backend.async_record_marker(Marker(T0, None, "sofa", None, 1.0, 2.0))
    assert aioclient_mock.call_count == 1  # never retried, nothing more sent
    assert seen == [False]
    assert backend.rejected == 0  # not refused data: the recorder is told nothing was written
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert f"redirect (HTTP {status} to https://sso.test/signin)" in errors[0]
    assert "Position history disabled" in errors[0]
    assert TOKEN not in caplog.text
    assert "pw" not in caplog.text
    assert "secret" not in caplog.text


async def test_a_request_aiohttp_refuses_to_make_disables_instead_of_raising(
    hass: HomeAssistant, aioclient_mock, caplog
):
    """aiohttp raises ValueError (eg for a URL with a password next to the token): a config error, never raised."""
    err = ValueError("Cannot combine AUTHORIZATION header with AUTH argument or credentials encoded in URL")
    aioclient_mock.post(WRITE, side_effect=_responder(err))
    backend = await _backend(hass)
    assert not await backend.async_record([_sample()])
    assert not backend.available
    assert aioclient_mock.call_count == 1
    assert "Position history disabled" in caplog.text
    assert "ValueError" in caplog.text


async def test_refused_data_is_counted_and_skipped(hass: HomeAssistant, aioclient_mock, caplog):
    aioclient_mock.post(WRITE, side_effect=_responder(400))
    backend = await _backend(hass)
    # Nothing to retry: the sample is counted as rejected and the batch is done.
    assert await backend.async_record([_sample()])
    assert backend.available
    assert backend.rejected == 1
    assert "HTTP 400" in caplog.text
    assert aioclient_mock.call_count == 1  # never retried
    # A refused marker or layout raises, for the recorder to log and not retry.
    with pytest.raises(HistoryDataError, match="HTTP 400"):
        await backend.async_record_marker(Marker(T0, None, "sofa", None, 1.0, 2.0))
    with pytest.raises(HistoryDataError, match="HTTP 400"):
        await backend.async_record_layout([LayoutEntry(T0, "aa:01", None, 1.0, 2.0, None)])


async def test_one_refused_chunk_does_not_lose_the_rest_of_the_batch(hass: HomeAssistant, aioclient_mock):
    aioclient_mock.post(WRITE, side_effect=_responder(204, 400, 204))
    backend = await _backend(hass, max_lines=4)  # 3 lines per sample: one sample per request
    recorder = PositionHistoryRecorder(hass, backend, flush_interval=999.0)
    assert await recorder.async_start()
    for i in range(3):
        assert recorder.record(_sample(addr=f"aa:bb:cc:dd:ee:{i:02x}"))
    assert await recorder.async_flush() == 2
    assert aioclient_mock.call_count == 3, "the chunk after the refused one is still sent"
    assert "aa:bb:cc:dd:ee:02" in _bodies(aioclient_mock)[2]
    assert backend.rejected == 1
    assert recorder.stats["written"] == 2
    assert recorder.stats["dropped"] == 1, "only the refused chunk's sample is lost"
    assert recorder.buffered == 0
    await recorder.async_stop()


async def test_refused_chunk_is_not_sent_again_after_a_later_transient_failure(hass: HomeAssistant, aioclient_mock):
    """Only the chunks from the one that failed transiently are retried; the refused one is never resent."""
    aioclient_mock.post(WRITE, side_effect=_responder(400, 503, 204))
    backend = await _backend(hass, max_lines=4, retry_delays=())  # one sample per request, no retries in place
    recorder = PositionHistoryRecorder(hass, backend, flush_interval=999.0)
    assert await recorder.async_start()
    addresses = [f"aa:bb:cc:dd:ee:{i:02x}" for i in range(3)]
    for address in addresses:
        assert recorder.record(_sample(addr=address))
    assert await recorder.async_flush() == 0
    assert aioclient_mock.call_count == 2, "the third chunk waits for the next flush"
    assert backend.rejected == 1
    assert recorder.stats["dropped"] == 1
    assert recorder.buffered == 2, "the chunk that failed and the one after it are kept"

    assert await recorder.async_flush() == 2
    retried = _bodies(aioclient_mock)[2:]
    assert [addresses[1] in body for body in retried] == [True, False]
    assert [addresses[2] in body for body in retried] == [False, True]
    assert not [body for body in retried if addresses[0] in body], "the refused chunk is never resent"
    assert backend.rejected == 1, "counted once"
    assert recorder.stats["written"] == 2
    assert recorder.stats["dropped"] == 1
    assert recorder.buffered == 0
    await recorder.async_stop()


async def test_chunks_written_before_a_transient_failure_count_as_written(hass: HomeAssistant, aioclient_mock):
    aioclient_mock.post(WRITE, side_effect=_responder(204, 503, 204))
    backend = await _backend(hass, max_lines=4, retry_delays=())
    recorder = PositionHistoryRecorder(hass, backend, flush_interval=999.0)
    assert await recorder.async_start()
    for i in range(3):
        recorder.record(_sample(addr=f"aa:bb:cc:dd:ee:{i:02x}"))
    assert await recorder.async_flush() == 1
    assert recorder.buffered == 2
    assert await recorder.async_flush() == 2
    assert aioclient_mock.call_count == 4, "the written chunk is not sent again"
    assert recorder.stats["written"] == 3
    assert recorder.stats["dropped"] == 0
    await recorder.async_stop()


class _SlowBodyResponse(AiohttpClientMockResponse):
    """An answer whose status arrives but whose body then times out (or takes too long)."""

    def __init__(self, *args, body_error=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._body_error = body_error

    async def text(self, *args, **kwargs):
        if self._body_error is not None:
            raise self._body_error
        await asyncio.sleep(5)
        return await super().text(*args, **kwargs)


@pytest.mark.parametrize("body_error", [None, TimeoutError(), aiohttp.ServerTimeoutError("read")])
async def test_refusal_whose_body_times_out_is_still_a_refusal(hass: HomeAssistant, aioclient_mock, body_error):
    """A 4xx is classified by its status: a body that cannot be read in time does not make it a retry."""

    async def answer(method, url, data):
        return _SlowBodyResponse(method, url, status=400, body_error=body_error)

    aioclient_mock.post(WRITE, side_effect=answer)
    backend = await _backend(hass, timeout=0.05)
    assert await backend.async_record([_sample()]), "refused: done with, not handed back"
    assert backend.rejected == 1
    assert aioclient_mock.call_count == 1, "never retried"
    assert backend.available


async def test_auth_failure_whose_body_times_out_still_disables(hass: HomeAssistant, aioclient_mock):
    async def answer(method, url, data):
        return _SlowBodyResponse(method, url, status=401)

    aioclient_mock.post(WRITE, side_effect=answer)
    backend = await _backend(hass, timeout=0.05)
    assert not await backend.async_record([_sample()])
    assert not backend.available
    assert aioclient_mock.call_count == 1


async def test_http_408_is_retried(hass: HomeAssistant, aioclient_mock):
    aioclient_mock.post(WRITE, side_effect=_responder(408, 204))
    backend = await _backend(hass)
    assert await backend.async_record([_sample()])
    assert aioclient_mock.call_count == 2
    assert backend.rejected == 0


async def test_shutdown_cuts_a_running_retry_loop_short(hass: HomeAssistant, aioclient_mock, caplog):
    """begin_shutdown() during a retry back-off: no more attempts, and the write ends by the deadline."""
    aioclient_mock.post(WRITE, side_effect=_responder(503))
    backend = await _backend(hass, retry_delays=(30.0, 30.0), shutdown_budget=0.2)
    write = asyncio.get_running_loop().create_task(backend.async_record([_sample()]))
    for _ in range(5):
        await asyncio.sleep(0)
    assert aioclient_mock.call_count == 1  # now waiting 30 s before the second attempt
    started = time.monotonic()
    backend.begin_shutdown()
    assert await asyncio.wait_for(write, 2) is False
    assert time.monotonic() - started < 1.0
    assert aioclient_mock.call_count == 1, "no retry once shutting down"
    assert "of shutdown; they are dropped" in caplog.text
    # Past the deadline nothing more is sent.
    assert not await backend.async_record([_sample(ts=T0 + 1)])
    assert aioclient_mock.call_count == 1


async def test_shutdown_cuts_a_hanging_request_short(hass: HomeAssistant, aioclient_mock):
    aioclient_mock.post(WRITE, side_effect=_responder("hang"))
    backend = await _backend(hass, shutdown_budget=0.2)
    write = asyncio.get_running_loop().create_task(backend.async_record([_sample()]))
    for _ in range(5):
        await asyncio.sleep(0)
    backend.begin_shutdown()
    assert await asyncio.wait_for(write, 2) is False
    assert backend.available


async def test_recorder_stop_while_influx_is_down_is_bounded(hass: HomeAssistant, aioclient_mock, caplog):
    """Reloading or stopping HA while InfluxDB is down: async_stop() returns within the shutdown budget."""
    aioclient_mock.post(WRITE, side_effect=_responder(503))
    backend = InfluxHistoryBackend(hass, BASE, "home", "bermuda", TOKEN, retry_delays=(30.0,), shutdown_budget=0.3)
    recorder = PositionHistoryRecorder(hass, backend, flush_interval=999.0, batch_size=1)
    assert await recorder.async_start()
    recorder.record(_sample())  # a full batch: the flush starts, fails once and backs off for 30 s
    for _ in range(5):
        await asyncio.sleep(0)
    assert aioclient_mock.call_count == 1
    recorder.record(_sample(addr="aa:bb:cc:dd:ee:99"))
    started = time.monotonic()
    await asyncio.wait_for(recorder.async_stop(), 3)
    assert time.monotonic() - started < 2.0
    assert "could not be written before shutdown" in caplog.text
    assert recorder.stats["dropped"] == 2


async def test_marker_is_one_short_request_then_queued(hass: HomeAssistant, aioclient_mock):
    """While InfluxDB is down a marker answers fast, is queued, and is written with the next flush."""
    aioclient_mock.post(WRITE, side_effect=_responder(503, "hang", 204))
    backend = InfluxHistoryBackend(hass, BASE, "home", "bermuda", TOKEN, marker_timeout=0.1)
    recorder = PositionHistoryRecorder(hass, backend, flush_interval=999.0, marker_timeout=1.0)
    assert await recorder.async_start()
    started = time.monotonic()
    assert await recorder.async_record_marker(Marker(T0, None, "sofa", None, 1.0, 2.0)) == MARKER_QUEUED
    assert aioclient_mock.call_count == 1, "not retried in place"
    assert await recorder.async_record_marker(Marker(T0 + 1, None, "desk", None, 1.0, 2.0)) == MARKER_QUEUED
    assert time.monotonic() - started < 1.0
    assert recorder.pending_markers == 2
    await recorder.async_flush()
    assert recorder.pending_markers == 0
    bodies = _bodies(aioclient_mock)
    assert bodies[-2].startswith("bermuda_marker,label=sofa ")
    assert bodies[-1].startswith("bermuda_marker,label=desk ")
    assert await recorder.async_record_marker(Marker(T0 + 2, None, "bed", None, 1.0, 2.0)) == MARKER_SAVED
    await recorder.async_stop()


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
    result = await async_validate_influx(hass, BASE, "home", "bermuda", TOKEN)
    assert (result.error if result else None) == expected
    _method, url, data, headers = aioclient_mock.mock_calls[0]
    # One real point, written exactly like the history: only a 2xx proves the settings work.
    assert data.decode().startswith("bermuda_check ok=true ")
    assert url.query == {"org": "home", "bucket": "bermuda", "precision": "ms"}
    assert headers["Authorization"] == f"Token {TOKEN}"


async def test_validate_influx_400_is_a_failure_with_the_servers_message(hass: HomeAssistant, aioclient_mock):
    async def answer(method, url, data):
        body = '{"code":"invalid","message":"failed to parse\\n line 1: bad timestamp"}'
        return AiohttpClientMockResponse(method, url, status=400, text=body)

    aioclient_mock.post(WRITE, side_effect=answer)
    result = await async_validate_influx(hass, BASE, "home", "bermuda", TOKEN)
    assert result == InfluxCheck(ERROR_REJECTED, "HTTP 400: failed to parse line 1: bad timestamp")
    # A body that is not JSON is shown as it is.
    aioclient_mock.clear_requests()
    aioclient_mock.post(WRITE, side_effect=_responder(400))
    result = await async_validate_influx(hass, BASE, "home", "bermuda", TOKEN)
    assert result == InfluxCheck(ERROR_REJECTED, "HTTP 400: status 400")


@pytest.mark.parametrize("org", ["", "   "])
async def test_validate_influx_requires_an_org(hass: HomeAssistant, aioclient_mock, org):
    """InfluxDB 2.x refuses every write without an org, so a missing one is caught before saving."""
    aioclient_mock.post(WRITE, side_effect=_responder(204))
    assert await async_validate_influx(hass, BASE, org, "bermuda", TOKEN) == InfluxCheck(ERROR_ORG_REQUIRED)
    assert aioclient_mock.call_count == 0


async def test_validate_influx_bad_url_and_tls(hass: HomeAssistant, aioclient_mock):
    assert await async_validate_influx(hass, "influx:8086", "o", "b", TOKEN) == InfluxCheck(ERROR_INVALID_URL)
    assert aioclient_mock.call_count == 0
    err = aiohttp.ClientSSLError(aiohttp.client_reqrep.ConnectionKey("h", 443, True, True, None, None, None), OSError())
    aioclient_mock.post(WRITE, side_effect=_responder(err))
    check = await async_validate_influx(hass, BASE, "o", "b", TOKEN, verify_ssl=False)
    assert check == InfluxCheck(ERROR_SSL)


@pytest.mark.parametrize("status", [302, 307])
async def test_validate_influx_reports_a_redirect_with_its_target(hass: HomeAssistant, aioclient_mock, status):
    seen = _spy_allow_redirects(aioclient_mock)
    aioclient_mock.post(WRITE, side_effect=_redirect(status, "https://influx.example:8086/api/v2/write?org=home"))
    result = await async_validate_influx(hass, BASE, "home", "bermuda", TOKEN)
    # The final address to enter instead, without the write path or query.
    assert result == InfluxCheck(ERROR_REDIRECT, f"HTTP {status} to https://influx.example:8086")
    assert seen == [False]
    assert aioclient_mock.call_count == 1


async def test_validate_influx_refuses_credentials_in_the_url(hass: HomeAssistant, aioclient_mock):
    aioclient_mock.post(WRITE, side_effect=_responder(204))
    check = await async_validate_influx(hass, "http://user:pw@influx.test:8086", "home", "bermuda", TOKEN)
    assert check == InfluxCheck(ERROR_URL_CREDENTIALS)
    assert aioclient_mock.call_count == 0
    # Should aiohttp still refuse the request, that is a form error, not an exception.
    aioclient_mock.clear_requests()
    aioclient_mock.post(WRITE, side_effect=_responder(ValueError("refused")))
    assert await async_validate_influx(hass, BASE, "home", "bermuda", TOKEN) == InfluxCheck(ERROR_INVALID_URL)


def test_error_keys_are_translated_and_not_duplicated_as_literals():
    """Every error key the InfluxDB code exports has an English text, and the options flow uses the constants."""
    errors = {name: value for name, value in vars(history_influx).items() if name.startswith("ERROR_")}
    assert {"ERROR_ORG_REQUIRED", "ERROR_BUCKET_REQUIRED", "ERROR_TOKEN_REQUIRED"} <= set(errors)
    en = json.loads((Path(config_flow.__file__).parent / "translations" / "en.json").read_text(encoding="utf-8"))
    assert not [value for value in errors.values() if value not in en["options"]["error"]]
    tree = ast.parse(Path(config_flow.__file__).read_text(encoding="utf-8"))
    literals = {node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)}
    assert not literals & set(errors.values()), "use history_influx.ERROR_* instead of repeating the key"


async def test_layout_snapshot_points_share_a_time_and_an_empty_one_writes_nothing(hass: HomeAssistant, aioclient_mock):
    snapshot = [LayoutEntry(T0, "aa:01", None, 1.0, 2.0, None), LayoutEntry(T0, "aa:02", "Hall", 3.0, 4.0, "g")]
    lines = layout_lines(snapshot)
    assert len(lines) == 2
    assert {line.rsplit(" ", 1)[1] for line in lines} == {str(int(T0 * 1000))}
    assert layout_lines([LayoutEntry(T0, "", None, 0.0, 0.0, None)]) == []
    aioclient_mock.post(WRITE, side_effect=_responder(204))
    backend = await _backend(hass)
    assert await backend.async_record_layout([LayoutEntry(T0, "", None, 0.0, 0.0, None)])
    assert aioclient_mock.call_count == 0
