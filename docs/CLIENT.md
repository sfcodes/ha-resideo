# aioresideo — vendored client reference

Async Python client for the **private Resideo consumer API** at `api.ha.resideo.com` — the same
backend the Resideo Connect mobile app (formerly First Alert) uses. It authenticates through the
app's own public **Auth0** client with your normal Resideo email/password (or a refresh token),
so **no `developer.honeywellhome.com` account is required**.

This client is **vendored** into the integration at `custom_components/resideo/aioresideo/`
(it is not published to PyPI). Within the integration it is imported relatively, e.g.
`from .aioresideo import Resideo`; the examples below show the public API surface.

Scope: **thermostats** — read state + control (setpoints, mode, fan, hold) **and a real-time
push stream** (Azure SignalR) for live state without polling.

Only devices on Resideo's current system are reachable this way. The older **Lyric (LCC)**
generation — T5/T6, Lyric Round — is served by a separate API at `api.honeywellhome.com` and
never appears in the account graph here, even when authentication succeeds. That hardware is
[`aiolyric`](https://github.com/timmo001/aiolyric) /
[Lyric](https://www.home-assistant.io/integrations/lyric/) territory.

> ⚠️ Reverse-engineered and unofficial. The consumer API is undocumented and may change without
> notice.

## Layout

- `auth.py` — Auth0 PKCE login / token refresh.
- `client.py` — low-level authenticated HTTP client (raw dicts).
- `const.py` — API URLs, Auth0 config, enums.
- `objects/` — typed device/account/room/event models.
- `stream.py` — Azure SignalR live-stream client.
- `merge.py` — delta-merge of push events into the cached device shadow.
- `exceptions.py` — error hierarchy.

## Usage (sketch)

```python
import aiohttp
from custom_components.resideo.aioresideo import Resideo, ResideoAuth

async def main():
    async with aiohttp.ClientSession() as session:
        # First time: log in with email/password to obtain tokens.
        tokens = await ResideoAuth(session).login("you@example.com", "password")

        # Thereafter: construct from the refresh token (persist it yourself).
        api = Resideo(session, refresh_token=tokens["refresh_token"])
        for device in await api.async_get_devices():
            print(device.name, device.device_id)

        shadow = await api.async_get_device("A0B1C2D3E4F5")
        print(shadow.indoor_temperature, shadow.cool_setpoint)

        await api.async_set_cool_setpoint("A0B1C2D3E4F5", 74.0)
```

### Real-time stream (SignalR)

```python
import asyncio
from custom_components.resideo.aioresideo import apply_live_feed  # merge a push delta into a cached shadow/rooms dict

targets = await api.async_get_signalr_targets()      # [ResideoLocation(node_id, name, device_ids)], one per location

def on_event(ev):                                    # ev: ResideoLiveFeed | ResideoChangeConfirm | ResideoUnknownEvent
    ...  # e.g. new_shadow, new_rooms = apply_live_feed(shadow, rooms, ev)

stream = api.create_stream(targets[0].node_id, list(targets[0].device_ids), on_event)
await stream.async_connect_once_or_raise()           # negotiate → subscribe → activate (/priority)
asyncio.create_task(stream.async_run())              # supervises: keepalive, reconnect, refresh before expiry
```

The values feed has a fixed ~12-min lifetime per activation; `async_run` keeps it alive by
reconnecting shortly before `SubscriptionExpiration` (it can't be extended in place).

## Auth & headers

- Auth0 PKCE (`login.resideo.com`), scopes `openid profile email offline_access`. Access tokens
  last ~1h; refresh tokens rotate (refreshes are serialized in-process — Auth0 reuse detection
  can revoke the grant on a concurrent double-refresh).
- Every API call sends `Authorization: Bearer <token>` **and**
  `Ocp-Apim-Subscription-Key: <prod APIM key>` (mandatory on the command service).
- Writes are async: they return `202 {"TransactionId": ...}`; re-read state to confirm.

## Errors

All failures raise a `ResideoError` subclass: `ResideoAuthError` (bad credentials / expired
refresh token / 401), `ResideoConnectionError` (transport failures **including timeouts**, and
a token refresh Auth0 refused with a 429 or 5xx, carrying the `retry_after` seconds to wait;
until the access token expires the client keeps using it instead), `ResideoApiError` (any other
non-2xx, carrying `status` + parsed `body`).
