"""Client transport tests — headers, 401-retry, timeout mapping, single-flight refresh.

HTTP is mocked at the aiohttp layer with ``aioresponses``; no live API is touched.
"""

from __future__ import annotations

import asyncio
import logging
import time

import aiohttp
import pytest
from aioresponses import CallbackResult, aioresponses
from yarl import URL

from custom_components.resideo.aioresideo import body
from custom_components.resideo.aioresideo import client as client_module
from custom_components.resideo.aioresideo.client import ResideoClient, ResideoCommand
from custom_components.resideo.aioresideo.const import (
    API_BASE_URL,
    OAUTH_TOKEN_URL,
    OCP_APIM_SUBSCRIPTION_KEY,
    SIGNALR_NEGOTIATE_URL,
    THERMOSTAT_V1,
    THERMOSTAT_V2,
)
from custom_components.resideo.aioresideo.exceptions import (
    ResideoApiError,
    ResideoAuthError,
    ResideoConnectionError,
    ResideoError,
    ResideoUnavailableError,
)
from tests.homes import load_home

MAC = "AABBCCDDEEFF"
# Reads of the shadow/configuration use v2 (the {DeviceId, Reported, Desired} wrapper); /priority,
# /group/0/rooms and every command use v1. See const.py.
DEVICE_URL = f"{API_BASE_URL}{THERMOSTAT_V2.format(mac=MAC)}"
DEVICE_URL_V1 = f"{API_BASE_URL}{THERMOSTAT_V1.format(mac=MAC)}"


@pytest.fixture
async def session():
    async with aiohttp.ClientSession() as s:
        yield s


def _fresh_client(session: aiohttp.ClientSession, **kwargs) -> ResideoClient:
    """A client whose access token is valid for the whole test (no refresh needed)."""
    return ResideoClient(
        session,
        refresh_token="rt",
        access_token="at",
        expires_at=time.time() + 3600,
        **kwargs,
    )


async def test_request_sends_required_headers(session) -> None:
    """Every call must carry the bearer token AND the Azure APIM subscription key."""
    client = _fresh_client(session)
    seen_headers: dict = {}

    def capture(url, **kwargs):
        seen_headers.update(kwargs["headers"])
        return CallbackResult(status=200, payload={"DeviceId": MAC})

    with aioresponses() as m:
        m.get(DEVICE_URL, callback=capture)
        data = await client.get_device(MAC)

    assert data == {"DeviceId": MAC}
    assert seen_headers["Authorization"] == "Bearer at"
    assert seen_headers["Ocp-Apim-Subscription-Key"] == OCP_APIM_SUBSCRIPTION_KEY
    assert "User-Agent" in seen_headers


async def test_write_carries_channel_id_and_returns_transaction(session) -> None:
    """Writes inject ChannelId and hand back the 202 TransactionId body."""
    client = _fresh_client(session)
    seen_body: dict = {}

    def capture(url, **kwargs):
        seen_body.update(kwargs["json"])
        return CallbackResult(status=202, payload={"TransactionId": "tx-1"})

    with aioresponses() as m:
        m.put(f"{DEVICE_URL_V1}/coolSetpoint", callback=capture)
        result = await client.set_cool_setpoint(MAC, 74)

    assert result == {"TransactionId": "tx-1"}
    assert seen_body["ChannelId"] == "ds-notification-service"
    assert seen_body["SetpointValue"] == 74.0
    assert seen_body["SetpointStatus"] == "PermanentHold"


async def test_command_callback_gets_the_body_as_sent_and_the_result(session) -> None:
    seen: list[ResideoCommand] = []
    client = _fresh_client(session, command_cb=seen.append)

    with aioresponses() as m:
        m.put(f"{DEVICE_URL_V1}/coolSetpoint", status=202, payload={"TransactionId": "tx-1"})
        await client.set_cool_setpoint(MAC, 74)

    (command,) = seen
    assert command.mac == MAC
    assert command.command == "coolSetpoint"
    assert command.body == {
        "SetpointStatus": "PermanentHold",
        "SetpointValue": 74.0,
        "ChannelId": "ds-notification-service",
    }
    assert command.result == {"TransactionId": "tx-1"}
    assert command.error is None


