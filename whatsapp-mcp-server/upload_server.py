"""Receives a file for send_file to send: one POST /drop per one-time token.

This is the one part that anybody on the internet may reach, so it runs as a
process of its own, best with no network and nothing of WhatsApp mounted. It
listens on a unix socket behind a proxy, never opens what it receives, and never
gives a file back.

A second socket, for the proxy that only other apps of the same owner reach, takes
the files they hand over, under send tickets and into a folder of their own.
"""

import asyncio
import contextlib
import errno
import hashlib
import os
import re
import secrets
import stat
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.routing import Route

import uploads
from slow_tick import SlowTickServer

# The whole body has this long, and on top of it the time its size takes at this speed.
SLOW_GRACE_SECONDS = 30
SLOW_BYTES_A_SECOND = 256 * 1024
SWEEP_SECONDS = 2
OLD_SECONDS = 17 * 60  # a waiting copy still there at this age should have gone
MAX_WAITING = 6  # handed-over files held or coming in at once
MAX_PUBLIC_UPLOADS = 4  # under way at once on the public socket
MAX_TRIES = 5  # for each link
UPLOAD_FOLDER = re.compile(r"[0-9a-f]{64}")  # uploads.ticket_id, and uploads.FILE_ID
# The bytes still to come of each upload under way, by its folder: a link in use, and room spoken for.
_under_way: dict[Path, int] = {}
_told_old: set[Path] = set()


class _Refusal(JSONResponse):
    """Stays open until the proxy has it: closed while the file still comes in, the answer is lost."""

    async def __call__(self, scope, receive, send) -> None:
        await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
        await send({"type": "http.response.body", "body": self.body, "more_body": True})
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(1):
                # Without reading, the proxy's writes stop and it turns to the answer, then closes.
                for _ in range(4):
                    await asyncio.sleep(0.01)
                    if (await receive())["type"] == "http.disconnect":
                        break
        await send({"type": "http.response.body", "body": b""})


def _refuse(status: int, reason: str, code: str | None = None, **headers: str) -> JSONResponse:
    """A refusal in words, or where one status stands for two things, by its code with the words beside it."""
    content = {"error": code, "message": reason} if code else {"error": reason}
    return _Refusal(content, status_code=status, headers={"Connection": "close", **headers})


def _unknown(*_) -> JSONResponse:
    """The one answer for a wrong, used and expired token and a wrong path: it says nothing to who is guessing."""
    return _refuse(
        404,
        "This upload link is not valid, was used, or has expired. "
        "Check whether your file arrived before you create a new one.",
    )


async def _receive(request: Request, folder: Path, expected: int) -> tuple[bytes, int, str]:
    """Stream the body into a new file and return its first bytes, size and SHA-256."""
    head, size, digest = b"", 0, hashlib.sha256()
    descriptor = os.open(folder / ".partial", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o200)
    with open(descriptor, "wb") as file:
        async with asyncio.timeout(SLOW_GRACE_SECONDS + expected / SLOW_BYTES_A_SECOND):
            async for chunk in request.stream():
                size += len(chunk)
                request.state.received = size
                # No more than the room that was counted, whatever the headers say.
                if size > expected:
                    raise OverflowError
                _under_way[folder] = expected - size
                head += chunk[: uploads.HEAD_BYTES - len(head)]
                digest.update(chunk)
                file.write(chunk)
    return head, size, digest.hexdigest()


def _room(files: Path, size: int) -> bool:
    """Whether the volume has this much free beside what uploads under way have still to write."""
    volume = os.statvfs(files)
    device = files.stat().st_dev
    spoken_for = sum(left for folder, left in _under_way.items() if folder.parent.stat().st_dev == device)
    return size <= volume.f_bavail * volume.f_frsize - spoken_for


def _header(request: Request, name: str) -> str | None:
    """The header's value, or None when it is not there exactly once."""
    given = request.headers.getlist(name)
    return given[0] if len(given) == 1 else None


def _waiting(files: Path) -> int:
    return sum(1 for folder in files.iterdir() if folder.is_dir() and any(folder.iterdir()))


def _busy(code: str | None) -> JSONResponse:
    return _refuse(503, "The upload service is busy. Wait and send to the same link.", code, **{"Retry-After": "10"})


def _no_room(code: str | None) -> JSONResponse:
    reason = "There is no room for the file now. Wait and send to the same link."
    return _refuse(503, reason, code, **{"Retry-After": "30"})


