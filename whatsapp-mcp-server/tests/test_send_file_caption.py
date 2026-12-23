import pathlib
import socket
import threading

import anyio
import pytest

import main
import whatsapp


class DummyResponse:
    def __init__(self, status_code=200, payload=None, text="OK"):
        self.status_code = status_code
        self._payload = payload or {"success": True, "message": "sent"}
        self.text = text

    def json(self):
        return self._payload


def _capture_post(monkeypatch, calls):
    def fake_post(url, json, headers=None, timeout=None):
        calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        return DummyResponse()

    monkeypatch.setattr(whatsapp.requests, "post", fake_post)


def test_send_file_with_caption_sends_one_request(monkeypatch, tmp_path):
    """The caption rides along in the same /send call, so the file and text
    arrive as a single attachment-with-caption message rather than two."""
    calls = []
    media = tmp_path / "report.pdf"
    media.write_bytes(b"%PDF-1.4")
    monkeypatch.setenv("WHATSAPP_BRIDGE_TOKEN", "test-token")
    _capture_post(monkeypatch, calls)

    success, _, _ = whatsapp.send_file("12025551234@s.whatsapp.net", str(media), "Q3 numbers")

    assert success is True
    assert len(calls) == 1
    assert calls[0]["url"].endswith("/send")
    assert calls[0]["headers"] == {"Authorization": "Bearer test-token"}
    payload = calls[0]["json"]
    assert payload["media_path"] == str(media)
    assert payload["message"] == "Q3 numbers"


def test_send_file_without_caption_omits_message_field(monkeypatch, tmp_path):
    """A bare attachment must not send an empty message field — the bridge would
    otherwise set an empty Caption on the media message."""
    calls = []
    media = tmp_path / "photo.jpg"
    media.write_bytes(b"\xff\xd8\xff")
    _capture_post(monkeypatch, calls)

    success, _, _ = whatsapp.send_file("12025551234@s.whatsapp.net", str(media))

    assert success is True
    assert "message" not in calls[0]["json"]


def test_send_file_empty_caption_omits_message_field(monkeypatch, tmp_path):
    calls = []
    media = tmp_path / "photo.jpg"
    media.write_bytes(b"\xff\xd8\xff")
    _capture_post(monkeypatch, calls)

    whatsapp.send_file("12025551234@s.whatsapp.net", str(media), "")

    assert "message" not in calls[0]["json"]


def _same_with_and_without_the_file(tool, path, sha256):
    path.write_bytes(b"content")
    name = str(path) if path.is_absolute() else path.name
    there = tool("12025551234", name, sha256=sha256)
    path.unlink()
    assert tool("12025551234", name, sha256=sha256) == there
    return there


@pytest.mark.parametrize(
    ("tool", "name"),
    [(whatsapp.send_file, "a.pdf"), (whatsapp.send_audio_message, "a.ogg")],
)
@pytest.mark.parametrize(("relative", "sha256"), [(False, ""), (True, ""), (False, "not-hex")])
def test_a_file_the_bridge_judges_is_answered_the_same_whether_or_not_it_exists(
    tmp_path, monkeypatch, tool, name, relative, sha256
):
    def unreachable(*args, **kwargs):
        raise whatsapp.requests.ConnectTimeout()

    monkeypatch.setattr(whatsapp.requests, "post", unreachable)
    monkeypatch.chdir(tmp_path)
    path = pathlib.Path(name) if relative else tmp_path / name

    success, message, _ = _same_with_and_without_the_file(tool, path, sha256)

    assert success is False
    assert message.startswith("Nothing was sent")


