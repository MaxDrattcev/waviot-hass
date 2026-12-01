"""WaviotAccount: параллельные запросы с протухшим токеном обновляют его один раз."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

from custom_components.waviot_home.account import WaviotAccount
from custom_components.waviot_home.api import WaviotApiError, WaviotTokens
from custom_components.waviot_home.const import CONF_JWT, CONF_REFRESH_TOKEN


def _account() -> tuple[WaviotAccount, MagicMock]:
    entry = MagicMock()
    entry.data = {CONF_JWT: "old", CONF_REFRESH_TOKEN: "r1"}
    client = MagicMock()
    client.refresh_tokens = AsyncMock(return_value=WaviotTokens(jwt="new", refresh="r2"))
    return WaviotAccount(MagicMock(), entry, client), client


async def test_concurrent_401_refreshes_token_once():
    account, client = _account()
    both_got_401 = asyncio.Barrier(2)

    async def call(jwt: str) -> str:
        if jwt == "old":
            await both_got_401.wait()  # оба запроса получают 401 одновременно
            raise WaviotApiError(401, "expired")
        return jwt

    results = await asyncio.gather(account.async_call(call), account.async_call(call))

    assert results == ["new", "new"]
    client.refresh_tokens.assert_awaited_once()


async def test_non_401_error_is_not_retried():
    account, client = _account()
    call = AsyncMock(side_effect=WaviotApiError(500, "boom"))
    try:
        await account.async_call(call)
    except WaviotApiError as err:
        assert err.status == 500
    call.assert_awaited_once()
    client.refresh_tokens.assert_not_awaited()
