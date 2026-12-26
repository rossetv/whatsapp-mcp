"""Tool-level media preview coverage."""

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from mcp.server.mcpserver.exceptions import ToolError

import main
import media_preview
import whatsapp


def test_view_media_returns_mcp_image_content(tmp_path, monkeypatch):
    source = tmp_path / "photo.png"
    source.write_bytes(b"source-bytes")
    monkeypatch.setattr(main, "fetch_media", lambda *_args: (str(source), True))
    monkeypatch.delenv("WHATSAPP_MEDIA_KEEP_MINUTES", raising=False)
    monkeypatch.setattr(media_preview, "ffmpeg_available", lambda: True)
    monkeypatch.setattr(media_preview, "render_preview", lambda *_args, **_kwargs: (b"image-bytes", "png"))

    image = main.view_media("message-1", "chat@g.us")

    assert image.to_image_content().type == "image"
    assert image.to_image_content().mime_type == "image/png"
    assert base64.b64decode(image.to_image_content().data) == b"image-bytes"


def test_view_media_rejects_invalid_dimension_before_download(monkeypatch):
    def should_not_download(*_args):
        raise AssertionError("invalid input must not download media")

    monkeypatch.setattr(main, "fetch_media", should_not_download)

    result = main.view_media("message-1", "chat@g.us", max_dimension=2049)

    assert result == {
        "success": False,
        "message": "max_dimension must be an integer from 1 to 2048 pixels",
    }


class _Bridge(BaseHTTPRequestHandler):
    """A bridge that has saved the message's media and gives one answer to /api/preview."""

    saved_as: str
    answer: tuple[int, str, bytes]
    previews: list[dict]

    def do_POST(self):  # noqa: N802
        asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/api/download":
            status, kind, body = 200, "application/json", json.dumps({"success": True, "path": self.saved_as}).encode()
        else:
            self.previews.append({"path": self.path, "token": self.headers["Authorization"], **asked})
            status, kind, body = self.answer
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    """The MCP server beside a bridge, with no ffmpeg on the machine."""
    photo = tmp_path / "image_1.jpg"
    photo.write_bytes(b"\xff\xd8\xffthe untouched original")
    handler = type("Bridge", (_Bridge,), {"saved_as": str(photo), "previews": []})
    server = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(whatsapp, "WHATSAPP_API_BASE_URL", f"http://127.0.0.1:{server.server_port}/api")
    monkeypatch.setenv("WHATSAPP_BRIDGE_TOKEN", "token-for-the-test")
    monkeypatch.setenv("PATH", str(tmp_path))
    yield handler
    server.shutdown()
    server.server_close()


async def test_without_ffmpeg_the_bridge_shrinks_the_picture(bridge):
    bridge.answer = (200, "image/jpeg", b"shrunk by the bridge")

    answer = await main.mcp.call_tool("view_media", {"message_id": "m1", "chat_jid": "chat@g.us", "max_dimension": 256})
    content = answer.content[0]

    assert (content.type, content.mime_type) == ("image", "image/jpeg")
    assert base64.b64decode(content.data) == b"shrunk by the bridge"
    assert bridge.previews == [
        {
            "path": "/api/preview",
            "token": "Bearer token-for-the-test",
            "message_id": "m1",
            "chat_jid": "chat@g.us",
            "max_dimension": 256,
        }
    ]


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ((422, "application/json", b'{"success":false,"message":"the picture is too large"}'), "picture is too large"),
        ((404, "text/plain", b"404 page not found"), "Update the bridge"),
        ((502, "text/html", b"<h1>Bad gateway</h1>"), "HTTP 502"),
        ((200, "text/html", b"<h1>Sign in</h1>"), "HTTP 200"),
    ],
)
def test_without_ffmpeg_the_original_is_never_returned_instead(bridge, answer, expected):
    bridge.answer = answer

    result = main.view_media("m1", "chat@g.us", max_dimension=256)

    assert result["success"] is False
    assert expected in result["message"] and "ffmpeg is not installed" in result["message"]
    assert result["file_path"] == bridge.saved_as


@pytest.mark.parametrize(("name", "expected"), [("video_1.mp4", "needs ffmpeg"), ("audio_1.ogg", "transcribe_audio")])
def test_without_ffmpeg_the_bridge_is_not_asked_for_what_is_no_picture(bridge, name, expected):
    bridge.saved_as = name

    result = main.view_media("m1", "chat@g.us")

    assert result["success"] is False and expected in result["message"]
    assert bridge.previews == []


@pytest.mark.parametrize("max_dimension", [True, "1024", 1.5])
async def test_view_media_mcp_rejects_coerced_dimensions_before_download(monkeypatch, max_dimension):
    download_calls = 0

    def should_not_download(*_args):
        nonlocal download_calls
        download_calls += 1
        raise AssertionError("invalid MCP input must not download media")

    monkeypatch.setattr(main, "fetch_media", should_not_download)

    with pytest.raises(ToolError, match="Input should be a valid integer"):
        await main.mcp.call_tool(
            "view_media",
            {"message_id": "message-1", "chat_jid": "chat@g.us", "max_dimension": max_dimension},
        )

    assert download_calls == 0
