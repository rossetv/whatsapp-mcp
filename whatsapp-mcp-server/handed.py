"""Send a file that another app handed over, only after the person says yes in the chat.

The file waits under uploads.py's rules. The tool is called twice: the first call
answers with the question, the second brings the person's answer. The library seals
the state between the two, but it lets an answered state be used again, so which
questions are open is recorded here.
"""

import hashlib
import json
import os
import re
import secrets
import stat
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import mcp_types as types
import requests
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver import Context
from mcp.shared.exceptions import MCPError

import uploads
import whatsapp

# The first version of the protocol in which a tool can ask the person.
_ASKING_PROTOCOL = "2026-07-28"
_ANSWER_SECONDS = 5 * 60
# What must be left of a file's waiting time, so that a yes in its last moments does not find it gone.
_MARGIN_SECONDS = 2 * 60
_MOST_CHARACTERS = 4000
_BAD_STATE = {"reason": "invalid_request_state"}  # how the library marks a state it does not take

_SOURCES = {"whatsapp": "WhatsApp", "archive": "Archive", "budget": "Budget", "icloud": "the iCloud app"}
_PLACES = {"mail": "Mail", "drive": "iCloud Drive", "messages": "iMessage"}
_KINDS = {
    "image/jpeg": "JPEG picture",
    "image/png": "PNG picture",
    "application/pdf": "PDF",
    "audio/ogg": "Ogg Opus audio",
    "video/mp4": "video",
    "video/quicktime": "video",
    uploads.CONTENT_TYPES[".docx"]: "Word document",
    uploads.CONTENT_TYPES[".xlsx"]: "Excel spreadsheet",
    uploads.CONTENT_TYPES[".pptx"]: "PowerPoint presentation",
    "text/plain": "text file",
    "text/csv": "CSV table",
}
# Every single quotation mark, and what looks like one, so that nothing quoted can close its quotes.
_PLAIN_QUOTES = str.maketrans(
    dict.fromkeys(
        "‘’‚‛ʻʼʹˈ❛❜＇′‵´`ꞌ‹›"
        "\u02bd\u02be\u02bf\u02ca\u02cb\u0384\u055a\u055b\u055d\u05f3\u07f4\u07f5\u1fbd\u1fbf\u1ffe\u275f\ua78b\uff40",
        "'",
    )
)

_NOT_WAITING = {
    uploads.SendState.UNKNOWN: (
        "No file waits under that file_id: it was refused or deleted, or the id is wrong. If it may have gone out, "
        "look with list_messages first. To send it, get a new link with create_handed_file_link and copy the file "
        "to it again."
    ),
    uploads.SendState.SENT: (
        "That file was already sent. Look in the chat with list_messages. Only if the person wants it sent a second "
        "time, get a new link with create_handed_file_link and copy the file to it again."
    ),
    uploads.SendState.NOT_ARRIVED: (
        "The file has not arrived yet. Copy it to its link first, with the copy tool of the app that has it, "
        "then call this again."
    ),
    uploads.SendState.EXPIRED: (
        "That file waited too long. Get a new link with create_handed_file_link and copy the file to it again."
    ),
}
_LOST = "Nothing was sent now. It may have gone earlier: look in the chat with list_messages before asking again."
_UNCHECKED = "The recipient could not be checked with WhatsApp, so nothing was sent. Wait a minute and try once more."
_MAYBE_SENT = (
    "It may have been sent. Look in the chat first, with list_messages, and do not send it again by yourself: tell "
    "the person what you find."
)
# The server's own question asks the person, so Claude is never told to ask them too.
_ASKED_HERE = (
    "Only if it is not there, call this with after_asking=true: this app then asks the person, so do not ask them "
    "separately."
)
_UNCLEAR = f"{_MAYBE_SENT} {_ASKED_HERE}"
_ASK_FIRST = (
    "An earlier send of this file ended unclear, so it may have gone out. Nothing was sent now. Look with "
    f"list_messages whether it went out. {_ASKED_HERE}"
)
_NO_HASH = (
    "Nothing was asked or sent. Give sha256, the file's SHA-256 as 64 hex digits: take it from the answer of the "
    "app that copied the file, never from this one."
)
_OTHER_FILE = (
    "The waiting file is not the one the copying app reported: its SHA-256 is different. Nothing was asked or sent, "
    "and the waiting copy is deleted. Get a new link with create_handed_file_link and copy the file to it again."
)

# The questions that are out, each id with its end. A restart forgets them all.
_open: dict[str, float] = {}
_lock = threading.Lock()


class _RefusedError(Exception):
    pass


