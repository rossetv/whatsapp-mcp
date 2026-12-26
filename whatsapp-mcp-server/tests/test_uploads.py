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
from starlette.responses import JSONResponse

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


def sha(body):
    return hashlib.sha256(body).hexdigest()


def link(tickets, name, body=JPEG):
    """A token for exactly this file."""
    return uploads.create_ticket(tickets, name, len(body), sha(body))[0]


def open_link(tickets, name="open.jpg"):
    """A token for a file of which begin() sends only the start."""
    return uploads.create_ticket(tickets, name, 99999, sha(JPEG))[0]


def drop(client, token, body):
    return client.post("/drop", content=body, headers={"X-Upload-Token": token})


def folders(tmp_path):
    tickets, files = tmp_path / "t", tmp_path / "f"
    tickets.mkdir()
    files.mkdir()
    return tickets, files


@contextlib.asynccontextmanager
async def app_on(tickets, files, send=False):
    transport = httpx.ASGITransport(app=upload_server.create_app(tickets, files, send))
    async with httpx.AsyncClient(transport=transport, base_url="http://upload") as client:
        yield client


@pytest.fixture
async def here(tmp_path, monkeypatch):
    """The public socket's app, called without a process: its client, tickets and files."""
    # A refusal otherwise waits a second here for a sender that never hangs up.
    monkeypatch.setattr(upload_server, "_Refusal", JSONResponse)
    tickets, files = folders(tmp_path)
    async with app_on(tickets, files) as client:
        yield client, tickets, files


def stored(files):
    # Not rglob, which fails when a folder goes while it looks.
    return [Path(at) / name for at, _, names in os.walk(files) for name in names]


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
    token = link(tickets, "Kissel brick.jpg")

    since = client.log.read_text()
    first = drop(client, token, JPEG)
    again = drop(client, token, JPEG)

    path = Path(first.json()["media_path"])
    assert (first.status_code, again.status_code) == (201, 404)
    assert path.name == "Kissel brick.jpg" and path.parent.parent == files
    assert path.read_bytes() == JPEG
    assert (first.json()["bytes"], first.json()["sha256"]) == (len(JPEG), sha(JPEG))
    assert path.stat().st_mode & 0o777 == 0o600
    # The whole of it: no token, file name or hash, and nothing for the second try.
    [line] = logged(client, since)
    wanted = f"upload link={uploads.ticket_id(token)[:12]} kind=public bytes={len(JPEG)} outcome=stored"
    assert line.split(" ", 1)[1] == wanted


@pytest.mark.parametrize("way", ["POST /drop/{}", "GET /drop/{}", "POST /drop/", "PUT /upload"])
def test_any_other_path_is_answered_like_an_unknown_link(server, way):
    client, tickets, _ = server
    token = link(tickets, "a.jpg")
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
    token = link(tickets, "a.jpg")
    for second in (token, "A" * 43):
        headers = [("X-Upload-Token", token), ("X-Upload-Token", second)]
        assert client.post("/drop", content=JPEG, headers=headers).status_code == 404
    assert drop(client, token, JPEG).status_code == 201


