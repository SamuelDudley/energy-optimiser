"""Request authentication: an OIDC session, or the bearer token.

The expected token is read from an environment variable named in
APIConfig.bearer_token_env. If the env var is unset or empty at server
start, the server refuses to start — failing closed is safer than
quietly shipping an open API.
"""

from __future__ import annotations

import hmac
import logging
import os
from collections.abc import Awaitable, Callable, Iterable

from aiohttp import web

logger = logging.getLogger(__name__)

_HEADER = "Authorization"
_SCHEME = "Bearer "

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


def load_token(env_var: str) -> str:
    token = os.environ.get(env_var, "").strip()
    if not token:
        raise RuntimeError(
            f"API bearer token env var {env_var!r} is unset or empty — "
            "refusing to start the HTTP server open"
        )
    return token


def make_auth_middleware(
    token: str, public_paths: Iterable[str], oidc_settings: object | None = None
) -> web.middleware:
    """Require an authenticated caller on every path outside `public_paths`.

    Two ways to be authenticated, in this order:

      1. An OIDC session cookie, for people. Checked first because it is the
         common case once login is configured and costs only an HMAC.
      2. `Authorization: Bearer <token>`, for scripts and scrapes.

    The bearer is kept deliberately. It is how a machine caller authenticates
    without a browser, and the server refuses to start without one either
    way — so removing it would only mean a worse failure, not a smaller
    attack surface.
    """
    public = frozenset(public_paths)

    @web.middleware
    async def middleware(request: web.Request, handler: Handler) -> web.StreamResponse:
        if request.path in public:
            return await handler(request)

        # A person, via Kanidm.
        if oidc_settings is not None:
            from .oidc import session_identity

            identity = session_identity(request, oidc_settings)
            if identity is not None:
                return await handler(request)

        # A script, via the bearer.
        supplied = request.headers.get(_HEADER, "")
        if not supplied.startswith(_SCHEME):
            return _deny(request, "no session and no bearer")
        # hmac.compare_digest is constant-time
        if not hmac.compare_digest(supplied[len(_SCHEME) :], token):
            return _deny(request, "bad bearer")
        return await handler(request)

    return middleware


def _deny(request: web.Request, reason: str) -> web.Response:
    logger.warning(
        "api_auth_denied path=%s remote=%s reason=%s",
        request.path,
        request.remote,
        reason,
    )
    return web.Response(
        status=401,
        text='{"error": "unauthorized"}',
        content_type="application/json",
        headers={"WWW-Authenticate": 'Bearer realm="energy-optimiser"'},
    )