def is_waiting(media_path: str) -> bool:
    """Whether a path leads into the folder of the files that wait for a yes."""
    folder = os.getenv("WHATSAPP_SEND_FILES")
    if not folder or not media_path:
        return False
    try:
        resolved = Path(media_path).resolve()
    except (OSError, ValueError, RuntimeError):
        return False  # no send can open it either
    for path in (resolved, *resolved.parents):
        try:
            if os.path.samefile(path, folder):
                return True
        except (OSError, ValueError):
            pass
    return False


def send(
    ctx: Context, file_id: str, recipient: str, message: str, sha256: str = "", after_asking: bool = False
) -> dict[str, Any] | types.InputRequiredResult:
    """Ask about one send, or act on the answer. Blocks, so it belongs off the event loop."""
    try:
        if not _can_ask(ctx):
            raise _RefusedError(
                "This Claude app cannot show the question that the person must answer, so nothing was sent. "
                "Say so to the person; a handed-over file cannot be sent from here."
            )
        # What the person could not see, they could not agree to: it is neither shown nor sent.
        message = _plain(message)
        if ctx.request_state is None:
            if ctx.input_responses:
                raise _RefusedError("An answer came without its question, so nothing was sent. Call this again to ask.")
            return _ask(file_id, recipient, message, sha256.lower(), after_asking)
        return _act(ctx, file_id, recipient, message, sha256.lower())
    except (_RefusedError, whatsapp.HandoverError) as exc:
        return {"success": False, "status": "not_sent", "message": str(exc)}


async def answer_a_lost_question(ctx: ServerRequestContext, call_next: CallNext) -> HandlerResult:
    """Middleware, to run before the library's check of the sealed state.

    That check refuses an answer that comes after 10 minutes or after a restart, with a protocol error that says
    nothing of what to do. Such an answer may repeat one that was acted on, so it is not told that nothing was sent.
    """
    try:
        return await call_next(ctx)
    except MCPError as exc:
        if (ctx.params or {}).get("name") != "send_handed_file" or exc.error.data != _BAD_STATE:
            raise
    answer = {"success": False, "status": "unclear", "message": _LOST}
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(answer))], structured_content={"result": answer}
    )


def _can_ask(ctx: Context) -> bool:
    if (ctx.protocol_version or "") < _ASKING_PROTOCOL:
        return False
    elicitation = ctx.client_capabilities.elicitation if ctx.client_capabilities else None
    # A capability that names no mode means a form.
    return elicitation is not None and (elicitation.form is not None or elicitation.url is None)


def _plain(message: str) -> str:
    """The message as it is asked about and sent: the question folds white space, so no run of it goes along."""
    message = uploads.without_unseen(message.replace("\r\n", "\n").replace("\r", "\n"))
    message = re.sub(r" *\n *", "\n", re.sub(r" +", " ", message))
    return re.sub(r"\n{3,}", "\n\n", message).strip()


def _shown(text: str) -> str:
    """Text from outside on one line, without what disguises it."""
    return " ".join(uploads.without_unseen(text).split()).translate(_PLAIN_QUOTES)


def _files() -> tuple[Path, Path]:
    return Path(os.environ["WHATSAPP_UPLOAD_TICKETS"]), Path(os.environ["WHATSAPP_SEND_FILES"])


def _marks() -> Path:
    return uploads.send_folder(_files()[0])


def _warning(file_id: str) -> str:
    """What goes before any word of a new copy, where an earlier send of this one ended unclear."""
    return f"{_MAYBE_SENT} " if uploads.is_unclear(_marks(), _files()[1] / file_id / "file") else ""


def _waiting_file(file_id: str) -> uploads.SendFile:
    state, found = uploads.read_send_file(*_files(), file_id)
    if state is not uploads.SendState.HERE:
        warning = "" if state is uploads.SendState.SENT else _warning(file_id)
        raise _RefusedError(f"{warning}Nothing was sent. {_NOT_WAITING[state]}")
    return found


def _group(info: dict, known_as: str) -> tuple[str, str]:
    """How the question names a group, and the bridge's digest of who is in it."""
    name, people, digest = _shown(info.get("name") or known_as), info["participants"], info.get("people_digest")
    unsaved = info.get("not_in_contacts")
    if not isinstance(digest, str) or not digest:
        raise _RefusedError(
            "Nothing was sent: the WhatsApp bridge is too old to say who is in a group. Update the bridge."
        )
    if not isinstance(people, int) or people < 1:
        raise _RefusedError(_UNCHECKED)
    who = f"the group ‘{name}’, {people} {'person' if people == 1 else 'people'}"
    if not isinstance(unsaved, int):
        return f"{who} (your contacts could not be checked),", digest
    if unsaved:
        return f"{who}, {unsaved} of them not in your contacts,", digest
    return f"{who}, all in your contacts,", digest


