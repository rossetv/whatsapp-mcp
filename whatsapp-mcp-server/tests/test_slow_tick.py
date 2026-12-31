"""Pins what SlowTickServer relies on in uvicorn: main_loop, on_tick, the Date header and stopping."""

import asyncio
import signal
import time
from email.utils import parsedate_to_datetime

import httpx
import uvicorn

import upload_server
from slow_tick import SlowTickServer


async def _app(scope, receive, send):
    await send({"type": "http.response.start", "status": 204, "headers": []})
    await send({"type": "http.response.body", "body": b""})


async def test_ticks_once_a_second_keeps_the_date_right_and_stops_soon():
    ticks = []

    class Counted(SlowTickServer):
        async def on_tick(self, counter):
            ticks.append(counter)
            return await super().on_tick(counter)

    server = Counted(uvicorn.Config(_app, port=0, lifespan="off", log_level="error"))
    serving = asyncio.create_task(server._serve())  # not serve(): pytest keeps its signal handlers
    try:
        while not server.started:
            await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        await asyncio.sleep(2.5)
        # uvicorn's own loop would have ticked 25 times.
        assert 2 <= len(ticks) <= 4
        async with httpx.AsyncClient() as client:
            date = (await client.get(f"http://127.0.0.1:{port}/")).headers["date"]
        assert abs(time.time() - parsedate_to_datetime(date).timestamp()) < 2.5
        started = time.monotonic()
        server.handle_exit(signal.SIGTERM, None)
        await asyncio.wait_for(serving, 3)
        assert time.monotonic() - started < 1.5
    finally:
        serving.cancel()


def test_the_upload_server_ticks_slowly(tmp_path):
    app = upload_server.create_app(tmp_path, tmp_path, False)
    assert isinstance(upload_server._server(app, tmp_path / "upload.sock"), SlowTickServer)