@pytest.mark.parametrize(
    ("relative", "sha256", "said"),
    [
        (True, "", 'media_path rejected: media_path must be absolute, got "a.mp3"'),
        (False, "not-hex", "sha256 must be 64 hex digits and goes with a media_path. Nothing was sent."),
        (False, "ab" * 31, "sha256 must be 64 hex digits and goes with a media_path. Nothing was sent."),
    ],
)
def test_audio_to_convert_is_refused_for_its_request_before_the_disk_is_looked_at(
    tmp_path, monkeypatch, relative, sha256, said
):
    monkeypatch.setattr(whatsapp.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(whatsapp.audio, "convert_to_opus_ogg_temp", lambda path: pytest.fail("must not convert"))
    monkeypatch.chdir(tmp_path)
    path = pathlib.Path("a.mp3") if relative else tmp_path / "a.mp3"

    answer = _same_with_and_without_the_file(whatsapp.send_audio_message, path, sha256)

    assert answer == (False, said, None)


@pytest.fixture
def media(tmp_path):
    path = tmp_path / "photo.jpg"
    path.write_bytes(b"\xff\xd8\xff")
    return str(path)


def test_the_digest_is_passed_to_the_bridge_which_gets_longer_than_it_takes_to_answer(media, monkeypatch):
    calls = []
    _capture_post(monkeypatch, calls)

    whatsapp.send_file("12025551234", media, sha256="ab" * 32)
    whatsapp.send_message("12025551234", "hi")

    assert calls[0]["json"]["sha256"] == "ab" * 32
    assert [call["timeout"] for call in calls] == [(5, 600), (5, 600)]


def test_a_refused_connection_sent_nothing(media, monkeypatch):
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    monkeypatch.setattr(whatsapp, "WHATSAPP_API_BASE_URL", f"http://127.0.0.1:{port}/api")

    success, message, _ = whatsapp.send_file("12025551234", media)

    assert success is False
    assert message.startswith("Nothing was sent")


def test_a_connection_dropped_after_the_request_may_have_sent(media, monkeypatch):
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()

        def drop():
            connection, _ = server.accept()
            connection.recv(4096)
            connection.close()

        threading.Thread(target=drop, daemon=True).start()
        monkeypatch.setattr(whatsapp, "WHATSAPP_API_BASE_URL", f"http://127.0.0.1:{server.getsockname()[1]}/api")
        success, message, _ = whatsapp.send_file("12025551234", media)

    assert success is False
    assert whatsapp.MAYBE in message


@pytest.mark.parametrize(
    ("error", "maybe"),
    [(whatsapp.requests.ConnectTimeout(), False), (whatsapp.requests.ReadTimeout(), True)],
)
def test_only_a_timeout_after_reaching_the_bridge_may_have_sent(media, monkeypatch, error, maybe):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(whatsapp.requests, "post", fail)

    _, message, _ = whatsapp.send_file("12025551234", media)

    assert (whatsapp.MAYBE in message) is maybe
    assert message.startswith("Nothing was sent") is not maybe


def _answer(status_code, body, text=""):
    class Answer(DummyResponse):
        def json(self):
            if body is None:
                raise ValueError("not JSON")
            return body

    return Answer(status_code=status_code, text=text)


@pytest.mark.parametrize(("status_code", "body"), [(200, None), (200, []), (200, {}), (502, None)])
def test_an_answer_that_cannot_be_read_may_have_sent(media, monkeypatch, status_code, body):
    monkeypatch.setattr(whatsapp.requests, "post", lambda *a, **k: _answer(status_code, body))

    success, message, _ = whatsapp.send_file("12025551234", media)

    assert success is False
    assert whatsapp.MAYBE in message


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (_answer(500, {"success": False, "message": "upload failed. Nothing was sent."}), "upload failed. Nothing"),
        (_answer(400, None, "Recipient is required"), "Recipient is required"),
    ],
)
def test_the_bridges_own_words_pass_through(media, monkeypatch, answer, said):
    monkeypatch.setattr(whatsapp.requests, "post", lambda *a, **k: answer)

    success, message, _ = whatsapp.send_file("12025551234", media)

    assert success is False
    assert said in message
    assert whatsapp.MAYBE not in message


class SlowSend:
    """A send that stays under way until the test lets it end."""

    def __init__(self, monkeypatch, name="whatsapp_send_file"):
        self.started, self.release, self.calls, self.ended = threading.Event(), threading.Event(), 0, []
        monkeypatch.setattr(main, name, self)

    def __call__(self, *args):
        self.calls += 1
        self.started.set()
        # Times out only where the test cannot run while this waits.
        self.ended.append(self.release.wait(2))
        return True, "sent", "id"

    async def under_way(self):
        with anyio.fail_after(2):
            while not self.started.is_set():
                await anyio.sleep(0.001)


async def test_a_slow_send_leaves_other_calls_running(monkeypatch):
    send = SlowSend(monkeypatch)
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(main.send_file, "1", "/a.jpg")
        await send.under_way()
        send.release.set()

    assert send.ended == [True]


async def test_a_send_that_waits_too_long_for_its_turn_is_never_made(monkeypatch):
    send = SlowSend(monkeypatch)
    monkeypatch.setattr(main, "_TURN_SECONDS", 0.01)
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(main.send_file, "1", "/a.jpg")
        await send.under_way()
        with anyio.fail_after(1):
            answer = await main.send_file("2", "/b.jpg")
        send.release.set()

    assert answer["success"] is False
    assert "Nothing was sent" in answer["message"]
    assert "do not send it again without asking the user" in answer["message"]
    assert send.calls == 1


async def test_a_call_cancelled_while_it_waits_sends_nothing(monkeypatch):
    send = SlowSend(monkeypatch)
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(main.send_file, "1", "/a.jpg")
        await send.under_way()
        with anyio.move_on_after(0.01):
            await main.send_file("2", "/b.jpg")
        send.release.set()

    assert send.calls == 1


async def test_a_call_cancelled_during_its_send_lets_it_end_and_answers_nothing(monkeypatch):
    send = SlowSend(monkeypatch)
    answers = []

    async def call(scope):
        with scope:
            answers.append(await main.send_file("1", "/a.jpg"))

    scope = anyio.CancelScope()
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(call, scope)
        await send.under_way()
        scope.cancel()
        await anyio.sleep(0.01)
        assert send.ended == []
        send.release.set()

    assert send.ended == [True]
    assert answers == []
    with anyio.fail_after(1):
        assert (await main.send_file("2", "/b.jpg"))["success"] is True


async def test_a_slow_text_leaves_other_calls_and_files_running(monkeypatch):
    text = SlowSend(monkeypatch, "whatsapp_send_message")
    monkeypatch.setattr(main, "whatsapp_send_file", lambda *args: (True, "sent", "id"))
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(main.send_message, "1", "hi")
        await text.under_way()
        with anyio.fail_after(1):
            assert (await main.send_file("2", "/b.jpg"))["success"] is True
        text.release.set()

    assert text.ended == [True]


async def test_a_text_cancelled_during_its_send_lets_it_end_and_answers_nothing(monkeypatch):
    send = SlowSend(monkeypatch, "whatsapp_send_message")
    answers = []

    async def call(scope):
        with scope:
            answers.append(await main.send_message("1", "hi"))

    scope = anyio.CancelScope()
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(call, scope)
        await send.under_way()
        scope.cancel()
        await anyio.sleep(0.01)
        send.release.set()

    assert send.ended == [True]
    assert answers == []
