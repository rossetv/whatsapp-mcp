"""With WHATSAPP_MEDIA_KEEP_MINUTES set, no chat file stays on the disk after its use."""

import json
import os
import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import anyio
import pytest

import handover
import main
import media_preview
import transcription
import whatsapp

CHAT = "15550001111@s.whatsapp.net"
TOO_LARGE = "Failed to download media: larger than 64 MB, so it is not fetched"
DELETED = "WhatsApp no longer gives out this file, and your phone does not have it any more"


@pytest.fixture
def store(tmp_path, monkeypatch):
    folder = tmp_path / "store"
    (folder / CHAT).mkdir(parents=True)
    monkeypatch.setattr(whatsapp, "MESSAGES_DB_PATH", str(folder / "messages.db"))
    monkeypatch.setattr(main, "MESSAGES_DB_PATH", str(folder / "messages.db"))
    monkeypatch.setenv("WHATSAPP_MEDIA_KEEP_MINUTES", "15")
    monkeypatch.delenv("WHATSAPP_UPLOAD_TICKETS", raising=False)
    return folder


def chat_file(store, name, age=0):
    path = store / CHAT / name
    path.write_bytes(b"made up")
    moment = time.time() - age
    os.utime(path, (moment, moment))
    return path


def bridge_saves(monkeypatch, path, written=True):
    monkeypatch.setattr(main, "fetch_media", lambda *_: (str(path), written))


@pytest.fixture
def preview(monkeypatch):
    render = Mock(return_value=(b"picture", "png"))
    monkeypatch.setattr(media_preview, "ffmpeg_available", lambda: True)
    monkeypatch.setattr(media_preview, "render_preview", render)
    return render


@pytest.mark.parametrize("failure", [None, media_preview.PreviewError("unreadable")])
def test_a_file_fetched_to_be_viewed_is_deleted_when_the_call_ends(store, monkeypatch, preview, failure):
    path = chat_file(store, "a.jpg")
    bridge_saves(monkeypatch, path)
    preview.side_effect = failure

    answer = main.view_media("m1", CHAT)

    assert not path.exists()
    if failure:
        assert "file_path" not in answer


@pytest.mark.parametrize(("written", "minutes"), [(False, "15"), (True, "")], ids=["there before", "no setting"])
def test_viewing_leaves_a_file_it_did_not_fetch_and_all_without_the_setting(
    store, monkeypatch, preview, written, minutes
):
    monkeypatch.setenv("WHATSAPP_MEDIA_KEEP_MINUTES", minutes)
    path = chat_file(store, "a.jpg")
    bridge_saves(monkeypatch, path, written)

    main.view_media("m1", CHAT)

    assert path.exists()


@pytest.mark.parametrize("outcome", ["words", transcription.TranscriptionError("no model"), OSError("broke")])
async def test_a_voice_note_fetched_to_be_transcribed_is_deleted_whatever_came_of_it(store, monkeypatch, outcome):
    path = chat_file(store, "audio.ogg")
    bridge_saves(monkeypatch, path)
    monkeypatch.setattr(transcription, "stored_transcript", lambda *_: None)
    monkeypatch.setattr(transcription, "store_transcript", lambda *_, **__: True)
    monkeypatch.setattr(transcription, "provider_name", lambda: "openai_compatible")
    monkeypatch.setattr(transcription, "configured_model", lambda _: "m")
    monkeypatch.setattr(transcription, "transcribe_file", Mock(side_effect=[outcome]))

    if isinstance(outcome, OSError):
        with pytest.raises(OSError):
            await main.transcribe_audio("m1", CHAT)
    else:
        await main.transcribe_audio("m1", CHAT)

    assert not path.exists()


@pytest.mark.parametrize("sent", [True, False])
def test_a_chat_file_goes_once_it_was_sent_and_stays_when_it_was_not(store, monkeypatch, sent):
    path = chat_file(store, "a.pdf")
    monkeypatch.setattr(whatsapp, "_post_send", lambda payload: (sent, "answer", None))

    whatsapp.send_file("1", str(path))

    assert path.exists() is not sent


