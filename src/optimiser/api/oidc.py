"""OIDC login for the dashboard, as a confidential client.

Why this exists: the API's own auth is a static bearer token that a human
pastes into the page. That is fine for a scripted caller and poor for a
person — it is long-lived, shared, and typed into a prompt.

Why there is no JWT library here
--------------------------------
This runs the AUTHORIZATION CODE FLOW SERVER-SIDE. The ID token is not
accepted from the browser; it is fetched by this process directly from the
issuer's token endpoint over TLS, authenticated with the client secret.
OIDC Core §3.1.3.7 is explicit that a token obtained that way need not have
its signature re-validated — the TLS channel to a known issuer is what
establishes trust.

That means no JWT library, no crypto library, no new dependency at all:
PKCE is a sha256 and the session cookie is an HMAC, both stdlib. The cost of
that choice is a rule this module must never break: an ID token or session
that did not come from `_exchange_code` is not trusted, ever. Nothing here
parses a token supplied by a caller.

The issuer is contacted over TLS with certificate verification on. If that
verification fails the login fails; there is no bypass.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx
from aiohttp import web

logger = logging.getLogger(__name__)

SESSION_COOKIE = "eo_session"
TX_COOKIE = "eo_oidc_tx"
# The login round-trip: long enough to authenticate, short enough that an
# abandoned attempt does not leave a usable artefact lying in a browser.
TX_TTL_S = 600


class OIDCError(Exception):
    """Login could not be completed. The reason is logged, never returned."""


@dataclass(frozen=True, slots=True)
class OIDCSettings:
    issuer: str
    client_id: str
    client_secret: str
    redirect_uri: str
    required_group: str
    session_secret: str
    session_ttl_s: int
    scopes: str = "openid profile email groups"


# --- signing ---------------------------------------------------------------
# One helper for both the session and the in-flight login, so there is a
# single place where signing can be got wrong.


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(payload: dict[str, Any], secret: str) -> str:
    body = _b64e(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    mac = hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest()
    return f"{body}.{_b64e(mac)}"


def _unsign(value: str, secret: str) -> dict[str, Any] | None:
    """Return the payload, or None. Never raises on malformed input: this
    reads attacker-controlled cookies."""
    try:
        body, sig = value.split(".", 1)
        expected = hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest()
        # compare_digest, not ==, so a wrong signature cannot be discovered
        # one byte at a time by timing the comparison.
        if not hmac.compare_digest(_b64d(sig), expected):
            return None
        payload = json.loads(_b64d(body))
        if not isinstance(payload, dict):
            return None
        if float(payload.get("exp", 0)) <= time.time():
            return None
        return payload
    except Exception:
        return None


def session_identity(request: web.Request, settings: OIDCSettings) -> dict[str, Any] | None:
    """The authenticated user for this request, or None."""
    raw = request.cookies.get(SESSION_COOKIE)
    if not raw:
        return None
    return _unsign(raw, settings.session_secret)


# --- discovery -------------------------------------------------------------

_discovery_cache: dict[str, dict[str, Any]] = {}


async def _discover(issuer: str) -> dict[str, Any]:
    if issuer in _discovery_cache:
        return _discovery_cache[issuer]
    url = issuer.rstrip("/") + "/.well-known/openid-configuration"
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        doc = resp.json()
    for required in ("authorization_endpoint", "token_endpoint", "issuer"):
        if required not in doc:
            raise OIDCError(f"discovery document has no {required}")
    _discovery_cache[issuer] = doc
    return doc


# --- handlers --------------------------------------------------------------


async def login(request: web.Request) -> web.StreamResponse:
    settings: OIDCSettings = request.app[OIDC_SETTINGS_KEY]
    doc = await _discover(settings.issuer)

    verifier = _b64e(secrets.token_bytes(48))
    challenge = _b64e(hashlib.sha256(verifier.encode()).digest())
    state = _b64e(secrets.token_bytes(16))
    # Where to land afterwards. Only a PATH is kept: accepting a full URL here
    # turns the login endpoint into an open redirect.
    rd = request.query.get("rd", "/dashboard")
    if not rd.startswith("/"):
        rd = "/dashboard"

    params = {
        "response_type": "code",
        "client_id": settings.client_id,
        "redirect_uri": settings.redirect_uri,
        "scope": settings.scopes,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    resp = web.HTTPFound(doc["authorization_endpoint"] + "?" + urlencode(params))
    resp.set_cookie(
        TX_COOKIE,
        _sign({"v": verifier, "s": state, "rd": rd, "exp": time.time() + TX_TTL_S},
              settings.session_secret),
        max_age=TX_TTL_S,
        httponly=True,
        secure=True,
        samesite="Lax",
        path="/",
    )
    return resp


async def _exchange_code(doc: dict[str, Any], code: str, verifier: str,
                         settings: OIDCSettings) -> dict[str, Any]:
    """Swap the code for tokens, straight from the issuer over TLS."""
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": settings.redirect_uri,
        "client_id": settings.client_id,
        "code_verifier": verifier,
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            doc["token_endpoint"],
            data=data,
            auth=(settings.client_id, settings.client_secret),
            headers={"Accept": "application/json"},
        )
    if resp.status_code != 200:
        raise OIDCError(f"token endpoint returned {resp.status_code}")
    body = resp.json()
    if "id_token" not in body:
        raise OIDCError("token response carried no id_token")
    return body


def _claims_of(id_token: str) -> dict[str, Any]:
    """Claims from a token THIS PROCESS just fetched from the issuer.

    Deliberately does not verify the signature — see the module docstring.
    Never call this on a token that arrived from a caller.
    """
    try:
        _, payload, _ = id_token.split(".")
        claims = json.loads(_b64d(payload))
    except Exception as exc:  # noqa: BLE001 - malformed token, one message
        raise OIDCError("id_token is not a well-formed JWT") from exc
    if not isinstance(claims, dict):
        raise OIDCError("id_token payload is not an object")
    return claims


def _check_claims(claims: dict[str, Any], settings: OIDCSettings) -> None:
    if claims.get("iss", "").rstrip("/") != settings.issuer.rstrip("/"):
        raise OIDCError("id_token issuer mismatch")
    aud = claims.get("aud")
    auds = aud if isinstance(aud, list) else [aud]
    if settings.client_id not in auds:
        raise OIDCError("id_token audience does not include this client")
    if float(claims.get("exp", 0)) <= time.time():
        raise OIDCError("id_token has expired")

    # FULLY QUALIFIED group name. Kanidm emits groups as SPNs
    # (solar-admin@idm.nthb.it) and this compares exactly, so a bare name
    # never matches: the handshake succeeds and access is refused, which
    # looks like a broken identity provider rather than a naming mismatch.
    groups = claims.get("groups") or []
    if isinstance(groups, str):
        groups = [groups]
    if settings.required_group not in groups:
        raise OIDCError(
            f"user is not in {settings.required_group} (has: {sorted(groups)})"
        )


async def callback(request: web.Request) -> web.StreamResponse:
    settings: OIDCSettings = request.app[OIDC_SETTINGS_KEY]

    tx = _unsign(request.cookies.get(TX_COOKIE, ""), settings.session_secret)
    if tx is None:
        logger.warning("oidc callback with no valid in-flight login")
        return web.HTTPFound("/dashboard")

    try:
        if "error" in request.query:
            raise OIDCError(f"issuer returned error={request.query['error']}")
        state = request.query.get("state", "")
        # compare_digest: state is the CSRF defence for this flow.
        if not hmac.compare_digest(state, str(tx.get("s", ""))):
            raise OIDCError("state mismatch")
        code = request.query.get("code")
        if not code:
            raise OIDCError("no code in callback")

        doc = await _discover(settings.issuer)
        tokens = await _exchange_code(doc, code, str(tx["v"]), settings)
        claims = _claims_of(tokens["id_token"])
        _check_claims(claims, settings)
    except OIDCError as exc:
        # Logged here, not returned: the reason can name group membership.
        logger.warning("oidc login refused: %s", exc)
        return web.Response(
            status=403,
            text='{"error": "login refused"}',
            content_type="application/json",
        )

    who = claims.get("email") or claims.get("preferred_username") or claims.get("sub")
    logger.info("oidc login accepted for %s", who)

    resp = web.HTTPFound(str(tx.get("rd", "/dashboard")))
    resp.set_cookie(
        SESSION_COOKIE,
        _sign({"sub": claims.get("sub"), "who": who,
               "exp": time.time() + settings.session_ttl_s},
              settings.session_secret),
        max_age=settings.session_ttl_s,
        httponly=True,
        secure=True,
        samesite="Lax",
        path="/",
    )
    resp.del_cookie(TX_COOKIE, path="/")
    return resp


async def logout(request: web.Request) -> web.StreamResponse:
    resp = web.HTTPFound("/dashboard")
    resp.del_cookie(SESSION_COOKIE, path="/")
    return resp


async def whoami(request: web.Request) -> web.StreamResponse:
    """Lets the dashboard ask 'am I logged in?' without a 401 round-trip."""
    settings: OIDCSettings = request.app[OIDC_SETTINGS_KEY]
    ident = session_identity(request, settings)
    return web.json_response({
        "authenticated": ident is not None,
        "who": (ident or {}).get("who"),
    })


OIDC_SETTINGS_KEY = web.AppKey("oidc_settings", OIDCSettings)


def load_settings(config: Any) -> OIDCSettings:
    """Build settings, failing loudly on anything missing.

    Fails closed like load_token: a half-configured login that silently
    falls back to bearer-only would be a downgrade nobody notices.
    """
    secret = os.environ.get(config.oidc_client_secret_env, "").strip()
    if not secret:
        raise RuntimeError(
            f"OIDC is enabled but {config.oidc_client_secret_env!r} is unset"
        )
    session_secret = os.environ.get(config.oidc_session_secret_env, "").strip()
    if not session_secret:
        raise RuntimeError(
            f"OIDC is enabled but {config.oidc_session_secret_env!r} is unset"
        )
    for field in ("oidc_issuer", "oidc_client_id", "oidc_redirect_uri",
                  "oidc_required_group"):
        if not getattr(config, field, ""):
            raise RuntimeError(f"OIDC is enabled but [api].{field} is empty")
    return OIDCSettings(
        issuer=config.oidc_issuer,
        client_id=config.oidc_client_id,
        client_secret=secret,
        redirect_uri=config.oidc_redirect_uri,
        required_group=config.oidc_required_group,
        session_secret=session_secret,
        session_ttl_s=config.oidc_session_ttl_s,
    )
