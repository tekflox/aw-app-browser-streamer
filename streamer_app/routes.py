"""HTTP surface (mounted at /api/apps/browser-streamer behind IdentityGuard).

Every route is relative; the CLI and the Settings form are the only clients.
Errors carry a fix and never a secret value.
"""
from __future__ import annotations

from typing import Callable

from fastapi import FastAPI, HTTPException

from .settings import SetupError


def build_routes(get_controller: Callable[[], object]) -> FastAPI:
    app = FastAPI(title="browser-streamer")

    def ctrl():
        c = get_controller()
        if c is None:
            raise HTTPException(status_code=503, detail="Browser Streamer is not active yet")
        return c

    @app.get("/status")
    async def status():
        return await ctrl().status()

    @app.post("/start")
    async def start():
        try:
            return await ctrl().start()
        except SetupError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @app.post("/stop")
    async def stop():
        return await ctrl().stop()

    return app
