"""The Reva runtime token for THIS invocation, when each clinician brings their own.

    REVA_TOKEN_SOURCE=browser   (default) the signed-in user pastes their policy
                                store's runtime token ("OAuth Token" in the
                                store's Settings) at sign-in. The app holds it in
                                their session and sends it in the invocation
                                payload as `reva_token`; the supervisor forwards
                                it to the sub-agent it delegates to (a2a.py) and
                                to its own MCP sidecar (X-Reva-Runtime-Token).
    REVA_TOKEN_SOURCE=config    the old way: one RTG_AUTH_TOKEN on the runtime,
                                from env/*.env via deploy.sh.

Why a ContextVar and not os.environ. The SDK reads RTG_AUTH_TOKEN from the
environment on every PDP call, and the environment is process-wide; a runtime
serves overlapping invocations. A ContextVar is per invocation, and asyncio tasks
and LangChain's tool threads COPY the context, so the value set at the top of
invoke() is the one every hop of that invocation sees.

NO fallback, unlike request_state's _fallback: a hop that finds no token here
sends none and fails as a credentials fault. It never borrows the last
invocation's token, which may be another clinician's. If the context is ever
lost on a thread, that says so once in the log.

common/reva_patches routes the SDK through current(); common/reva uses it for
the direct evaluation.
"""

import contextvars
import logging
import os
from typing import Dict, Optional
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

# Hyphens only: nginx drops header names containing underscores by default.
HEADER = "X-Reva-Runtime-Token"

# A compact JWE (5 segments) or JWS (3). Long, but bounded; anything bigger is not
# a token and would blow the SDK's 6 KB PDP header budget.
MAX_LEN = 8192

# No default on purpose: "unset on this thread" and "this invocation has none"
# are different findings, and only the first is a propagation bug.
_token: contextvars.ContextVar[str] = contextvars.ContextVar("reva_runtime_token")
_warned = False


def source() -> str:
    """'browser' or 'config'. Read per call so a test can switch it."""
    v = (os.getenv("REVA_TOKEN_SOURCE") or "browser").strip().lower()
    return "config" if v == "config" else "browser"


def per_request() -> bool:
    return source() == "browser"


def clean(raw: Optional[str]) -> str:
    """The bare token, or "" if this is not something we will send."""
    tok = str(raw or "").strip()
    if tok.lower().startswith("bearer "):
        tok = tok[7:].strip()
    if not tok or len(tok) > MAX_LEN or any(c in tok for c in "\r\n\0"):
        return ""
    return tok


def set_token(raw: Optional[str]) -> contextvars.Token:
    return _token.set(clean(raw))


def reset(handle: contextvars.Token) -> None:
    _token.reset(handle)


def _request_token() -> str:
    global _warned
    try:
        return _token.get()
    except LookupError:
        if not _warned:
            _warned = True
            log.warning("reva runtime token not visible on this thread — the hop "
                        "will be sent without one and fail closed (context did "
                        "not propagate here)")
        return ""


def current() -> str:
    """The token this invocation authorizes with, or "" when it has none."""
    if per_request():
        return _request_token()
    return clean(os.getenv("RTG_AUTH_TOKEN"))


def configured() -> bool:
    """Is there a token SOURCE? Not whether this invocation carries a token.

    In browser mode the answer is yes: an invocation without one must fail as a
    credentials fault, never be waved through as "authorization not configured".
    """
    return per_request() or bool(clean(os.getenv("RTG_AUTH_TOKEN")))


def describe() -> str:
    if per_request():
        return "token=per-user (payload reva_token)"
    tok = current()
    return f"token=config ***{tok[-4:]}" if tok else "token=config NOT SET"


def _safe_target(url: str) -> bool:
    """Only over loopback or TLS. Never plaintext across a network."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" or host in ("localhost", "127.0.0.1", "::1")


def forward_headers(url: str) -> Dict[str, str]:
    """{HEADER: token} for a hop to our own MCP sidecar, else {}."""
    tok = _request_token() if per_request() else ""
    return {HEADER: tok} if tok and _safe_target(url) else {}


def from_mcp_request() -> str:
    """The token on the MCP request now being handled (server side), or "".

    Read from the same per-message request the SDK's own decorator reads the
    transaction token from — mcp's low-level request_ctx — rather than from an
    ASGI middleware: a streamable-HTTP session runs its handlers on a task
    created by the session's FIRST request, so a ContextVar set per HTTP request
    would not be the one a later tools/call sees.
    """
    try:
        from mcp.server.lowlevel.server import request_ctx
        req = getattr(request_ctx.get(), "request", None)
        headers = getattr(req, "headers", None)
        return clean(headers.get(HEADER) if headers is not None else "")
    except Exception:  # noqa: BLE001 — outside a request, or stdio
        return ""
