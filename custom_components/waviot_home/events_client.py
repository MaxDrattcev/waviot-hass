"""Клиент мгновенных событий: WebSocket к сервису messenger WAVIoT.

Первым сообщением шлём свой WAVIOT_JWT, в ответ приходит "Authorized to <unix_exp>".
Дальше сервер сам определяет по токену аккаунты пользователя и присылает только то, что
нужно интеграции (протечка, реле, зарядка), готовыми JSON-кадрами. Свежий токен
отправляем в том же соединении до истечения старого, переподключаться ради этого
не нужно.

Без кэша и без ACK: пока соединения не было, события просто не приходят —
обычный поллинг координаторов (see coordinator.py) остаётся источником истины,
этот клиент только ускоряет обновление между опросами.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import time
from typing import Any

import aiohttp

from .account import WaviotAccount
from .const import (
    EVSE_ERROR_STATES,
    EVSE_STATE_CHARGING,
    EVSE_STATE_WAITING_START,
)
from .coordinator import WaviotChargingCoordinator, WaviotLeakCoordinator, WaviotMainCoordinator
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

_LOGGER = logging.getLogger(__name__)

RECONNECT_DELAY_MIN = 5  # секунд между попытками переподключения
RECONNECT_DELAY_MAX = 300  # потолок бэкоффа — не долбить сервер время простоя
_WARN_AFTER_CONSECUTIVE_FAILURES = 5  # после стольких подряд — поднять до warning

_EVENTS_WS_URL = "wss://waviot-home.ru/ws/ha"
_AUTHORIZED_PREFIX = "Authorized to "
_UNAUTHORIZED = "Unauthorized"

# ping/pong на уровне WebSocket: aiohttp сам закрывает соединение, если pong не пришёл,
# независимо от того, шлют ли приборы реальные данные (у разных приборов интервал между
# событиями сильно разный — от секунд до часа, по молчанию судить о обрыве нельзя).
_WS_HEARTBEAT_SECONDS = 30
# Таймаут на подключение и авторизацию целиком: без него зависшее соединение
# вешает весь _run() намертво, в обход любого бэкоффа.
_CONNECT_TIMEOUT_SECONDS = 30
# За сколько до истечения токена отправлять свежий; не чаще, чем раз в столько секунд.
_REAUTH_MARGIN_SECONDS = 60
_MIN_REAUTH_INTERVAL_SECONDS = 30
# Если у имеющегося токена осталось меньше — обновляем его перед отправкой.
_MIN_TOKEN_LIFETIME_SECONDS = 90

# OBIS -> ключ в статусе координатора зарядки (см. parser.py parse_device_status).
# Точное совпадение — "max_power_limit" содержит подстроку "max_power".
_CHARGER_POWER_FIELD_BY_OBIS: dict[str, str] = {
    "CHARGER_DEVICE_EVSE_SHORT_NEW_CMD_inst_power": "power",
    "CHARGER_DEVICE_EVSE_SHORT_NEW_CMD_max_power": "max_power",
    "CHARGER_DEVICE_EVSE_SHORT_NEW_CMD_max_power_limit": "max_power_limit",
    "CHARGER_DEVICE_EVSE_SHORT_NEW_CMD_count_power": "meter",
}

_CLOSED_TYPES = (
    aiohttp.WSMsgType.CLOSE,
    aiohttp.WSMsgType.CLOSING,
    aiohttp.WSMsgType.CLOSED,
    aiohttp.WSMsgType.ERROR,
)


class _Unauthorized(Exception):
    """Сервер не принял токен."""


def _jwt_expires_at(jwt: str) -> float | None:
    """Время истечения токена (unix) из claim exp. Подпись не проверяем: токен наш
    собственный, им уже пользуется account для обычных запросов к облаку."""
    parts = jwt.split(".")
    if len(parts) != 3:
        return None
    payload = parts[1].translate(str.maketrans("+/", "-_"))
    payload += "=" * (-len(payload) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload))
        return float(claims["exp"])
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        return None


def _parse_expiry(text: str) -> float:
    try:
        return float(text[len(_AUTHORIZED_PREFIX):])
    except ValueError:
        return time.time() + 300


async def _receive_text(ws: aiohttp.ClientWebSocketResponse) -> str:
    msg = await ws.receive()
    if msg.type == aiohttp.WSMsgType.TEXT:
        return msg.data
    raise ConnectionError(f"соединение закрыто сервером: {msg.type}")


class WaviotEventsClient:
    """Держит WebSocket к messenger и обновляет координаторы на лету."""

    def __init__(
        self,
        hass: HomeAssistant,
        account: WaviotAccount,
        main_coordinator: WaviotMainCoordinator,
        leak_coordinator: WaviotLeakCoordinator | None,
        charging_coordinator: WaviotChargingCoordinator | None,
    ) -> None:
        self._hass = hass
        self._account = account
        self._main_coordinator = main_coordinator
        self._leak_coordinator = leak_coordinator
        self._charging_coordinator = charging_coordinator
        self._task: asyncio.Task | None = None
        self._stopped = False
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._consecutive_failures = 0
        # сервер не принял токен: при следующем подключении берём свежий, а не текущий
        self._refresh_next = False

    def async_start(self) -> None:
        self._stopped = False
        self._task = self._hass.loop.create_task(self._run(), name="waviot_home_events_client")

    async def async_stop(self) -> None:
        self._stopped = True
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        if self._ws is not None and not self._ws.closed:
            await self._ws.close()

    async def _run(self) -> None:
        while not self._stopped:
            connected = await self._connect_once()
            if self._stopped:
                return

            if connected:
                # Соединение было установлено и разорвалось уже после (сеть/сервер) —
                # не штраф за постоянную проблему, сбрасываем бэкофф.
                self._consecutive_failures = 0
            else:
                self._consecutive_failures += 1

            delay = min(
                RECONNECT_DELAY_MIN * (2 ** min(self._consecutive_failures, 6)),
                RECONNECT_DELAY_MAX,
            )
            if self._consecutive_failures == _WARN_AFTER_CONSECUTIVE_FAILURES:
                _LOGGER.warning(
                    "events: не удаётся подключиться уже %d попыток подряд — "
                    "мгновенные события недоступны, работает только обычный опрос",
                    self._consecutive_failures,
                )
            await asyncio.sleep(delay)

    async def _connect_once(self) -> bool:
        """Возвращает True, если соединение было успешно установлено и токен принят —
        используется в _run, чтобы отличить "не смогли подключиться вообще" (растущий
        бэкофф) от "подключились, потом порвалось" (бэкофф сбрасывается)."""
        connected = False
        ws: aiohttp.ClientWebSocketResponse | None = None
        phase = "connect"
        try:
            session = async_get_clientsession(self._hass)
            ws = await asyncio.wait_for(
                session.ws_connect(_EVENTS_WS_URL, heartbeat=_WS_HEARTBEAT_SECONDS),
                timeout=_CONNECT_TIMEOUT_SECONDS,
            )
            self._ws = ws
            expires_at = await asyncio.wait_for(
                self._authorize(ws), timeout=_CONNECT_TIMEOUT_SECONDS
            )

            _LOGGER.debug("events: подключён")
            connected = True
            phase = "listen"
            await self._listen(ws, expires_at)
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            _LOGGER.debug(
                "events: %s не завершилось за %d сек, переподключаюсь",
                "подключение" if phase == "connect" else "ожидание",
                _CONNECT_TIMEOUT_SECONDS,
            )
            return connected
        except _Unauthorized:
            _LOGGER.debug("events: сервер не принял токен, переподключаюсь со свежим")
            return connected
        except Exception as err:  # noqa: BLE001 — обрыв сети не должен ронять интеграцию
            _LOGGER.debug("events: соединение прервано: %s", err)
            return connected
        finally:
            if ws is not None and not ws.closed:
                await ws.close()
        return connected

    async def _authorize(self, ws: aiohttp.ClientWebSocketResponse) -> float:
        """Шлёт токен и возвращает время его истечения, которое объявил сервер."""
        jwt = self._account.jwt
        expires_at = _jwt_expires_at(jwt)
        if (
            self._refresh_next
            or expires_at is None
            or expires_at - time.time() < _MIN_TOKEN_LIFETIME_SECONDS
        ):
            jwt = await self._account.async_refresh()
            self._refresh_next = False

        await ws.send_str(jwt)
        reply = await _receive_text(ws)
        if reply.startswith(_AUTHORIZED_PREFIX):
            return _parse_expiry(reply)
        # после Unauthorized сервер закрывает соединение, повторить на нём нельзя
        self._refresh_next = True
        raise _Unauthorized(reply)

    async def _listen(self, ws: aiohttp.ClientWebSocketResponse, expires_at: float) -> None:
        while True:
            timeout = max(
                expires_at - time.time() - _REAUTH_MARGIN_SECONDS, _MIN_REAUTH_INTERVAL_SECONDS
            )
            try:
                msg = await ws.receive(timeout=timeout)
            except TimeoutError:
                expires_at = await self._reauthorize(ws)
                continue

            if msg.type == aiohttp.WSMsgType.TEXT:
                if msg.data.startswith(_AUTHORIZED_PREFIX):
                    expires_at = _parse_expiry(msg.data)
                elif msg.data == _UNAUTHORIZED:
                    self._refresh_next = True
                    return
                else:
                    self._handle_frame(msg.data)
            elif msg.type in _CLOSED_TYPES:
                return

    async def _reauthorize(self, ws: aiohttp.ClientWebSocketResponse) -> float:
        """Шлёт свежий токен в том же соединении, пока старый не истёк."""
        jwt = self._account.jwt
        expires_at = _jwt_expires_at(jwt)
        if expires_at is None or expires_at - time.time() < _MIN_TOKEN_LIFETIME_SECONDS:
            jwt = await self._account.async_refresh()
            expires_at = _jwt_expires_at(jwt)
        await ws.send_str(jwt)
        return expires_at if expires_at is not None else time.time() + 300

    def _handle_frame(self, text: str) -> None:
        try:
            payload = json.loads(text)
        except ValueError:
            _LOGGER.debug("events: кадр не JSON")
            return
        if not isinstance(payload, dict):
            return
        _LOGGER.debug("events: получено %s", payload)
        self._handle_event(payload)

    def _handle_event(self, payload: dict[str, Any]) -> None:
        modem_id = payload.get("modem_id")
        kind = payload.get("kind")
        if modem_id is None or kind is None:
            return

        apply = self._APPLY_BY_KIND.get(kind)
        if apply is None:
            _LOGGER.debug("events: неизвестный kind=%s payload=%s", kind, payload)
            return
        apply(self, modem_id, payload)

    def _apply_leak(self, modem_id: str, payload: dict[str, Any]) -> None:
        if self._leak_coordinator is None:
            return
        value = payload.get("bool")
        if value is None:
            return
        data = dict(self._leak_coordinator.data or {})
        data[modem_id] = bool(value)
        self._leak_coordinator.async_set_updated_data(data)

    def _apply_relay(self, modem_id: str, payload: dict[str, Any]) -> None:
        value = payload.get("bool")
        if value is None:
            return
        self._update_coordinator_status(self._main_coordinator, modem_id, {"on": bool(value)})

    def _apply_charger_state(self, modem_id: str, payload: dict[str, Any]) -> None:
        if self._charging_coordinator is None:
            return
        try:
            state = int(payload.get("value"))
        except (TypeError, ValueError):
            return
        self._update_coordinator_status(
            self._charging_coordinator,
            modem_id,
            {
                "state": state,
                "on": state == EVSE_STATE_CHARGING,
                "cable_connected": state in (EVSE_STATE_WAITING_START, EVSE_STATE_CHARGING),
                "problem": state in EVSE_ERROR_STATES,
            },
        )

    def _apply_charger_power(self, modem_id: str, payload: dict[str, Any]) -> None:
        if self._charging_coordinator is None:
            return
        value = payload.get("value")
        if value is None:
            return
        field = _CHARGER_POWER_FIELD_BY_OBIS.get(payload.get("obis_code") or "")
        if field is None:
            return
        try:
            number = float(value)
        except (TypeError, ValueError):
            return
        self._update_coordinator_status(self._charging_coordinator, modem_id, {field: number})

    def _apply_charger_relay(self, modem_id: str, payload: dict[str, Any]) -> None:
        if self._charging_coordinator is None:
            return
        value = payload.get("bool")
        if value is None:
            return
        self._update_coordinator_status(self._charging_coordinator, modem_id, {"on": bool(value)})

    @staticmethod
    def _update_coordinator_status(coordinator: Any, modem_id: str, update: dict[str, Any]) -> None:
        data = dict(coordinator.data or {})
        current = dict(data.get(modem_id) or {})
        current.update(update)
        data[modem_id] = current
        coordinator.async_set_updated_data(data)

    _APPLY_BY_KIND: dict[str, Any] = {
        "leak": _apply_leak,
        "relay": _apply_relay,
        "charger_state": _apply_charger_state,
        "charger_power": _apply_charger_power,
        "charger_relay": _apply_charger_relay,
    }
