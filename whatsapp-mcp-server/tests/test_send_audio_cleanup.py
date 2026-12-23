"""send_audio_message converts non-.ogg input to a temp file that must be
removed after the bridge call, on both success and failure paths."""

import hashlib
import os
from pathlib import Path

import pytest

import whatsapp


class _Resp:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {"success": True, "message": "ok"}
        self.text = text

    def json(self):
        return self._payload


@pytest.fixture(autouse=True)
def ffmpeg_installed(monkeypatch):
    # The conversion is faked, so these tests must not depend on the machine having it.
    monkeypatch.setattr(whatsapp.shutil, "which", lambda name: f"/usr/bin/{name}")


@pytest.mark.parametrize(("status_code", "expected_success"), [(200, True), (500, False)])
def test_send_audio_removes_converted_temp_file(tmp_path, monkeypatch, status_code, expected_success):
    src = tmp_path / "voice.mp3"
    src.write_bytes(b"not really mp3")
    converted = tmp_path / "converted.ogg"

    def fake_convert(path):
        converted.write_bytes(b"ogg")
        return str(converted)

    monkeypatch.setattr(whatsapp.audio, "convert_to_opus_ogg_temp", fake_convert)
    monkeypatch.setattr(whatsapp.requests, "post", lambda *a, **k: _Resp(status_code=status_code))

    success, _, _ = whatsapp.send_audio_message("12025551234", str(src))

    assert success is expected_success
    assert not os.path.exists(converted)
    assert src.exists()  # the caller's original file is never touched


def test_send_audio_removes_converted_temp_file_after_request_exception(tmp_path, monkeypatch):
    src = tmp_path / "voice.mp3"
    src.write_bytes(b"not really mp3")
    converted = tmp_path / "converted.ogg"

    def fake_convert(path):
        converted.write_bytes(b"ogg")
        return str(converted)

    def raise_request_exception(*args, **kwargs):
        raise whatsapp.requests.RequestException("bridge unavailable")

    monkeypatch.setattr(whatsapp.audio, "convert_to_opus_ogg_temp", fake_convert)
    monkeypatch.setattr(whatsapp.requests, "post", raise_request_exception)

    success, message, _ = whatsapp.send_audio_message("12025551234", str(src))

    assert success is False
    assert message == f"Request error: bridge unavailable. {whatsapp.MAYBE}"
    assert not os.path.exists(converted)
    assert src.exists()  # the caller's original file is never touched


def test_send_audio_leaves_native_ogg_in_place(tmp_path, monkeypatch):
    src = tmp_path / "voice.ogg"
    src.write_bytes(b"ogg")
    monkeypatch.setattr(whatsapp.audio, "convert_to_opus_ogg_temp", lambda p: pytest.fail("must not convert .ogg"))
    monkeypatch.setattr(whatsapp.requests, "post", lambda *a, **k: _Resp())

    ok, _, _ = whatsapp.send_audio_message("12025551234", str(src))

    assert ok is True
    assert src.exists()


def _record(monkeypatch, tmp_path):
    """Fake the conversion and the bridge; return what each of them was given."""
    converted, posted = [], []

    def fake_convert(path):
        converted.append((path, Path(path).read_bytes()))
        output = tmp_path / "converted.ogg"
        output.write_bytes(b"ogg")
        return str(output)

    monkeypatch.setattr(whatsapp.audio, "convert_to_opus_ogg_temp", fake_convert)
    monkeypatch.setattr(whatsapp.requests, "post", lambda url, json, **k: posted.append(json) or _Resp())
    return converted, posted


def test_a_file_to_convert_is_checked_and_converted_from_a_copy(tmp_path, monkeypatch):
    src = tmp_path / "voice.mp3"
    src.write_bytes(b"mp3")
    converted, posted = _record(monkeypatch, tmp_path)

    ok, _, _ = whatsapp.send_audio_message("12025551234", str(src), hashlib.sha256(b"mp3").hexdigest().upper())

    assert ok is True
    [(copy, content)] = converted
    assert content == b"mp3"
    assert copy != str(src)
    assert not os.path.exists(copy)
    assert "sha256" not in posted[0]  # it is of the file before conversion


def test_a_file_to_convert_with_another_digest_is_not_sent(tmp_path, monkeypatch):
    src = tmp_path / "voice.mp3"
    src.write_bytes(b"mp3")
    converted, posted = _record(monkeypatch, tmp_path)
    monkeypatch.setattr(whatsapp.tempfile, "tempdir", str(tmp_path))

    ok, message, _ = whatsapp.send_audio_message("12025551234", str(src), "0" * 64)

    assert ok is False
    assert "its SHA-256 is different. Nothing was sent." in message
    assert converted == posted == []
    assert list(tmp_path.iterdir()) == [src]


def test_an_ogg_is_checked_by_the_bridge(tmp_path, monkeypatch):
    src = tmp_path / "voice.ogg"
    src.write_bytes(b"ogg")
    _, posted = _record(monkeypatch, tmp_path)

    whatsapp.send_audio_message("12025551234", str(src), "ab" * 32)

    assert posted[0]["sha256"] == "ab" * 32


@pytest.mark.parametrize("name", ["gone.ogg", "gone.mp3"])
def test_a_missing_audio_file_is_not_told_apart_from_one_out_of_reach(tmp_path, name):
    assert whatsapp.send_audio_message("12025551234", str(tmp_path / name)) == (False, whatsapp.NOWHERE, None)


def test_without_ffmpeg_the_answer_does_not_depend_on_the_file(tmp_path, monkeypatch):
    monkeypatch.setattr(whatsapp.shutil, "which", lambda name: None)
    monkeypatch.setattr(whatsapp.requests, "post", lambda *a, **k: pytest.fail("must not send"))
    src = tmp_path / "voice.mp3"
    src.write_bytes(b"mp3")

    there = whatsapp.send_audio_message("12025551234", str(src), "0" * 64)
    src.unlink()

    assert whatsapp.send_audio_message("12025551234", str(src), "0" * 64) == there
    assert there[0] is False
    assert "ffmpeg" in there[1]