def test_a_sent_file_outside_the_chats_folders_and_a_link_stay(store, tmp_path, monkeypatch):
    own = tmp_path / "outbox.pdf"
    own.write_bytes(b"made up")
    link = store / CHAT / "link.pdf"
    link.symlink_to(chat_file(store, "a.pdf"))
    monkeypatch.setattr(whatsapp, "_post_send", lambda payload: (True, "sent", None))

    whatsapp.send_file("1", str(own))
    whatsapp.send_file("1", str(link))

    assert own.exists() and link.is_symlink()


@pytest.mark.parametrize(
    ("status", "reason", "told"),
    [
        (413, TOO_LARGE, f"{TOO_LARGE}. Skip this file and report it."),
        (410, DELETED, f"{DELETED}. For now, skip this file and report it."),
    ],
)
def test_the_bridges_refusal_reaches_a_copy_to_another_app(store, monkeypatch, status, reason, told):
    database = sqlite3.connect(store / "messages.db")
    database.execute("CREATE TABLE messages (id, chat_jid, media_type, filename, timestamp)")
    database.execute("INSERT INTO messages VALUES ('m1', ?, 'video', NULL, NULL)", (CHAT,))
    database.commit()
    database.close()
    refusal = Mock(status_code=status)
    refusal.json.return_value = {"success": False, "message": reason}
    monkeypatch.setattr(whatsapp.requests, "post", lambda *a, **k: refusal)

    with pytest.raises(whatsapp.HandoverError) as raised:
        whatsapp.media_for_handover("m1", CHAT)

    assert str(raised.value) == told


def copy_to_app(monkeypatch, path, result):
    """Copy a chat file that was on the disk already to another app, which answers with result."""
    media = whatsapp.Media(str(path), "a.pdf", "document", False, None)
    monkeypatch.setattr(main, "media_for_handover", lambda *_: media)
    monkeypatch.setattr(main.handover, "split_link", lambda *_: ("prefix", "code"))
    monkeypatch.setattr(main.handover, "copy_file", lambda *_: handover.Outcome(result, "answer"))
    return main.copy_media_to_app("m1", CHAT, "link")


@pytest.mark.parametrize(
    ("result", "minutes", "stays"),
    [("taken", "15", False), ("unclear", "15", True), ("refused", "15", True), ("taken", "", True)],
    ids=["taken", "unclear", "refused", "no setting"],
)
def test_a_chat_file_goes_once_another_app_took_it(store, monkeypatch, result, minutes, stays):
    monkeypatch.setenv("WHATSAPP_MEDIA_KEEP_MINUTES", minutes)
    path = chat_file(store, "a.pdf")

    copy_to_app(monkeypatch, path, result)

    assert path.exists() is stays


async def test_a_copy_leaves_the_file_that_is_being_transcribed(store, monkeypatch):
    path = chat_file(store, "audio.ogg")
    bridge_saves(monkeypatch, path, written=False)
    monkeypatch.setattr(transcription, "stored_transcript", lambda *_: None)
    seen = []

    def transcribe(*_):
        copy_to_app(monkeypatch, path, "taken")
        seen.append(path.exists())
        return {"success": True}

    monkeypatch.setattr(main, "_transcribe_audio", transcribe)

    await main.transcribe_audio("m1", CHAT)
    assert seen == [True]

    # Nothing reads it any more.
    copy_to_app(monkeypatch, path, "taken")
    assert not path.exists()


def test_the_sweep_takes_old_chat_files_and_nothing_else(store, tmp_path):
    old, young = chat_file(store, "old.jpg", age=16 * 60), chat_file(store, "young.jpg", age=14 * 60)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    kept = [store / "messages.db", store / "whatsapp.db", outside / "far.pdf", store / "models" / "model.bin"]
    (store / "models").mkdir()  # no chat's folder
    for path in kept:
        path.write_bytes(b"made up")
        os.utime(path, (0, 0))
    (store / CHAT / "link.pdf").symlink_to(outside / "far.pdf")
    (store / "group@g.us").symlink_to(outside)

    whatsapp.sweep_chat_files(15 * 60)

    assert not old.exists() and young.exists()
    assert all(path.exists() for path in kept)
    assert (store / CHAT / "link.pdf").is_symlink()


