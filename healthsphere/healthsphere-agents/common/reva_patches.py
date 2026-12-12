"""Local overrides of Reva SDK behaviour, applied once at import.

Each one is a workaround for something that should be fixed upstream; keeping
them in one file makes it obvious what we override and easy to delete when the
SDK catches up. Same file, same rule, as securebank/agent/reva_patches.py.

    from common import reva_patches
    reva_patches.apply()
"""

import logging

from common import reva_token_ctx

log = logging.getLogger(__name__)


def _per_request_rtg_token() -> bool:
    """Make the SDK authorize with THIS invocation's runtime token.

    Every PDP call the SDK makes — validate (entry and sub-agent inbound), the
    token exchange inside pdp_token_enrichment and proxy.mcp, the MCP server's
    @reva_ai_authorise — takes its platform credential from one helper,
    ``_apply_rtg_auth_token_header``, which reads ``os.getenv("RTG_AUTH_TOKEN")``.
    There is no per-call parameter, and an X-API-Token passed in by the caller is
    stripped on the proxy paths before it reaches the helper. The helper exists
    in ``proxy.revaclient`` and in ``auth.decorator``, and both modules look it
    up by global name at call time, so replacing the attribute reaches every
    call site. ``adapters.core`` builds its PDP headers inline; it is wrapped
    too, although only set_caller_identity (no PDP call) is used today.

    Browser mode: the invocation's token is AUTHORITATIVE — any X-API-Token
    already present is replaced; with none, the header is left off and the
    gateway's 401 surfaces as CredentialRejected. Our forwarding header is
    dropped from the PDP-bound copy so the token is sent once. Config mode: the
    SDK's own behaviour, unchanged. Decided per call.

    Delete when the SDK takes a per-request platform credential.
    """
    def _override(headers):
        drop = {"x-api-token", reva_token_ctx.HEADER.lower()}
        out = {k: v for k, v in dict(headers).items() if str(k).lower() not in drop}
        tok = reva_token_ctx.current()
        if tok:
            out["X-API-Token"] = tok
        return out

    patched = False
    targets = []
    try:
        from reva_ai.sdk.ai.proxy import revaclient as _rc
        from reva_ai.sdk.ai.auth import decorator as _dec
        targets += [(_rc, "_apply_rtg_auth_token_header"), (_dec, "_apply_rtg_auth_token_header")]
    except Exception:  # noqa: BLE001 — evaluate-only image without the SDK
        return False
    try:
        from reva_ai.sdk.ai.adapters import core as _core
        targets.append((_core, "_build_pdp_eval_headers"))
    except Exception:  # noqa: BLE001
        pass

    for mod, name in targets:
        original = getattr(mod, name, None)
        if original is None or getattr(original, "_hs_per_request", False):
            continue

        def _patched(*args, _original=original, _name=name, **kwargs):
            if not reva_token_ctx.per_request():
                return _original(*args, **kwargs)
            if _name == "_apply_rtg_auth_token_header":
                return _override(args[0] if args else kwargs.get("headers") or {})
            return _override(_original(*args, **kwargs))

        _patched._hs_per_request = True  # type: ignore[attr-defined]
        setattr(mod, name, _patched)
        patched = True
    return patched


def apply() -> None:
    applied = [name for name, ok in (
        ("per-request-rtg-token", _per_request_rtg_token()),
    ) if ok]
    if applied:
        log.info("[reva-patches] applied: %s", ", ".join(applied))
