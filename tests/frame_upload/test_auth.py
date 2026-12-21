"""Client credentials login, against a stand-in for Keycloak."""

import asyncio
import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl

import httpx2
import jwt
import numpy as np
import pytest
import typer
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy.ext.asyncio import create_async_engine
from tiled.access_control.access_tags import update_access_tags_tables
from tiled.client import from_uri
from tiled.server.app import build_app_from_config

from splash_tiled.frame_upload.auth import ClientCredentialsAuth, TokenError
from splash_tiled.frame_upload.queue import DocumentQueue
from splash_tiled.frame_upload.uploader import (
    Uploader,
    is_temporary,
    service_account_auth,
)

ESAF_TAG = "SB-00001-001-raw"
TOKEN_URL = "https://idp.test/token"
SCOPES = ["read:metadata", "read:data", "write:metadata", "write:data", "create:node"]


class FakeServers:
    """An identity provider and a resource server behind one mock transport."""

    def __init__(self, expires_in=300):
        self.expires_in = expires_in
        self.forms = []
        self.revoked = set()
        self.token_response = None

    def __call__(self, request):
        if str(request.url) == TOKEN_URL:
            self.forms.append(dict(parse_qsl(request.content.decode())))
            return self.token_response or httpx2.Response(
                200,
                json={
                    "access_token": f"token{len(self.forms)}",
                    "expires_in": self.expires_in,
                },
            )
        token = request.headers["Authorization"].removeprefix("Bearer ")
        return httpx2.Response(401 if token in self.revoked else 200, text=token)

    def client(self, **kwargs):
        auth = ClientCredentialsAuth(TOKEN_URL, "uploader", "s3cret", **kwargs)
        return httpx2.Client(auth=auth, transport=httpx2.MockTransport(self))


def test_token_is_reused_until_shortly_before_expiry(monkeypatch):
    servers = FakeServers(expires_in=300)
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    client = servers.client(scope="write:data")
    used = []
    for now[0] in (1000.0, 1269.0, 1271.0):
        used.append(client.get("https://tiled.test/").text)
    assert used == ["token1", "token1", "token2"]
    assert servers.forms[0] == {
        "grant_type": "client_credentials",
        "client_id": "uploader",
        "client_secret": "s3cret",
        "scope": "write:data",
    }


def test_rejected_token_is_replaced_once():
    servers = FakeServers()
    client = servers.client()
    client.get("https://tiled.test/")
    servers.revoked = {"token1"}
    assert client.put("https://tiled.test/", content=b"frame").text == "token2"
    servers.revoked = {"token2", "token3"}
    assert client.get("https://tiled.test/").status_code == 401
    assert len(servers.forms) == 3


@pytest.mark.parametrize(
    "response",
    [
        httpx2.Response(400, json={"error": "invalid_client"}),
        httpx2.Response(503, text="<html>down</html>"),
    ],
)
def test_token_failure_is_temporary_and_recovers(response):
    servers = FakeServers()
    servers.token_response = response
    client = servers.client()
    with pytest.raises(TokenError) as caught:
        client.get("https://tiled.test/")
    assert is_temporary(caught.value)
    assert "s3cret" not in str(caught.value)
    servers.token_response = None
    assert client.get("https://tiled.test/").status_code == 200


