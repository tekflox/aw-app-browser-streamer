"""Entrypoint referenced by aw-app.json's runtime.entrypoint.

Hybrid app: this Tier-1 plugin is the control plane (config, secret lookup,
desired state, reconcile, CLI/routes) and owns exactly ONE container, the data
plane (Xvfb + kiosk Chromium + ffmpeg under a supervisor daemon).

Registration happens on every worker (the reverse proxy needs base_url());
autostart/activation only on the provisioning one; the reconcile tick runs on
the watchdog leader only.
"""
from __future__ import annotations

import json
import logging
import os

from . import routes as routes_mod
from .controller import Controller
from .secrets_client import fetch_stream_key

log = logging.getLogger("aw_apps.browser_streamer")

IMAGE_REPO = "ghcr.io/tekflox/aw-app-browser-streamer"
PORT = 8080
RECONCILE_INTERVAL_S = 15


def _data_dir(app_id: str) -> str:
    home = os.environ.get("AW_WORKSPACE_HOME") or os.path.join(
        os.environ.get("AW_WORKSPACE_CONTAINER_DIR", "/opt/aw-workspace"), ".aw-workspace"
    )
    return os.path.join(home, "data", app_id)


class BrowserStreamerPlugin:
    def __init__(self) -> None:
        self.controller: Controller | None = None

    async def activate(self, ctx) -> None:
        with open(os.path.join(ctx.package_dir, "aw-app.json"), encoding="utf-8") as fh:
            runtime = json.load(fh)["runtime"]
        image = f"{IMAGE_REPO}:v{ctx.version}"
        try:
            ctx.containers.register(
                image,
                PORT,
                run_flags=list(runtime.get("run_flags_needed", [])),
                resources=runtime.get("resources"),
                autostart=False,  # the reconcile tick starts it, only when desired is running
            )
        except Exception as exc:  # noqa: BLE001
            if "already registered" not in str(exc):
                raise
        self.controller = Controller(
            data_dir=_data_dir(ctx.app_id),
            get_config=lambda: ctx.config,
            containers=ctx.containers,
            fetch_key=fetch_stream_key,
        )
        if ctx.provision:
            await self.controller.activate()
        ctx.watchdog.register("reconcile", self.controller.reconcile, RECONCILE_INTERVAL_S)
        ctx.routes.register(routes_mod.build_routes(lambda: self.controller))
        log.info("browser-streamer activated (image %s)", image)

    async def on_config_saved(self, ctx) -> None:
        if self.controller is not None:
            await self.controller.reconcile()

    async def deactivate(self) -> None:
        # The container is stopped + removed by the framework's journal replay.
        log.info("browser-streamer deactivated")
