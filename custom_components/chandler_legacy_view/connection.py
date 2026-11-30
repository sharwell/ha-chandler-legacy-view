"""Active Bluetooth connection management for Chandler valves."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timedelta
from enum import Enum, IntEnum
from random import SystemRandom

from bleak.backends.client import BaseBleakClient
from bleak_retry_connector import (
    BLEAK_RETRY_EXCEPTIONS,
    BleakClientWithServiceCache,
    establish_connection,
)
from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CALLBACK_TYPE, CoreState, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import (
    BLE_OPERATION_TIMEOUT_SECONDS,
    CONF_DEFAULT_PASSCODE,
    CONF_DEVICE_PASSCODES,
    CONNECTION_MIN_RETRY_INTERVAL,
    CONNECTION_POLL_INTERVAL,
    CONNECTION_TIMEOUT_SECONDS,
    CONNECTION_TEARDOWN_BUDGET_SECONDS,
    DATA_BLUETOOTH_OWNERS,
    DEFAULT_PERSISTENT_POLL_INTERVAL_SECONDS,
    DEFAULT_VALVE_PASSCODE,
    MAX_PERSISTENT_POLL_INTERVAL_SECONDS,
    MIN_PERSISTENT_POLL_INTERVAL_SECONDS,
    POLL_EXCHANGE_TIMEOUT_SECONDS,
    PERSISTENT_EXCHANGE_TIMEOUT_SECONDS,
)
from .ble_operations import OwnedBluetoothOperations
from .cycle import (
    CYCLE_READING, EVB034_MOVING, EVB034_WAITING_IN_BRINE_SOAK, CycleAction,
    cycle_program, evb019_cycle, evb034_moving, supports_soak,
)
from .device_registry import async_update_device_serial_number
from .discovery import ValveDiscoveryChange, ValveDiscoveryManager, _map_valve_type
from .entity import advertisement_is_clack_valve
from .models import ValveAdvertisement, ValveCapabilities, ValveCycleStatus, ValveDashboardData
from .evb034 import Evb034ProtocolError, Evb034Session
from .evb034_data import (
    CYCLE_FIELDS, READING_FIELDS, READING_KEYS, cycle_value, decode_dashboard, integer,
    valid_reading_keys,
)
from .freshness import FreshnessPolicy, ReadingFreshness, READINGS, RECOVERY_ALLOWANCE
from .preferences import ValvePreferences, PERSISTENT_ENABLED, PERSISTENT_INTERVAL, persistent_interval
from .protocol_compatibility import (
    PreviousProtocol,
    password_digits,
    previous_dashboard_packet_index,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class _ValveGattProfile:
    """Describe the expected BLE services for an EVB019 valve."""

    service_uuid: str
    notify_char_uuid: str
    write_char_uuid: str


@dataclass
class _DisplayBatch:
    """Keep unsent desired values separate from commands already on the wire."""

    pending: list[tuple[bool, asyncio.Future[None]]] = field(default_factory=list)
    active: list[asyncio.Future[None]] = field(default_factory=list)
    confirmed: list[asyncio.Future[None]] = field(default_factory=list)
    task: asyncio.Task[None] | None = None


_EVB019_GATT_PROFILES: tuple[_ValveGattProfile, ...] = (
    _ValveGattProfile(
        service_uuid="00001000-0000-1000-8000-00805f9b34fb",
        notify_char_uuid="00001002-0000-1000-8000-00805f9b34fb",
        write_char_uuid="00001001-0000-1000-8000-00805f9b34fb",
    ),
    _ValveGattProfile(
        service_uuid="6e400001-b5a3-f393-e0a9-e50e24dcca9e",
        notify_char_uuid="6e400003-b5a3-f393-e0a9-e50e24dcca9e",
        write_char_uuid="6e400002-b5a3-f393-e0a9-e50e24dcca9e",
    ),
    _ValveGattProfile(
        service_uuid="a725458c-bee1-4d2e-9555-edf5a8082303",
        notify_char_uuid="a725458c-bee2-4d2e-9555-edf5a8082303",
        write_char_uuid="a725458c-bee3-4d2e-9555-edf5a8082303",
    ),
)


class ValveRequestCommand(IntEnum):
    """Known EVB019 request opcodes."""

    RESET = 114
    SETTINGS = 121
    DEVICE_LIST = 116
    DASHBOARD = 117
    ADVANCED_SETTINGS = 118
    STATUS_AND_HISTORY = 119
    DEALER_INFORMATION = 120


_EVB019_REQUEST_PACKET_LENGTH = 20
_DEVICE_LIST_RESPONSE_TIMEOUT_SECONDS = 5
_DEVICE_LIST_MIN_RESPONSE_LENGTH = 18
_DASHBOARD_RESPONSE_TIMEOUT_SECONDS = 5
_DISPLAY_READBACK_TIMEOUT_SECONDS = 9
_CYCLE_STATUS_TIMEOUT_SECONDS = 9
_RESET_BUFFER_TIMEOUT_SECONDS = 5
_DISCONNECT_TIMEOUT_SECONDS = 30
_DASHBOARD_PACKET_COUNT = 6
_DEFAULT_SERIAL_NUMBER = "FFFFFFFF"
_MAX_AUTHENTICATION_ATTEMPTS = 4


_CRC_RANDOM = SystemRandom()
_CRC_ALLOWED_POLYNOMIALS: tuple[int, ...] = tuple(
    polynomial
    for polynomial in range(1, 256)
    if 4 <= int.bit_count(polynomial) <= 5
)


async def _async_wait_for_cleanup(task: asyncio.Task[None]) -> None:
    """Wait within the cleanup budget, delaying propagation of caller cancellation.

    Keep joining the same task after repeated cancellation. Budget expiry
    leaves the worker owned and running; if cancellation was requested, that
    cancellation still takes precedence over the wait's timeout/result.
    """

    cancelled: asyncio.CancelledError | None = None
    deadline = asyncio.get_running_loop().time() + CONNECTION_TEARDOWN_BUDGET_SECONDS
    try:
        while not task.done():
            try:
                remaining = max(0, deadline - asyncio.get_running_loop().time())
                done, _ = await asyncio.wait({task}, timeout=remaining)
                if not done:
                    # The caller retains this worker; a deadline never means
                    # that old transport work or cleanup can be forgotten.
                    raise TimeoutError("Bluetooth cleanup exceeded 45 seconds")
            except asyncio.CancelledError as exc:
                # Keep a strong reference and drain the same task, even when
                # shutdown requests cancellation more than once.
                cancelled = exc
        task.result()
    finally:
        if cancelled is not None:
            raise cancelled


class _ChandlerCrc8:
    """Reproduce the CRC8 helper used by the mobile application."""

    def __init__(self) -> None:
        """Initialize the CRC helper with a default configuration."""

        self._polynomial = 0
        self._seed = 0

    def set_options(self, polynomial: int, seed: int) -> None:
        """Configure the CRC calculation parameters."""

        self._polynomial = polynomial & 0xFF
        self._seed = seed & 0xFF

    def compute(self, value: int) -> int:
        """Return the CRC8 value for ``value`` using the configured options."""

        crc = (self._seed ^ (value & 0xFF)) & 0xFF
        for _ in range(8):
            if crc & 0x80:
                crc = ((crc << 1) ^ self._polynomial) & 0xFF
            else:
                crc = (crc << 1) & 0xFF
        self._seed = crc
        return crc

    def compute_legacy(self, value: int) -> int:
        """Return the legacy CRC8 value for ``value`` using the configured options."""

        data = value & 0xFF
        seed = self._seed & 0xFF
        for _ in range(8):
            seed_has_high_bit = seed & 0x80
            seed = (seed << 1) & 0xFF
            if data & 0x80:
                seed = (seed | 0x01) & 0xFF
            data = (data << 1) & 0xFF
            if seed_has_high_bit:
                seed ^= self._polynomial
        self._seed = seed & 0xFF
        return self._seed


class ValveAuthenticationState(IntEnum):
    """Authentication result associated with a decoded passcode."""

    UNKNOWN = -1
    NOT_AUTHENTICATED = 0
    AUTHENTICATED = 128

    @classmethod
    def from_status(cls, value: int) -> "ValveAuthenticationState":
        """Return the authentication state encoded in the status byte."""

        if value == cls.NOT_AUTHENTICATED:
            return cls.NOT_AUTHENTICATED
        if value == cls.AUTHENTICATED:
            return cls.AUTHENTICATED
        return cls.UNKNOWN


class ValveAuthenticationProtocol(Enum):
    """Protocol learned from validated metadata or a DeviceList challenge."""

    UNKNOWN = "unknown"
    CLASSIC = "classic"
    COUNTER = "counter"


class ValvePasswordDecodeState(Enum):
    """State machine describing the result of a passcode decode attempt."""

    UNKNOWN = "unknown"
    CLASSIC = "classic"
    VALID = "valid"
    INVALID = "invalid"
    RETRY = "retry"
    RECOVERED = "recovered"
    RECOVERY_FAILED = "recovery_failed"
    AUTH_NEEDED = "auth_needed"


@dataclass(slots=True)
class ValveDecodedPassword:
    """Decoded passcode information reported by a DeviceList packet."""

    state: ValvePasswordDecodeState
    authentication_state: ValveAuthenticationState
    authentication_required: bool
    passcode: str


@dataclass(slots=True)
class ValvePasscodeConfiguration:
    """Configured passcode information for a valve."""

    value: str | None
    is_override: bool


class ValveConnection:
    """Own one valve's reads, settings, freshness, and Bluetooth cleanup.

    Use on HA's event loop. A requested persistent connection is a monitoring
    preference, not proof of a live link. Retired external I/O remains owned
    until release is confirmed, including after this runtime is unloaded.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        address: str,
        config_entry_id: str,
        passcode_getter: Callable[[str], ValvePasscodeConfiguration] | None = None,
        connection_state_callback: Callable[[str, bool], None] | None = None,
        metadata_callback: Callable[[ValveAdvertisement], None] | None = None,
        preferences: ValvePreferences | None = None,
    ) -> None:
        """Initialize the valve connection handler."""

        self._hass = hass
        self._address = address
        self._config_entry_id = config_entry_id
        self._advertisement: ValveAdvertisement | None = None
        self._available = False
        self._last_seen: datetime | None = None
        self._last_success: datetime | None = None
        self._last_confirmation_time: float | None = None
        self._reading_revision = 0
        self._recovery_requested = True
        self._last_attempt_failed = False
        self._due_cancel: CALLBACK_TYPE | None = None
        self._refresh_task: asyncio.Task | None = None
        self._session_read_task: asyncio.Task | None = None
        self._session_read_start_revision = 0
        self._poll_start_revision = 0
        self._lock = asyncio.Lock()
        self._setting_lock = asyncio.Lock()
        self._setting_tasks: set[asyncio.Task] = set()
        self._display_batch: _DisplayBatch | None = None
        self._unloaded = False
        self._next_connection_time: datetime | None = None
        self._cooldown_cancel: CALLBACK_TYPE | None = None
        self._request_characteristic: tuple[str, set[str]] | None = None
        self._serial_number: str | None = None
        self._device_list_is_twin_valve: bool | None = None
        self._device_list_firmware_version: int | None = None
        self._device_list_valve_type: str | None = None
        self._device_list_decoded_password: ValveDecodedPassword | None = None
        self._authentication_protocol = ValveAuthenticationProtocol.UNKNOWN
        self._device_list_password_state = ValvePasswordDecodeState.UNKNOWN
        self._device_list_password_retries = 0
        self._device_list_authentication_state = ValveAuthenticationState.UNKNOWN
        self._device_list_connection_counter: int | None = None
        self._authentication_failed = False
        self._authentication_failed_passcode: str | None = None
        self._dashboard_data: ValveDashboardData | None = None
        self._dashboard_listeners: list[Callable[[ValveDashboardData | None], None]] = []
        self._entity_capabilities = ValveCapabilities()
        self._capability_listeners: list[Callable[[], None]] = []
        self._authentication_listeners: list[Callable[[bool], None]] = []
        self._passcode_getter = passcode_getter
        self._connection_state_callback = connection_state_callback
        self._metadata_callback = metadata_callback
        self._crc8 = _ChandlerCrc8()
        self._previous_protocol = PreviousProtocol()
        self._preferences = preferences
        self._preference_listeners: list[Callable[[], None]] = []
        self._interval_changed = asyncio.Event()
        self._persistent_connection_enabled = preferences.enabled(address) if preferences else False
        self._persistent_poll_interval = preferences.interval(address) if preferences else DEFAULT_PERSISTENT_POLL_INTERVAL_SECONDS
        self._persistent_task: asyncio.Task[None] | None = None
        self._pending_persistent_client: BaseBleakClient | None = None
        self._persistent_stop_task: asyncio.Task[None] | None = None
        self._evb034_session: Evb034Session | None = None
        self._evb034_client: BaseBleakClient | None = None
        self._evb034_subscriptions: list[str] = []
        self._evb034_packet: dict | None = None
        self._evb034_eligible: set[str] = set()
        self._evb034_received_readings: dict = {}
        self._evb034_received_times: dict[str, float] = {}
        self._evb034_position_changed_at = float("-inf")
        self._evb034_soak_started_at = float("-inf")
        self._evb034_soak_ended_at = float("-inf")
        self._evb034_last_update_time: float | None = None
        self._evb034_published_time: float | None = None
        self._evb034_reading_ready = False
        self._transport: OwnedBluetoothOperations | None = None
        self._poll_task: asyncio.Task | None = None
        self._unload_task: asyncio.Task | None = None
        self._freshness_listeners: list[Callable[[], None]] = []
        self._freshness = ReadingFreshness(hass, address, self._freshness_policy, self._notify_freshness)

    @property
    def config_entry_id(self) -> str:
        """Identify the runtime retaining this connection's ownership."""
        return self._config_entry_id

    @property
    def cleanup_pending(self) -> bool:
        """Report an old owner whose external work/release is not confirmed."""

        owner = self._transport
        return owner is not None and owner.retired and not owner.released

    def _transport_changed(self) -> None:
        """Reap an expired owner only after every external operation settles."""

        owner = self._transport
        if owner is None or not owner.retired:
            return
        if owner.released:
            self._transport = None
            owners = self._hass.data.get(DATA_BLUETOOTH_OWNERS, {})
            if owners.get(self._address) is self:
                owners.pop(self._address)
            if owner.expired and self.available:
                # A late I/O completion may make safe recovery possible without
                # another advertisement. The normal cooldown still applies.
                self._hass.loop.call_soon(self.schedule_poll)
        elif owner.client is not None and owner.cleanup_task is None:
            # A cancelled connection attempt can still return a live client.
            # It belongs to the old generation and must never be published.
            self._hass.loop.create_task(self._async_disconnect_client(owner.client))

    async def _async_client_operation(
        self, client, awaitable, description, *,
        timeout=BLE_OPERATION_TIMEOUT_SECONDS, cleanup=False,
    ):
        owner = self._transport
        if owner is None or owner.client is not client or (owner.expired and not cleanup):
            if inspect.iscoroutine(awaitable):
                awaitable.close()
            raise TimeoutError("Bluetooth generation is no longer usable")
        try:
            return await owner.run(awaitable, timeout)
        except TimeoutError:
            _LOGGER.warning("Timed out waiting for %s on valve %s", description, self._address)
            raise

    @property
    def evb034_packet(self) -> dict | None:
        """Return a copy of the latest validated packet, without wire credentials."""
        return dict(self._evb034_packet) if self._evb034_packet is not None else None

    @property
    def address(self) -> str:
        """Return the Bluetooth address of the valve."""

        return self._address

    @property
    def available(self) -> bool:
        """Return ``True`` if the valve is currently available for polling."""

        return self._available and not self._unloaded

    @property
    def last_success(self) -> datetime | None:
        """Return the last successful reading's UTC datetime, or None before success.

        This is a wall-clock representation of receipt; individual reading
        expiration uses monotonic confirmation times instead.
        """

        return self._last_success

    @property
    def serial_number(self) -> str | None:
        """Return the serial number parsed from the most recent DeviceList packet."""

        return self._serial_number

    @property
    def device_list_is_twin_valve(self) -> bool | None:
        """Return ``True`` if the most recent DeviceList packet identified a twin valve."""

        return self._device_list_is_twin_valve

    @property
    def dashboard_data(self) -> ValveDashboardData | None:
        """Return the retained Dashboard value object, or None before acquisition.

        This is shared data, not a copy or a freshness guarantee. Check
        reading_is_current and the field's presence before publishing it.
        """

        return self._dashboard_data

    @property
    def display_off_supported(self) -> bool:
        """Use the Advanced Settings UI gate, not the C4.10 raw flag gate."""
        advertisement = self._advertisement
        if advertisement is None or advertisement.model not in (None, "Evb019", "Evb034"):
            return False
        firmware = self._entity_capabilities.firmware_version
        return self._entity_capabilities.is_twin_valve is True or (
            firmware is not None and firmware >= 413
        )

    async def async_set_display_off(self, enabled: bool) -> None:
        """Set display-off (True blanks the display) and await confirmed readback.

        Require an actual bool; invalid types raise ValueError. Unavailable
        or unsupported controls raise HomeAssistantError. Failed/unconfirmed
        exchanges raise control or transport/timeout errors.
        Unsent changes coalesce to the latest value; a sent command is not
        automatically replayed after an uncertain outcome. Completion includes
        cleanup or handoff to persistent monitoring. Canceling an unsent caller
        withdraws its intent; an already sent command may have affected the valve.
        """
        if type(enabled) is not bool:
            raise ValueError("Display-off must be a boolean")
        if not self.available or not self.display_off_supported:
            raise HomeAssistantError("Display-off control is unavailable for this valve")
        batch = self._display_batch
        if batch is None:
            batch = self._display_batch = _DisplayBatch()
        completed = self._hass.loop.create_future()
        batch.pending.append((enabled, completed))
        if batch.task is None:
            self._start_display_batch(batch)
        try:
            await completed
        finally:
            if completed.cancelled():
                waiting = batch.active + batch.confirmed + [future for _, future in batch.pending]
                if batch.task is not None and not any(not future.done() for future in waiting):
                    batch.task.cancel()

    def _start_display_batch(self, batch: _DisplayBatch) -> None:
        task = asyncio.create_task(self._async_set_display_off(batch))
        batch.task = task
        self._setting_tasks.add(task)
        task.add_done_callback(lambda finished: self._finish_display_batch(batch, finished))

    @callback
    def _finish_display_batch(self, batch: _DisplayBatch, task: asyncio.Task) -> None:
        """Finish callers after cleanup, including a worker canceled before startup."""
        self._setting_tasks.discard(task)
        error = None if task.cancelled() else task.exception()
        cancelled = task.cancelled() or self._unloaded
        finished = batch.active + batch.confirmed
        confirmed = set(batch.confirmed) if not self.cleanup_pending else set()
        if self._unloaded or (error is not None and not finished):
            # A failed connection has not selected a command yet. Fail its
            # callers once rather than automatically retrying their request.
            finished += [future for _, future in batch.pending]
            batch.pending.clear()
        for future in finished:
            if future.done():
                continue
            if cancelled:
                future.cancel()
            elif error is not None and future not in confirmed:
                future.set_exception(error)
            else:
                future.set_result(None)
        batch.active.clear()
        batch.confirmed.clear()
        batch.pending = [(value, future) for value, future in batch.pending if not future.done()]
        if batch.pending and not self._unloaded:
            # These are newer, unsent user requests. Never requeue the active
            # command after a failure with uncertain device adoption.
            self._start_display_batch(batch)
        else:
            self._display_batch = None
            batch.task = None
        self._schedule_next_poll()
        if self._persistent_connection_enabled and not self._setting_tasks:
            self.schedule_poll()

    async def _async_set_display_off(self, batch: _DisplayBatch) -> None:
        async with self._async_control_session():
            if not self.display_off_supported:
                raise HomeAssistantError("Display-off control is unavailable")
            try:
                if not await self._async_poll_locked(
                    control=lambda client: self._async_write_display_batch(client, batch)
                ):
                    raise HomeAssistantError("Valve did not confirm the display-off setting")
                self._raise_if_cleanup_pending()
            except BaseException:
                # The device may have adopted a command whose reply was
                # lost. A pre-command value cannot resolve that outcome.
                self._freshness.invalidate({"display_off"}, "display configuration was not confirmed")
                raise

    @contextlib.asynccontextmanager
    async def _async_control_session(self):
        # A setting owns a finite session. Retire the polling session first so
        # its reader cannot consume a command's readback or race the write.
        async with self._setting_lock:
            poll = self._poll_task
            if poll is not None:
                await asyncio.shield(poll)
            read = self._session_read_task
            if read is not None and not read.done():
                # Teardown cancels session reads and their refresh callers. Let
                # the active bounded read settle before retiring its connection.
                await asyncio.shield(asyncio.gather(read, return_exceptions=True))
            await self._async_stop_persistent_session()
            self._raise_if_cleanup_pending()
            async with self._lock:
                if not self.available or self._authentication_failed:
                    raise HomeAssistantError("Valve control is unavailable or authentication is locked out")
                if not await self._async_prepare_connection():
                    raise HomeAssistantError("Another Bluetooth operation still owns this valve")
                self._poll_task = asyncio.current_task()
                try:
                    yield
                finally:
                    self._poll_task = None

    async def _async_write_display_batch(self, client: BaseBleakClient, batch: _DisplayBatch) -> None:
        """Push the latest unsent value, then drain changes received during readback."""
        while batch.pending:
            pending, batch.pending = batch.pending, []
            pending = [(value, future) for value, future in pending if not future.done()]
            if not pending:
                continue
            batch.active = [future for _, future in pending]
            await self._async_write_display_off(client, pending[-1][0])
            batch.confirmed.extend(batch.active)
            batch.active = []

    async def _async_write_display_off(self, client: BaseBleakClient, enabled: bool) -> None:
        """Use the reference's field-specific command; never rewrite status bits."""
        if not self._has_dashboard_access() or not self.display_off_supported:
            raise HomeAssistantError("Valve has not confirmed access to display-off configuration")
        if client is self._evb034_client:
            session = self._evb034_session
            if session is None:
                raise HomeAssistantError("Valve configuration session ended")
            # Transport ACKs confirm receipt, not adoption of the setting.
            cursor = session.notification_cursor
            started = self._hass.loop.time()
            await session.send_command(b'{"asdo":' + (b'1}' if enabled else b'0}'))
            async with asyncio.timeout(_DISPLAY_READBACK_TIMEOUT_SECONDS):
                while True:
                    packet = await session.next_packet(after=cursor)
                    self._handle_evb034_update(packet)
                    value = packet.get("asdo")
                    # Coalescing can carry an older asdo alongside a new flow
                    # reading. Only this field's own receipt can confirm it.
                    confirmed = getattr(packet, "confirmed_at", {}).get("asdo", float("-inf"))
                    if (type(value) is int and value in (0, 1)
                            and bool(value) == enabled and confirmed >= started):
                        return
        else:
            # CsDataBufferEvb019.getSetDisplayOnOffBuffer: AdvancedSettings
            # filler, field selector 0x47 at 13, Active/Inactive at 14.
            payload = bytearray(self._create_request_payload(ValveRequestCommand.ADVANCED_SETTINGS))
            payload[13:15] = bytes((0x47, int(enabled)))
            if not await self._async_send_payload(client, bytes(payload), command_name="Display-off setting"):
                raise HomeAssistantError("Unable to send the display-off setting")
            # Like the app's pending state, an old value can precede adoption.
            # Retry only reads at the app's one-second cadence, never the write.
            async with asyncio.timeout(_DISPLAY_READBACK_TIMEOUT_SECONDS):
                while True:
                    sent, received = await self._async_request_dashboard(client)
                    if not sent:
                        raise HomeAssistantError("Unable to read back the display-off setting")
                    if (received and self._dashboard_data is not None
                            and self._dashboard_data.display_off is enabled):
                        return
                    await asyncio.sleep(1)

    @property
    def entity_capabilities(self) -> ValveCapabilities:
        """Return confirmed support metadata without changing advertisement data."""

        return self._entity_capabilities

    @property
    def latest_advertisement(self) -> ValveAdvertisement | None:
        """Return the latest valve metadata, including Evb034 packet identity.

        Read on the HA event loop. The record is shared and should be treated
        as read-only. None means no advertisement has been observed yet.
        """
        return self._advertisement

    def cycle_action_supported(self, action: CycleAction) -> bool:
        """Return whether the valve program supports the selected button.

        The reference app's menu omits the one-time scheduled action on twins.
        This checks capabilities only. Eligibility also requires current state.
        """
        capabilities = self.entity_capabilities
        if not isinstance(action, CycleAction) or not cycle_program(capabilities):
            return False
        if action is CycleAction.SCHEDULE:
            return capabilities.is_twin_valve is False
        return True

    def cycle_action_available(self, action: CycleAction) -> bool:
        """Return UI eligibility based on the last confirmed cycle snapshot.

        An on-demand session may have disconnected since this snapshot. The
        command always checks fresh state on the authenticated write session.
        """
        return (
            self.available and not self.authentication_lockout
            and self.cycle_action_supported(action) and self._cycle_matches(action)
        )

    @property
    def _cycle(self) -> ValveCycleStatus | None:
        return self._dashboard_data.cycle if self._dashboard_data is not None else None

    def _cycle_matches(self, action: CycleAction) -> bool:
        cycle = self._cycle
        if cycle is None or cycle.moving is not False or cycle.step is None:
            return False
        evb034 = self._evb034_client is not None or self._advertisement.model == "Evb034"
        if evb034 and supports_soak(self.entity_capabilities) and cycle.soaking is None:
            return False
        if action is CycleAction.ADVANCE:
            return cycle.active is True or cycle.soaking is True
        if (
            action is CycleAction.START and not evb034
            and (self._dashboard_data.bypass_setting_enabled
                 or self._dashboard_data.shutoff_setting_enabled)
        ):
            return False
        return cycle.active is False and cycle.soaking is not True and cycle.step in ("service", "standby")

    async def async_cycle_action(self, action: CycleAction) -> None:
        """Send one button intent on a fresh authenticated session.

        Start and advance await a confirmed cycle change. Schedule sends
        one request, as the app exposes no distinct confirmation of queueing.
        State, access, and unconfirmed exchanges raise HomeAssistantError.
        Cancellation ends the caller's operation and never replays a command
        that may have reached the valve.
        """
        if not self.cycle_action_available(action):
            raise HomeAssistantError("Cycle action is unavailable for the reported valve state")
        expected_step = self._cycle.step
        task = asyncio.create_task(self._async_cycle_action(action, expected_step))
        self._setting_tasks.add(task)
        try:
            await task
        finally:
            self._setting_tasks.discard(task)
            self._schedule_next_poll()
            if self._persistent_connection_enabled and not self._setting_tasks:
                self.schedule_poll()

    async def _async_cycle_action(self, action: CycleAction, expected_step: str) -> None:
        async with self._async_control_session():
            if not await self._async_poll_locked(
                control=lambda client: self._async_write_cycle_action(client, action, expected_step)
            ):
                raise HomeAssistantError("Valve did not return authenticated data for the cycle action")
            self._raise_if_cleanup_pending()

    async def _async_write_cycle_action(
        self, client: BaseBleakClient, action: CycleAction, expected_step: str
    ) -> None:
        session = self._evb034_session if client is self._evb034_client else None
        if session is not None:
            async with asyncio.timeout(_CYCLE_STATUS_TIMEOUT_SECONDS):
                while not self._cycle_state_received(action):
                    self._handle_evb034_update(await session.next_packet())
        if (
            not self._has_dashboard_access() or not self.cycle_action_supported(action)
            or not self._cycle_matches(action)
            or not self.reading_is_current(CYCLE_READING)
            or (action is CycleAction.ADVANCE and self._cycle.step != expected_step)
        ):
            raise HomeAssistantError("Fresh valve state does not permit the requested cycle action")

        scheduled = action is CycleAction.SCHEDULE
        try:
            if session is not None:
                cursor = session.notification_cursor
                started = self._hass.loop.time()
                await session.send_command(b'{"grl":0}' if scheduled else b'{"grn":0}', retry=False)
                if scheduled:
                    return
                async with asyncio.timeout(_CYCLE_STATUS_TIMEOUT_SECONDS):
                    while True:
                        self._handle_evb034_update(await session.next_packet(after=cursor))
                        keys = ("gra", "dps") if action is CycleAction.START else ("drcp", "dps")
                        times = self._evb034_received_times
                        phase_received = any(
                            self._evb034_received_readings.get(key) is not None
                            and times.get(key, float("-inf")) >= started for key in keys
                        )
                        arrived = action is CycleAction.START or times.get("grs", float("-inf")) >= started
                        if phase_received and arrived and self._cycle_confirmed(action, expected_step):
                            return
            else:
                payload = bytearray(self._create_request_payload(ValveRequestCommand.DASHBOARD))
                payload[13:15] = b"RT" if scheduled else b"RN"
                if not await self._async_send_payload(client, bytes(payload), command_name="cycle action"):
                    raise HomeAssistantError("The valve cycle request could not be confirmed")
                if scheduled:
                    return
                async with asyncio.timeout(_CYCLE_STATUS_TIMEOUT_SECONDS):
                    while True:
                        sent, received = await self._async_request_dashboard(client)
                        if not sent:
                            raise HomeAssistantError("Unable to read back the cycle action")
                        if received and self._cycle_confirmed(action, expected_step):
                            return
                        await asyncio.sleep(1)
        except BaseException:
            # The valve may have received a command whose response was lost.
            self._freshness.invalidate({CYCLE_READING}, "cycle action outcome was not confirmed")
            raise

    def _cycle_state_received(self, action: CycleAction) -> bool:
        cycle = self._cycle
        if cycle is None or not self.reading_is_current(CYCLE_READING):
            return False
        if cycle.moving is True or (
            action is not CycleAction.ADVANCE and (cycle.active is True or cycle.soaking is True)
        ):
            return True  # Sufficient evidence to reject the action.
        if cycle.moving is None or cycle.step is None or (
            supports_soak(self.entity_capabilities) and cycle.soaking is None
        ):
            return False
        return cycle.active is not None or cycle.soaking is True

    def _cycle_confirmed(self, action: CycleAction, expected_step: str) -> bool:
        cycle = self._cycle
        if cycle is None:
            return False
        if action is CycleAction.START:
            return cycle.active is True or cycle.soaking is True
        return cycle.moving is False and cycle.step not in (None, expected_step)

    @property
    def authentication_lockout(self) -> bool:
        """Return ``True`` if authentication attempts are currently locked out."""

        return self._authentication_failed

    @property
    def persistent_connection_enabled(self) -> bool:
        """Return ``True`` if persistent connections are currently requested."""

        return self._persistent_connection_enabled

    @property
    def persistent_poll_interval(self) -> float:
        """Return the configured persistent poll interval in seconds."""

        return self._persistent_poll_interval

    @property
    def on_demand_poll_interval(self) -> float:
        """Return the effective expected on-demand interval in seconds."""
        return self._preferences.on_demand_interval(self._address) if self._preferences else CONNECTION_POLL_INTERVAL.total_seconds()

    def _freshness_policy(self) -> FreshnessPolicy | None:
        if self._persistent_connection_enabled:
            interval = self.persistent_poll_interval
            return FreshnessPolicy("persistent", interval, max(3 * interval, 120))
        interval = self.on_demand_poll_interval
        return FreshnessPolicy("on-demand", interval, interval + RECOVERY_ALLOWANCE)

    def reading_is_current(self, key: str) -> bool:
        """Return freshness eligibility for a READINGS key, not value presence.

        Evb034 also needs a baseline in the current eligible session. Evb019
        may be unexpired while initial acquisition still has no value; callers
        must check the corresponding Dashboard field separately.
        """
        if self._evb034_client is not None or (
            self._advertisement is not None and self._advertisement.model == "Evb034"
        ):
            return key in self._evb034_eligible and self._freshness.current(key)
        return self._freshness.current(key)

    def add_freshness_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Subscribe to freshness changes without an initial callback.

        Return a remover to call once when the listener is no longer needed.
        Callbacks run synchronously on the HA event loop.
        """
        self._freshness_listeners.append(listener)
        return lambda: self._freshness_listeners.remove(listener)

    def _notify_freshness(self) -> None:
        for listener in list(self._freshness_listeners):
            listener()

    def _recalculate_freshness(self) -> None:
        self._freshness.recalculate()
        self._notify_freshness()

    def _reading_attempt_due(self) -> bool:
        interval = self.persistent_poll_interval if self._persistent_connection_enabled else self.on_demand_poll_interval
        return (self._last_confirmation_time is None
                or self._hass.loop.time() >= self._last_confirmation_time + interval)

    def _automatic_poll_due(self) -> bool:
        if self._authentication_failed:
            return False
        if self._persistent_connection_enabled:
            return True
        if self._preferences and self._preferences.entry.pref_disable_polling:
            return False
        return (
            self._recovery_requested or self._last_attempt_failed
            or self._last_confirmation_time is None
            or self._hass.loop.time() >= self._last_confirmation_time + self.on_demand_poll_interval
        )

    def _schedule_next_poll(self) -> None:
        """Keep a due-time trigger even when the valve sends no new adverts."""
        if self._due_cancel is not None:
            self._due_cancel()
            self._due_cancel = None
        if (not self.available or self._persistent_connection_enabled
                or self._authentication_failed
                or (self._preferences and self._preferences.entry.pref_disable_polling)):
            return
        delay = 0 if self._automatic_poll_due() else max(
            0, self._last_confirmation_time + self.on_demand_poll_interval - self._hass.loop.time()
        )
        if self._next_connection_time is not None:
            delay = max(delay, (self._next_connection_time - dt_util.utcnow()).total_seconds())
        self._due_cancel = async_call_later(self._hass, max(0.01, delay), self._handle_due_poll)

    @callback
    def _handle_due_poll(self, _):
        self._due_cancel = None
        self.schedule_poll()

    def add_authentication_listener(
        self, listener: Callable[[bool], None]
    ) -> CALLBACK_TYPE:
        """Subscribe listener(locked) and schedule its initial lockout value.

        Return an idempotent remover. Initial delivery is queued on the HA
        event loop; later lockout changes invoke listeners synchronously.
        """

        self._authentication_listeners.append(listener)

        if self._hass is not None:
            self._hass.loop.call_soon(listener, self._authentication_failed)

        def _remove_listener() -> None:
            with contextlib.suppress(ValueError):
                self._authentication_listeners.remove(listener)

        return _remove_listener

    def set_authentication_lockout(self, locked: bool) -> None:
        """Update the authentication lockout state."""

        if locked:
            passcode = self.get_configured_passcode()
            _LOGGER.debug(
                "Valve %s authentication lockout manually enabled", self._address
            )
            self._set_authentication_failed(True, passcode)
            return

        self.clear_authentication_lockout()

    def clear_authentication_lockout(self) -> None:
        """Allow the next connection attempt to retry authentication."""

        if not self._authentication_failed and self._authentication_failed_passcode is None:
            return

        _LOGGER.debug(
            "Valve %s authentication lockout manually cleared", self._address
        )
        self._set_authentication_failed(False)

    def add_preference_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Subscribe to effective preference changes without an initial callback.

        Return a remover to call once at teardown. Synchronous callbacks run
        on the HA event loop; no Bluetooth exchange is required to subscribe.
        """
        self._preference_listeners.append(listener)
        return lambda: self._preference_listeners.remove(listener)

    def _notify_preferences(self) -> None:
        for listener in list(self._preference_listeners):
            listener()

    async def async_apply_preferences(self) -> None:
        """Apply saved options without restarting a healthy live session."""
        if self._preferences is None or self._unloaded:
            return
        await self.async_set_persistent_poll_interval(self._preferences.interval(self._address), persist=False)
        enabled = self._preferences.enabled(self._address)
        if enabled != self._persistent_connection_enabled:
            await self.async_set_persistent_connection_enabled(enabled, persist=False)
        self._notify_preferences()
        self._schedule_next_poll()
        self._recalculate_freshness()

    async def async_set_persistent_connection_enabled(self, enabled: bool, *, persist: bool = True) -> None:
        """Set persistent monitoring intent, saving a valve override by default.

        ``persist=False`` applies already-saved options without rewriting them.
        Enabling schedules work; it does not await an authenticated connection.
        Disabling waits for bounded cleanup and can raise HomeAssistantError
        if release remains quarantined, while retaining the disabled preference.
        """

        if persist and self._preferences is not None:
            self._preferences.set(self._address, PERSISTENT_ENABLED, bool(enabled))
        if enabled:
            if self._persistent_connection_enabled:
                return
            _LOGGER.debug(
                "Persistent connection requested for valve %s", self._address
            )
            self._persistent_connection_enabled = True
            self._recalculate_freshness()
            self._notify_preferences()
            self._schedule_next_poll()
            self._cancel_cooldown()
            self._next_connection_time = None
            self.schedule_poll()
            return

        if not self._persistent_connection_enabled:
            if self._persistent_stop_task is not None:
                await self._async_stop_persistent_session()
            self._raise_if_cleanup_pending()
            return

        _LOGGER.debug(
            "Persistent connection disabled for valve %s", self._address
        )
        self._persistent_connection_enabled = False
        self._recalculate_freshness()
        self._notify_preferences()
        await self._async_stop_persistent_session()
        self._raise_if_cleanup_pending()
        self._schedule_next_poll()

    def _raise_if_cleanup_pending(self) -> None:
        if self.cleanup_pending:
            raise HomeAssistantError(
                f"Bluetooth cleanup for {self._address} is not confirmed. "
                "The old connection is quarantined; retry after the adapter "
                "or proxy reports release. Check the Bluetooth logs."
            )

    async def async_set_persistent_poll_interval(self, seconds: float, *, persist: bool = True) -> None:
        """Apply 1–300 persistent seconds, saving an explicit override by default.

        Invalid values raise HomeAssistantError without updating preferences.
        Equal-to-default writes still save overrides. ``persist=False`` applies
        saved options only. Changes recalculate freshness and wake publication
        scheduling without restarting a healthy session.
        """

        try:
            value = persistent_interval(seconds)
        except (TypeError, ValueError, OverflowError) as exc:
            raise HomeAssistantError(str(exc)) from exc

        if persist and self._preferences is not None:
            self._preferences.set(self._address, PERSISTENT_INTERVAL, value)

        if self._persistent_poll_interval == value:
            return

        _LOGGER.debug(
            "Persistent poll interval for valve %s updated to %.1f seconds",
            self._address,
            value,
        )
        self._persistent_poll_interval = value
        self._recalculate_freshness()
        self._interval_changed.set()
        self._notify_preferences()

    def _get_passcode_configuration(self) -> ValvePasscodeConfiguration:
        """Return the stored passcode configuration for this valve."""

        if self._passcode_getter is None:
            return ValvePasscodeConfiguration(value=None, is_override=False)

        return self._passcode_getter(self._address)

    def get_configured_passcode(self) -> str | None:
        """Return the configured PIN, falling back to ``1234`` for missing/blank data.

        Strip whitespace without validating the PIN or contacting the valve.
        """

        configuration = self._get_passcode_configuration()
        passcode = configuration.value

        if passcode is None:
            return DEFAULT_VALVE_PASSCODE

        normalized = str(passcode).strip()
        if not normalized:
            return DEFAULT_VALVE_PASSCODE

        return normalized

    def add_dashboard_listener(
        self, listener: Callable[[ValveDashboardData | None], None]
    ) -> CALLBACK_TYPE:
        """Subscribe listener(data) and queue retained data when already present.

        Return an idempotent remover. Initial delivery uses the HA event loop;
        later callbacks run synchronously. Data is shared, not copied, and
        consumers still check support, field presence, and freshness.
        """

        self._dashboard_listeners.append(listener)

        if self._dashboard_data is not None:
            self._hass.loop.call_soon(listener, self._dashboard_data)

        def _remove_listener() -> None:
            with contextlib.suppress(ValueError):
                self._dashboard_listeners.remove(listener)

        return _remove_listener

    def update_from_advertisement(self, advertisement: ValveAdvertisement) -> None:
        """Record the most recent Bluetooth advertisement for the valve."""

        self._previous_protocol.observe_advertisement(advertisement)
        self._advertisement = advertisement
        self._available = True
        self._last_seen = dt_util.utcnow()
        if self._authentication_protocol is ValveAuthenticationProtocol.UNKNOWN:
            firmware = advertisement.firmware_version
            if advertisement.is_twin_valve:
                self._set_authentication_protocol(ValveAuthenticationProtocol.COUNTER)
            elif firmware is not None and firmware > 0:
                self._set_authentication_protocol(
                    ValveAuthenticationProtocol.CLASSIC
                    if firmware < 419 else ValveAuthenticationProtocol.COUNTER
                )
            elif advertisement.has_connection_counter is True:
                self._set_authentication_protocol(ValveAuthenticationProtocol.COUNTER)

        previous = self._entity_capabilities
        complete = advertisement.manufacturer_data_complete
        firmware = advertisement.firmware_version
        if advertisement.model == "Evb034":
            # A broadcast can fill a missing program code after the connected
            # controller variant is known. It cannot supply the variant flags.
            valve_type = None
            if previous.valve_type_full is None and previous.is_clack_valve is not None:
                valve_type = advertisement.valve_type_full
            self._update_entity_capabilities(
                firmware_version=firmware if complete else None,
                valve_type=_map_valve_type(valve_type, previous.is_clack_valve is True),
                valve_type_full=valve_type,
            )
            return
        self._update_entity_capabilities(
            firmware_version=firmware if complete else None,
            is_twin_valve=(
                advertisement.is_twin_valve
                if (firmware is not None or advertisement.is_twin_valve)
                and (complete or previous.is_twin_valve is None)
                else None
            ),
            valve_type=(
                advertisement.valve_type
                if complete or previous.valve_type is None
                else None
            ),
            valve_type_full=advertisement.valve_type_full if complete else None,
            is_clack_valve=(
                advertisement_is_clack_valve(advertisement)
                if complete and advertisement.model == "Evb019" and advertisement.name
                else None
            ),
        )

    def add_capability_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Subscribe to confirmed support changes without an initial callback.

        Return an idempotent remover. Callbacks take no arguments and run
        synchronously on the HA event loop.
        """

        self._capability_listeners.append(listener)

        def _remove_listener() -> None:
            with contextlib.suppress(ValueError):
                self._capability_listeners.remove(listener)

        return _remove_listener

    def _update_entity_capabilities(
        self,
        *,
        is_twin_valve: bool | None = None,
        valve_type: str | None = None,
        valve_type_full: int | None = None,
        is_clack_valve: bool | None = None,
        firmware_version: int | None = None,
    ) -> None:
        """Retain known support until newer, explicit metadata supersedes it.

        Unlike password/packet state, this describes the device across polls.
        Missing fields and incomplete advertisements must not erase evidence
        that an existing entity is unsupported.
        """

        previous = self._entity_capabilities
        if valve_type == "Unknown":
            valve_type = None
        updated = ValveCapabilities(
            firmware_version=(
                firmware_version if firmware_version is not None else previous.firmware_version
            ),
            is_twin_valve=(
                is_twin_valve if is_twin_valve is not None else previous.is_twin_valve
            ),
            valve_type=valve_type if valve_type is not None else previous.valve_type,
            valve_type_full=(
                valve_type_full if valve_type_full is not None else previous.valve_type_full
            ),
            is_clack_valve=(
                is_clack_valve if is_clack_valve is not None else previous.is_clack_valve
            ),
        )
        if updated == previous:
            return
        self._entity_capabilities = updated
        for listener in list(self._capability_listeners):
            try:
                listener()
            except Exception:  # pragma: no cover - listener failures are logged
                _LOGGER.exception(
                    "Unexpected error in capability listener for valve %s", self._address
                )

    def _set_authentication_protocol(self, protocol: ValveAuthenticationProtocol) -> None:
        """Retain a resolved protocol independently of partial advertisements."""

        if protocol is self._authentication_protocol:
            return
        self._authentication_protocol = protocol
        _LOGGER.debug("Valve %s authentication protocol: %s", self._address, protocol.value)

    def _reset_device_list_state(self) -> None:
        """Require fresh access confirmation without forgetting the protocol."""

        self._device_list_authentication_state = ValveAuthenticationState.UNKNOWN
        self._device_list_connection_counter = None
        self._device_list_decoded_password = None
        self._device_list_password_state = ValvePasswordDecodeState.UNKNOWN

    def _has_dashboard_access(self) -> bool:
        """Allow access only after authentication or confirmed unprotected access."""

        if self._device_list_authentication_state == ValveAuthenticationState.AUTHENTICATED:
            return True
        decoded = self._device_list_decoded_password
        return (
            self._advertisement is not None
            and (
                self._advertisement.authentication_required is False
                or (
                    self._advertisement.authentication_required is None
                    and self._device_list_firmware_version is not None
                )
            )
            and self._authentication_protocol is ValveAuthenticationProtocol.CLASSIC
            and decoded is not None
            and decoded.state in (
                ValvePasswordDecodeState.VALID,
                ValvePasswordDecodeState.RECOVERED,
            )
        )

    def mark_unavailable(self) -> None:
        """Mark the valve as temporarily unavailable."""

        self._available = False
        self._recovery_requested = True
        self._schedule_next_poll()

    def schedule_poll(self) -> None:
        """Schedule a background poll of the valve."""

        if self._hass.state != CoreState.running:
            _LOGGER.debug(
                "Skipping poll for valve %s; Home Assistant not fully started",
                self._address,
            )
            return

        if not self.available:
            return
        self._freshness.activate()
        if self._automatic_poll_due():
            self._hass.async_create_task(self.async_poll(automatic=True))

    def _cancel_cooldown(self) -> None:
        """Cancel any scheduled retry callback."""

        if self._cooldown_cancel is not None:
            self._cooldown_cancel()
            self._cooldown_cancel = None

    def _set_connection_cooldown(self) -> None:
        """Record the time when the next connection attempt is allowed."""

        self._next_connection_time = dt_util.utcnow() + CONNECTION_MIN_RETRY_INTERVAL

    def _schedule_cooldown_retry(self, delay: float) -> None:
        """Schedule a poll retry once the cooldown expires."""

        if self._cooldown_cancel is not None:
            return

        if delay <= 0:
            self._handle_cooldown_complete(dt_util.utcnow())
            return

        self._cooldown_cancel = async_call_later(
            self._hass, delay, self._handle_cooldown_complete
        )

    @callback
    def _handle_cooldown_complete(self, _: datetime) -> None:
        """Retry polling after the cooldown period."""

        self._cooldown_cancel = None
        if self.available:
            self.schedule_poll()

    def _persistent_task_active(self) -> bool:
        """Return ``True`` while a persistent session or its cleanup is active."""

        if self._persistent_stop_task is not None:
            return True
        task = self._persistent_task
        if task is None:
            return False
        if task.done():
            with contextlib.suppress(Exception):
                task.result()
            self._persistent_task = None
            return False
        return True

    async def _async_stop_persistent_session(self) -> None:
        """Cancel the persistent polling session if one is active."""

        stop_task = self._persistent_stop_task
        if stop_task is None:
            task = self._persistent_task or self._poll_task
            if task is None:
                return

            # Claim the client before cancellation; an unstarted task cannot
            # enter its finally block. Other stop callers must join this worker.
            pending_client = self._pending_persistent_client
            self._pending_persistent_client = None
            task.cancel()
            stop_task = asyncio.create_task(
                self._async_finish_persistent_stop(task, pending_client)
            )
            self._persistent_stop_task = stop_task
        try:
            await _async_wait_for_cleanup(stop_task)
        finally:
            if self._persistent_stop_task is stop_task:
                self._persistent_stop_task = None
                if self._persistent_connection_enabled and not self._unloaded:
                    # Re-enabling during teardown may have scheduled a poll
                    # that was skipped while this stop worker still owned cleanup.
                    self.schedule_poll()

    async def _async_finish_persistent_stop(
        self,
        task: asyncio.Task[None],
        pending_client: BaseBleakClient | None,
    ) -> None:
        """Join the cancelled session and disconnect any unclaimed client."""

        try:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        finally:
            try:
                if pending_client is not None:
                    await self._async_disconnect_client(pending_client)
            finally:
                if self._persistent_task is task:
                    self._persistent_task = None

    def _can_start_persistent_session(self) -> bool:
        """Return ``True`` if a persistent session may be started."""

        if not self._persistent_connection_enabled or self._unloaded:
            return False

        if self._persistent_task_active():
            return False

        return self._has_dashboard_access()

    def _try_begin_persistent_session(self, client: BaseBleakClient) -> bool:
        """Start a persistent polling session if conditions allow."""

        if not self._can_start_persistent_session():
            return False

        _LOGGER.debug(
            "Maintaining persistent connection to valve %s", self._address
        )
        self._pending_persistent_client = client
        keepalive = self._async_persistent_keepalive_loop(client)
        try:
            self._persistent_task = self._hass.loop.create_task(keepalive)
        except Exception:
            self._pending_persistent_client = None
            keepalive.close()
            raise
        return True

    async def _async_persistent_keepalive_loop(
        self, client: BaseBleakClient
    ) -> None:
        """Retain a session for periodic Evb019 reads or Evb034 stream publication."""

        try:
            # From this point, this coroutine's finally block owns cleanup.
            self._pending_persistent_client = None
            while True:
                if (
                    not self._persistent_connection_enabled
                    or self._unloaded
                    or not getattr(client, "is_connected", False)
                ):
                    break

                interval = max(
                    MIN_PERSISTENT_POLL_INTERVAL_SECONDS,
                    min(
                        self._persistent_poll_interval,
                        MAX_PERSISTENT_POLL_INTERVAL_SECONDS,
                    ),
                )

                try:
                    if not await self._async_wait_persistent_interval(client, interval):
                        continue
                except asyncio.CancelledError:
                    raise
                except Evb034ProtocolError as exc:
                    _LOGGER.debug("Evb034 stream for valve %s ended: %s", self._address, exc)
                    break

                if (
                    not self._persistent_connection_enabled
                    or self._unloaded
                    or not getattr(client, "is_connected", False)
                ):
                    break

                try:
                    if client is self._evb034_client and self._evb034_session is not None:
                        refreshed = False
                        for packet in self._evb034_session.pending_packets():
                            refreshed = self._handle_evb034_update(packet) or refreshed
                        continue
                    request_sent, response_received = await self._async_session_read(client)
                except asyncio.CancelledError:
                    raise
                except Evb034ProtocolError as exc:
                    _LOGGER.debug("Evb034 stream for valve %s ended: %s", self._address, exc)
                    break
                except TimeoutError:
                    if self._transport is not None:
                        self._transport.invalidate()
                    _LOGGER.warning("Persistent read timed out for valve %s", self._address)
                    break
                except Exception:  # pragma: no cover - unexpected protocol errors
                    _LOGGER.exception(
                        "Unexpected error while refreshing dashboard data for valve %s",
                        self._address,
                    )
                    break

                if not request_sent:
                    _LOGGER.debug(
                        "Stopping persistent polling for valve %s; unable to send Dashboard request",
                        self._address,
                    )
                    break

                if self._transport is None or self._transport.expired:
                    break
                if not response_received:
                    _LOGGER.debug(
                        "Valve %s did not provide a Dashboard response during persistent polling",
                        self._address,
                    )
                    break
        except asyncio.CancelledError:
            _LOGGER.debug(
                "Persistent polling task for valve %s was cancelled", self._address
            )
            raise
        finally:
            try:
                await self._async_disconnect_client(client)
            finally:
                self._persistent_task = None

                if (
                    self._persistent_connection_enabled
                    and not self._unloaded
                ):
                    self._set_connection_cooldown()
                    self.schedule_poll()

    async def _async_wait_persistent_interval(self, client, interval) -> bool:
        """Wake for live preference edits without interrupting the receiver."""
        self._interval_changed.clear()
        changed = asyncio.create_task(self._interval_changed.wait())
        wait = (
            self._evb034_session.wait_interval(interval)
            if client is self._evb034_client and self._evb034_session is not None
            else asyncio.sleep(interval)
        )
        timer = asyncio.create_task(wait)
        try:
            done, _ = await asyncio.wait({changed, timer}, return_when=asyncio.FIRST_COMPLETED)
            if timer in done:
                timer.result()
                return True
            return False
        finally:
            changed.cancel()
            timer.cancel()
            await asyncio.gather(changed, timer, return_exceptions=True)

    async def _async_session_read(self, client):
        """Join the same finite request when keepalive and refresh coincide."""
        task = self._session_read_task
        if task is None or task.done():
            self._session_read_start_revision = self._reading_revision
            task = asyncio.create_task(self._async_owned_session_read(client))
            self._session_read_task = task
        return await task

    async def _async_owned_session_read(self, client):
        due = self._reading_attempt_due()
        try:
            async with asyncio.timeout(PERSISTENT_EXCHANGE_TIMEOUT_SECONDS):
                result = await self._async_request_dashboard(client)
        except asyncio.CancelledError:
            raise
        except Exception:
            self._freshness.failed_attempt(due=due)
            raise
        if not all(result):
            self._freshness.failed_attempt(due=due)
        return result

    async def async_refresh(self) -> None:
        """Await a validated valve read, coalescing concurrent refresh callers.

        Join existing reads or a persistent session and wait for settings and
        connection cooldown as needed. A completed attempt without a validated
        reading raises HomeAssistantError; transport errors may also propagate.
        Canceling this caller leaves shared work running; unload cancels the
        owned refresh and performs cleanup.
        """
        task = self._refresh_task
        if task is None or task.done():
            task = asyncio.create_task(self._async_manual_refresh())
            self._refresh_task = task
        await asyncio.shield(task)

    async def _async_manual_refresh(self) -> None:
        revision = self._reading_revision
        while True:
            if self._setting_tasks:
                # Wait for ownership to settle, independently of command outcomes.
                # A refresh can reconcile a setting whose readback was lost.
                await asyncio.shield(asyncio.gather(*self._setting_tasks, return_exceptions=True))
                revision = self._reading_revision
                continue
            if not self.available:
                raise HomeAssistantError("Valve is unavailable for Bluetooth refresh")
            if self._authentication_failed:
                raise HomeAssistantError("Valve authentication is locked out; correct the passcode or clear lockout")
            self._raise_if_cleanup_pending()
            if self._reading_revision != revision:
                return
            poll = self._poll_task
            if poll is not None and not poll.done():
                revision = self._poll_start_revision
                await asyncio.shield(poll)
            elif self._persistent_task_active():
                client = self._transport.client if self._transport else None
                if client is None or self._persistent_stop_task is not None:
                    raise HomeAssistantError("Valve connection is stopping; refresh cannot run yet")
                if self._session_read_task is not None and not self._session_read_task.done():
                    revision = self._session_read_start_revision
                try:
                    sent, received = await self._async_session_read(client)
                except TimeoutError as exc:
                    raise HomeAssistantError("Persistent valve refresh timed out") from exc
                if not sent or not received:
                    raise HomeAssistantError("Persistent valve did not return fresh readings")
            else:
                if self._next_connection_time is not None:
                    remaining = (self._next_connection_time - dt_util.utcnow()).total_seconds()
                    if remaining > 0:
                        await asyncio.sleep(remaining)
                        # Cooldown does not reserve the connection. Recheck
                        # commands, guards and readers that changed while asleep.
                        continue
                await self.async_poll()
            break
        if self._reading_revision == revision:
            raise HomeAssistantError("Valve refresh did not produce a validated reading")

    async def async_unload(self) -> None:
        """Stop scheduling, cancel owned work, and await bounded cleanup.

        Raise HomeAssistantError for quarantined release or TimeoutError when
        the caller's cleanup budget expires. Cancellation preserves cleanup
        ownership; successful return uses backend evidence, not a physical
        proxy-slot measurement. An unloaded connection cannot be reused.
        """

        self._unloaded = True
        for setting in self._setting_tasks:
            setting.cancel()
        self._freshness.close()
        self._persistent_connection_enabled = False
        self._cancel_cooldown()
        if self._due_cancel is not None:
            self._due_cancel()
            self._due_cancel = None
        refresh = self._refresh_task
        if refresh is not None and not refresh.done():
            refresh.cancel()
        if self._transport is not None:
            self._transport.invalidate()
        poll = self._poll_task
        if poll is not None and not poll.done():
            poll.cancel()
        task = self._unload_task
        if task is None or task.done():
            task = asyncio.create_task(self._async_finish_unload())
            self._unload_task = task
        await _async_wait_for_cleanup(task)
        self._raise_if_cleanup_pending()

    async def _async_finish_unload(self) -> None:
        """Wait for connection cleanup, including an active one-shot poll."""

        if self._setting_tasks:
            await asyncio.gather(*self._setting_tasks, return_exceptions=True)
        refresh = self._refresh_task
        if refresh is not None:
            with contextlib.suppress(asyncio.CancelledError, HomeAssistantError):
                await refresh
        await self._async_stop_persistent_session()
        async with self._lock:
            owner = self._transport
            if owner is not None and owner.client is not None and not owner.pending:
                await self._async_disconnect_client(owner.client)
            self._transport_changed()

    async def async_poll(self, *, automatic: bool = False) -> None:
        """Attempt a read if available and no existing session/work owns the valve.

        ``automatic=True`` also enforces automatic-polling eligibility. This
        may return without a read because of cooldown, lockout, or ownership;
        use async_refresh when a caller needs a validated-reading result/error.
        """

        if not self.available or self._setting_tasks:
            return
        if automatic and not self._automatic_poll_due():
            return

        if self._persistent_task_active():
            _LOGGER.debug(
                "Skipping poll for %s; persistent session or cleanup is still active",
                self._address,
            )
            return

        if self._lock.locked():
            _LOGGER.debug(
                "Skipping poll for %s; another poll is already running", self._address
            )
            return

        async with self._lock:
            if not await self._async_prepare_connection():
                return
            self._poll_task = asyncio.current_task()
            self._poll_start_revision = self._reading_revision
            try:
                if automatic and not self._automatic_poll_due():
                    return
                await self._async_poll_locked()
            finally:
                self._poll_task = None

    async def _async_prepare_connection(self) -> bool:
        """Keep polling and settings behind the same transport ownership gate."""
        owner = self._transport
        if owner is not None and owner.retired:
            if not owner.pending and owner.client is not None:
                await self._async_disconnect_client(owner.client)
            self._transport_changed()
            if self._transport is not None:
                _LOGGER.debug("Skipping connection for %s; old Bluetooth work is quarantined", self._address)
                return False
        previous = self._hass.data.setdefault(DATA_BLUETOOTH_OWNERS, {}).get(self._address)
        if previous is not None and previous is not self:
            _LOGGER.warning(
                "Cannot connect to valve %s: another runtime still owns "
                "its Bluetooth connection; wait for confirmed cleanup", self._address,
            )
            return False
        return True

    async def _async_poll_locked(
        self, *, control: Callable[[BaseBleakClient], Awaitable[None]] | None = None,
    ) -> bool:
        """Perform a Bluetooth connection cycle for the valve."""

        now = dt_util.utcnow()
        self._freshness.activate()
        if self._authentication_failed:
            return False
        next_connection_time = self._next_connection_time
        if control is None and next_connection_time is not None and now < next_connection_time:
            remaining = max((next_connection_time - now).total_seconds(), 0)
            _LOGGER.debug(
                "Skipping poll for %s; retrying after %.1f seconds",
                self._address,
                remaining,
            )
            self._schedule_cooldown_retry(remaining)
            return False

        connection_attempted = False
        cleanup_client: BaseBleakClient | None = None
        owner: OwnedBluetoothOperations | None = None
        revision = self._reading_revision
        due = self._reading_attempt_due()
        refreshed = False

        try:
            advertisement = self._advertisement
            if advertisement is None:
                _LOGGER.debug(
                    "Skipping poll for %s; no advertisement data is available", self._address
                )
                return False

            ble_device = bluetooth.async_ble_device_from_address(
                self._hass, self._address, connectable=True
            )
            if ble_device is None:
                _LOGGER.debug(
                    "Bluetooth device %s is not currently connectable", self._address
                )
                return False

            _LOGGER.debug(
                "Connecting to valve %s to refresh diagnostic data", self._address
            )

            connection_attempted = True
            self._cancel_cooldown()
            self._reset_device_list_state()
            owner = OwnedBluetoothOperations(self._transport_changed)
            self._transport = owner
            self._hass.data[DATA_BLUETOOTH_OWNERS][self._address] = self

            try:
                client = await owner.run(
                    establish_connection(
                        BleakClientWithServiceCache,
                        ble_device,
                        self._address,
                    ), CONNECTION_TIMEOUT_SECONDS, connecting=True,
                )
            except asyncio.TimeoutError:
                _LOGGER.warning(
                    "Timed out while attempting to connect to valve %s", self._address
                )
                return False
            except BLEAK_RETRY_EXCEPTIONS as exc:
                _LOGGER.debug(
                    "Unable to establish Bluetooth connection to valve %s: %s",
                    self._address,
                    exc,
                )
                return False
            except Exception:  # pragma: no cover - unexpected errors are logged
                _LOGGER.exception(
                    "Unexpected error connecting to valve %s", self._address
                )
                return False

            cleanup_client = client

            try:
                if self._connection_state_callback is not None:
                    self._connection_state_callback(self._address, True)
                async with asyncio.timeout(POLL_EXCHANGE_TIMEOUT_SECONDS):
                    refreshed = await self._async_fetch_device_information(client)
                    if control is not None:
                        if not refreshed:
                            raise HomeAssistantError("Valve did not provide authenticated readings before configuration")
                        await control(client)
            except TimeoutError:
                owner.invalidate()
                if control is not None:
                    raise HomeAssistantError("Valve control timed out; its outcome is unconfirmed") from None
                _LOGGER.warning("Reading exchange timed out for valve %s", self._address)
            except Exception as exc:
                if control is not None:
                    raise HomeAssistantError(str(exc)) from exc
                _LOGGER.exception(
                    "Error while retrieving extended data from valve %s", self._address
                )
            else:
                if refreshed and not owner.expired and self._try_begin_persistent_session(client):
                    cleanup_client = None
            finally:
                if cleanup_client is not None:
                    await self._async_disconnect_client(cleanup_client)
        finally:
            if connection_attempted:
                self._set_connection_cooldown()
                failed = self._reading_revision == revision
                self._last_attempt_failed = failed and (due or self._recovery_requested)
                if failed and not self._unloaded:
                    self._freshness.failed_attempt(due=due)
                if owner is not None and owner.client is None:
                    owner.retired = True
                    owner.notifications_enabled = False
                self._transport_changed()
                self._schedule_next_poll()
        return refreshed

    async def _async_fetch_device_information(
        self, client: BaseBleakClient
    ) -> bool:
        """Return whether a fresh dashboard was retrieved from the valve."""

        advertisement = self._advertisement
        if advertisement is None:
            return False

        model = advertisement.model
        manufacturer_data_complete = advertisement.manufacturer_data_complete

        if model == "Evb034":
            return await self._async_fetch_evb034(client)

        if model not in (None, "Evb019"):
            _LOGGER.debug(
                "Connected to valve %s (%s); requests are only defined for Evb019 valves",
                self._address,
                model or "unknown model",
            )
            return False

        if model is None and not manufacturer_data_complete:
            _LOGGER.debug(
                "Valve %s advertisement was incomplete; attempting DeviceList probe",
                self._address,
            )

        request_sent, response_received = await self._async_request_device_list(client)
        if model is None and not manufacturer_data_complete and not response_received:
            return await self._async_fetch_evb034(client)
        if not request_sent:
            _LOGGER.debug(
                "Unable to send DeviceList request to valve %s; will retry on next poll",
                self._address,
            )
            return False

        if response_received:
            _LOGGER.debug(
                "Retrieved DeviceList response from valve %s during diagnostic poll",
                self._address,
            )
        else:
            _LOGGER.debug(
                "Valve %s did not provide a DeviceList response during this poll",
                self._address,
            )

        if not response_received or not self._has_dashboard_access():
            passcode = self.get_configured_passcode()
            if passcode is not None:
                passcode = passcode.strip()
            self._reset_authentication_failure_if_needed(passcode)

            if passcode is None:
                _LOGGER.debug(
                    "Skipping Dashboard request to valve %s; authentication is required and no passcode is configured",
                    self._address,
                )
                return False

            if self._authentication_failed and (
                passcode == self._authentication_failed_passcode
            ):
                _LOGGER.debug(
                    "Skipping Dashboard request to valve %s; authentication was previously attempted and failed",
                    self._address,
                )
                return False

            if self._parse_passcode(passcode) is None:
                _LOGGER.debug(
                    "Skipping Dashboard request to valve %s; configured passcode is not numeric",
                    self._address,
                )
                return False

            if self._device_list_password_state == ValvePasswordDecodeState.AUTH_NEEDED:
                _LOGGER.debug(
                    "Skipping Dashboard request to valve %s; valve still reports that authentication is required",
                    self._address,
                )
                return False

            _LOGGER.debug(
                "Skipping Dashboard request to valve %s; authentication has not been confirmed",
                self._address,
            )
            return False

        dashboard_request_sent, dashboard_response_received = (
            await self._async_request_dashboard(client)
        )
        if not dashboard_request_sent:
            _LOGGER.debug(
                "Unable to send Dashboard request to valve %s; will retry on next poll",
                self._address,
            )
            return False

        if dashboard_response_received:
            _LOGGER.debug(
                "Retrieved Dashboard response from valve %s during diagnostic poll",
                self._address,
            )
        else:
            _LOGGER.debug(
                "Valve %s did not provide a Dashboard response during this poll",
                self._address,
            )
        return dashboard_response_received

    async def _async_fetch_evb034(self, client: BaseBleakClient) -> bool:
        """Identify/authenticate Evb034, then consume its notification readings."""
        self._evb034_packet = None
        self._evb034_eligible.clear()
        self._evb034_received_readings.clear()
        self._evb034_received_times.clear()
        self._evb034_position_changed_at = float("-inf")
        self._evb034_soak_started_at = float("-inf")
        self._evb034_soak_ended_at = float("-inf")
        self._evb034_last_update_time = None
        self._evb034_published_time = None
        self._evb034_reading_ready = False
        resolved = await self._async_resolve_request_characteristic(client)
        if resolved is None:
            return False
        uuid, properties = resolved
        size = min(512, max(20, getattr(client, "mtu_size", 23) - 3))

        async def write(payload: bytes) -> None:
            await self._async_client_operation(
                client, client.write_gatt_char(
                    uuid, payload, response="write_without_response" not in properties
                ), "Evb034 write",
            )

        session = Evb034Session(
            write, size,
            on_packet=lambda packet: self._observe_evb034_readings(client, packet),
            on_failure=lambda error: self._invalidate_evb034_session(client, str(error)),
        )
        self._evb034_session = session
        self._evb034_client = client
        subscriptions = await self._async_subscribe_to_notifications(
            client, session.notification
        )
        self._evb034_subscriptions = subscriptions
        try:
            if not subscriptions:
                return False
            identification = await session.identify()
            self._evb034_packet = identification
            self._publish_evb034_metadata()
            passcode = self.get_configured_passcode()
            self._reset_authentication_failure_if_needed(passcode)
            if self._authentication_failed:
                return False
            state = identification.get("as")
            async with asyncio.timeout(9):
                while state is None:
                    identification.update(await session.next_packet())
                    state = identification.get("as")
            if type(state) is not int or state not in (1, 2):
                return False
            if state == 1:
                value = self._parse_passcode(passcode)
                if value is None:
                    return False
                # Initial authentication is a direct write, not a queued framed
                # command (CsBleViewModel.write while authenticated == false).
                # onPacketUpdated allows two PIN attempts with packet counters.
                for attempt in range(2):
                    counter = identification.get("dlc")
                    if type(counter) is not int or not 0 <= counter <= 0x7FFFFFFF:
                        return False
                    reply = await session.authenticate(self._create_evb034_password_buffer(
                        session.write_size, counter, value
                    ))
                    state = reply.get("as")
                    if type(state) is not int or state not in (1, 2):
                        return False
                    if state == 2:
                        # Pre-authentication readings cannot become a successful
                        # read merely because a later access response arrived.
                        for key in READING_KEYS:
                            identification.pop(key, None)
                            identification.confirmed_at.pop(key, None)
                        identification.update(reply)
                        self._evb034_packet = identification
                        break
                    identification.update({key: val for key, val in reply.items() if val is not None})
                    if attempt == 1:
                        self._record_authentication_failure(passcode)
                        return False
            # Identity can arrive in split updates or the authentication reply.
            # processPacketEvb034 uses that current identity for battery gating.
            self._publish_evb034_metadata()
            self._set_authentication_failed(False)
            self._device_list_authentication_state = ValveAuthenticationState.AUTHENTICATED
            session.mark_authenticated()
            if (
                self._entity_capabilities.is_clack_valve is not True
                and integer(identification, "gbre") != 1
            ):
                await session.send_command(b'{"gbre":1}')
            self._evb034_reading_ready = True
            return await self._async_refresh_evb034_dashboard(client, initial=True)
        except (TimeoutError, Evb034ProtocolError) as exc:
            _LOGGER.debug("Evb034 exchange for valve %s failed: %s", self._address, exc)
            return False

    def _create_evb034_password_buffer(self, size: int, counter: int, passcode: int) -> bytes:
        """Match CsDataBufferEvb034$Companion.getPasswordBuffer byte placement."""
        buffer = bytearray(_CRC_RANDOM.randbytes(min(20, size)))
        polynomial = _CRC_RANDOM.choice(_CRC_ALLOWED_POLYNOMIALS)
        seed = buffer[0]
        nonce = buffer[4] ^ seed
        crc = _ChandlerCrc8()
        crc.set_options(polynomial, seed)
        previous = (counter ^ crc.compute(nonce)) & 0xFF
        buffer[1], buffer[3], buffer[5] = polynomial, seed, nonce
        ones, tens, hundreds, thousands = self._get_password_digits(passcode)
        for index, digit in zip((7, 9, 11, 13), (thousands, ones, hundreds, tens)):
            previous = digit ^ crc.compute(previous)
            buffer[index] = previous
        return bytes(buffer)

    async def _async_refresh_evb034_dashboard(
        self, client: BaseBleakClient, *, initial: bool = False
    ) -> bool:
        """Receive fresh readings without inventing an Evb019 Dashboard request."""
        session = self._evb034_session
        if session is None or client is not self._evb034_client:
            return False
        revision = self._reading_revision if initial else self._session_read_start_revision
        async with asyncio.timeout(9):
            if initial and self._evb034_eligible:
                return True
            if self._reading_revision > revision:
                return True
            if initial and READING_KEYS.intersection(self._evb034_packet):
                if self._handle_evb034_update(self._evb034_packet) or self._evb034_eligible:
                    return True
            while True:
                if self._handle_evb034_update(await session.next_packet()) or self._reading_revision > revision:
                    return True

    def _handle_evb034_update(self, packet: dict) -> bool:
        """Apply an authenticated update; return whether a new receipt was published.

        Unchanged values still count when newly confirmed. Metadata alone or
        a repeated receipt timestamp does not count as a reading publication.
        """
        if "as" in packet and (type(packet["as"]) is not int or packet["as"] != 2):
            self._device_list_authentication_state = ValveAuthenticationState.UNKNOWN
            raise Evb034ProtocolError("Session lost authentication")
        if not self._evb034_reading_ready:
            return False
        self._observe_evb034_readings(self._evb034_client, packet)
        updated = {**self._evb034_packet, **{key: value for key, value in packet.items()
                                           if value is not None and key not in READING_KEYS}}
        # Only explicit valid values received in this session can establish a
        # baseline. An invalid cycle field can clear the corresponding value.
        updated.update(self._evb034_received_readings)
        firmware = integer(updated, "dlf")
        if firmware is None or not 600 <= firmware <= 9999:
            raise Evb034ProtocolError("Invalid updated firmware identity")
        clack = integer(updated, "dlic")
        is_clack = (
            clack == 1 if clack in (0, 1)
            else self._entity_capabilities.is_clack_valve is True
        )
        self._evb034_packet = updated
        self._publish_evb034_metadata()
        received_at = self._evb034_last_update_time
        if received_at is None or received_at == self._evb034_published_time:
            return False
        data = self._decode_evb034_dashboard(updated, firmware, clack=is_clack)
        present = {key for key, field in READING_FIELDS.items() if getattr(data, field) is not None}
        if not present and not self._evb034_eligible:
            return False
        self._evb034_eligible.update(present)
        self._dashboard_data = data
        self._evb034_published_time = received_at
        if present:
            self._record_confirmation(received_at)
        confirmations = {
            key: received_at for key in self._evb034_eligible if key != CYCLE_READING
        }
        self._freshness.confirm(confirmations)
        self._confirm_evb034_cycle(data.cycle)
        self._notify_dashboard_listeners(data)
        return bool(present)

    def _observe_evb034_readings(self, client, packet) -> None:
        """Keep the selected session-health policy independent of publication."""
        owner = self._transport
        if (
            client is None or client is not self._evb034_client or owner is None
            or owner.client is not client or owner.expired or owner.retired
            or self._device_list_authentication_state != ValveAuthenticationState.AUTHENTICATED
        ):
            return
        identity = {**(self._evb034_packet or {}), **{key: value for key, value in packet.items() if value is not None}}
        firmware = integer(identity, "dlf")
        if firmware is None or not 600 <= firmware <= 9999:
            raise Evb034ProtocolError("Invalid updated firmware identity")
        clack = integer(identity, "dlic")
        is_clack = clack == 1 if clack in (0, 1) else self._entity_capabilities.is_clack_valve is True
        times = getattr(packet, "confirmed_at", {})
        advanced = []
        cycle_received = False
        changes: dict[str, float] = {}
        valid = valid_reading_keys(packet, firmware, clack=is_clack)
        previous_motion_at = self._evb034_received_times.get("grs", float("-inf"))
        for key in valid | (CYCLE_FIELDS.keys() & packet.keys()):
            received = times.get(key)
            if received is None or received <= self._evb034_received_times.get(key, float("-inf")):
                continue
            value = packet[key] if key in valid else None
            if key in CYCLE_FIELDS:
                cycle_received = True
                previous_value = self._evb034_received_readings.get(key)
                if previous_value != value:
                    # The first unit for a step can complete a countdown
                    # whose value arrived separately.
                    if key != "drtt" or previous_value is not None:
                        changes[key] = received
                    if key == "dps":
                        if value == 1:
                            self._evb034_soak_started_at = received
                        elif previous_value == 1:
                            self._evb034_soak_ended_at = received
            self._evb034_received_readings[key] = value
            self._evb034_received_times[key] = received
            if value is not None:
                advanced.append(received)
        self._discard_previous_cycle_fields(changes, previous_motion_at)
        if advanced:
            received = max(advanced)
            self._evb034_last_update_time = max(received, self._evb034_last_update_time or received)
        if not self._evb034_reading_ready or not (advanced or cycle_received):
            return
        if advanced:
            # Valid data establishes session liveness for ordinary readings.
            self._freshness.renew_session(self._evb034_eligible - {CYCLE_READING}, received)
        baseline = {**identity, **self._evb034_received_readings}
        data = self._decode_evb034_dashboard(baseline, firmware, clack=is_clack)
        eligible = {
            key for key, field in READING_FIELDS.items()
            if key != CYCLE_READING and getattr(data, field) is not None
        }
        if advanced and (
            eligible - self._evb034_eligible
            or any(not self._freshness.current(key)
                   for key in self._evb034_eligible - {CYCLE_READING})
            or (cycle_received and not self._evb034_eligible)
        ):
            # First availability and recovery publish the latest snapshot
            # immediately. The recursive observer sees no new receipt.
            self._handle_evb034_update(packet)
        elif cycle_received and self._dashboard_data is not None:
            # Publish cycle changes, including invalidations, independently of
            # the configured publication cadence for the other readings.
            was_current = self.reading_is_current(CYCLE_READING)
            cycle_changed = data.cycle != self._dashboard_data.cycle
            if cycle_changed:
                self._dashboard_data = replace(self._dashboard_data, cycle=data.cycle)
            self._confirm_evb034_cycle(data.cycle)
            if cycle_changed or was_current != self.reading_is_current(CYCLE_READING):
                self._notify_dashboard_listeners(self._dashboard_data)

    def _decode_evb034_dashboard(
        self, packet: dict, firmware: int, *, clack: bool
    ) -> ValveDashboardData:
        motion = cycle_value(packet, "grs")
        if evb034_moving(motion) is False:
            motion_at = self._evb034_received_times.get("grs", float("-inf"))
            earliest_arrival = self._evb034_position_changed_at
            soak_agrees = True
            if supports_soak(self._entity_capabilities):
                # Accept matching reports in either order. A stationary report
                # from before the opposite phase began belongs to an older step.
                in_soak_position = motion == EVB034_WAITING_IN_BRINE_SOAK
                soak_agrees = in_soak_position == (cycle_value(packet, "dps") == 1)
                opposite_phase_started_at = (
                    self._evb034_soak_ended_at if in_soak_position else self._evb034_soak_started_at
                )
                earliest_arrival = max(earliest_arrival, opposite_phase_started_at)
            if not soak_agrees or motion_at < earliest_arrival:
                packet = {**packet, "grs": None}
        return decode_dashboard(packet, firmware, clack=clack, capabilities=self._entity_capabilities)

    def _confirm_evb034_cycle(self, cycle: ValveCycleStatus | None) -> None:
        if cycle is None:
            self._evb034_eligible.discard(CYCLE_READING)
            return
        self._evb034_eligible.add(CYCLE_READING)
        received = max(
            self._evb034_received_times[key] for key in CYCLE_FIELDS
            if self._evb034_received_readings.get(key) is not None
        )
        self._freshness.confirm({CYCLE_READING: received})

    def _discard_previous_cycle_fields(
        self, changes: dict[str, float], previous_motion_at: float
    ) -> None:
        if "drcp" in changes and self._evb034_received_readings.get("drcp") is not None:
            position_at = changes["drcp"]
            self._evb034_position_changed_at = position_at
            # Runtime units belong to the reported position. Fall back to
            # the new position's options until its own unit arrives.
            if self._evb034_received_times.get("drtt", position_at) < position_at:
                self._evb034_received_readings["drtt"] = None
        # A new phase without a position/time value cannot reuse a previous
        # phase's position or countdown as the new destination or dwell time.
        if "gra" in changes or (
            "grs" in changes and self._evb034_received_readings.get("grs") in EVB034_MOVING
        ):
            cutoff = max(changes.get("gra", 0), changes.get("grs", 0))
            # A position that changed after the prior movement report may
            # already be the new destination, even when its report came first.
            if (
                self._evb034_received_times.get("drcp", cutoff) < cutoff
                and self._evb034_position_changed_at <= previous_motion_at
            ):
                self._evb034_received_readings["drcp"] = None
        phase_cutoff = max(changes.get(key, 0) for key in ("gra", "grs", "drcp", "dps"))
        for key, cutoff in (
            ("drtr", max(phase_cutoff, changes.get("drtt", 0))),
            ("drst", phase_cutoff),
        ):
            if self._evb034_received_times.get(key, cutoff) < cutoff:
                self._evb034_received_readings[key] = None

    def _invalidate_evb034_session(self, client, reason: str) -> None:
        if client is not self._evb034_client:
            return
        eligible = set(self._evb034_eligible)
        self._evb034_reading_ready = False
        self._evb034_eligible.clear()
        self._freshness.invalidate(eligible, reason)
        self._notify_freshness()

    def _publish_evb034_metadata(self) -> None:
        """Use validated packet identity without changing the valve's HA identity."""
        packet, advertisement = self._evb034_packet, self._advertisement
        if packet is None or advertisement is None:
            return
        firmware = integer(packet, "dlf")
        if firmware is None or firmware < 600:
            return
        updates = {"model": "Evb034", "firmware_version": firmware,
                   "firmware_major": firmware // 100, "firmware_minor": firmware % 100}
        previous = self._entity_capabilities
        valve_type = integer(packet, "dlvt")
        if valve_type is None:
            valve_type = previous.valve_type_full
        twin = integer(packet, "dli")
        clack = integer(packet, "dlic")
        is_clack = previous.is_clack_valve
        if clack in (0, 1):
            is_clack = bool(clack)
            updates["is_clack_valve"] = is_clack
        if valve_type is None and is_clack is not None and advertisement.model == "Evb034":
            valve_type = advertisement.valve_type_full
        if valve_type is not None:
            updates["valve_type_full"] = valve_type
            if is_clack is not None:
                updates["valve_type"] = _map_valve_type(valve_type, is_clack)
        if twin in (0, 1):
            updates["is_twin_valve"] = bool(twin)
        series = integer(packet, "dlvs")
        if series is not None:
            updates["valve_series_version"] = series
        clack_firmware = packet.get("dlcf")
        if isinstance(clack_firmware, list) and all(
            type(value) is int and -0x80000000 <= value <= 0x7FFFFFFF
            for value in clack_firmware
        ):
            updates["clack_firmware_version"] = bytes(
                value & 255 for value in clack_firmware
            ).decode("utf-8", errors="replace")
        status = integer(packet, "gvs")
        if status is not None and status <= 255:
            updates.update(valve_status=status, salt_sensor_status=int(bool(status & 0x80)),
                           water_status=int(bool(status & 0x40)), bypass_status=int(bool(status & 0x20)))
        self._advertisement = replace(advertisement, **updates)
        self._update_entity_capabilities(
            firmware_version=firmware,
            valve_type=updates.get("valve_type"), is_twin_valve=updates.get("is_twin_valve"),
            is_clack_valve=updates.get("is_clack_valve"),
            valve_type_full=valve_type,
        )
        serial_a, serial_b = packet.get("dlsa"), packet.get("dlsb")
        if all(type(value) is int and 0 <= value <= 0x7FFFFFFFFFFFFFFF
               for value in (serial_a, serial_b)) and (serial_a or serial_b):
            serial = f"{serial_a:X}{serial_b:X}"
            if serial != self._serial_number:
                self._serial_number = serial
                async_update_device_serial_number(
                    self._hass, self._config_entry_id, self._address, serial
                )
        if self._metadata_callback is not None:
            self._metadata_callback(self._advertisement)

    @staticmethod
    def _create_request_payload(request: ValveRequestCommand | int) -> bytes:
        """Return the 20-byte EVB019 payload for the provided request value."""

        value = int(request)
        if not 0 <= value <= 255:
            raise ValueError(f"Invalid request value {value}; must be 0-255")
        return bytes([value] * _EVB019_REQUEST_PACKET_LENGTH)

    async def _async_resolve_request_characteristic(
        self, client: BaseBleakClient, characteristic_uuid: str | None = None
    ) -> tuple[str, set[str]] | None:
        """Return the writable GATT characteristic used for EVB019 requests."""

        if characteristic_uuid is None and self._request_characteristic is not None:
            return self._request_characteristic

        try:
            services = await self._async_get_services(client)
        except Exception as exc:  # pragma: no cover - bleak raises platform errors
            _LOGGER.debug(
                "Unable to resolve GATT services for valve %s: %s",
                self._address,
                exc,
            )
            return None

        if not services:
            _LOGGER.debug(
                "Valve %s did not provide any GATT services during discovery",
                self._address,
            )
            return None

        if characteristic_uuid is not None:
            candidate = self._locate_characteristic(
                services,
                characteristic_uuid=characteristic_uuid,
            )
            if candidate is None:
                _LOGGER.debug(
                    "Valve %s does not expose writable characteristic %s",
                    self._address,
                    characteristic_uuid,
                )
                return None

            uuid, properties, characteristic = candidate
            if not properties.intersection({"write", "write_without_response"}):
                _LOGGER.debug(
                    "Characteristic %s on valve %s does not support writes",
                    characteristic_uuid,
                    self._address,
                )
                return None

            if self._characteristic_cannot_write_without_response(
                characteristic, properties
            ):
                _LOGGER.debug(
                    "Characteristic %s on valve %s cannot accept EVB019 request payloads",
                    characteristic_uuid,
                    self._address,
                )
                return None

            return (uuid, properties)

        attempted: set[str] = set()
        for profile in _EVB019_GATT_PROFILES:
            candidate = self._locate_characteristic(
                services,
                characteristic_uuid=profile.write_char_uuid,
                service_uuid=profile.service_uuid,
                required_properties={"write", "write_without_response"},
            )
            if candidate is None:
                continue

            uuid, properties, characteristic = candidate
            attempted.add(uuid.lower())
            if self._characteristic_cannot_write_without_response(
                characteristic, properties
            ):
                continue

            resolved = (uuid, properties)
            self._request_characteristic = resolved
            return resolved

        for _, characteristic in self._iter_gatt_characteristics(services):
            uuid = getattr(characteristic, "uuid", None)
            if not isinstance(uuid, str):
                continue

            if uuid.lower() in attempted:
                continue

            properties = set(getattr(characteristic, "properties", ()) or ())
            if not properties.intersection({"write", "write_without_response"}):
                continue

            if self._characteristic_cannot_write_without_response(
                characteristic, properties
            ):
                continue

            resolved = (uuid, properties)
            self._request_characteristic = resolved
            return resolved

        if characteristic_uuid is None:
            _LOGGER.debug(
                "Valve %s does not expose a writable characteristic suitable for EVB019 requests",
                self._address,
            )
        else:
            _LOGGER.debug(
                "Valve %s does not expose writable characteristic %s",
                self._address,
                characteristic_uuid,
            )
        return None

    async def _async_send_payload(
        self,
        client: BaseBleakClient,
        payload: bytes,
        *,
        command_name: str,
        characteristic_uuid: str | None = None,
        response: bool | None = None,
    ) -> bool:
        """Send a raw EVB019 payload to the connected valve."""

        resolved = await self._async_resolve_request_characteristic(
            client, characteristic_uuid
        )
        if resolved is None:
            _LOGGER.debug(
                "Cannot send %s to valve %s; request characteristic not found",
                command_name,
                self._address,
            )
            return False

        char_uuid, properties = resolved

        if response is None:
            write_with_response = "write" in properties
        elif response and "write" not in properties:
            write_with_response = False
        else:
            write_with_response = response

        try:
            await self._async_client_operation(
                client, client.write_gatt_char(
                    char_uuid, payload, response=write_with_response
                ), command_name,
            )
        except TimeoutError:
            return False
        except BLEAK_RETRY_EXCEPTIONS as exc:
            _LOGGER.debug(
                "Failed to send %s to valve %s via %s: %s",
                command_name,
                self._address,
                char_uuid,
                exc,
            )
            return False
        except Exception:  # pragma: no cover - unexpected Bluetooth errors are logged
            _LOGGER.exception(
                "Unexpected error while sending %s to valve %s",
                command_name,
                self._address,
            )
            return False

        return True

    async def _async_send_request(
        self,
        client: BaseBleakClient,
        request: ValveRequestCommand | int,
        *,
        characteristic_uuid: str | None = None,
        response: bool | None = None,
    ) -> bool:
        """Send an EVB019 request packet to the connected valve."""

        command_value = int(request)
        payload = self._create_request_payload(command_value)

        try:
            command_name = (
                ValveRequestCommand(command_value).name.title().replace("_", "")
            )
        except ValueError:
            command_name = f"value {command_value}"

        return await self._async_send_payload(
            client,
            payload,
            command_name=f"{command_name} request",
            characteristic_uuid=characteristic_uuid,
            response=response,
        )

    async def _async_send_reset_buffer_packet(self, client: BaseBleakClient) -> bool:
        """Send the EVB019 reset buffer packet before disconnecting.

        Returns True if the reset packet was successfully sent.
        """

        advertisement = self._advertisement
        if advertisement is None or advertisement.model != "Evb019":
            return False

        sent = await self._async_send_request(
            client,
            ValveRequestCommand.RESET,
        )
        if sent:
            _LOGGER.debug(
                "Sent reset buffer request to valve %s prior to disconnect",
                self._address,
            )
        else:
            _LOGGER.debug(
                "Unable to send reset buffer request to valve %s prior to disconnect",
                self._address,
            )

        return sent

    async def _async_disconnect_client(self, client: BaseBleakClient) -> None:
        """Drain bounded reset and disconnect attempts before releasing the client."""

        owner = self._transport
        if owner is None or owner.client is not client:
            return
        if (
            client is self._evb034_client and not owner.expired and not self._unloaded
            and not self._persistent_connection_enabled and self._evb034_reading_ready
        ):
            # Preserve a validated update buffered before a user stops the
            # healthy session; its receipt time remains the confirmation time.
            self._handle_evb034_update({})
        if client is self._evb034_client and (
            owner.expired or not client.is_connected or self._persistent_connection_enabled
        ):
            self._invalidate_evb034_session(client, "session ended without a trusted baseline")
        owner.retired = True
        owner.notifications_enabled = False

        async def _cleanup() -> None:
            try:
                try:
                    async with asyncio.timeout(_RESET_BUFFER_TIMEOUT_SECONDS):
                        read = self._session_read_task
                        if read is not None and not read.done():
                            read.cancel()
                            with contextlib.suppress(asyncio.CancelledError):
                                await read
                        if self._evb034_client is client:
                            session = self._evb034_session
                            if session is not None:
                                await session.close()
                            await self._async_unsubscribe_notifications(
                                client, self._evb034_subscriptions
                            )
                        elif not owner.expired and await self._async_send_reset_buffer_packet(client):
                            await asyncio.sleep(0.1)
                except TimeoutError:
                    _LOGGER.warning(
                        "Timed out resetting valve %s before disconnect", self._address
                    )
                except Exception:
                    _LOGGER.debug(
                        "Error resetting valve %s before disconnect",
                        self._address,
                        exc_info=True,
                    )
            finally:
                if self._evb034_client is client:
                    self._evb034_session = None
                    self._evb034_client = None
                    self._evb034_subscriptions = []
                    self._reset_device_list_state()
                # RESET is best effort and must not use the disconnect budget.
                try:
                    await self._async_client_operation(
                        client, client.disconnect(), "disconnect",
                        timeout=_DISCONNECT_TIMEOUT_SECONDS, cleanup=True,
                    )
                except TimeoutError:
                    _LOGGER.warning(
                        "Timed out disconnecting from valve %s; the Bluetooth "
                        "connection may still be open",
                        self._address,
                    )
                except Exception:
                    _LOGGER.warning(
                        "Error disconnecting from valve %s; the Bluetooth "
                        "connection may still be open",
                        self._address,
                        exc_info=True,
                    )

        task = owner.cleanup_task
        if task is None or (task.done() and not owner.pending and client.is_connected):
            task = asyncio.create_task(_cleanup())
            owner.cleanup_task = task
            task.add_done_callback(lambda _: self._transport_changed())
        try:
            await _async_wait_for_cleanup(task)
        finally:
            # Session availability must end even if cleanup failed or its
            # caller was cancelled. A silent valve may have a deferred loss.
            if self._connection_state_callback is not None:
                self._connection_state_callback(self._address, False)
            self._transport_changed()

    async def _async_request_device_list(
        self, client: BaseBleakClient
    ) -> tuple[bool, bool]:
        """Send a DeviceList request and wait for a matching response packet."""

        # Firmware learned from a response belongs to this poll/session. Keep
        # it across authentication replies, but never borrow it on reconnect.
        self._device_list_firmware_version = None
        self._device_list_is_twin_valve = None
        self._device_list_valve_type = None
        self._previous_protocol.begin_poll()
        self._reset_device_list_state()
        loop = asyncio.get_running_loop()
        response_future: asyncio.Future[bytes] | None = loop.create_future()

        def _notification_handler(_: int | str, data: bytearray) -> None:
            nonlocal response_future

            future = response_future
            if future is None or future.done():
                return

            packet = bytes(data)
            if self._is_device_list_packet(packet):
                future.set_result(packet)

        subscriptions = await self._async_subscribe_to_notifications(
            client, _notification_handler
        )

        try:
            request_sent = await self._async_send_request(
                client, ValveRequestCommand.DEVICE_LIST
            )
            if not request_sent:
                if response_future is not None and not response_future.done():
                    response_future.cancel()
                return False, False

            if not subscriptions:
                if response_future is not None and not response_future.done():
                    response_future.cancel()
                _LOGGER.debug(
                    "Valve %s does not expose a notifying characteristic for DeviceList responses",
                    self._address,
                )
                return True, False

            try:
                async with asyncio.timeout(
                    _DEVICE_LIST_RESPONSE_TIMEOUT_SECONDS
                ):
                    assert response_future is not None
                    packet = await response_future
            except asyncio.TimeoutError:
                if response_future is not None and not response_future.done():
                    response_future.cancel()
                _LOGGER.debug(
                    "Timed out waiting for DeviceList response from valve %s",
                    self._address,
                )
                return True, False
            except asyncio.CancelledError:
                raise
            except Exception:
                if response_future is not None and not response_future.done():
                    response_future.cancel()
                _LOGGER.exception(
                    "Unexpected error while waiting for DeviceList response from valve %s",
                    self._address,
                )
                return True, False

            response_future = None
            self._handle_device_list_packet(packet)
            response_received = True

            passcode = self.get_configured_passcode()
            if passcode is not None:
                passcode = passcode.strip()

            self._reset_authentication_failure_if_needed(passcode)

            passcode_value = self._parse_passcode(passcode)
            if passcode is not None and passcode_value is None:
                _LOGGER.debug(
                    "Skipping authentication for valve %s; configured passcode is not numeric",
                    self._address,
                )

            if self._should_attempt_authentication(passcode, passcode_value):
                connection_counter = self._device_list_connection_counter
                if connection_counter is None:
                    _LOGGER.debug(
                        "Skipping authentication for valve %s; DeviceList response did not include a connection counter",
                        self._address,
                    )
                else:
                    authenticated = False
                    sent_attempts = 0
                    for attempt in range(1, _MAX_AUTHENTICATION_ATTEMPTS + 1):
                        response_future = loop.create_future()
                        sent, authenticated = await self._async_authenticate(
                            client,
                            connection_counter,
                            passcode_value,
                            response_future,
                        )
                        response_future = None
                        if not sent:
                            break
                        sent_attempts = attempt
                        if authenticated:
                            break
                        if (
                            self._device_list_authentication_state
                            != ValveAuthenticationState.NOT_AUTHENTICATED
                        ):
                            # A missing or unrecognized reply is not a rejected PIN.
                            break
                        if attempt < _MAX_AUTHENTICATION_ATTEMPTS:
                            _LOGGER.debug(
                                "Valve %s authentication attempt %d/%d failed; retrying",
                                self._address,
                                attempt,
                                _MAX_AUTHENTICATION_ATTEMPTS,
                            )
                            next_counter = self._device_list_connection_counter
                            if next_counter is not None:
                                connection_counter = next_counter

                    if (
                        not authenticated
                        and sent_attempts >= _MAX_AUTHENTICATION_ATTEMPTS
                        and self._device_list_authentication_state
                        == ValveAuthenticationState.NOT_AUTHENTICATED
                    ):
                        self._record_authentication_failure(passcode)

            self._log_device_list_compatibility()
            return True, response_received
        finally:
            if response_future is not None and not response_future.done():
                response_future.cancel()
            await self._async_unsubscribe_notifications(client, subscriptions)

    def _set_authentication_failed(
        self, failed: bool, passcode: str | None = None
    ) -> None:
        """Update the stored authentication failure state."""

        if failed:
            changed = not self._authentication_failed or (
                self._authentication_failed_passcode != passcode
            )
            self._authentication_failed = True
            self._authentication_failed_passcode = passcode
        else:
            changed = self._authentication_failed or (
                self._authentication_failed_passcode is not None
            )
            self._authentication_failed = False
            self._authentication_failed_passcode = None

        if changed:
            self._notify_authentication_listeners()

    def _reset_authentication_failure_if_needed(self, passcode: str | None) -> None:
        """Clear stored failures if the configured passcode has changed."""

        if not self._authentication_failed:
            return

        if passcode is None:
            return

        if self._authentication_failed_passcode is None:
            return

        if passcode == self._authentication_failed_passcode:
            return

        _LOGGER.debug(
            "Configured passcode for valve %s changed; resetting authentication failure state",
            self._address,
        )
        self._set_authentication_failed(False)

    def _record_authentication_failure(self, passcode: str | None) -> None:
        """Record that authentication failed for the provided passcode."""

        self._set_authentication_failed(True, passcode)
        _LOGGER.debug(
            "Authentication attempt for valve %s failed; future attempts will be skipped until Home Assistant restarts or the passcode changes",
            self._address,
        )

    def _should_attempt_authentication(
        self, passcode: str | None, passcode_value: int | None
    ) -> bool:
        """Return ``True`` if authentication should be attempted."""

        if (
            self._authentication_protocol is not ValveAuthenticationProtocol.COUNTER
            or self._device_list_authentication_state
            != ValveAuthenticationState.NOT_AUTHENTICATED
        ):
            return False

        if passcode is None:
            _LOGGER.debug(
                "Skipping authentication for valve %s; authentication is required and no passcode is configured",
                self._address,
            )
            return False

        if self._device_list_authentication_state == ValveAuthenticationState.AUTHENTICATED:
            return False

        if passcode_value is None:
            return False

        if self._authentication_failed and (
            passcode == self._authentication_failed_passcode
        ):
            _LOGGER.debug(
                "Skipping authentication for valve %s; previous attempt failed for the configured passcode",
                self._address,
            )
            return False

        return True

    async def _async_authenticate(
        self,
        client: BaseBleakClient,
        connection_counter: int,
        passcode_value: int,
        response_future: asyncio.Future[bytes],
    ) -> tuple[bool, bool]:
        """Send the authentication payload and wait for a DeviceList response."""

        self._previous_protocol.before_authentication(connection_counter)
        self._reset_device_list_state()
        payload = self._create_password_buffer(connection_counter, passcode_value)
        _LOGGER.debug(
            "Attempting authentication with valve %s using connection counter %s",
            self._address,
            connection_counter,
        )

        sent = await self._async_send_payload(
            client,
            payload,
            command_name="DeviceList authentication packet",
        )
        if not sent:
            if not response_future.done():
                response_future.cancel()
            return False, False

        try:
            async with asyncio.timeout(_DEVICE_LIST_RESPONSE_TIMEOUT_SECONDS):
                packet = await response_future
        except asyncio.TimeoutError:
            if not response_future.done():
                response_future.cancel()
            _LOGGER.debug(
                "Timed out waiting for authentication response from valve %s",
                self._address,
            )
            return True, False
        except asyncio.CancelledError:
            raise
        except Exception:
            if not response_future.done():
                response_future.cancel()
            _LOGGER.exception(
                "Unexpected error while waiting for authentication response from valve %s",
                self._address,
            )
            return True, False

        self._handle_device_list_packet(packet)

        authenticated = (
            self._device_list_authentication_state
            == ValveAuthenticationState.AUTHENTICATED
        )
        if authenticated:
            _LOGGER.debug("Valve %s authentication succeeded", self._address)
            return True, True

        _LOGGER.debug(
            "Valve %s authentication response did not confirm access; state=%s auth_state=%s",
            self._address,
            self._device_list_password_state.name,
            self._device_list_authentication_state.name,
        )
        return True, False

    def _parse_passcode(self, passcode: str | None) -> int | None:
        """Return the integer value for a configured passcode string."""

        if passcode is None:
            return None

        normalized = passcode.strip()
        if not normalized.isdigit():
            return None

        try:
            return max(0, min(9999, int(normalized)))
        except ValueError:
            return None

    def _create_password_buffer(self, connection_counter: int, passcode: int) -> bytes:
        """Return the authentication payload for the provided parameters."""

        counter = connection_counter & 0xFF
        polynomial = _CRC_RANDOM.choice(_CRC_ALLOWED_POLYNOMIALS)
        buffer = bytearray(self._create_request_payload(ValveRequestCommand.DEVICE_LIST))
        digits = self._get_password_digits(passcode)
        random_seed = _CRC_RANDOM.randint(1, 255)
        self._crc8.set_options(polynomial, random_seed)
        random_xor = _CRC_RANDOM.randint(1, 255) ^ random_seed
        intermediate = counter ^ self._crc8.compute_legacy(random_xor)

        buffer[2] = 80
        buffer[3] = 65
        buffer[4] = polynomial & 0xFF
        buffer[5] = random_seed & 0xFF
        buffer[6] = random_xor & 0xFF
        buffer[7] = (self._crc8.compute_legacy(intermediate) ^ digits[3]) & 0xFF
        buffer[8] = (digits[2] ^ self._crc8.compute_legacy(buffer[7])) & 0xFF
        buffer[9] = (digits[1] ^ self._crc8.compute_legacy(buffer[8])) & 0xFF
        buffer[10] = (digits[0] ^ self._crc8.compute_legacy(buffer[9])) & 0xFF

        for index in range(11, _EVB019_REQUEST_PACKET_LENGTH):
            buffer[index] = _CRC_RANDOM.randint(1, 255)

        return bytes(buffer)

    @staticmethod
    def _get_password_digits(passcode: int) -> tuple[int, int, int, int]:
        """Return the individual digits for a four digit passcode."""

        constrained = max(0, min(9999, passcode))
        thousands, remainder = divmod(constrained, 1000)
        hundreds, remainder = divmod(remainder, 100)
        tens, ones = divmod(remainder, 10)
        return ones, tens, hundreds, thousands

    async def _async_request_dashboard(
        self, client: BaseBleakClient
    ) -> tuple[bool, bool]:
        """Send a Dashboard request and wait for the full multi-packet response."""

        if client is self._evb034_client:
            try:
                return True, await self._async_refresh_evb034_dashboard(client)
            except (TimeoutError, Evb034ProtocolError) as exc:
                _LOGGER.debug("Evb034 Dashboard for valve %s failed: %s", self._address, exc)
                return True, False

        loop = asyncio.get_running_loop()
        response_future: asyncio.Future[list[bytes]] = loop.create_future()
        received_at: float | None = None
        packets: dict[int, bytes] = {}
        previous_packets: dict[int, bytes] = {}
        compare_previous = self._previous_protocol.access

        def _notification_handler(_: int | str, data: bytearray) -> None:
            nonlocal received_at
            if response_future.cancelled():
                return
            packet = bytes(data)
            if compare_previous and len(previous_packets) < _DASHBOARD_PACKET_COUNT:
                previous_index = previous_dashboard_packet_index(packet, previous_packets)
                if previous_index is not None:
                    previous_packets[previous_index] = packet
            if response_future.done():
                return

            index = self._get_dashboard_packet_index(packet, packets)
            status: str
            if index is None:
                status = "ignored"
            else:
                status = f"index {index}"
            _LOGGER.debug(
                "Valve %s Dashboard packet %s -> %s",
                self._address,
                packet.hex(),
                status,
            )
            if index is None:
                return

            packets[index] = packet
            if len(packets) == _DASHBOARD_PACKET_COUNT:
                try:
                    ordered = [packets[i] for i in range(_DASHBOARD_PACKET_COUNT)]
                except KeyError:
                    return
                received_at = loop.time()
                response_future.set_result(ordered)

        subscriptions = await self._async_subscribe_to_notifications(
            client, _notification_handler
        )

        try:
            request_sent = await self._async_send_request(
                client, ValveRequestCommand.DASHBOARD
            )
            if not request_sent:
                if not response_future.done():
                    response_future.cancel()
                return False, False

            if not subscriptions:
                if not response_future.done():
                    response_future.cancel()
                _LOGGER.debug(
                    "Valve %s does not expose a notifying characteristic for Dashboard responses",
                    self._address,
                )
                return True, False

            try:
                async with asyncio.timeout(
                    _DASHBOARD_RESPONSE_TIMEOUT_SECONDS
                ):
                    packets_list = await response_future
            except asyncio.TimeoutError:
                if not response_future.done():
                    response_future.cancel()
                _LOGGER.debug(
                    "Timed out waiting for Dashboard response from valve %s",
                    self._address,
                )
                if len(previous_packets) == _DASHBOARD_PACKET_COUNT:
                    _LOGGER.warning(
                        "Protocol compatibility: valve %s previous Dashboard framing "
                        "accepted a complete response but current framing rejected it "
                        "(previous_lengths=%s, current_indexes=%s); readings were not updated",
                        self._address,
                        [len(previous_packets[i]) for i in range(_DASHBOARD_PACKET_COUNT)],
                        sorted(packets),
                    )
                return True, False
            except asyncio.CancelledError:
                raise
            except Exception:
                if not response_future.done():
                    response_future.cancel()
                _LOGGER.exception(
                    "Unexpected error while waiting for Dashboard response from valve %s",
                    self._address,
                )
                return True, False

            owner = self._transport
            if owner is None or owner.expired or owner.retired:
                return True, False
            dashboard = self._handle_dashboard_packets(packets_list, received_at=received_at)
            if (
                dashboard is not None
                and len(previous_packets) == _DASHBOARD_PACKET_COUNT
                and _LOGGER.isEnabledFor(logging.DEBUG)
            ):
                self._log_device_list_compatibility(dashboard_succeeded=True)
                previous = self._decode_dashboard_fields([
                    previous_packets[i] for i in range(_DASHBOARD_PACKET_COUNT)
                ])
                changed_fields = [
                    field.name for field in fields(dashboard)
                    # Cycle status is a new interpretation of those wire fields.
                    if field.name != "cycle"
                    and getattr(previous, field.name) != getattr(dashboard, field.name)
                ]
                if changed_fields:
                    _LOGGER.debug(
                        "Protocol compatibility: valve %s Dashboard succeeds under both "
                        "decoders with changed fields=%s (session_firmware=%s, "
                        "advertised_firmware=%s, twin=%s, valve_type=%s)",
                        self._address, changed_fields, self._device_list_firmware_version,
                        self._previous_protocol.advertised_firmware,
                        self._device_list_is_twin_valve, self._device_list_valve_type,
                    )
            return True, True
        finally:
            await self._async_unsubscribe_notifications(client, subscriptions)

    async def _async_subscribe_to_notifications(
        self,
        client: BaseBleakClient,
        handler: Callable[[int | str, bytearray], None],
    ) -> list[str]:
        """Subscribe to every notifying characteristic exposed by the valve."""

        try:
            services = await self._async_get_services(client)
        except Exception as exc:  # pragma: no cover - bleak raises platform errors
            _LOGGER.debug(
                "Unable to resolve GATT services for valve %s while preparing notifications: %s",
                self._address,
                exc,
            )
            return []

        subscriptions: list[str] = []
        subscribed: set[str] = set()
        attempted: set[str] = set()

        for profile in _EVB019_GATT_PROFILES:
            candidate = self._locate_characteristic(
                services,
                characteristic_uuid=profile.notify_char_uuid,
                service_uuid=profile.service_uuid,
            )
            if candidate is None:
                continue

            uuid, properties, _ = candidate
            normalized = uuid.lower()
            attempted.add(normalized)
            if not properties.intersection({"notify", "indicate"}):
                continue

            if await self._async_try_start_notify(client, uuid, handler):
                subscriptions.append(uuid)
                subscribed.add(normalized)

        for _, characteristic in self._iter_gatt_characteristics(services):
            uuid = getattr(characteristic, "uuid", None)
            if not isinstance(uuid, str):
                continue

            normalized = uuid.lower()
            if normalized in attempted or normalized in subscribed:
                continue

            properties = set(getattr(characteristic, "properties", ()) or ())
            if not properties.intersection({"notify", "indicate"}):
                continue

            if await self._async_try_start_notify(client, uuid, handler):
                subscriptions.append(uuid)
                subscribed.add(normalized)

        return subscriptions

    async def _async_unsubscribe_notifications(
        self, client: BaseBleakClient, subscriptions: Iterable[str]
    ) -> None:
        """Cancel notification subscriptions for the provided characteristic UUIDs."""

        try:
            async with asyncio.timeout(5):
                for uuid in subscriptions:
                    with contextlib.suppress(Exception):
                        await self._async_client_operation(
                            client, client.stop_notify(uuid), "notification unsubscribe",
                            cleanup=True,
                        )
        except TimeoutError:
            _LOGGER.warning("Timed out unsubscribing notifications for valve %s", self._address)

    async def _async_get_services(self, client: BaseBleakClient):
        """Return the GATT services exposed by the connected client."""

        services_property = getattr(client.__class__, "services", None)
        if isinstance(services_property, property):
            return client.services

        get_services = getattr(client, "get_services", None)
        if get_services is None:
            raise AttributeError(
                f"{client.__class__.__name__} does not expose a services property"
            )

        services = get_services()
        if inspect.isawaitable(services):
            services = await self._async_client_operation(client, services, "service discovery")

        return services

    @staticmethod
    def _iter_gatt_services(services) -> Iterable:
        """Yield each service object within a Bleak service collection."""

        if services is None:
            return

        if isinstance(services, dict):
            yield from services.values()
            return

        try:
            iterator = iter(services)
        except TypeError:
            return

        for service in iterator:
            if service is None:
                continue
            yield service

    @classmethod
    def _iter_gatt_characteristics(cls, services) -> Iterable[tuple[object, object]]:
        """Yield (service, characteristic) pairs from a Bleak service collection."""

        for service in cls._iter_gatt_services(services):
            characteristics = getattr(service, "characteristics", ())
            if characteristics is None:
                continue
            for characteristic in characteristics:
                yield service, characteristic

    @classmethod
    def _locate_characteristic(
        cls,
        services,
        *,
        characteristic_uuid: str,
        service_uuid: str | None = None,
        required_properties: Iterable[str] | None = None,
    ) -> tuple[str, set[str], object] | None:
        """Return the characteristic definition matching a UUID."""

        target_uuid = characteristic_uuid.lower()
        target_service_uuid = service_uuid.lower() if service_uuid else None
        required = set(required_properties or ())

        for service, characteristic in cls._iter_gatt_characteristics(services):
            uuid = getattr(characteristic, "uuid", None)
            if not isinstance(uuid, str) or uuid.lower() != target_uuid:
                continue

            if target_service_uuid is not None:
                service_uuid_value = getattr(service, "uuid", None)
                if not isinstance(service_uuid_value, str) or service_uuid_value.lower() != target_service_uuid:
                    continue

            properties = set(getattr(characteristic, "properties", ()) or ())
            if required and not properties.intersection(required):
                continue

            return uuid, properties, characteristic

        return None

    @staticmethod
    def _characteristic_cannot_write_without_response(
        characteristic, properties: set[str]
    ) -> bool:
        """Return ``True`` if the characteristic cannot handle EVB019 payloads."""

        if "write_without_response" not in properties:
            return False

        max_write = getattr(characteristic, "max_write_without_response_size", None)
        if isinstance(max_write, int) and max_write < _EVB019_REQUEST_PACKET_LENGTH:
            return True

        return False

    async def _async_try_start_notify(
        self,
        client: BaseBleakClient,
        uuid: str,
        handler: Callable[[int | str, bytearray], None],
    ) -> bool:
        """Attempt to enable notifications for a characteristic."""

        try:
            owner = self._transport
            if owner is None or owner.client is not client:
                return False
            awaitable = client.start_notify(uuid, owner.guard_notification(handler))
            if inspect.isawaitable(awaitable):
                await self._async_client_operation(client, awaitable, "notification subscribe")
        except TimeoutError:
            return False
        except BLEAK_RETRY_EXCEPTIONS as exc:
            _LOGGER.debug(
                "Failed to subscribe to notifications from %s on valve %s: %s",
                uuid,
                self._address,
                exc,
            )
            return False
        except Exception:  # pragma: no cover - unexpected Bluetooth errors are logged
            _LOGGER.exception(
                "Unexpected error while subscribing to notifications from valve %s characteristic %s",
                self._address,
                uuid,
            )
            return False

        return True

    def _get_dashboard_packet_index(
        self, packet: bytes, existing_packets: Mapping[int, bytes]
    ) -> int | None:
        """Return the packet index for a Dashboard payload.

        ``existing_packets`` contains the indexes that have already been
        collected for the in-progress Dashboard response.  Chandler valves only
        embed packet indexes in the first three packets; the remaining packets
        are inferred using the partial ordering observed in the Android
        implementation.
        """

        length = len(packet)
        if length not in (6, 20):
            return None

        opcode = int(ValveRequestCommand.DASHBOARD)
        has_signature = length >= 3 and packet[0] == opcode and packet[1] == opcode

        if 2 not in existing_packets:
            if not has_signature or length != 20:
                return None
            index = packet[2]
            if index not in (0, 1, 2) or index in existing_packets:
                return None

            if index == 0:
                if packet[19] != 57:
                    return None
            elif index == 1:
                if packet[19] != 58:
                    return None

            return index

        # CsDashboardPacket.updatePacket consumes the remaining graph bytes
        # by fragment length. Their sample values can resemble a header.
        for candidate in range(3, _DASHBOARD_PACKET_COUNT):
            if candidate in existing_packets:
                continue

            if candidate in (3, 4) and length != 20:
                return None

            if candidate == _DASHBOARD_PACKET_COUNT - 1:
                if length != 6 or packet[5] != 58:
                    return None

            return candidate

        return None

    def _handle_dashboard_packets(self, packets: list[bytes], *, received_at: float | None = None) -> ValveDashboardData | None:
        """Parse and store the most recent Dashboard response from the valve."""

        if len(packets) != _DASHBOARD_PACKET_COUNT:
            _LOGGER.debug(
                "Valve %s provided incomplete Dashboard response (%d of %d packets)",
                self._address,
                len(packets),
                _DASHBOARD_PACKET_COUNT,
            )
            return

        validated: dict[int, bytes] = {}
        for index, packet in enumerate(packets):
            if self._get_dashboard_packet_index(packet, validated) != index:
                _LOGGER.debug(
                    "Valve %s provided malformed Dashboard framing", self._address
                )
                return
            validated[index] = packet

        try:
            advertisement = self._advertisement
            firmware = self._device_list_firmware_version
            is_twin = self._device_list_is_twin_valve
            valve_type = self._device_list_valve_type
            if advertisement is not None:
                if firmware is None:
                    firmware = advertisement.firmware_version
                if is_twin is None:
                    is_twin = advertisement.is_twin_valve
                if valve_type is None:
                    valve_type = advertisement.valve_type
            # CsDashboardPacket.parsePacket1/parsePacket2 (Water System 6.18.2)
            # leave unsupported fields at their defaults. Reserved bytes on
            # older firmware must not invent operating modes.
            has_flags = bool(is_twin) or (firmware is not None and firmware >= 410)
            has_soak = bool(is_twin) or (firmware is not None and firmware >= 210)
            raw = self._decode_dashboard_fields(packets)
            dashboard = replace(
                raw,
                shutoff_setting_enabled=has_flags and raw.shutoff_setting_enabled,
                bypass_setting_enabled=has_flags and raw.bypass_setting_enabled,
                shutoff_active=has_flags and raw.shutoff_active,
                bypass_active=has_flags and raw.bypass_active,
                display_off=has_flags and raw.display_off,
                prefill_soak_mode=has_soak and raw.prefill_soak_mode,
                soak_timer=raw.soak_timer if has_soak else 0,
                is_in_aeration=valve_type == "NitroProSidekick" and raw.is_in_aeration,
            )
            dashboard.cycle = evb019_cycle(dashboard, self._entity_capabilities)
        except Exception:  # pragma: no cover - parsing errors should be rare
            _LOGGER.exception(
                "Error while parsing Dashboard response from valve %s", self._address
            )
            return

        self._dashboard_data = dashboard
        if received_at is not None:
            self._record_confirmation(received_at)
            self._freshness.confirm({key: received_at for key in READINGS})
        self._notify_dashboard_listeners(dashboard)
        return dashboard

    def _record_confirmation(self, received_at: float) -> None:
        self._last_confirmation_time = received_at
        self._last_success = dt_util.utcnow() - timedelta(seconds=max(0, self._hass.loop.time() - received_at))
        self._reading_revision += 1
        self._recovery_requested = False
        self._last_attempt_failed = False

    def _decode_dashboard_fields(self, packets: list[bytes]) -> ValveDashboardData:
        """Decode shared byte positions before applying capability conditions."""

        first, second, third, fourth, fifth, sixth = packets
        return ValveDashboardData(
            time_hour=first[3], time_minute=first[4], is_pm=first[5] != 0,
            battery_capacity=self._calculate_battery_capacity(first[6]),
            present_flow=self._decode_flow_value(first, 7),
            water_remaining_until_regeneration=self._read_uint16_be(first, 9),
            water_usage=self._read_uint16_be(first, 11),
            peak_flow=self._decode_flow_value(first, 13), water_hardness=first[15],
            regeneration_time_hour=first[16], regeneration_time_is_pm=first[17] == 1,
            shutoff_setting_enabled=bool(first[18] & 0x01),
            bypass_setting_enabled=bool(first[18] & 0x02),
            shutoff_active=bool(first[18] & 0x04), bypass_active=bool(first[18] & 0x08),
            display_off=bool(first[18] & 0x10), filter_backwash=second[3],
            air_recharge=second[4], pos_time=second[5], pos_option_seconds=second[6],
            regen_cycle_position=second[7], regen_active=second[8],
            prefill_soak_mode=bool(second[10] & 0x08), soak_timer=second[11],
            is_in_aeration=not bool(second[12] & 0x01), tank_in_service=second[18],
            graph_usage_ten_gallons=tuple(third[3:20] + fourth[:20] + fifth[:20] + sixth[:5]),
        )

    def _log_device_list_compatibility(self, *, dashboard_succeeded: bool = False) -> None:
        """Log only previous acceptance followed by rejection or changed meaning."""

        previous = self._previous_protocol
        if not previous.access:
            return
        if not self._has_dashboard_access():
            _LOGGER.warning(
                "Protocol compatibility: valve %s DeviceList allowed Dashboard access "
                "under the previous decoder but is rejected by the current decoder "
                "(previous_protocol=%s, current_protocol=%s, firmware_fields=%s, "
                "advertised_firmware=%s, decode_state=%s)",
                self._address, previous.accepted_protocol, self._authentication_protocol.value,
                previous.firmware_fields, previous.advertised_firmware,
                self._device_list_password_state.value,
            )
            return
        if not dashboard_succeeded:
            return
        decoded = self._device_list_decoded_password
        changed_digits = (
            previous.accepted_protocol == self._authentication_protocol.value == "classic"
            and decoded is not None
            and tuple(map(int, decoded.passcode)) != previous.accepted_digits
        )
        if (
            previous.actions_changed
            or previous.accepted_protocol != self._authentication_protocol.value
            or changed_digits
        ):
            _LOGGER.debug(
                "Protocol compatibility: valve %s DeviceList succeeds under both "
                "decoders with changed interpretation (previous_protocol=%s, "
                "current_protocol=%s, firmware_fields=%s, advertised_firmware=%s)",
                self._address, previous.accepted_protocol, self._authentication_protocol.value,
                previous.firmware_fields, previous.advertised_firmware,
            )

    def _notify_dashboard_listeners(
        self, dashboard: ValveDashboardData | None
    ) -> None:
        """Notify registered callbacks about a Dashboard data update."""

        for listener in list(self._dashboard_listeners):
            try:
                listener(dashboard)
            except Exception:  # pragma: no cover - listener failures are logged
                _LOGGER.exception(
                    "Unexpected error in Dashboard listener for valve %s", self._address
                )

    def _notify_authentication_listeners(self) -> None:
        """Notify registered callbacks about authentication lockout changes."""

        locked = self._authentication_failed
        for listener in list(self._authentication_listeners):
            try:
                listener(locked)
            except Exception:  # pragma: no cover - listener failures are logged
                _LOGGER.exception(
                    "Unexpected error in authentication listener for valve %s",
                    self._address,
                )

    @staticmethod
    def _read_uint16_be(packet: bytes, index: int) -> int:
        """Return the unsigned 16-bit integer stored at ``packet[index]``."""

        return (packet[index] << 8) | packet[index + 1]

    @staticmethod
    def _decode_flow_value(packet: bytes, index: int) -> float:
        """Return the flow value encoded in hundredths of a unit."""

        return ValveConnection._read_uint16_be(packet, index) / 100

    @staticmethod
    def _calculate_battery_capacity(raw_value: int) -> int:
        """Convert a raw Dashboard battery value into a capacity percentage."""

        int_value = raw_value * 4 * 0.002 * 11
        if int_value >= 9.5:
            return 100
        if int_value >= 8.91:
            return int(100 - ((9.5 - int_value) * 8.78))
        if int_value >= 8.48:
            return int(94.78 - ((8.91 - int_value) * 30.26))
        if int_value >= 7.43:
            return int(81.84 - ((8.48 - int_value) * 60.47))
        if int_value < 6.5:
            return 0
        return int(18.68 - ((7.43 - int_value) * 20.02))

    def _handle_device_list_packet(self, packet: bytes) -> None:
        """Update internal state from a DeviceList response packet."""

        if not self._is_device_list_packet(packet):
            self._reset_device_list_state()
            return
        self._device_list_is_twin_valve = bool(packet[2])
        self._previous_protocol.observe_device_list(packet)
        # Evb019 uses the advertised name to distinguish Clack, whose type
        # numbers have different meanings from the standard valve programs.
        advertisement = self._advertisement
        is_clack = (
            advertisement_is_clack_valve(advertisement)
            if advertisement is not None and advertisement.name
            else self._entity_capabilities.is_clack_valve
        )
        valve_type = _map_valve_type(packet[3], is_clack is True)
        self._device_list_valve_type = None if valve_type == "Unknown" else valve_type

        decoded_password = self._decode_device_list_password(packet)
        self._device_list_decoded_password = decoded_password
        if decoded_password is not None:
            _LOGGER.debug(
                "Valve %s DeviceList decode -> protocol=%s state=%s auth=%s requires_auth=%s",
                self._address,
                self._authentication_protocol.value,
                decoded_password.state.name,
                decoded_password.authentication_state.name,
                decoded_password.authentication_required,
            )
            if self._has_dashboard_access():
                if self._authentication_failed:
                    _LOGGER.debug(
                        "Valve %s reported authenticated state; clearing previous "
                        "authentication failure",
                        self._address,
                    )
                self._set_authentication_failed(False)
        else:
            _LOGGER.debug(
                "Valve %s DeviceList access unresolved (length=%s, status=%s, protocol=%s)",
                self._address, len(packet), packet[7], self._authentication_protocol.value,
            )

        if not (packet[5] or packet[6]) or self._device_list_firmware_version is not None:
            self._update_entity_capabilities(
                firmware_version=self._device_list_firmware_version,
                is_twin_valve=self._device_list_is_twin_valve,
                valve_type=self._device_list_valve_type,
                valve_type_full=packet[3] if self._device_list_valve_type is not None else None,
                is_clack_valve=is_clack,
            )

        serial_number = self._extract_serial_number(packet)
        if serial_number is None:
            if self._serial_number is not None:
                _LOGGER.debug(
                    "Clearing stored serial number for valve %s due to empty DeviceList value",
                    self._address,
                )
            self._serial_number = None
            async_update_device_serial_number(
                self._hass, self._config_entry_id, self._address, None
            )
            return

        if serial_number != self._serial_number:
            _LOGGER.debug(
                "Valve %s reported serial number %s", self._address, serial_number
            )
        self._serial_number = serial_number
        async_update_device_serial_number(
            self._hass, self._config_entry_id, self._address, serial_number
        )

    def _extract_serial_number(self, packet: bytes) -> str | None:
        """Return the valve serial number encoded within a DeviceList packet."""

        if len(packet) < 18:
            _LOGGER.debug(
                "DeviceList response from valve %s was too short to contain a serial number",
                self._address,
            )
            return None

        # This decoder handles the Evb019 DeviceList serial bytes. Evb034 uses
        # packet fields dlsa/dlsb in _publish_evb034_metadata instead.
        serial = "".join(f"{packet[index]:02X}" for index in range(13, 17)).strip()
        if not serial or serial == _DEFAULT_SERIAL_NUMBER:
            return None

        return serial

    @staticmethod
    def _is_device_list_packet(packet: bytes) -> bool:
        """Return ``True`` if the provided payload matches the DeviceList format."""

        # Require the complete set of fields used by the supported decoder,
        # including serial data. A short echo must not select an auth protocol.
        if len(packet) < _DEVICE_LIST_MIN_RESPONSE_LENGTH:
            return False

        opcode = int(ValveRequestCommand.DEVICE_LIST)
        if packet[0] != opcode or packet[1] != opcode:
            return False

        return packet[2] in (0, 1)

    def _decode_device_list_password(
        self, packet: bytes
    ) -> ValveDecodedPassword | None:
        """Return the decoded passcode reported within a DeviceList payload."""

        if not self._is_device_list_packet(packet):
            return None

        status = packet[7]
        advertisement = self._advertisement
        if packet[5] or packet[6]:
            firmware = self._decode_device_list_firmware(packet)
            if firmware is None:
                self._device_list_firmware_version = None
                self._reset_device_list_state()
                return None
            # CsDeviceListPacket.update decodes response firmware before
            # selecting the password format. Leave advertisement/registry
            # firmware tied to the scanner evidence that produced it.
            self._device_list_firmware_version = firmware
            self._set_authentication_protocol(
                ValveAuthenticationProtocol.COUNTER
                if packet[2] == 1 or firmware >= 419
                else ValveAuthenticationProtocol.CLASSIC
            )
        if self._authentication_protocol is ValveAuthenticationProtocol.UNKNOWN:
            # With classic encoding, status 0 makes the last decoded digit
            # signed(byte_d // 4 + 112), which can never be 0..9. A complete
            # response carrying this challenge identifies counter auth. Status
            # 128 is ambiguous with classic encoding, so it cannot bootstrap it.
            if status == ValveAuthenticationState.NOT_AUTHENTICATED:
                self._set_authentication_protocol(ValveAuthenticationProtocol.COUNTER)
            elif packet[2] == 1:
                self._set_authentication_protocol(ValveAuthenticationProtocol.COUNTER)
            else:
                return None

        if self._authentication_protocol is ValveAuthenticationProtocol.CLASSIC:
            return self._decode_classic_password(
                status, packet[8], packet[9], packet[10], packet[11]
            )

        if ValveAuthenticationState.from_status(status) == ValveAuthenticationState.UNKNOWN:
            self._device_list_authentication_state = ValveAuthenticationState.UNKNOWN
            self._device_list_connection_counter = None
            self._device_list_password_state = ValvePasswordDecodeState.UNKNOWN
            return None

        # CsDeviceListPacket.update in Water System 6.18.2 uses advertisement
        # data for C4.19. Byte 11 becomes the challenge in C4.20 and on twins.
        firmware = self._device_list_firmware_version
        if firmware is None and advertisement is not None:
            firmware = advertisement.firmware_version
        if firmware == 419 and packet[2] == 0:
            connection_counter = (
                advertisement.connection_counter if advertisement is not None else None
            )
        else:
            connection_counter = packet[11]
        if advertisement is not None:
            advertisement.has_connection_counter = True
            if advertisement.authentication_required is None:
                advertisement.authentication_required = True
            previous_counter = advertisement.connection_counter
            if previous_counter != connection_counter:
                _LOGGER.debug(
                    "Valve %s DeviceList connection counter updated from %s to %s",
                    self._address, previous_counter, connection_counter,
                )
            advertisement.connection_counter = connection_counter

        self._device_list_connection_counter = connection_counter
        return self._decode_auth_needed_password(status, connection_counter)

    @staticmethod
    def _decode_device_list_firmware(packet: bytes) -> int | None:
        """Return a validated EVB019 version from the DeviceList fields."""

        major, minor = packet[5:7]
        if not 1 <= major < 6:
            return None
        # getFirmwareData([BZ) uses a binary major and BCD minor, with FA..FF
        # representing beta revision 99. Invalid BCD cannot establish access.
        if minor >= 0xFA:
            minor = 99
        elif minor >> 4 > 9 or minor & 0x0F > 9:
            return None
        else:
            minor = (minor >> 4) * 10 + (minor & 0x0F)
        return major * 100 + minor

    def _decode_classic_password(
        self, status: int, byte_a: int, byte_b: int, byte_c: int, byte_d: int
    ) -> ValveDecodedPassword:
        """Decode the four-digit passcode embedded in legacy DeviceList packets."""

        self._device_list_connection_counter = None
        # CsDeviceListPacket.decodePassword(BBBBB) uses signed bytes and
        # Dalvik division toward zero. The unsigned mode is diagnostic only.
        digits = password_digits(status, byte_a, byte_b, byte_c, byte_d, signed_bytes=True)
        valid = all(0 <= digit < 10 for digit in digits)

        if valid:
            passcode = "".join(str(digit) for digit in digits)
            self._device_list_password_retries = 0
            state = ValvePasswordDecodeState.VALID
        else:
            self._device_list_password_retries += 1
            if self._device_list_password_retries >= 3:
                state = ValvePasswordDecodeState.INVALID
            else:
                state = ValvePasswordDecodeState.RETRY
            passcode = ""

        previous_state = self._device_list_password_state
        if (
            previous_state == ValvePasswordDecodeState.INVALID
            and state == ValvePasswordDecodeState.VALID
        ):
            state = ValvePasswordDecodeState.RECOVERED
        elif (
            previous_state == ValvePasswordDecodeState.INVALID
            and state == ValvePasswordDecodeState.INVALID
        ):
            state = ValvePasswordDecodeState.RECOVERY_FAILED

        self._device_list_password_state = state
        self._device_list_authentication_state = ValveAuthenticationState.UNKNOWN

        return ValveDecodedPassword(
            state=state,
            authentication_state=ValveAuthenticationState.UNKNOWN,
            authentication_required=False,
            passcode=passcode,
        )

    def _decode_auth_needed_password(
        self, status: int, connection_counter: int | None
    ) -> ValveDecodedPassword:
        """Return the placeholder response for passcodes requiring authentication."""

        if connection_counter is not None:
            self._device_list_connection_counter = connection_counter

        self._device_list_password_retries = 0
        state = ValvePasswordDecodeState.AUTH_NEEDED
        authentication_state = ValveAuthenticationState.from_status(status & 0xFF)
        self._device_list_authentication_state = authentication_state
        self._device_list_password_state = state

        return ValveDecodedPassword(
            state=state,
            authentication_state=authentication_state,
            authentication_required=True,
            passcode="0000",
        )

    @staticmethod
    def _to_signed_byte(value: int) -> int:
        """Return the provided value constrained to an 8-bit signed range."""

        value &= 0xFF
        if value >= 0x80:
            return value - 0x100
        return value


class ValveConnectionManager:
    """Coordinate periodic Bluetooth polling for discovered valves."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        discovery_manager: ValveDiscoveryManager,
    ) -> None:
        """Initialize the connection manager."""

        self._hass = hass
        self._config_entry = config_entry
        self._discovery_manager = discovery_manager
        self._connections: dict[str, ValveConnection] = {}
        self._remove_listener: CALLBACK_TYPE | None = None
        self._cancel_interval: CALLBACK_TYPE | None = None
        self._startup_unsub: CALLBACK_TYPE | None = None
        self._unload_task: asyncio.Task | None = None
        self.preferences = ValvePreferences(hass, config_entry)
        self.preferences.migrate()
        self._auth_configuration = self._current_auth_configuration()

    def _current_auth_configuration(self):
        return (self._config_entry.data.get(CONF_DEFAULT_PASSCODE),
                dict(self._config_entry.options.get(CONF_DEVICE_PASSCODES, {})))

    def authentication_configuration_changed(self) -> bool:
        """Separate credential reloads from live local preference edits."""
        return self._auth_configuration != self._current_auth_configuration()

    async def async_apply_preferences(self) -> None:
        """Apply saved monitoring preferences concurrently to tracked connections."""
        await asyncio.gather(*(connection.async_apply_preferences() for connection in self._connections.values()))

    async def async_setup(self) -> None:
        """Begin tracking valves for periodic polling."""

        for advertisement in self._discovery_manager.devices.values():
            connection = self._ensure_connection(advertisement)
            if self._hass.state == CoreState.running:
                connection.schedule_poll()

        self._remove_listener = self._discovery_manager.async_add_listener(
            self._handle_discovery_event
        )
        self._cancel_interval = async_track_time_interval(
            self._hass, self._handle_poll_interval, CONNECTION_POLL_INTERVAL
        )

        if self._hass.state != CoreState.running:
            self._startup_unsub = self._hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED, self._handle_home_assistant_started
            )

    async def async_unload(self) -> bool:
        """Stop scheduling/listeners and return whether all valve cleanup confirmed.

        False leaves unconfirmed external ownership retained for safe retry.
        The result does not independently prove physical connection release.
        """

        if self._remove_listener is not None:
            self._remove_listener()
            self._remove_listener = None

        if self._cancel_interval is not None:
            self._cancel_interval()
            self._cancel_interval = None

        if self._startup_unsub is not None:
            self._startup_unsub()
            self._startup_unsub = None

        task = self._unload_task
        if task is None or task.done():
            task = asyncio.create_task(self._async_unload_connections())
            self._unload_task = task
        try:
            await _async_wait_for_cleanup(task)
        except TimeoutError:
            _LOGGER.error("Valve cleanup exceeded its budget; old ownership is retained")
            return False
        return task.result()

    async def _async_unload_connections(self) -> bool:
        """Drain all valve cleanup before releasing manager ownership."""

        results = await asyncio.gather(
            *(connection.async_unload() for connection in self._connections.values()),
            return_exceptions=True,
        )
        if any(isinstance(result, BaseException) for result in results):
            _LOGGER.error(
                "Valve cleanup is unconfirmed; unload failed and old Bluetooth "
                "ownership is retained. Check the adapter/proxy; replacement "
                "setup will wait for confirmed release."
            )
            return False
        self._connections.clear()
        return True

    async def async_shutdown(self) -> bool:
        """Best-effort cleanup when Home Assistant stops."""

        return await self.async_unload()

    @callback
    def _handle_poll_interval(self, _: datetime) -> None:
        """Poll each known valve on a fixed schedule."""

        for connection in self._connections.values():
            connection.schedule_poll()

    async def _handle_home_assistant_started(self, _: object) -> None:
        """Trigger an initial poll once Home Assistant startup completes."""

        self._startup_unsub = None
        for connection in self._connections.values():
            connection.schedule_poll()

    @callback
    def _handle_discovery_event(
        self, advertisement: ValveAdvertisement, change: ValveDiscoveryChange
    ) -> None:
        """React to Bluetooth discovery updates from the passive scanner."""

        if change is ValveDiscoveryChange.UNAVAILABLE:
            connection = self._connections.get(advertisement.address)
            if connection is not None:
                connection.mark_unavailable()
            return

        connection = self._ensure_connection(advertisement)
        connection.schedule_poll()

    def _ensure_connection(self, advertisement: ValveAdvertisement) -> ValveConnection:
        """Return the connection handler for an advertisement's address."""

        connection = self._connections.get(advertisement.address)
        if connection is None:
            connection = ValveConnection(
                self._hass,
                advertisement.address,
                self._config_entry.entry_id,
                self.get_passcode,
                self._discovery_manager.async_set_connection_state,
                self._discovery_manager.async_set_device_metadata,
                self.preferences,
            )
            self._connections[advertisement.address] = connection
        connection.update_from_advertisement(advertisement)
        return connection

    def get_connections(self) -> Iterable[ValveConnection]:
        """Return a live values view of tracked connections, including unavailable ones.

        Membership changes with discovery/cleanup; materialize a snapshot
        before retaining it across work that can change the manager.
        """

        return self._connections.values()

    def get_connection(self, address: str) -> ValveConnection | None:
        """Return a tracked connection by address, or None if not yet tracked.

        A returned connection may be radio-unavailable or awaiting cleanup.
        """

        return self._connections.get(address)

    def get_passcode(
        self, address: str | None = None
    ) -> ValvePasscodeConfiguration:
        """Return the configured passcode details for a valve address."""

        overrides = self._config_entry.options.get(CONF_DEVICE_PASSCODES, {})
        if address is not None:
            override = overrides.get(address)
            if override is not None:
                normalized_override = str(override).strip()
                if normalized_override and normalized_override != "0000":
                    return ValvePasscodeConfiguration(
                        value=normalized_override,
                        is_override=True,
                    )

        default_passcode = self._config_entry.data.get(
            CONF_DEFAULT_PASSCODE, DEFAULT_VALVE_PASSCODE
        )
        normalized_default = str(default_passcode).strip()
        if not normalized_default or normalized_default == "0000":
            normalized_default = DEFAULT_VALVE_PASSCODE

        return ValvePasscodeConfiguration(
            value=normalized_default,
            is_override=False,
        )
