import asyncio
import errno
import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

import main
import upload_server
import uploads

JPEG = b"\xff\xd8\xff\xe0" + b"j" * 5000
PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 100
SERVER = Path(upload_server.__file__)


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    """The real process on a real socket."""
    root = tmp_path_factory.mktemp("up")
    tickets, files, address = root / "t", root / "f", Path("/tmp") / f"wa-up-{os.getpid()}.sock"
    tickets.mkdir()
    files.mkdir()
    env = {
        "PATH": os.environ["PATH"],
        "WHATSAPP_UPLOAD_TICKETS": str(tickets),
        "WHATSAPP_UPLOAD_FILES": str(files),
        "WHATSAPP_UPLOAD_SOCKET": str(address),
    }
    with open(root / "log", "wb") as log:
        process = subprocess.Popen([sys.executable, str(SERVER)], env=env, stdout=log, stderr=log)
    deadline = time.time() + 15
    while not address.exists():
        assert process.poll() is None and time.time() < deadline, "the server did not start"
        time.sleep(0.05)
    with httpx.Client(transport=httpx.HTTPTransport(uds=str(address)), base_url="http://upload") as client:
        client.socket_path, client.log = str(address), root / "log"
        yield client, tickets, files
    process.terminate()
    process.wait(10)
    address.unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def no_old_tickets(request):
    yield
    if "server" in request.fixturenames:
        for path in request.getfixturevalue("server")[1].glob("*.json"):
            path.unlink()


def put(client, token, body):
    return client.put("/upload", content=body, headers={"X-Upload-Token": token})


def stored(files):
    return [p for p in files.rglob("*") if p.is_file()]


def wait_for(condition):
    deadline = time.time() + 5
    while not condition():
        assert time.time() < deadline
        time.sleep(0.02)


def logged(client, since):
    return client.log.read_text()[len(since) :].splitlines()


def test_a_file_arrives_once_under_the_name_on_its_ticket(server):
    client, tickets, files = server
    token, _ = uploads.create_ticket(tickets, "Kissel brick.jpg")

    since = client.log.read_text()
    first = put(client, token, JPEG)
    again = put(client, token, b"\xff\xd8\xffother")

    path = Path(first.json()["media_path"])
    assert (first.status_code, again.status_code) == (201, 404)
    assert path.name == "Kissel brick.jpg" and path.parent.parent == files
    assert path.read_bytes() == JPEG
    assert (first.json()["bytes"], first.json()["sha256"]) == (len(JPEG), hashlib.sha256(JPEG).hexdigest())
    assert path.stat().st_mode & 0o777 == 0o600
    # The whole of it: no token, file name or content, and nothing for the second try.
    assert logged(client, since) == [f"upload {uploads.ticket_id(token)[:12]}: accepted, {len(JPEG)} bytes"]


