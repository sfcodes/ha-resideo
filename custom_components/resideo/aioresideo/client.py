"""Authenticated HTTP client for the Resideo consumer API (api.ha.resideo.com).

Async (aiohttp) port of the proven client in ``spikes/resideo_consumer.py``. Owns token
lifecycle (refresh on expiry via :class:`~aioresideo.auth.ResideoAuth`) and injects the two
mandatory headers on every call: the bearer token and the Azure APIM subscription key.

Reads return parsed JSON. Writes (``PUT`` commands under the thermostat endpoint) carry a
``ChannelId`` and return ``202 {"TransactionId": ...}`` — the device applies them within a
few seconds, so callers should re-read state to confirm.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import aiohttp
from yarl import URL

from .auth import ResideoAuth
from .body import read_text
from .const import (
    ACCOUNTS_ENDPOINT,
    API_BASE_URL,
    APP_USER_AGENT,
    DEFAULT_CHANNEL_ID,
    OCP_APIM_SUBSCRIPTION_KEY,
    REQUEST_TIMEOUT,
    SETPOINT_PERMANENT_HOLD,
    SIGNALR_HOST_SUFFIX,
    SIGNALR_NEGOTIATE_URL,
    THERMOSTAT_V1,
    THERMOSTAT_V2,
    TOKEN_REFRESH_MARGIN,
)
from .exceptions import (
    ResideoApiError,
    ResideoAuthError,
    ResideoConnectionError,
    ResideoError,
    ResideoUnavailableError,
    edge_message,
)
from .objects.account import ResideoLocation
from .objects.device import ResideoThermostat

# Called with the latest token dict whenever tokens are refreshed/rotated, so the caller
# (e.g. the HA integration) can persist the new refresh token. May be sync or async.
TokenUpdatedCallback = Callable[[dict[str, Any]], Awaitable[None] | None]


@dataclass(frozen=True)
class ResideoCommand:
    """One thermostat command as it went out, and how the cloud answered it."""

    mac: str
    command: str  # the route under the thermostat endpoint, e.g. ``coolSetpoint``
    body: dict[str, Any]  # as sent, ``ChannelId`` included
    result: dict[str, Any] | None = None  # the ``202`` body
    error: ResideoError | None = None  # set instead of ``result`` when the write failed


# Called once per thermostat command, accepted or refused, so the caller can keep a record of
# what was actually sent (the HA integration puts it in its diagnostics download).
CommandCallback = Callable[[ResideoCommand], None]

_LOGGER = logging.getLogger(__name__)

# A thermostat is addressed by its MAC, as one segment of the path. Log lines and error
# messages name the route instead: both end up in logs and on the integration's card, which
# people paste into public issues.
_MAC_IN_PATH = re.compile(r"(?<=/)[0-9A-Fa-f]{12}(?![0-9A-Fa-f])")


# A DNS name and nothing else: an IPv6 address can carry a zone, and "::1%.service.signalr.net"
# ends the right way too.
_SIGNALR_HOST = re.compile(rf"[a-z0-9.-]+{re.escape(SIGNALR_HOST_SUFFIX)}", re.ASCII)


def _is_signalr_url(url: object) -> bool:
    """Whether a negotiate answer's URL is an https address on Azure SignalR, and all of it is
    sent: a fragment would cut off the path this client appends."""
    if not isinstance(url, str):
        return False
    try:
        parsed = URL(url)
    except (ValueError, TypeError):
        return False
    return (
        parsed.scheme == "https"
        and _SIGNALR_HOST.fullmatch((parsed.host or "").lower()) is not None
        and parsed.user is None
        and parsed.password is None
        and not parsed.fragment
        and "#" not in url
    )


def _route(url: str) -> str:
    """The URL with the thermostat's MAC replaced by ``{mac}``."""
    return _MAC_IN_PATH.sub("{mac}", url)