def _to(recipient: str) -> tuple[str, str, str]:
    """The exact JID to send to, how the question names it, and for a group who is in it."""
    found = whatsapp.resolve_recipient(recipient)
    try:
        response = requests.post(
            f"{whatsapp.WHATSAPP_API_BASE_URL}/recipient",
            json={"jid": found.jid},
            headers=whatsapp._bridge_headers(),
            timeout=(5, 30),
        )
        info = response.json()
        if response.status_code != 200 or info["success"] is not True:
            raise _RefusedError(_UNCHECKED)
        if found.is_group:
            return found.jid, *_group(info, found.name)
        if not info.get("phone_jid") or info.get("on_whatsapp") is not True:
            raise _RefusedError(
                f"{found.number} is not on WhatsApp, so nothing was sent. Check the number with the person."
            )
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError):
        raise _RefusedError(_UNCHECKED) from None
    if found.name:
        return found.jid, f"‘{_shown(found.name)}’, {found.number},", ""
    return found.jid, f"{found.number} (not in your contacts),", ""


def _source(file: uploads.SendFile, asked: float) -> str:
    app = _PLACES.get(file.place) or _SOURCES[file.origin]
    if file.since is None:
        return f"from {app}, date not known"
    age = asked - file.since
    if age >= 24 * 60 * 60:
        day = datetime.fromtimestamp(file.since)
        return f"in {app} since {day.day} {day:%B %Y}"
    count, unit = (int(age // 3600), "hour") if age >= 3600 else (max(1, int(age // 60)), "minute")
    return f"in {app} since {count} {unit}{'' if count == 1 else 's'} ago"


def _size(size: int) -> str:
    if size >= 1_000_000:
        return f"{size / 1_000_000:.1f} MB"
    if size >= 1000:
        return f"{size // 1000} KB"
    return f"{size} bytes"


def _question(file_id: str, recipient: str, message: str, asked: float) -> tuple[str, str, str, uploads.SendFile]:
    """The words of the question, with the exact JID, the group's people and the file they speak of."""
    file = _waiting_file(file_id)
    jid, who, people = _to(recipient)
    said = f"Message: ‘{_shown(message)}’" if message else "No message."
    again = ""
    if uploads.is_unclear(_marks(), file.path):
        again = "It may have gone out already: an earlier send ended unclear. "
    words = (
        f"WhatsApp: Send to {who} on WhatsApp the file ‘{_shown(file.name)}’ "
        f"({_KINDS[file.content_type]}, {_size(file.size)}, {_source(file, asked)})? {again}Submit sends it. {said}"
    )
    # UTF-16 units: an app that counts those would cut the end of a longer question, unseen.
    if len(words.encode("utf-16-le")) // 2 > _MOST_CHARACTERS:
        raise _RefusedError(
            "The message is too long to be shown whole in the question, so nothing was sent. Shorten it, or send "
            "the text on its own with send_message."
        )
    return words, jid, people, file


def _digest(words: str) -> str:
    return hashlib.sha256(words.encode()).hexdigest()


def _on_disk(file_id: str, path: Path) -> str:
    """The SHA-256 of the file's bytes, read in pieces."""
    try:
        # Neither a link nor a pipe: the one leads elsewhere, the other never ends.
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with open(descriptor, "rb") as file:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise OSError("not a regular file")
            return hashlib.file_digest(file, "sha256").hexdigest()
    except OSError:
        gone = _NOT_WAITING[uploads.SendState.UNKNOWN]
        raise _RefusedError(f"{_warning(file_id)}Nothing was sent. {gone}") from None


def _ask(file_id: str, recipient: str, message: str, sha256: str, after_asking: bool) -> types.InputRequiredResult:
    # Compared before anything else is done with the file: nobody is asked about another one.
    if not uploads.FILE_ID.fullmatch(sha256):
        raise _RefusedError(_NO_HASH)
    found = _waiting_file(file_id)
    # The record's hash is the one the bridge is given, so it has to agree as well as the bytes.
    if sha256 != found.sha256 or sha256 != _on_disk(file_id, found.path):
        uploads.finish_send_file(_files()[0], file_id)
        raise _RefusedError(_warning(file_id) + _OTHER_FILE)
    mark = uploads.unclear_since(_marks(), found.path)
    if mark is not None and not after_asking:
        raise _RefusedError(_ASK_FIRST)
    asked = time.time()
    words, jid, people, file = _question(file_id, recipient, message, asked)
    end = min(asked + _ANSWER_SECONDS, file.expires - _MARGIN_SECONDS)
    if end <= asked:
        raise _RefusedError(
            f"{_warning(file_id)}That file has too little of its waiting time left to be asked about, so nothing was "
            "sent. Get a new "
            "link with create_handed_file_link and copy the file to it again."
        )
    state = {
        "id": secrets.token_hex(16),
        "words": _digest(words),
        "file_id": file_id,
        "sha256": file.sha256,
        "name": file.name,
        "jid": jid,
        "people": people,
        "message": message,
        "mark": mark,
        "asked": asked,
        "end": end,
    }
    with _lock:
        for old in [i for i, over in _open.items() if over < asked]:
            del _open[old]
        _open[state["id"]] = end
    return types.InputRequiredResult(
        input_requests={
            "send": types.ElicitRequest(
                params=types.ElicitRequestFormParams(
                    message=words, requested_schema={"type": "object", "properties": {}}
                )
            )
        },
        request_state=json.dumps(state),
    )


def _spend(request_state: str) -> dict[str, Any]:
    """The state of an open question, which from now on is open no more."""
    try:
        state = json.loads(request_state)
        with _lock:
            del _open[state["id"]]
    except (ValueError, KeyError, TypeError):
        raise _RefusedError(
            "That question is not open any more: it was answered already, or the server started again. Nothing was "
            "sent now. Look in the chat with list_messages before asking again."
        ) from None
    return state


def _act(ctx: Context, file_id: str, recipient: str, message: str, sha256: str) -> dict[str, Any]:
    state = _spend(ctx.request_state)
    tickets, files = _files()
    answer = (ctx.input_responses or {}).get("send")
    if not isinstance(answer, types.ElicitResult) or answer.action != "accept":
        uploads.finish_send_file(tickets, state["file_id"])
        raise _RefusedError(
            "The person did not say yes, so nothing was sent. The waiting copy is deleted. Do not try again unless "
            "they tell you to."
        )
    if time.time() >= state["end"]:
        raise _RefusedError("The answer came too late, so nothing was sent. Call this again to ask anew.")
    changed = "What would be sent is no longer what the question showed, so nothing was sent. Call this again to ask."
    if file_id != state["file_id"] or message != state["message"] or sha256 != state["sha256"]:
        raise _RefusedError(changed)
    words, jid, people, file = _question(file_id, recipient, message, state["asked"])
    asked_about = tuple(state[key] for key in ("words", "jid", "people", "sha256", "name"))
    if (_digest(words), jid, people, file.sha256, file.name) != asked_about:
        raise _RefusedError(changed)

    claimed = uploads.claim_send_file(tickets, files, file_id)
    if claimed is None:
        raise _RefusedError("That file is being sent or is gone already, so nothing was sent now. Look in the chat.")
    sent = False
    try:
        # The record could have changed since the words were checked against it.
        if claimed != file:
            uploads.finish_send_file(tickets, file_id)
            raise _RefusedError(changed)
        marks = uploads.send_folder(tickets)
        # Another question about this file may have been answered since this one was put.
        if uploads.unclear_since(marks, claimed.path) != state["mark"]:
            raise _RefusedError(changed)
        # Before the bridge is asked, so that the file stays marked however the call ends, for as long as this server
        # runs: a start drops the ticket with the mark, so the file cannot be sent after it.
        uploads.mark_unclear(marks, claimed.path)
        answer = _post(jid, claimed, message)
        if answer["status"] == "sent":
            sent = True
            # Nothing from here on may turn a send that happened into a failure.
            try:
                uploads.finish_send_file(tickets, file_id, sent=True)
            except OSError as e:
                print(f"A sent file's copy could not be seen to: {type(e).__name__}", file=sys.stderr)
        elif answer["status"] == "not_sent" and state["mark"] is None:
            uploads.unmark_unclear(marks, claimed.path)
        return answer
    finally:
        # A file that was sent stays claimed; its mark stays too, against a yes that is already under way.
        if not sent:
            uploads.release_send_file(tickets, file_id)


def _post(jid: str, file: uploads.SendFile, message: str) -> dict[str, Any]:
    """Send once. Only the bridge's own word, or never having reached it, makes it anything but unclear."""
    unclear = {"success": False, "status": "unclear", "message": _UNCLEAR}
    payload = {
        "recipient": jid,
        "path": str(file.path),
        "file_name": file.name,
        "caption": message,
        "sha256": file.sha256,
    }
    try:
        response = requests.post(
            f"{whatsapp.WHATSAPP_API_BASE_URL}/send-handed",
            json=payload,
            headers=whatsapp._bridge_headers(),
            timeout=(5, 600),
        )
        answer = response.json()
        status = answer["status"]
    except requests.RequestException as exc:
        if not whatsapp._never_reached(exc):
            return unclear
        status, answer = "not_sent", {"message": "Nothing was sent: the bridge could not be reached"}
    except (ValueError, KeyError, TypeError):
        return unclear
    if status == "sent":
        return {
            "success": True,
            "status": "sent",
            "message": "The file was sent. The waiting copy is deleted.",
            "message_id": answer.get("message_id"),
        }
    if status != "not_sent":
        return unclear
    return {
        "success": False,
        "status": "not_sent",
        "message": f"{answer.get('message')}. The waiting copy stays until its time is up: to try again, call this "
        "again with the same file_id, and the person is asked again.",
    }
