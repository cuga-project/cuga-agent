"""Child process: start the real FastAPI server (full lifespan) with uvicorn, emit a probe, stop.

Exits with code 3 when the server does not start.
"""

from __future__ import annotations

import asyncio
import socket
import sys

import uvicorn
from _probe import emit_probe, print_report


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def main() -> int:
    from cuga.backend.server.main import app

    config = uvicorn.Config(app, host="127.0.0.1", port=_free_port(), log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(1200):
        if server.started or task.done():
            break
        await asyncio.sleep(0.1)
    if not server.started:
        server.should_exit = True
        await asyncio.wait([task], timeout=30)
        print("E2E_SERVER_NOT_STARTED", flush=True)
        return 3
    print("E2E_SERVER_STARTED", flush=True)
    print_report()
    emit_probe()
    server.should_exit = True
    await task
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
