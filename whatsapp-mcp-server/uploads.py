"""One-time upload tickets and the rules for what may be uploaded.

Shared by the MCP server, which makes the tickets, and upload_server, which faces
the internet. Standard library only, so that upload_server loads nothing that can
reach a chat.
"""

import hashlib
import json
import os
import re
import secrets
import time
import unicodedata
from pathlib import Path

TICKET_SECONDS = 15 * 60
# Longer than a ticket lives: the folder a used ticket leaves behind is what stops a second use.
KEEP_SECONDS = 25 * 60
MAX_LIVE_TICKETS = 50  # used ones count until they expire
MAX_BYTES = 32 * 1024 * 1024
MAX_STEM_BYTES = 100
HEAD_BYTES = 4096

TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")

_PICTURES = {".jpg", ".jpeg", ".png"}
_OFFICE = {".docx", ".xlsx", ".pptx"}
_VIDEOS = {".mp4", ".mov"}
_TEXT = {".txt", ".csv"}
ALLOWED = _PICTURES | _OFFICE | _VIDEOS | _TEXT | {".pdf", ".ogg"}


class UploadError(ValueError):
    """An upload that is refused, with a reason worth showing."""


def clean_name(filename: str) -> str:
    """The name the recipient sees, without a path or characters that disguise it."""
    name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    # Category C holds control characters and the marks that make "gpj.exe" read as "exe.jpg".
    name = "".join(c for c in name if unicodedata.category(c)[0] != "C")
    stem, extension = os.path.splitext(" ".join(name.split()).lstrip(". "))
    extension = extension.lower()
    if extension not in ALLOWED:
        kinds = ", ".join(sorted(e[1:] for e in ALLOWED))
        raise UploadError(f"The filename must end in one of: {kinds}. Convert other pictures to JPEG or PNG first.")
    stem = stem.encode()[:MAX_STEM_BYTES].decode(errors="ignore").strip()
    return (stem or "file") + extension


def checked_name(name: str, head: bytes) -> str:
    """Match a ticket's name against the first bytes of what arrived.

    The bridge goes by the extension alone, so a JPEG called .png is renamed and
    anything else that is not what it says is refused.
    """
    stem, extension = os.path.splitext(name)
    if extension in _PICTURES:
        if head.startswith(b"\xff\xd8\xff"):
            return stem + ".jpg"
        if head.startswith(b"\x89PNG\r\n\x1a\n"):
            return stem + ".png"
        raise UploadError("The file is not a JPEG or PNG picture. Convert it first.")
    if extension == ".pdf":
        matches = head.startswith(b"%PDF-")
    elif extension == ".ogg":
        matches = head.startswith(b"OggS")
    elif extension in _VIDEOS:
        matches = head[4:8] == b"ftyp"
    elif extension in _OFFICE:
        matches = head.startswith(b"PK\x03\x04")
    else:
        matches = extension in _TEXT and b"\0" not in head
    if not matches:
        raise UploadError(f"The file's content is not {extension[1:]}.")
    return name


def ticket_id(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_ticket(directory: Path, filename: str) -> tuple[str, float]:
    """Store a ticket for one file and return its token and when it expires.

    Only the token's hash is stored, so the folder gives nobody a way to upload.
    """
    name = clean_name(filename)
    now = time.time()
    live = 0
    for path in directory.glob("*.json"):
        if path.stat().st_mtime < now - TICKET_SECONDS:
            path.unlink(missing_ok=True)
        else:
            live += 1
    if live >= MAX_LIVE_TICKETS:
        raise UploadError("Too many upload links are open. Try again in 15 minutes.")

    token = secrets.token_urlsafe(32)
    expires = now + TICKET_SECONDS
    partial = directory / f"{ticket_id(token)}.partial"
    partial.write_text(json.dumps({"name": name, "expires": expires}))
    partial.rename(partial.with_suffix(".json"))
    return token, expires


def read_ticket(directory: Path, token: str) -> str | None:
    """The file name a token is good for, or None when it is good for nothing."""
    if not TOKEN.fullmatch(token):
        return None
    ticket = open_ticket(directory, ticket_id(token))
    return ticket and ticket["name"]


def open_ticket(directory: Path, identifier: str) -> dict | None:
    """The ticket with this id, while it can still be used."""
    try:
        ticket = json.loads((directory / f"{identifier}.json").read_text())
    except FileNotFoundError:
        return None
    return ticket if time.time() < ticket["expires"] else None
