"""Read-only HTTP API server (aiohttp).

Wiring:
- `APIServer` owns the aiohttp Application and its TCPSite.
- `start()` and `stop()` are awaited by `Service.start()` / `Service.stop()`.
- Handlers reach live state via `request.app["service_probe"]`, a
  minimal Protocol the Service satisfies. This keeps the API package
  from taking a hard dependency on Service internals.
"""

from __future__ import annotations

import logging

from aiohttp import web

from ..config import APIConfig
from .auth import load_token, make_auth_middleware
from .handlers.daily_spend import daily_spend
from .handlers.dashboard import (
    dashboard_config,
    dashboard_index,
    dashboard_static,
    price_forecast,
    pv_forecast,
)
from .handlers.discovery import root, table_schema
from .handlers.health import healthz, readyz
from .handlers.logs import logs as logs_handler
from .handlers.metrics import metrics as metrics_handler
from .handlers.modes import register_modes_routes
from .handlers.ops import (
    ops_api_health,
    ops_modbus,
    ops_solve,
    ops_state,
)
from .handlers.plan import plan_current
from .handlers.snapshots import snapshots
from .handlers.stream import dashboard_stream
from .handlers.tables import table_rows
from .probe import API_CONFIG_KEY, SERVICE_PROBE_KEY, ServiceProbe
from . import oidc

logger = logging.getLogger(__name__)

# Endpoints that skip bearer-token auth. Liveness probes and the
# self-describing index are open so operators and agents can bootstrap
# without a token. The dashboard HTML / CSS / JS are also public — the
# files themselves carry no data; the in-page JS prompts the user for
# the bearer token and uses it for the data fetches.
_PUBLIC_PATHS = (
    "/",
    # The login endpoints themselves cannot sit behind the auth check, or
    # there is no way to become authenticated. /auth/callback is safe to
    # expose: it refuses anything without a valid signed in-flight cookie
    # and a matching state.
    "/auth/login",
    "/auth/callback",
    "/auth/logout",
    "/auth/whoami",
    "/healthz",
    "/readyz",
    "/favicon.ico",
    "/dashboard",
    "/dashboard/static/dashboard.css",
    "/dashboard/static/dashboard.js",
    "/dashboard/static/ops.js",
    "/dashboard/static/auth.js",
    "/dashboard/static/uplot.esm.js",
    "/dashboard/static/uplot.min.css",
    "/dashboard/static/time-utils.js",
    "/dashboard/static/classify.js",
    "/dashboard/static/price-merge.js",
    "/dashboard/static/derive.js",
    "/dashboard/static/timeline.js",
    "/dashboard/static/bands.js",
    "/dashboard/static/chart-core.js",
    "/dashboard/static/shapes.js",
    "/dashboard/static/ribbon.js",
    "/dashboard/static/panels.js",
    "/dashboard/static/cursor.js",
    "/dashboard/static/spend-chart.js",
    "/dashboard/static/ops-charts.js",
    "/dashboard/static/spike-detect.js",
    "/dashboard/static/spike-labels.js",
)


async def _favicon(_request: web.Request) -> web.Response:
    # Browsers auto-request /favicon.ico on every dashboard load. Return
    # a quiet 204 so the request doesn't fall through to the /{table}
    # matcher and pollute the events log with auth denials.
    return web.Response(status=204)


class APIServer:
    def __init__(self, config: APIConfig, probe: ServiceProbe) -> None:
        self._config = config
        self._probe = probe
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

    async def start(self) -> None:
        if not self._config.enabled:
            logger.info("API server disabled in config")
            return

        # Fail closed if token is missing — surfaces a misconfiguration
        # at startup rather than quietly shipping an open API.
        token = load_token(self._config.bearer_token_env)

        # Fails closed the same way the bearer does: if login is switched on
        # but misconfigured, that is a startup error, not a silent fallback
        # to bearer-only.
        oidc_settings = None
        if getattr(self._config, "oidc_enabled", False):
            oidc_settings = oidc.load_settings(self._config)
            logger.info(
                "OIDC login enabled: issuer=%s group=%s",
                oidc_settings.issuer, oidc_settings.required_group,
            )

        app = web.Application(
            middlewares=[make_auth_middleware(token, _PUBLIC_PATHS, oidc_settings)]
        )
        if oidc_settings is not None:
            app[oidc.OIDC_SETTINGS_KEY] = oidc_settings
        app[SERVICE_PROBE_KEY] = self._probe
        app[API_CONFIG_KEY] = self._config

        if oidc_settings is not None:
            app.router.add_get("/auth/login", oidc.login)
            app.router.add_get("/auth/callback", oidc.callback)
            app.router.add_get("/auth/logout", oidc.logout)
            app.router.add_get("/auth/whoami", oidc.whoami)

        app.router.add_get("/", root)
        app.router.add_get("/healthz", healthz)
        app.router.add_get("/readyz", readyz)
        app.router.add_get("/favicon.ico", _favicon)
        app.router.add_get("/metrics", metrics_handler)
        app.router.add_get("/logs", logs_handler)
        # /plan/current, /snapshots, /daily_spend are concrete paths,
        # registered before the /{table} catch-all so they don't get
        # routed there.
        app.router.add_get("/plan/current", plan_current)
        app.router.add_get("/snapshots", snapshots)
        app.router.add_get("/daily_spend", daily_spend)
        # Ops dashboard endpoints (concrete paths — registered before
        # the /{table} catch-all). All cache 30 s in-memory and read
        # NDJSON event-log + tick-snapshot globs.
        app.router.add_get("/ops/solve", ops_solve)
        app.router.add_get("/ops/api_health", ops_api_health)
        app.router.add_get("/ops/modbus", ops_modbus)
        app.router.add_get("/ops/state", ops_state)
        # Dashboard: HTML page + whitelisted static assets (public) +
        # config bundle (authed). All registered before the /{table}
        # catch-all so the path matcher routes them correctly.
        app.router.add_get("/dashboard", dashboard_index)
        app.router.add_get("/dashboard/static/{filename}", dashboard_static)
        app.router.add_get("/dashboard/config", dashboard_config)
        # Server-side reduced forecast views: latest forecast per interval,
        # so the dashboard fetches ~hundreds of rows instead of the raw
        # ~14.5k-row/24h re-fetch log. Concrete paths — before /{table}.
        app.router.add_get("/dashboard/price_forecast", price_forecast)
        app.router.add_get("/dashboard/pv_forecast", pv_forecast)
        # Live snapshot push (replaces the per-15s /plan/current poll).
        # Authed via the same bearer-header path as every other endpoint;
        # the frontend uses fetch + ReadableStream (not EventSource) so
        # it can attach the Authorization header.
        app.router.add_get("/dashboard/stream", dashboard_stream)
        # User-strategy mode endpoints (concrete paths — must register
        # before the /{table} catch-all).
        register_modes_routes(app)
        app.router.add_get("/{table}/schema", table_schema)
        app.router.add_get("/{table}", table_rows)

        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, host=self._config.host, port=self._config.port)
        await self._site.start()
        logger.info("API server listening on %s:%d", self._config.host, self._config.port)

    async def stop(self) -> None:
        if self._site is not None:
            await self._site.stop()
            self._site = None
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
