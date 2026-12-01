"""Кнопка «Обновить данные» на каждом устройстве Waviot."""
from __future__ import annotations

import asyncio

import aiohttp
from homeassistant.components.button import ButtonEntity
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from . import WaviotConfigEntry, WaviotRuntimeData
from .account import WaviotAccount
from .api import WaviotApiError, WaviotClient
from .const import DOMAIN, HW_TYPE_LADOGA, HW_TYPE_PHOBOS, HW_TYPE_WBOX
from .coordinator import WaviotMainCoordinator
from .device import WaviotDeviceInfo
from .number import RELAY_TIMER_NUMBER_KEY

# Через сколько после окончания таймера опросить облако: реле само вернётся в исходное
# состояние, а плановый опрос бывает раз в 15 минут.
RELAY_TIMER_REFRESH_DELAY = 30


def refresh_targets(
    runtime: WaviotRuntimeData, device: WaviotDeviceInfo
) -> list[DataUpdateCoordinator]:
    """Какие координаторы опрашивают устройство и должны обновиться по кнопке."""
    if device.kind == HW_TYPE_WBOX:
        return [runtime.charging_coordinator] if runtime.charging_coordinator else []
    targets: list[DataUpdateCoordinator] = [runtime.main_coordinator]
    if device.kind == HW_TYPE_LADOGA and runtime.leak_coordinator:
        targets.append(runtime.leak_coordinator)
    return targets


async def async_setup_entry(
    hass: HomeAssistant,
    entry: WaviotConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime = entry.runtime_data
    entities: list[ButtonEntity] = []
    for device in runtime.devices:
        entities.append(WaviotRefreshButton(device, refresh_targets(runtime, device)))
        if device.kind == HW_TYPE_PHOBOS:
            for turn_on in (True, False):
                entities.append(
                    WaviotRelayTimerButton(
                        runtime.main_coordinator, runtime.client, runtime.account, device, turn_on
                    )
                )
    async_add_entities(entities)


class WaviotRefreshButton(ButtonEntity):
    """Запрашивает у облака WAVIoT свежие данные по устройству.

    Облако отдаёт то, что получило от прибора: приборы на батарейках отчитываются
    редко, поэтому значения могут не измениться. Повторные нажатия чаще, чем раз в
    10 секунд, сглаживает защита координатора.
    """

    _attr_has_entity_name = True
    _attr_name = "Обновить данные"
    _attr_icon = "mdi:refresh"

    def __init__(
        self, device: WaviotDeviceInfo, coordinators: list[DataUpdateCoordinator]
    ) -> None:
        self._coordinators = coordinators
        self._attr_unique_id = f"{device.modem_id}_refresh"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device.modem_id)},
            name=device.title,
            manufacturer="Waviot",
            model=device.kind,
        )

    async def async_press(self) -> None:
        await asyncio.gather(
            *(coordinator.async_request_refresh() for coordinator in self._coordinators)
        )


class WaviotRelayTimerButton(ButtonEntity):
    """«Реле на время»: включить или выключить реле на срок из числа рядом, потом реле
    само вернётся в прежнее состояние (таймер хранит сам прибор, HA для этого не нужен)."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: WaviotMainCoordinator,
        client: WaviotClient,
        account: WaviotAccount,
        device: WaviotDeviceInfo,
        turn_on: bool,
    ) -> None:
        self._coordinator = coordinator
        self._client = client
        self._account = account
        self._device = device
        self._turn_on = turn_on
        self._cancel_refresh: CALLBACK_TYPE | None = None
        suffix = "включить" if turn_on else "выключить"
        self._attr_name = f"Реле на время: {suffix}"
        self._attr_icon = "mdi:timer-play-outline" if turn_on else "mdi:timer-stop-outline"
        self._attr_unique_id = f"{device.modem_id}_relay_timer_{'on' if turn_on else 'off'}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device.modem_id)},
            name=device.title,
            manufacturer="Waviot",
            model=device.kind,
        )

    def _duration_seconds(self) -> int:
        """Длительность берём из числа того же прибора: оно живёт в реестре сущностей HA."""
        entity_id = er.async_get(self.hass).async_get_entity_id(
            "number", DOMAIN, f"{self._device.modem_id}_{RELAY_TIMER_NUMBER_KEY}"
        )
        state = self.hass.states.get(entity_id) if entity_id else None
        try:
            minutes = int(float(state.state))
        except (AttributeError, TypeError, ValueError):
            raise ServiceValidationError(
                "Не задана длительность: укажите её в «Реле на время: длительность»"
            ) from None
        if minutes < 1:
            raise ServiceValidationError("Длительность таймера должна быть не меньше минуты")
        return minutes * 60

    async def async_press(self) -> None:
        duration = self._duration_seconds()
        try:
            await self._account.async_call(
                lambda jwt: self._client.set_power_with_timer(
                    self._device.modem_id, jwt, self._turn_on, duration
                )
            )
        except (WaviotApiError, aiohttp.ClientError, TimeoutError) as err:
            raise HomeAssistantError(f"Не удалось запустить таймер реле: {err}") from err
        # статус реле считается по последней команде, поэтому он обновится сразу, а возврат
        # по таймеру — после его окончания (плановый опрос редкий)
        self._coordinator.start_relay_timer(self._device.modem_id, duration)
        await self._coordinator.async_request_refresh()
        self._schedule_refresh_after(duration)

    def _schedule_refresh_after(self, duration: int) -> None:
        if self._cancel_refresh is not None:
            self._cancel_refresh()

        async def _refresh(_now) -> None:
            self._cancel_refresh = None
            await self._coordinator.async_request_refresh()

        self._cancel_refresh = async_call_later(
            self.hass, duration + RELAY_TIMER_REFRESH_DELAY, _refresh
        )

    async def async_will_remove_from_hass(self) -> None:
        if self._cancel_refresh is not None:
            self._cancel_refresh()
            self._cancel_refresh = None
        await super().async_will_remove_from_hass()
