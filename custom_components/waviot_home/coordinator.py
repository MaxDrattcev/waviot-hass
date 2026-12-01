"""DataUpdateCoordinator-ы Waviot: основной опрос + быстрый опрос протечки ladoga."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from typing import Any

import aiohttp
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .account import WaviotAccount
from .api import PHOBOS_READ_COMMANDS, WaviotApiError, WaviotClient
from .const import (
    CHARGER_CHARGING_UPDATE_INTERVAL,
    CHARGER_IDLE_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    EVSE_STATE_CHARGING,
    HW_TYPE_BETAR,
    HW_TYPE_GEFEST,
    HW_TYPE_PHOBOS,
    LEAK_UPDATE_INTERVAL,
)
from .device import WaviotDeviceInfo
from .parser import (
    apply_instant,
    parse_charge_session,
    parse_device_status,
    parse_link_info,
    parse_leak_event,
    parse_relay_command,
    parse_relay_state,
)

_LOGGER = logging.getLogger(__name__)

# Через сколько секунд после запроса чтения у прибора перечитать настройки из облака.
READ_FOLLOWUP_DELAYS = (120, 300)
# Не отвеченный прибором запрос чтения повторяем не чаще, чем раз в столько секунд.
READ_RETRY_INTERVAL = 3600
# Часы прибора и сервера могут расходиться: событие журнала новее команды только если
# позже неё больше, чем на этот допуск, иначе считаем, что это следствие самой команды.
RELAY_CLOCK_TOLERANCE = 120
# Сколько приборов одновременно опрашиваем про реле: без ограничения большой аккаунт
# открыл бы десятки соединений к облаку за раз.
RELAY_STATE_CONCURRENCY = 5


# какие показания прибора берутся из EAV: (ключ в статусе, OBIS-код)
_EAV_READINGS: dict[str, tuple[tuple[str, str], ...]] = {
    HW_TYPE_BETAR: (("meter", "value"), ("voltage", "voltage")),
    HW_TYPE_GEFEST: (("meter", "value"),),
}


class WaviotMainCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Раз в DEFAULT_UPDATE_INTERVAL опрашивает батч-статус всех устройств аккаунта."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: WaviotClient,
        account: WaviotAccount,
        devices: list[WaviotDeviceInfo],
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_main",
            update_interval=timedelta(seconds=DEFAULT_UPDATE_INTERVAL),
        )
        self._client = client
        self._account = account
        self._devices = devices
        # Диагностика связи (rssi/snr/последняя связь) по modem_id, в том числе у офлайн-приборов.
        self.link: dict[str, dict[str, Any]] = {}
        # Когда прибору последний раз отправлена команда чтения (modem_id, команда), monotonic.
        self._read_requested: dict[tuple[str, str], float] = {}
        # Реле на время, запущенное из HA: modem_id -> unix-время окончания таймера.
        self._relay_timers: dict[str, float] = {}
        self._followup_cancels: list[CALLBACK_TYPE] = []

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        modem_ids = [device.modem_id for device in self._devices]
        try:
            raw_batch = await self._account.async_call(
                lambda jwt: self._client.get_status_devices_batch(modem_ids, jwt)
            )
        except WaviotApiError as err:
            raise UpdateFailed(str(err)) from err

        result: dict[str, dict[str, Any]] = {}
        link: dict[str, dict[str, Any]] = {}
        reads_sent = False
        phobos_statuses: list[tuple[str, dict[str, Any]]] = []
        for device in self._devices:
            info = parse_link_info(raw_batch.get(device.modem_id))
            if info is not None:
                link[device.modem_id] = info
            status = parse_device_status(device.kind, raw_batch.get(device.modem_id))
            if status is None:
                continue
            readings = _EAV_READINGS.get(device.kind)
            if readings:
                await self._async_add_eav_readings(device.modem_id, status, readings)
            if device.kind == HW_TYPE_PHOBOS:
                phobos_statuses.append((device.modem_id, status))
                if await self._async_request_unknown_settings(device.modem_id, status):
                    reads_sent = True
            result[device.modem_id] = status
        await self._async_add_relay_states(phobos_statuses)
        await self._async_add_instant_data(result)
        self.link = link
        if reads_sent:
            self._schedule_followup_refresh()
        return result

    def _schedule_followup_refresh(self) -> None:
        """Прибор отвечает на чтение по радио за минуты: перечитываем облако раньше планового опроса."""
        for cancel in self._followup_cancels:
            cancel()
        self._followup_cancels.clear()
        for delay in READ_FOLLOWUP_DELAYS:
            self._followup_cancels.append(
                async_call_later(self.hass, delay, self._followup_refresh)
            )

    @callback
    def _followup_refresh(self, _now: Any) -> None:
        self.hass.async_create_task(self.async_request_refresh())

    async def async_shutdown(self) -> None:
        for cancel in self._followup_cancels:
            cancel()
        self._followup_cancels.clear()
        await super().async_shutdown()

    async def _async_request_unknown_settings(self, modem_id: str, status: dict[str, Any]) -> bool:
        """Настройки, которых нет в облаке, просим прочитать с прибора (как мобильное приложение).

        Облако отдаёт их только после команды чтения; без неё поля остаются пустыми, а запись
        без известных значений мы блокируем. Команда уходит без ожидания: прибор отвечает по
        радио, значения появятся в следующих опросах. Не ответил — повторяем не чаще раза
        в READ_RETRY_INTERVAL. Возвращает True, если хотя бы одна команда отправлена.
        """
        sent = False
        now = time.monotonic()
        for key, cmd in PHOBOS_READ_COMMANDS.items():
            last = self._read_requested.get((modem_id, cmd))
            if status.get(key) is not None or (
                last is not None and now - last < READ_RETRY_INTERVAL
            ):
                continue
            try:
                await self._account.async_call(
                    lambda jwt, cmd=cmd: self._client.phobos_request_read(modem_id, jwt, cmd)
                )
            except (WaviotApiError, aiohttp.ClientError, TimeoutError) as err:
                _LOGGER.warning("Не удалось запросить чтение %s у прибора %s: %s", cmd, modem_id, err)
                continue
            self._read_requested[(modem_id, cmd)] = now
            sent = True
        return sent

    def start_relay_timer(self, modem_id: str, duration: float) -> None:
        """Запомнить таймер реле, запущенный из HA: после его конца команда не показатель."""
        self._relay_timers[modem_id] = time.time() + duration

    async def _async_add_relay_states(self, statuses: list[tuple[str, dict[str, Any]]]) -> None:
        """Состояние реле всех Фобосов параллельно, не больше RELAY_STATE_CONCURRENCY разом."""
        limit = asyncio.Semaphore(RELAY_STATE_CONCURRENCY)

        async def _one(modem_id: str, status: dict[str, Any]) -> None:
            async with limit:
                await self._async_add_relay_state(modem_id, status)

        await asyncio.gather(*(_one(modem_id, status) for modem_id, status in statuses))

    async def _async_add_relay_state(self, modem_id: str, status: dict[str, Any]) -> None:
        """Состояние реле Фобоса: что новее — событие журнала или последняя команда.

        Поле реле из батч-статуса может не обновляться месяцами и всегда показывать «включено».
        Журнал прибора приходит с задержкой в несколько минут, поэтому последняя команда
        (timer0_action) может быть новее его последнего события. Нет данных или сбой запроса —
        остаётся значение из статуса.

        Команда помечена временем сервера, журнал — временем прибора; из-за расхождения часов
        событие считается новее команды только с допуском RELAY_CLOCK_TOLERANCE. После конца
        таймера, запущенного из HA, команда уже не отражает состояние: реле вернул сам
        прибор, а его событие в журнале может прийти позже.
        """
        async def _journal() -> tuple[bool, float] | None:
            try:
                records = await self._account.async_call(
                    lambda jwt: self._client.get_relay_journal(modem_id, jwt)
                )
            except (WaviotApiError, aiohttp.ClientError, TimeoutError) as err:
                _LOGGER.warning("Не удалось получить журнал реле прибора %s: %s", modem_id, err)
                return None
            return parse_relay_state(records)

        async def _command() -> tuple[bool, float] | None:
            try:
                records = await self._account.async_call(
                    lambda jwt: self._client.get_relay_command(modem_id, jwt)
                )
            except (WaviotApiError, aiohttp.ClientError, TimeoutError) as err:
                _LOGGER.warning("Не удалось получить команду реле прибора %s: %s", modem_id, err)
                return None
            return parse_relay_command(records)

        event, command = await asyncio.gather(_journal(), _command())
        expiry = self._relay_timers.get(modem_id)
        if command is not None and expiry is not None and time.time() >= expiry >= command[1]:
            command = None
        if event is not None and command is not None:
            chosen = event if event[1] > command[1] + RELAY_CLOCK_TOLERANCE else command
        else:
            chosen = event or command
        if chosen is not None:
            status["on"] = chosen[0]

    async def _async_add_eav_readings(
        self,
        modem_id: str,
        status: dict[str, Any],
        readings: tuple[tuple[str, str], ...],
    ) -> None:
        """Показания из EAV (газ/тепло и напряжение батареи): источник мобильного приложения.

        Сбой одного запроса оставляет это значение неизвестным, но не роняет опрос
        остальных приборов.
        """
        for key, obis in readings:
            try:
                status[key] = await self._account.async_call(
                    lambda jwt, obis=obis: self._client.get_latest_eav(modem_id, jwt, obis)
                )
            except (WaviotApiError, aiohttp.ClientError, TimeoutError) as err:
                _LOGGER.warning("Не удалось получить %s прибора %s: %s", obis, modem_id, err)

    async def _async_add_instant_data(self, result: dict[str, dict[str, Any]]) -> None:
        """Мгновенные значения счётчиков (фазы, частота) одним запросом на весь аккаунт.

        Это дополнение: сбой запроса не должен ронять основной опрос статусов.
        """
        phobos_ids = [
            device.modem_id
            for device in self._devices
            if device.kind == HW_TYPE_PHOBOS and device.modem_id in result
        ]
        if not phobos_ids:
            return
        try:
            instant = await self._account.async_call(
                lambda jwt: self._client.get_instant_batch(phobos_ids, jwt)
            )
        except (WaviotApiError, aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.warning("Не удалось получить мгновенные значения счётчиков: %s", err)
            return
        for modem_id, record in instant.items():
            if modem_id in result:
                apply_instant(result[modem_id], record)


class WaviotLeakCoordinator(DataUpdateCoordinator[dict[str, bool]]):
    """Раз в LEAK_UPDATE_INTERVAL опрашивает журнал событий датчиков протечки ladoga.

    Протечка идёт, если последнее событие журнала — «протечка обнаружена» (так же
    считает мобильное приложение).
    """

    def __init__(
        self,
        hass: HomeAssistant,
        client: WaviotClient,
        account: WaviotAccount,
        modem_ids: list[str],
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_leak",
            update_interval=timedelta(seconds=LEAK_UPDATE_INTERVAL),
        )
        self._client = client
        self._account = account
        self._modem_ids = modem_ids

    async def _async_update_data(self) -> dict[str, bool]:
        result: dict[str, bool] = {}
        for modem_id in self._modem_ids:
            try:
                record = await self._account.async_call(
                    lambda jwt, modem_id=modem_id: self._client.get_last_leak_event(modem_id, jwt)
                )
            except WaviotApiError as err:
                raise UpdateFailed(str(err)) from err
            event = parse_leak_event(record)
            result[modem_id] = event is not None and event["name"] == "leakage_detected"
        return result


class WaviotChargingCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Опрашивает статус зарядок wbox с адаптивным интервалом.

    Пока идёт зарядка (state == Charging хотя бы у одного wbox) — опрос быстрый
    (CHARGER_CHARGING_UPDATE_INTERVAL), иначе — как обычно (CHARGER_IDLE_UPDATE_INTERVAL).
    Пользователь попросил обновлять чаще именно во время активной зарядки.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        client: WaviotClient,
        account: WaviotAccount,
        devices: list[WaviotDeviceInfo],
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_charging",
            update_interval=timedelta(seconds=CHARGER_IDLE_UPDATE_INTERVAL),
        )
        self._client = client
        self._account = account
        self._devices = devices
        # Последняя завершённая сессия каждой станции; обновляется, пока станция не заряжается.
        self._sessions: dict[str, dict[str, Any]] = {}

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        modem_ids = [device.modem_id for device in self._devices]
        try:
            raw_batch = await self._account.async_call(
                lambda jwt: self._client.get_status_devices_batch(modem_ids, jwt)
            )
        except WaviotApiError as err:
            raise UpdateFailed(str(err)) from err

        result: dict[str, dict[str, Any]] = {}
        for device in self._devices:
            status = parse_device_status(device.kind, raw_batch.get(device.modem_id))
            if status is not None:
                result[device.modem_id] = status

        await self._async_update_sessions(result)
        for modem_id, status in result.items():
            status.update(self._sessions.get(modem_id, {}))

        self.update_interval = charging_update_interval(result)
        return result

    async def _async_update_sessions(self, result: dict[str, dict[str, Any]]) -> None:
        """История зарядок: запрос только когда станция не заряжается (во время зарядки
        опрос частый, а новая запись истории появляется лишь по её окончании).

        Это дополнение: сбой запроса не должен ронять основной опрос.
        """
        for modem_id, status in result.items():
            if status["state"] == EVSE_STATE_CHARGING and modem_id in self._sessions:
                continue
            try:
                record = await self._account.async_call(
                    lambda jwt, m=modem_id: self._client.get_last_charge_session(m, jwt)
                )
            except (WaviotApiError, aiohttp.ClientError, TimeoutError) as err:
                _LOGGER.warning("Не удалось получить историю зарядок %s: %s", modem_id, err)
                continue
            session = parse_charge_session(record)
            if session is not None:
                self._sessions[modem_id] = session


def charging_update_interval(statuses: dict[str, dict[str, Any]]) -> timedelta:
    """Быстрый интервал, если хоть один wbox сейчас заряжается, иначе обычный."""
    any_charging = any(status["state"] == EVSE_STATE_CHARGING for status in statuses.values())
    seconds = CHARGER_CHARGING_UPDATE_INTERVAL if any_charging else CHARGER_IDLE_UPDATE_INTERVAL
    return timedelta(seconds=seconds)
