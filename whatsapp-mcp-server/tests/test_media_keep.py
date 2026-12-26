"""With WHATSAPP_MEDIA_KEEP_MINUTES set, no chat file stays on the disk after its use."""

import json
import os
import sqlite3
import time
from unittest.mock import Mock

import pytest

import main
import media_preview
import transcription
import whatsapp

CHAT = "15550001111@s.whatsapp.net"
TOO_LARGE = "Failed to download media: larger than 64 MB, so it is not fetched"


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


def test_the_bridges_refusal_reaches_a_copy_to_another_app(store, monkeypatch):
    database = sqlite3.connect(store / "messages.db")
    database.execute("CREATE TABLE messages (id, chat_jid, media_type, filename, timestamp)")
    database.execute("INSERT INTO messages VALUES ('m1', ?, 'video', NULL, NULL)", (CHAT,))
    database.commit()
    database.close()
    monkeypatch.setattr(whatsapp, "fetch_media", Mock(side_effect=whatsapp.NotFetchedError(TOO_LARGE)))

    with pytest.raises(whatsapp.HandoverError, match="larger than 64 MB"):
        whatsapp.media_for_handover("m1", CHAT)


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


@pytest.mark.parametrize("tool", ["download_media", "view_media", "transcribe_audio"])
async def test_the_bridges_refusal_of_a_large_file_reaches_the_caller(store, monkeypatch, tool):
    refusal = Mock(status_code=413)
    refusal.json.return_value = {"success": False, "message": TOO_LARGE}
    monkeypatch.setattr(whatsapp.requests, "post", lambda *a, **k: refusal)
    monkeypatch.setattr(transcription, "stored_transcript", lambda *_: None)
    # Another test loads whatsapp anew, after main took the class from it.
    monkeypatch.setattr(main, "NotFetchedError", whatsapp.NotFetchedError)

    result = await main.mcp.call_tool(tool, {"message_id": "m1", "chat_jid": CHAT})

    assert json.loads(result.content[0].text) == {"success": False, "message": TOO_LARGE}


@pytest.mark.parametrize("value", ["0", "-1", "soon", "1.5"])
def test_a_setting_that_is_no_number_of_minutes_is_refused(monkeypatch, value):
    monkeypatch.setenv("WHATSAPP_MEDIA_KEEP_MINUTES", value)
    with pytest.raises(ValueError, match="WHATSAPP_MEDIA_KEEP_MINUTES"):
        main.start_tidying()
