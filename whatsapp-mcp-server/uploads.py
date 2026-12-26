"""One-time upload tickets and the rules for what may be uploaded.

Shared by the MCP server, which makes the tickets, and upload_server, which faces
the internet. Standard library only, so that upload_server loads nothing that can
reach a chat.

An upload ticket is for a public link: it names the one file the link takes, by size and
SHA-256. A "send" ticket takes a file that another app hands over, which waits until a send of
it is approved. The MCP server can only write the tickets folder, so its claim on such
a file and its "done with it" are files there, which upload_server's sweep obeys.
"""

import contextlib
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import time
import unicodedata
import urllib.parse
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from enum import Enum
from pathlib import Path

TICKET_SECONDS = 15 * 60  # a send ticket
PUBLIC_SECONDS = 5 * 60  # an upload ticket
WAIT_SECONDS = 15 * 60  # an uploaded file, from its arrival
# Longer than a ticket lives: the folder a used ticket leaves behind is what stops a second use.
# An upload ticket itself stays as long, for the send to read the file's hash from.
KEEP_SECONDS = 25 * 60
MAX_LIVE_TICKETS = 50  # used ones count until they expire
MAX_BYTES = 32 * 1024 * 1024
MAX_STEM_BYTES = 100
HEAD_BYTES = 4096
# A claimed file outlives its waiting time, so that it is not deleted mid-send, but not by more than this.
CLAIM_SECONDS = 10 * 60
MAX_NAME_BYTES = 255

TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
FILE_ID = re.compile(r"[0-9a-f]{64}")
FROM_APPS = ("icloud", "whatsapp", "archive", "budget")
PLACES = ("mail", "drive", "messages")  # inside the iCloud app
RECORD = ".record"  # no cleaned name starts with a dot
_MOST_RECORD_BYTES = 4096
_SINCE = re.compile(
    r"(\d{4})-(\d\d)-(\d\d)[Tt](\d\d):(\d\d):(\d\d)(?:\.\d+)?(?:[Zz]|([+-])([01]\d|2[0-3]):([0-5]\d))", re.ASCII
)

_PICTURES = {".jpg", ".jpeg", ".png"}
_OFFICE = {".docx", ".xlsx", ".pptx"}
_VIDEOS = {".mp4", ".mov"}
_TEXT = {".txt", ".csv"}
ALLOWED = _PICTURES | _OFFICE | _VIDEOS | _TEXT | {".pdf", ".ogg"}

_OPENXML = "application/vnd.openxmlformats-officedocument."
CONTENT_TYPES = {
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".pdf": "application/pdf",
    ".ogg": "audio/ogg",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".docx": _OPENXML + "wordprocessingml.document",
    ".xlsx": _OPENXML + "spreadsheetml.sheet",
    ".pptx": _OPENXML + "presentationml.presentation",
    ".txt": "text/plain",
    ".csv": "text/csv",
}


# What shows as nothing although it is not a space: fillers and empty glyphs.
_BLANKS = "\u115f\u1160\u2800\u3164\uffa0\U00016fe4\U0001d159"
# Unicode's default-ignorable code points, those of category C included or not.
_IGNORABLE = re.compile(
    "[\u00ad\u034f\u061c\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufe00-\ufe0f\ufeff\ufff0-\ufff8"
    "\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0000-\U000e0fff]"
)
# The joiner and the two selectors that pick how a symbol looks. Each could carry hidden bits.
_ZWJ = "\u200d"
_SELECTORS = "\ufe0e\ufe0f"
# Symbols with an emoji form that Unicode files as punctuation or a letter.
_ODD_SYMBOLS = "\u203c\u2049\u2139\u3030\u303d"
_VIRAMA = 9  # the combining class
_ZWNJ = "\u200c"  # Persian needs it between letters
# The flags of England, Scotland and Wales are a black flag and tag letters. Any other tags could hide words.
_HOME_NATIONS = "|".join("".join(chr(0xE0000 + ord(c)) for c in region) for region in ("gbeng", "gbsct", "gbwls"))
_FLAGS = re.compile(f"\U0001f3f4(?:{_HOME_NATIONS})\U000e007f")


def _new_emoji(c: str) -> bool:
    """A code point in the emoji blocks that this Python's Unicode does not know yet."""
    return "\U0001f300" <= c <= "\U0001faff" and unicodedata.category(c) == "Cn"


def _arabic_letter(c: str) -> bool:
    return unicodedata.category(c) == "Lo" and unicodedata.name(c, "").startswith("ARABIC")


