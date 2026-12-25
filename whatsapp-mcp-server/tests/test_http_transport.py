"""The http transport as it really runs: main.py in a process of its own, asked over HTTP."""

import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from mcp.server.mcpserver import MCPServer

import main

HEADERS = {"Accept": "application/json, text/event-stream"}


class _Bridge(BaseHTTPRequestHandler):
    """Answers a send only once two are there, with an id made from its text, and holds a download until told."""

    two_sends = threading.Barrier(2)
    downloading = threading.Event()
    end_the_download = threading.Event()
    downloads_now: list[str] = []
    most_downloads_at_once = 0

    def do_POST(self):  # noqa: N802
        asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/api/download":
            self.downloads_now.append(asked["message_id"])
            _Bridge.most_downloads_at_once = max(self.most_downloads_at_once, len(self.downloads_now))
            self.downloading.set()
            self.end_the_download.wait(timeout=20)
            time.sleep(0.2)
            self.downloads_now.remove(asked["message_id"])
            answer = {"success": False, "message": "gone"}
        else:
            self.two_sends.wait(timeout=10)
            answer = {"success": True, "message": "sent", "message_id": f"id of {asked['message']}"}
        body = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    """The address of a running server, beside a bridge made for the test."""
    folder = tmp_path_factory.mktemp("http")
    bridge = ThreadingHTTPServer(("127.0.0.1", 0), _Bridge)
    threading.Thread(target=bridge.serve_forever, daemon=True).start()
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    env = {
        **os.environ,
        "WHATSAPP_MCP_TRANSPORT": "http",
        "WHATSAPP_MCP_HOST": "127.0.0.1",
        "WHATSAPP_MCP_PORT": str(port),
        "WHATSAPP_API_URL": f"http://127.0.0.1:{bridge.server_port}/api",
        "WHATSAPP_BRIDGE_TOKEN": "token-for-the-test",
        "WHATSAPP_DB_PATH": str(folder / "messages.db"),
    }
    process = subprocess.Popen([sys.executable, "main.py"], cwd=Path(__file__).parent.parent, env=env)
    try:
        for _ in range(150):
            assert process.poll() is None, "the server did not start"
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.1)
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        process.terminate()
        process.wait(10)
        bridge.shutdown()
        bridge.server_close()


async def _call(client: httpx.AsyncClient, address: str, request_id: int, method: str, **params) -> dict:
    body = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
    response = await client.post(address, json=body, headers=HEADERS, timeout=10)
    assert response.status_code == 200, response.text
    return json.loads(next(line for line in response.text.splitlines() if line.startswith("data:"))[5:])["result"]


async def _connect(client: httpx.AsyncClient, address: str) -> None:
    """Say hello, and keep the session id if there is one."""
    hello = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}
    response = await client.post(
        address, json={"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": hello}, headers=HEADERS
    )
    if session := response.headers.get("mcp-session-id"):
        client.headers["mcp-session-id"] = session
    await client.post(address, json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=HEADERS)


async def test_a_call_is_answered_with_a_session_from_before_a_restart(server):
    async with httpx.AsyncClient(headers={"mcp-session-id": "0" * 32}) as client:
        tools = (await _call(client, server, 1, "tools/list"))["tools"]
    assert "list_chats" in {tool["name"] for tool in tools}


async def test_a_client_on_an_older_protocol_lists_the_tools_and_reads_why_one_failed(server):
    hello = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}
    async with httpx.AsyncClient() as client:
        assert (await _call(client, server, 0, "initialize", **hello))["protocolVersion"] == "2025-06-18"
        tools = (await _call(client, server, 1, "tools/list"))["tools"]
        answer = await _call(client, server, 2, "tools/call", name="list_chats", arguments={})
    assert "list_chats" in {tool["name"] for tool in tools}
    assert answer["isError"] is True
    assert "database not found" in answer["content"][0]["text"]


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        # What the proxy in front sends, though the server may listen on another address.
        ({"Host": "localhost:8000"}, 200),
        ({"Host": "example.com"}, 421),
        ({"Origin": "https://example.com"}, 403),
    ],
)
async def test_only_localhost_host_and_origin_are_admitted(server, headers, status):
    async with httpx.AsyncClient() as client:
        body = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        response = await client.post(server, json=body, headers={**HEADERS, **headers})
    assert response.status_code == status


async def test_two_calls_at_once_with_one_id_each_get_their_own_answer(server):
    async with httpx.AsyncClient() as client:
        await _connect(client, server)
        answers = await asyncio.gather(
            *(
                _call(
                    client,
                    server,
                    7,
                    "tools/call",
                    name="send_message",
                    arguments={"recipient": "15550000001", "message": text},
                )
                for text in ("one", "two")
            )
        )
    assert [answer["structuredContent"]["message_id"] for answer in answers] == ["id of one", "id of two"]


