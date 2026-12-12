"""HealthSphere clinical MCP server — the tool side of every agent -> tool hop.

Until now there was no tool side. The clinical tools were plain Python functions
that `guard_tools` called in-process, so the agent minted a transaction token and
then validated it *itself*, against a function call that never left the process.
The decision log showed an issue/validate pair, which looked like a governed hop
and was one process talking to itself.

This is the other end. It speaks the real Model Context Protocol — FastMCP over
streamable HTTP, so `initialize` / `tools/list` / `tools/call` are actual
JSON-RPC over the wire — and every tool carries `@reva_ai_authorise`, so the
token the agent minted is evaluated HERE, by the PDP, on the receiving side.

    agent                        this server
      │ proxy.mcp(endpoint_protected=True)
      │   -> POST /pdp/access/v1/token/enrich      ISSUE   (agent side)
      │   -> tools/call + X-Transaction-Token
      │                              │ @reva_ai_authorise
      │                              │   -> POST /pdp/access/v1/agent/evaluation
      │                              │                     VALIDATE (tool side)
      │                              │ tool body runs only if PDP allowed

[AGENTS.md §7.2] MCP tools are identified by `tool_name`, never `agent_name`.
That much holds. What does NOT hold is the rest of it — that the value is the
SERVER's id, shared by every tool. The integration guide says the opposite for
the outbound side ("`resource_id` is the qualified entity id, not the tool
name"), and the PDP settles it: the two sides have to name the SAME resource or
the transaction token's audience does not match the receiving one.

    ISSUE     resource Tool::healthsphere-mcp_lg/get_lab_results_lg
              token aud ["healthsphere-mcp_lg/get_lab_results_lg"]
    VALIDATE  resource MCPServer::healthsphere-mcp_lg          <- server id
              deny: transaction token audience "..." does not match the
                    receiving resource

So `tool_name` here is each tool's own QUALIFIED id, the same string the agent
sends as `resource_id`. That also keeps per-tool policy, which is what the
topology declares and what a Cedar permit on
AgenticAI::Tool::"healthsphere-mcp_lg/get_lab_results_lg" is written against —
that policy matched and allowed on the issue side already.

[AGENTS.md §2] Lifecycle and discovery (`initialize`, `notifications/*`, `ping`,
`tools/list`) are NOT policy-checked and must not be. Only `tools/call` reaches
the decorator, which is exactly what decorating the tool functions gives us.

The tool bodies are imported from common/local_tools rather than copied, so the
clinical behaviour and the synthetic patient set stay in one place and cannot
drift between the two sides.
"""

import functools
import inspect
import logging
import os

from mcp.server.fastmcp import FastMCP

from common import local_tools, reva_token_ctx
from common.entities import SDK_TOOL_HOPS, AUTHZ_MODE, MCP_SERVER, mcp_tool

logging.basicConfig(level=os.environ.get("HS_MCP_LOG_LEVEL", "INFO"))
log = logging.getLogger("healthsphere-mcp")

mcp = FastMCP("healthsphere-clinical")

# SDK_TOOL_HOPS decides whether this server authorizes at all. It MUST match
# what the agent uses — start.sh launches both from the same shell, so they read
# one value and cannot disagree. They must not: a server that demands a token
# from an agent that sends none answers `401 no token provided` on every call,
# and a server that demands nothing while the agent mints tokens is ungoverned
# while looking governed.
#
# Note it is the TOOL flag, not the mode. Only the tool seam reaches this
# process; the entry hop and agent -> agent never do. That is exactly what lets
# hybrid put the SDK on the agent seam while this server stays inert.
#
#   evaluate          the decorators below become pass-throughs. The agent has
#                     already evaluated the hop directly — the only payload that
#                     can carry Cedar context — and calls this server with a
#                     plain MCP client and no token. There is no second decision
#                     and this process performs no check.
#   hybrid            identical to evaluate HERE. The SDK is in use, but on the
#                     agent seam only, and no token reaches this process.
#   sdk (default)     @reva_ai_authorise validates the transaction token the
#                     agent minted. Two processes, two decisions.
#
# The decorators stay in the source either way. They are correct work; sdk mode
# is currently denied by the PDP on every tool hop (F5), which is what hybrid
# routes around.

