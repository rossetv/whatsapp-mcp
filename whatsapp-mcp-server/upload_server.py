"""Receives a file for send_file to send: one POST /drop per one-time token.

This is the one part that anybody on the internet may reach, so it runs as a
process of its own, best with no network and nothing of WhatsApp mounted. It
listens on a unix socket behind a proxy, never opens what it receives, and never
gives a file back.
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
UPLOAD_FOLDER = re.compile(r"[0-9a-f]{64}")  # uploads.ticket_id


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


def _refuse(status: int, reason: str) -> JSONResponse:
    return _Refusal({"error": reason}, status_code=status, headers={"Connection": "close"})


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


async def upload(request: Request) -> JSONResponse:
    tickets, files = request.app.state.tickets, request.app.state.files
    given = request.headers.getlist("x-upload-token")
    token = given[0] if len(given) == 1 else ""
    name = uploads.read_ticket(tickets, token)
    if name is None:
        return _unknown()
    folder = files / uploads.ticket_id(token)
    request.state.received = 0

    def log(outcome: str) -> None:
        # The hash's start matches the line to the link; never the token, the name or the content.
        link = uploads.ticket_id(token)[:12]
        print(f"upload {link}: {outcome}, {request.state.received} bytes", file=sys.stderr, flush=True)

    def refuse(status: int, outcome: str, reason: str) -> JSONResponse:
        log(outcome)
        return _refuse(status, reason)

    wait = uploads.KEEP_SECONDS // 60
    no_room = (507, "no space", f"There is no room for the file now. Create a new link in {wait} minutes.")
    partial = folder / ".partial"
    limit = uploads.MAX_BYTES >> 20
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
    except uploads.UploadError as exc:
        return refuse(415, "refused type", f"{exc} The link is used up; create a new one.")
    except OverflowError:
        reason = f"The file is larger than {limit} MB. The link is used up; create a new one."
        return refuse(413, "too large", reason)
    except (TimeoutError, ClientDisconnect):
        return refuse(408, "cut off or timed out", "The upload did not finish. Create a new link.")
    except OSError:
        return refuse(*no_room)
    finally:
        partial.unlink(missing_ok=True)
    log("accepted")
    return JSONResponse({"media_path": str(final), "bytes": size, "sha256": digest}, status_code=201)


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


def create_app(tickets: Path, files: Path) -> Starlette:
    async def keep_sweeping() -> None:
        while True:
            sweep(files)
            await asyncio.sleep(SWEEP_SECONDS)

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette):
        with contextlib.suppress(OSError):  # not ours to change where somebody else made the folder
            files.chmod(files.stat().st_mode | stat.S_IRWXU)
        sweep(files)
        sweeper = asyncio.create_task(keep_sweeping())
        yield
        sweeper.cancel()

    routes = [Route("/drop", admit, methods=["POST"])]
    app = Starlette(routes=routes, exception_handlers={404: _unknown}, lifespan=lifespan)
    app.router.redirect_slashes = False
    app.state.tickets, app.state.files = tickets, files
    app.state.places = asyncio.Semaphore(64)
    return app


if __name__ == "__main__":
    address = Path(os.environ["WHATSAPP_UPLOAD_SOCKET"])
    # Whatever lies there is deleted, so a folder named by mistake must not get that far.
    if not address.name.endswith(".sock"):
        sys.exit("WHATSAPP_UPLOAD_SOCKET must name a file ending in .sock, such as /sock/upload.sock")
    with contextlib.suppress(FileNotFoundError):
        _remove(address)
    uvicorn.run(
        create_app(Path(os.environ["WHATSAPP_UPLOAD_TICKETS"]), Path(os.environ["WHATSAPP_UPLOAD_FILES"])),
        uds=str(address),
        # Named, so that no parser written in C comes in when a package that holds one is installed.
        http="h11",
        loop="asyncio",
        ws="none",
        access_log=False,
        server_header=False,
        headers=[("Cache-Control", "no-store"), ("Referrer-Policy", "no-referrer")],
        # Room for many uploads at once within 256 MB, with up to 128 MB of files kept in memory.
        # Above the 64 places, so that a refusal can still be said: this one only drops.
        limit_concurrency=128,
        timeout_keep_alive=5,
        # Errors and the upload lines only.
        log_level="error",
    )
