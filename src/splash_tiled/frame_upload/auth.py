"""Log in to Tiled as a service account, with the client credentials grant."""

import logging
import threading
import time
from collections.abc import Generator

import httpx2

logger = logging.getLogger(__name__)

RENEW_BEFORE_EXPIRY_SECONDS = 30.0


class TokenError(Exception):
    """The identity provider did not issue a token."""


class ClientCredentialsAuth(httpx2.Auth):
    """Send a short-lived access token with every request, renewing it as needed.

    Pass it to ``tiled.client.from_uri(uri, auth=...)``. The Tiled server must
    use ``ProxiedOIDCAuthenticator`` with the same identity provider.
    """

    def __init__(
        self, token_url: str, client_id: str, client_secret: str, scope: str = ""
    ) -> None:
        self._token_url = token_url
        self._form = {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
            **({"scope": scope} if scope else {}),
        }
        self._token = ""
        self._renew_at = 0.0
        self._lock = threading.Lock()

    def sync_auth_flow(
        self, request: httpx2.Request
    ) -> Generator[httpx2.Request, httpx2.Response, None]:
        token = yield from self._current_token()
        request.headers["Authorization"] = f"Bearer {token}"
        response = yield request
        if response.status_code == httpx2.codes.UNAUTHORIZED:
            # The token may have been revoked, or the signing keys changed.
            token = yield from self._current_token(rejected=token)
            request.headers["Authorization"] = f"Bearer {token}"
            yield request

    def _current_token(
        self, rejected: str | None = None
    ) -> Generator[httpx2.Request, httpx2.Response, str]:
        with self._lock:
            if self._token == rejected or time.monotonic() >= self._renew_at:
                requested_at = time.monotonic()
                response = yield httpx2.Request(
                    "POST", self._token_url, data=self._form
                )
                response.read()
                self._store(response, requested_at)
            return self._token

    def _store(self, response: httpx2.Response, requested_at: float) -> None:
        try:
            body = response.json()
        except ValueError:
            body = {}
        if response.status_code != httpx2.codes.OK or "access_token" not in body:
            # Include only the standard error fields, never the request.
            raise TokenError(
                f"{self._token_url} returned {response.status_code}: "
                f"{body.get('error')} {body.get('error_description', '')}".rstrip()
            )
        lifetime = float(body.get("expires_in", 60))
        margin = min(RENEW_BEFORE_EXPIRY_SECONDS, lifetime / 2)
        self._token = body["access_token"]
        self._renew_at = requested_at + lifetime - margin
        logger.debug("New access token, valid for %g s", lifetime)
