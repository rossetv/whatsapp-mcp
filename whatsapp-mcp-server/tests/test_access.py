"""The Access check, asked through the ASGI wrapper, with a key pair and a keys endpoint made for the test."""

import json
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

import access

TEAM = "team.example.com"
AUDIENCE = "audience-for-the-test"
OWNER = "owner@example.com"
SERVER = Path(__file__).parent.parent

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class _Certs(BaseHTTPRequestHandler):
    fetches = 0

    def do_GET(self):  # noqa: N802
        _Certs.fetches += 1
        key = {**json.loads(RSAAlgorithm.to_jwk(KEY.public_key())), "kid": "k1", "use": "sig", "alg": "RS256"}
        body = json.dumps({"keys": [key]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@pytest.fixture(scope="module")
def certs():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Certs)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/cdn-cgi/access/certs"
    server.shutdown()
    server.server_close()


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch):
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")


@pytest.fixture
def owners(tmp_path):
    file = tmp_path / "owners"
    file.write_text(f"{OWNER}\n")
    return file


@pytest.fixture
def check(certs, owners):
    return access.AccessCheck(TEAM, AUDIENCE, str(owners), certs_url=certs)


def token(key=KEY, algorithm="RS256", kid="k1", without=(), **claims):
    claims = {"iss": f"https://{TEAM}", "aud": [AUDIENCE], "exp": time.time() + 300, "email": OWNER, **claims}
    for name in without:
        del claims[name]
    return jwt.encode(claims, key, algorithm=algorithm, headers={"kid": kid})


async def answer(check, pass_: str | None) -> httpx.Response:
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"reached"})

    headers = {} if pass_ is None else {"Cf-Access-Jwt-Assertion": pass_}
    transport = httpx.ASGITransport(app=access.guarded(app, check))
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        return await client.post("/mcp", headers=headers)


async def test_a_good_pass_reaches_the_app(check):
    response = await answer(check, token(email="Owner@Example.COM"))
    assert (response.status_code, response.content) == (200, b"reached")


BAD_PASSES = {
    "no header": lambda: None,
    "not a token": lambda: "nonsense",
    "bad signature": lambda: token(key=OTHER_KEY),
    "other algorithm": lambda: token(algorithm="RS512"),
    "none algorithm": lambda: token(key=None, algorithm="none"),
    "other audience": lambda: token(aud=["another-app"]),
    "other issuer": lambda: token(iss="https://other.example.com"),
    "expired": lambda: token(exp=time.time() - 120),
    "no exp": lambda: token(without=("exp",)),
    "not an owner": lambda: token(email="guest@example.com"),
    "no email": lambda: token(without=("email",)),
    "unknown key id": lambda: token(kid="k2"),
}


@pytest.mark.parametrize("make", BAD_PASSES.values(), ids=BAD_PASSES)
async def test_anything_but_a_good_pass_gets_401_and_one_answer_for_all(check, make, caplog):
    pass_ = make()
    response = await answer(check, pass_)
    assert (response.status_code, response.content) == (401, b"Unauthorized")
    assert "refused" in caplog.text
    assert not pass_ or pass_ not in caplog.text


async def test_unreachable_keys_let_nobody_in(owners):
    check = access.AccessCheck(TEAM, AUDIENCE, str(owners), certs_url="http://127.0.0.1:1/certs")
    assert (await answer(check, token())).status_code == 401


def test_the_owners_file_is_read_again_when_it_changes(check, owners):
    good = token()
    assert check(good)
    owners.write_text("guest@example.com\n")
    assert not check(good)
    owners.write_text(f"\n{OWNER.upper()}\n")
    assert check(good)
    owners.write_text("")
    assert not check(good)
    owners.unlink()
    assert not check(good)


def test_made_up_key_ids_fetch_the_keys_once_a_minute(certs, owners):
    now = [1000.0]
    check = access.AccessCheck(TEAM, AUDIENCE, str(owners), certs_url=certs, clock=lambda: now[0])
    _Certs.fetches = 0
    for _ in range(3):
        assert not check(token(kid="made-up"))
    assert _Certs.fetches == 1
    now[0] += 61
    assert not check(token(kid="made-up"))
    assert _Certs.fetches == 2


def test_keys_are_not_used_after_an_hour_without_the_issuer(certs, owners):
    now = [1000.0]
    check = access.AccessCheck(TEAM, AUDIENCE, str(owners), certs_url=certs, clock=lambda: now[0])
    assert check(token())
    check._client.uri = "http://127.0.0.1:1/certs"
    now[0] += 3599
    assert check(token())
    now[0] += 2
    assert not check(token())


def test_a_failed_fetch_is_tried_again_on_the_next_request(certs, owners):
    check = access.AccessCheck(TEAM, AUDIENCE, str(owners), certs_url="http://127.0.0.1:1/certs", clock=lambda: 1000.0)
    assert not check(token())
    check._client.uri = certs
    assert check(token())


def test_no_setting_means_no_check():
    assert access.from_env({}) is None


@pytest.mark.parametrize("env", [dict.fromkeys(access.SETTINGS, ""), {"WHATSAPP_ACCESS_TEAM": " "}])
def test_a_setting_that_is_there_but_blank_is_refused(env):
    with pytest.raises(ValueError, match="WHATSAPP_ACCESS_TEAM.*missing or blank"):
        access.from_env(env)


@pytest.mark.parametrize("missing", access.SETTINGS)
def test_a_half_set_check_names_what_is_missing(missing):
    env = {name: "value" for name in access.SETTINGS if name != missing}
    with pytest.raises(ValueError, match=f"{missing} missing"):
        access.from_env(env)


def test_a_team_given_as_a_url_is_refused():
    env = dict(zip(access.SETTINGS, (f"https://{TEAM}", AUDIENCE, "owners")))
    with pytest.raises(ValueError, match="host name"):
        access.from_env(env)


@pytest.mark.parametrize(("transport", "starts"), [("http", False), ("sse", False), ("stdio", True)])
def test_a_half_set_check_stops_a_network_server_only(tmp_path, monkeypatch, transport, starts):
    for name in access.SETTINGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("WHATSAPP_ACCESS_TEAM", TEAM)
    monkeypatch.setenv("WHATSAPP_MCP_TRANSPORT", transport)
    monkeypatch.setenv("WHATSAPP_DB_PATH", str(tmp_path / "messages.db"))
    run = subprocess.run(
        [sys.executable, "main.py"], cwd=SERVER, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30
    )
    assert (run.returncode == 0) is starts, run.stderr
    assert ("WHATSAPP_ACCESS_AUDIENCE" in run.stderr) is not starts