class ResideoClient:
    """Token-managing, header-injecting client for api.ha.resideo.com."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        refresh_token: str | None = None,
        *,
        access_token: str | None = None,
        expires_at: float | None = None,
        token_updated_cb: TokenUpdatedCallback | None = None,
        command_cb: CommandCallback | None = None,
    ) -> None:
        self._session = session
        self._auth = ResideoAuth(session)
        self._refresh_token = refresh_token
        self._access_token = access_token
        self._expires_at = float(expires_at) if expires_at is not None else 0.0
        self._token_updated_cb = token_updated_cb
        self._command_cb = command_cb
        # Single-flight guard: Auth0 rotates refresh tokens with reuse detection, so two
        # concurrent refreshes with the same token can revoke the whole grant family.
        self._refresh_lock = asyncio.Lock()
        # time.monotonic() before which a refused refresh is not retried.
        self._refresh_not_before = 0.0

    @property
    def session(self) -> aiohttp.ClientSession:
        """The underlying aiohttp session (used by :class:`~aioresideo.stream.ResideoStream`)."""
        return self._session

    # -- tokens ---------------------------------------------------------------
    @property
    def refresh_token(self) -> str | None:
        """The current refresh token (may rotate after a refresh)."""
        return self._refresh_token

    @property
    def tokens(self) -> dict[str, Any]:
        """The current token snapshot (for persistence)."""
        return {
            "access_token": self._access_token,
            "refresh_token": self._refresh_token,
            "expires_at": self._expires_at,
        }

    def _apply_tokens(self, tok: dict[str, Any]) -> None:
        self._access_token = tok.get("access_token")
        if tok.get("refresh_token"):  # Auth0 doesn't always rotate; keep the old one if not
            self._refresh_token = tok["refresh_token"]
        self._expires_at = time.time() + int(tok.get("expires_in", 3600))

    async def _fire_token_updated(self) -> None:
        if self._token_updated_cb is None:
            return
        result = self._token_updated_cb(self.tokens)
        if inspect.isawaitable(result):
            await result

    def _token_is_fresh(self) -> bool:
        return bool(
            self._access_token and (self._expires_at - time.time()) > TOKEN_REFRESH_MARGIN
        )

    async def async_ensure_token(self) -> str:
        """Return a valid access token, refreshing it when within the expiry margin."""
        if self._token_is_fresh():
            return self._access_token  # type: ignore[return-value]
        async with self._refresh_lock:
            if self._token_is_fresh():  # a concurrent caller refreshed while we waited
                return self._access_token  # type: ignore[return-value]
            if not self._refresh_token:
                raise ResideoAuthError("No refresh token available — re-authenticate")
            # The refresh runs TOKEN_REFRESH_MARGIN early; until the token actually expires,
            # a failed refresh need not fail the request that needed it.
            unexpired = bool(self._access_token) and self._expires_at > time.time()
            wait = self._refresh_not_before - time.monotonic()
            if wait > 0:
                # Every request retrying a refused refresh is what keeps a rate limit going.
                if unexpired:
                    return self._access_token  # type: ignore[return-value]
                raise ResideoConnectionError(f"token refresh refused; retrying in {wait:.0f}s")
            try:
                new = await self._auth.refresh(self._refresh_token)
            except ResideoConnectionError as err:
                # Only a refusal waits. A timeout or a dropped connection is retried by the
                # caller's own backoff; making it wait too turned one failed request during a
                # reconnect into a minute of every entity unavailable.
                if err.retry_after is not None:
                    self._refresh_not_before = time.monotonic() + err.retry_after
                if unexpired:
                    _LOGGER.warning("Token refresh failed, keeping the current token: %s", err)
                    return self._access_token  # type: ignore[return-value]
                raise
            self._apply_tokens(new)
            await self._fire_token_updated()
            if not self._access_token:
                raise ResideoAuthError("Refresh succeeded but returned no access_token")
            return self._access_token

    # -- transport ------------------------------------------------------------
    async def _request(self, method: str, endpoint: str, *, _retry: bool = True, **kwargs: Any) -> Any:
        token = await self.async_ensure_token()
        url = endpoint if endpoint.startswith("http") else API_BASE_URL + endpoint
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            # Azure APIM subscription key (prod) — required by the command service.
            "Ocp-Apim-Subscription-Key": OCP_APIM_SUBSCRIPTION_KEY,
            "User-Agent": APP_USER_AGENT,
        }
        route = _route(url)
        try:
            resp = await self._session.request(
                method,
                url,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
                **kwargs,
            )
        except (aiohttp.ClientError, TimeoutError) as err:
            # aiohttp raises bare TimeoutError (not a ClientError) on total-timeout expiry.
            raise ResideoConnectionError(
                f"{method} {route} failed: {_route(str(err))}"
            ) from err
        _LOGGER.debug("%s %s -> HTTP %s", method, route, resp.status)
        try:
            if resp.status == 401 and _retry:
                # Token may be stale; force a refresh and retry exactly once.
                self._expires_at = 0.0
                return await self._request(method, endpoint, _retry=False, **kwargs)
            if resp.status == 401:
                raise ResideoAuthError(f"Unauthorized (401) for {method} {route}")
            if not 200 <= resp.status < 300:
                body = await self._safe_body(resp)
                if resp.status == 503:
                    raise ResideoUnavailableError(
                        f"{method} {route} -> 503", service_message=edge_message(body), body=body
                    )
                raise ResideoApiError(
                    f"{method} {route} -> {resp.status}", status=resp.status, body=body
                )
            if resp.status == 204:
                return None
            text = await read_text(resp)
            if not text:
                return None
            try:
                return json.loads(text)
            except ValueError:
                return text
        except TimeoutError as err:  # timed out while reading the body
            raise ResideoConnectionError(f"{method} {route} read timed out") from err
        except aiohttp.ClientError as err:  # the connection dropped in the middle of the body
            raise ResideoConnectionError(
                f"{method} {route} read failed: {_route(str(err))}"
            ) from err
        finally:
            await resp.release()

    @staticmethod
    async def _safe_body(resp: aiohttp.ClientResponse) -> Any:
        try:
            text = await read_text(resp)
        except Exception:
            return None
        try:
            return json.loads(text)
        except ValueError:
            return text

    async def get(self, endpoint: str, **kwargs: Any) -> Any:
        """Authenticated GET; returns parsed JSON."""
        return await self._request("GET", endpoint, **kwargs)

    async def put(self, endpoint: str, **kwargs: Any) -> Any:
        """Authenticated PUT; returns parsed JSON (typically ``{"TransactionId": ...}``)."""
        return await self._request("PUT", endpoint, **kwargs)

    # -- reads (all confirmed live; see resideo-api-spec.md §3) ---------------
    async def get_accounts(self) -> dict[str, Any]:
        """The consumer account graph (users -> accounts -> locations -> devices)."""
        return await self.get(ACCOUNTS_ENDPOINT)

    async def get_device(self, mac: str) -> dict[str, Any]:
        """Full device shadow: ``{DeviceId, Reported{...}, Desired{...}}`` (spec §5). v2 — the
        v1 path returns the same data *flattened*, which the models don't parse."""
        return await self.get(THERMOSTAT_V2.format(mac=mac))

    async def get_configuration(self, mac: str) -> dict[str, Any]:
        """Device capabilities / allowed value sets (spec §6). v2, same wrapper as the shadow."""
        return await self.get(THERMOSTAT_V2.format(mac=mac) + "/configuration")

    async def get_priority(self, mac: str) -> dict[str, Any]:
        """Room priority + per-room aggregates (spec §3 ``/priority``). v1 only — 404s under v2."""
        return await self.get(THERMOSTAT_V1.format(mac=mac) + "/priority")

    async def get_rooms(self, mac: str) -> dict[str, Any]:
        """Rooms + per-accessory sensor values (spec §3). v1 only — 404s under v2."""
        return await self.get(THERMOSTAT_V1.format(mac=mac) + "/group/0/rooms")

    # -- real-time push (SignalR; see resideo-api-spec.md §9.2) ---------------
    async def async_signalr_negotiate(self) -> dict[str, str]:
        """Full two-step SignalR negotiate. Returns ``{"wss_url", "access_token"}``.

        Step 1 (titans ``/Hub/negotiate`` via ``_request`` → Auth0 Bearer + APIM key) yields
        the Azure SignalR base url + a short-lived Azure JWT. Step 2 (Azure
        ``/client/negotiate``, authed with that **Azure JWT only**) yields the
        ``connectionToken``. The returned ``wss_url`` carries ``&id=<connectionToken>`` only: the
        caller sends ``access_token`` as an ``Authorization: Bearer`` header on the upgrade, as
        the app does. Never in the URL, which aiohttp prints in its errors.

        The two-step form is **mandatory**: a token-only connection (skipping
        ``/client/negotiate`` + ``&id=``) still subscribes and receives ``ChangeRequest``
        broadcasts but **never** ``LiveFeedEvent``s.
        """
        hub = await self._request("POST", SIGNALR_NEGOTIATE_URL, data="")
        if not isinstance(hub, dict):  # no body, or one that isn't a JSON object
            raise ResideoApiError("SignalR negotiate returned no url/accessToken")
        base_url = hub.get("url")
        azure_jwt = hub.get("accessToken")
        if not base_url or not azure_jwt:
            raise ResideoApiError("SignalR negotiate returned no url/accessToken", body=hub)
        if not _is_signalr_url(base_url):
            # The answer picks an address that Home Assistant then POSTs to and opens a socket
            # to, from inside the home network. It is followed to Azure SignalR and nowhere else.
            raise ResideoApiError("SignalR negotiate named a host that is not Azure SignalR")
        # Step 2: insert 'negotiate' before the query string (.../client/?q -> .../client/negotiate?q).
        pre, _, query = base_url.partition("?")
        azure_neg_url = f"{pre}negotiate?{query}" if query else f"{pre}negotiate"
        conn = await self._azure_client_negotiate(azure_neg_url, azure_jwt)
        conn_token = conn.get("connectionToken") or conn.get("connectionId")
        if not conn_token:
            raise ResideoApiError(
                "Azure SignalR negotiate returned no connectionToken", body=conn
            )
        wss_url = base_url.replace("https://", "wss://", 1)
        wss_url += f"&id={quote(conn_token)}"
        return {"wss_url": wss_url, "access_token": azure_jwt}

    async def _azure_client_negotiate(self, url: str, azure_jwt: str) -> dict[str, Any]:
        """POST the Azure SignalR ``/client/negotiate`` with the Azure JWT (no Auth0/APIM)."""
        headers = {"Authorization": f"Bearer {azure_jwt}", "User-Agent": APP_USER_AGENT}
        try:
            resp = await self._session.post(
                url,
                headers=headers,
                data=b"",
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
                allow_redirects=False,  # or a redirect would pick the address instead
            )
        except (aiohttp.ClientError, TimeoutError) as err:
            raise ResideoConnectionError(f"Azure SignalR negotiate failed: {err}") from err
        try:
            if not 200 <= resp.status < 300:
                body = await self._safe_body(resp)
                # Deliberately NOT a ResideoUnavailableError even on 503: this host is Azure's
                # (``*.service.signalr.net``), so a 503 here is an Azure blip, not Resideo
                # refusing us. The step that *is* on Resideo's edge — and so subject to the
                # path policy that retired the old host — is the first negotiate, which goes
                # through ``_request`` and is classified there.
                raise ResideoApiError(
                    f"Azure SignalR negotiate -> {resp.status}", status=resp.status, body=body
                )
            text = await read_text(resp)
            try:
                conn = json.loads(text) if text else {}
            except ValueError:
                conn = None
            if not isinstance(conn, dict):
                raise ResideoApiError("Azure SignalR negotiate returned no JSON object")
            return conn
        except TimeoutError as err:
            raise ResideoConnectionError("Azure SignalR negotiate read timed out") from err
        except aiohttp.ClientError as err:
            raise ResideoConnectionError(f"Azure SignalR negotiate read failed: {err}") from err
        finally:
            await resp.release()

    # -- writes (thermostat commands; see resideo-api-spec.md §4) -------------
    async def _command(self, mac: str, command: str, body: dict[str, Any]) -> dict[str, Any]:
        """PUT a thermostat command. Injects ``ChannelId``; returns ``{"TransactionId": ...}``.

        ⛔ Never probe an unknown command with a bare ``{"ChannelId"}`` body: the cloud accepts
        it and applies a default. ``systemSwitch`` that way switched a live thermostat **Off**
        (2026-09-10). To test a route, send its current value back as a no-op instead.
        """
        payload = {**body, "ChannelId": DEFAULT_CHANNEL_ID}
        _LOGGER.debug("command %s body=%s", command, payload)
        try:
            result = await self.put(THERMOSTAT_V1.format(mac=mac) + "/" + command, json=payload)
        except ResideoError as err:
            self._report_command(ResideoCommand(mac, command, payload, error=err))
            raise
        _LOGGER.debug("command %s accepted -> %s", command, result)
        self._report_command(ResideoCommand(mac, command, payload, result=result))
        return result

    def _report_command(self, command: ResideoCommand) -> None:
        if self._command_cb is not None:
            self._command_cb(command)

    async def set_cool_setpoint(
        self, mac: str, value: float, status: str = SETPOINT_PERMANENT_HOLD
    ) -> dict[str, Any]:
        """Set the cool setpoint. ✅ captured live."""
        return await self._command(
            mac, "coolSetpoint", {"SetpointStatus": status, "SetpointValue": float(value)}
        )

    async def set_heat_setpoint(
        self, mac: str, value: float, status: str = SETPOINT_PERMANENT_HOLD
    ) -> dict[str, Any]:
        """Set the heat setpoint. ◐ schema-confirmed — TODO verify live."""
        return await self._command(
            mac, "heatSetpoint", {"SetpointStatus": status, "SetpointValue": float(value)}
        )

    async def set_system_switch(self, mac: str, mode: str) -> dict[str, Any]:
        """Set the system mode (Heat/Cool/Off/Auto/EmergencyHeat). ◐ TODO verify live."""
        return await self._command(mac, "systemSwitch", {"SystemSwitchValue": mode})

    async def set_fan(self, mac: str, position: str, speed: int = 1) -> dict[str, Any]:
        """Set the fan (Auto/On/Circulate). ◐ TODO verify live."""
        return await self._command(
            mac, "fanSwitch", {"FanSwitch": {"Position": position, "Speed": speed}}
        )

    async def set_hold(self, mac: str, status: str) -> dict[str, Any]:
        """Set the hold status without changing a setpoint. ◐ TODO verify live."""
        return await self._command(mac, "hold", {"Status": status})

    async def set_priority(
        self,
        mac: str,
        priority_type: str,
        rooms: list[int],
        status: str = SETPOINT_PERMANENT_HOLD,
    ) -> dict[str, Any]:
        """Choose the rooms whose sensors the thermostat averages. The whole list is sent.

        ``PickARoom`` with a list of rooms under ``PermanentHold`` was accepted, confirmed
        (``changeSetpoint``) and read back from ``/priority`` on an ElitePRO S1200
        (``tests/homes/elitepro-s1200-eim-redlink``). Each write there was followed by a
        ``Setpoint`` push with the new rooms; the one after the second write repeats the hold
        status, both setpoints and the fan of the one after the first, so on a permanent hold
        the write moved nothing but the rooms. Nothing else has been confirmed:

        - ``FollowMe`` with a list of rooms returns ``400`` ("FollowMe is not valid with
          SelectedRooms"), and the body it does take is not known;
        - no other ``status`` has been sent, so what one does to a running schedule is not known.
        """
        return await self._command(
            mac,
            "priority",
            {
                "PriorityStatus": status,
                "CurrentPriority": {
                    "PriorityType": priority_type,
                    "SelectedRooms": rooms,
                    "Rooms": None,
                },
            },
        )

    async def set_feels_like(self, mac: str, enabled: bool) -> dict[str, Any]:
        """Toggle the humidity-adjusted "Feels Like" display. ✅ verified live (spec §4).

        ``FeelsLikeEnabled`` is a non-nullable bool — always send it explicitly (a body that
        omits it sets it ``false``). State reads from ``Reported.FeelsLikeEnabled``.
        """
        return await self._command(mac, "feelsLike", {"FeelsLikeEnabled": bool(enabled)})

    async def set_temperature_balance(self, mac: str, enabled: bool) -> dict[str, Any]:
        """Toggle Balance Room Temperature (see tests/aioresideo/fixtures/balance_write.json).

        Read immediately before writing so a change to the rooms in the app since
        our last refresh is preserved. The toggle sends only the position and rooms.
        """
        device = ResideoThermostat(await self.get_device(mac))
        rooms = device.temperature_balance_rooms
        if not device.online or device.temperature_balance_enabled is None or rooms is None:
            raise ResideoError("Cannot read the current temperature balance settings")
        return await self._command(
            mac,
            "temperatureBalancingAndMonitoring",
            {"SwitchPosition": "Auto" if enabled else "Off", "Rooms": rooms},
        )

    async def set_backlight_configuration(
        self,
        mac: str,
        *,
        active: int,
        inactive: int,
        auto: bool,
        remote_change_indication: bool,
        auto_level: int | None = None,
    ) -> dict[str, Any]:
        """Set the screen brightness: the app's Display > Brightness page.

        The levels are written as ``ActiveIntensity`` / ``InactiveIntensity`` and read back from
        ``/configuration`` as ``Reported.Backlight.Active`` / ``.Inactive``; the other keys keep
        their names. Found 2026-12-25 on a Denali_S1200 by sending the block back with one
        value changed and reading the change in ``/configuration`` about 4 s later, for
        ``AutoLevel``, both levels and ``AutoBacklightLevel``. The whole block is sent because
        that is the body that was watched to work.

        ``auto_level`` is left out when ``None``: the thermostat reports none while ``auto`` is
        false, and switched back on without one it returned to the level it had.
        """
        body: dict[str, Any] = {
            "ActiveIntensity": int(active),
            "InactiveIntensity": int(inactive),
            "AutoBacklightLevel": bool(auto),
            "RemoteChangeIndication": bool(remote_change_indication),
        }
        if auto_level is not None:
            body["AutoLevel"] = int(auto_level)
        return await self._command(mac, "backlightConfiguration", body)

    async def set_display_configuration(
        self, mac: str, idle_screen: dict[str, Any]
    ) -> dict[str, Any]:
        """Set the idle screen: the app's Display > Idle Screen and Idle Screen Behavior pages.

        ``idle_screen`` is ``Reported.DisplayConfiguration.IdleScreenConfiguration`` as read
        from ``/configuration``, all five keys, with the change made. Found 2026-12-25 on a
        Denali_S1200 the same way as the backlight body, for ``MotionTriggerToHomeScreen``,
        ``CurrentColorSetting`` and ``CurrentSetting``.
        """
        return await self._command(
            mac, "displayConfiguration", {"IdleScreenConfiguration": dict(idle_screen)}
        )

    async def set_adaptive_recovery(self, mac: str, mode: str) -> dict[str, Any]:
        """Set the adaptive-recovery mode. ✅ verified live (spec §4).

        ``mode`` is an ``AdaptiveRecoveryModeEnumRequest``: ``None`` / ``AdaptiveIntelligentRecovery``
        / ``DelayedStartRecovery``. Applies even with the schedule off; state reads from
        ``Reported.ActiveAdaptiveRecoveryMode``.
        """
        return await self._command(mac, "adaptiveIntelligentRecovery", {"Mode": mode})

    async def set_schedule_enabled(self, mac: str, enabled: bool) -> dict[str, Any]:
        """Enable/disable the device schedule. ✅ verified live (spec §4).

        ⚠️ Enabling makes the device follow the active schedule period (``SetpointStatus`` -> ``NoHold``
        and the heat/cool setpoints jump to that period's values); disabling leaves the schedule's
        last setpoints in place (it does *not* restore the prior manual setpoint).
        """
        return await self._command(mac, "schedule/enabled", {"ScheduleEnabled": bool(enabled)})

    async def set_freeze_protection(self, mac: str, low_limit_degrees: float) -> dict[str, Any]:
        """Set the freeze-protection low-temperature floor (°F). ✅ verified live (spec §4).

        Only the limit is settable here (the ``Configured`` flag is firmware-managed). State reads
        from ``/configuration`` -> ``Reported.FreezeProtection.LowLimitDegrees``.

        ⚠️ ``LowLimitDegrees`` must be an **integer** — a float (e.g. ``41.0``) returns ``400``.
        """
        return await self._command(
            mac, "freezeProtection", {"LowLimitDegrees": int(round(low_limit_degrees))}
        )

    async def set_humidifier_setpoint(self, mac: str, percent: float) -> dict[str, Any]:
        """Set the humidity the humidifier works up to (% RH).

        Accepted and confirmed (``changeHumiditySetpoint``) on an ElitePRO S1200 with a
        humidifier on its equipment interface module
        (``tests/homes/elitepro-s1200-eim-redlink``). That home's one snapshot reads the last
        value written in ``Reported.HumidifierSetpoint``. It has no reading from before the
        writes, so it does not show the reading move.

        ⚠️ ``SetPointValue`` must be a multiple of 5 — ``42`` returns ``400``.
        """
        return await self._command(
            mac, "humidifier/setpoint", {"SetPointValue": int(round(percent))}
        )

    async def set_dehumidifier_setpoint(self, mac: str, percent: float) -> dict[str, Any]:
        """Set the humidity the dehumidifier works down to (% RH).

        Accepted and confirmed (``changeDehumiditySetpoint``) in the same home as
        :meth:`set_humidifier_setpoint`, with the same limit on what its snapshot shows.
        Only multiples of 5 were sent; the humidifier's rule is assumed to hold here too.
        """
        return await self._command(
            mac, "dehumidifier/setpoint", {"SetPointValue": int(round(percent))}
        )

    async def set_setpoint_capabilities(
        self,
        mac: str,
        *,
        heat_min: float | None = None,
        heat_max: float | None = None,
        cool_min: float | None = None,
        cool_max: float | None = None,
    ) -> dict[str, Any]:
        """Set the Setpoint-Limits floor/ceiling (°F, int). ✅ verified live (spec §4, 2026-06).

        Write keys are flat lowerCamelCase and **differ from the read keys**. ⚠️ The device requires
        the **full four-field body** — a partial body returns ``202`` but is **silently ignored**
        (the spec's earlier "merge" note was a misread; verified live). Callers should pass all four.
        Values are sent as **integers** (the form the app uses and the one verified to apply).

        - ``heat_min`` -> ``minHeatSetpoint`` (read-back ``MinimumHeatSetpointAllowed``)
        - ``heat_max`` -> ``maxHeatSetpoint`` (read-back ``MaximumHeatSetpointAllowed``)
        - ``cool_min`` -> ``minCoolSetpoint`` (read-back ``MinimumCoolSetpointAllowed``)
        - ``cool_max`` -> ``maxCoolSetpoint`` (read-back ``MaximumCoolSetpointAllowed``)

        Values are clamped to the device floor/ceiling; the read-back applies cloud-side in ~2 s.
        """
        body: dict[str, Any] = {}
        if heat_min is not None:
            body["minHeatSetpoint"] = int(round(heat_min))
        if heat_max is not None:
            body["maxHeatSetpoint"] = int(round(heat_max))
        if cool_min is not None:
            body["minCoolSetpoint"] = int(round(cool_min))
        if cool_max is not None:
            body["maxCoolSetpoint"] = int(round(cool_max))
        return await self._command(mac, "setPointCapabilities", body)

    async def set_accessory_value(
        self,
        mac: str,
        accessory_id: int,
        *,
        sensitivity: str,
        exclude_motion: bool,
        exclude_temp: bool,
    ) -> dict[str, Any]:
        """Write a remote room-sensor's occupancy config (spec §10.4). ✅ verified live.

        Per-accessory ``PUT .../accessories/{accessory_id}/accessoryValue``. The write keys are
        **lowercase and differ from the read keys** (``sensitivity`` ↔ ``OccupancySensitivity``,
        ``excludeMotion`` ↔ ``ExcludeMotion``, ``excludeTemp`` ↔ ``ExcludeTemp``) and there is
        **no per-field merge** — always send all three (an omitted field risks defaulting).

        Propagation is asymmetric: ``excludeMotion``/``excludeTemp`` are cloud aggregation flags
        that apply in ~10 s (immediate read-back via ``/group/0/rooms``), whereas ``sensitivity``
        is wireless-sensor config that is accepted (``202``) but **deferred** until the battery
        sensor's next check-in (eventually consistent — do not expect an immediate read-back).

        A write of the values already set was accepted and drew no ``ChangeRequest``
        confirmation within three minutes (``tests/homes/elitepro-s1200-redlink.json``), so
        the route stays on the uncaptured list in ``tests/aioresideo/test_evidence.py``.
        """
        return await self._command(
            mac,
            f"accessories/{accessory_id}/accessoryValue",
            {
                "sensitivity": sensitivity,
                "excludeMotion": bool(exclude_motion),
                "excludeTemp": bool(exclude_temp),
            },
        )

    # -- helpers --------------------------------------------------------------
    @staticmethod
    def iter_devices(accounts: dict[str, Any]) -> list[dict[str, Any]]:
        """Walk the consumer account graph and return flattened device dicts.

        Ported from ``spikes/resideo_consumer.py``. Each dict: name, location, deviceId
        (= MAC), globalDeviceType, productFamily, globalId, consumerDeviceId.
        """
        out: list[dict[str, Any]] = []
        data = accounts.get("data", {}) or {}
        for cu in data.get("consumerUsers", []) or []:
            ca = cu.get("consumerAccount", {}) or {}
            for loc in ca.get("locations", []) or []:
                for cd in loc.get("consumerDevices", []) or []:
                    dev = cd.get("device", {}) or {}
                    out.append(
                        {
                            "name": cd.get("name") or dev.get("deviceId"),
                            "location": loc.get("name"),
                            "deviceId": dev.get("deviceId"),
                            "globalDeviceType": dev.get("globalDeviceType"),
                            "productFamily": (dev.get("product") or {}).get("productFamily"),
                            "globalId": dev.get("id"),
                            "consumerDeviceId": cd.get("id"),
                        }
                    )
        return out

    @staticmethod
    def country_code(accounts: dict[str, Any]) -> str | None:
        """The account's ISO country code (e.g. ``US``, ``CA``), if the graph carries one."""
        return (accounts.get("data", {}) or {}).get("countryCode") or None

    @staticmethod
    def iter_locations(accounts: dict[str, Any]) -> list[ResideoLocation]:
        """Group the account graph by location for SignalR (spec §9.2).

        One :class:`ResideoLocation` per location — see its docstring for field semantics.
        """
        out: list[ResideoLocation] = []
        data = accounts.get("data", {}) or {}
        for cu in data.get("consumerUsers", []) or []:
            ca = cu.get("consumerAccount", {}) or {}
            for loc in ca.get("locations", []) or []:
                device_ids = tuple(
                    mac
                    for cd in loc.get("consumerDevices", []) or []
                    if (mac := (cd.get("device", {}) or {}).get("deviceId"))
                )
                out.append(
                    ResideoLocation(
                        node_id=loc.get("id"), name=loc.get("name"), device_ids=device_ids
                    )
                )
        return out
