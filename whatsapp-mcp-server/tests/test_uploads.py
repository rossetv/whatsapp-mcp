import asyncio
import contextlib
import errno
import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import httpx
import pytest

import upload_server
import uploads

JPEG = b"\xff\xd8\xff\xe0" + b"j" * 5000
PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 100
SERVER = Path(upload_server.__file__)


@contextlib.contextmanager
def running(tickets, files, address, log):
    """The real process on a real socket."""
    env = {
        "PATH": os.environ["PATH"],
        "WHATSAPP_UPLOAD_TICKETS": str(tickets),
        "WHATSAPP_UPLOAD_FILES": str(files),
        "WHATSAPP_UPLOAD_SOCKET": str(address),
    }
    with open(log, "wb") as out:
        process = subprocess.Popen([sys.executable, str(SERVER)], env=env, stdout=out, stderr=out)
    try:
        deadline = time.time() + 15
        while not address.is_socket():
            assert process.poll() is None and time.time() < deadline, "the server did not start"
            time.sleep(0.05)
        with httpx.Client(transport=httpx.HTTPTransport(uds=str(address)), base_url="http://upload") as client:
            client.socket_path, client.log = str(address), log
            yield client
    finally:
        process.terminate()
        process.wait(10)
        address.unlink(missing_ok=True)


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    root = tmp_path_factory.mktemp("up")
    tickets, files, address = root / "t", root / "f", Path("/tmp") / f"wa-up-{os.getpid()}.sock"
    tickets.mkdir()
    files.mkdir()
    with running(tickets, files, address, root / "log") as client:
        yield client, tickets, files


@pytest.fixture(autouse=True)
def no_old_tickets(request):
    yield
    if "server" in request.fixturenames:
        for path in request.getfixturevalue("server")[1].glob("*.json"):
            path.unlink()


def drop(client, token, body):
    return client.post("/drop", content=body, headers={"X-Upload-Token": token})


def stored(files):
    return [p for p in files.rglob("*") if p.is_file()]


def wait_for(condition):
    deadline = time.time() + 5
    while not condition():
        assert time.time() < deadline
        time.sleep(0.02)


def logged(client, since):
    return client.log.read_text()[len(since) :].splitlines()


def begin(client, token, length=99999):
    """A connection with an upload that has sent only its start."""
    connection = socket.socket(socket.AF_UNIX)
    connection.settimeout(5)
    connection.connect(client.socket_path)
    head = f"POST /drop HTTP/1.1\r\nHost: x\r\nX-Upload-Token: {token}\r\nContent-Length: {length}\r\n\r\n"
    connection.sendall(head.encode() + JPEG)
    return connection


def test_a_file_arrives_once_under_the_name_on_its_ticket(server):
    client, tickets, files = server
    token, _ = uploads.create_ticket(tickets, "Kissel brick.jpg")

    since = client.log.read_text()
    first = drop(client, token, JPEG)
    again = drop(client, token, b"\xff\xd8\xffother")

    path = Path(first.json()["media_path"])
    assert (first.status_code, again.status_code) == (201, 404)
    assert path.name == "Kissel brick.jpg" and path.parent.parent == files
    assert path.read_bytes() == JPEG
    assert (first.json()["bytes"], first.json()["sha256"]) == (len(JPEG), hashlib.sha256(JPEG).hexdigest())
    assert path.stat().st_mode & 0o777 == 0o600
    # The whole of it: no token, file name or content, and nothing for the second try.
    assert logged(client, since) == [f"upload {uploads.ticket_id(token)[:12]}: accepted, {len(JPEG)} bytes"]


