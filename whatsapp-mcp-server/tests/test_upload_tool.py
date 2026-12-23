import hashlib
import shlex
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from mcp.server.fastmcp import FastMCP

import main
import uploads
import whatsapp


class Answer:
    status_code = 200

    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


def tool_names(server):
    return {tool.name for tool in server._tool_manager.list_tools()}


def test_the_tool_exists_only_when_uploads_are_set_up(tmp_path, monkeypatch):
    server = FastMCP("t")
    monkeypatch.delenv("WHATSAPP_UPLOAD_URL", raising=False)
    main.register_upload_tool(server)
    assert tool_names(server) == set()

    monkeypatch.setenv("WHATSAPP_UPLOAD_TICKETS", str(tmp_path))
    for bad in ("http://example.com/upload", "https://example.com/upload'; rm -rf ~ #", "https://example.com/"):
        monkeypatch.setenv("WHATSAPP_UPLOAD_URL", bad)
        with pytest.raises(ValueError):
            main.register_upload_tool(server)

    monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://example.com/upload")
    main.register_upload_tool(server)
    assert tool_names(server) == {"create_upload_link"}


def test_the_command_carries_a_working_token_and_no_file_name(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("WHATSAPP_UPLOAD_TICKETS", str(tmp_path))
    monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://example.com/upload")
    answer = main.create_upload_link("x'; echo owned; '.png")
    token = uploads.TOKEN.search(answer["command"].split("Token: ")[1]).group()
    assert "owned" not in answer["command"]
    # What matches the link to its use in the receiver's log.
    assert capsys.readouterr().err == f"Upload link created: {uploads.ticket_id(token)[:12]}\n"
    assert uploads.read_ticket(tmp_path, token) == "x'; echo owned; '.png"
    assert token not in "".join(p.name + p.read_text() for p in tmp_path.iterdir())
    assert main.create_upload_link("virus.exe")["success"] is False


SEND_TOOLS = [main.send_file, main.send_audio_message]
UPLOADED = "a" * 64


@pytest.mark.parametrize("uploads_on", [True, False])
@pytest.mark.parametrize("tool", SEND_TOOLS)
async def test_a_file_that_is_gone_is_to_be_uploaded_again(tmp_path, monkeypatch, tool, uploads_on):
    if uploads_on:
        monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://example.com/upload")
    else:
        monkeypatch.delenv("WHATSAPP_UPLOAD_URL", raising=False)
    refusal = {"success": False, "message": whatsapp.NOWHERE}
    monkeypatch.setattr(whatsapp.requests, "post", lambda *a, **k: Answer(refusal))
    answer = await tool("123", str(tmp_path / UPLOADED / "gone.ogg"))
    assert answer["success"] is False
    assert ("create_upload_link" in answer["message"]) is uploads_on


@pytest.mark.parametrize("tool", SEND_TOOLS)
async def test_the_answer_for_an_uploads_path_is_the_same_whether_or_not_the_file_is_there(tmp_path, monkeypatch, tool):
    monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://example.com/upload")
    path = tmp_path / UPLOADED / "here.ogg"
    path.parent.mkdir()
    path.write_bytes(b"OggS")
    refusal = {"success": False, "message": whatsapp.NOWHERE}
    monkeypatch.setattr(whatsapp.requests, "post", lambda *a, **k: Answer(refusal))
    there = await tool("123", str(path))
    path.unlink()
    assert await tool("123", str(path)) == there


@pytest.mark.parametrize("tool", SEND_TOOLS)
async def test_only_a_missing_upload_is_to_be_uploaded_again(tmp_path, monkeypatch, tool):
    monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://example.com/upload")
    refusal = {"success": False, "message": whatsapp.NOWHERE}
    monkeypatch.setattr(whatsapp.requests, "post", lambda *a, **k: Answer(refusal))
    assert "create_upload_link" not in (await tool("123", str(tmp_path / "gone.ogg")))["message"]
    path = tmp_path / UPLOADED / "here.ogg"
    path.parent.mkdir()
    path.write_bytes(b"OggS")
    unsure = {"success": False, "message": f"timed out. {whatsapp.MAYBE}"}
    monkeypatch.setattr(whatsapp.requests, "post", lambda *a, **k: Answer(unsure))
    assert (await tool("123", str(path)))["message"] == unsure["message"]


async def test_a_refused_converted_copy_is_not_to_be_uploaded_again(tmp_path, monkeypatch):
    monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://example.com/upload")
    path = tmp_path / UPLOADED / "here.mp3"
    path.parent.mkdir()
    path.write_bytes(b"mp3")
    converted = tmp_path / "converted.ogg"
    converted.write_bytes(b"OggS")
    monkeypatch.setattr(whatsapp.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(whatsapp.audio, "convert_to_opus_ogg_temp", lambda p: str(converted))
    refusal = {"success": False, "message": whatsapp.NOWHERE}
    monkeypatch.setattr(whatsapp.requests, "post", lambda *a, **k: Answer(refusal))

    answer = await main.send_audio_message("123", str(path))

    assert answer["success"] is False
    assert "Nothing was sent" in answer["message"]
    assert "create_upload_link" not in answer["message"]


def test_the_command_uploads_a_file_with_brackets_in_its_name_and_prints_its_digest(tmp_path, monkeypatch):
    received = []

    class Receiver(BaseHTTPRequestHandler):
        def do_PUT(self):
            received.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(201)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Receiver)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    monkeypatch.setenv("WHATSAPP_UPLOAD_TICKETS", str(tmp_path))
    monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://example.com/upload")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    file = tmp_path / "scan [1] {a,b}.jpg"
    file.write_bytes(b"picture")
    command = main.create_upload_link("a.jpg")["command"]
    command = command.replace("https://example.com", f"http://127.0.0.1:{server.server_port}")
    try:
        done = subprocess.run(
            command.replace("FILE", shlex.quote(str(file))), shell=True, capture_output=True, text=True, timeout=20
        )
    finally:
        server.shutdown()
        server.server_close()
    assert received == [b"picture"], done.stderr
    assert hashlib.sha256(b"picture").hexdigest() in done.stdout


def test_the_link_says_how_long_the_file_is_kept(tmp_path, monkeypatch):
    monkeypatch.setenv("WHATSAPP_UPLOAD_TICKETS", str(tmp_path))
    monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://example.com/upload")
    assert "deleted after 25 minutes" in main.create_upload_link("a.png")["message"]
