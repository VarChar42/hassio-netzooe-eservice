"""Async client for the NetzOÖ eService portal."""

from __future__ import annotations

import base64
from datetime import date
import hashlib
import json
import re
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import aiohttp

BASE_URL = "https://eservice.netzooe.at/service"
DASHBOARD_URL = f"{BASE_URL}/v1.0/dashboard"
POD_DETAIL_URL = f"{BASE_URL}/v1.0/dashboard/podDetail"
PROFILE_URL = f"{BASE_URL}/v1.0/consumptions/profile/active"
MESSAGES_URL = f"{BASE_URL}/partner-messages"

OIDC_URL = "https://login.netzooe.at/realms/ng/protocol/openid-connect"
AUTH_URL = f"{OIDC_URL}/auth"
TOKEN_URL = f"{OIDC_URL}/token"
CLIENT_ID = "e-portal"
REDIRECT_URI = "https://eservice.netzooe.at/app/portal/dashboard"

PROFILE_CONSUMPTION = "ACTIVE_CURRENT"
PROFILE_EC_OWN_COVERAGE = "ENERGY_COMMUNITY_OWN_COVERAGE"
PROFILE_EC_CONSUMPTION = "ENERGY_COMMUNITY_CONSUMPTION_PER_CONTRIBUTION_FACTOR"

TIMEOUT = aiohttp.ClientTimeout(total=30)
HEADERS = {"client-id": "netzonline"}
TOKEN_MARGIN = 30

LOGIN_ACTION = re.compile(r'"loginAction":\s*"((?:[^"\\]|\\.)+)"')
LOGIN_ERROR = re.compile(r'"message":\s*\{[^}]*"summary":\s*"((?:[^"\\]|\\.)*)"')


class NetzOoeError(Exception):
    """Base error."""


class NetzOoeAuthError(NetzOoeError):
    """Credentials rejected."""


class NetzOoeConnectionError(NetzOoeError):
    """Portal unreachable or returned an unexpected response."""


class NetzOoeClient:
    """Keycloak (authorization code + PKCE) client; API calls carry a bearer token."""

    def __init__(self, session: aiohttp.ClientSession, username: str, password: str) -> None:
        self._session = session
        self._username = username
        self._password = password
        self._access_token: str | None = None
        self._refresh_token: str | None = None
        self._expires_at = 0.0

    async def login(self) -> None:
        self._session.cookie_jar.clear()
        self._access_token = self._refresh_token = None
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        params = {
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "response_mode": "fragment",
            "scope": "openid",
            "state": secrets.token_urlsafe(16),
            "nonce": secrets.token_urlsafe(16),
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        try:
            async with self._session.get(AUTH_URL, params=params, timeout=TIMEOUT) as resp:
                if resp.status != 200:
                    raise NetzOoeConnectionError(f"Login page returned HTTP {resp.status}")
                action = LOGIN_ACTION.search(await resp.text())
            if not action:
                raise NetzOoeConnectionError("Login form not found")
            async with self._session.post(
                json.loads(f'"{action.group(1)}"'),
                data={"username": self._username, "password": self._password, "credentialId": ""},
                allow_redirects=False,
                timeout=TIMEOUT,
            ) as resp:
                location = resp.headers.get("Location", "")
                if resp.status not in (301, 302, 303):
                    error = LOGIN_ERROR.search(await resp.text())
                    raise NetzOoeAuthError(json.loads(f'"{error.group(1)}"') if error else "Login rejected")
            code = parse_qs(urlsplit(location).fragment).get("code")
            if not code:
                raise NetzOoeAuthError("Login did not return an authorization code")
            await self._token_request(
                {
                    "grant_type": "authorization_code",
                    "code": code[0],
                    "redirect_uri": REDIRECT_URI,
                    "code_verifier": verifier,
                }
            )
        except (aiohttp.ClientError, TimeoutError, ValueError, KeyError) as err:
            raise NetzOoeConnectionError(f"Login failed: {err}") from err

    async def _token_request(self, data: dict[str, str]) -> None:
        async with self._session.post(
            TOKEN_URL, data={"client_id": CLIENT_ID, **data}, timeout=TIMEOUT
        ) as resp:
            if resp.status in (400, 401):
                raise NetzOoeAuthError(f"Token request rejected (HTTP {resp.status})")
            if resp.status != 200:
                raise NetzOoeConnectionError(f"Token request returned HTTP {resp.status}")
            tokens = await resp.json(content_type=None)
        self._access_token = tokens["access_token"]
        self._refresh_token = tokens.get("refresh_token")
        self._expires_at = time.monotonic() + tokens.get("expires_in", 60) - TOKEN_MARGIN

    async def _ensure_token(self) -> None:
        if self._access_token and time.monotonic() < self._expires_at:
            return
        if self._refresh_token:
            try:
                await self._token_request(
                    {"grant_type": "refresh_token", "refresh_token": self._refresh_token}
                )
            except NetzOoeAuthError:
                pass
            except (aiohttp.ClientError, TimeoutError, ValueError, KeyError) as err:
                raise NetzOoeConnectionError(f"Token refresh failed: {err}") from err
            else:
                return
        await self.login()

    def _xsrf_token(self) -> str | None:
        for cookie in self._session.cookie_jar:
            if cookie.key == "XSRF-TOKEN":
                return cookie.value
        return None

    async def _request(self, method: str, url: str, payload: Any = None, *, retry: bool = True) -> Any:
        await self._ensure_token()
        headers = {**HEADERS, "Authorization": f"Bearer {self._access_token}"}
        if method == "POST":
            if not self._xsrf_token():
                await self._request("GET", DASHBOARD_URL, retry=False)
            headers["X-XSRF-TOKEN"] = self._xsrf_token() or ""
        try:
            async with self._session.request(
                method, url, json=payload, headers=headers, timeout=TIMEOUT
            ) as resp:
                if resp.status == 401 and retry:
                    self._access_token = self._refresh_token = None
                    return await self._request(method, url, payload, retry=False)
                if resp.status != 200:
                    raise NetzOoeConnectionError(f"{method} {url} returned HTTP {resp.status}")
                return await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise NetzOoeConnectionError(f"{method} {url} failed: {err}") from err

    async def get_dashboard(self) -> dict[str, Any]:
        return await self._request("GET", DASHBOARD_URL)

    async def get_messages(self) -> dict[str, Any]:
        return await self._request("GET", MESSAGES_URL)

    async def get_pod_detail(self, pod: str) -> dict[str, Any]:
        return await self._request("GET", f"{POD_DETAIL_URL}/{pod}")

    async def get_profile(
        self,
        account: str,
        mpan: str,
        profile_type: str,
        start: date,
        end: date,
        energy_community_id: str | None = None,
    ) -> list[dict[str, Any]]:
        pod: dict[str, Any] = {
            "contractAccountNumber": account,
            "meterPointAdministrationNumber": mpan,
            "type": profile_type,
            "timerange": {"from": start.isoformat(), "to": end.isoformat()},
            "bestAvailableGranularity": "DAY",
        }
        if energy_community_id:
            pod["energyCommunityId"] = energy_community_id
        return await self._request("POST", PROFILE_URL, {"dimension": "ENERGY", "pods": [pod]})
