"""DataUpdateCoordinator for the Resideo integration — push via SignalR (spec §9).

Reads are **push-only**: there is no periodic poll (``update_interval=None``). REST is used only
to **bootstrap** at setup and to **resync** a while after each (re)connect. Live state arrives over
the Azure SignalR stream and is merged into the cached shadow. If the stream fails, the coordinator
**reports an error** (entities go unavailable) — it never silently falls back to polling.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from time import monotonic
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .aioresideo import (
    LIVE_FEED_MERGED_PROPERTIES,
    Resideo,
    ResideoAccessory,
    ResideoAccountDevice,
    ResideoChangeConfirm,
    ResideoClient,
    ResideoConfiguration,
    ResideoEvent,
    ResideoLiveFeed,
    ResideoLocation,
    ResideoPriority,
    ResideoRooms,
    ResideoStream,
    ResideoThermostat,
    ResideoUnknownEvent,
    apply_live_feed,
)
from .aioresideo.const import PRIORITY_PICK_A_ROOM
from .aioresideo.exceptions import (
    ResideoApiError,
    ResideoAuthError,
    ResideoConnectionError,
    ResideoError,
    ResideoUnavailableError,
)
from .availability import (
    async_clear_unavailable,
    async_report_unavailable,
    unavailable_reason,
)
from .capture import ResideoCapture
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

type ResideoConfigEntry = ConfigEntry[ResideoDataUpdateCoordinator]

# Wait this long for the first SignalR connect + subscribe + activate during setup.
STREAM_CONNECT_TIMEOUT = 30

# Coalesce a burst of value-less stream events (settings ChangeRequests + unmerged LiveFeed types)
# into one REST resync, fired this many seconds after the first event (trailing debounce). Also lets
# a just-written value settle on the cloud before we re-read it.
RESYNC_DEBOUNCE = 3.0

# The re-read after a reconnect waits this long, so locations that reconnect together share one,
# and starts at least the second number of seconds after the last. Its thermostats are read one at
# a time with a pause between them.
RECONNECT_RESYNC_DELAY = 60.0
RECONNECT_RESYNC_MIN_GAP = 300.0
RESYNC_SPACING = 2.0

# After an HTTP 429, send no re-reads for this long, doubling while the refusals go on.
RATE_LIMIT_BACKOFF = 60.0
RATE_LIMIT_BACKOFF_MAX = 900.0


@dataclass
class ResideoDeviceData:
    """Everything the coordinator holds for one thermostat."""

    thermostat: ResideoThermostat
    rooms: ResideoRooms  # /group/0/rooms — remote room sensors (may be empty)
    configuration: ResideoConfiguration  # /configuration — capabilities/equipment (may be empty)
    priority: ResideoPriority  # /priority — room priority/selection (may be empty)


def _is_rate_limit(err: ResideoError) -> bool:
    return isinstance(err, ResideoApiError) and err.status == 429


class ResideoDataUpdateCoordinator(DataUpdateCoordinator[dict[str, ResideoDeviceData]]):
    """Holds the shadow + room sensors of every thermostat, fed by the SignalR live stream."""

    config_entry: ResideoConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ResideoConfigEntry,
        api: Resideo,
        capture: ResideoCapture,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=None,  # push-only — no periodic poll
        )
        self.api = api
        # What the cloud pushed and how it answered our writes, for the diagnostics download.
        self.capture = capture
        self._macs: list[str] = []
        self._targets: list[ResideoLocation] = []
        # The name of the account location (the home) each thermostat belongs to, read once at
        # setup from the same account graph as the thermostats themselves.
        self.location_names: dict[str, str | None] = {}
        # The account's country, read once at setup. It decides the unit of the outdoor
        # temperature, the one reading that isn't always °F (see ``outdoor_temperature_unit``).
        self.country_code: str | None = None
        self._streams: list[ResideoStream] = []
        # Settings (Feels Like, Adaptive Recovery, ...) and unmerged value-types carry no usable
        # value on the stream; a stream event schedules this debounced REST resync to fetch them.
        self._resync_debouncer = Debouncer(
            hass,
            _LOGGER,
            cooldown=RESYNC_DEBOUNCE,
            immediate=False,
            function=self.async_refresh,
        )
        # The paced re-read (see ``_async_paced_resync``): the thermostats waiting for one, the
        # timer that starts it, and the ones whose last paced read failed.
        self._resync_due: set[str] = set()
        self._resync_timer: CALLBACK_TYPE | None = None
        self._resync_timer_due = 0.0
        self._resync_task: asyncio.Task[None] | None = None
        self._last_resync = float("-inf")
        self._failed_reads: set[str] = set()
        self._rate_limited_until = float("-inf")
        self._rate_limit_backoff = RATE_LIMIT_BACKOFF
        # One entry per read in progress: the pushes that arrived for each thermostat since its
        # read began, which the snapshot may be too old to hold (see ``_collecting_pushes``).
        self._reads: list[dict[str, list[ResideoLiveFeed]]] = []
        # accessoryValue (remote-sensor occupancy config) has no per-field merge, so every write
        # must send the full body — but its three controls (sensitivity + the two exclude flags)
        # are separate entities. These per-accessory optimistic overrides are the shared source for
        # composing that body: without them a write for one field would echo the others from the
        # shadow, which lags a ``202`` by ~2 s, so a second write inside that window would clobber
        # the first. Keyed by (mac, accessory_id); each field is cleared once a refresh confirms it.
        self._accessory_overrides: dict[tuple[str, int], dict[str, Any]] = {}
        # setPointCapabilities has the same no-merge gotcha: a partial body 202s but is silently
        # ignored, so every write must carry all four limits. Same shared-override trick (keyed by
        # mac) so two limit edits inside the ~2 s read-back window can't clobber each other.
        self._setpoint_limit_overrides: dict[str, dict[str, Any]] = {}
        # priority takes the whole list of selected rooms, and each room is its own switch: the
        # same trick again, keyed by mac, with the room id as the field.
        self._priority_overrides: dict[str, dict[int, bool]] = {}
        # backlightConfiguration and displayConfiguration are sent whole too, and each key is its
        # own entity: the same trick, keyed by (mac, block), with the key as read as the field.
        self._display_overrides: dict[tuple[str, str], dict[str, Any]] = {}

    async def _async_setup(self) -> None:
        """One-time discovery from the account graph: thermostats, SignalR targets, country."""
        try:
            accounts = await self.api.async_get_accounts()
        except ResideoAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except ResideoUnavailableError as err:
            async_report_unavailable(self.hass, self.config_entry, err)
            raise UpdateFailed(unavailable_reason(err)) from err
        except (ResideoConnectionError, ResideoError) as err:
            raise UpdateFailed(str(err)) from err
        devices = [ResideoAccountDevice(d) for d in ResideoClient.iter_devices(accounts)]
        self._targets = ResideoClient.iter_locations(accounts)
        self.country_code = ResideoClient.country_code(accounts)
        self._macs = [d.mac for d in devices if d.is_thermostat and d.mac]
        self.location_names = {d.mac: d.location for d in devices if d.mac in self._macs}
        if not self._macs:
            # A stable account-level condition (e.g. only Lyric/LCC-platform devices, which
            # live on a system this API can't reach) -> fail setup rather than retry.
            if devices:
                found = ", ".join(
                    f"{d.model or 'unknown model'} ({d.device_kind or 'unknown kind'})"
                    for d in devices
                )
                raise ConfigEntryError(
                    f"No supported thermostats in this Resideo account — found: {found}. "
                    "This integration reads thermostats on the platform the Resideo Connect app "
                    "(formerly First Alert) uses; a thermostat that only appears in the older "
                    "Resideo - Smart Home app (formerly Honeywell Home) is on a separate Resideo "
                    "system it cannot reach."
                )
            raise ConfigEntryError(
                "No devices found in this Resideo account. If your thermostat only appears in the "
                "older Resideo - Smart Home app (formerly Honeywell Home), it is on a separate "
                "Resideo system this integration cannot reach — use Home Assistant's built-in "
                "Lyric integration for those."
            )
        _LOGGER.debug(
            "Discovered %d thermostat(s) across %d location(s), account country %s",
            len(self._macs),
            len(self._targets),
            self.country_code,
        )
        async_clear_unavailable(self.hass, self.config_entry)

    @property
    def all_macs(self) -> tuple[str, ...]:
        """The MAC of every device at the locations, thermostat or not: what redaction blanks."""
        others = (mac for target in self._targets for mac in target.device_ids)
        return tuple(dict.fromkeys([*self._macs, *others]))

    def _label(self, mac: str | None) -> str:
        """How a log line or an error names a thermostat: by its place in the account.

        Never by its MAC. Warnings and the setup error reach the log and the integration's
        card, and people paste both into public issues.
        """
        if mac in self._macs:
            return f"thermostat {self._macs.index(mac) + 1}"
        return "an unknown thermostat"

    async def _async_update_data(self) -> dict[str, ResideoDeviceData]:
        """Bootstrap / resync read (NOT a periodic poll).

        Reads the shadow + rooms + configuration + priority per thermostat. The ``/priority`` read
        also (re)warms the SignalR live feed (spec §9.2). Runs at setup, after a command, and for
        a push that isn't merged; a reconnect has a re-read of its own (``_async_paced_resync``).

        Failures are isolated per device: a failing thermostat keeps its previous snapshot (or
        drops out if it never had one) so the others stay live; only every-device-failing raises.
        Once loaded, an HTTP 429 ends the pass: the rest keep their state and are read later.
        """
        with self._collecting_pushes() as pushed:
            return await self._async_read_all(pushed)

    async def _async_read_all(
        self, pushed: dict[str, list[ResideoLiveFeed]]
    ) -> dict[str, ResideoDeviceData]:
        read: dict[str, ResideoDeviceData] = {}
        failures: list[str] = []
        held: list[str] = []  # not read, or refused, because of a rate limit
        # Kept as the exception, not just its text: a total 503 is reported to the user very
        # differently from an ordinary read failure (see availability.py).
        unavailable: ResideoUnavailableError | None = None
        for mac in self._macs:
            pushed[mac] = []
            try:
                if self.data and self._rate_limited:
                    held.append(mac)
                else:
                    read[mac] = await self.async_read_device(mac)
            except ResideoAuthError as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except (ResideoConnectionError, ResideoError) as err:
                if self.data and _is_rate_limit(err):
                    self._back_off()
                    held.append(mac)
                else:
                    if isinstance(err, ResideoUnavailableError):
                        unavailable = err
                    failures.append(f"{self._label(mac)}: {err}")
        result = dict(self.data or {})
        for mac, data in read.items():
            self.capture.record_read(mac)
            result[mac] = self._replay(mac, data, pushed[mac])
        if held:
            self._resync_due.update(held)
            self._schedule_paced_resync(0)
        else:
            self._rate_limit_backoff = RATE_LIMIT_BACKOFF
        if not read:
            if unavailable is not None:
                async_report_unavailable(self.hass, self.config_entry, unavailable)
                raise UpdateFailed(unavailable_reason(unavailable))
            if held and self.last_update_success:
                return result  # a rate limit passes, and pushes still arrive
            raise UpdateFailed("; ".join(failures) or "Resideo is limiting requests (HTTP 429)")
        self._failed_reads.difference_update(read)
        if failures:
            _LOGGER.warning(
                "Resync failed for %d of %d thermostat(s): %s",
                len(failures),
                len(self._macs),
                "; ".join(failures),
            )
        # Something got through, so the cloud is answering us again.
        async_clear_unavailable(self.hass, self.config_entry)
        return result

    async def async_read_device(self, mac: str) -> ResideoDeviceData:
        """Read one thermostat's full snapshot.

        Rooms / configuration / priority are best-effort: a stripped-down thermostat may 404
        on these, but the shadow must succeed.

        A 503 is the exception to "best-effort". ``ResideoUnavailableError`` is a
        ``ResideoApiError``, so without re-raising it first these arms would quietly turn "Resideo
        is refusing us" into "this thermostat has no room sensors" — and since the reads are split
        across API versions (``/priority`` and ``/group/0/rooms`` are v1, the shadow is v2 — see
        ``aioresideo/const.py``), a version-scoped refusal would strip every room sensor off the
        device while the shadow kept working and nothing ever reported a problem.

        A 429 is the same once there is a snapshot to keep. At setup there is none, and a
        thermostat without its room sensors is better than no thermostat.
        """
        loaded = mac in (self.data or {})
        thermostat = await self.api.async_get_device(mac)
        try:
            rooms = await self.api.async_get_rooms(mac)
        except ResideoUnavailableError:
            raise
        except ResideoApiError as err:
            if loaded and _is_rate_limit(err):
                raise
            _LOGGER.debug("No room sensors for %s (%s)", self._label(mac), err)
            rooms = ResideoRooms({})
        try:
            configuration = await self.api.async_get_configuration(mac)
        except ResideoUnavailableError:
            raise
        except ResideoApiError as err:
            if loaded and _is_rate_limit(err):
                raise
            _LOGGER.debug("No configuration for %s (%s)", self._label(mac), err)
            configuration = ResideoConfiguration({})
        try:
            priority = await self.api.async_get_priority(mac)
        except ResideoUnavailableError:
            raise
        except ResideoApiError as err:
            if loaded and _is_rate_limit(err):
                raise
            _LOGGER.debug("No priority for %s (%s)", self._label(mac), err)
            priority = ResideoPriority({})
        return ResideoDeviceData(
            thermostat=thermostat,
            rooms=rooms,
            configuration=configuration,
            priority=priority,
        )

    # -- full-body writes (optimism-coalesced; see ``__init__``) ---------------
    @staticmethod
    async def _async_write_with_override(
        override: dict[str, Any],
        field: str,
        value: Any,
        write: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        """Record ``override[field] = value`` and send the full body via ``write(override)``.

        On failure the override is reverted, so a failed write can't poison later full-body
        composes. The calling entity clears its field once a refresh confirms it.
        """
        had_previous = field in override
        previous = override.get(field)
        override[field] = value
        try:
            return await write(override)
        except Exception:
            if had_previous:
                override[field] = previous
            else:
                override.pop(field, None)
            raise

    def accessory_override(self, mac: str, accessory_id: int) -> dict[str, Any]:
        """Shared optimistic overrides for one accessory's writable fields (see ``__init__``)."""
        return self._accessory_overrides.setdefault((mac, accessory_id), {})

    async def async_write_accessory_value(
        self,
        mac: str,
        accessory_id: int,
        accessory: ResideoAccessory,
        *,
        field: str,
        value: Any,
    ) -> dict[str, Any]:
        """Set one ``accessoryValue`` field, sending the full body from the shared overrides.

        ``field`` is one of ``sensitivity`` / ``exclude_motion`` / ``exclude_temp`` (the API kwargs).
        Fields with no pending override fall back to the current shadow ``accessory`` snapshot.
        """
        return await self._async_write_with_override(
            self.accessory_override(mac, accessory_id),
            field,
            value,
            lambda ov: self.api.async_set_accessory_value(
                mac,
                accessory_id,
                sensitivity=ov.get("sensitivity", accessory.occupancy_sensitivity),
                exclude_motion=ov.get("exclude_motion", accessory.exclude_motion),
                exclude_temp=ov.get("exclude_temp", accessory.exclude_temperature),
            ),
        )

    def display_override(self, mac: str, block: str) -> dict[str, Any]:
        """Shared optimistic overrides for ``backlight`` or ``idle_screen`` (see ``__init__``)."""
        return self._display_overrides.setdefault((mac, block), {})

    async def async_write_display_setting(
        self,
        mac: str,
        configuration: ResideoConfiguration,
        *,
        block: str,
        changes: dict[str, Any],
    ) -> dict[str, Any]:
        """Change keys of ``backlight`` or ``idle_screen``, sending the block whole.

        ``changes`` is keyed as the block is read. Keys with no pending override are sent as
        the current ``configuration`` snapshot has them. A failed write takes its overrides
        back, so it can't poison the next body.
        """
        override = self.display_override(mac, block)
        before = dict(override)
        override.update(changes)
        try:
            if block == "idle_screen":
                return await self.api.async_set_display_configuration(
                    mac, {**configuration.idle_screen, **override}
                )
            merged = {**configuration.backlight, **override}
            return await self.api.async_set_backlight_configuration(
                mac,
                active=merged["Active"],
                inactive=merged["Inactive"],
                auto=merged["AutoBacklightLevel"],
                remote_change_indication=merged["RemoteChangeIndication"],
                # Sent only with auto-brightness on, as it is reported and as it was tried.
                auto_level=merged.get("AutoLevel") if merged["AutoBacklightLevel"] else None,
            )
        except Exception:
            override.clear()
            override.update(before)
            raise

    def setpoint_limit_override(self, mac: str) -> dict[str, Any]:
        """Shared optimistic overrides for a device's four setpoint limits (see ``__init__``)."""
        return self._setpoint_limit_overrides.setdefault(mac, {})

    async def async_write_setpoint_limit(
        self,
        mac: str,
        configuration: ResideoConfiguration,
        *,
        field: str,
        value: float,
    ) -> dict[str, Any]:
        """Set one setpoint limit, sending the full four-field body from the shared overrides.

        ``field`` is one of ``heat_min`` / ``heat_max`` / ``cool_min`` / ``cool_max``. Fields with
        no pending override fall back to the current ``configuration`` snapshot.
        """
        return await self._async_write_with_override(
            self.setpoint_limit_override(mac),
            field,
            value,
            lambda ov: self.api.async_set_setpoint_capabilities(
                mac,
                heat_min=ov.get("heat_min", configuration.min_heat_setpoint),
                heat_max=ov.get("heat_max", configuration.max_heat_setpoint),
                cool_min=ov.get("cool_min", configuration.min_cool_setpoint),
                cool_max=ov.get("cool_max", configuration.max_cool_setpoint),
            ),
        )

    def priority_override(self, mac: str) -> dict[int, bool]:
        """Shared optimistic overrides for which rooms are selected (see ``__init__``)."""
        return self._priority_overrides.setdefault(mac, {})

    def selected_rooms(self, mac: str, priority: ResideoPriority) -> list[int]:
        """The rooms selected once every pending switch is applied to what the cloud reports."""
        override = self.priority_override(mac)
        reported = set(priority.selected_rooms)
        return sorted(
            room for room in reported | set(override) if override.get(room, room in reported)
        )

    async def async_write_room_priority(
        self, mac: str, priority: ResideoPriority, *, room_id: int, selected: bool
    ) -> dict[str, Any]:
        """Select or deselect one room, sending the full list from the shared overrides.

        Sent as ``PickARoom`` with the hold status the thermostat reports. The switch refuses
        anything but the one combination a thermostat has confirmed (see ``set_priority``).
        """
        return await self._async_write_with_override(
            self.priority_override(mac),
            room_id,
            selected,
            lambda _override: self.api.async_set_priority(
                mac,
                PRIORITY_PICK_A_ROOM,
                self.selected_rooms(mac, priority),
                status=priority.priority_status,
            ),
        )

    # -- SignalR streaming ----------------------------------------------------
    async def async_start_streams(self) -> None:
        """Build + connect one stream per location with a thermostat. Raises on first-connect failure.

        On success, schedules each supervisor (``async_run``) as a background task. A connect
        failure raises ``ConfigEntryNotReady`` / ``ConfigEntryAuthFailed`` so setup is retried —
        push is the contract, so we never proceed without it.
        """
        known = set(self._macs)
        for target in self._targets:
            device_ids = [m for m in target.device_ids if m in known]
            if not device_ids or not target.node_id:
                continue
            self._streams.append(
                self.api.create_stream(
                    target.node_id,
                    device_ids,
                    self._on_stream_event,
                    on_connected=partial(self._on_stream_connected, device_ids),
                    on_error=self._on_stream_error,
                )
            )
        if not self._streams:
            raise ConfigEntryNotReady(
                f"Found {len(self._macs)} thermostat(s), but no account location "
                "supports live updates (SignalR)"
            )

        try:
            for stream in self._streams:
                await stream.async_connect_once_or_raise(STREAM_CONNECT_TIMEOUT)
        except ResideoAuthError as err:
            await self.async_stop_streams()
            raise ConfigEntryAuthFailed(str(err)) from err
        except Exception as err:
            # Every error, as in the stream's own reconnect loop: one that got past this would
            # leave the entry failed for good, which Home Assistant doesn't retry, and the
            # streams already open would stay open.
            await self.async_stop_streams()
            raise ConfigEntryNotReady(f"SignalR stream failed to start: {err}") from err

        for stream in self._streams:
            self.config_entry.async_create_background_task(
                self.hass, stream.async_run(), name=f"{DOMAIN}_signalr"
            )

    async def async_stop_streams(self) -> None:
        """Tear down all streams (graceful unsubscribe + close) + cancel every pending resync."""
        streams, self._streams = self._streams, []
        for stream in streams:
            await stream.async_stop()
        self._resync_debouncer.async_shutdown()
        if self._resync_task is not None:
            self._resync_task.cancel()
        if self._resync_timer is not None:
            self._resync_timer()
            self._resync_timer = None

    def _log_event(
        self, kind: str, device_id: str | None, name: str | None, value: Any, section: str
    ) -> None:
        """Write one event to the debug log, blanked by the diagnostics file's rules.

        An event carries serial numbers and the names people gave their rooms, and debug logs
        get posted in issues. ``section`` is the part of that file whose rules apply. The
        location's other devices send events too, so their MACs are blanked as well.
        """
        if not _LOGGER.isEnabledFor(logging.DEBUG):
            return
        # Imported here because diagnostics imports this module.
        from .diagnostics import scrub

        _LOGGER.debug(
            "%s %s %s: %s",
            kind,
            self._label(device_id),
            name,
            scrub({section: value}, self.all_macs)[section],
        )

    @callback
    def _on_stream_event(self, event: ResideoEvent) -> None:
        """Apply one SignalR event to the cached data (called on the loop from the recv loop)."""
        if isinstance(event, ResideoChangeConfirm):
            self.capture.record_change(event)
            if not event.success:
                # The cloud accepted (202) but the device/service rejected the change — the
                # optimistic UI value will be rolled back by the reconcile refresh.
                _LOGGER.warning(
                    "Resideo rejected change %s (txn=%s) for %s",
                    event.change_name,
                    event.transaction_id,
                    self._label(event.device_id),
                )
                return
            _LOGGER.debug(
                "ChangeRequest %s ok txn=%s", event.change_name, event.transaction_id
            )
            # Settings changes (Feels Like, Adaptive Recovery, schedule, reminders, ...) ride
            # ChangeRequest and carry NO values -> re-read the shadow to reflect them (spec §9a/§9.1).
            self.schedule_resync()
            return
        if isinstance(event, ResideoUnknownEvent):
            self.capture.record_notification(event)
            # The whole account's rules: what such a body holds is anyone's guess.
            self._log_event(
                "Unknown notification", event.device_id, event.notification_type, event.body, "account"
            )
            return
        # The raw push is the evidence in most bug reports (the cloud's shapes are reverse-
        # engineered — e.g. a Sensor push's header does not name the sensor it is from), so it is
        # both sampled for diagnostics and logged, merged or not.
        self.capture.record_push(event)
        if not self.data:
            return
        self._log_event("LiveFeed", event.device_id, event.property_name, event.value, "push")
        current = self.data.get(event.device_id)
        if current is None:
            return  # event for a device we don't track
        if event.property_name not in LIVE_FEED_MERGED_PROPERTIES:
            # A value-bearing type we don't merge in-memory (Schedule*, DrEventStatus, ...) ->
            # resync to reflect it without guessing its push shape.
            self.schedule_resync()
            return
        for pushed in self._reads:
            if event.device_id in pushed:
                pushed[event.device_id].append(event)
        updated = self._replay(event.device_id, current, [event])
        # Pushes the new data AND clears any prior error state -> entities available again.
        self.async_set_updated_data({**self.data, event.device_id: updated})

    def _replay(
        self, mac: str, data: ResideoDeviceData, events: Iterable[ResideoLiveFeed]
    ) -> ResideoDeviceData:
        """``data`` with these pushes merged into it."""
        for event in events:
            new_shadow, new_rooms = apply_live_feed(
                data.thermostat.attributes, data.rooms.attributes, event
            )
            data = ResideoDeviceData(
                thermostat=ResideoThermostat(new_shadow),
                rooms=ResideoRooms(new_rooms),
                configuration=data.configuration,
                priority=data.priority,
            )
            self.capture.record_merge(mac)
        return data

    @contextmanager
    def _collecting_pushes(self) -> Iterator[dict[str, list[ResideoLiveFeed]]]:
        """Collect the pushes that arrive for the thermostats the caller puts in the dict.

        Reading a large account takes a while and pushes go on arriving. A snapshot taken before
        one of them would put the old value back, so the reader merges them into it again.
        """
        pushed: dict[str, list[ResideoLiveFeed]] = {}
        self._reads.append(pushed)
        try:
            yield pushed
        finally:
            self._reads = [other for other in self._reads if other is not pushed]

    @callback
    def schedule_resync(self) -> None:
        """Schedule the debounced REST resync (coalesces bursts into one refresh).

        Used for value-less stream events (settings ChangeRequests, unmerged LiveFeed types)
        and by entities after a write — the optimistic value covers the UI meanwhile, and the
        debounce lets the just-written value settle on the cloud before it is re-read.
        """
        self._resync_debouncer.async_schedule_call()

    async def _on_stream_connected(self, device_ids: list[str]) -> None:
        """Have the location's thermostats read again: changes missed while down, and the fields
        that are never pushed.

        Each location's connection is cycled every few minutes, and several often drop together.
        Reading the whole account at once for each of them ran a large one into Resideo's rate
        limit, so this only notes which thermostats are due. With the entities unavailable there
        is nothing to keep showing meanwhile, and the read starts right away.
        """
        self._resync_due.update(device_ids)
        delay = 0.0
        if self.last_update_success:
            next_allowed = self._last_resync + RECONNECT_RESYNC_MIN_GAP - monotonic()
            delay = max(RECONNECT_RESYNC_DELAY, next_allowed)
        self._schedule_paced_resync(delay)

    # -- paced resync ---------------------------------------------------------
    @property
    def _rate_limited(self) -> bool:
        return monotonic() < self._rate_limited_until

    def _back_off(self) -> None:
        """Send no re-reads for a while after an HTTP 429."""
        if self._rate_limited:
            return  # two reads ran into the same limit
        _LOGGER.warning(
            "Resideo is limiting requests (HTTP 429), reading again in %.0fs",
            self._rate_limit_backoff,
        )
        self._rate_limited_until = monotonic() + self._rate_limit_backoff
        self._rate_limit_backoff = min(self._rate_limit_backoff * 2, RATE_LIMIT_BACKOFF_MAX)

    @callback
    def _schedule_paced_resync(self, delay: float) -> None:
        """Start the paced resync in ``delay`` seconds, or when a rate limit allows it.

        Everyone who asks shares one timer, and it only ever moves earlier.
        """
        now = monotonic()
        due = max(now + delay, self._rate_limited_until)
        if self._resync_timer is not None:
            if self._resync_timer_due <= due:
                return
            self._resync_timer()
        self._resync_timer_due = due
        self._resync_timer = async_call_later(
            self.hass, due - now, HassJob(self._start_paced_resync, cancel_on_shutdown=True)
        )

    @callback
    def _start_paced_resync(self, _now: datetime) -> None:
        self._resync_timer = None
        if self._resync_task is not None and not self._resync_task.done():
            return  # it schedules another when it ends, for whatever became due meanwhile
        self._resync_task = self.config_entry.async_create_background_task(
            self.hass, self._async_paced_resync(), name=f"{DOMAIN}_resync"
        )

    async def _async_paced_resync(self) -> None:
        """Read the thermostats that are due, one at a time, showing each as it arrives.

        Now and then a read fails for no lasting reason, while the state held is only as old as
        the last push. So a failed one keeps its state and is read once more; entities go
        unavailable when that fails too and no thermostat in the account can be read. A 503 from
        all of them and a rejected token are reported at once, as everywhere else.
        """
        due = [mac for mac in self._macs if mac in self._resync_due]
        self._resync_due.clear()
        self._last_resync = monotonic()
        failed: dict[str, ResideoError] = {}
        for index, mac in enumerate(due):
            if index:
                await asyncio.sleep(RESYNC_SPACING)
            if self._rate_limited:
                self._resync_due.update(due[index:])
                break
            try:
                with self._collecting_pushes() as pushed:
                    pushed[mac] = []
                    data = await self.async_read_device(mac)
            except ResideoAuthError as err:
                self._on_stream_error(err)
                return
            except ResideoError as err:
                if _is_rate_limit(err):
                    self._back_off()
                    self._resync_due.update(due[index:])
                    break
                failed[mac] = err
                continue
            self.capture.record_read(mac)
            data = self._replay(mac, data, pushed[mac])
            async_clear_unavailable(self.hass, self.config_entry)
            self.async_set_updated_data({**self.data, mac: data})
        else:
            self._rate_limit_backoff = RATE_LIMIT_BACKOFF
        if failed:
            self._handle_failed_reads(failed)
        self._failed_reads.difference_update(due)
        self._failed_reads.update(failed)
        if self._resync_due:
            self._schedule_paced_resync(RESYNC_DEBOUNCE)

    def _handle_failed_reads(self, failed: dict[str, ResideoError]) -> None:
        """Read again what failed for the first time, and report an account that can't be read."""
        reasons = "; ".join(f"{self._label(mac)}: {err}" for mac, err in failed.items())
        again = failed.keys() - self._failed_reads
        if self._failed_reads | failed.keys() >= set(self._macs):
            refusal = next(
                (err for err in failed.values() if isinstance(err, ResideoUnavailableError)), None
            )
            if refusal is not None:
                self._on_stream_error(refusal)
                return
            if not again:
                self.async_set_update_error(UpdateFailed(reasons))
                return
        _LOGGER.warning("Resync after a reconnect failed: %s", reasons)
        self._resync_due.update(again)

    @callback
    def _on_stream_error(self, err: Exception) -> None:
        """A sustained stream failure -> entities unavailable (reported, not masked by polling)."""
        if isinstance(err, ResideoUnavailableError):
            async_report_unavailable(self.hass, self.config_entry, err)
            self.async_set_update_error(UpdateFailed(unavailable_reason(err)))
            return
        self.async_set_update_error(UpdateFailed(str(err)))
        if isinstance(err, ResideoAuthError):
            self.config_entry.async_start_reauth(self.hass)