def _parts_letters(text: str, i: int) -> bool:
    """Whether the character at i stands between two Arabic-script letters, marks on the first one aside."""
    before = i - 1
    while before >= 0 and unicodedata.category(text[before]) == "Mn":
        before -= 1
    return before >= 0 and i + 1 < len(text) and _arabic_letter(text[before]) and _arabic_letter(text[i + 1])


def _emoji(c: str) -> bool:
    if "\U0001f3fb" <= c <= "\U0001f3ff":  # a skin tone
        return True
    # The two arrows are emoji too, as in a shaking head.
    return unicodedata.category(c) == "So" or c in "\u2194\u2195" or _new_emoji(c)


def _changes_the_look(c: str, before: list[str], after: str) -> bool:
    """Whether a joiner or a selector, here, changes what a person sees."""
    last = before[-1] if before else " "
    if c in _SELECTORS:
        if last in "0123456789#*":
            return after == "\u20e3"  # a keycap
        return last in _ODD_SYMBOLS or unicodedata.category(last)[0] == "S" or _new_emoji(last)
    if unicodedata.combining(last) == _VIRAMA:
        return unicodedata.category(after)[0] == "L"
    if last in _SELECTORS:
        last = before[-2]
    return _emoji(last) and _emoji(after)


def without_unseen(text: str) -> str:
    """Text without what a person cannot see. Every space but the line break becomes a plain one."""
    seen: list[str] = []
    flags = {i for flag in _FLAGS.finditer(text) for i in range(*flag.span())}
    for i, c in enumerate(text):
        if i in flags or c == "\n" or c == _ZWJ or c in _SELECTORS or (c == _ZWNJ and _parts_letters(text, i)):
            pass
        elif c == "\t" or c in _BLANKS or (c.isspace() and unicodedata.category(c) != "Cc"):
            c = " "
        elif (unicodedata.category(c)[0] == "C" and not _new_emoji(c)) or _IGNORABLE.match(c):
            continue
        seen.append(c)
    # A second pass, so that a joiner is judged by what stays around it.
    kept: list[str] = []
    for i, c in enumerate(seen):
        after = seen[i + 1] if i + 1 < len(seen) else " "
        if (c != _ZWJ and c not in _SELECTORS) or _changes_the_look(c, kept, after):
            kept.append(c)
    return "".join(kept)


class UploadError(ValueError):
    """An upload that is refused, with a reason worth showing."""


class KindError(UploadError):
    """A name whose kind of file is not taken."""


def clean_name(filename: str, handed: bool = False) -> str:
    """The name the recipient sees, without a path or characters that disguise it.

    A handed-over file keeps as much of its name as a disk takes.
    """
    name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    # Among what cannot be seen are the marks that make "gpj.exe" read as "exe.jpg".
    name = without_unseen(name.replace("\n", ""))
    stem, extension = os.path.splitext(" ".join(name.split()).lstrip(". "))
    extension = extension.lower()
    if extension not in ALLOWED:
        kinds = ", ".join(sorted(e[1:] for e in ALLOWED))
        raise KindError(f"The filename must end in one of: {kinds}. Convert other pictures to JPEG or PNG first.")
    room = MAX_NAME_BYTES - len(extension) if handed else MAX_STEM_BYTES
    # Cleaned again, as the cut may leave a joiner or selector with nothing to act on.
    stem = without_unseen(stem.encode()[:room].decode(errors="ignore")).strip()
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
        # An Opus stream's first Ogg page holds only its OpusHead, so the offset is fixed.
        matches = head.startswith(b"OggS") and head[28:36] == b"OpusHead"
    elif extension in _VIDEOS:
        matches = head[4:8] == b"ftyp"
    elif extension in _OFFICE:
        matches = head.startswith(b"PK\x03\x04")
    else:
        matches = extension in _TEXT and b"\0" not in head
    if not matches:
        kind = "Ogg Opus" if extension == ".ogg" else extension[1:]
        raise UploadError(f"The file's content is not {kind}.")
    return name


