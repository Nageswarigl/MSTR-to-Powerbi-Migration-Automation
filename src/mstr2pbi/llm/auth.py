"""OpenID client-credentials auth against the Digital.ai identity server."""
from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence

import requests

from mstr2pbi.config import LlmSettings

DEFAULT_EXPIRES_IN = 300.0
REFRESH_MARGIN = 60.0


class AuthTokenError(RuntimeError):
    """Access token could not be retrieved."""


class OpenIDConfigError(RuntimeError):
    """OpenID discovery document could not be retrieved."""


def _transient(exc: Exception) -> bool:
    if isinstance(exc, requests.exceptions.HTTPError):
        code = exc.response.status_code if exc.response is not None else 0
        return code == 429 or code >= 500
    return isinstance(exc, (requests.exceptions.Timeout, requests.exceptions.ConnectionError))


def _get_json(method: str, url: str, err: type[Exception], what: str, timeout: float,
              max_retries: int = 0, sleep: Callable[[float], None] = time.sleep, **kw) -> dict:
    # Messages never include request bodies, headers, URLs or response bodies.
    # Only transient failures (429, 5xx, timeout, connection) are retried.
    attempt = 0
    while True:
        try:
            resp = requests.request(method, url, timeout=timeout, **kw)
            resp.raise_for_status()
            data = resp.json()
            break
        except requests.exceptions.RequestException as exc:
            if _transient(exc) and attempt < max_retries:
                sleep(min(0.5 * 2 ** attempt, 8.0))
                attempt += 1
                continue
            if isinstance(exc, requests.exceptions.Timeout):
                raise err(f"Timed out while requesting {what}") from None
            if isinstance(exc, requests.exceptions.HTTPError):
                code = exc.response.status_code if exc.response is not None else "unknown"
                raise err(f"{what} request failed with HTTP status {code}") from None
            raise err(f"{what} request failed") from None
        except ValueError:
            raise err(f"{what} response is not valid JSON") from None
    if not isinstance(data, dict):
        raise err(f"{what} response has an unexpected format")
    return data


def get_bearer_token(
    realm: str,
    client_id: str,
    client_secret: str,
    platform_url: str,
    scopes: Sequence[str],
    timeout: float,
    now: Callable[[], float] = time.time,
    max_retries: int = 0,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[str, float]:
    """Return (access_token, expires_at epoch seconds)."""
    if not (realm and client_id and client_secret and platform_url):
        raise ValueError("realm, client_id, client_secret and platform_url are required")
    disc_url = f"{platform_url.rstrip('/')}/identity/accounts/{realm}/.well-known/openid-configuration/"
    cfg = _get_json("GET", disc_url, OpenIDConfigError, "OpenID configuration", timeout,
                    max_retries, sleep, headers={"accept": "application/json"})
    endpoint = cfg.get("token_endpoint")
    if not isinstance(endpoint, str) or not endpoint:
        raise AuthTokenError("OpenID configuration is missing a valid token_endpoint")
    payload = {
        "grant_type": "client_credentials",
        "client_id": client_id,
        "client_secret": client_secret,
        "scope": " ".join(s.strip() for s in scopes if s and s.strip()),
    }
    started = now()
    body = _get_json("POST", endpoint, AuthTokenError, "Identity server token", timeout,
                     max_retries, sleep, data=payload)
    token = body.get("access_token")
    if not isinstance(token, str) or not token:
        raise AuthTokenError("Identity server token response is missing a valid access_token")
    try:
        expires_in = float(body.get("expires_in", DEFAULT_EXPIRES_IN))
    except (TypeError, ValueError):
        expires_in = DEFAULT_EXPIRES_IN
    return token, started + expires_in


class TokenProvider:
    """Caches the bearer token and re-fetches it when within 60 s of expiry."""

    def __init__(self, settings: LlmSettings, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep):
        self._s = settings
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._token: str | None = None
        self._expires_at = 0.0

    def token(self) -> str:
        with self._lock:
            if self._token is None or self._clock() >= self._expires_at - REFRESH_MARGIN:
                s = self._s
                if not s.platform_login_secret or not s.platform_login_id:
                    raise AuthTokenError(
                        "LLM credentials missing: set PLATFORM_LOGIN_ID and PLATFORM_LOGIN_SECRET")
                self._token, self._expires_at = get_bearer_token(
                    s.realm, s.platform_login_id, s.platform_login_secret.get_secret_value(),
                    s.platform_url or "", s.scopes, s.timeout_seconds, now=self._clock,
                    max_retries=s.max_retries, sleep=self._sleep)
            return self._token
