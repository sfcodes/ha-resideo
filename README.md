# Resideo — Home Assistant integration

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5)](https://hacs.xyz/docs/faq/custom_repositories/)
[![GitHub release](https://img.shields.io/github/v/release/sfcodes/ha-resideo)](https://github.com/sfcodes/ha-resideo/releases)
[![CI](https://github.com/sfcodes/ha-resideo/actions/workflows/ci.yml/badge.svg)](https://github.com/sfcodes/ha-resideo/actions/workflows/ci.yml)
[![License](https://img.shields.io/github/license/sfcodes/ha-resideo)](LICENSE)

Control your **Resideo** thermostats from Home Assistant. Sign in with the **same email and
password** you use in the **Resideo Connect** app — Resideo's current app for these
thermostats, called **First Alert** until October 2026 — and that's the whole setup. From then
on everything stays in sync in real time: change something on the thermostat or in the app, and
Home Assistant sees it a second later.

> [!NOTE]
> Home Assistant already ships with a [Lyric](https://www.home-assistant.io/integrations/lyric/)
> integration for these thermostats, but it requires a _developer account_ with OAuth API keys
> — a bit of a headache to set up — and it updates by _polling_. This one uses your regular
> credentials and **streams changes in real time**.

> [!IMPORTANT]
> This works with thermostats you manage in the **Resideo Connect** app — ElitePRO S1200, X8S,
> T9/T10, and T5/T6. It does **not** reach older **Lyric**-branded thermostats (like the
> **Lyric Round**), which live on a separate Resideo system. And if Resideo hasn't yet moved
> your account to its newer login, sign-in is rejected even with the right password.
> [Supported devices](#supported-devices) explains both — and how to fix them.
>
> **A heads-up on Resideo's confusing app names:** both of its apps now start with "Resideo".
> The current one for these thermostats is **Resideo Connect** — the **First Alert** app,
> renamed in October 2026 with the same account and devices. **Resideo - Smart Home** (it used
> to be **Honeywell Home**) is the *older* one, on the system this integration can't use. When
> setup asks for a login, it means your **Resideo Connect** account.
>
> **Resideo Connect is only offered in some countries.** As of November 2026 it's in the US,
> Canada, Mexico, Central and South America (except Brazil), parts of the Caribbean, the UK,
> Saudi Arabia, the UAE, Qatar, Kuwait, and India — but **not in the rest of Europe, Australia,
> or New Zealand**. Thermostats there live in the older **Resideo - Smart Home** app, which
> this integration can't use. See [Supported devices](#supported-devices).

## What you get

Each thermostat becomes a Home Assistant device, and every wireless room sensor gets one too.
Entities only appear when your hardware actually supports them — no dead tiles.

### Thermostat

| Entity | Type | Notes |
| --- | --- | --- |
| Thermostat | `climate` | Current temperature & humidity; heat / cool / off (+ auto where supported); target temperature or range; fan **Auto / Circulate / On**; presets **Follow schedule / Temporary hold / Permanent hold** |
| Indoor / Outdoor temperature | `sensor` | Shown in your Home Assistant unit system (°F/°C) |
| Indoor / Outdoor humidity | `sensor` | |
| Discharge / Return air temperature | `sensor` | Duct probes on an equipment interface module. Refreshed every few minutes, not live |
| Carbon dioxide, VOC | `sensor` | Air-quality models only |
| Connectivity | `binary_sensor` | Reports **Disconnected** when the thermostat drops offline |
| Fan, Circulation fan | `binary_sensor` | Whether air is moving, and why |
| Adaptive recovery active | `binary_sensor` | Pre-heating/cooling ahead of a schedule period |
| Air filter, Fault | `binary_sensor` | Complains when something's wrong |
| Feels like | `switch` | Target the perceived (feels-like) temperature instead of the measured one |
| Balance room temperature | `switch` | Let the thermostat run the fan to even out temperatures in the rooms selected in the app. Shown when the thermostat reports the setting and selected rooms |
| Adaptive recovery | `switch` | a.k.a. Smart Response |
| Schedule | `switch` | Follow or ignore the programmed schedule |
| Emergency heat | `switch` | Shown only when the thermostat reports emergency-heat support |
| Heat/Cool setpoint min & max | `number` | Guardrails for the setpoint range |
| Freeze protection floor | `number` | A 35–45 °F "pipes shall not freeze" floor |
| Humidifier / Dehumidifier setpoint | `number` | The humidity to work up or down to, in steps of 5%. Shown only when the thermostat reports them |
| Auto-brightness, Idle screen wakes on motion | `switch` | The app's Display settings. Shown only when the thermostat reports them |
| Auto-brightness offset, Idle screen style, color & contrast | `select` | The app's three offsets, eight styles, seven colors and three contrasts. Style 6 has no color, and a black or white background for a contrast |
| Active / Inactive brightness | `number` | The screen's two manual levels. Available while Auto-brightness is off; the offset is available while it is on, as in the app |

<details>
<summary>The nerd drawer: ~45 diagnostic entities, if you're into that</summary>

Heat/Cool setpoint, Hold status, Equipment status, Demand, Current stage, Air / CO2 / VOC /
Humidity quality, Schedule period / day / type, Backlight, Room priority, Air filter remaining,
Firmware (+ status, last updated), Faults, Signal strength, Heat/cool mode, Fan reason, Demand
response, Adaptive recovery mode, Ventilation & ventilation-boost timers, Language, Registered,
Heating/Cooling system & stages, Temperature units, Matter status, Priority status — plus
Vacation hold, Freeze protection, Away mode, and Commercial mode binary sensors.

</details>

### Wireless room sensors

| Entity | Type | Notes |
| --- | --- | --- |
| Temperature, Humidity | `sensor` | Per-room readings the thermostat averages |
| Carbon dioxide, VOC | `sensor` | Air-quality sensor models only |
| Motion, Occupancy | `binary_sensor` | |
| Exclude motion / Exclude temperature | `switch` | Drop this room from occupancy/averaging |
| Priority | `switch` | Whether this room is one the thermostat averages (room priority). The thermostat's own room has one too. At least one room stays selected. Works while the thermostat is in pick-a-room mode on a permanent hold |
| Occupancy sensitivity | `select` | Takes effect at the sensor's next check-in (battery life comes first) |
| Battery, Signal strength, Status | `sensor` | Diagnostic |

<img align="right" width="300" src="https://raw.githubusercontent.com/sfcodes/ha-resideo/main/docs/images/device-page.png" alt="Resideo thermostat device page in Home Assistant">

## Installation

Needs Home Assistant 2026.3 or newer.

The one-click way:

[![Open your Home Assistant instance and open this repository in the Marketplace.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=sfcodes&repository=ha-resideo&category=integration)

The clicking-around way:

1. Settings → Marketplace → **Add from link** → paste
   `https://github.com/sfcodes/ha-resideo` → **Add**. If you haven't connected GitHub yet, it
   asks you to.
2. Open **Resideo** in the list and install it, then restart Home Assistant.

The Marketplace is built into Home Assistant 2026.11 and newer. On an older version, use HACS:
⋮ → **Custom repositories** → add the same link, category **Integration**.

<details>
<summary>No Marketplace or HACS? The copy-paste classic</summary>

Copy `custom_components/resideo/` from the latest release into your Home Assistant
`config/custom_components/` directory and restart. The integration is fully self-contained —
the async API client (`aioresideo`) is vendored inside it, and the only runtime dependency is
`aiohttp`, which Home Assistant already provides.

</details>

## Configuration

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=resideo)

Or: Settings → Devices & Services → **Add Integration** → **Resideo**. Sign in however you
like:

- **Email and password** — the same login you use in the **Resideo Connect** app (sent only to
  Resideo's own sign-in endpoint; only the resulting refresh token gets stored). Try this first.
- **Sign in with your browser** — opens Resideo's own sign-in page so you log in there
  instead, then you paste the redirect back. Slower, but it's the one that works when
  Resideo's bot detection blocks the direct login (see Troubleshooting).
- **Refresh token** — already have an Auth0 refresh token and prefer pasting to typing? Go
  for it.

Picking one isn't a commitment: any failed attempt puts you back on this list, with an
explanation of what went wrong, so you can switch paths without restarting setup.

One entry per account — adding the same account twice gets politely rejected. And if the token
ever dies (password change, revocation), you get a re-authentication prompt instead of a
silently broken integration.

## Data updates

This integration is `cloud_push`: after one REST bootstrap against Resideo's native API at
`api.ha.resideo.com` (the same backend the Resideo Connect app uses), it parks on a persistent
Azure SignalR stream — so thermostat, app, and schedule changes land in Home Assistant in
**~1–3 seconds**, including the ones someone makes on the wall. Your own commands show up
instantly (optimistically), get confirmed by the stream, then double-checked by a quiet
reconcile — no flicker, no stale values.

If the stream can't be established, setup fails and retries — there's no polling fallback;
this integration simply doesn't poll.

## Supported devices

Sign in with your **Resideo Connect** account — Resideo's current app for these thermostats,
called **First Alert** until October 2026. Confusingly, that is **not** the app called
_Resideo - Smart Home_ (it used to be _Honeywell Home_), which is the older one this
integration can't use. The icons tell them apart:

<table>
<tr>
<td width="50%" align="center" valign="top">

**✅ Resideo Connect** (formerly First Alert) — the current app, use this one

<img src="https://raw.githubusercontent.com/sfcodes/ha-resideo/main/docs/images/app-resideo-connect.png" width="120" alt="The Resideo Connect app icon: the words “resideo connect” in dark red on beige">

[App Store](https://apps.apple.com/us/app/resideo-connect/id6457097692) · [Google Play](https://play.google.com/store/apps/details?id=com.resideo.firstalert) · `com.resideo.firstalert`

</td>
<td width="50%" align="center" valign="top">

**❌ Resideo - Smart Home** (formerly Honeywell Home) — the older app, can't be used here

<img src="https://raw.githubusercontent.com/sfcodes/ha-resideo/main/docs/images/app-resideo-smart-home.png" width="120" alt="The Resideo - Smart Home app icon: a white outline of a house on red">

[App Store](https://apps.apple.com/us/app/resideo-smart-home/id880332077) · [Google Play](https://play.google.com/store/apps/details?id=com.honeywell.android.lyric) · `com.honeywell.android.lyric`

</td>
</tr>
</table>

The current app kept its store id through the rename, which is why it still reads
`firstalert`.

If a thermostat shows up in your **Resideo Connect** app, this integration can drive it. That
includes:

| Thermostat | Status |
| --- | --- |
| **ElitePRO S1200 Smart**, **X8S Smart** — with wireless room sensors | ✅ Built and tested against these |
| **T9 / T10 Smart** and newer models | ☑️ Expected to work — let me know if you try one out |
| **T5**, **T5+**, **T6**, **T6R Smart** | ☑️ Work when set up in the **Resideo Connect** app (confirmed by a user running a T5) |

Smoke detectors and other Resideo products aren't supported yet — if you own one and want to
help wire it up, contributions are warmly welcome.

### If setup doesn't work

There are three reasons it can fail, each with a clear symptom.

**1. The thermostat is an older Lyric one.** A few Honeywell thermostats — the **Lyric Round**
and other older **Lyric**-branded units — run on a separate, older Resideo cloud that this
integration can't reach. It's not about the model number: a **T5** or **T6** set up in the
**Resideo Connect** app is fine; a **Lyric**-branded thermostat is not. The quick test is which
app shows it — if it appears in **Resideo Connect**, it works here. If it only shows in the
**Resideo - Smart Home** app (the one formerly called **Honeywell Home**), a supported model can
be moved over by following [Resideo's instructions][switch-apps]; a **Lyric**-branded one can't,
so use Home Assistant's built-in [Lyric](https://www.home-assistant.io/integrations/lyric/)
integration for those.

> **Symptom:** sign-in succeeds, then setup fails with _"No supported thermostats in this
> Resideo account."_

**2. Your account is on Resideo's older login.** The **Resideo Connect** app uses a newer login,
and the old one — behind the **Resideo - Smart Home** app (formerly **Honeywell Home**) — is a
completely separate sign-in. Until your thermostat is moved over, the same email and password
that work in the old app are rejected here. **Fix:** move it to the Resideo Connect app by
following Resideo's own guide, [Switching from the Resideo app to the First Alert
app][switch-apps], then sign in here again. Resideo wrote that guide before the rename: its
"First Alert app" is Resideo Connect, and its "Resideo app" is Resideo - Smart Home.

> **Symptom:** sign-in is **rejected**, even though the password is definitely right.

**3. Resideo Connect isn't available in your country.** Resideo only offers the Resideo Connect
app in the Americas, the UK, a few Gulf states, and India. Elsewhere — **the rest of Europe,
Australia, and New Zealand** — Honeywell Home thermostats are set up in the **Resideo - Smart
Home** app (formerly **Honeywell Home**), on the older system this integration can't reach.
Moving the thermostat over, the fix for reason 2, isn't possible from these countries, because
the Resideo Connect app can't be installed there. There's no workaround on this integration's
side; Home Assistant's built-in [Lyric](https://www.home-assistant.io/integrations/lyric/)
integration is the remaining route.

The UK is new: Resideo Connect appeared in its app stores around the October 2026 rename, and
nobody has reported moving a UK thermostat over yet. If you try it, let me know how it goes.

> **Symptom:** you can't find Resideo Connect in your app store, and sign-in here is
> **rejected** even though your **Resideo - Smart Home** app login works.

[switch-apps]: https://www.resideo.com/us/en/support/if-i-switch-from-the-resideo-app-to-the-first-alert-app-what-will-happen-to-my-current-integrations/

> [!NOTE]
> **Total Connect Comfort** (older thermostats) and **Total Connect 2.0** (security systems) are
> separate Resideo products with their own accounts — not the same login. Those credentials
> won't work here.

## Troubleshooting

**Something acting up? Grab a debug log.** Settings → Devices & Services → **Resideo** →
**Enable debug logging**. (Flip it off again and Home Assistant hands you the captured log.)
YAML fans:

```yaml
logger:
  logs:
    custom_components.resideo: debug
```

> [!IMPORTANT]
> **Read a debug log before you post it anywhere public.** The live updates in it are blanked
> by the same rules as the diagnostics file below (names, serial numbers, MAC addresses), but
> a log is free text and the rules only catch what they recognize. It also shows when each
> room was occupied. Cut out what you'd rather keep to yourself.

**Download diagnostics.** On the integration (or any device) page: ⋮ → **Download
diagnostics**. It's the raw device state plus your account's regional settings (country,
locale, time zone), with tokens, serial numbers, MAC addresses, room and device names, and
anything else identifying you or your home already scrubbed — perfect for bug reports. It
also carries a sample of every live update Resideo has pushed, devices that aren't supported
yet included, and every command the integration has sent since it last loaded. So to show how
something behaves, do it first (in the Resideo Connect app or in Home Assistant), then
download.

**Filing an issue?** Bring receipts: the Home Assistant and integration versions, the
diagnostics file, and a debug log covering the moment things went sideways (after a read
through it: see above).

**Sign-in fails with a CAPTCHA.** Resideo's sign-in sometimes decides a login looks like a bot
and demands a CAPTCHA, which Home Assistant has no way to solve — it will say so. It's not your
password; ordinary bad credentials get their own distinct message, so the two are never
confused.

The CAPTCHA message comes with the other sign-in methods listed right underneath it, **Sign in
with your browser** first. It hands you Resideo's real sign-in page, you log in
there like any other website, and you paste the resulting redirect back into Home Assistant. In
practice the CAPTCHA doesn't even appear — Resideo's bot detection is reacting to the headless
login, not to you. The step includes click-by-click instructions; the one thing that trips
people up is that your browser's Network panel has to be open **before** you sign in. And the
red "Failed to launch" error your browser may show afterwards is not a failure: it is the
redirect you are there to copy.

**Sign-in is rejected, but the same password works in your phone app.** Your account is still on
Resideo's older login — the one behind the **Resideo - Smart Home** app (formerly **Honeywell
Home**) — not the newer one the **Resideo Connect** app and this integration use. Move your
thermostat to Resideo Connect by following [Resideo's instructions][switch-apps], then sign in
here again. See [Supported devices](#supported-devices) for the three setup failures and their
fixes.

**You can't find Resideo Connect in your app store.** It isn't offered in your country —
outside the UK, Resideo doesn't publish it in Europe, nor in Australia or New Zealand.
Thermostats there run on the older system this integration can't reach; see
[Supported devices](#supported-devices).

**Setup fails with "No supported thermostats in this Resideo account."** Your sign-in worked —
the account just holds nothing this integration can drive. The message lists what it *did* find,
which is usually the giveaway; if that list is empty, or your thermostat only shows in the older
**Resideo - Smart Home** app (formerly **Honeywell Home**), see
[Supported devices](#supported-devices). This one doesn't retry on its own, because it isn't a
temporary failure: sort out the account side, then reload the entry.

(Versions up to 0.2.0 reported this as `No SignalR-capable thermostat locations found`. Same
cause — and that's *SignalR*, Microsoft's push-messaging service, not anything to do with
infrared.)

**"Cannot connect" during setup** usually means a firewall or proxy is eating outbound
WebSockets to `*.service.signalr.net`. The stream isn't optional, so un-block it and try
again.

**"Resideo's cloud is refusing requests", and everything went unavailable.** Every call is
coming back as HTTP 503, and Home Assistant raises a repair notice quoting whatever Resideo's
servers said. That response looks identical whether Resideo is having an outage or has simply
stopped serving the address this integration uses — so open the Resideo Connect app on your
phone, which settles it in seconds. If the app is broken too, it's an outage: wait, and everything
comes back on its own. If the app works normally, the endpoint has most likely been retired
and you need a newer version of this integration. Resideo did precisely that in September
2026, moving the consumer API to a new host and leaving the old one answering "The API is
temporarily down for planned maintenance" indefinitely — which is why the notice never tells
you that waiting will help.

Resideo posts confirmed outages at [status.resideo.com](https://status.resideo.com). Treat a
green status page as weak evidence, though: it reported every service operational — "First
Alert App" included — right through the September 2026 move, while the retired host had
already been refusing every request for well over a day. The phone app is the reliable test.

## Known limitations

> [!WARNING]
> **Unofficial & reverse-engineered.** This integration mimics the mobile app against an
> undocumented API; Resideo may change or cut off access at any time. Use at your own risk.

- **The Resideo cloud speaks Fahrenheit**, whatever your thermostat or app displays. Home
  Assistant converts everything to your configured unit system, so Celsius households see
  °C throughout — but the handful of °F-native controls (like the freeze-protection floor)
  step in whole °F. The one exception is outdoor temperature, which Resideo's weather service
  sends in your account country's local unit; the integration reads that country and labels
  it to match.
- **Temporary hold** only exists while a schedule is enabled and followed; with the schedule
  off, setpoint changes are permanent holds — exactly like the app.
- **Vacation hold** and **Hold until** show up when the device reports them, but can't be
  started from Home Assistant yet.

## Removing the integration

Leaving? No hard feelings. Settings → Devices & Services → **Resideo** → ⋮ → **Delete**. If
you also delete the files, restart afterwards. Devices that vanished from your Resideo account
can be removed one-by-one from their device pages.

## Development

PRs and bug reports welcome — the setup is the usual:

```bash
python -m venv .venv && source .venv/bin/activate
pip install ruff -r requirements.txt -r requirements.test.txt
ruff check .
pytest   # tests/aioresideo (client) + tests/resideo (HA integration layer)
```

Resideo documents none of this API, so every claim about it rests on a recording of what the
cloud really sent. You don't need a proxy or a rooted phone to make one: the integration
records its own traffic, and `scripts/evidence.py` turns a diagnostics download into a test
fixture. [`CONTRIBUTING.md`](CONTRIBUTING.md) walks through it, whether you want to add
support for your hardware or just hand over the data so someone else can.

The vendored client has its own docs in [`docs/CLIENT.md`](docs/CLIENT.md). The repo doubles
as a local Home Assistant dev instance under `config/` (gitignored), with
`config/custom_components` symlinked to `custom_components/` so your edits load live.

**Releasing:** versioning is driven from `manifest.json` via `bump2version`
(`.bumpversion.cfg`). Run the **Release** GitHub Action (choose patch/minor/major) — it runs
the tests, bumps the version, pushes a `vX.Y.Z` tag, and drafts a GitHub Release. The
Marketplace and HACS install from releases.

## License

[MIT](LICENSE). Go build something cozy.
