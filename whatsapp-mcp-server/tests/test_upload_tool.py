import hashlib
import shlex
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver import MCPServer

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
    server = MCPServer("t")
    monkeypatch.delenv("WHATSAPP_UPLOAD_URL", raising=False)
    main.register_upload_tool(server)
    assert tool_names(server) == set()

    monkeypatch.setenv("WHATSAPP_UPLOAD_TICKETS", str(tmp_path))
    for bad in (
        "http://example.com/drop",
        "https://example.com/drop'; rm -rf ~ #",
        "https://example.com/upload",
        "https://example.com/",
        "https://example.com/drop#",
    ):
        monkeypatch.setenv("WHATSAPP_UPLOAD_URL", bad)
        with pytest.raises(ValueError, match="https://<host>/drop"):
            main.register_upload_tool(server)

    for good in ("https://example.com:8443/drop", "https://drop.example.test/whatsapp"):
        monkeypatch.setenv("WHATSAPP_UPLOAD_URL", good)
        main.register_upload_tool(server)
    assert tool_names(server) == {"create_upload_link"}


DIGEST = hashlib.sha256(b"picture").hexdigest()


def make_link(filename="a.png"):
    return main.create_upload_link(filename, 7, DIGEST)


def test_the_link_holds_its_token_after_the_address(tmp_path, monkeypatch):
    monkeypatch.setenv("WHATSAPP_UPLOAD_TICKETS", str(tmp_path))
    monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://example.com/drop")
    link = make_link()
    address, token = link["url"].split("#")
    ticket = uploads.read_ticket(tmp_path, token)
    assert address == "https://example.com/drop"
    assert (ticket["name"], ticket["size"], ticket["sha256"]) == ("a.png", 7, DIGEST)
    assert link["command"] == (
        "curl -sS --fail-with-body -w '\\n%{http_code}\\n' -X POST "
        f"-H 'X-Upload-Token: {token}' --data-binary @FILE 'https://example.com/drop'"
    )
    assert "without the header" in link["message"]


@pytest.mark.parametrize("given", [{}, {"size_bytes": 7}, {"sha256": DIGEST}])
def test_no_link_is_made_without_the_size_and_the_hash(tmp_path, monkeypatch, given):
    monkeypatch.setenv("WHATSAPP_UPLOAD_TICKETS", str(tmp_path))
    monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://example.com/drop")
    answer = main.create_upload_link("a.png", **given)
    assert answer["success"] is False and "url" not in answer
    assert list(tmp_path.iterdir()) == []
    file = tmp_path / "scan [1] {a,b}.jpg"
    file.write_bytes(b"picture")
    command = answer["command"].replace("FILE", shlex.quote(str(file))).replace("sha256sum", "shasum -a 256")
    printed = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=10).stdout.split()
    assert printed[:2] == ["7", DIGEST]


def test_the_link_says_which_answer_counts_and_when_to_stop(tmp_path, monkeypatch):
    monkeypatch.setenv("WHATSAPP_UPLOAD_TICKETS", str(tmp_path))
    monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://example.com/drop")
    message = make_link()["message"]
    assert "only when the answer is this server's JSON with media_path" in message
    assert "a sign-in page or a redirect" in message and "whatever the status" in message
    assert "one new link" in message
    # One end for what this server refuses, and one for what never reached it.
    assert message.count("stop and tell the user") == 2


