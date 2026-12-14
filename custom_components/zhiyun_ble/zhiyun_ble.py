"""BLE client for Zhiyun lights.

Connection lifecycle is on-demand: the client connects when it has a command to
send, keeps the link warm for a short idle window so bursts of commands (HA's
brightness slider, scripts) don't pay the reconnect cost, then disconnects.
This lets BLE adapters be shared with other integrations and ESPHome proxies.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Final

from bleak import BleakClient, BleakError
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    BleakNotFoundError,
    close_stale_connections,
    establish_connection,
)

from . import protocol as p
from .protocol import Command, ProtocolError

_LOGGER = logging.getLogger(__name__)

_CONNECT_TIMEOUT: Final = 20.0
_CONNECT_ATTEMPTS: Final = 4
_WRITE_TIMEOUT: Final = 10.0
_DEFAULT_IDLE_DISCONNECT: Final = 20.0
# Max time a command waits for the link before failing instead of queueing.
_COMMAND_WAIT: Final = 30.0
# Persistent mode: keep the link up and reconnect with backoff when it drops.
_RECONNECT_BACKOFF: Final = (2.0, 5.0, 10.0, 30.0, 60.0)
_POWER_SETTLE_DELAY: Final = 0.1
_INIT_STEP_DELAY: Final = 0.1


class ZhiyunError(Exception):
    """Base for all Zhiyun BLE errors."""


class ZhiyunConnectionError(ZhiyunError):
    """Failed to establish or maintain a GATT connection."""


class ZhiyunServiceError(ZhiyunError):
    """Required GATT service or characteristic is missing."""


@dataclass(frozen=True, slots=True)
class ZhiyunState:
    is_on: bool = False
    brightness: float = 0.0  # 0–100
    color_temp_kelvin: int = 5600
    hs_color: tuple[float, float] | None = None
    color_mode: str = "color_temp"  # "color_temp" or "hs"
    firmware: str = ""
    model_code: str | None = None
    model_name: str | None = None


StateCallback = Callable[[ZhiyunState], None]
AvailabilityCallback = Callable[[bool], None]


class ZhiyunDevice:
    """Async client for a single Zhiyun mesh light.

    Thread-safety: all public methods serialise through an internal lock, so
    they can be invoked concurrently from independent HA service calls without
    interleaving GATT writes.
    """

    def __init__(
        self,
        ble_device: BLEDevice,
        name: str,
        *,
        idle_disconnect_after: float | None = None,
    ) -> None:
        self._ble_device = ble_device
        self._name = name
        self._idle_disconnect_after = idle_disconnect_after  # None = persistent
        self._closing = False
        self._rx_count = 0
        self._command_generation = 0
        # Set when the light vanished (e.g. unplugged); used to infer state on return.
        self._was_unavailable = False
        self._power_reported = False
        self._reconnect_task: asyncio.Task[None] | None = None

        self._client: BleakClient | None = None
        self._write_char: BleakGATTCharacteristic | None = None

        self._lock = asyncio.Lock()
        self._sequence = 0
        self._disconnect_timer: asyncio.Task[None] | None = None
        self._state_callbacks: list[StateCallback] = []
        self._availability_callbacks: list[AvailabilityCallback] = []

        self._available: bool = True
        self._last_nonzero_brightness: float = 50.0
        code, friendly = p.resolve_model_any(ble_device.name, name)
        self._state = ZhiyunState(model_code=code, model_name=friendly)

    # -----------------------------------------------------------------------------
    # Public surface
    # -----------------------------------------------------------------------------

    @property
    def address(self) -> str:
        return self._ble_device.address

    @property
    def name(self) -> str:
        return self._name

    @property
    def state(self) -> ZhiyunState:
        return self._state

    @property
    def supports_color(self) -> bool:
        return p.is_rgb_model(self._state.model_code)

    @property
    def available(self) -> bool:
        return self._available

    def update_ble_device(self, ble_device: BLEDevice) -> None:
        """Swap the underlying `BLEDevice` when a fresh advert arrives.

        Home Assistant's Bluetooth layer surfaces new `BLEDevice` objects as
        ads are received; feeding the latest one into the retry-connector
        improves reconnect reliability when the adapter roams between proxies.
        """
        self._ble_device = ble_device
        self.set_available(True)
        # Light is advertising again: reconnect right away if we lost the link.
        if self._persistent and not self.is_connected and self._reconnect_task is None:
            self._schedule_reconnect(immediate=True)

    @property
    def _persistent(self) -> bool:
        return self._idle_disconnect_after is None and not self._closing

    @property
    def is_connected(self) -> bool:
        return self._client is not None and self._client.is_connected

    def async_start(self) -> None:
        """Open the link in the background so the first command is instant."""
        if self._idle_disconnect_after is None:
            self._schedule_reconnect(immediate=True)

    def _schedule_reconnect(self, *, immediate: bool = False) -> None:
        if not self._persistent:
            return
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        self._reconnect_task = asyncio.get_running_loop().create_task(
            self._reconnect_loop(immediate)
        )

    async def _reconnect_loop(self, immediate: bool) -> None:
        attempt = 0
        try:
            while self._persistent and not self.is_connected:
                if not immediate or attempt > 0:
                    delay = _RECONNECT_BACKOFF[min(attempt, len(_RECONNECT_BACKOFF) - 1)]
                    await asyncio.sleep(delay)
                attempt += 1
                try:
                    async with self._lock:
                        await self._ensure_connected()
                    _LOGGER.debug("%s: persistent link established", self._name)
                except ZhiyunError as err:
                    _LOGGER.debug("%s: reconnect attempt %d failed: %s", self._name, attempt, err)
        except asyncio.CancelledError:
            pass
        finally:
            self._reconnect_task = None

    def set_available(self, available: bool) -> None:
        if not available and self.is_connected:
            # A connected light stops advertising; that is not "unavailable".
            return
        if self._available == available:
            return
        self._available = available
        if not available:
            self._was_unavailable = True
        for callback in tuple(self._availability_callbacks):
            try:
                callback(available)
            except Exception:  # noqa: BLE001 — callbacks are user code
                _LOGGER.exception("%s: availability callback raised", self._name)

    def register_callback(self, callback: StateCallback) -> Callable[[], None]:
        return _subscribe(self._state_callbacks, callback)

    def register_availability_callback(
        self, callback: AvailabilityCallback
    ) -> Callable[[], None]:
        return _subscribe(self._availability_callbacks, callback)

    async def async_turn_on(
        self,
        *,
        brightness: float | None = None,
        color_temp_kelvin: int | None = None,
        hs_color: tuple[float, float] | None = None,
    ) -> None:
        async def action() -> None:
            if not self._state.is_on:
                await self._power(on=True)
                await asyncio.sleep(_POWER_SETTLE_DELAY)
            target = brightness if brightness is not None else self._last_nonzero_brightness
            if hs_color is not None and self.supports_color:
                await self._hsi(hs_color, target)
                return
            if color_temp_kelvin is not None:
                await self._color_temp(color_temp_kelvin)
            if target > 0:
                if self._state.color_mode == "hs" and self._state.hs_color and color_temp_kelvin is None:
                    # Stay in colour mode: re-send HSI with the new intensity.
                    await self._hsi(self._state.hs_color, target)
                else:
                    await self._brightness(target)

        await self._run_command(action)

    async def async_turn_off(self) -> None:
        async def action() -> None:
            await self._power(on=False)

        await self._run_command(action)

    async def async_set_brightness(self, value: float) -> None:
        async def action() -> None:
            if value <= 0:
                await self._power(on=False)
                return
            if not self._state.is_on:
                await self._power(on=True)
                await asyncio.sleep(_POWER_SETTLE_DELAY)
            await self._brightness(value)

        await self._run_command(action)

    async def async_set_color_temp_kelvin(self, kelvin: int) -> None:
        async def action() -> None:
            await self._color_temp(kelvin)

        await self._run_command(action)

    async def _run_command(self, action: Callable[[], Awaitable[None]]) -> None:
        """Run a user command; only the newest pending command is executed.

        While the light is (re)connecting, clicks pile up behind the lock. Each
        command takes a generation number; when the lock frees up, older
        commands see a newer one queued and skip themselves, so the light does
        not replay a burst of stale on/off toggles once the link comes back.
        """
        self._command_generation += 1
        generation = self._command_generation
        try:
            async with asyncio.timeout(_COMMAND_WAIT):
                await self._lock.acquire()
        except TimeoutError as err:
            raise ZhiyunConnectionError(
                f"{self._name}: light not connected yet, try again in a moment"
            ) from err
        try:
            if generation != self._command_generation:
                _LOGGER.debug("%s: command superseded, skipping", self._name)
                return
            await self._ensure_connected()
            if generation != self._command_generation:
                _LOGGER.debug("%s: command superseded while connecting", self._name)
                return
            await action()
        finally:
            self._lock.release()
        self._arm_idle_disconnect()

    async def async_disconnect(self) -> None:
        self._closing = True
        if self._reconnect_task is not None:
            self._reconnect_task.cancel()
            self._reconnect_task = None
        self._cancel_idle_disconnect()
        async with self._lock:
            await self._disconnect_locked()

    # -----------------------------------------------------------------------------
    # Command primitives — callers must hold `_lock` and be connected
    # -----------------------------------------------------------------------------

    async def _power(self, *, on: bool) -> None:
        await self._write(Command.POWER_STATE, p.encode_power(on))
        self._update_state(is_on=on)

    async def _brightness(self, value: float) -> None:
        clamped = max(p.BRIGHTNESS_MIN, min(p.BRIGHTNESS_MAX, value))
        await self._write(Command.SET_BRIGHTNESS, p.encode_brightness(clamped))
        if clamped > 0:
            self._last_nonzero_brightness = clamped
        self._update_state(brightness=clamped, is_on=clamped > 0)

    async def _color_temp(self, kelvin: int) -> None:
        clamped = max(p.COLOR_TEMP_MIN_KELVIN, min(p.COLOR_TEMP_MAX_KELVIN, int(kelvin)))
        if self.supports_color:
            level = self._state.brightness or self._last_nonzero_brightness
            await self._write(
                Command.SET_BRIGHTNESS_MODE, p.encode_brightness_mode(level, p.MODE_CCT)
            )
            await asyncio.sleep(_INIT_STEP_DELAY)
        await self._write(Command.SET_COLOR_TEMP, p.encode_color_temp(clamped))
        self._update_state(color_temp_kelvin=clamped, color_mode="color_temp")

    async def _hsi(self, hs_color: tuple[float, float], intensity: float) -> None:
        hue = float(hs_color[0]) % 360.0
        sat = max(0.0, min(100.0, float(hs_color[1])))
        level = max(1.0, min(100.0, float(intensity)))
        await self._write(
            Command.SET_BRIGHTNESS_MODE, p.encode_brightness_mode(level, p.MODE_HSI)
        )
        await asyncio.sleep(_INIT_STEP_DELAY)
        await self._write(Command.SET_HSI, p.encode_hsi(hue, sat, level))
        self._last_nonzero_brightness = level
        self._update_state(
            hs_color=(hue, sat), color_mode="hs", brightness=level, is_on=True
        )

    async def _write(self, command: Command, payload: bytes) -> None:
        if self._client is None or self._write_char is None:
            raise ZhiyunConnectionError("not connected")
        frame = p.build_packet(command, payload, self._next_sequence())
        _LOGGER.debug("%s: TX %s %s", self._name, command.name, frame.hex(" "))
        try:
            async with asyncio.timeout(_WRITE_TIMEOUT):
                # With response: a broken link (e.g. ESP32 "write_char failed")
                # raises here instead of silently dropping the command.
                await self._client.write_gatt_char(self._write_char, frame, response=True)
        except (TimeoutError, BleakError, OSError) as err:
            # Link is likely dead; drop cached client so the next call reconnects.
            await self._force_disconnect()
            raise ZhiyunConnectionError(f"write failed on {self._name}: {err}") from err

    def _next_sequence(self) -> int:
        seq = self._sequence
        self._sequence = (self._sequence + 1) & 0xFFFF
        return seq

    # -----------------------------------------------------------------------------
    # Connection management
    # -----------------------------------------------------------------------------

    async def _ensure_connected(self) -> None:
        if self._client is not None and self._client.is_connected:
            return

        self._cancel_idle_disconnect()
        _LOGGER.debug("%s: establishing GATT connection", self._name)
        await close_stale_connections(self._ble_device)

        try:
            # No outer timeout: bleak-retry-connector applies its own per-attempt
            # timeout and retries; wrapping it cut the first attempt short.
            client = await establish_connection(
                BleakClientWithServiceCache,
                self._ble_device,
                self._name,
                disconnected_callback=self._on_unexpected_disconnect,
                ble_device_callback=lambda: self._ble_device,
                max_attempts=_CONNECT_ATTEMPTS,
            )
        except BleakNotFoundError as err:
            raise ZhiyunConnectionError(f"{self._name} not in range") from err
        except TimeoutError as err:
            raise ZhiyunConnectionError(f"{self._name} connect timeout") from err
        except (BleakError, OSError) as err:
            raise ZhiyunConnectionError(f"{self._name} connect failed: {err}") from err

        service = client.services.get_service(p.SERVICE_UUID)
        if service is None:
            await client.disconnect()
            raise ZhiyunServiceError(f"service {p.SERVICE_UUID} missing on {self._name}")

        write_char = service.get_characteristic(p.WRITE_CHAR_UUID)
        notify_char = service.get_characteristic(p.NOTIFY_CHAR_UUID)
        if write_char is None or notify_char is None:
            await client.disconnect()
            raise ZhiyunServiceError(f"characteristics missing on {self._name}")

        _LOGGER.debug(
            "%s: connected; write props=%s notify props=%s",
            self._name, write_char.properties, notify_char.properties,
        )
        await client.start_notify(notify_char, self._on_notify)

        self._client = client
        self._write_char = write_char

        await self._run_init_handshake()
        self.set_available(True)

    async def _run_init_handshake(self) -> None:
        """Query device identity and current state on connect.

        Order and pacing mirror the iOS app; the device will drop subsequent
        commands if these queries aren't issued first.
        """
        handshake = (
            (Command.GET_DEVICE_INFO, b""),
            (Command.GET_DEVICE_NAME, b""),
            (Command.GET_FIRMWARE, b""),
            (Command.READ_DEVICE_STATE, p.encode_query()),
            (Command.QUERY_BRIGHTNESS, p.encode_query()),
            # Read back actual state so HA matches the light after a power cycle.
            (Command.POWER_STATE, p.encode_read(1)),
            (Command.SET_BRIGHTNESS, p.encode_read(4)),
            (Command.SET_COLOR_TEMP, p.encode_read(2)),
        )
        self._power_reported = False
        if self.supports_color:
            # Diagnostic: read back current HSI so units can be checked in logs.
            handshake += ((Command.SET_HSI, p.encode_hsi_query()),)
        rx_before = self._rx_count
        for command, payload in handshake:
            try:
                await self._write(command, payload)
            except ZhiyunConnectionError:
                _LOGGER.warning("%s: init step %s failed", self._name, command.name)
                raise
            await asyncio.sleep(_INIT_STEP_DELAY)
        await asyncio.sleep(_INIT_STEP_DELAY)  # let the last replies arrive
        if self._rx_count == rx_before:
            # Link reports connected but the light answered nothing: the
            # connection is broken (seen as cfg_mtu/write failures on the proxy).
            _LOGGER.warning("%s: no replies after connect, reconnecting", self._name)
            await self._force_disconnect()
            raise ZhiyunConnectionError(f"{self._name}: light did not respond")
        if self._was_unavailable and not self._power_reported:
            # The light came back after being unplugged and didn't report its
            # power state; Zhiyun lights come up lit, so assume on.
            _LOGGER.debug("%s: back after power loss, assuming on", self._name)
            brightness = self._state.brightness or self._last_nonzero_brightness
            self._update_state(is_on=True, brightness=brightness)
        self._was_unavailable = False

    def _on_unexpected_disconnect(self, _client: BleakClient) -> None:
        _LOGGER.debug("%s: GATT link dropped", self._name)
        self._client = None
        self._write_char = None
        if self._persistent:
            self._schedule_reconnect()

    async def _force_disconnect(self) -> None:
        """Best-effort teardown after a write failure. Safe to call if already dead."""
        client = self._client
        self._client = None
        self._write_char = None
        if client is None:
            return
        try:
            async with asyncio.timeout(_CONNECT_TIMEOUT):
                await client.disconnect()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("%s: force disconnect error: %s", self._name, err)
        if self._persistent:
            self._schedule_reconnect()

    def _arm_idle_disconnect(self) -> None:
        self._cancel_idle_disconnect()
        if self._idle_disconnect_after is None:
            return
        self._disconnect_timer = asyncio.create_task(self._idle_disconnect())

    def _cancel_idle_disconnect(self) -> None:
        if self._disconnect_timer is not None and not self._disconnect_timer.done():
            self._disconnect_timer.cancel()
        self._disconnect_timer = None

    async def _idle_disconnect(self) -> None:
        try:
            await asyncio.sleep(self._idle_disconnect_after)
        except asyncio.CancelledError:
            return
        async with self._lock:
            await self._disconnect_locked()

    async def _disconnect_locked(self) -> None:
        client = self._client
        self._client = None
        self._write_char = None
        if client is None or not client.is_connected:
            return
        try:
            async with asyncio.timeout(_CONNECT_TIMEOUT):
                await client.disconnect()
        except Exception as err:  # noqa: BLE001 — bleak raises a wide variety
            _LOGGER.debug("%s: disconnect error: %s", self._name, err)

    # -----------------------------------------------------------------------------
    # Notification handling
    # -----------------------------------------------------------------------------

    def _on_notify(self, _char: BleakGATTCharacteristic, data: bytearray) -> None:
        _LOGGER.debug("%s: RX %s", self._name, bytes(data).hex(" "))
        self._rx_count += 1
        try:
            response = p.parse_frame(bytes(data))
        except ProtocolError as err:
            _LOGGER.debug("%s: dropping frame: %s", self._name, err)
            return
        self._apply_response(response.command, response.payload)

    def _apply_response(self, command: int, payload: bytes) -> None:
        match command:
            case Command.SET_BRIGHTNESS:
                if (value := p.decode_brightness_response(payload)) is not None:
                    if _is_read(payload):
                        # A read reply of 0 may just be an echo of our zeros: ignore it.
                        if value > 0:
                            self._last_nonzero_brightness = value
                            self._update_state(brightness=value)
                    else:
                        self._update_state(brightness=value, is_on=value > 0)
            case Command.SET_COLOR_TEMP:
                if (kelvin := p.decode_color_temp_response(payload)) is not None:
                    if p.COLOR_TEMP_MIN_KELVIN <= kelvin <= p.COLOR_TEMP_MAX_KELVIN:
                        self._update_state(color_temp_kelvin=kelvin)
            case Command.POWER_STATE:
                if (is_on := p.decode_power_response(payload)) is not None:
                    self._power_reported = True
                    self._update_state(is_on=is_on)
            case Command.SET_HSI:
                if (hsi := p.decode_hsi_response(payload)) is not None:
                    _LOGGER.debug(
                        "%s: HSI response hue=%.1f sat=%.1f intensity=%d (op=%d)",
                        self._name, hsi[0], hsi[1], hsi[2], payload[2],
                    )
            case Command.GET_FIRMWARE:
                self._update_state(firmware=p.decode_firmware_response(payload))

    # -----------------------------------------------------------------------------
    # State propagation
    # -----------------------------------------------------------------------------

    def _update_state(self, **changes: object) -> None:
        new_state = replace(self._state, **changes)  # type: ignore[arg-type]
        if new_state == self._state:
            return
        self._state = new_state
        for callback in tuple(self._state_callbacks):
            try:
                callback(new_state)
            except Exception:  # noqa: BLE001 — callbacks are user code
                _LOGGER.exception("%s: state callback raised", self._name)


def _is_read(payload: bytes) -> bool:
    """Byte 2 of a control payload is the operation: 0 = read, 1 = set."""
    return len(payload) > 2 and payload[2] == 0x00


def _subscribe[T](registry: list[T], callback: T) -> Callable[[], None]:
    registry.append(callback)

    def _unsubscribe() -> None:
        try:
            registry.remove(callback)
        except ValueError:
            pass

    return _unsubscribe
