import pytest
from mcp.server.fastmcp import FastMCP

import main
import uploads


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