@pytest.mark.parametrize("way", ["POST /drop/{}", "GET /drop/{}", "POST /drop/", "PUT /upload"])
def test_any_other_path_is_answered_like_an_unknown_link(server, way):
    client, tickets, _ = server
    token, _ = uploads.create_ticket(tickets, "a.jpg")
    unknown = drop(client, "A" * 43, JPEG)
    since = client.log.read_text()
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(5)
        connection.connect(client.socket_path)
        head = f"{way.format(token)} HTTP/1.1\r\nHost: x\r\nX-Upload-Token: {token}\r\nContent-Length: 99999\r\n\r\n"
        connection.sendall(head.encode())  # and nothing of the file
        answer = b""
        while received := connection.recv(1024):
            answer += received
    head, body = answer.split(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 404") and b"application/json" in head and b"no-store" in head
    assert body == unknown.content
    assert logged(client, since) == []
    assert drop(client, token, JPEG).status_code == 201


def test_two_tokens_are_as_good_as_none_and_spend_nothing(server):
    client, tickets, _ = server
    token, _ = uploads.create_ticket(tickets, "a.jpg")
    for second in (token, "A" * 43):
        headers = [("X-Upload-Token", token), ("X-Upload-Token", second)]
        assert client.post("/drop", content=JPEG, headers=headers).status_code == 404
    assert drop(client, token, JPEG).status_code == 201


def test_no_answer_is_kept_or_passed_on(server):
    client, tickets, _ = server
    token, _ = uploads.create_ticket(tickets, "a.jpg")
    refused, _ = uploads.create_ticket(tickets, "page.png")
    answers = [
        drop(client, token, JPEG),
        drop(client, token, JPEG),
        drop(client, refused, b"<html>"),
        client.get("/drop"),
    ]
    assert [answer.status_code for answer in answers] == [201, 404, 415, 405]
    for answer in answers:
        assert answer.headers.get_list("cache-control") == ["no-store"]
        assert answer.headers.get_list("referrer-policy") == ["no-referrer"]


def test_only_one_of_many_racing_uploads_wins(server):
    client, tickets, files = server
    token, _ = uploads.create_ticket(tickets, "race.png")
    codes = []
    threads = [threading.Thread(target=lambda: codes.append(drop(client, token, PNG).status_code)) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(codes) == [201] + [404] * 7


@pytest.mark.parametrize("token", ["", "short", "A" * 43, "../../../../etc/passwd", "A" * 42 + "/"])
def test_a_wrong_token_stores_nothing(server, token):
    client, _, files = server
    before = stored(files)
    assert drop(client, token, JPEG).status_code == 404
    assert stored(files) == before


def test_an_expired_ticket_is_refused_like_an_unknown_one(server):
    client, tickets, _ = server
    token, _ = uploads.create_ticket(tickets, "late.jpg")
    ticket = tickets / f"{uploads.ticket_id(token)}.json"
    ticket.write_text(json.dumps({"name": "late.jpg", "expires": time.time() - 1}))
    late, unknown = drop(client, token, JPEG), drop(client, "A" * 43, JPEG)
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
    # Without names of their own, the last one's is 32 MB long, and printing it hangs a GitHub runner.
    ids=["program as jpg", "page as png", "program as txt", "page as pdf", "empty", "too large"],
)
def test_a_refused_file_leaves_nothing_and_spends_the_ticket(server, name, body, status, outcome):
    client, tickets, files = server
    before = stored(files)
    token, _ = uploads.create_ticket(tickets, name)
    since = client.log.read_text()
    answer = drop(client, token, body)
    assert answer.status_code == status and "create a new one" in answer.json()["error"]
    assert stored(files) == before
    [line] = logged(client, since)
    assert line.startswith(f"upload {uploads.ticket_id(token)[:12]}: {outcome}")
    assert drop(client, token, JPEG).status_code == 404


def test_an_upload_that_breaks_off_leaves_nothing(server):
    client, tickets, files = server
    before = stored(files)
    token, _ = uploads.create_ticket(tickets, "broken.jpg")
    since = client.log.read_text()
    with begin(client, token):
        wait_for(lambda: stored(files) != before)
        [arriving] = set(stored(files)) - set(before)
        # Nothing can read it, so nothing can send it before it has been checked.
        assert arriving.stat().st_mode & 0o777 == 0o200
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
            head = f"POST /drop HTTP/1.1\r\nHost: x\r\nX-Upload-Token: {token}\r\nContent-Length: 99999\r\n\r\n"
            connection.sendall(head.encode() + JPEG)
        wait_for(lambda: len(stored(files)) == len(before) + len(in_progress))
        token, _ = uploads.create_ticket(tickets, "another.jpg")
        assert drop(client, token, JPEG).status_code == 201
    finally:
        for connection in in_progress:
            connection.close()
    wait_for(lambda: len(stored(files)) == len(before) + 1)


def test_an_upload_too_many_is_turned_away_and_keeps_its_link(server):
    client, tickets, files = server
    before = stored(files)
    in_progress = []
    try:
        for count in range(1, 65):
            token, _ = uploads.create_ticket(tickets, "open.jpg")
            in_progress.append(begin(client, token))
            wait_for(lambda: len(stored(files)) == len(before) + count)
            for path in tickets.glob("*.json"):
                path.unlink()  # or the limit on open links is what gets tried
        token, _ = uploads.create_ticket(tickets, "one-more.jpg")
        assert drop(client, token, JPEG).status_code == 503
    finally:
        for connection in in_progress:
            connection.close()
    wait_for(lambda: len(stored(files)) == len(before))
    assert drop(client, token, JPEG).status_code == 201


def test_a_refusal_waits_for_the_sender_to_hear_it_but_not_for_the_whole_file(server):
    client, _, _ = server
    with begin(client, "A" * 43, 2**24) as connection:
        answer = b""
        while not answer.endswith(b"}"):
            answer += connection.recv(1024)
        assert answer.startswith(b"HTTP/1.1 404")
        # Still open: a sender that is mid-write is not cut off before it has read the answer.
        connection.settimeout(0.2)
        with pytest.raises(TimeoutError):
            connection.recv(1024)
        connection.settimeout(5)
        with pytest.raises(OSError):
            for _ in range(256):
                connection.sendall(b"a" * 65536)


def test_a_refusal_ends_within_a_moment_when_nothing_more_comes(server):
    client, _, _ = server
    with begin(client, "A" * 43) as connection:
        while connection.recv(1024):
            pass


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
        answer = await client.post("/drop", content=stalled(), headers={"X-Upload-Token": token})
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
        answer = await client.post("/drop", content=JPEG, headers={"X-Upload-Token": token})
        monkeypatch.undo()
    assert answer.status_code == 507
    assert capsys.readouterr().err == f"upload {uploads.ticket_id(token)[:12]}: no space, 0 bytes\n"


def test_a_request_without_a_valid_link_writes_nothing(server):
    client, _, _ = server
    since = client.log.read_text()
    drop(client, "A" * 43, JPEG)
    client.get("/drop")
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect(client.socket_path)
        connection.sendall(b"not a request\r\n\r\n")
        while connection.recv(1024):
            pass
    assert logged(client, since) == []


@pytest.mark.parametrize("method", ["GET", "HEAD", "PUT", "DELETE", "OPTIONS"])
def test_nothing_can_be_read_back(server, method):
    client, tickets, _ = server
    token, _ = uploads.create_ticket(tickets, "x.jpg")
    path = drop(client, token, JPEG).json()["media_path"]
    assert client.request(method, "/drop").status_code == 405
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


def ogg_page(first_packet):
    """An Ogg stream's first page, holding one packet: a 27-byte header and a one-byte segment table."""
    return b"OggS\0\x02" + bytes(20) + b"\x01" + bytes([len(first_packet)]) + first_packet


def test_only_an_ogg_that_is_opus_is_taken():
    assert uploads.checked_name("a.ogg", ogg_page(b"OpusHead" + bytes(11))) == "a.ogg"
    for head in (ogg_page(b"\x01vorbis" + bytes(23)), b"OggS", bytes(28) + b"OpusHead"):
        with pytest.raises(uploads.UploadError, match="Ogg Opus"):
            uploads.checked_name("a.ogg", head)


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


def upload_folder(files, digit, age=0.0):
    """A folder named like an upload's, holding a file, last changed this long ago."""
    folder = files / (digit * 64)
    folder.mkdir(mode=0o700)
    (folder / "a.jpg").write_bytes(JPEG)
    os.utime(folder, (time.time() - age, time.time() - age))
    return folder


def outside_folder(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    outside.chmod(0o755)
    return outside


def test_the_sweep_deletes_old_uploads_and_nothing_of_the_users_own(tmp_path):
    files, outside = tmp_path / "files", outside_folder(tmp_path)
    (files / "photos").mkdir(parents=True)
    (files / "photos" / "a.jpg").write_bytes(JPEG)
    (files / "notes.txt").write_text("mine")
    (files / "shortcut").symlink_to(outside)
    old = time.time() - 26 * 60
    for name in ("photos", "notes.txt"):
        os.utime(files / name, (old, old))
    young = upload_folder(files, "a", age=24 * 60)
    stale = upload_folder(files, "b", age=26 * 60)
    (stale / "shut").mkdir()
    (stale / "shut" / "a.jpg").write_bytes(JPEG)
    (stale / "shut").chmod(0)
    os.utime(stale, (old, old))
    upload_folder(files, "c", age=-3600)
    (files / ("d" * 64)).write_bytes(JPEG)
    (files / ("e" * 64)).symlink_to(outside)
    upload_server.sweep(files)
    assert sorted(p.name for p in files.iterdir()) == sorted([young.name, "photos", "notes.txt", "shortcut"])
    assert (files / "photos" / "a.jpg").exists() and (outside / "keep.txt").exists()


def test_on_a_mount_of_its_own_only_young_uploads_stay(tmp_path, monkeypatch):
    files, outside = tmp_path / "files", outside_folder(tmp_path)
    files.mkdir()
    young = upload_folder(files, "a", age=24 * 60)
    upload_folder(files, "b").chmod(0)
    upload_folder(files, "c", age=-3600)
    (files / "stray").write_bytes(JPEG)
    (files / ("n" * 255)).write_bytes(JPEG)
    (files / "link").symlink_to(outside)
    (files / "shut" / "inner").mkdir(parents=True)
    (files / "shut" / "inner" / "link").symlink_to(outside)
    (files / "shut" / "inner").chmod(0)
    (files / "shut").chmod(0)
    monkeypatch.setattr(os.path, "ismount", lambda path: path == files)
    upload_server.sweep(files)
    assert [p.name for p in files.iterdir()] == [young.name]
    assert (outside / "keep.txt").read_text() == "keep" and outside.stat().st_mode & 0o777 == 0o755


def test_a_restart_keeps_an_accepted_file_and_its_link_stays_used(tmp_path):
    tickets, files, outside = tmp_path / "t", tmp_path / "f", outside_folder(tmp_path)
    tickets.mkdir()
    files.mkdir()
    (files / "notes.txt").write_text("mine")
    stale = upload_folder(files, "b", age=26 * 60)
    address = Path("/tmp") / f"wa-re-{os.getpid()}.sock"
    token, _ = uploads.create_ticket(tickets, "a.jpg")
    with running(tickets, files, address, tmp_path / "log") as client:
        accepted = Path(drop(client, token, JPEG).json()["media_path"])
    (address / "inner").mkdir(parents=True)
    (address / "inner" / "link").symlink_to(outside)

    with running(tickets, files, address, tmp_path / "log") as client:
        assert drop(client, token, JPEG).status_code == 404
    # The file outlives its link, and the start must not go by the link.
    (tickets / f"{uploads.ticket_id(token)}.json").unlink()
    with running(tickets, files, address, tmp_path / "log"):
        assert accepted.read_bytes() == JPEG
        assert not stale.exists() and (files / "notes.txt").read_text() == "mine"
    assert (outside / "keep.txt").read_text() == "keep"


def test_a_ticket_that_cannot_be_read_does_not_stop_the_start(tmp_path):
    tickets, files = tmp_path / "t", tmp_path / "f"
    tickets.mkdir()
    files.mkdir()
    (tickets / f"{'a' * 64}.json").write_text("{")
    with running(tickets, files, Path("/tmp") / f"wa-br-{os.getpid()}.sock", tmp_path / "log") as client:
        token, _ = uploads.create_ticket(tickets, "a.jpg")
        assert drop(client, token, JPEG).status_code == 201


def test_a_folder_dated_a_little_ahead_stays_and_its_link_stays_used(tmp_path):
    tickets, files = tmp_path / "t", tmp_path / "f"
    tickets.mkdir()
    files.mkdir()
    token, _ = uploads.create_ticket(tickets, "a.jpg")
    used = files / uploads.ticket_id(token)
    used.mkdir(mode=0o700)
    # As after the clock is set back.
    ahead = time.time() + 5
    os.utime(used, (ahead, ahead))
    with running(tickets, files, Path("/tmp") / f"wa-ah-{os.getpid()}.sock", tmp_path / "log") as client:
        assert drop(client, token, JPEG).status_code == 404
    assert used.is_dir()


def test_a_socket_setting_that_names_no_sock_file_stops_the_start_and_deletes_nothing(tmp_path):
    named = tmp_path / "sock"
    named.mkdir()
    (named / "keep.txt").write_text("keep")
    env = {
        "PATH": os.environ["PATH"],
        "WHATSAPP_UPLOAD_TICKETS": str(tmp_path),
        "WHATSAPP_UPLOAD_FILES": str(tmp_path),
        "WHATSAPP_UPLOAD_SOCKET": str(named),
    }
    process = subprocess.run([sys.executable, str(SERVER)], env=env, capture_output=True, text=True, timeout=10)
    assert process.returncode and "WHATSAPP_UPLOAD_SOCKET" in process.stderr and ".sock" in process.stderr
    assert (named / "keep.txt").read_text() == "keep"


def test_a_used_ticket_cannot_outlive_the_mark_that_it_was_used():
    assert uploads.KEEP_SECONDS > uploads.TICKET_SECONDS + upload_server.RECEIVE_SECONDS


UNSEEN = "\u00ad\u034f\u061c\u180e\u200b\u200c\u202e\u2060\u2066\ufe00\ufeff\ufff0\U0001d173\U000e0001\U000e0041\U000e007f\U000e0100\U000e01ef\U000e0fff"
BLANKS = ["\u115f", "\u1160", "\u2800", "\u3164", "\uffa0", "\U00016fe4", "\U0001d159", "\t", "\u00a0", "\u3000"]


def test_what_cannot_be_seen_is_taken_out_and_a_blank_is_a_plain_space():
    assert uploads.without_unseen(f"a{UNSEEN}b") == "ab"
    for blank in BLANKS:
        assert uploads.without_unseen(f"a{blank}b\nc") == "a b\nc", f"U+{ord(blank):04X}"


@pytest.mark.parametrize(
    "seen",
    [
        "\U0001f44d\U0001f3fd",
        "\U0001f468\u200d\U0001f469\u200d\U0001f467\u200d\U0001f466",
        "\U0001f468\U0001f3fd\u200d\u2695\ufe0f",
        "\u26f9\ufe0f\u200d\u2640\ufe0f",
        "\U0001f3f3\ufe0f\u200d\U0001f308",
        "\u2764\ufe0f\u200d\U0001f525",
        "\u2764\ufe0f \u263a\ufe0e \u203c\ufe0f \u2139\ufe0f \u00a9\ufe0f",
        "1\ufe0f\u20e3 #\ufe0f\u20e3 *\ufe0f\u20e3",
        "\u0915\u094d\u200d\u0937",
        " ".join(
            "\U0001f3f4" + "".join(chr(0xE0000 + ord(c)) for c in region) + "\U000e007f"
            for region in ("gbeng", "gbsct", "gbwls")
        ),
        "\u0645\u06cc\u200c\u0631\u0648\u0645 \u062e\u0627\u0646\u0647\u0654\u200c\u0627\u0634",
        "\U0001fae9 \U0001fae9\ufe0f \U0001f468\u200d\U0001fae9",
        "\U0001f642\u200d\u2194\ufe0f \U0001f642\u200d\u2195\ufe0f",
    ],
    ids=[
        "skin tone",
        "family",
        "profession",
        "two selectors",
        "flag",
        "heart",
        "symbols",
        "keycaps",
        "virama",
        "home nations",
        "persian",
        "newer emoji",
        "head shaking",
    ],
)
def test_what_a_joiner_or_selector_changes_to_the_eye_stays_whole(seen):
    assert uploads.without_unseen(f"a {seen} b {seen}") == f"a {seen} b {seen}"


@pytest.mark.parametrize(
    ("given", "seen"),
    [
        ("I\ufe0eB\ufe0fA\u200dN", "IBAN"),
        ("G\u200cB 2\ufe0f9\u200d!\ufe0f", "GB 29!"),
        ("1\ufe0f\u200d2", "12"),
        ("\ufe0f\u200da \ufe0eb\n\u200dc", "a b\nc"),
        ("\U0001f600\u200d", "\U0001f600"),
        ("\u0645\u200c \u200c\u0631 a\u200c\u0631", "\u0645 \u0631 a\u0631"),
        ("\U0001f3f4\U000e0068\U000e0069\U000e007f", "\U0001f3f4"),
        ("a\U000e0067\U000e0062\U000e0065\U000e006e\U000e0067\U000e007f", "a"),
        ("\U0001f600\u200db", "\U0001f600b"),
        ("a\u200d\U0001f600", "a\U0001f600"),
        ("\u2764\ufe0f\ufe0f\ufe0e", "\u2764\ufe0f"),
        ("\U0001f468\u200d\u200d\ufe0f\u200d\U0001f469", "\U0001f468\ufe0f\u200d\U0001f469"),
        ("\U0001f468\u200d\u200b\U0001f469", "\U0001f468\u200d\U0001f469"),
        ("\u0915\u094d\u200d \u0915\u094d\u200d\u200d\u0937", "\u0915\u094d \u0915\u094d\u200d\u0937"),
    ],
)
def test_a_joiner_or_selector_that_only_hides_something_is_taken_out(given, seen):
    assert uploads.without_unseen(given) == seen


LONG_NAME = (
    "\u0414\u043e\u0433\u043e\u0432\u043e\u0440 \u0430\u0440\u0435\u043d\u0434\u044b " * 8
    + "\u043f\u043e\u0434\u043f\u0438\u0441\u0430\u043d\u043d\u044b\u0439.pdf"
)


def test_a_handed_file_keeps_a_long_name_and_an_upload_link_does_not():
    assert 200 < len(LONG_NAME.encode()) <= uploads.MAX_NAME_BYTES
    assert uploads.drop_details("archive", urllib.parse.quote(LONG_NAME), None, None)["name"] == LONG_NAME
    assert len(uploads.clean_name(LONG_NAME).encode()) <= uploads.MAX_STEM_BYTES + len(".pdf")


@pytest.mark.parametrize(
    "stem",
    ["\u044f" * 200, "x" + "\U0001f468\u200d\U0001f469\u200d" * 40, "x" * 246 + "1\ufe0f\u20e3"],
    ids=["letters", "joined emoji", "keycap"],
)
def test_a_name_cut_to_fit_stays_the_same_when_cleaned_again(stem):
    name = uploads.clean_name(f"{stem}.pdf", handed=True)
    assert name.endswith(".pdf") and len(name.encode()) <= uploads.MAX_NAME_BYTES
    assert uploads.clean_name(name, handed=True) == name