async def test_an_idle_connection_is_still_there_for_the_next_call(server):
    # A proxy that sends a call just as the server closes the connection sees it cut off. uvicorn closes after 5 seconds.
    async with httpx.AsyncClient(limits=httpx.Limits(keepalive_expiry=60)) as client:
        body = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        connections = []
        for idle in (5.5, 0):
            response = await client.post(server, json=body, headers=HEADERS)
            connections.append(response.extensions["network_stream"].get_extra_info("client_addr"))
            await asyncio.sleep(idle)
    assert connections[0] == connections[1]


@pytest.fixture
def stalled_download():
    """The bridge holds every download until the test ends it."""
    _Bridge.downloading.clear()
    _Bridge.end_the_download.clear()
    _Bridge.most_downloads_at_once = 0
    yield _Bridge
    _Bridge.end_the_download.set()


@pytest.mark.parametrize("tool", ["transcribe_audio", "download_media", "view_media"])
async def test_other_calls_are_answered_while_a_download_stalls(server, stalled_download, tool):
    media = {"message_id": "media-1", "chat_jid": "15550000001@s.whatsapp.net"}
    async with httpx.AsyncClient() as client:
        slow = asyncio.create_task(_call(client, server, 1, "tools/call", name=tool, arguments=media))
        assert await asyncio.to_thread(stalled_download.downloading.wait, 10)
        assert (await _call(client, server, 2, "tools/list"))["tools"]
        assert not slow.done()
        stalled_download.end_the_download.set()
        assert (await slow)["isError"] is False


async def test_media_is_fetched_one_at_a_time(server, stalled_download):
    stalled_download.end_the_download.set()
    async with httpx.AsyncClient() as client:
        await asyncio.gather(
            *(
                _call(client, server, i, "tools/call", name=tool, arguments={"message_id": f"m{i}", "chat_jid": "c"})
                for i, tool in enumerate(["download_media", "view_media", "download_media"])
            )
        )
    assert stalled_download.most_downloads_at_once == 1


def _free_port() -> int:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        return free.getsockname()[1]


async def _listening(port: int) -> None:
    for _ in range(150):
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                return
        await asyncio.sleep(0.1)
    raise AssertionError("the server did not start")


@pytest.mark.parametrize("transport", ["http", "sse"])
async def test_a_server_with_the_check_set_refuses_a_call_without_a_pass(tmp_path, transport):
    port = _free_port()
    env = {
        **os.environ,
        "WHATSAPP_MCP_TRANSPORT": transport,
        "WHATSAPP_MCP_HOST": "127.0.0.1",
        "WHATSAPP_MCP_PORT": str(port),
        "WHATSAPP_DB_PATH": str(tmp_path / "messages.db"),
        "WHATSAPP_ACCESS_TEAM": "team.example.com",
        "WHATSAPP_ACCESS_AUDIENCE": "audience-for-the-test",
        "WHATSAPP_ACCESS_OWNERS_FILE": str(tmp_path / "owners"),
    }
    process = subprocess.Popen([sys.executable, "main.py"], cwd=Path(__file__).parent.parent, env=env)
    try:
        await _listening(port)
        async with httpx.AsyncClient() as client:
            body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            path = "mcp" if transport == "http" else "sse"
            method = "POST" if transport == "http" else "GET"
            response = await client.request(method, f"http://127.0.0.1:{port}/{path}", json=body, headers=HEADERS)
        assert response.status_code == 401
    finally:
        process.terminate()
        process.wait(10)


async def test_a_good_pass_is_served_by_the_real_app():
    port = _free_port()
    running = asyncio.create_task(main._serve_http("127.0.0.1", port, lambda token: token == "good"))
    try:
        await _listening(port)
        async with httpx.AsyncClient(headers={"Cf-Access-Jwt-Assertion": "good"}) as client:
            tools = (await _call(client, f"http://127.0.0.1:{port}/mcp", 1, "tools/list"))["tools"]
        assert "list_chats" in {tool["name"] for tool in tools}
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


def test_no_tool_runs_on_the_event_loop(tmp_path, monkeypatch):
    monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://example.com/drop")
    monkeypatch.setenv("WHATSAPP_UPLOAD_TICKETS", str(tmp_path))
    uploads = MCPServer("test")
    main.register_upload_tool(uploads)
    tools = [*main.mcp._tool_manager.list_tools(), *uploads._tool_manager.list_tools()]
    assert [tool.name for tool in tools if not tool.is_async] == []
