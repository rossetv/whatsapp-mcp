"""Send tickets: files that another app hands over, which wait until a send of them is approved."""

import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
from starlette.responses import JSONResponse

import main
import upload_server
import uploads
import whatsapp
from uploads import SendState

PDF = b"%PDF-1.7\n" + b"p" * 3000
SERVER = Path(upload_server.__file__)


def folders(tmp_path):
    made = [tmp_path / name for name in ("tickets", "uploads", "send")]
    for path in made:
        path.mkdir()
    return made


def environment(tickets, files, send_files, address, send_address):
    return {
        "PATH": os.environ["PATH"],
        "WHATSAPP_UPLOAD_TICKETS": str(tickets),
        "WHATSAPP_UPLOAD_FILES": str(files),
        "WHATSAPP_UPLOAD_SOCKET": str(address),
        "WHATSAPP_SEND_FILES": str(send_files),
        "WHATSAPP_SEND_SOCKET": str(send_address),
    }


def client_of(address):
    return httpx.Client(transport=httpx.HTTPTransport(uds=str(address)), base_url="http://upload")


def headers(token, giver="archive", name="Boiler%20warranty.pdf", **more):
    given = {"X-Upload-Token": token, "X-Drop-From": giver, "X-Drop-Name": name}
    given |= {f"X-Drop-{key.title()}": value for key, value in more.items()}
    return {key: value for key, value in given.items() if value is not None}


@pytest.fixture
def app(tmp_path, monkeypatch):
    """The send socket's app, called without a process."""
    # A refusal otherwise waits a second here for a sender that never hangs up.
    monkeypatch.setattr(upload_server, "_Refusal", JSONResponse)
    tickets, _, files = folders(tmp_path)
    transport = httpx.ASGITransport(app=upload_server.create_app(tickets, files, send=True))
    return httpx.AsyncClient(transport=transport, base_url="http://upload"), tickets, files


async def hand_over(app, body=PDF, **details):
    client, tickets, _ = app
    token, file_id, _ = uploads.create_send_ticket(tickets)
    answer = await client.post("/drop", content=body, headers=headers(token, **details))
    assert answer.status_code == 201, answer.text
    return file_id


def test_each_socket_takes_only_its_own_kind_of_ticket_and_a_finished_file_goes(tmp_path):
    tickets, files, send_files = folders(tmp_path)
    address, send_address = (Path("/tmp") / f"wa-{kind}-{os.getpid()}.sock" for kind in ("pub", "snd"))
    env = environment(tickets, files, send_files, address, send_address)
    process = subprocess.Popen([sys.executable, str(SERVER)], env=env)
    try:
        deadline = time.time() + 15
        while not (address.is_socket() and send_address.is_socket()):
            assert process.poll() is None and time.time() < deadline, "the server did not start"
            time.sleep(0.05)
        with client_of(address) as public, client_of(send_address) as inside:
            ordinary, _ = uploads.create_ticket(tickets, "plain.pdf", len(PDF), hashlib.sha256(PDF).hexdigest())
            code, file_id, _ = uploads.create_send_ticket(tickets)
            unknown = public.post("/drop", content=PDF, headers=headers("A" * 43))
            for client, token in ((public, code), (inside, ordinary)):
                crossed = client.post("/drop", content=PDF, headers=headers(token))
                assert (crossed.status_code, crossed.content) == (404, unknown.content)

            # On the public socket the headers say nothing: the ticket's name stands.
            plain = public.post("/drop", content=PDF, headers=headers(ordinary))
            assert Path(plain.json()["media_path"]).parent.parent == files
            assert Path(plain.json()["media_path"]).name == "plain.pdf"
            handed = inside.post("/drop", content=PDF, headers=headers(code))
            assert handed.status_code == 201 and "media_path" not in handed.json()

            found = uploads.claim_send_file(tickets, send_files, file_id)
            assert found.path.parent.parent == send_files
            uploads.finish_send_file(tickets, file_id)
            deadline = time.time() + 6
            while found.path.exists():
                assert time.time() < deadline, "the finished file was not deleted"
                time.sleep(0.05)
            assert inside.post("/drop", content=PDF, headers=headers(code)).status_code == 404
    finally:
        process.terminate()
        process.wait(10)
        address.unlink(missing_ok=True)
        send_address.unlink(missing_ok=True)