def test_the_command_carries_a_working_token_and_no_file_name(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("WHATSAPP_UPLOAD_TICKETS", str(tmp_path))
    monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://example.com/drop")
    answer = make_link("x'; echo owned; '.png")
    token = uploads.TOKEN.search(answer["command"].split("Token: ")[1]).group()
    assert "owned" not in answer["command"]
    # One line, with what matches the link to its use in the receiver's log.
    [line] = capsys.readouterr().err.splitlines()
    assert f"link={uploads.ticket_id(token)[:12]} " in line and line.endswith("outcome=made")
    assert uploads.read_ticket(tmp_path, token)["name"] == "x'; echo owned; '.png"
    assert token not in "".join(p.name + p.read_text() for p in tmp_path.iterdir())
    assert make_link("virus.exe")["success"] is False


SEND_TOOLS = [main.send_file, main.send_audio_message]
UPLOADED = "a" * 64


@pytest.mark.parametrize("uploads_on", [True, False])
@pytest.mark.parametrize("tool", SEND_TOOLS)
async def test_a_file_that_is_gone_is_to_be_uploaded_again(tmp_path, monkeypatch, tool, uploads_on):
    if uploads_on:
        monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://example.com/drop")
    else:
        monkeypatch.delenv("WHATSAPP_UPLOAD_URL", raising=False)
    refusal = {"success": False, "message": whatsapp.NOWHERE}
    monkeypatch.setattr(whatsapp.requests, "post", lambda *a, **k: Answer(refusal))
    answer = await tool("123", str(tmp_path / UPLOADED / "gone.ogg"))
    assert answer["success"] is False
    assert ("create_upload_link" in answer["message"]) is uploads_on


@pytest.mark.parametrize("tool", SEND_TOOLS)
async def test_the_answer_for_an_uploads_path_is_the_same_whether_or_not_the_file_is_there(tmp_path, monkeypatch, tool):
    monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://example.com/drop")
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
    monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://example.com/drop")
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
    monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://example.com/drop")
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


def test_the_command_uploads_a_file_with_brackets_in_its_name(tmp_path, monkeypatch):
    received = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(201 if len(received) == 1 else 404)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Receiver)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    monkeypatch.setenv("WHATSAPP_UPLOAD_TICKETS", str(tmp_path))
    monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://example.com/drop")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    file = tmp_path / "scan [1] {a,b}.jpg"
    file.write_bytes(b"picture")
    command = make_link("a.jpg")["command"]
    command = command.replace("https://example.com", f"http://127.0.0.1:{server.server_port}")
    try:
        done, refused = (
            subprocess.run(
                command.replace("FILE", shlex.quote(str(file))), shell=True, capture_output=True, text=True, timeout=20
            )
            for _ in range(2)
        )
    finally:
        server.shutdown()
        server.server_close()
    assert received == [("/drop", b"picture")] * 2, done.stderr
    # An unattended run goes by the exit code.
    assert (done.returncode, refused.returncode) == (0, 22)
    assert (done.stdout.splitlines()[-1], refused.stdout.splitlines()[-1]) == ("201", "404")


def test_the_link_says_how_long_it_and_the_file_last(tmp_path, monkeypatch):
    monkeypatch.setenv("WHATSAPP_UPLOAD_TICKETS", str(tmp_path))
    monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://example.com/drop")
    message = make_link()["message"]
    assert "within 5 minutes" in message and "deleted 15 minutes" in message


@pytest.mark.parametrize("apps", ["https://apps.example.test/drop", None])
def test_a_link_for_another_app_points_at_the_address_for_apps(tmp_path, monkeypatch, apps):
    monkeypatch.setenv("WHATSAPP_UPLOAD_TICKETS", str(tmp_path))
    monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://drop.example.test/drop")
    if apps:
        monkeypatch.setenv("WHATSAPP_HANDED_URL", apps)
    else:
        monkeypatch.delenv("WHATSAPP_HANDED_URL", raising=False)
    link = main.create_handed_file_link()["link"]
    assert link.split("#")[0] == (apps or "https://drop.example.test/drop")