def test_a_waiting_copy_that_outstays_its_time_is_logged_once_without_a_name(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(main, "_told_old", set())
    uploads_folder, send_folder = tmp_path / "uploads", tmp_path / "send-files"
    monkeypatch.setenv("WHATSAPP_MEDIA_ROOTS", str(uploads_folder))
    monkeypatch.setenv("WHATSAPP_SEND_FILES", str(send_folder))
    for root, letter, age in ((uploads_folder, "a", 17), (uploads_folder, "b", 16), (send_folder, "c", 30)):
        path = root / (letter * 64) / "secret-name.pdf"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"made up")
        os.utime(path, (time.time() - age * 60,) * 2)

    main._note_old_uploads()
    main._note_old_uploads()

    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 2 and all(line.endswith(" waiting copy too old") for line in lines)


def test_a_chat_file_that_cannot_be_deleted_is_logged_once_without_a_name_when_old(store, monkeypatch, capsys):
    monkeypatch.setattr(main, "_told_old", set())
    monkeypatch.delenv("WHATSAPP_MEDIA_ROOTS", raising=False)
    monkeypatch.delenv("WHATSAPP_SEND_FILES", raising=False)
    path = chat_file(store, "secret-name.pdf", age=16 * 60)
    path.parent.chmod(0o500)  # nothing in it can be deleted
    try:
        main._tidy_once(15 * 60)
        assert "waiting copy too old" not in capsys.readouterr().err
        os.utime(path, (time.time() - 17 * 60,) * 2)
        main._tidy_once(15 * 60)
        main._tidy_once(15 * 60)
    finally:
        path.parent.chmod(0o700)

    said = capsys.readouterr().err
    assert said.count(" waiting copy too old\n") == 1 and "secret-name" not in said and CHAT not in said


@pytest.mark.parametrize("tool", ["download_media", "view_media", "transcribe_audio"])
@pytest.mark.parametrize(("status", "reason"), [(413, TOO_LARGE), (410, DELETED)])
async def test_the_bridges_refusal_of_a_file_reaches_the_caller(store, monkeypatch, tool, status, reason):
    refusal = Mock(status_code=status)
    refusal.json.return_value = {"success": False, "message": reason}
    monkeypatch.setattr(whatsapp.requests, "post", lambda *a, **k: refusal)
    monkeypatch.setattr(transcription, "stored_transcript", lambda *_: None)
    # Another test loads whatsapp anew, after main took the class from it.
    monkeypatch.setattr(main, "NotFetchedError", whatsapp.NotFetchedError)

    result = await main.mcp.call_tool(tool, {"message_id": "m1", "chat_jid": CHAT})

    assert json.loads(result.content[0].text) == {"success": False, "message": reason}


@pytest.mark.parametrize("value", ["0", "-1", "soon", "1.5"])
def test_a_setting_that_is_no_number_of_minutes_is_refused(monkeypatch, value):
    monkeypatch.setenv("WHATSAPP_MEDIA_KEEP_MINUTES", value)
    with pytest.raises(ValueError, match="WHATSAPP_MEDIA_KEEP_MINUTES"):
        main.start_tidying()