async def test_a_handed_over_file_is_told_of_as_its_headers_and_content_say(app):
    client, tickets, files = app
    code, file_id, expires = uploads.create_send_ticket(tickets)
    assert uploads.read_send_file(tickets, files, file_id) == (SendState.NOT_ARRIVED, None)
    assert uploads.TOKEN.fullmatch(code) and code not in file_id and not uploads.TOKEN.fullmatch(file_id)

    name = "..%2F%D1%84%D0%BE%D1%82%D0%BE.png"  # a path, and a JPEG called .png
    body = b"\xff\xd8\xff\xe0" + b"j" * 100
    given = headers(code, giver="icloud", name=name, since="2025-03-03T11:00:00+01:00", place="mail")
    assert (await client.post("/drop", content=body, headers=given)).status_code == 201

    state, found = uploads.read_send_file(tickets, files, file_id)
    assert state is SendState.HERE
    assert (found.name, found.content_type, found.origin, found.place) == ("фото.jpg", "image/jpeg", "icloud", "mail")
    assert (found.since, found.expires) == (1740996000, expires)
    assert (found.size, found.sha256) == (len(body), hashlib.sha256(body).hexdigest())
    assert found.path.read_bytes() == body


@pytest.mark.parametrize("giver", [None, "", "budget2", "claude"])
async def test_a_file_from_nobody_on_the_list_is_answered_like_an_unknown_link(app, giver):
    client, tickets, files = app
    code, _, _ = uploads.create_send_ticket(tickets)
    answer = await client.post("/drop", content=PDF, headers=headers(code, giver=giver))
    unknown = await client.post("/drop", content=PDF, headers=headers("A" * 43))
    assert (answer.status_code, answer.content) == (404, unknown.content)
    assert list(files.iterdir()) == []


@pytest.mark.parametrize(
    "wrong",
    [
        {"name": None},
        {"name": "%ff.pdf"},
        {"name": "a" * 252 + ".pdf"},
        {"since": "yesterday"},
        {"since": "2025-02-30T10:00:00Z"},
        {"since": "2025-03-03T10:00:00"},
        {"since": "2999-01-01T00:00:00Z"},
        {"place": "mail"},
        {"giver": "icloud", "place": "desktop"},
    ],
    ids=["none", "not utf8", "too long", "words", "no such day", "no zone", "future", "app", "place"],
)
async def test_headers_that_are_wrong_are_refused_and_spend_nothing(app, wrong):
    client, tickets, files = app
    code, _, _ = uploads.create_send_ticket(tickets)
    answer = await client.post("/drop", content=PDF, headers=headers(code, **wrong))
    assert answer.status_code == 400 and answer.json()["error"]
    assert list(files.iterdir()) == []
    assert (await client.post("/drop", content=PDF, headers=headers(code))).status_code == 201


@pytest.mark.parametrize("name", ["photos.zip", "notes"], ids=["kind not taken", "no ending"])
async def test_a_kind_that_is_not_taken_is_answered_415_and_spends_nothing(app, name):
    client, tickets, files = app
    code, _, _ = uploads.create_send_ticket(tickets)
    answer = await client.post("/drop", content=PDF, headers=headers(code, name=name))
    assert answer.status_code == 415 and "link" not in answer.json()["error"]
    assert list(files.iterdir()) == []
    assert (await client.post("/drop", content=PDF, headers=headers(code))).status_code == 201


@pytest.mark.parametrize(
    ("body", "status"),
    [(b"<html>", 415), (b"", 415), (b"%PDF-" + b"p" * uploads.MAX_BYTES, 413)],
    ids=["another content", "empty", "too large"],
)
async def test_an_app_that_hands_over_a_refused_file_is_not_told_to_get_a_new_link(app, body, status):
    client, tickets, _ = app
    code, _, _ = uploads.create_send_ticket(tickets)
    answer = await client.post("/drop", content=body, headers=headers(code))
    assert answer.status_code == status and "link" not in answer.json()["error"]


async def test_content_that_does_not_match_the_name_is_refused_and_gone(app):
    client, tickets, files = app
    code, file_id, _ = uploads.create_send_ticket(tickets)
    assert (await client.post("/drop", content=b"<html>", headers=headers(code))).status_code == 415
    assert list(files.iterdir()) == []
    # A try that stored nothing gives the link back.
    assert uploads.read_send_file(tickets, files, file_id) == (SendState.NOT_ARRIVED, None)


async def test_only_so_many_wait_at_once_and_the_one_turned_away_keeps_its_link(app):
    client, tickets, files = app
    waiting = [await hand_over(app) for _ in range(upload_server.MAX_WAITING)]
    code, _, _ = uploads.create_send_ticket(tickets)
    full = await client.post("/drop", content=PDF, headers=headers(code))
    # The other apps pass on "error" alone.
    assert full.status_code == 503 and "15 minutes" in full.json()["error"]
    assert full.headers["retry-after"] == "10"
    uploads.finish_send_file(tickets, waiting[0])
    upload_server.sweep_send(tickets, files)
    assert (await client.post("/drop", content=PDF, headers=headers(code))).status_code == 201