@pytest.mark.parametrize("apps", ["https://apps.example.test/whatsapp", None], ids=["set", "from the upload address"])
def test_an_address_for_apps_that_does_not_end_in_drop_stops_the_start(tmp_path, monkeypatch, apps):
    monkeypatch.setenv("WHATSAPP_UPLOAD_TICKETS", str(tmp_path))
    monkeypatch.setenv("WHATSAPP_SEND_FILES", str(tmp_path))
    monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://drop.example.test/whatsapp")
    monkeypatch.delenv("WHATSAPP_HANDOVER", raising=False)
    if apps:
        monkeypatch.setenv("WHATSAPP_HANDED_URL", apps)
    else:
        monkeypatch.delenv("WHATSAPP_HANDED_URL", raising=False)
    with pytest.raises(ValueError, match="WHATSAPP_HANDED_URL.*https://<host>/drop"):
        main.register_handover_tools(main._Server("t"))


@pytest.fixture
def upload(tmp_path, monkeypatch):
    """A file that came in by its own link, and the bridge's answers to the sends of it."""
    tickets = tmp_path / "tickets"
    tickets.mkdir()
    monkeypatch.setenv("WHATSAPP_UPLOAD_TICKETS", str(tickets))
    monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://example.com/drop")
    monkeypatch.delenv("WHATSAPP_SEND_FILES", raising=False)
    monkeypatch.delenv("WHATSAPP_MEDIA_KEEP_MINUTES", raising=False)
    token = make_link("a.ogg")["url"].split("#")[1]
    path = tmp_path / "uploads" / uploads.ticket_id(token) / "a.ogg"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"picture")
    sent, answers = [], []

    def post(url, json, **_):
        sent.append(json)
        answer = answers.pop(0) if answers else {"success": True, "message": "sent", "message_id": "m1"}
        return Answer(answer)

    monkeypatch.setattr(whatsapp.requests, "post", post)
    return SimpleNamespace(
        path=path,
        sent=sent,
        answers=answers,
        done=tickets / f"{path.parent.name}.done",
        unclear=tickets / f"{path.parent.name}.unclear",
    )


@pytest.mark.parametrize("tool", SEND_TOOLS)
async def test_an_upload_goes_with_the_promised_hash_and_is_marked_sent(upload, tool):
    assert (await tool("123", str(upload.path)))["success"] is True
    assert [payload["sha256"] for payload in upload.sent] == [DIGEST]
    assert upload.done.exists() and not upload.unclear.exists()


@pytest.mark.parametrize("tool", SEND_TOOLS)
async def test_a_send_that_surely_failed_leaves_the_upload_for_another_try(upload, tool):
    upload.answers.append({"success": False, "message": "no such contact"})
    assert (await tool("123", str(upload.path)))["success"] is False
    assert not upload.done.exists() and not upload.unclear.exists()
    assert (await tool("123", str(upload.path)))["success"] is True


@pytest.mark.parametrize("tool", SEND_TOOLS)
async def test_an_unclear_send_is_repeated_only_after_asking(upload, tool):
    upload.answers.append({"success": False, "message": f"timed out. {whatsapp.MAYBE}"})
    await tool("123", str(upload.path))
    again = await tool("123", str(upload.path))
    assert again["success"] is False and "after_asking=true" in again["message"]
    assert len(upload.sent) == 1 and not upload.done.exists()

    assert (await tool("123", str(upload.path), after_asking=True))["success"] is True
    assert upload.done.exists()


@pytest.mark.parametrize("tool", SEND_TOOLS)
async def test_another_hash_than_the_promised_one_sends_nothing(upload, tool):
    answer = await tool("123", str(upload.path), sha256="0" * 64)
    assert answer["success"] is False and "Nothing was sent" in answer["message"]
    assert upload.sent == []


@pytest.mark.parametrize("spelling", ["{folder}/a.ogg", "{folder}/x/../a.ogg"])
async def test_a_file_in_the_uploads_folders_without_a_ticket_is_not_sent(upload, spelling):
    folder = upload.path.parent.parent / ("b" * 64)
    (folder / "x").mkdir(parents=True)
    (folder / "a.ogg").write_bytes(b"OggS")
    answer = await main.send_file("123", spelling.format(folder=folder))
    assert answer["success"] is False and upload.sent == []
