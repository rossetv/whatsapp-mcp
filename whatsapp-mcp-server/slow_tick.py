"""A uvicorn server that idles cheaply.

uvicorn wakes ten times a second, only to renew the Date header once a second and to see whether
it was told to stop. Once a second does both, and a stop waits for a second at most.
"""

import asyncio

import uvicorn


class SlowTickServer(uvicorn.Server):
    async def main_loop(self) -> None:
        # on_tick renews the headers when its counter is a multiple of ten, so every time here.
        while not await self.on_tick(0):
            await asyncio.sleep(1)