@pytest.mark.parametrize("why", ["busy", "no room"])
async def test_an_app_that_is_to_wait_is_told_so_in_the_error(app, monkeypatch, why):
    client, _, files = app
    code, file_id, _ = uploads.create_send_ticket(app[1])
    if why == "busy":
        monkeypatch.setitem(upload_server._under_way, files / file_id, 1)
    else:
        monkeypatch.setattr(upload_server, "_room", lambda *_: False)
    answer = await client.post("/drop", content=PDF, headers=headers(code))
    assert answer.status_code == 503 and "same link" in answer.json()["error"]


async def test_only_one_of_many_claims_a_file(app):
    _, tickets, files = app
    file_id = await hand_over(app)
    start, got = threading.Barrier(8), []

    def claim():
        start.wait()
        got.append(uploads.claim_send_file(tickets, files, file_id))

    threads = [threading.Thread(target=claim) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len([found for found in got if found]) == 1


async def test_a_file_is_deleted_when_its_time_is_up_unless_claimed_and_then_not_much_later(app, monkeypatch):
    _, tickets, files = app
    start = time.time()
    unclaimed, claimed = await hand_over(app), await hand_over(app)
    found = uploads.claim_send_file(tickets, files, claimed)
    taken = start + uploads.TICKET_SECONDS - 10  # claimed just before its time is up
    os.utime(tickets / "send" / f"{claimed}.claim", (taken, taken))

    def at(seconds):
        monkeypatch.setattr(time, "time", lambda: start + seconds)
        upload_server.sweep_send(tickets, files)
        return [any((files / file_id).iterdir()) for file_id in (unclaimed, claimed)]

    assert at(uploads.TICKET_SECONDS - 5) == [True, True]
    assert at(uploads.TICKET_SECONDS + 5) == [False, True]
    assert uploads.read_send_file(tickets, files, unclaimed) == (SendState.EXPIRED, None)
    assert uploads.claim_send_file(tickets, files, unclaimed) is None
    assert at(taken - start + uploads.CLAIM_SECONDS - 3) == [False, True]
    assert found.path.exists()
    assert at(taken - start + uploads.CLAIM_SECONDS + 3) == [False, False]


async def test_neither_side_keeps_a_file_through_its_restart(app):
    client, tickets, files = app
    ordinary, _ = uploads.create_ticket(tickets, "kept.pdf", len(PDF), hashlib.sha256(PDF).hexdigest())

    code, file_id, _ = uploads.create_send_ticket(tickets)
    await client.post("/drop", content=PDF, headers=headers(code))
    upload_server.sweep_send(tickets, files, everything=True)  # the upload server's start
    assert uploads.read_send_file(tickets, files, file_id) == (SendState.UNKNOWN, None)
    assert (await client.post("/drop", content=PDF, headers=headers(code))).status_code == 404

    file_id = await hand_over(app)
    uploads.clear_send_tickets(tickets)  # the MCP server's start
    assert uploads.read_send_file(tickets, files, file_id) == (SendState.UNKNOWN, None)
    upload_server.sweep_send(tickets, files)
    assert [path for path in files.rglob("*") if path.is_file()] == []
    assert uploads.read_ticket(tickets, ordinary)["name"] == "kept.pdf"


@pytest.mark.parametrize("file_id", ["", "..", "../" * 21 + "x", "A" * 43, "0" * 64])
def test_an_id_that_names_no_file_is_unknown_and_marks_nothing(tmp_path, file_id):
    tickets, _, files = folders(tmp_path)
    uploads.create_send_ticket(tickets)
    before = sorted(tmp_path.rglob("*"))
    assert uploads.read_send_file(tickets, files, file_id) == (SendState.UNKNOWN, None)
    assert uploads.claim_send_file(tickets, files, file_id) is None
    if file_id != "0" * 64:
        uploads.finish_send_file(tickets, file_id)
    assert sorted(tmp_path.rglob("*")) == before


@pytest.mark.parametrize(
    "change",
    [
        {"WHATSAPP_SEND_SOCKET": None},
        {"WHATSAPP_SEND_FILES": None},
        {"WHATSAPP_SEND_FILES": "uploads/send"},
        {"WHATSAPP_SEND_SOCKET": "public.sock"},
    ],
    ids=["no socket", "no folder", "nested folder", "one socket for both"],
)
def test_send_settings_that_would_mix_the_two_kinds_stop_the_start(tmp_path, change):
    tickets, files, send_files = folders(tmp_path)
    env = environment(tickets, files, send_files, tmp_path / "public.sock", tmp_path / "send.sock")
    for key, value in change.items():
        if value is None:
            del env[key]
        else:
            env[key] = str(tmp_path / value)
    process = subprocess.run([sys.executable, str(SERVER)], env=env, capture_output=True, text=True, timeout=10)
    assert process.returncode and "WHATSAPP_SEND" in process.stderr
    assert not (tmp_path / "public.sock").exists()


def test_a_send_socket_that_cannot_start_takes_the_whole_server_down(tmp_path):
    tickets, files, _ = folders(tmp_path)
    address, send_address = (Path("/tmp") / f"wa-{kind}-{os.getpid()}.sock" for kind in ("pubx", "sndx"))
    env = environment(tickets, files, tmp_path / "missing", address, send_address)
    try:
        assert subprocess.run([sys.executable, str(SERVER)], env=env, capture_output=True, timeout=10).returncode
    finally:
        address.unlink(missing_ok=True)
        send_address.unlink(missing_ok=True)


def test_a_send_ticket_holds_no_code(tmp_path):
    tickets, _, _ = folders(tmp_path)
    code, _, _ = uploads.create_send_ticket(tickets)
    [ticket] = (tickets / "send").iterdir()
    assert code not in ticket.name + ticket.read_text()
    assert json.loads(ticket.read_text()).keys() == {"id", "expires"}


@pytest.fixture
def uploaded(tmp_path, monkeypatch):
    """A file that came in by its own link."""
    tickets, files, _ = folders(tmp_path)
    monkeypatch.setenv("WHATSAPP_UPLOAD_TICKETS", str(tickets))
    monkeypatch.delenv("WHATSAPP_MEDIA_KEEP_MINUTES", raising=False)
    token, _ = uploads.create_ticket(tickets, "a.pdf", len(PDF), hashlib.sha256(PDF).hexdigest())
    path = files / uploads.ticket_id(token) / "a.pdf"
    path.parent.mkdir()
    path.write_bytes(PDF)
    return tickets, path


def test_an_upload_is_marked_before_the_bridge_is_called(uploaded, monkeypatch):
    tickets, path = uploaded

    def dies(*_, **__):
        raise SystemExit("the server died")

    monkeypatch.setattr(whatsapp.requests, "post", dies)
    with pytest.raises(SystemExit):
        whatsapp.send_file("1", str(path))

    assert uploads.is_unclear(tickets, path)
    success, message, _ = whatsapp.send_file("1", str(path))
    assert not success and "after_asking=true" in message


def test_any_failure_of_the_call_to_the_bridge_leaves_the_upload_marked(uploaded, monkeypatch):
    tickets, path = uploaded

    def breaks(*_, **__):
        raise OSError("broke on the way")

    monkeypatch.setattr(whatsapp.requests, "post", breaks)
    for send in (whatsapp.send_file, whatsapp.send_audio_message):
        uploads.unmark_unclear(tickets, path)
        monkeypatch.setattr(whatsapp.audio, "convert_to_opus_ogg_temp", lambda source: source + ".ogg")
        monkeypatch.setattr(whatsapp.shutil, "which", lambda _: "ffmpeg")
        success, message, _ = send("1", str(path))
        assert not success and whatsapp.MAYBE in message and uploads.is_unclear(tickets, path)


def test_a_sure_failure_after_an_unclear_send_keeps_the_mark(uploaded, monkeypatch):
    tickets, path = uploaded
    uploads.mark_unclear(tickets, path)
    monkeypatch.setattr(whatsapp, "_post_send", lambda _: (False, "no such contact", None))

    whatsapp.send_file("1", str(path), after_asking=True)

    assert uploads.is_unclear(tickets, path)


def test_an_upload_that_was_sent_is_not_sent_again(uploaded, monkeypatch):
    _, path = uploaded
    calls = []
    monkeypatch.setattr(whatsapp, "_post_send", lambda payload: (calls.append(payload), (True, "sent", "ID"))[1])
    assert whatsapp.send_file("1", str(path))[0]

    for send in (whatsapp.send_file, whatsapp.send_audio_message):
        success, message, _ = send("2", str(path), after_asking=True)
        assert not success and "already sent" in message and "list_messages" in message
    assert len(calls) == 1


async def test_a_retry_after_the_sent_copy_is_gone_is_not_told_to_upload_again(uploaded, monkeypatch):
    _, path = uploaded
    monkeypatch.setenv("WHATSAPP_UPLOAD_URL", "https://example.test/drop")
    monkeypatch.setattr(whatsapp, "_post_send", lambda _: (True, "sent", "ID"))
    assert (await main.send_file("1", str(path)))["success"]
    path.unlink()

    answer = await main.send_file("1", str(path))

    assert not answer["success"] and "already sent" in answer["message"]
    assert "missing" not in answer["message"] and "deleted after" not in answer["message"]
