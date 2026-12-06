"""Tests for the API client."""

from collections.abc import AsyncGenerator
from datetime import timedelta

import aiohttp
import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.netzooe_eservice.api import (
    AUTH_URL,
    DASHBOARD_URL,
    REDIRECT_URI,
    TOKEN_URL,
    NetzOoeAuthError,
    NetzOoeClient,
    NetzOoeConnectionError,
)
from homeassistant.core import HomeAssistant

ACTION_URL = "https://login.netzooe.at/realms/ng/login-actions/authenticate"
LOGIN_PAGE = (
    '<script>const kcContext = {"url": {"loginAction": '
    '"https:\\/\\/login.netzooe.at\\/realms\\/ng\\/login-actions\\/authenticate?session_code=abc"}};</script>'
)
ERROR_PAGE = LOGIN_PAGE.replace(
    "}};", '}, "message": {"summary": "Ung\\u00fcltiger Benutzername oder Passwort.", "type": "error"}};'
)
TOKENS = {"access_token": "access", "refresh_token": "refresh", "expires_in": 300}


def mock_login(aioclient_mock: AiohttpClientMocker, tokens: dict | None = None) -> None:
    aioclient_mock.get(AUTH_URL, text=LOGIN_PAGE)
    aioclient_mock.post(ACTION_URL, status=302, headers={"Location": f"{REDIRECT_URI}#state=s&code=thecode"})
    aioclient_mock.post(TOKEN_URL, json=tokens or TOKENS)


def calls(aioclient_mock: AiohttpClientMocker, url: str) -> list:
    return [call for call in aioclient_mock.mock_calls if str(call[1]).split("?")[0] == url]


@pytest.fixture
async def client(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> AsyncGenerator[NetzOoeClient]:
    session = aioclient_mock.create_session(hass.loop)
    yield NetzOoeClient(session, "u@example.com", "p")
    await session.close()


async def test_login_and_bearer(client: NetzOoeClient, aioclient_mock: AiohttpClientMocker) -> None:
    mock_login(aioclient_mock)
    aioclient_mock.get(DASHBOARD_URL, json={"ok": True})
    assert await client.get_dashboard() == {"ok": True}

    assert calls(aioclient_mock, ACTION_URL)[0][2] == {
        "username": "u@example.com",
        "password": "p",
        "credentialId": "",
    }
    token = calls(aioclient_mock, TOKEN_URL)[0][2]
    assert token["grant_type"] == "authorization_code"
    assert token["code"] == "thecode"
    assert token["code_verifier"]
    assert calls(aioclient_mock, DASHBOARD_URL)[0][3]["Authorization"] == "Bearer access"


async def test_login_rejected(client: NetzOoeClient, aioclient_mock: AiohttpClientMocker) -> None:
    aioclient_mock.get(AUTH_URL, text=LOGIN_PAGE)
    aioclient_mock.post(ACTION_URL, text=ERROR_PAGE)
    with pytest.raises(NetzOoeAuthError, match="Ungültiger Benutzername"):
        await client.login()


@pytest.mark.parametrize(("status", "text"), [(503, ""), (200, "<html>maintenance</html>")])
async def test_login_page_errors(
    client: NetzOoeClient, aioclient_mock: AiohttpClientMocker, status: int, text: str
) -> None:
    aioclient_mock.get(AUTH_URL, status=status, text=text)
    with pytest.raises(NetzOoeConnectionError):
        await client.login()


@pytest.mark.parametrize(("status", "error"), [(400, NetzOoeAuthError), (502, NetzOoeConnectionError)])
async def test_token_errors(
    client: NetzOoeClient, aioclient_mock: AiohttpClientMocker, status: int, error: type[Exception]
) -> None:
    aioclient_mock.get(AUTH_URL, text=LOGIN_PAGE)
    aioclient_mock.post(ACTION_URL, status=302, headers={"Location": f"{REDIRECT_URI}#code=c"})
    aioclient_mock.post(TOKEN_URL, status=status)
    with pytest.raises(error):
        await client.login()


async def test_expired_token_is_refreshed(
    client: NetzOoeClient, aioclient_mock: AiohttpClientMocker, freezer
) -> None:
    mock_login(aioclient_mock)
    aioclient_mock.get(DASHBOARD_URL, json={})
    await client.get_dashboard()
    freezer.tick(timedelta(minutes=10))
    await client.get_dashboard()

    tokens = calls(aioclient_mock, TOKEN_URL)
    assert [call[2]["grant_type"] for call in tokens] == ["authorization_code", "refresh_token"]
    assert tokens[1][2]["refresh_token"] == "refresh"
    assert len(calls(aioclient_mock, AUTH_URL)) == 1


async def test_unauthorized_relogs_once(client: NetzOoeClient, aioclient_mock: AiohttpClientMocker) -> None:
    mock_login(aioclient_mock)
    aioclient_mock.get(DASHBOARD_URL, status=401)
    with pytest.raises(NetzOoeConnectionError):
        await client.get_dashboard()
    assert len(calls(aioclient_mock, AUTH_URL)) == 2


async def test_network_error(client: NetzOoeClient, aioclient_mock: AiohttpClientMocker) -> None:
    mock_login(aioclient_mock)
    aioclient_mock.get(DASHBOARD_URL, exc=aiohttp.ClientConnectionError())
    with pytest.raises(NetzOoeConnectionError):
        await client.get_dashboard()