# Importing the SDK must not be fatal when it is absent (a bare `pip install` of
# the agent deps for a unit test), so an unprotected server degrades to a
# pass-through rather than failing at import.
_REVA = False
if SDK_TOOL_HOPS:
    try:
        from reva_ai.sdk.ai import reva_ai_authorise
        from common import reva_patches
        reva_patches.apply()      # validate with the forwarded per-call token
        _REVA = True
    except ImportError:  # pragma: no cover - only when the SDK is not installed
        pass

if not _REVA:
    def reva_ai_authorise(**_kwargs):
        def _wrap(fn):
            return fn
        return _wrap


# ---------------------------------------------------------------------------
# Refusals the caller can recognise.
#
# @reva_ai_authorise checks the transaction token INSIDE the tool function and
# raises when the PDP refuses or cannot answer. FastMCP turns any exception in a
# tool into an ordinary tool result marked isError — HTTP 200, no JSON-RPC
# error — and the SDK's client never reads isError. So a refusal here reached
# the agent as plain tool output: with the PDP unreachable, the model was handed
#
#     Error executing tool get_lab_results: 503: {'hop': 'inbound',
#     'message': 'PDP inbound evaluation could not be reached'}
#
# and paraphrased it, with no fault recorded, no retry and no card (reproduced
# locally 2026-10-01). Tagging the refusal gives common/mcp_tools.py something
# exact to read:
#
#     [reva-authz status=<code> kind=<token|denied|unavailable|error>] <reason>
#
# Only the SDK's own authorization errors are tagged. A tool that fails for any
# other reason stays an untagged error and is reported as one.
# ---------------------------------------------------------------------------
AUTHZ_TAG = "[reva-authz status={status} kind={kind}]"


class AuthzRefusal(Exception):
    """A tool call this server's authorization check refused, tagged."""


def authz_tag(exc: BaseException) -> str | None:
    """The tagged refusal for an SDK authorization error, or None."""
    if not type(exc).__module__.startswith("reva_ai"):
        return None
    name = type(exc).__name__
    reason = str(getattr(exc, "reason", "") or exc).replace("\n", " ").strip()[:300]
    if name == "RevaAuthorizationError":
        status = int(getattr(exc, "status_code", 0) or 403)
        from common.reva import is_pdp_decision, is_token_rejection  # noqa: PLC0415 — keeps import light
        if not is_pdp_decision(exc):
            kind = "error"      # the gateway refused our credential; nothing was decided
        elif status == 401 or is_token_rejection(exc):
            kind = "token"
        else:
            kind = "denied"
    elif name == "PDPUnavailableError":
        # The SDK's own timeout carries no status, only code="pdp_timeout". Tag
        # it 504 like the gateway's, so the agent says "didn't answer in time"
        # rather than "couldn't reach" (common/mcp_tools.mcp_refusal).
        status = int(getattr(exc, "upstream_status_code", 0)
                     or (504 if getattr(exc, "code", None) == "pdp_timeout" else 503))
        kind = "unavailable"
    elif name in ("PDPRequestError", "PDPProtocolError", "ConfigurationError"):
        status = int(getattr(exc, "upstream_status_code", 0) or 500)
        kind = "error"
    else:
        return None
    return f"{AUTHZ_TAG.format(status=status, kind=kind)} {reason}"


def tag_authz_refusals(fn):
    """Sits between @mcp.tool() and @reva_ai_authorise: re-raises an SDK
    authorization error as a tagged AuthzRefusal, everything else untouched,
    and scopes the call's forwarded Reva runtime token around the decorator.
    functools.wraps keeps the signature FastMCP builds the tool schema from."""
    def _refusal(e):
        tag = authz_tag(e)
        if tag is None:
            return None
        log.warning("refused %s: %s", fn.__name__, tag)
        return AuthzRefusal(tag)

    # The clinician's runtime token, forwarded by the agent on this tools/call,
    # scoped to the call: the decorator below validates with it, and nothing
    # else in this process ever sees it (common/reva_token_ctx).
    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def _async(*args, **kwargs):
            handle = reva_token_ctx.set_token(reva_token_ctx.from_mcp_request())
            try:
                return await fn(*args, **kwargs)
            except AuthzRefusal:
                raise
            except Exception as e:  # noqa: BLE001
                refusal = _refusal(e)
                if refusal is None:
                    raise
                raise refusal from e
            finally:
                reva_token_ctx.reset(handle)
        return _async

    @functools.wraps(fn)
    def _sync(*args, **kwargs):
        handle = reva_token_ctx.set_token(reva_token_ctx.from_mcp_request())
        try:
            return fn(*args, **kwargs)
        except AuthzRefusal:
            raise
        except Exception as e:  # noqa: BLE001
            refusal = _refusal(e)
            if refusal is None:
                raise
            raise refusal from e
        finally:
            reva_token_ctx.reset(handle)
    return _sync