async def test_command_callback_gets_a_refused_write_and_the_error_still_raises(session) -> None:
    """A rejected body is the evidence that matters most, so it is reported, not swallowed."""
    seen: list[ResideoCommand] = []
    client = _fresh_client(session, command_cb=seen.append)

    with aioresponses() as m:
        m.put(f"{DEVICE_URL_V1}/freezeProtection", status=400, payload={"error": "bad value"})
        with pytest.raises(ResideoApiError):
            await client.set_freeze_protection(MAC, 41)

    (command,) = seen
    assert command.command == "freezeProtection"
    assert command.body["LowLimitDegrees"] == 41
    assert command.result is None
    assert isinstance(command.error, ResideoApiError)
    assert command.error.status == 400
    assert command.error.body == {"error": "bad value"}


async def test_display_commands_send_the_blocks_a_thermostat_reports(session) -> None:
    """The bodies are the blocks of /configuration, with the two levels under other names."""
    reported = load_home("elitepro-s1200-redlink")["data"]["devices"][0]["configuration"]["Reported"]
    backlight = reported["Backlight"]
    idle_screen = reported["DisplayConfiguration"]["IdleScreenConfiguration"]
    seen: list[ResideoCommand] = []
    client = _fresh_client(session, command_cb=seen.append)

    with aioresponses() as m:
        m.put(f"{DEVICE_URL_V1}/backlightConfiguration", status=202, payload={"TransactionId": "t1"})
        m.put(f"{DEVICE_URL_V1}/backlightConfiguration", status=202, payload={"TransactionId": "t2"})
        m.put(f"{DEVICE_URL_V1}/displayConfiguration", status=202, payload={"TransactionId": "t3"})
        await client.set_backlight_configuration(
            MAC,
            active=backlight["Active"],
            inactive=backlight["Inactive"],
            auto=backlight["AutoBacklightLevel"],
            remote_change_indication=backlight["RemoteChangeIndication"],
            auto_level=backlight["AutoLevel"],
        )
        await client.set_backlight_configuration(
            MAC, active=10, inactive=10, auto=False, remote_change_indication=True
        )
        await client.set_display_configuration(MAC, idle_screen)

    with_auto, without_auto, display = (command.body for command in seen)
    assert with_auto == {
        "ActiveIntensity": 10,
        "InactiveIntensity": 10,
        "AutoBacklightLevel": True,
        "RemoteChangeIndication": True,
        "AutoLevel": 5,
        "ChannelId": "ds-notification-service",
    }
    assert "AutoLevel" not in without_auto
    assert display == {
        "IdleScreenConfiguration": idle_screen,
        "ChannelId": "ds-notification-service",
    }


async def test_humidity_setpoints_send_the_bodies_a_device_confirmed(session) -> None:
    """The bodies are the ones a home's thermostat accepted and confirmed."""
    device = load_home("elitepro-s1200-eim-redlink")["data"]["devices"][0]
    confirmed = {
        write["command"]: write["body"]
        for write in device["writes"]
        if (write.get("confirmation") or {}).get("success")
    }
    seen: list[ResideoCommand] = []
    client = _fresh_client(session, command_cb=seen.append)

    with aioresponses() as m:
        m.put(f"{DEVICE_URL_V1}/humidifier/setpoint", status=202, payload={"TransactionId": "t1"})
        m.put(f"{DEVICE_URL_V1}/dehumidifier/setpoint", status=202, payload={"TransactionId": "t2"})
        await client.set_humidifier_setpoint(
            MAC, confirmed["humidifier/setpoint"]["SetPointValue"]
        )
        await client.set_dehumidifier_setpoint(
            MAC, confirmed["dehumidifier/setpoint"]["SetPointValue"]
        )

    assert [(command.command, command.body) for command in seen] == [
        ("humidifier/setpoint", confirmed["humidifier/setpoint"]),
        ("dehumidifier/setpoint", confirmed["dehumidifier/setpoint"]),
    ]


