"""Stream-side tests: event parsing + location grouping (no live socket)."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.resideo.aioresideo import (
    ResideoChangeConfirm,
    ResideoLiveFeed,
    ResideoStream,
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
    assert parse_event({"NotificationType": "SomethingElse", "Body": {}}) is None
    assert parse_event(123) is None  # type: ignore[arg-type]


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