def ticket_id(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def log(link: str, kind: str, size: int, outcome: str, giver: str | None = None) -> None:
    """One line about a link. Its hash's start names it; never the token, the file's name or its hash."""
    who = f" from={giver}" if giver else ""
    when = datetime.now(UTC).isoformat(timespec="seconds")
    # stderr, as stdout is the protocol's on stdio.
    print(
        f"{when} upload link={link[:12]} kind={kind}{who} bytes={size} outcome={outcome}", file=sys.stderr, flush=True
    )


def create_ticket(
    directory: Path, filename: str, size: int | None = None, sha256: str | None = None
) -> tuple[str, float]:
    """Store a ticket for one file and return its token and when it expires.

    Only the token's hash is stored, so the folder gives nobody a way to upload. A ticket made
    without the file's size and SHA-256 takes nothing.
    """
    name = clean_name(filename)
    promised = {}
    if size is not None or sha256 is not None:
        if type(size) is not int or not 0 < size <= MAX_BYTES:
            raise UploadError(f"Give the file's size in bytes, from 1 to {MAX_BYTES}.")
        if not isinstance(sha256, str) or not FILE_ID.fullmatch(sha256.lower()):
            raise UploadError("Give the file's SHA-256 as 64 hex digits.")
        promised = {"size": size, "sha256": sha256.lower()}
    now = time.time()
    live = 0
    for path in directory.iterdir():
        if path.suffix not in (".json", ".done", ".unclear"):
            continue
        with contextlib.suppress(FileNotFoundError):
            age = now - path.stat().st_mtime
            if age > KEEP_SECONDS:
                path.unlink()
            elif path.suffix == ".json" and age <= PUBLIC_SECONDS:
                live += 1
    if live >= MAX_LIVE_TICKETS:
        raise UploadError(f"Too many upload links are open. Try again in {PUBLIC_SECONDS // 60} minutes.")

    token = secrets.token_urlsafe(32)
    expires = now + PUBLIC_SECONDS
    write_json(directory / f"{ticket_id(token)}.json", {"name": name, **promised, "made": now, "expires": expires})
    log(ticket_id(token), "public", promised.get("size", 0), "made")
    return token, expires


def write_json(path: Path, data: dict) -> None:
    """Write a file that is never seen half-written."""
    partial = path.with_suffix(".partial")
    partial.write_text(json.dumps(data))
    partial.rename(path)


def read_ticket(directory: Path, token: str) -> dict | None:
    """The name, size and SHA-256 a token is good for, or None when it is good for nothing."""
    if not TOKEN.fullmatch(token):
        return None
    try:
        ticket = json.loads((directory / f"{ticket_id(token)}.json").read_text())
    except FileNotFoundError:
        return None
    return ticket if "sha256" in ticket and time.time() < ticket["expires"] else None


def _mark(tickets: Path, path: str | Path, kind: str) -> Path | None:
    """Where a mark on a waiting file goes: by the name of the folder the file lies in."""
    folder = Path(path).parent.name
    return tickets / f"{folder}.{kind}" if FILE_ID.fullmatch(folder) else None


def upload_ticket(tickets: Path, path: str | Path) -> tuple[int, str] | None:
    """The size and SHA-256 that an uploaded file's own link was made for, or None."""
    mark = _mark(tickets, path, "json")
    if mark is None:
        return None
    try:
        ticket = json.loads(mark.read_text())
        return ticket["size"], ticket["sha256"]
    except (FileNotFoundError, KeyError):
        return None


def mark_sent(tickets: Path, path: str | Path) -> None:
    """Mark an uploaded file as sent, for upload_server to delete."""
    if mark := _mark(tickets, path, "done"):
        mark.touch()


def is_sent(tickets: Path, path: str | Path) -> bool:
    mark = _mark(tickets, path, "done")
    return mark is not None and mark.exists()


def mark_unclear(tickets: Path, path: str | Path) -> None:
    """Remember that a waiting file may have gone out."""
    if mark := _mark(tickets, path, "unclear"):
        mark.touch()


def unmark_unclear(tickets: Path, path: str | Path) -> None:
    """For a send that surely did not happen."""
    if mark := _mark(tickets, path, "unclear"):
        mark.unlink(missing_ok=True)


def unclear_since(tickets: Path, path: str | Path) -> int | None:
    """When a waiting file was last marked, or None. It differs after every new mark."""
    if mark := _mark(tickets, path, "unclear"):
        with contextlib.suppress(FileNotFoundError):
            return mark.stat().st_mtime_ns
    return None


def is_unclear(tickets: Path, path: str | Path) -> bool:
    return unclear_since(tickets, path) is not None


def send_folder(tickets: Path) -> Path:
    """Where the send tickets and the marks on handed-over files are."""
    # A folder of their own, so that neither kind of ticket can pass for the other.
    return tickets / "send"


def create_send_ticket(tickets: Path) -> tuple[str, str, float]:
    """A ticket for one handed-over file: the code that drops it, the id that names it, and when it ends."""
    directory = send_folder(tickets)
    directory.mkdir(exist_ok=True)
    now = time.time()
    live = 0
    for path in directory.iterdir():
        # A send may take its marks away meanwhile.
        with contextlib.suppress(FileNotFoundError):
            # Marks and tickets alike stay longer than any file they speak of.
            age = now - path.stat().st_mtime
            if age > KEEP_SECONDS:
                path.unlink()
            elif path.suffix == ".json" and age <= TICKET_SECONDS:
                live += 1
    if live >= MAX_LIVE_TICKETS:
        raise UploadError("Too many links for handed-over files are open. Try again in 15 minutes.")
    token, file_id = secrets.token_urlsafe(32), secrets.token_hex(32)
    expires = now + TICKET_SECONDS
    write_json(directory / f"{ticket_id(token)}.json", {"id": file_id, "expires": expires})
    log(ticket_id(token), "app", 0, "made")
    return token, file_id, expires


def clear_send_tickets(tickets: Path) -> None:
    """For the MCP server's start: no send ticket, claim or mark lives through a restart."""
    for path in send_folder(tickets).glob("*"):
        path.unlink(missing_ok=True)


def read_send_ticket(tickets: Path, token: str) -> dict | None:
    """The file id and end of a send ticket, or None when the code is good for nothing."""
    if not TOKEN.fullmatch(token):
        return None
    try:
        ticket = json.loads((send_folder(tickets) / f"{ticket_id(token)}.json").read_text())
    except FileNotFoundError:
        return None
    return ticket if time.time() < ticket["expires"] else None


def _ticket_end(tickets: Path, file_id: str) -> float | None:
    for path in send_folder(tickets).glob("*.json"):
        with contextlib.suppress(FileNotFoundError, ValueError):
            ticket = json.loads(path.read_text())
            if ticket["id"] == file_id:
                return ticket["expires"]
    return None


def drop_details(giver: str, name: str | None, since: str | None, place: str | None) -> dict:
    """Check what the headers say of a handed-over file. The giver itself is checked by the caller."""
    decoded = None
    if name and name.isascii():
        raw = urllib.parse.unquote_to_bytes(name)
        if len(raw) <= MAX_NAME_BYTES:
            with contextlib.suppress(UnicodeDecodeError):
                decoded = raw.decode()
    if decoded is None:
        raise UploadError(
            f"Send the file's name in X-Drop-Name, percent-encoded UTF-8 of at most {MAX_NAME_BYTES} bytes."
        )
    if place is not None and (giver != "icloud" or place not in PLACES):
        raise UploadError(f"Leave X-Drop-Place out, or from icloud set it to one of: {', '.join(PLACES)}.")
    return {
        "name": clean_name(decoded, handed=True),
        "from": giver,
        "place": place,
        "since": None if since is None else _moment(since),
    }


def _moment(since: str) -> float:
    """An RFC 3339 time as seconds. Parsed here, to keep the text away from a parser written in C."""
    refusal = UploadError("X-Drop-Since must be a past time as in 2025-03-03T10:00:00Z. Correct it or leave it out.")
    match = _SINCE.fullmatch(since)
    if not match:
        raise refusal
    *fields, sign, hours, minutes = match.groups()
    offset = timedelta(hours=int(hours or 0), minutes=int(minutes or 0))
    try:
        moment = datetime(*map(int, fields), tzinfo=timezone(-offset if sign == "-" else offset))
        seconds = moment.timestamp()
        datetime.fromtimestamp(seconds, UTC)  # the reader's way back must work too
    except (ValueError, OverflowError):
        raise refusal from None
    if seconds > time.time() + 24 * 60 * 60:
        raise refusal
    return seconds


class SendState(Enum):
    UNKNOWN = "no such file"  # never was, or refused or deleted
    SENT = "sent"
    NOT_ARRIVED = "not arrived"
    HERE = "here"
    EXPIRED = "out of time"


@dataclass(frozen=True)
class SendFile:
    path: Path
    name: str
    origin: str  # one of FROM_APPS
    place: str | None
    since: float | None
    size: int
    sha256: str
    content_type: str
    arrived: float
    expires: float


def _checked_record(folder: Path, end: float) -> SendFile:
    """What the record says of its file, believed only as far as it fits the ticket and the file.

    upload_server writes it, and the internet reaches upload_server. Raises ValueError, or OSError.
    """
    # Neither a link nor a pipe: the one leads elsewhere, the other never ends.
    descriptor = os.open(folder / RECORD, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with open(descriptor, "rb") as file:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("not a regular file")
        data = file.read(_MOST_RECORD_BYTES + 1)
    if len(data) > _MOST_RECORD_BYTES:
        raise ValueError("too large")
    record = json.loads(data)
    record["origin"] = record.pop("from")
    found = SendFile(path=folder / str(record["name"]), **record)  # TypeError for a field too many or too few
    if not (
        isinstance(found.name, str)
        and found.name == clean_name(found.name, handed=True)
        and found.content_type == CONTENT_TYPES[os.path.splitext(found.name)[1]]
        and found.origin in FROM_APPS
        and (found.place is None or (found.origin == "icloud" and found.place in PLACES))
        and (found.since is None or type(found.since) in (int, float))
        and type(found.arrived) in (int, float)
        and type(found.size) is int
        and isinstance(found.sha256, str)
        and FILE_ID.fullmatch(found.sha256)
        and found.expires == end
    ):
        raise ValueError("a field does not fit")
    if found.since is not None:
        datetime.fromtimestamp(found.since)  # the question shows it as a date
    real = os.lstat(found.path)
    if not stat.S_ISREG(real.st_mode) or real.st_size != found.size:
        raise ValueError("not the file the record speaks of")
    return found


def read_send_file(tickets: Path, files: Path, file_id: str) -> tuple[SendState, SendFile | None]:
    """What became of a handed-over file, and the file itself when it is here."""
    if not FILE_ID.fullmatch(file_id):
        return SendState.UNKNOWN, None
    # Looked at first: the mark outlives the file and its ticket.
    if (send_folder(tickets) / f"{file_id}.sent").exists():
        return SendState.SENT, None
    end = _ticket_end(tickets, file_id)
    if end is None or (send_folder(tickets) / f"{file_id}.done").exists():
        return SendState.UNKNOWN, None
    if time.time() >= end:
        return SendState.EXPIRED, None
    folder = files / file_id
    try:
        if folder.is_symlink():
            return SendState.UNKNOWN, None
        return SendState.HERE, _checked_record(folder, end)
    except FileNotFoundError:
        # A folder left empty is a used link: the file was refused or deleted, and none can follow.
        with contextlib.suppress(FileNotFoundError):
            if not any(folder.iterdir()):
                return SendState.UNKNOWN, None
        # A record that names a file that is gone is not waiting for one either.
        gone = os.path.lexists(folder / RECORD)
        return (SendState.UNKNOWN if gone else SendState.NOT_ARRIVED), None
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        return SendState.UNKNOWN, None


def claim_send_file(tickets: Path, files: Path, file_id: str) -> SendFile | None:
    """Take a file that is here in order to send it. Only one caller ever gets it."""
    found = read_send_file(tickets, files, file_id)[1]
    if found is None:
        return None
    try:
        (send_folder(tickets) / f"{file_id}.claim").touch(exist_ok=False)
    except FileExistsError:
        return None
    return found


def is_claimed(tickets: Path, file_id: str) -> bool:
    return (send_folder(tickets) / f"{file_id}.claim").exists()


def release_send_file(tickets: Path, file_id: str) -> None:
    """Give a claim back, after a send that surely did not happen."""
    if FILE_ID.fullmatch(file_id):
        (send_folder(tickets) / f"{file_id}.claim").unlink(missing_ok=True)


def finish_send_file(tickets: Path, file_id: str, sent: bool = False) -> None:
    """Mark a file as sent or refused, for upload_server to delete."""
    if FILE_ID.fullmatch(file_id):
        if sent:
            (send_folder(tickets) / f"{file_id}.sent").touch()
        (send_folder(tickets) / f"{file_id}.done").touch()


def send_file_over(tickets: Path, files: Path, file_id: str) -> bool:
    """Say whether what waits under this id is to be deleted now."""
    marks = send_folder(tickets)
    if (marks / f"{file_id}.done").exists():
        return True
    try:
        record = json.loads((files / file_id / RECORD).read_text())
    except FileNotFoundError:
        return False  # still coming in
    if _ticket_end(tickets, file_id) is None:
        return True  # the MCP server started again
    try:
        return time.time() > (marks / f"{file_id}.claim").stat().st_mtime + CLAIM_SECONDS
    except FileNotFoundError:
        return time.time() >= record["expires"]