async def test_401_refreshes_and_retries_once(session) -> None:
    """A stale-token 401 forces a refresh and retries exactly once with the new token."""
    client = _fresh_client(session)
    auth_headers: list[str] = []

    def capture_401(url, **kwargs):
        auth_headers.append(kwargs["headers"]["Authorization"])
        return CallbackResult(status=401)

    def capture_ok(url, **kwargs):
        auth_headers.append(kwargs["headers"]["Authorization"])
        return CallbackResult(status=200, payload={"DeviceId": MAC})

    with aioresponses() as m:
        m.get(DEVICE_URL, callback=capture_401)
        m.post(OAUTH_TOKEN_URL, payload={"access_token": "new", "expires_in": 3600})
        m.get(DEVICE_URL, callback=capture_ok)
        data = await client.get_device(MAC)

    assert data == {"DeviceId": MAC}
    assert auth_headers == ["Bearer at", "Bearer new"]


async def test_persistent_401_raises_auth_error(session) -> None:
    client = _fresh_client(session)
    with aioresponses() as m:
        m.get(DEVICE_URL, status=401)
        m.post(OAUTH_TOKEN_URL, payload={"access_token": "new", "expires_in": 3600})
        m.get(DEVICE_URL, status=401)
        with pytest.raises(ResideoAuthError):
            await client.get_device(MAC)


async def test_timeout_maps_to_connection_error(session) -> None:
    """aiohttp raises bare TimeoutError on total-timeout — it must not escape unmapped."""
    client = _fresh_client(session)
    with aioresponses() as m:
        m.get(DEVICE_URL, exception=TimeoutError())
        with pytest.raises(ResideoConnectionError):
            await client.get_device(MAC)


async def test_client_error_maps_to_connection_error(session) -> None:
    client = _fresh_client(session)
    with aioresponses() as m:
        m.get(DEVICE_URL, exception=aiohttp.ClientConnectionError("boom"))
        with pytest.raises(ResideoConnectionError):
            await client.get_device(MAC)


@pytest.mark.parametrize(
    "answer",
    [
        {"status": 401},
        {"status": 500},
        {"status": 503},
        {"exception": TimeoutError()},
        {"exception": aiohttp.ClientConnectionError(f"no route to {DEVICE_URL}")},
    ],
)
async def test_a_failed_request_names_the_route_not_the_mac(
    session, caplog: pytest.LogCaptureFixture, answer: dict
) -> None:
    """The error text reaches the log and the integration's card; so does the debug line."""
    client = _fresh_client(session)
    caplog.set_level(logging.DEBUG)
    with aioresponses() as m:
        m.get(DEVICE_URL, repeat=True, **answer)
        m.post(OAUTH_TOKEN_URL, payload={"access_token": "new", "expires_in": 3600})
        with pytest.raises(ResideoError) as excinfo:
            await client.get_device(MAC)
    assert "/thermostats/{mac}" in str(excinfo.value)
    assert MAC not in str(excinfo.value)
    assert MAC not in caplog.text


async def test_a_command_is_logged_without_the_mac(
    session, caplog: pytest.LogCaptureFixture
) -> None:
    client = _fresh_client(session)
    caplog.set_level(logging.DEBUG)
    with aioresponses() as m:
        m.put(f"{DEVICE_URL_V1}/coolSetpoint", status=202, payload={"TransactionId": "tx-1"})
        await client.set_cool_setpoint(MAC, 74)
    assert "command coolSetpoint" in caplog.text
    assert MAC not in caplog.text


async def test_api_error_carries_status_and_body(session) -> None:
    client = _fresh_client(session)
    with aioresponses() as m:
        m.get(DEVICE_URL, status=404, payload={"error": "no such device"})
        with pytest.raises(ResideoApiError) as excinfo:
            await client.get_device(MAC)
    assert excinfo.value.status == 404
    assert excinfo.value.body == {"error": "no such device"}


@pytest.mark.parametrize("body", ["not json", "[1, 2]", ""])
async def test_a_negotiate_answer_that_is_no_json_object_is_an_api_error(session, body) -> None:
    """An error the stream expects and retries, not one from reading a key off a string."""
    client = _fresh_client(session)
    with aioresponses() as m:
        m.post(SIGNALR_NEGOTIATE_URL, body=body)
        with pytest.raises(ResideoApiError):
            await client.async_signalr_negotiate()


AZURE_URL = "https://example.service.signalr.net/client/?hub=h"