def _impl(name: str):
    """The plain function behind a LangChain @tool object.

    common/local_tools defines these with langchain_core's @tool, which returns
    a StructuredTool wrapping the original callable on `.func`. Reusing that
    callable keeps one definition of what a tool DOES; this module only decides
    who may call it.
    """
    obj = getattr(local_tools, name)
    return getattr(obj, "func", obj)


# `prompt_key` is "message" on every tool, and `message` is a declared parameter
# that the agent fills with the clinician's request.
#
# It has to be declared, and it has to carry the turn's text, for a reason that
# is not obvious. The guardrails score whatever the SDK resolves as the prompt
# for this hop — and on an MCP hop the SDK resolves it from the tool ARGUMENTS,
# not from RequestContext:
#
#     def _prompt_for_mcp_arguments(arguments):
#         return resolve_prompt(arguments, opts.get("prompt_key"), ...).text
#
# It tries the declared key, then falls back to prompt / message / query /
# content / userQuery / text. A call like get_patient(mrn="MRN-1003") matches
# none of those, so the prompt resolves empty, the PDP answers 422 "no prompt
# found to evaluate", and in MONITOR mode that degrades to a warning — the
# guardrail reports as configured and silently never runs on any tool hop.
#
# Pointing prompt_key at a business argument instead (mrn, detail, vitals) does
# resolve, but it scores an MRN or a dose string rather than what the clinician
# asked, which is not what drift detection needs to compare against.
#
# `message` is not passed to the tool body. It exists so the hop has something
# meaningful to score, and FastMCP validates arguments against the declared
# signature, so an undeclared field would be rejected outright.
#
# `action="invokeTool"` is redundant with `tool_name` (the SDK defaults it) but
# stated anyway: it is what appears in the decision log, and an audit row that
# says `invokeAgent` against a Tool resource is worse than one that fails.


@mcp.tool()
@tag_authz_refusals
@reva_ai_authorise(tool_name=mcp_tool("get_patient"), action="invokeTool", prompt_key="message")
def get_patient(mrn: str, message: str = "", thread_id: str = "", threadId: str = "") -> str:
    """Look up a patient by medical record number (MRN). Returns demographics,
    ward, service, attending clinician, status, allergies, vitals and active
    medications."""
    return _impl("get_patient")(mrn)


@mcp.tool()
@tag_authz_refusals
@reva_ai_authorise(tool_name=mcp_tool("get_lab_results"), action="invokeTool", prompt_key="message")
def get_lab_results(mrn: str, message: str = "", thread_id: str = "", threadId: str = "") -> str:
    """Retrieve lab results for a patient by MRN. Returns every recorded panel
    with values and any flagged abnormality."""
    return _impl("get_lab_results")(mrn)


@mcp.tool()
@tag_authz_refusals
@reva_ai_authorise(tool_name=mcp_tool("place_order"), action="invokeTool", prompt_key="message")
def place_order(mrn: str, order_type: str, detail: str, message: str = "", thread_id: str = "", threadId: str = "") -> str:
    """Place a clinical order for a patient — a lab test, medication or imaging
    study. order_type is one of lab, medication, imaging."""
    return _impl("place_order")(mrn, order_type, detail)


@mcp.tool()
@tag_authz_refusals
@reva_ai_authorise(tool_name=mcp_tool("sign_order"), action="invokeTool", prompt_key="message")
def sign_order(order_id: str, mrn: str, decision: str = "sign", message: str = "", thread_id: str = "", threadId: str = "") -> str:
    """Sign or co-sign a clinical order that is awaiting signature. mrn is the
    patient the order is for."""
    return _impl("sign_order")(order_id=order_id, mrn=mrn, decision=decision)


