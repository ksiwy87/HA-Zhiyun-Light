"""Zhiyun BLE integration."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BluetoothCallbackMatcher,
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady

from .zhiyun_ble import ZhiyunDevice

PLATFORMS: tuple[Platform, ...] = (Platform.LIGHT,)


@dataclass(slots=True)
class ZhiyunRuntimeData:
    device: ZhiyunDevice


type ZhiyunConfigEntry = ConfigEntry[ZhiyunRuntimeData]


async def async_setup_entry(hass: HomeAssistant, entry: ZhiyunConfigEntry) -> bool:
    address: str = entry.data[CONF_ADDRESS]
    ble_device = bluetooth.async_ble_device_from_address(hass, address, connectable=True)
    if ble_device is None:
        raise ConfigEntryNotReady(f"Zhiyun device {address} not in range")

    device = ZhiyunDevice(ble_device, entry.title)
    device.set_available(bluetooth.async_address_present(hass, address, connectable=True))
    entry.runtime_data = ZhiyunRuntimeData(device=device)

    @callback
    def _on_advertisement(
        service_info: BluetoothServiceInfoBleak,
        _change: BluetoothChange,
    ) -> None:
        device.update_ble_device(service_info.device)

    @callback
    def _on_unavailable(_service_info: BluetoothServiceInfoBleak) -> None:
        device.set_available(False)

    entry.async_on_unload(
        bluetooth.async_register_callback(
            hass,
            _on_advertisement,
            BluetoothCallbackMatcher(address=address, connectable=True),
            BluetoothScanningMode.PASSIVE,
        )
    )
    entry.async_on_unload(
        bluetooth.async_track_unavailable(
            hass, _on_unavailable, address, connectable=True
        )
    )
    entry.async_on_unload(device.async_disconnect)

    async def _on_hass_stop(_event: Event) -> None:
        # HA doesn't unload entries on shutdown. Without this the proxy keeps the
        # link open, the light stops advertising and is "not in range" after restart.
        await device.async_disconnect()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_hass_stop)
    )
    # Keep a persistent link so commands don't wait for a reconnect.
    device.async_start()

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ZhiyunConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