async def test_negotiate_follows_the_answer_to_azure_signalr(session) -> None:
    client = _fresh_client(session)
    with aioresponses() as m:
        m.post(SIGNALR_NEGOTIATE_URL, payload={"url": AZURE_URL, "accessToken": "made-up-jwt"})
        m.post(
            "https://example.service.signalr.net/client/negotiate?hub=h",
            payload={"connectionToken": "made-up-id"},
        )
        negotiated = await client.async_signalr_negotiate()
        (call,) = m.requests[("POST", URL("https://example.service.signalr.net/client/negotiate?hub=h"))]
    # A redirect would pick the next address in place of the checked one.
    assert call.kwargs["allow_redirects"] is False
    # The token goes on the upgrade as a header, never in the URL.
    assert negotiated == {
        "wss_url": "wss://example.service.signalr.net/client/?hub=h&id=made-up-id",
        "access_token": "made-up-jwt",
    }


@pytest.mark.parametrize(
    "url",
    [
        "http://example.service.signalr.net/client/?hub=h",  # the token would travel in clear
        "https://192.168.1.1/client/?hub=h",
        "https://example.service.signalr.net.example.com/client/?hub=h",
        "https://example.service.signalr.net@192.168.1.1/client/?hub=h",
        "https://user:pass@example.service.signalr.net/client/?hub=h",
        "https://[::1%.service.signalr.net]/client/?hub=h",  # this machine, with a zone
        "https://example.service.signalr.net/reboot#",  # cuts off the path appended to it
        5,
    ],
)
async def test_negotiate_goes_nowhere_but_azure_signalr(session, url) -> None:
    """The answer names the address Home Assistant connects to next, from inside the home
    network. Anywhere else, no request is made."""
    client = _fresh_client(session)
    with aioresponses() as m:
        m.post(SIGNALR_NEGOTIATE_URL, payload={"url": url, "accessToken": "made-up-jwt"})
        with pytest.raises(ResideoApiError):
            await client.async_signalr_negotiate()
        assert len(m.requests) == 1


@pytest.mark.parametrize("headers", [{}, {"Content-Length": "4096"}])
async def test_a_body_past_the_size_limit_is_a_connection_error(
    session, monkeypatch: pytest.MonkeyPatch, headers: dict
) -> None:
    """Nothing else bounds what is read into Home Assistant's memory: the timeout limits the
    time a body takes, not its size."""
    monkeypatch.setattr(body, "MAX_BODY_BYTES", 1024)
    client = _fresh_client(session)
    with aioresponses() as m:
        m.get(DEVICE_URL, body="x" * 4096, headers=headers)
        with pytest.raises(ResideoConnectionError, match="too large"):
            await client.get_device(MAC)