def test_no_answer_is_kept_or_passed_on(server):
    client, tickets, _ = server
    token = link(tickets, "a.jpg")
    refused = link(tickets, "page.png", b"<html>")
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
    token = link(tickets, "race.png", PNG)
    codes = []
    threads = [threading.Thread(target=lambda: codes.append(drop(client, token, PNG).status_code)) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    # The others find the link in use, or used.
    assert codes.count(201) == 1 and set(codes) <= {201, 404, 503}


@pytest.mark.parametrize("token", ["", "short", "A" * 43, "../../../../etc/passwd", "A" * 42 + "/"])
def test_a_wrong_token_stores_nothing(server, token):
    client, _, files = server
    before = stored(files)
    assert drop(client, token, JPEG).status_code == 404
    assert stored(files) == before


def test_a_late_upload_is_refused_like_an_unknown_link(server):
    client, tickets, _ = server
    token, expires = uploads.create_ticket(tickets, "late.jpg", len(JPEG), sha(JPEG))
    assert 0 < expires - time.time() <= 5 * 60
    ticket = tickets / f"{uploads.ticket_id(token)}.json"
    ticket.write_text(json.dumps({**json.loads(ticket.read_text()), "expires": time.time() - 1}))
    late, unknown = drop(client, token, JPEG), drop(client, "A" * 43, JPEG)
    assert (late.status_code, late.content) == (unknown.status_code, unknown.content)


@pytest.mark.parametrize(
    ("name", "body"),
    [
        ("program.jpg", b"MZ\x90\x00" + b"\0" * 100),
        ("page.png", b"<html><script>"),
        ("program.txt", b"\x7fELF\x02\x01\x01\x00"),
        ("page.pdf", b"<html>"),
    ],
    ids=["program as jpg", "page as png", "program as txt", "page as pdf"],
)
def test_a_wrong_kind_of_content_is_refused_and_leaves_nothing(server, name, body):
    client, tickets, files = server
    before = stored(files)
    token = link(tickets, name, body)
    since = client.log.read_text()
    answer = drop(client, token, body)
    assert answer.status_code == 415 and "new link" in answer.json()["error"]
    assert stored(files) == before
    assert not (files / uploads.ticket_id(token)).exists()
    [line] = logged(client, since)
    assert line.endswith(f"bytes={len(body)} outcome=wrong kind")


def test_bound_size_another_size_is_refused_before_the_body_and_the_link_stays(server):
    client, tickets, files = server
    before = stored(files)
    token = link(tickets, "a.jpg")
    since = client.log.read_text()
    with begin(client, token, len(JPEG) + 1) as connection:
        answer = connection.recv(4096)
        while not answer.endswith(b"}"):
            answer += connection.recv(4096)
    assert answer.startswith(b"HTTP/1.1 422") and b'"wrong_size"' in answer
    assert stored(files) == before
    assert logged(client, since)[0].endswith("bytes=0 outcome=wrong size")
    assert drop(client, token, JPEG).status_code == 201


async def test_bound_size_a_body_of_no_stated_length_is_refused(here):
    client, tickets, files = here
    token = link(tickets, "a.jpg")

    async def chunks():
        yield JPEG

    answer = await client.post("/drop", content=chunks(), headers={"X-Upload-Token": token})
    assert answer.status_code == 411 and list(files.iterdir()) == []


@pytest.mark.parametrize("announced", [True, False], ids=["another size", "no size"])
async def test_bound_size_a_wrong_length_uses_up_a_try(here, announced):
    client, tickets, _ = here
    token = link(tickets, "a.jpg")

    async def chunks():
        yield JPEG

    for _ in range(upload_server.MAX_TRIES):
        answer = await drop(client, token, JPEG + b"x" if announced else chunks())
        assert answer.status_code == (422 if announced else 411)
    assert (await drop(client, token, JPEG)).status_code == 429


async def test_bound_file_another_file_of_the_same_size_is_refused_unopened(here, monkeypatch):
    client, tickets, files = here
    token = link(tickets, "a.pdf", b"%PDF-mine")

    def opened(*_):
        raise AssertionError("looked into a file that is not the promised one")

    monkeypatch.setattr(uploads, "checked_name", opened)
    answer = await drop(client, token, b"<html>abc")
    monkeypatch.undo()
    assert (answer.status_code, answer.json()["error"]) == (422, "wrong_file")
    assert list(files.iterdir()) == []
    assert (await drop(client, token, b"%PDF-mine")).status_code == 201


@pytest.mark.parametrize(
    ("size", "digest"),
    [(10, None), (None, "a" * 64), (0, "a" * 64), (uploads.MAX_BYTES + 1, "a" * 64), ("10", "a" * 64), (10, "a" * 63)],
    ids=["no hash", "no size", "empty", "too large", "size as words", "short hash"],
)
def test_a_link_is_made_only_for_a_whole_and_possible_file(tmp_path, size, digest):
    with pytest.raises(uploads.UploadError):
        uploads.create_ticket(tmp_path, "a.jpg", size, digest)
    assert not list(tmp_path.iterdir())


async def test_five_tries_and_then_the_link_takes_nothing_more(here):
    client, tickets, _ = here
    token = link(tickets, "a.jpg")
    other = b"x" * len(JPEG)
    for _ in range(upload_server.MAX_TRIES):
        assert (await drop(client, token, other)).status_code == 422
    assert (await drop(client, token, JPEG)).status_code == 429


@pytest.mark.parametrize("failing", ["mkdir", "open"])
@pytest.mark.parametrize(("error", "status"), [(errno.ENOSPC, 503), (errno.EIO, 500)], ids=["full", "broken disk"])
async def test_given_back_after_a_failure_of_the_servers_own_and_not_counted(
    here, monkeypatch, capsys, failing, error, status
):
    client, tickets, files = here
    token = link(tickets, "a.jpg")

    def fail(*args, **kwargs):
        raise OSError(error, "no")

    capsys.readouterr()
    monkeypatch.setattr(Path if failing == "mkdir" else os, failing, fail)
    answers = [await drop(client, token, JPEG) for _ in range(upload_server.MAX_TRIES)]
    monkeypatch.undo()
    assert {answer.status_code for answer in answers} == {status}
    outcome = "no room" if status == 503 else "failed"
    assert capsys.readouterr().err.count(f"outcome={outcome}\n") == upload_server.MAX_TRIES
    assert list(files.iterdir()) == []
    assert (await drop(client, token, JPEG)).status_code == 201


async def test_no_room_leaves_the_link_and_counts_what_is_still_to_come(here, monkeypatch):
    client, tickets, files = here
    token = link(tickets, "a.jpg")
    free = os.statvfs(files)
    monkeypatch.setattr(os, "statvfs", lambda _: os.statvfs_result((1, 1, 0, 0, 2 * len(JPEG), *free[5:])))
    # Another upload on the same volume, the other socket's, that has not brought all of it yet.
    other = files.parent / "send" / ("a" * 64)
    other.parent.mkdir()
    monkeypatch.setitem(upload_server._under_way, other, len(JPEG) + 1)
    answer = await drop(client, token, JPEG)
    assert (answer.status_code, answer.json()["error"], answer.headers["retry-after"]) == (503, "no_room", "30")
    assert list(files.iterdir()) == []
    upload_server._under_way[other] = len(JPEG)
    assert (await drop(client, token, JPEG)).status_code == 201


def test_busy_after_four_uploads_under_way_and_the_link_stays(server):
    client, tickets, files = server
    before = stored(files)
    in_progress = []
    try:
        for count in range(1, upload_server.MAX_PUBLIC_UPLOADS + 1):
            first = open_link(tickets)
            in_progress.append(begin(client, first))
            wait_for(lambda: len(stored(files)) == len(before) + count)
        token = link(tickets, "one-more.jpg")
        fifth, same = drop(client, token, JPEG), drop(client, first, JPEG + b"j" * (99999 - len(JPEG)))
        assert (fifth.status_code, fifth.json()["error"], fifth.headers["retry-after"]) == (503, "busy", "10")
        # The link that is being sent to is busy too, not spent.
        assert same.status_code == 503
        assert drop(client, "A" * 43, JPEG).status_code == 404
    finally:
        for connection in in_progress:
            connection.close()
    wait_for(lambda: len(stored(files)) == len(before))
    assert drop(client, token, JPEG).status_code == 201


def test_given_back_after_an_upload_that_breaks_off(server):
    client, tickets, files = server
    before = stored(files)
    body = JPEG + b"j" * (99999 - len(JPEG))
    token = link(tickets, "broken.jpg", body)
    since = client.log.read_text()
    with begin(client, token):
        wait_for(lambda: stored(files) != before)
        [arriving] = set(stored(files)) - set(before)
        # Nothing can read it, so nothing can send it before it has been checked.
        assert arriving.stat().st_mode & 0o777 == 0o200
    wait_for(lambda: logged(client, since))
    wait_for(lambda: stored(files) == before)
    assert logged(client, since)[0].endswith(f"bytes={len(JPEG)} outcome=broken off")
    assert drop(client, token, body).status_code == 201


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


async def stalling(seconds):
    yield JPEG[:10]
    await asyncio.sleep(seconds)
    yield JPEG[10:]


async def test_slow_senders_are_cut_off_and_given_the_link_back(here, monkeypatch, capsys):
    client, tickets, files = here
    monkeypatch.setattr(upload_server, "SLOW_GRACE_SECONDS", 0.05)
    token = link(tickets, "slow.jpg")
    headers = {"X-Upload-Token": token, "Content-Length": str(len(JPEG))}
    answer = await client.post("/drop", content=stalling(30), headers=headers)
    assert answer.status_code == 408 and list(files.iterdir()) == []
    assert "bytes=10 outcome=too slow" in capsys.readouterr().err
    assert (await drop(client, token, JPEG)).status_code == 201


async def test_slow_is_judged_by_the_size_of_the_file(here, monkeypatch):
    client, tickets, _ = here
    monkeypatch.setattr(upload_server, "SLOW_GRACE_SECONDS", 0)
    monkeypatch.setattr(upload_server, "SLOW_BYTES_A_SECOND", len(JPEG) / 5)
    headers = {"X-Upload-Token": link(tickets, "a.jpg"), "Content-Length": str(len(JPEG))}
    assert (await client.post("/drop", content=stalling(0.1), headers=headers)).status_code == 201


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
    token = link(tickets, "x.jpg")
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
        uploads.create_ticket(tmp_path, name, 1, "a" * 64)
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
    def make():
        uploads.create_ticket(tmp_path, "a.png", 1, "a" * 64)

    for _ in range(uploads.MAX_LIVE_TICKETS):
        make()
    with pytest.raises(uploads.UploadError):
        make()
    age(*tmp_path.iterdir(), seconds=uploads.PUBLIC_SECONDS + 1)
    make()
    age(*tmp_path.iterdir(), seconds=uploads.KEEP_SECONDS + 1)
    make()
    assert len(list(tmp_path.iterdir())) == 1


def age(*paths, seconds):
    for path in paths:
        os.utime(path, (time.time() - seconds, time.time() - seconds))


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
    upload_server.sweep(tmp_path / "t", files)
    assert sorted(p.name for p in files.iterdir()) == sorted([young.name, "photos", "notes.txt", "shortcut"])
    assert (files / "photos" / "a.jpg").exists() and (outside / "keep.txt").exists()


def test_on_a_mount_of_its_own_only_young_uploads_stay(tmp_path, monkeypatch):
    files, outside = tmp_path / "files", outside_folder(tmp_path)
    files.mkdir()
    young = upload_folder(files, "a", age=24 * 60)
    upload_folder(files, "b", age=26 * 60).chmod(0)
    upload_folder(files, "c", age=-3600)
    (files / "stray").write_bytes(JPEG)
    (files / ("n" * 255)).write_bytes(JPEG)
    (files / "link").symlink_to(outside)
    (files / "shut" / "inner").mkdir(parents=True)
    (files / "shut" / "inner" / "link").symlink_to(outside)
    (files / "shut" / "inner").chmod(0)
    (files / "shut").chmod(0)
    monkeypatch.setattr(os.path, "ismount", lambda path: path == files)
    upload_server.sweep(tmp_path / "t", files)
    assert [p.name for p in files.iterdir()] == [young.name]
    assert (outside / "keep.txt").read_text() == "keep" and outside.stat().st_mode & 0o777 == 0o755


def test_cleared_at_a_start_and_a_stored_link_stays_used(tmp_path):
    tickets, files = folders(tmp_path)
    outside = outside_folder(tmp_path)
    (files / "notes.txt").write_text("mine")
    stale = upload_folder(files, "b", age=26 * 60)
    address = Path("/tmp") / f"wa-re-{os.getpid()}.sock"
    token = link(tickets, "a.jpg")
    cut_off = link(tickets, "cut.jpg")
    with running(tickets, files, address, tmp_path / "log") as client:
        accepted = Path(drop(client, token, JPEG).json()["media_path"])
    # What a restart in the middle of an upload leaves.
    half = files / uploads.ticket_id(cut_off)
    half.mkdir(mode=0o700)
    (half / ".partial").write_bytes(JPEG[:10])
    (address / "inner").mkdir(parents=True)
    (address / "inner" / "link").symlink_to(outside)

    with running(tickets, files, address, tmp_path / "log") as client:
        assert not accepted.exists() and accepted.parent.is_dir()
        assert drop(client, token, JPEG).status_code == 404
        assert drop(client, cut_off, JPEG).status_code == 201
    assert not stale.exists() and (files / "notes.txt").read_text() == "mine"
    assert (outside / "keep.txt").read_text() == "keep"


async def test_cleared_once_sent_or_after_fifteen_minutes(here):
    client, tickets, files = here
    sent, unused = [
        Path((await drop(client, link(tickets, name), JPEG)).json()["media_path"]) for name in ("s.jpg", "u.jpg")
    ]
    age(unused, seconds=uploads.WAIT_SECONDS - 5)
    upload_server.sweep(tickets, files)
    assert sent.exists() and unused.exists()

    uploads.mark_sent(tickets, sent)
    upload_server.sweep(tickets, files)
    assert not sent.exists() and unused.exists()
    age(unused, seconds=uploads.WAIT_SECONDS + 1)
    upload_server.sweep(tickets, files)
    assert not unused.exists()
    # The emptied folder is what keeps a stored link used.
    assert sent.parent.is_dir() and unused.parent.is_dir()


def test_a_copy_that_outstayed_its_time_is_told_of_once_without_its_name(tmp_path, capsys):
    tickets, files = folders(tmp_path)
    folder = upload_folder(files, "a")
    age(folder / "a.jpg", seconds=17 * 60 + 1)
    # Held where it is, as a claimed file is.
    for _ in range(2):
        upload_server._sweep(files, lambda *_: False, everything=False)
    [line] = capsys.readouterr().err.splitlines()
    assert line.endswith(" waiting copy too old") and "a.jpg" not in line


def test_the_log_says_when_a_link_was_made_and_of_whose_file(tmp_path, capsys):
    token, _ = uploads.create_ticket(tmp_path, "Secret plan.jpg", 5, "b" * 64)
    code, _, _ = uploads.create_send_ticket(tmp_path)
    lines = capsys.readouterr().err.splitlines()
    assert [line.split(" ", 1)[1] for line in lines] == [
        f"upload link={uploads.ticket_id(token)[:12]} kind=public bytes=5 outcome=made",
        f"upload link={uploads.ticket_id(code)[:12]} kind=app bytes=0 outcome=made",
    ]


async def test_wrong_door_and_the_giver_in_the_log_of_a_handed_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(upload_server, "_Refusal", JSONResponse)
    tickets, files = folders(tmp_path)
    code, _, _ = uploads.create_send_ticket(tickets)
    headers = {"X-Upload-Token": code, "X-Drop-From": "archive", "X-Drop-Name": "a.jpg"}
    async with app_on(tickets, files) as public:
        assert (await public.post("/drop", content=JPEG, headers=headers)).status_code == 404
    capsys.readouterr()
    async with app_on(tickets, files, send=True) as inside:
        assert (await inside.post("/drop", content=JPEG, headers=headers)).status_code == 201
    assert f"kind=app from=archive bytes={len(JPEG)} outcome=stored" in capsys.readouterr().err


async def test_an_uploaded_file_answers_for_its_own_size_and_hash(here):
    client, tickets, files = here
    # A JPEG called .png is renamed, and is still the file of its link.
    path = (await drop(client, link(tickets, "a.png"), JPEG)).json()["media_path"]
    assert uploads.upload_ticket(tickets, path) == (len(JPEG), sha(JPEG))
    assert uploads.upload_ticket(tickets, files / ("a" * 64) / "a.jpg") is None
    assert uploads.upload_ticket(tickets, "/etc/hosts") is None

    assert not uploads.is_unclear(tickets, path)
    uploads.mark_unclear(tickets, path)
    assert uploads.is_unclear(tickets, path)
    upload_server.sweep(tickets, files)
    assert Path(path).exists()


async def test_a_claim_given_back_can_be_taken_again(tmp_path, monkeypatch):
    monkeypatch.setattr(upload_server, "_Refusal", JSONResponse)
    tickets, files = folders(tmp_path)
    code, file_id, _ = uploads.create_send_ticket(tickets)
    headers = {"X-Upload-Token": code, "X-Drop-From": "archive", "X-Drop-Name": "a.jpg"}
    async with app_on(tickets, files, send=True) as inside:
        await inside.post("/drop", content=JPEG, headers=headers)
    assert uploads.claim_send_file(tickets, files, file_id)
    assert uploads.claim_send_file(tickets, files, file_id) is None
    uploads.release_send_file(tickets, file_id)
    assert uploads.claim_send_file(tickets, files, file_id)


def test_a_ticket_that_cannot_be_read_does_not_stop_the_start(tmp_path):
    tickets, files = tmp_path / "t", tmp_path / "f"
    tickets.mkdir()
    files.mkdir()
    (tickets / f"{'a' * 64}.json").write_text("{")
    with running(tickets, files, Path("/tmp") / f"wa-br-{os.getpid()}.sock", tmp_path / "log") as client:
        assert drop(client, link(tickets, "a.jpg"), JPEG).status_code == 201


def test_a_folder_dated_a_little_ahead_stays_and_its_link_stays_used(tmp_path):
    tickets, files = tmp_path / "t", tmp_path / "f"
    tickets.mkdir()
    files.mkdir()
    token = link(tickets, "a.jpg")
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
    longest = upload_server.SLOW_GRACE_SECONDS + uploads.MAX_BYTES / upload_server.SLOW_BYTES_A_SECOND
    assert uploads.KEEP_SECONDS > uploads.PUBLIC_SECONDS + longest + uploads.WAIT_SECONDS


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


@pytest.mark.parametrize("send", [False, True], ids=["public", "for apps"])
async def test_reading_stops_once_more_came_than_was_announced(tmp_path, monkeypatch, send):
    monkeypatch.setattr(upload_server, "_Refusal", JSONResponse)
    tickets, files = folders(tmp_path)
    if send:
        token = uploads.create_send_ticket(tickets)[0]
    else:
        token = link(tickets, "a.jpg")
    given = {"X-Upload-Token": token, "X-Drop-From": "archive", "X-Drop-Name": "a.jpg"}
    # With a chunked body the length that is announced does not bound what arrives.
    given |= {"Content-Length": str(len(JPEG)), "Transfer-Encoding": "chunked"}
    read = []

    async def body():
        for _ in range(50):
            read.append(None)
            yield JPEG

    async with app_on(tickets, files, send) as client:
        answer = await client.post("/drop", content=body(), headers=given)

    assert answer.status_code == 422
    assert answer.json()["error"] == ("More came than the length that was announced." if send else "wrong_size")
    assert len(read) == 2 and stored(files) == []


async def test_the_tries_of_a_link_that_is_gone_are_forgotten(tmp_path, monkeypatch):
    monkeypatch.setattr(upload_server, "_Refusal", JSONResponse)
    monkeypatch.setattr(upload_server, "SWEEP_SECONDS", 0.01)
    tickets, files = folders(tmp_path)
    app = upload_server.create_app(tickets, files)
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=transport, base_url="http://u") as client:
        assert (await drop(client, link(tickets, "a.jpg"), b"x" * len(JPEG))).status_code == 422
        await asyncio.sleep(0.05)
        assert len(app.state.tries) == 1  # the link is still good
        later = time.time() + uploads.PUBLIC_SECONDS + 1
        monkeypatch.setattr(upload_server.time, "time", lambda: later)
        async with asyncio.timeout(5):
            while app.state.tries:
                await asyncio.sleep(0.01)


def test_a_handed_file_that_is_being_sent_is_not_told_of_as_old(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(upload_server, "_told_old", set())
    tickets, files = folders(tmp_path)
    _, file_id, _ = uploads.create_send_ticket(tickets)
    folder = files / file_id
    folder.mkdir()
    (folder / "a.jpg").write_bytes(JPEG)
    uploads.write_json(folder / uploads.RECORD, {"expires": 0})
    age(folder / "a.jpg", seconds=17 * 60 + 1)
    claim = uploads.send_folder(tickets) / f"{file_id}.claim"
    claim.touch()
    capsys.readouterr()

    upload_server.sweep_send(tickets, files)

    assert "too old" not in capsys.readouterr().err and (folder / "a.jpg").exists()


def test_a_send_link_is_made_though_a_mark_goes_while_the_marks_are_counted(tmp_path):
    marks = uploads.send_folder(tmp_path)
    marks.mkdir()
    # Listed but gone when looked at, as a claim that another send has just given back.
    (marks / f"{'a' * 64}.claim").symlink_to(marks / "gone")

    code, _, _ = uploads.create_send_ticket(tmp_path)

    assert uploads.read_send_ticket(tmp_path, code)