async def upload(request: Request) -> JSONResponse:
    tickets, files, send = request.app.state.tickets, request.app.state.files, request.app.state.send
    tries = request.app.state.tries
    token = _header(request, "x-upload-token") or ""
    request.state.received = 0
    giver = None

    def log(outcome: str) -> None:
        kind = "app" if send else "public"
        uploads.log(uploads.ticket_id(token), kind, request.state.received, outcome, giver)

    def coded(code: str | None) -> str | None:
        """The other apps pass on "error" alone, so to them it holds the words and no code."""
        return None if send else code

    # Strangers are answered here, before they can take a place or cost anything.
    if send:
        ticket = uploads.read_send_ticket(tickets, token)
        giver = _header(request, "x-drop-from")
        if ticket is None or giver not in uploads.FROM_APPS:
            return _unknown()
        folder = files / ticket["id"]
    else:
        ticket = uploads.read_ticket(tickets, token)
        if ticket is None:
            return _unknown()
        folder = files / uploads.ticket_id(token)
    # A folder that no upload is filling is what a stored file leaves behind.
    if folder.exists() and folder not in _under_way:
        return _unknown()
    if folder in tries and tries[folder][0] >= MAX_TRIES:
        return _refuse(429, f"This link has had {MAX_TRIES} tries. Create a new link.")

    def refused(status: int, outcome: str, reason: str, code: str | None = None) -> JSONResponse:
        """A try that stored nothing through the sender's doing, which counts."""
        tries[folder] = tries.get(folder, (0, 0))[0] + 1, ticket["expires"]
        log(outcome)
        return _refuse(status, reason, coded(code))

    length = request.headers.get("content-length")
    if send:
        try:
            details = uploads.drop_details(
                giver,
                _header(request, "x-drop-name"),
                request.headers.get("x-drop-since"),
                request.headers.get("x-drop-place"),
            )
        except uploads.KindError as exc:
            log("wrong kind")
            return _refuse(415, str(exc))
        except uploads.UploadError as exc:
            log("failed")
            return _refuse(400, f"{exc} The link still works.")
        name = details["name"]
        expected = uploads.MAX_BYTES if length is None else int(length)
        if expected > uploads.MAX_BYTES:
            log("too large")
            return _refuse(413, f"The file is larger than {uploads.MAX_BYTES >> 20} MB.")
    else:
        name, expected = ticket["name"], ticket["size"]
        if length is None:
            return refused(
                411, "wrong size", "Send the file with its length, as the command that came with the link does."
            )
        if int(length) != expected:
            return refused(
                422,
                "wrong size",
                "This link takes only the file it was made for, and this one has another size. "
                "Send that file to the same link, or create a new link for this one.",
                "wrong_size",
            )

    # Nothing is awaited from here until the file is open, so no two uploads can take the same place or room.
    if folder in _under_way or (not send and sum(f.parent == files for f in _under_way) >= MAX_PUBLIC_UPLOADS):
        log("busy")
        return _busy(coded("busy"))
    if send and _waiting(files) >= MAX_WAITING:
        log("busy")
        return _refuse(
            503,
            f"{MAX_WAITING} files are already waiting. Answer the open questions or wait up to "
            f"{uploads.TICKET_SECONDS // 60} minutes, then use this link again, or a new one if it has expired.",
            **{"Retry-After": "10"},
        )
    if not _room(files, expected):
        log("no room")
        return _no_room(coded("no_room"))

    stored = False

    def failed(exc: OSError) -> JSONResponse:
        """A failure of the service's own, which does not count."""
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            log("no room")
            return _no_room(coded("no_room"))
        log("failed")
        return _refuse(500, "The upload service failed. Send the file to the same link again.")

    try:
        folder.mkdir(mode=0o700)
    except FileExistsError:
        return _unknown()
    except OSError as exc:
        return failed(exc)
    _under_way[folder] = expected
    partial = folder / ".partial"
    try:
        head, size, digest = await _receive(request, folder, expected)
        if not send:
            # Before anything looks at what is in it.
            if size != expected:
                return refused(422, "wrong size", "Send the file the link was made for.", "wrong_size")
            if digest != ticket["sha256"]:
                return refused(
                    422,
                    "wrong file",
                    "This link takes only the file it was made for, and this is another one. "
                    "Send that file to the same link, or create a new link for this one.",
                    "wrong_file",
                )
        if not size:
            return refused(415, "wrong kind", "The file is empty.")
        final = folder / uploads.checked_name(name, head)
        # Unreadable until here, so that nothing can send a file that is not checked yet.
        partial.chmod(0o600)
        partial.rename(final)
        if send:
            if time.time() >= ticket["expires"]:
                return refused(408, "too slow", "The link ran out before the file was in. Create a new link.")
            _record(final, details, size, digest, ticket["expires"])
        stored = True
    except uploads.UploadError as exc:
        advice = "" if send else " Convert the file and create a new link for the new copy."
        return refused(415, "wrong kind", f"{exc}{advice}")
    except OverflowError:
        if expected < uploads.MAX_BYTES or not send:
            return refused(422, "wrong size", "More came than the length that was announced.", "wrong_size")
        return refused(413, "too large", f"The file is larger than {uploads.MAX_BYTES >> 20} MB.")
    except TimeoutError:
        return refused(408, "too slow", "The upload was too slow. Send the file to the same link again.")
    except ClientDisconnect:
        return refused(408, "broken off", "The upload did not finish. Send the file to the same link again.")
    except OSError as exc:
        return failed(exc)
    finally:
        del _under_way[folder]
        # Only a stored file spends the link.
        with contextlib.suppress(OSError):
            if not stored:
                _remove(folder)
    log("stored")
    # The giver of a handed-over file has no business with where it lies.
    where = {"name": final.name} if send else {"media_path": str(final)}
    return JSONResponse({**where, "bytes": size, "sha256": digest}, status_code=201)


