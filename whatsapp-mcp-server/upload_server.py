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
import hashlib
import os
import re
import secrets
import stat
import sys
import time
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.routing import Route

import uploads

RECEIVE_SECONDS = 5 * 60
SWEEP_SECONDS = 60
SEND_SWEEP_SECONDS = 2
MAX_WAITING = 6  # handed-over files held or coming in at once
UPLOAD_FOLDER = re.compile(r"[0-9a-f]{64}")  # uploads.ticket_id, and uploads.FILE_ID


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


def _refuse(status: int, reason: str, **headers: str) -> JSONResponse:
    return _Refusal({"error": reason}, status_code=status, headers={"Connection": "close", **headers})


def _unknown(*_) -> JSONResponse:
    """The one answer for a wrong, used and expired token and a wrong path: it says nothing to who is guessing."""
    return _refuse(404, "This upload link is not valid, was used, or has expired. Create a new one.")


async def _receive(request: Request, partial: Path) -> tuple[bytes, int, str]:
    """Stream the body into a new file and return its first bytes, size and SHA-256."""
    head, size, digest = b"", 0, hashlib.sha256()
    descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o200)
    with open(descriptor, "wb") as file:
        async with asyncio.timeout(RECEIVE_SECONDS):
            async for chunk in request.stream():
                size += len(chunk)
                request.state.received = size
                if size > uploads.MAX_BYTES:
                    raise OverflowError
                head += chunk[: uploads.HEAD_BYTES - len(head)]
                digest.update(chunk)
                file.write(chunk)
    if not size:
        raise uploads.UploadError("The file is empty.")
    return head, size, digest.hexdigest()


def _header(request: Request, name: str) -> str | None:
    """The header's value, or None when it is not there exactly once."""
    given = request.headers.getlist(name)
    return given[0] if len(given) == 1 else None


def _waiting(files: Path) -> int:
    return sum(1 for folder in files.iterdir() if folder.is_dir() and any(folder.iterdir()))


async def upload(request: Request) -> JSONResponse:
    tickets, files, send = request.app.state.tickets, request.app.state.files, request.app.state.send
    token = _header(request, "x-upload-token") or ""
    request.state.received = 0

    def log(outcome: str) -> None:
        # The hash's start matches the line to the link; never the token, the name or the content.
        link = uploads.ticket_id(token)[:12]
        print(f"upload {link}: {outcome}, {request.state.received} bytes", file=sys.stderr, flush=True)

    def refuse(status: int, outcome: str, reason: str) -> JSONResponse:
        log(outcome)
        return _refuse(status, reason)

    if send:
        ticket = uploads.read_send_ticket(tickets, token)
        giver = _header(request, "x-drop-from")
        if ticket is None or giver not in uploads.FROM_APPS:
            return _unknown()
        folder = files / ticket["id"]
        if folder.exists():
            return _unknown()
        try:
            details = uploads.drop_details(
                giver,
                _header(request, "x-drop-name"),
                request.headers.get("x-drop-since"),
                request.headers.get("x-drop-place"),
            )
        except uploads.KindError as exc:
            return refuse(415, "refused type", str(exc))
        except uploads.UploadError as exc:
            return refuse(400, "refused headers", f"{exc} The link still works.")
        name = details["name"]
        # Nothing is awaited from here until the file is open, so two cannot take the last place.
        if _waiting(files) >= MAX_WAITING:
            # No Retry-After: a place is free when a question is answered, which nobody can time.
            return refuse(
                503,
                "full",
                f"{MAX_WAITING} files are already waiting. Answer the open questions or wait up to "
                f"{uploads.TICKET_SECONDS // 60} minutes, then use this link again, or a new one if it has expired.",
            )
    else:
        name = uploads.read_ticket(tickets, token)
        if name is None:
            return _unknown()
        folder = files / uploads.ticket_id(token)

    wait = uploads.KEEP_SECONDS // 60
    no_room = (507, "no space", f"There is no room for the file now. Create a new link in {wait} minutes.")
    partial = folder / ".partial"
    limit = uploads.MAX_BYTES >> 20
    # An app that hands a file over would only be refused again with a new link.
    retry = "" if send else " The link is used up; create a new one."
    try:
        folder.mkdir(mode=0o700)
    except FileExistsError:
        return _unknown()
    except OSError:
        return refuse(*no_room)
    try:
        head, size, digest = await _receive(request, partial)
        final = folder / uploads.checked_name(name, head)
        # Unreadable until here, so that nothing can send a file that is not checked yet.
        partial.chmod(0o600)
        partial.rename(final)
        if send:
            if time.time() >= ticket["expires"]:
                final.unlink()
                return refuse(408, "too late", "The link ran out before the file was in. Create a new link.")
            _record(final, details, size, digest, ticket["expires"])
    except uploads.UploadError as exc:
        return refuse(415, "refused type", f"{exc}{retry}")
    except OverflowError:
        return refuse(413, "too large", f"The file is larger than {limit} MB.{retry}")
    except (TimeoutError, ClientDisconnect):
        return refuse(408, "cut off or timed out", "The upload did not finish. Create a new link.")
    except OSError:
        return refuse(*no_room)
    finally:
        partial.unlink(missing_ok=True)
    log("accepted")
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