async def test_a_connection_dropped_in_the_middle_of_a_body_is_a_connection_error(
    session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """aiohttp raises this one while the body is read, after the request itself succeeded."""

    async def dropped(_resp: aiohttp.ClientResponse) -> str:
        raise aiohttp.ClientPayloadError("Response payload is not completed")

    monkeypatch.setattr(client_module, "read_text", dropped)
    client = _fresh_client(session)
    with aioresponses() as m:
        m.get(DEVICE_URL, payload={})
        with pytest.raises(ResideoConnectionError, match="read failed"):
            await client.get_device(MAC)


# Resideo's edge answers a refused request with this, verbatim — captured live from
# api.resideo.com, which has served it for every /ris-public-api/* call since Sept 2026.
MAINTENANCE_BODY = {
    "statusCode": 503,
    "message": "The API is temporarily down for planned maintenance. Please try again later.",
}


@pytest.mark.parametrize(
    "content_type", ["text/html", "text/plain", "text/html; charset=no-such-charset"]
)
async def test_a_body_that_is_not_declared_json_is_still_read(session, content_type: str) -> None:
    """aiohttp guesses the charset of such a body from the whole of it, which is never kept here."""
    client = ResideoClient(session, access_token="tok", expires_at=time.time() + 3600)
    with aioresponses() as m:
        m.get(DEVICE_URL, status=503, payload=MAINTENANCE_BODY, content_type=content_type)
        with pytest.raises(ResideoUnavailableError) as exc:
            await client.get_device(MAC)
    assert exc.value.service_message == MAINTENANCE_BODY["message"]


async def test_503_is_an_unavailable_error_carrying_resideos_own_words(session) -> None:
    """A refused request must be distinguishable from any other failure, and must keep the
    text verbatim — it is the only thing Resideo tells the user."""
    client = _fresh_client(session)
    with aioresponses() as m:
        m.get(DEVICE_URL, status=503, payload=MAINTENANCE_BODY)
        with pytest.raises(ResideoUnavailableError) as excinfo:
            await client.get_device(MAC)
    err = excinfo.value
    # Still an API error, so every existing `except ResideoApiError` arm keeps working.
    assert isinstance(err, ResideoApiError)
    assert err.status == 503
    assert err.service_message == MAINTENANCE_BODY["message"]


async def test_503_without_a_json_body_still_classifies(session) -> None:
    """Front Door blanket blocks often return HTML or nothing — the classification can't
    depend on a parseable body."""
    client = _fresh_client(session)
    with aioresponses() as m:
        m.get(DEVICE_URL, status=503, body="<html>Service Unavailable</html>")
        with pytest.raises(ResideoUnavailableError) as excinfo:
            await client.get_device(MAC)
    assert excinfo.value.service_message is None


async def test_other_5xx_stays_a_plain_api_error(session) -> None:
    """502/504 are 'the backend broke', a genuinely transient story that must not be
    reported to the user as Resideo refusing us."""
    client = _fresh_client(session)
    for status in (500, 502, 504):
        with aioresponses() as m:
            m.get(DEVICE_URL, status=status)
            with pytest.raises(ResideoApiError) as excinfo:
                await client.get_device(MAC)
        assert not isinstance(excinfo.value, ResideoUnavailableError)
        assert excinfo.value.status == status


async def test_concurrent_refresh_is_single_flight(session) -> None:
    """Parallel callers must share ONE refresh (Auth0 reuse detection can revoke the grant)."""
    client = ResideoClient(session, refresh_token="rt")
    calls = 0

    async def fake_refresh(refresh_token: str) -> dict:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)  # hold the lock so the others must wait
        return {"access_token": "new", "refresh_token": "rt2", "expires_in": 3600}

    client._auth.refresh = fake_refresh  # type: ignore[method-assign]
    tokens = await asyncio.gather(*(client.async_ensure_token() for _ in range(5)))

    assert calls == 1
    assert set(tokens) == {"new"}
    assert client.refresh_token == "rt2"  # the rotated token was adopted


async def test_refresh_keeps_old_token_when_not_rotated_and_fires_callback(session) -> None:
    updates: list[dict] = []
    client = ResideoClient(session, refresh_token="rt", token_updated_cb=updates.append)
    with aioresponses() as m:
        # Auth0 does not always rotate: no refresh_token in the response.
        m.post(OAUTH_TOKEN_URL, payload={"access_token": "new", "expires_in": 3600})
        token = await client.async_ensure_token()
    assert token == "new"
    assert client.refresh_token == "rt"
    assert updates and updates[0]["refresh_token"] == "rt"


RATE_LIMITED = {"error": "access_denied", "error_description": "Global rate limit exceeded"}


async def test_rate_limited_refresh_keeps_the_unexpired_token(session) -> None:
    """The refresh runs 5 min before expiry; a 429 then costs nothing while the token lasts."""
    client = ResideoClient(
        session, refresh_token="rt", access_token="at", expires_at=time.time() + 120
    )
    with aioresponses() as m:
        m.post(OAUTH_TOKEN_URL, status=429, payload=RATE_LIMITED)
        assert await client.async_ensure_token() == "at"


async def test_rate_limited_refresh_is_not_retried_before_retry_after(session) -> None:
    """Every caller retrying a refused refresh at once is what keeps a rate limit going."""
    client = ResideoClient(session, refresh_token="rt")
    with aioresponses() as m:
        m.post(OAUTH_TOKEN_URL, status=429, payload=RATE_LIMITED, headers={"Retry-After": "30"})
        with pytest.raises(ResideoConnectionError):
            await client.async_ensure_token()
        with pytest.raises(ResideoConnectionError):
            await client.async_ensure_token()
        refreshes = sum(len(calls) for (method, _), calls in m.requests.items() if method == "POST")

    assert refreshes == 1


