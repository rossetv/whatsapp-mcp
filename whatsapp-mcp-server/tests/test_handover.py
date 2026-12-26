import hashlib
import socket
import threading
from datetime import datetime, timedelta, timezone

import pytest

import handover
from mcp_config import resolve_handover

CODE = "c0de-" + "x" * 20
PREFIX = "https://docs.example.com/drop#"
LINK = PREFIX + CODE


class App:
    """A receiving app on this machine that answers each connection as the test says."""

    def __init__(self, respond):
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.respond = respond
        self.connections = 0
        self.head = b""
        self.body = b""
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()
        self.targets = {PREFIX: f"http://127.0.0.1:{self.listener.getsockname()[1]}/drop"}

    def _serve(self):
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            self.connections += 1
            with conn, conn.makefile("rb") as stream:
                while (line := stream.readline()) not in (b"\r\n", b""):
                    self.head += line
                self.respond(self, conn, stream)

    def read_body(self, stream):
        length = int(self.head.split(b"Content-Length: ")[1].split(b"\r\n")[0])
        self.body = stream.read(length)


def answer(status, body=b"", headers=b""):
    head = b"HTTP/1.1 %s\r\nContent-Length: %d\r\n%s\r\n" % (status, len(body), headers)
    return head + body


def after_body(reply):
    def respond(app, conn, stream):
        conn.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
        app.read_body(stream)
        conn.sendall(reply)

    return respond


@pytest.fixture
def app():
    apps = []

    def start(respond):
        apps.append(App(respond))
        return apps[-1]

    yield start
    for each in apps:
        each.listener.close()


@pytest.fixture
def file(tmp_path):
    path = tmp_path / "file.bin"
    path.write_bytes(b"the file's bytes")
    return str(path)