def _record(final: Path, details: dict, size: int, digest: str, expires: float) -> None:
    """Write what the MCP server is told about a file. Without it the file has not arrived."""
    record = {
        **details,
        "name": final.name,
        "size": size,
        "sha256": digest,
        "content_type": uploads.CONTENT_TYPES[final.suffix],
        "arrived": time.time(),
        "expires": expires,
    }
    try:
        uploads.write_json(final.parent / uploads.RECORD, record)
    except OSError:
        final.unlink()
        (final.parent / f"{uploads.RECORD}.partial").unlink(missing_ok=True)
        raise


def _unlock(path: Path) -> bool:
    """Say whether this is a folder, and make it one that can be emptied and moved."""
    folder = stat.S_ISDIR(path.lstat().st_mode)
    if folder:
        path.chmod(0o700)
    return folder


def _remove(path: Path) -> None:
    """Delete whatever is at this path, however it was left, without following a link."""
    if not _unlock(path):
        path.unlink()
        return
    # Inner folders are moved up and not walked into, so that no depth of them is too much.
    waiting = list(path.iterdir())
    while waiting:
        entry = waiting.pop()
        if _unlock(entry):
            for child in entry.iterdir():
                _unlock(child)
                waiting.append(child.rename(path / secrets.token_hex(16)))
            entry.rmdir()
        else:
            entry.unlink()
    path.rmdir()


def _note_age(folder: Path, inside: list[Path]) -> None:
    """Say once that a waiting copy has outstayed its time, without saying which."""
    if folder in _told_old:
        return
    for path in inside:
        if path.name != uploads.RECORD and time.time() - path.lstat().st_mtime >= OLD_SECONDS:
            _told_old.add(folder)
            when = datetime.now(UTC).isoformat(timespec="seconds")
            print(f"{when} waiting copy too old", file=sys.stderr, flush=True)
            return


def _sweep(
    files: Path,
    over: Callable[[Path, list[Path]], bool],
    everything: bool,
    claimed: Callable[[str], bool] = lambda _: False,
) -> None:
    """Delete the files that are over, and on a mount of the folder's own all else too.

    The emptied folder stays for a while, so that its link stays used.
    """
    # A mount is the receiver's alone; any other folder may hold files somebody wants to keep.
    mount = os.path.ismount(files)
    for entry in files.iterdir():
        with contextlib.suppress(OSError):
            named = UPLOAD_FOLDER.fullmatch(entry.name)
            if not (named or mount):
                continue
            if not (named and _unlock(entry)):
                _remove(entry)
                continue
            # Ahead of now counts too: a clock set back must not free a link just used.
            old = abs(time.time() - entry.lstat().st_mtime) > uploads.KEEP_SECONDS
            inside = list(entry.iterdir())
            if not claimed(entry.name):
                _note_age(entry, inside)
            # "old" catches what a crash left behind. A file cut off by a restart was never stored.
            if old or (everything and inside == [entry / ".partial"]):
                _remove(entry)
            elif inside and (everything or over(entry, inside)):
                for path in inside:
                    _remove(path)