async def admit(request: Request) -> JSONResponse:
    # Turned away before the link is looked at, so that it still works afterwards.
    if request.app.state.places.locked():
        return _refuse(503, "The upload service is busy. Try the same command again in a minute.")
    async with request.app.state.places:
        return await upload(request)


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


def sweep(files: Path) -> None:
    """Delete uploads past their time, and on a mount of the folder's own all else too."""
    # A mount is the receiver's alone; any other folder may hold files somebody wants to keep.
    mount = os.path.ismount(files)
    for entry in files.iterdir():
        with contextlib.suppress(OSError):
            named = UPLOAD_FOLDER.fullmatch(entry.name)
            info = entry.lstat()
            sound = named and stat.S_ISDIR(info.st_mode) and info.st_mode & stat.S_IRWXU == stat.S_IRWXU
            # Kept longer than a link lives, so that the folder of a used one stops a second use.
            # Ahead of now counts too: a clock set back must not free a link just used.
            if not (sound and abs(time.time() - info.st_mtime) <= uploads.KEEP_SECONDS) and (named or mount):
                _remove(entry)


def sweep_send(tickets: Path, files: Path, everything: bool = False) -> None:
    """Delete handed-over files that are done with or out of time, or at a start all of them.

    The emptied folder stays for as long as sweep() keeps one, so that its link stays used.
    """
    mount = os.path.ismount(files)
    for entry in files.iterdir():
        with contextlib.suppress(OSError):
            named = UPLOAD_FOLDER.fullmatch(entry.name)
            if not (named or mount):
                continue
            if not (named and _unlock(entry)):
                _remove(entry)
                continue
            old = abs(time.time() - entry.lstat().st_mtime) > uploads.KEEP_SECONDS
            inside = list(entry.iterdir())
            if not inside:
                if old:
                    entry.rmdir()
            # "old" catches what a crash left without a record.
            elif everything or old or uploads.send_file_over(tickets, files, entry.name):
                for path in inside:
                    _remove(path)


def create_app(tickets: Path, files: Path, send: bool = False) -> Starlette:
    async def keep_sweeping() -> None:
        while True:
            await asyncio.sleep(SEND_SWEEP_SECONDS if send else SWEEP_SECONDS)
            if send:
                sweep_send(tickets, files)
            else:
                sweep(files)

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette):
        with contextlib.suppress(OSError):  # not ours to change where somebody else made the folder
            files.chmod(files.stat().st_mode | stat.S_IRWXU)
        if send:
            sweep_send(tickets, files, everything=True)
        else:
            sweep(files)
        sweeper = asyncio.create_task(keep_sweeping())
        yield
        sweeper.cancel()

    routes = [Route("/drop", admit, methods=["POST"])]
    app = Starlette(routes=routes, exception_handlers={404: _unknown}, lifespan=lifespan)
    app.router.redirect_slashes = False
    app.state.tickets, app.state.files, app.state.send = tickets, files, send
    # Fewer for the send socket, whose one caller is a proxy and which holds few files.
    app.state.places = asyncio.Semaphore(8 if send else 64)
    return app


def _socket(setting: str) -> Path:
    address = Path(os.environ[setting])
    # Whatever lies there is deleted, so a folder named by mistake must not get that far.
    if not address.name.endswith(".sock"):
        sys.exit(f"{setting} must name a file ending in .sock, such as /sock/upload.sock")
    return address


def _server(app: Starlette, address: Path) -> uvicorn.Server:
    return uvicorn.Server(
        uvicorn.Config(
            app,
            uds=str(address),
            # Named, so that no parser written in C comes in when a package that holds one is installed.
            http="h11",
            ws="none",
            access_log=False,
            server_header=False,
            headers=[("Cache-Control", "no-store"), ("Referrer-Policy", "no-referrer")],
            # Room for many uploads at once within 256 MB, with up to 128 MB of files kept in memory.
            # Above the places, so that a refusal can still be said: this one only drops.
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