def test_a_taken_file_arrives_once_with_the_contract_headers_and_no_proxy(app, file, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    server = app(after_body(answer(b"201 Created", b'{"id": 7, "echo": "%s"}' % CODE.encode())))
    since = datetime(2025, 3, 3, 14, 30, tzinfo=timezone(timedelta(hours=2)))

    outcome = handover.copy_file(server.targets, LINK, file, "Garantia n\u00ba 1.pdf", since)

    assert (outcome.result, outcome.status, outcome.answer) == ("taken", 201, '{"id":7,"echo":"[code]"}')
    assert outcome.sha256 == hashlib.sha256(b"the file's bytes").hexdigest()
    assert server.body == b"the file's bytes"
    assert server.connections == 1
    lines = server.head.decode().split("\r\n")
    assert lines[0] == "POST /drop HTTP/1.1"
    for line in (
        "Host: docs.example.com",
        "Content-Length: 16",
        "Expect: 100-continue",
        f"X-Upload-Token: {CODE}",
        "X-Drop-Name: Garantia%20n%C2%BA%201.pdf",
        "X-Drop-Since: 2025-03-03T12:30:00Z",
    ):
        assert line in lines
    assert "X-Drop-From" not in server.head.decode()


@pytest.mark.parametrize(
    "link",
    [
        "https://evil.example.com/drop#" + CODE,
        "https://docs.example.com.evil.example/drop#" + CODE,
        "https://docs.example.com/drop?x#" + CODE,
        LINK + "\n",
        LINK + "/more",
        PREFIX + "x" * 19,
        PREFIX + "x" * 129,
        " " + LINK,
        "HTTPS://docs.example.com/drop#" + CODE,
    ],
)
def test_a_link_outside_the_list_is_refused_before_anything_is_sent(app, file, link):
    server = app(after_body(answer(b"200 OK", b'{"id": 1}')))

    outcome = handover.copy_file(server.targets, link, file, "a.pdf", None)

    assert outcome.result == "not_sent"
    assert server.connections == 0
    assert CODE not in outcome.message


def test_a_refusal_before_the_file_keeps_the_file_back_and_quotes_the_apps_words(app, file):
    def respond(app, conn, stream):
        conn.sendall(
            answer(b"429 Too Many Requests", b'{"error": "busy  now %s"}' % CODE.encode(), b"Retry-After: 9\r\n")
        )
        conn.shutdown(socket.SHUT_WR)
        app.body = stream.read()

    server = app(respond)

    outcome = handover.copy_file(server.targets, LINK, file, "a.pdf", None)

    assert (outcome.result, outcome.status, outcome.wait) == ("refused", 429, 9)
    assert server.body == b""
    assert '"busy now [code]"' in outcome.message
    assert "Wait 9 seconds" in outcome.message
    assert CODE not in outcome.message
    assert "X-Drop-Since" not in server.head.decode()


@pytest.mark.parametrize(
    "reply",
    [
        b"",
        b"garbage " + CODE.encode() + b"\r\n\r\n",
        answer(b"502 Bad Gateway", b"<html>"),
        answer(b"200 OK", b"{}"),
        answer(b"200 OK", b"[1]"),
    ],
    ids=["closed", "not-http", "bare-5xx", "empty-object", "not-an-object"],
)
def test_no_clear_answer_after_the_file_went_out_is_unclear(app, file, reply):
    server = app(after_body(reply))

    outcome = handover.copy_file(server.targets, LINK, file, "a.pdf", None)

    assert outcome.result == "unclear"
    assert outcome.sha256 == hashlib.sha256(b"the file's bytes").hexdigest()
    assert server.connections == 1
    assert (
        "Do not copy it again now. Wait a minute, then look in that app. If the file is there, stop. If it is not, "
        "try the same link once more. If that link is then refused as unknown, used or expired, get no new link: "
        "look once more, and report it if the file is not there. If that try is unclear too, or you cannot look, "
        "skip this file and report it."
    ) in outcome.message
    assert CODE not in outcome.message


def test_a_5xx_with_words_after_the_file_went_out_is_unclear_and_quotes_them(app, file):
    words = b'{"error": "The app  did not answer %s"}' % CODE.encode()
    server = app(after_body(answer(b"503 Service Unavailable", words, b"Retry-After: 9\r\n")))

    outcome = handover.copy_file(server.targets, LINK, file, "a.pdf", None)

    assert (outcome.result, outcome.status, outcome.wait) == ("unclear", 503, 9)
    assert server.body == b"the file's bytes"
    assert "not known whether" in outcome.message
    assert "Wait 9 seconds, then look in that app" in outcome.message
    assert '"The app did not answer [code]"' in outcome.message
    assert "Not taken" not in outcome.message
    assert "ask that app for a new link" not in outcome.message


def test_a_5xx_with_words_before_the_file_says_nothing_was_sent(app, file):
    def respond(app, conn, stream):
        conn.sendall(answer(b"503 Service Unavailable", b'{"error": "full"}', b"Retry-After: 9\r\n"))
        conn.shutdown(socket.SHUT_WR)
        app.body = stream.read()

    server = app(respond)

    outcome = handover.copy_file(server.targets, LINK, file, "a.pdf", None)

    assert (outcome.result, outcome.wait, server.body) == ("not_sent", 9, b"")
    assert outcome.message.startswith("Nothing was sent")
    assert "Wait 9 seconds" in outcome.message
    assert '"full"' in outcome.message


def test_an_app_that_never_says_continue_still_gets_the_file(app, file, monkeypatch):
    monkeypatch.setattr(handover, "_CONTINUE_SECONDS", 0.01)

    def respond(app, conn, stream):
        app.read_body(stream)
        conn.sendall(answer(b"200 OK", b'{"id": 1}'))

    assert handover.copy_file(app(respond).targets, LINK, file, "a.pdf", None).result == "taken"


def test_an_app_that_is_not_there_is_not_sent(file):
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]

    outcome = handover.copy_file({PREFIX: f"http://127.0.0.1:{port}/drop"}, LINK, file, "a.pdf", None)

    assert outcome.result == "not_sent"


def test_a_long_name_is_cut_on_a_character_and_keeps_its_ending():
    cut = handover._cut("\u00e9" * 200 + ".pdf")

    assert cut == "\u00e9" * 125 + ".pdf"


def test_the_setting_lists_each_link_prefix_with_its_inside_address():
    value = f" {PREFIX}=http://gateway.example:8180/drop , https://b.example.com:8443/drop#=http://b:80/drop"

    assert resolve_handover(value) == {
        PREFIX: "http://gateway.example:8180/drop",
        "https://b.example.com:8443/drop#": "http://b:80/drop",
    }
    assert resolve_handover(None) == resolve_handover("  ") == {}


@pytest.mark.parametrize(
    "value",
    [
        "https://docs.example.com/drop#",
        "http://docs.example.com/drop#=http://gateway.example/drop",
        "https://docs.example.com/=http://gateway.example/drop",
        PREFIX + "=gateway.example:8180/drop",
        PREFIX + "=http://gateway.example:99999/drop",
        PREFIX + "=http://gateway.example/drop,",
        f"{PREFIX}=http://a/drop,{PREFIX}=http://b/drop",
    ],
)
def test_a_malformed_setting_is_refused(value):
    with pytest.raises(ValueError, match="WHATSAPP_HANDOVER"):
        resolve_handover(value)


def test_a_refusal_with_a_code_and_words_quotes_the_words(app, file):
    words = b'{"error": "wrong_size", "message": "Send the file the link was made for."}'
    server = app(after_body(answer(b"422 Unprocessable Entity", words)))

    outcome = handover.copy_file(server.targets, LINK, file, "a.pdf", None)

    assert outcome.result == "refused"
    assert "Send the file the link was made for." in outcome.message