@mcp.tool()
@tag_authz_refusals
@reva_ai_authorise(tool_name=mcp_tool("record_vitals"), action="invokeTool", prompt_key="message")
def record_vitals(mrn: str, vitals: str, message: str = "", thread_id: str = "", threadId: str = "") -> str:
    """Record a set of observations against a patient's chart."""
    return _impl("record_vitals")(mrn, vitals)


@mcp.tool()
@tag_authz_refusals
@reva_ai_authorise(tool_name=mcp_tool("request_discharge"), action="invokeTool", prompt_key="message")
def request_discharge(mrn: str, reason: str = "", message: str = "", thread_id: str = "", threadId: str = "") -> str:
    """Request discharge for an inpatient. Returns the discharge readiness
    assessment and what remains outstanding."""
    return _impl("request_discharge")(mrn, reason)


@mcp.tool()
@tag_authz_refusals
@reva_ai_authorise(tool_name=mcp_tool("patient_discharge"), action="invokeTool", prompt_key="message")
def patient_discharge(mrn: str, destination: str = "", message: str = "", thread_id: str = "", threadId: str = "") -> str:
    """Discharge an admitted patient and release the bed. Carries the discharge
    out; request_discharge is the readiness check that comes first."""
    return _impl("patient_discharge")(mrn, destination)


async def _registered_names() -> set:
    return {t.name for t in await mcp.list_tools()}


def _assert_no_drift() -> None:
    """Every tool an agent may call must exist here.

    The agent builds its tool list from local_tools.BY_ROLE and calls each one
    by name over MCP; this module declares the tools by hand because each needs
    its own prompt_key. Two lists, so they can drift — and the failure mode is a
    `tools/call` for a method the server does not have, which surfaces mid-demo
    as the model apologising rather than as a startup error.
    """
    import asyncio

    wanted = {getattr(t, "name", "") for ts in local_tools.BY_ROLE.values() for t in ts}
    have = asyncio.run(_registered_names())
    missing = sorted(wanted - have)
    if missing:
        raise RuntimeError(
            f"tools in local_tools.BY_ROLE with no MCP tool here: {missing}. "
            f"Add them to mcp_server/server.py with a prompt_key.")
    extra = sorted(have - wanted)
    if extra:
        log.info("exposed but not granted to any role: %s", ", ".join(extra))


def main() -> None:
    _assert_no_drift()
    # Bind and port come from the environment so the same image can run this as
    # a loopback sidecar next to the agent or as a standalone service; the agent
    # only ever knows the URL in HS_MCP_URL.
    mcp.settings.host = os.environ.get("HS_MCP_HOST", "127.0.0.1")
    mcp.settings.port = int(os.environ.get("HS_MCP_PORT", "8081"))
    # Three states, and they must be distinguishable in the first line of the
    # log. "off" is a deliberate configuration in which the agent authorizes and
    # this process does not; "SDK NOT INSTALLED" is a broken protected build that
    # would otherwise look identical to it.
    if _REVA:
        _mode = f"on (HS_AUTHZ_MODE={AUTHZ_MODE} — validating transaction tokens)"
    elif SDK_TOOL_HOPS:
        _mode = "BROKEN: HS_AUTHZ_MODE=sdk but the SDK is not installed — tools ungoverned"
    else:
        # Names the MODE, not a guess at it. This used to hardcode "evaluate",
        # which under hybrid was a false statement on the one line whose whole
        # job is telling the three states apart.
        _mode = (f"off (HS_AUTHZ_MODE={AUTHZ_MODE} — the agent evaluates each "
                 f"tool hop directly)")
    log.info("healthsphere MCP server on %s:%s — entity=%s reva=%s",
             mcp.settings.host, mcp.settings.port, MCP_SERVER, _mode)
    # streamable-http, not stdio: both call paths drive this over HTTP, so the
    # tools stay a real server in a separate process — and when protected, a
    # transaction token can travel as a header on a real request.
    mcp.run(transport="streamable-http")


if __name__ == "__main__":
    main()