def test_settings(monkeypatch):
    for name in ("TILED_API_KEY", "TILED_OIDC_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    assert service_account_auth("", "", "") is None
    with pytest.raises(typer.BadParameter, match="TILED_OIDC_CLIENT_SECRET"):
        service_account_auth(TOKEN_URL, "uploader", "")
    monkeypatch.setenv("TILED_OIDC_CLIENT_SECRET", "s3cret")
    assert service_account_auth(TOKEN_URL, "uploader", "") is not None
    monkeypatch.setenv("TILED_API_KEY", "abc")
    with pytest.raises(typer.BadParameter, match="Unset one"):
        service_account_auth(TOKEN_URL, "uploader", "")


@pytest.fixture
def keycloak():
    """Issue signed tokens that last two seconds."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid="k", alg="RS256", use="sig")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, body):
            content = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self):
            if self.path == "/certs":
                self.reply({"keys": [jwk]})
                return
            url = self.server.url
            self.reply(
                {
                    "issuer": url,
                    "jwks_uri": f"{url}/certs",
                    "token_endpoint": f"{url}/token",
                    "authorization_endpoint": f"{url}/auth",
                    "device_authorization_endpoint": f"{url}/device",
                    "end_session_endpoint": f"{url}/logout",
                    "id_token_signing_alg_values_supported": ["RS256"],
                }
            )

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.server.issued += 1
            now = int(time.time())
            claims = {
                "iss": self.server.url,
                "aud": "tiled",
                "sub": self.server.sub,
                "scope": " ".join(SCOPES),
                "iat": now,
                "exp": now + 2,
            }
            token = jwt.encode(claims, key, "RS256", headers={"kid": "k"})
            self.reply({"access_token": token, "expires_in": 2})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.url = f"http://127.0.0.1:{server.server_port}"
    server.sub = str(uuid.uuid4())
    server.issued = 0
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


async def define_tag(catalog, account):
    """Let ``account`` apply ESAF_TAG and write to what is tagged with it."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{catalog}")
    await update_access_tags_tables(
        engine, {ESAF_TAG: {account: SCOPES}}, {ESAF_TAG: [account]}, set()
    )
    await engine.dispose()


@pytest.fixture
def tiled_uri(tmp_path, keycloak):
    """A Tiled server that trusts ``keycloak`` and enforces access tags."""
    config = {
        "authentication": {
            "secret_keys": ["x" * 32],
            "providers": [
                {
                    "provider": "keycloak",
                    "authenticator": "tiled.authenticators:ProxiedOIDCAuthenticator",
                    "args": {
                        "audience": "tiled",
                        "client_id": "tiled",
                        "device_flow_client_id": "tiled-cli",
                        "well_known_uri": f"{keycloak.url}/.well-known",
                        "scopes": SCOPES,
                    },
                }
            ],
        },
        "access_control": {
            "access_policy": "tiled.access_control.access_policies:TagBasedAccessPolicy",
            "args": {
                "provider": "keycloak",
                "access_tags_parser": "tiled.access_control.access_tags:AccessTagsParser",
            },
        },
        "database": {
            "uri": f"sqlite:///{tmp_path}/auth.db",
            "init_if_not_exists": True,
        },
        "catalog": {
            "uri": f"sqlite:///{tmp_path}/catalog.db",
            "init_if_not_exists": True,
            "writable_storage": [
                str(tmp_path / "store"),
                f"sqlite:///{tmp_path}/tables.db",
            ],
            "top_level_access_tags": [f"user:{keycloak.sub}"],
        },
    }
    app = build_app_from_config(config)
    server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started:
        assert thread.is_alive() and time.monotonic() < deadline
        time.sleep(0.05)
    asyncio.run(define_tag(tmp_path / "catalog.db", keycloak.sub))
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(10)


def test_scan_outlives_its_tokens(tmp_path, keycloak, tiled_uri, monkeypatch):
    from splash_tiled.frame_upload import QueueCallback
    from tests.frame_upload.test_frame_upload import FRAMES, documents, write_file

    monkeypatch.delenv("TILED_API_KEY", raising=False)
    auth = ClientCredentialsAuth(f"{keycloak.url}/token", "uploader", "s3cret")
    client = from_uri(tiled_uri, auth=auth)
    callback = QueueCallback(tmp_path / "queue.db")
    docs = list(documents([write_file(tmp_path / "scan.h5", FRAMES)]))
    docs[0][1]["esaf_tag"] = ESAF_TAG
    for doc in docs:
        callback(*doc)
    queue = DocumentQueue(tmp_path / "queue.db")
    uploader = Uploader(queue, client, access_tags_field="esaf_tag")
    while (item := queue.next_pending()) is not None:
        if item.name == "event":
            time.sleep(1.1)
        assert uploader.step()
    assert queue.failed() == []
    assert keycloak.issued >= 5
    image = client[docs[0][1]["uid"]]["primary"]["image"]
    np.testing.assert_array_equal(image.read(), FRAMES)
    assert list(image.item["attributes"]["access_tags"]) == [ESAF_TAG]