def test_only_one_of_many_racing_uploads_wins(server):
    client, tickets, files = server
    token, _ = uploads.create_ticket(tickets, "race.png")
    codes = []
    threads = [threading.Thread(target=lambda: codes.append(put(client, token, PNG).status_code)) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(codes) == [201] + [404] * 7


@pytest.mark.parametrize("token", ["", "short", "A" * 43, "../../../../etc/passwd", "A" * 42 + "/"])
def test_a_wrong_token_stores_nothing(server, token):
    client, _, files = server
    before = stored(files)
    assert put(client, token, JPEG).status_code == 404
    assert stored(files) == before


def test_an_expired_ticket_is_refused_like_an_unknown_one(server):
    client, tickets, _ = server
    token, _ = uploads.create_ticket(tickets, "late.jpg")
    ticket = tickets / f"{uploads.ticket_id(token)}.json"
    ticket.write_text(json.dumps({"name": "late.jpg", "expires": time.time() - 1}))
    late, unknown = put(client, token, JPEG), put(client, "A" * 43, JPEG)
    assert (late.status_code, late.content) == (unknown.status_code, unknown.content)


@pytest.mark.parametrize(
    ("name", "body", "status", "outcome"),
    [
        ("program.jpg", b"MZ\x90\x00" + b"\0" * 100, 415, "refused type, 104 bytes"),
        ("page.png", b"<html><script>", 415, "refused type, 14 bytes"),
        ("program.txt", b"\x7fELF\x02\x01\x01\x00", 415, "refused type, 8 bytes"),
        ("page.pdf", b"<html>", 415, "refused type, 6 bytes"),
        ("empty.txt", b"", 415, "refused type, 0 bytes"),
        ("huge.txt", b"a" * (uploads.MAX_BYTES + 1), 413, "too large"),
    ],
)
def test_a_refused_file_leaves_nothing_and_spends_the_ticket(server, name, body, status, outcome):
    client, tickets, files = server
    before = stored(files)
    token, _ = uploads.create_ticket(tickets, name)
    since = client.log.read_text()
    assert put(client, token, body).status_code == status
    assert stored(files) == before
    [line] = logged(client, since)
    assert line.startswith(f"upload {uploads.ticket_id(token)[:12]}: {outcome}")
    assert put(client, token, JPEG).status_code == 404


def test_an_upload_that_breaks_off_leaves_nothing(server):
    client, tickets, files = server
    before = stored(files)
    token, _ = uploads.create_ticket(tickets, "broken.jpg")
    since = client.log.read_text()
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect(client.socket_path)
        head = f"PUT /upload HTTP/1.1\r\nHost: x\r\nX-Upload-Token: {token}\r\nContent-Length: 99999\r\n\r\n"
        connection.sendall(head.encode() + JPEG)
        wait_for(lambda: stored(files) != before)
    wait_for(lambda: logged(client, since))
    wait_for(lambda: stored(files) == before)
    assert logged(client, since) == [f"upload {uploads.ticket_id(token)[:12]}: cut off or timed out, {len(JPEG)} bytes"]


def test_another_upload_gets_in_while_many_are_in_progress(server):
    client, tickets, files = server
    before = stored(files)
    in_progress = []
    try:
        for _ in range(40):
            token, _ = uploads.create_ticket(tickets, "open.jpg")
            connection = socket.socket(socket.AF_UNIX)
            in_progress.append(connection)
            connection.connect(client.socket_path)
            head = f"PUT /upload HTTP/1.1\r\nHost: x\r\nX-Upload-Token: {token}\r\nContent-Length: 99999\r\n\r\n"
            connection.sendall(head.encode() + JPEG)
        wait_for(lambda: len(stored(files)) == len(before) + len(in_progress))
        token, _ = uploads.create_ticket(tickets, "another.jpg")
        assert put(client, token, JPEG).status_code == 201
    finally:
        for connection in in_progress:
            connection.close()
    wait_for(lambda: len(stored(files)) == len(before) + 1)


async def test_an_upload_that_stalls_is_given_up(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(upload_server, "RECEIVE_SECONDS", 0.1)
    tickets, files = tmp_path / "t", tmp_path / "f"
    tickets.mkdir()
    files.mkdir()
    token, _ = uploads.create_ticket(tickets, "slow.jpg")

    async def stalled():
        yield JPEG
        await asyncio.sleep(30)

    transport = httpx.ASGITransport(app=upload_server.create_app(tickets, files))
    async with httpx.AsyncClient(transport=transport, base_url="http://upload") as client:
        answer = await client.put("/upload", content=stalled(), headers={"X-Upload-Token": token})
    assert answer.status_code == 408
    assert stored(files) == []
    assert f"cut off or timed out, {len(JPEG)} bytes" in capsys.readouterr().err


@pytest.mark.parametrize("failing", ["mkdir", "open"])
async def test_no_room_for_a_file_is_logged(tmp_path, monkeypatch, capsys, failing):
    tickets, files = tmp_path / "t", tmp_path / "f"
    tickets.mkdir()
    files.mkdir()
    token, _ = uploads.create_ticket(tickets, "a.jpg")

    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    transport = httpx.ASGITransport(app=upload_server.create_app(tickets, files))
    async with httpx.AsyncClient(transport=transport, base_url="http://upload") as client:
        monkeypatch.setattr(Path if failing == "mkdir" else os, failing, full)
        answer = await client.put("/upload", content=JPEG, headers={"X-Upload-Token": token})
        monkeypatch.undo()
    assert answer.status_code == 507
    assert capsys.readouterr().err == f"upload {uploads.ticket_id(token)[:12]}: no space, 0 bytes\n"


def test_a_request_without_a_valid_link_writes_nothing(server):
    client, _, _ = server
    since = client.log.read_text()
    put(client, "A" * 43, JPEG)
    client.get("/upload")
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect(client.socket_path)
        connection.sendall(b"not a request\r\n\r\n")
        while connection.recv(1024):
            pass
    assert logged(client, since) == []


@pytest.mark.parametrize("method", ["GET", "HEAD", "POST", "DELETE", "OPTIONS"])
def test_nothing_can_be_read_back(server, method):
    client, tickets, _ = server
    token, _ = uploads.create_ticket(tickets, "x.jpg")
    path = put(client, token, JPEG).json()["media_path"]
    assert client.request(method, "/upload").status_code == 405
    assert client.request(method, path).status_code == 404


def test_the_receiver_loads_nothing_that_can_reach_a_chat():
    code = "import sys, upload_server; print(*sys.modules)"
    loaded = subprocess.run([sys.executable, "-c", code], cwd=SERVER.parent, capture_output=True, text=True).stdout
    assert "uvicorn" in loaded.split()
    assert not {"whatsapp", "main", "sqlite3", "requests", "mcp", "audio"} & set(loaded.split())


@pytest.mark.parametrize(
    ("given", "cleaned"),
    [
        ("photo.JPG", "photo.jpg"),
        ("../../data/store/whatsapp.txt", "whatsapp.txt"),
        ("C:\\Users\\me\\list.csv", "list.csv"),
        ("invoice\u202egpj.pdf", "invoicegpj.pdf"),
        ("a\r\nb\0.pdf", "ab.pdf"),
        (".hidden.png", "hidden.png"),
        ("кисель.png", "кисель.png"),
        ("ж" * 300 + ".pdf", "ж" * 50 + ".pdf"),
    ],
)
def test_the_name_loses_paths_and_disguises(given, cleaned):
    assert uploads.clean_name(given) == cleaned


@pytest.mark.parametrize("name", ["run.exe", "a.sh", "a.html", "a.svg", "a.zip", "a.docm", "a.webp", "jpg", ""])
def test_a_kind_that_is_not_listed_gets_no_ticket(tmp_path, name):
    with pytest.raises(uploads.UploadError):
        uploads.create_ticket(tmp_path, name)
    assert not list(tmp_path.iterdir())


def test_a_picture_is_named_for_what_it_is():
    assert uploads.checked_name("a.png", JPEG) == "a.jpg"
    assert uploads.checked_name("a.jpeg", PNG) == "a.png"


def test_open_tickets_are_limited_and_make_room_when_they_expire(tmp_path):
    for _ in range(uploads.MAX_LIVE_TICKETS):
        uploads.create_ticket(tmp_path, "a.png")
    with pytest.raises(uploads.UploadError):
        uploads.create_ticket(tmp_path, "a.png")
    old = time.time() - uploads.TICKET_SECONDS - 1
    for path in tmp_path.iterdir():
        os.utime(path, (old, old))
    uploads.create_ticket(tmp_path, "a.png")
    assert len(list(tmp_path.iterdir())) == 1


def test_the_sweep_deletes_old_uploads_and_not_what_a_link_points_to(tmp_path):
    files, outside = tmp_path / "files", tmp_path / "outside"
    for folder in (files / "old", files / "new", outside):
        folder.mkdir(parents=True)
        (folder / "a.jpg").write_bytes(JPEG)
    (files / "link").symlink_to(outside)
    old, young = time.time() - 26 * 60, time.time() - 24 * 60
    os.utime(files / "old", (old, old))
    os.utime(files / "new", (young, young))
    os.utime(files / "link", (old, old), follow_symlinks=False)
    upload_server.sweep(files)
    assert not (files / "old").exists() and (files / "new" / "a.jpg").exists()
    assert (outside / "a.jpg").exists()


def test_a_used_ticket_cannot_outlive_the_mark_that_it_was_used():
    assert uploads.KEEP_SECONDS > uploads.TICKET_SECONDS + upload_server.RECEIVE_SECONDS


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


@pytest.mark.parametrize("uploads_on", [True, False])
@pytest.mark.parametrize("tool", [main.send_file, main.send_audio_message])
def test_a_file_that_is_gone_is_to_be_uploaded_again(tmp_path, monkeypatch, tool, uploads_on):
    if uploads_on:
        monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://example.com/upload")
    else:
        monkeypatch.delenv("WHATSAPP_UPLOAD_URL", raising=False)
    answer = tool("123", str(tmp_path / "gone.jpg"))
    assert answer["success"] is False
    assert ("create_upload_link" in answer["message"]) is uploads_on


def test_the_link_says_how_long_the_file_is_kept(tmp_path, monkeypatch):
    monkeypatch.setenv("WHATSAPP_UPLOAD_TICKETS", str(tmp_path))
    monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://example.com/upload")
    assert "deleted after 25 minutes" in main.create_upload_link("a.png")["message"]
