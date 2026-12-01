"""«Реле на время»: число длительности и кнопки включить/выключить на срок."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.waviot_home.api import WaviotApiError, WaviotClient
from custom_components.waviot_home.button import (
    RELAY_TIMER_REFRESH_DELAY,
    WaviotRelayTimerButton,
)
from custom_components.waviot_home.device import WaviotDeviceInfo
from custom_components.waviot_home.number import (
    RELAY_TIMER_DEFAULT_MINUTES,
    RELAY_TIMER_MAX_MINUTES,
    WaviotRelayTimerNumber,
)

DEVICE = WaviotDeviceInfo.from_api({"modem_id": "123", "hw_type": "phobos3_wa_stm"})


def _button(turn_on: bool, minutes: str | None = "10", failure: Exception | None = None):
    async def _call(func):
        return await func("jwt")

    client = MagicMock()
    client.set_power_with_timer = AsyncMock(side_effect=failure)
    account = MagicMock()
    account.async_call = AsyncMock(side_effect=_call)
    coordinator = MagicMock()
    coordinator.async_request_refresh = AsyncMock()
    button = WaviotRelayTimerButton(coordinator, client, account, DEVICE, turn_on)
    button.hass = MagicMock()
    button.hass.states.get.return_value = None if minutes is None else SimpleNamespace(state=minutes)
    return button, client, coordinator


async def test_off_button_sends_duration_in_seconds_and_refreshes():
    button, client, coordinator = _button(False, "15")
    registry = MagicMock()
    registry.async_get_entity_id.return_value = "number.relay_timer"
    with patch("custom_components.waviot_home.button.er.async_get", return_value=registry), patch(
        "custom_components.waviot_home.button.async_call_later"
    ) as later:
        await button.async_press()
    client.set_power_with_timer.assert_awaited_once_with("123", "jwt", False, 900)
    coordinator.async_request_refresh.assert_awaited_once()
    # координатор узнаёт о таймере, чтобы после его конца не считать команду состоянием реле
    coordinator.start_relay_timer.assert_called_once_with("123", 900)
    # опрос после возврата реле: по окончании таймера и с запасом
    assert later.call_args.args[1] == 900 + RELAY_TIMER_REFRESH_DELAY
    registry.async_get_entity_id.assert_called_with("number", "waviot_home", "123_relay_timer_minutes")


async def test_on_button_turns_relay_on():
    button, client, _ = _button(True, "1")
    registry = MagicMock()
    registry.async_get_entity_id.return_value = "number.relay_timer"
    with patch("custom_components.waviot_home.button.er.async_get", return_value=registry), patch(
        "custom_components.waviot_home.button.async_call_later"
    ):
        await button.async_press()
    client.set_power_with_timer.assert_awaited_once_with("123", "jwt", True, 60)


@pytest.mark.parametrize("minutes", [None, "unknown", "unavailable", "0", "-5"])
async def test_press_without_valid_duration_is_refused_and_sends_nothing(minutes):
    button, client, _ = _button(False, minutes)
    registry = MagicMock()
    registry.async_get_entity_id.return_value = "number.relay_timer"
    with patch("custom_components.waviot_home.button.er.async_get", return_value=registry):
        with pytest.raises(ServiceValidationError):
            await button.async_press()
    client.set_power_with_timer.assert_not_called()


async def test_failure_raises_and_does_not_schedule_refresh():
    button, _, coordinator = _button(False, "5", failure=WaviotApiError(500, "x"))
    registry = MagicMock()
    registry.async_get_entity_id.return_value = "number.relay_timer"
    with patch("custom_components.waviot_home.button.er.async_get", return_value=registry), patch(
        "custom_components.waviot_home.button.async_call_later"
    ) as later:
        with pytest.raises(HomeAssistantError):
            await button.async_press()
    later.assert_not_called()
    coordinator.async_request_refresh.assert_not_called()


def test_buttons_have_distinct_unique_ids_and_group_names():
    on, _, _ = _button(True)
    off, _, _ = _button(False)
    assert on.unique_id != off.unique_id
    # по алфавиту кнопки идут рядом с числом: «…: включить» < «…: выключить» < «…: длительность»
    number = WaviotRelayTimerNumber(DEVICE)
    assert on.name < off.name < number.name
    assert all(e.entity_category == "config" for e in (on, off, number))


# --- число ---------------------------------------------------------------------------------

def test_number_has_default_and_bounds():
    number = WaviotRelayTimerNumber(DEVICE)
    assert number.native_value == RELAY_TIMER_DEFAULT_MINUTES
    assert number.native_min_value == 1
    assert number.native_max_value == RELAY_TIMER_MAX_MINUTES == 1440  # 86400 с — предел прибора
    assert number.unique_id == "123_relay_timer_minutes"


async def test_number_stores_value_and_restores_it_after_restart():
    number = WaviotRelayTimerNumber(DEVICE)
    number.hass = MagicMock()
    number.async_write_ha_state = MagicMock()
    await number.async_set_native_value(45)
    assert number.native_value == 45

    restored = WaviotRelayTimerNumber(DEVICE)
    restored.async_get_last_number_data = AsyncMock(return_value=SimpleNamespace(native_value=45.0))
    with patch(
        "homeassistant.components.number.RestoreNumber.async_added_to_hass", new=AsyncMock()
    ):
        await restored.async_added_to_hass()
    assert restored.native_value == 45.0


# --- API -----------------------------------------------------------------------------------

async def test_set_power_with_timer_puts_duration_into_timer0_payload():
    client = WaviotClient(MagicMock())
    client._send_downlink = AsyncMock(return_value="1")
    client._wait_downlink_executed = AsyncMock()
    await client.set_power_with_timer("123", "jwt", False, 90)
    body = client._send_downlink.await_args.args[2]
    assert body["cmd"] == "timer0"
    assert (body["data"]["action"], body["data"]["duration"]) == (3, 90)


async def test_set_power_with_timer_default_duration_is_zero():
    client = WaviotClient(MagicMock())
    client._send_downlink = AsyncMock(return_value="1")
    client._wait_downlink_executed = AsyncMock()
    await client.set_power_with_timer("123", "jwt", True)
    assert client._send_downlink.await_args.args[2]["data"]["duration"] == 0


async def test_negative_duration_is_rejected():
    with pytest.raises(ValueError):
        await WaviotClient(MagicMock()).set_power_with_timer("123", "jwt", True, -1)


@pytest.mark.parametrize(
    "failure", [aiohttp.ClientConnectionError("down"), TimeoutError()], ids=lambda e: type(e).__name__
)
async def test_network_failure_gives_clean_error_and_no_refresh(failure):
    button, _, coordinator = _button(False, "1", failure=failure)
    registry = MagicMock()
    registry.async_get_entity_id.return_value = "number.relay_timer"
    with patch("custom_components.waviot_home.button.er.async_get", return_value=registry), patch(
        "custom_components.waviot_home.button.async_call_later"
    ) as later:
        with pytest.raises(HomeAssistantError):
            await button.async_press()
    coordinator.async_request_refresh.assert_not_awaited()
    later.assert_not_called()