def sweep(tickets: Path, files: Path, everything: bool = False) -> None:
    """Delete uploads that were sent or are out of time, or at a start all of them."""

    def over(entry: Path, inside: list[Path]) -> bool:
        if (tickets / f"{entry.name}.done").exists():
            return True
        return any(abs(time.time() - path.lstat().st_mtime) >= uploads.WAIT_SECONDS for path in inside)

    _sweep(files, over, everything)


def sweep_send(tickets: Path, files: Path, everything: bool = False) -> None:
    """Delete handed-over files that are done with or out of time, or at a start all of them."""
    _sweep(
        files,
        lambda entry, _: uploads.send_file_over(tickets, files, entry.name),
        everything,
        claimed=lambda file_id: uploads.is_claimed(tickets, file_id),
    )


def create_app(tickets: Path, files: Path, send: bool = False) -> Starlette:
    clear = sweep_send if send else sweep

    async def keep_sweeping() -> None:
        while True:
            await asyncio.sleep(SWEEP_SECONDS)
            clear(tickets, files)
            for folder, (_, expires) in list(app.state.tries.items()):
                if time.time() >= expires:
                    del app.state.tries[folder]

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette):
        with contextlib.suppress(OSError):  # not ours to change where somebody else made the folder
            files.chmod(files.stat().st_mode | stat.S_IRWXU)
        clear(tickets, files, everything=True)
        sweeper = asyncio.create_task(keep_sweeping())
        yield
        sweeper.cancel()

    routes = [Route("/drop", upload, methods=["POST"])]
    app = Starlette(routes=routes, exception_handlers={404: _unknown}, lifespan=lifespan)
    app.router.redirect_slashes = False
    app.state.tickets, app.state.files, app.state.send = tickets, files, send
    app.state.tries = {}
    return app


def _socket(setting: str) -> Path:
    address = Path(os.environ[setting])
    # Whatever lies there is deleted, so a folder named by mistake must not get that far.
    if not address.name.endswith(".sock"):
        sys.exit(f"{setting} must name a file ending in .sock, such as /sock/upload.sock")
    return address


def _server(app: Starlette, address: Path) -> SlowTickServer:
    return SlowTickServer(
        uvicorn.Config(
            app,
            uds=str(address),
            # Named, so that no parser written in C comes in when a package that holds one is installed.
            http="h11",
            ws="none",
            access_log=False,
            server_header=False,
            headers=[("Cache-Control", "no-store"), ("Referrer-Policy", "no-referrer")],
            # Above the uploads taken at once, so that a refusal can still be said: this one only drops.
            limit_concurrency=16 if app.state.send else 128,
            timeout_keep_alive=5,
            # Errors and the upload lines only.
            log_level="error",
        )
    )


async def _serve(servers: list[uvicorn.Server]) -> None:
    async def serve(server: uvicorn.Server) -> None:
        await server.serve()
        # One socket alone would look healthy while the other is dead.
        if not server.started:
            sys.exit(3)

    await asyncio.gather(*map(serve, servers))


def main() -> None:
    tickets = Path(os.environ["WHATSAPP_UPLOAD_TICKETS"])
    files = Path(os.environ["WHATSAPP_UPLOAD_FILES"])
    listen = [(_socket("WHATSAPP_UPLOAD_SOCKET"), files, False)]
    if os.getenv("WHATSAPP_SEND_SOCKET") or os.getenv("WHATSAPP_SEND_FILES"):
        if not (os.getenv("WHATSAPP_SEND_SOCKET") and os.getenv("WHATSAPP_SEND_FILES")):
            sys.exit("Set both WHATSAPP_SEND_SOCKET and WHATSAPP_SEND_FILES, or neither")
        send_files = Path(os.environ["WHATSAPP_SEND_FILES"])
        one, other = files.resolve(), send_files.resolve()
        if one.is_relative_to(other) or other.is_relative_to(one):
            sys.exit("WHATSAPP_SEND_FILES and WHATSAPP_UPLOAD_FILES must be folders apart from each other")
        listen.append((_socket("WHATSAPP_SEND_SOCKET"), send_files, True))
        if listen[0][0] == listen[1][0]:
            sys.exit("WHATSAPP_SEND_SOCKET must not be WHATSAPP_UPLOAD_SOCKET")
    for address, _, _ in listen:
        with contextlib.suppress(FileNotFoundError):
            _remove(address)
    servers = [_server(create_app(tickets, folder, send), address) for address, folder, send in listen]
    asyncio.run(_serve(servers))


if __name__ == "__main__":
    main()
