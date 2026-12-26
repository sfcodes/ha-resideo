"""Stream-side tests: event parsing + location grouping (no live socket)."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta

import aiohttp
import pytest
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from custom_components.resideo.aioresideo import (
    ResideoChangeConfirm,
    ResideoLiveFeed,
    ResideoStream,
    ResideoUnknownEvent,
    parse_event,
)
from custom_components.resideo.aioresideo.client import ResideoClient
from custom_components.resideo.aioresideo.const import SIGNALR_FEED_RECONNECT_MARGIN
from custom_components.resideo.aioresideo.exceptions import (
    ResideoConnectionError,
    ResideoUnavailableError,
)


def test_parse_live_feed_setpoint(fixture_loader) -> None:
    ev = parse_event(fixture_loader("live_setpoint.json"))
    assert isinstance(ev, ResideoLiveFeed)
    assert ev.device_id == "AABBCCDDEEFF"
    assert ev.property_name == "Setpoint"
    assert ev.value["CoolSetpoint"] == 77
    assert ev.subscription_expiration == "2026-06-19T18:38:10+00:00"


def test_parse_from_raw_string(fixture_loader) -> None:
    # the hub delivers each ``events`` argument as a JSON STRING, not a dict
    ev = parse_event(json.dumps(fixture_loader("live_operation_status.json")))
    assert isinstance(ev, ResideoLiveFeed)
    assert ev.property_name == "OperationStatus"
    assert ev.value["Mode"] == "Heat"


def test_parse_change_request(fixture_loader) -> None:
    ev = parse_event(fixture_loader("change_request_success.json"))
    assert isinstance(ev, ResideoChangeConfirm)
    assert ev.success is True
    assert ev.transaction_id == "RHIE-qLo2sThYMXL"
    assert ev.change_name == "changeSetpoint"
    assert ev.change_direction == "AppInitiated"


def test_parse_garbage_returns_none() -> None:
    assert parse_event("not json") is None
    assert parse_event({"Body": {}}) is None
    assert parse_event(123) is None  # type: ignore[arg-type]


def test_a_notification_of_an_unknown_type_is_kept_as_it_arrived() -> None:
    """The type and body are made up: what matters is that neither has to be known."""
    event = parse_event({"NotificationType": "SomethingElse", "DeviceId": "D", "Body": {"a": 1}})
    assert event == ResideoUnknownEvent("D", "SomethingElse", {"a": 1})


def test_iter_locations(accounts) -> None:
    targets = ResideoClient.iter_locations(accounts)
    assert len(targets) == 1
    target = targets[0]
    assert target.node_id == (
        "Q29uc3VtZXJEZXZpY2VMb2NhdGlvbjowMDAwMDAwMC0wMDAwLTAwMDAtMDAwMC0wMDAwMDAwMDAwMDA="
    )
    assert target.name == "Home"
    # all devices in the location (thermostat + smoke); the caller intersects with thermostats
    assert target.device_ids == ("AABBCCDDEEFF", "DDEEFFAABBCC")


def _stream() -> ResideoStream:
    return ResideoStream(None, "node", ["AABBCCDDEEFF"], lambda _ev: None)


def test_feed_expiry_accepts_a_future_stamp() -> None:
    """A believable SubscriptionExpiration shortens/sets the pre-expiry reconnect deadline."""
    stream = _stream()
    soon = datetime.now(UTC) + timedelta(seconds=SIGNALR_FEED_RECONNECT_MARGIN + 300)
    stream._note_expiry(soon.isoformat())
    assert stream._feed_expiry == pytest.approx(soon.timestamp())


def test_feed_expiry_ignores_a_stale_stamp() -> None:
    """The cloud stamps pushes with an already-expired SubscriptionExpiration (observed ~800s
    stale). Adopting it would trip the pre-expiry reconnect on the next keepalive tick, and since
    every push carries one the client would reconnect every ~16s forever."""
    stream = _stream()
    stream._feed_expiry = time.time() + 600  # the TTL fallback set at connect
    for stale in (
        datetime.now(UTC) - timedelta(seconds=812),  # observed live, 2026-08-21
        datetime.now(UTC) + timedelta(seconds=SIGNALR_FEED_RECONNECT_MARGIN - 1),  # inside margin
    ):
        stream._note_expiry(stale.isoformat())
        assert stream._feed_expiry == pytest.approx(time.time() + 600, abs=5)  # unchanged
    stream._note_expiry("not-a-timestamp")
    assert stream._feed_expiry == pytest.approx(time.time() + 600, abs=5)


@pytest.mark.parametrize(("failed_attempts", "reported"), [(1, 0), (2, 1), (3, 2)])
async def test_one_failed_reconnect_is_not_reported(
    monkeypatch: pytest.MonkeyPatch, failed_attempts: int, reported: int
) -> None:
    """A reconnect that fails once and works a second later leaves the entities alone
    (issue #25); from the second failure in a row on, each one is reported."""
    errors: list[Exception] = []
    stream = ResideoStream(None, "node", ["AABBCCDDEEFF"], lambda _ev: None, on_error=errors.append)
    attempts = 0

    async def connect_once() -> None:
        nonlocal attempts
        attempts += 1
        if attempts <= failed_attempts:
            raise ResideoConnectionError("SignalR WSS connect failed")

    async def recv_loop() -> None:
        stream._closing = True  # the connection came up: end the supervisor

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(stream, "_connect_once", connect_once)
    monkeypatch.setattr(stream, "_recv_loop", recv_loop)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    await stream.async_run()

    assert attempts == failed_attempts + 1
    assert len(errors) == reported


async def test_a_refused_reconnect_is_reported_the_first_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 503 is Resideo refusing, which the repair card is for; it does not wait for a retry."""
    errors: list[Exception] = []
    stream = ResideoStream(None, "node", ["AABBCCDDEEFF"], lambda _ev: None, on_error=errors.append)

    async def connect_once() -> None:
        stream._closing = True
        raise ResideoUnavailableError("POST .../negotiate -> 503", service_message=None)

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(stream, "_connect_once", connect_once)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    await stream.async_run()

    assert len(errors) == 1


async def test_a_connection_that_fails_after_connecting_every_time_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Connecting is not enough to start over: a subscribe the cloud refuses on every attempt
    connects each time, and has to surface from the second one on."""
    errors: list[Exception] = []
    stream = ResideoStream(None, "node", ["AABBCCDDEEFF"], lambda _ev: None, on_error=errors.append)
    attempts = 0

    async def connect_once() -> None:
        nonlocal attempts
        attempts += 1

    async def recv_loop() -> None:
        if attempts == 3:
            stream._closing = True
            return
        raise ResideoConnectionError("SubscribeSignalRV2 rejected: no")

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(stream, "_connect_once", connect_once)
    monkeypatch.setattr(stream, "_recv_loop", recv_loop)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    await stream.async_run()

    assert len(errors) == 1


class _RefusingSession:
    """A session whose WebSocket upgrade the server refuses, the way aiohttp reports it."""

    async def ws_connect(self, url: str, *, headers: dict[str, str], **_kwargs: object) -> None:
        request = aiohttp.RequestInfo(
            URL(url), "GET", CIMultiDictProxy(CIMultiDict(headers)), URL(url)
        )
        raise aiohttp.WSServerHandshakeError(
            request, (), status=401, message="Invalid response status"
        )


class _RefusedClient:
    session = _RefusingSession()

    async def async_signalr_negotiate(self) -> dict[str, str]:
        url = "wss://example.service.signalr.net/client/?hub=h&id=made-up-id"
        return {"wss_url": url, "access_token": "made-up-jwt"}


async def test_a_refused_upgrade_does_not_put_the_access_token_in_the_error() -> None:
    """aiohttp prints the request URL in the error for a refused upgrade and the request
    headers in its repr; the token is in the headers, and the connection's id in the URL. The
    error raised from it is logged and shown on the integration's card."""
    stream = ResideoStream(_RefusedClient(), "node", ["AABBCCDDEEFF"], lambda _ev: None)

    with pytest.raises(ResideoConnectionError) as raised:
        await stream.async_connect_once_or_raise()

    assert "made-up" not in str(raised.value)
    assert "made-up" not in repr(raised.value)
    assert "401" in str(raised.value)
    # A logged traceback prints the cause and the context too.
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__


async def test_the_upgrade_carries_the_access_token_in_its_header_only() -> None:
    """Without it Azure refuses the connection and there is no live feed at all."""
    sent: dict[str, object] = {}

    class Session:
        async def ws_connect(self, url: str, *, headers: dict[str, str], **_kwargs: object) -> None:
            sent.update(url=url, headers=headers)
            raise aiohttp.ClientConnectionError

    class Client(_RefusedClient):
        session = Session()

    stream = ResideoStream(Client(), "node", ["AABBCCDDEEFF"], lambda _ev: None)
    with pytest.raises(ResideoConnectionError):
        await stream.async_connect_once_or_raise()

    assert sent["headers"]["Authorization"] == "Bearer made-up-jwt"
    assert "made-up-jwt" not in sent["url"]


async def test_an_error_after_every_connect_is_retried_less_and_less_often(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each attempt costs a negotiate and a full read of every thermostat. A connection that
    ran starts the wait over."""
    stream = ResideoStream(None, "node", ["AABBCCDDEEFF"], lambda _ev: None)
    attempts = 0
    waits: list[float] = []

    async def connect_once() -> None:
        nonlocal attempts
        attempts += 1

    async def recv_loop() -> None:
        if attempts == 4:
            return
        if attempts == 6:
            stream._closing = True
        raise ResideoConnectionError("SubscribeSignalRV2 rejected: no")

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(stream, "_connect_once", connect_once)
    monkeypatch.setattr(stream, "_recv_loop", recv_loop)
    monkeypatch.setattr(asyncio, "sleep", sleep)

    await stream.async_run()

    assert waits == [1.0, 2.0, 4.0, 1.0, 2.0]


async def test_a_failing_error_callback_does_not_end_the_supervisor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def on_error(_err: Exception) -> None:
        raise RuntimeError("the callback's own fault")

    stream = ResideoStream(None, "node", ["AABBCCDDEEFF"], lambda _ev: None, on_error=on_error)
    attempts = 0

    async def connect_once() -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 4:
            stream._closing = True
        raise ResideoConnectionError("SignalR WSS connect failed")

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(stream, "_connect_once", connect_once)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    await stream.async_run()

    assert attempts == 4


async def test_an_unexpected_error_does_not_end_the_supervisor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whatever goes wrong while a frame is handled, the stream reconnects. If the task ended
    instead, nothing would start it again and the entities would show old values as current."""
    errors: list[Exception] = []
    stream = ResideoStream(None, "node", ["AABBCCDDEEFF"], lambda _ev: None, on_error=errors.append)
    attempts = 0

    async def connect_once() -> None:
        nonlocal attempts
        attempts += 1

    async def recv_loop() -> None:
        if attempts == 3:
            stream._closing = True
            return
        raise TypeError("'int' object is not iterable")

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(stream, "_connect_once", connect_once)
    monkeypatch.setattr(stream, "_recv_loop", recv_loop)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    await stream.async_run()

    assert attempts == 3
    assert len(errors) == 1  # reported from the second failure in a row, like any other


@pytest.mark.parametrize(
    "frame",
    [
        '{"type": 1, "target": "events", "arguments": 5}',
        '{"type": 1, "target": "events", "arguments": {"a": 1}}',
        "[" * 100_000,
    ],
)
def test_a_frame_of_the_wrong_shape_is_ignored(frame: str) -> None:
    events: list[object] = []
    stream = ResideoStream(None, "node", ["AABBCCDDEEFF"], events.append)

    stream._handle_frame(frame)

    assert events == []