def test_a_handed_file_that_is_being_sent_is_not_logged_as_old(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(main, "_told_old", set())
    tickets, files = tmp_path / "tickets", tmp_path / "send-files"
    (tickets / "send").mkdir(parents=True)
    monkeypatch.setenv("WHATSAPP_UPLOAD_TICKETS", str(tickets))
    monkeypatch.setenv("WHATSAPP_SEND_FILES", str(files))
    monkeypatch.delenv("WHATSAPP_MEDIA_ROOTS", raising=False)
    path = files / ("a" * 64) / "a.pdf"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"made up")
    os.utime(path, (time.time() - 18 * 60,) * 2)
    (tickets / "send" / f"{'a' * 64}.claim").touch()

    main._note_old_uploads()
    assert capsys.readouterr().err == ""

    # Sent and still there: that one should have gone.
    (tickets / "send" / f"{'a' * 64}.done").touch()
    main._note_old_uploads()
    assert "waiting copy too old" in capsys.readouterr().err


def handed_out(monkeypatch, tool, path):
    """Call a tool that answers with the path of a file that was on the disk already."""
    bridge_saves(monkeypatch, path, written=False)
    if tool == "download_media":
        monkeypatch.setattr(main, "whatsapp_download_media", lambda *_: str(path))
        return main.download_media("m1", CHAT)
    monkeypatch.setattr(media_preview, "ffmpeg_available", lambda: True)
    monkeypatch.setattr(media_preview, "render_preview", Mock(side_effect=media_preview.PreviewError("unreadable")))
    return main.view_media("m1", CHAT)


@pytest.mark.parametrize("tool", ["download_media", "view_media"])
def test_a_file_whose_path_is_handed_out_gets_its_minutes_anew(store, monkeypatch, tool):
    path = chat_file(store, "a.jpg", age=14 * 60)

    assert handed_out(monkeypatch, tool, path)["file_path"] == str(path)

    assert time.time() - path.stat().st_mtime < 60


async def test_a_transcribed_file_that_stays_gets_its_minutes_anew(store, monkeypatch):
    path = chat_file(store, "audio.ogg", age=14 * 60)
    bridge_saves(monkeypatch, path, written=False)
    monkeypatch.setattr(transcription, "stored_transcript", lambda *_: None)
    monkeypatch.setattr(main, "_transcribe_audio", lambda *_: {"success": True, "file_path": str(path)})

    await main.transcribe_audio("m1", CHAT)

    assert time.time() - path.stat().st_mtime < 60


@pytest.mark.parametrize("during", ["fetch", "transcription"])
async def test_a_cancelled_transcription_leaves_no_file(store, monkeypatch, during):
    path = store / CHAT / "audio.ogg"
    entered, go_on = threading.Event(), threading.Event()

    def hold(stage):
        if stage == during:
            entered.set()
            assert go_on.wait(5)

    def fetch(*_):
        hold("fetch")
        chat_file(store, "audio.ogg")
        return str(path), True

    monkeypatch.setattr(main, "fetch_media", fetch)
    monkeypatch.setattr(main, "_transcribe_audio", lambda *_: hold("transcription") or {"success": True})
    monkeypatch.setattr(transcription, "stored_transcript", lambda *_: None)

    async with anyio.create_task_group() as calls:
        calls.start_soon(main.transcribe_audio, "m1", CHAT)
        assert await anyio.to_thread.run_sync(entered.wait, 5)
        calls.cancel_scope.cancel()
        go_on.set()

    assert not path.exists()


def test_old_chat_files_are_still_deleted_after_the_first_round(store, monkeypatch):
    stop, parked, never = threading.Event(), threading.Event(), threading.Event()

    def pause(_):
        if stop.wait(0.01):
            parked.set()
            never.wait()  # for good, so that the thread sweeps nothing after the test

    monkeypatch.setattr(main, "_TIDY_SECONDS", 0.01)
    monkeypatch.setattr(main, "time", SimpleNamespace(time=time.time, sleep=pause))
    first = chat_file(store, "first.jpg", age=16 * 60)

    main.start_tidying()
    try:
        for path in (first, None):
            path = path or chat_file(store, "later.jpg", age=16 * 60)
            deadline = time.time() + 5
            while path.exists():
                assert time.time() < deadline, f"{path.name} was not deleted"
                never.wait(0.01)
    finally:
        stop.set()
        assert parked.wait(5)