async def test_refresh_refused_without_retry_after_still_waits(session) -> None:
    """No capture shows Auth0's headers on the observed 429, so their absence must not mean
    a new refresh attempt on every request."""
    client = ResideoClient(
        session, refresh_token="rt", access_token="at", expires_at=time.time() + 120
    )
    with aioresponses() as m:
        m.post(OAUTH_TOKEN_URL, status=429, payload=RATE_LIMITED)
        assert await client.async_ensure_token() == "at"
        assert await client.async_ensure_token() == "at"
        refreshes = sum(len(calls) for (method, _), calls in m.requests.items() if method == "POST")

    assert refreshes == 1


async def test_rate_limited_refresh_is_retried_after_retry_after(session, monkeypatch) -> None:
    client = ResideoClient(session, refresh_token="rt")
    now = time.monotonic()
    with aioresponses() as m:
        m.post(OAUTH_TOKEN_URL, status=429, payload=RATE_LIMITED, headers={"Retry-After": "30"})
        m.post(OAUTH_TOKEN_URL, payload={"access_token": "new", "expires_in": 3600})
        with pytest.raises(ResideoConnectionError):
            await client.async_ensure_token()
        monkeypatch.setattr(time, "monotonic", lambda: now + 29)
        with pytest.raises(ResideoConnectionError, match="retrying in"):
            await client.async_ensure_token()
        monkeypatch.setattr(time, "monotonic", lambda: now + 31)
        assert await client.async_ensure_token() == "new"


async def test_failed_connection_during_a_refresh_is_retried_at_once(session) -> None:
    """Only a refusal waits. One dropped request during a reconnect used to hold every later
    call off for a minute, which showed as every entity unavailable."""
    client = ResideoClient(session, refresh_token="rt")
    with aioresponses() as m:
        m.post(OAUTH_TOKEN_URL, exception=aiohttp.ClientError("boom"))
        m.post(OAUTH_TOKEN_URL, payload={"access_token": "new", "expires_in": 3600})
        with pytest.raises(ResideoConnectionError):
            await client.async_ensure_token()
        assert await client.async_ensure_token() == "new"


async def test_invalid_refresh_token_raises_auth_error(session) -> None:
    client = ResideoClient(session, refresh_token="rt")
    with aioresponses() as m:
        m.post(OAUTH_TOKEN_URL, status=401)
        with pytest.raises(ResideoAuthError):
            await client.async_ensure_token()


@pytest.mark.parametrize(("action", "initial"), [("on", "off"), ("off", "on")])
async def test_balance_room_temperature_preserves_the_current_rooms(
    session, fixture_loader, device_shadow, action, initial
) -> None:
    write = fixture_loader("balance_write.json")
    assert write["confirmation"]["success"] is True
    settings = fixture_loader("balance.json")
    device_shadow["Reported"].update(settings[initial])
    position = settings[action]["TbmResponse"]["SwitchPosition"]
    body = write["request_body"]
    client = _fresh_client(session)
    with aioresponses() as m:
        for rooms in (body["Rooms"], body["Rooms"][1:]):
            device_shadow["Reported"]["TbmResponse"]["Rooms"] = rooms
            m.get(DEVICE_URL, payload=device_shadow)
            m.put(write["url"], status=write["status"], payload=write["response_body"])
            await client.set_temperature_balance(MAC, action == "on")
            sent = m.requests[(write["method"], URL(write["url"]))][-1].kwargs["json"]
            assert sent == {**body, "SwitchPosition": position, "Rooms": rooms}


@pytest.mark.parametrize("missing", ["Rooms", "SwitchPosition", "Online"])
async def test_no_balance_command_without_a_complete_read(
    session, fixture_loader, device_shadow, missing
) -> None:
    reported = device_shadow["Reported"]
    reported.update(fixture_loader("balance.json")["off"])
    del (reported if missing == "Online" else reported["TbmResponse"])[missing]
    with aioresponses() as m:
        m.get(DEVICE_URL, payload=device_shadow)
        with pytest.raises(ResideoError, match="temperature balance"):
            await _fresh_client(session).set_temperature_balance(MAC, True)
        assert not any(method == "PUT" for method, _ in m.requests)
