"""Receives a file for send_file to send: one PUT /upload per one-time token.

This is the one part that anybody on the internet may reach, so it runs as a
process of its own, best with no network and nothing of WhatsApp mounted. It
listens on a unix socket behind a proxy, never opens what it receives, and never
gives a file back.
"""

import asyncio
import contextlib
import hashlib
import os
import shutil
import time
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.routing import Route

import uploads

# Longer than a ticket lives: the folder a used ticket leaves behind is what stops a second use.
KEEP_SECONDS = 60 * 60
RECEIVE_SECONDS = 5 * 60
SWEEP_SECONDS = 60


def _refuse(status: int, reason: str) -> JSONResponse:
    return JSONResponse({"error": reason}, status_code=status, headers={"Connection": "close"})


async def _receive(request: Request, partial: Path) -> tuple[bytes, int, str]:
    """Stream the body into a new file and return its first bytes, size and SHA-256."""
    head, size, digest = b"", 0, hashlib.sha256()
    descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with open(descriptor, "wb") as file:
        async with asyncio.timeout(RECEIVE_SECONDS):
            async for chunk in request.stream():
                size += len(chunk)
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
    token = request.headers.get("x-upload-token", "")
    # One answer for a wrong, used and expired token, so that it says nothing to who is guessing.
    unknown = _refuse(404, "This upload link is not valid, was used, or has expired. Create a new one.")
    name = uploads.read_ticket(tickets, token)
    if name is None:
        return unknown
    folder = files / uploads.ticket_id(token)
    try:
        folder.mkdir(mode=0o700)
    except FileExistsError:
        return unknown

    partial = folder / ".partial"
    limit = uploads.MAX_BYTES >> 20
    try:
        head, size, digest = await _receive(request, partial)
        final = folder / uploads.checked_name(name, head)
        partial.rename(final)
    except uploads.UploadError as exc:
        return _refuse(415, f"{exc} The link is used up; create a new one.")
    except OverflowError:
        return _refuse(413, f"The file is larger than {limit} MB. The link is used up; create a new one.")
    except (TimeoutError, ClientDisconnect):
        return _refuse(408, "The upload did not finish. Create a new link.")
    except OSError:
        return _refuse(507, "There is no room for the file now. Try again in an hour.")
    finally:
        partial.unlink(missing_ok=True)
    return JSONResponse({"media_path": str(final), "bytes": size, "sha256": digest}, status_code=201)


def sweep(files: Path) -> None:
    """Delete every upload that is older than KEEP_SECONDS."""
    oldest = time.time() - KEEP_SECONDS
    for folder in files.iterdir():
        with contextlib.suppress(OSError):
            if folder.lstat().st_mtime < oldest:
                shutil.rmtree(folder)


def create_app(tickets: Path, files: Path) -> Starlette:
    async def keep_sweeping() -> None:
        while True:
            sweep(files)
            await asyncio.sleep(SWEEP_SECONDS)

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette):
        sweeper = asyncio.create_task(keep_sweeping())
        yield
        sweeper.cancel()

    app = Starlette(routes=[Route("/upload", upload, methods=["PUT"])], lifespan=lifespan)
    app.state.tickets, app.state.files = tickets, files
    return app


if __name__ == "__main__":
    uvicorn.run(
        create_app(Path(os.environ["WHATSAPP_UPLOAD_TICKETS"]), Path(os.environ["WHATSAPP_UPLOAD_FILES"])),
        uds=os.environ["WHATSAPP_UPLOAD_SOCKET"],
        # Named, so that no parser written in C comes in when a package that holds one is installed.
        http="h11",
        loop="asyncio",
        ws="none",
        access_log=False,
        server_header=False,
        limit_concurrency=16,
        timeout_keep_alive=5,
        log_level="warning",
    )
