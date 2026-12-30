"""Agent side of every agent -> tool hop: real MCP calls through the Reva proxy.

What this replaces
------------------
The clinical tools used to be plain Python functions that `reva.guard_tools`
wrapped and called in-process. That produced a decision-log pair that LOOKED
like a governed hop — an issue from `authorize_tool_sdk`, then a validate — but
both came from this process, and the thing being authorized was a local function
call. Nothing crossed a boundary and no tool side ever honoured the token.

Now each tool is a genuine MCP `tools/call` against mcp_server/server.py, made
through `revaclient.proxy.mcp`, and the receiving end validates the token with
its own `@reva_ai_authorise`. Two processes, two decisions:

    ISSUE     here, by the SDK, POST /pdp/access/v1/token/enrich
    VALIDATE  there, by the server's decorator, POST .../agent/evaluation

Three things the guides are blunt about, all load-bearing here
--------------------------------------------------------------
[AGENTS.md §8.2] `endpoint_protected` defaults to **False**, and at False
`proxy.mcp` invokes the tool directly with NO PDP check. "This is the single
most common way to accidentally bypass policy on MCP calls." It is passed
explicitly on every call below.

[integration guide §3] `tool` is the JSON-RPC method name; `resource_id` is the
qualified entity id. They are different strings and only one matches the
topology. `tool="get_patient"`, `resource_id="healthsphere-mcp_lg/get_patient"`.

[integration guide §5] A PDP fault must not read as a policy deny. The two
outcomes get different sentences, because one sends you to Cedar and the other
sends you to your config.

Why the tools are async
-----------------------
`create_react_agent` awaits coroutine tools on the event loop instead of
dispatching them to a threadpool. That keeps the request scope (and the SDK's
own RequestContext) on the same task rather than relying on context being copied
into an executor thread — the problem `reva.ensure_prompt_context` exists to
work around. ensure_prompt_context is still called, cheaply and idempotently,
because it costs nothing and this has not yet been observed against a live PDP.
"""

import base64
import json
import logging
import os
import re

from common import activity, entities, local_tools, reva, reva_token_ctx

logger = logging.getLogger(__name__)

# Where the MCP server is. Loopback by default: server.py runs as a sidecar in
# the same image, so nothing new has to be deployed or exposed. Point this at a
# standalone host and nothing else changes.
#
# [integration guide §3] If this is loopback or a private host the SDK STRIPS
# THE SCHEME before sending it as endpoint_url — `http://127.0.0.1:8081/mcp`
# arrives at the PDP as `127.0.0.1:8081/mcp`. That stripped form is what the
# topology's pathUrl must contain, or entity lookup fails with "no Agent with
# pathUrl=..." and the PDP reports it as a deny.
MCP_URL = os.environ.get("HS_MCP_URL", "http://127.0.0.1:8081/mcp")

# [ADAPTATION, opt-in] HS_GATEWAY_URL -- when set, the UNPROTECTED tool
# transport (`_call_mcp_tool`, used whenever SDK_TOOL_HOPS is False: evaluate
# and hybrid modes) routes through the healthsphere/interceptor Lambda's
# Gateway MCP target instead of the loopback sidecar at MCP_URL. UNSET by
# default, and the only thing that changes when it is unset is that this
# sentence exists — see `_call_mcp_tool()` below and
# the interceptor repository's notes on the gateway wire format
# for the reference-interceptor precedent (`interceptor/agents_lambda.py:call_gateway`)
# this follows. This is currently undeployable: the AWS-side gateway and its
# healthsphere-tools MCP target do not exist yet.
#
# One var drives both routes this project adds a gateway for (see
# common/a2a.py's identical HS_GATEWAY_URL): the agent -> agent route needs
# `{origin}/<target>/invocations`, this one needs `{origin}/mcp` — so a stray
# `/mcp` suffix is stripped here the same way common/a2a.py strips it, rather
# than demanding two differently-shaped env vars for one gateway.
HS_GATEWAY_URL = os.environ.get("HS_GATEWAY_URL", "").rstrip("/")
if HS_GATEWAY_URL.endswith("/mcp"):
    HS_GATEWAY_URL = HS_GATEWAY_URL[: -len("/mcp")]
HS_GATEWAY_MCP_URL = f"{HS_GATEWAY_URL}/mcp" if HS_GATEWAY_URL else ""

# Matches healthsphere/interceptor/handler.py's own HS_TOOLS_TARGET default
# exactly — the aggregated MCP endpoint names a target's tools
# `<target>___<tool>` (handler.py's `target_and_tool()`), and this is the
# `<target>` half.
HS_TOOLS_TARGET = os.environ.get("HS_TOOLS_TARGET", "healthsphere-tools")

# Per-call HTTP timeout. The default is 30s; these tools are local lookups, so a
# long hang means the sidecar is wedged and failing fast is more useful.
MCP_TIMEOUT = float(os.environ.get("HS_MCP_TIMEOUT", "30"))

# Which of the two governed paths a TOOL hop takes. This is the tool seam only:
# the entry hop and agent -> agent follow entities.SDK_AGENT_HOPS, and in hybrid
# the two disagree on purpose.
#
#   False   (evaluate, hybrid) direct evaluation decides, then we call the tool
#           with a plain MCP client. ONE decision row per hop, and it is the only
#           payload that can carry Cedar context — the mrn attribute, the HITL
#           verdict, and the conversation and hop chain intent drift is scored
#           against.
#   True    (sdk) proxy.mcp mints a transaction token (Issue) which the server's
#           @reva_ai_authorise validates (Validate). Cedar context rides as
#           cedar_context bound into the token.
#
# Both paths are live code. sdk is currently denied by the PDP on every tool hop
# (F5 — proxy.mcp emits resource.type="MCP", absent from schema v13), which is
# why hybrid exists: keep the SDK on the agent seam, take the tool seam back.
#
# THIS VARIABLE GOVERNS BOTH PROCESSES. start.sh launches the MCP server and the
# agent from the same shell, so they cannot disagree. They must not: an agent
# that sends no token to a server that demands one fails with `401 no token
# provided`, and a server that demands nothing while the agent mints tokens is
# ungoverned while looking governed. mcp_server/server.py reads the same flag.
SDK_TOOL_HOPS = entities.SDK_TOOL_HOPS


def _gateway_mcp_headers(role: str, st: dict, tid: str) -> dict:
    """Headers the interceptor's MCP route needs that a bare `tools/call` has
    no room for.

    An MCP `tools/call` has only `name` and `arguments` — no field for "who is
    calling" or "what has this trace said so far". healthsphere/interceptor's
    `handler.py` reads this exact context back out of an `X-HS-Reva` header
    (base64 JSON, same shape and same reasoning as the reference interceptor's X-GA-Reva —
    see handler.py's `reva_meta()`), because the HTTP routes (entry hop, agent
    -> agent) don't need this: their own body already carries it (handler.py
    module docstring point 2). The MCP route is the one place HealthSphere has
    the same gap GA has everywhere.

    `X-HS-Caller` is sent for parity with GA's `X-GA-Caller` convention and as
    the escape hatch handler.py's own module docstring names (point 1):
    `TOOL_ROLE`'s static tool->role map already resolves the caller correctly
    for every tool today (a strict partition, no tool shared by two roles), so
    this header is not load-bearing yet — only the day that partition stops
    holding.
    """
    block = {
        "principal": st.get("principal", "unknown"),
        "role": role,
        "sessionId": st.get("session_id", "unknown"),
        "threadId": tid or st.get("session_id", "unknown"),
        "turn": st.get("turn", 1),
        "startedAt": st.get("session_started_at", ""),
        "sessionMessages": st.get("session_messages") or [],
        "conversation": st.get("messages") or [],
        "hops": st.get("hops") or [],
        "hitl": st.get("hitl"),
        "prompt": st.get("trace_prompt") or st.get("prompt", ""),
    }
    headers = {"X-HS-Reva": base64.b64encode(
        json.dumps(block, default=str).encode()).decode()}
    if role:
        headers["X-HS-Caller"] = role
    # Same per-turn PDP token as common/a2a.py's _via_gateway() forwards on
    # the agent hop: without it every TOOL hop is decided with the
    # interceptor's static credential/store. Omitted in config mode.
    if reva_token_ctx.per_request() and reva_token_ctx.current():
        headers[reva_token_ctx.HEADER] = reva_token_ctx.current()
    # Access token, not ID token -- see common/a2a.py's _via_gateway() for why
    # (confirmed directly against the live gateway, 2026-11-20).
    bearer = st.get("access_token") or st.get("user_token") or ""
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    # The transaction token the interceptor minted on the hop that invoked this
    # runtime (main.py, _gateway_txn_token_from_headers). With it Reva sees the
    # calling AGENT as the subject; without it every tool call is the user's.
    # Same header name as common/a2a.py's _via_gateway().
    txn = st.get("gateway_txn_token") or ""
    if txn:
        headers["X-Transaction-Token"] = txn
    return headers


def _leaf_exceptions(exc: Exception):
    """Every exception at the bottom of exc's ExceptionGroup tree, or just
    exc itself when it isn't one.

    Confirmed live (2026-11-20): `mcp.client.streamable_http` runs its read
    and write loops in an `asyncio.TaskGroup`, so a 403 from the gateway
    arrives here as `ExceptionGroup("unhandled errors in a TaskGroup (1
    sub-exception)", [<the real httpx error>])` — a string that does not
    contain "403" at the top level even though the real error, one level
    down, does. `_reclassify_gateway_error()` used to check only `str(exc)`
    and missed every gateway denial, which is why a place_order correctly
    refused by Reva's Intent Drift / Prompt Injection guardrails reached the
    clinician as "I am currently unable to place the staged orders ... due
    to a system issue" instead of a policy refusal.
    """
    sub = getattr(exc, "exceptions", None)
    if not sub:
        yield exc
        return
    for e in sub:
        yield from _leaf_exceptions(e)


class GatewayApproval(Exception):
    """An `ask` policy answered: nothing ran, a person has to approve first.

    Carries Reva's approval token, which the replay of this SAME call sends back
    as X-Reva-Approval-Token. The token is a credential: never logged, never
    part of a message.
    """

    def __init__(self, token: str, reason: str = "", expires_at: str = ""):
        super().__init__(reason or "approval required")
        self.token = token
        self.reason = reason
        self.expires_at = expires_at


def _approval_from_leaf(leaf):
    """GatewayApproval when this httpx-shaped error is an ask refusal, else None.

    The interceptor puts the token in the JSON-RPC error body
    (error.data.approval_token) and in the X-Reva-Approval-Token response
    header; either is enough.
    """
    resp = getattr(leaf, "response", None)
    if getattr(resp, "status_code", None) != 403:
        return None
    try:
        data = (json.loads(resp.text).get("error") or {}).get("data") or {}
    except Exception:  # noqa: BLE001 - unread body, or not the interceptor's JSON
        data = {}
    if not isinstance(data, dict):
        data = {}
    headers = getattr(resp, "headers", None) or {}
    token = str(data.get("approval_token") or headers.get("x-reva-approval-token") or "").strip()
    if not token:
        return None
    return GatewayApproval(
        token,
        str(data.get("ask_reason") or headers.get("x-reva-approval-message") or "").strip(),
        str(data.get("expires_at") or "").strip())


def _gateway_http_client(headers=None, timeout=None, auth=None):
    """The MCP client's httpx client, reading a 403's body before it raises.

    The MCP client streams its POST and calls raise_for_status() before reading
    anything, then closes the stream, so an ask refusal's approval token could
    no longer be read afterwards and the agent saw only "403".
    """
    import httpx  # noqa: PLC0415

    async def read_refusal(response):
        if response.status_code == 403:
            await response.aread()

    return httpx.AsyncClient(
        follow_redirects=True, headers=headers, auth=auth,
        timeout=timeout or httpx.Timeout(30.0, read=300.0),
        event_hooks={"response": [read_refusal]})


def _reclassify_gateway_error(exc: Exception):
    """A 403 from the interceptor is a POLICY decision, not a transport
    failure, and must not read as one — the same distinction
    the reference interceptor's agents_lambda.py's `call_gateway()` draws
    explicitly (`if exc.code == 403: raise Denied(...)`). A timeout talking to
    the gateway, or a 5xx from it, is the OTHER thing that must not read as a
    generic "could not be reached": the PDP may have been the slow part, same
    distinction `reva.unavailable_message(timed_out=...)` already draws for
    the SDK path a few dozen lines below this one.

    Checks every leaf of exc's ExceptionGroup tree (see _leaf_exceptions()),
    not just exc itself — an httpx-shaped `.response` or `TimeoutError` first
    on each leaf, then the string form, so a leaf this still does not
    recognise degrades to the caller's normal "could not be reached"
    handling rather than a crash, same trade-off `_explain()` already makes
    for an unrecognised exception type.
    """
    for leaf in _leaf_exceptions(exc):
        ask = _approval_from_leaf(leaf)
        if ask is not None:
            return ask
        status = getattr(getattr(leaf, "response", None), "status_code", None)
        detail = ""
        if status == 403:
            try:
                detail = leaf.response.text  # noqa: B009 — best-effort only
            except Exception:  # noqa: BLE001
                pass
        elif "403" in str(leaf):
            status = 403
            detail = str(leaf)
        if status == 403:
            reason = "authorization denied by policy"
            try:
                body = json.loads(detail or "{}")
                err = body.get("error")
                if isinstance(err, dict) and err.get("message"):
                    reason = str(err["message"])
            except Exception:  # noqa: BLE001
                pass
            return reva.PolicyDenied(reason)

        timed_out = isinstance(leaf, TimeoutError) or "timeout" in str(leaf).lower()
        is_5xx = status is not None and 500 <= status < 600
        if timed_out or is_5xx:
            return reva.PdpUnavailable(
                f"gateway {status or 'timeout'}: {leaf}", retryable=True,
                timed_out=timed_out)
    return None


async def _call_mcp_tool(tool_name: str, arguments: dict, role: str = ""):
    """Invoke a tool over MCP with no PDP involvement — or, when
    HS_GATEWAY_URL is set, over MCP THROUGH the interceptor's Gateway, which
    is where the PDP involvement moves to (see module-level HS_GATEWAY_URL
    comment and the interceptor repository's notes).

    The unprotected path's transport. `proxy.mcp` cannot do this job: at
    endpoint_protected=False it does not make an MCP call at all — it requires a
    LangChain tool object and calls `tool.ainvoke` locally ("pass a string tool
    name only when endpoint_protected=True"). So the choice is its full
    protected lifecycle or our own client; there is no middle setting.

    This is the same wire protocol the protected path uses — streamable HTTP,
    initialize / notifications/initialized / tools/call — so the tools stay real
    MCP tools on a real server in a separate process. The only thing missing is
    the token, which is deliberate: authorization already happened, in a payload
    that could carry the context this one cannot — UNLESS HS_GATEWAY_URL is
    set, in which case the authorization has NOT happened yet (no HS_GATEWAY_URL
    means the sidecar never asks the PDP at all for this path; see
    mcp_server/server.py) and this call is what carries the context the
    interceptor needs to ask it (`_gateway_mcp_headers()`).

    `role` is new: the calling agent's role (supervisor/records/admissions),
    needed ONLY for the gateway's `X-HS-Caller` header. Defaults to "" so the
    signature stays backward compatible with any other caller.
    """
    from mcp import ClientSession                       # noqa: PLC0415
    from mcp.client.streamable_http import streamablehttp_client  # noqa: PLC0415
    from common.request_state import ctx                # noqa: PLC0415

    st = ctx()
    tid = st.get("thread_id") or st.get("session_id") or ""

    url = MCP_URL
    wire_name = tool_name
    headers = {}
    meta = None
    client_kw = {}
    if tid and tid != "unknown":
        headers["X-Reva-Thread-Id"] = tid

    if HS_GATEWAY_URL:
        url = HS_GATEWAY_MCP_URL
        # `<target>___<tool>` — handler.py's `target_and_tool()` split, same
        # convention GA's own gateway targets use.
        wire_name = f"{HS_TOOLS_TARGET}___{tool_name}"
        headers.update(_gateway_mcp_headers(role, st, tid))
        # The approval outcome, for the reject and separation-of-duties forbids.
        # Through the gateway only the arguments and _meta become policy context,
        # so without this a rejected action looks like an ordinary one.
        # On the call the verdict belongs to and no other: the approval token
        # covers that one request.
        verdict = st.get("hitl") if isinstance(st.get("hitl"), dict) else {}
        if not verdict.get("action") or verdict["action"] == tool_name:
            meta = {k: v for k, v in reva._hitl_context(verdict).items()
                    if not k.endswith("hitl_approval_id")} or None
            if verdict.get("status") == "approved" and verdict.get("approval_token"):
                headers["X-Reva-Approval-Token"] = verdict["approval_token"]
        client_kw["httpx_client_factory"] = _gateway_http_client

    headers = headers or None

    # No TypeError retry: mcp >= 1.19 (pyproject) takes headers, and a retry
    # would only hide a real signature change by dropping the header.
    try:
        async with streamablehttp_client(url, headers=headers, **client_kw) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                # No fallback without meta: that would run a rejected action.
                kw = {"meta": meta} if meta else {}
                return await session.call_tool(wire_name, arguments, **kw)
    except Exception as exc:  # noqa: BLE001
        if HS_GATEWAY_URL:
            reclassified = _reclassify_gateway_error(exc)
            if reclassified is not None:
                raise reclassified from exc
        raise


def _spec_for(role: str):
    """(name, description, args_schema) for each tool this role may call.

    Taken from common/local_tools, which is also what mcp_server/server.py
    exposes. One definition of the tool contract, so the schema the model sees
    here cannot drift from the schema the server validates against.
    """
    out = []
    for t in local_tools.BY_ROLE.get(role, []):
        name = getattr(t, "name", "")
        out.append((name,
                    getattr(t, "description", "") or "",
                    getattr(t, "args_schema", None)))
    return out


# The tag mcp_server/server.py puts on a refusal from its own authorization
# check: "[reva-authz status=<code> kind=<kind>] <reason>". Inside FastMCP's own
# "Error executing tool <name>: " prefix, so it is searched for, not anchored.
_AUTHZ_TAG_RE = re.compile(
    r"\[reva-authz status=(\d{3}) kind=(token|denied|unavailable|error)\]\s*(.*)", re.S)

# The tag healthsphere/interceptor/handler.py puts on a GATED tool answered
# with no HITL verdict yet. Unlike _AUTHZ_TAG_RE this is not an isError result
# — nothing was refused, nobody has decided — it is an ordinary tools/call
# result whose text happens to carry the pending block, same encoding choice
# as the in-process gate below uses for its own display_message. Only a
# TAGGED result is a pending approval; an ordinary answer that happens to
# mention approval is not.
_HITL_TAG_RE = re.compile(r"\[reva-hitl status=pending_approval\]\s*(\{.*\})", re.S)


def hitl_pending(result):
    """The interceptor's pending-approval block, translated for set_pending(),
    or None.

    The interceptor emits "action" (handler.py's own name for the tool),
    "status" and "session_id" alongside the fields set_pending() already
    expects. reva.take_pending() / main.py's promotion read pending["tool"]
    by that exact name (main.py ~765/770) — not "action" — so a block passed
    through unmodified would set_pending() the record and then KeyError, or
    silently never match, the moment the turn tries to read pending["tool"].
    Only this one key needs translating; the rest already line up with what
    the agent-side gate below already writes.
    """
    m = _HITL_TAG_RE.search(_text(result))
    if not m:
        return None
    try:
        block = json.loads(m.group(1))
    except ValueError:
        return None
    if not isinstance(block, dict):
        return None
    if "tool" not in block and "action" in block:
        block = {**block, "tool": block["action"]}
    return block


def mcp_refusal(result):
    """The outcome a tagged isError result stands for, or None.

    With HS_AUTHZ_MODE=sdk the MCP server validates the transaction token itself
    (@reva_ai_authorise on every tool). A refusal there arrives as an ordinary
    tool result marked isError — HTTP 200, nothing raised — and was handed to the
    model as tool output. Only a TAGGED result is an authorization outcome; an
    untagged isError is the tool failing, and stays the tool's own text.

        token        -> TokenRejected
        denied       -> PolicyDenied        a real decision, on the receiving side
        unavailable  -> PdpUnavailable, retryable (the tool never ran)
        error        -> PdpUnavailable, not retryable, fault_kind "error"
    """
    if not isinstance(result, dict) or not result.get("isError"):
        return None
    m = _AUTHZ_TAG_RE.search(_text(result))
    if not m:
        return None
    status, kind, reason = int(m.group(1)), m.group(2), m.group(3).strip()
    if kind == "token":
        return reva.TokenRejected(reason or "transaction token rejected by the tool server")
    if kind == "denied":
        return reva.PolicyDenied(reason)
    exc = reva.PdpUnavailable(f"tool server authorization check: {reason} (HTTP {status})",
                              retryable=(kind == "unavailable"),
                              # mcp_server/server.py tags the SDK's own timeout
                              # and the gateway's 504 as 504.
                              timed_out=(status == 504))
    exc.fault_kind = "error" if kind == "error" else "unavailable"
    return exc


def _text(result) -> str:
    """Flatten an MCP tools/call result to the string the model should see.

    MCP returns `content: [{type: "text", text: ...}]`. The SDK may hand back
    that envelope, a pre-extracted string, or a dict — unwrap defensively so a
    shape change degrades to readable text rather than "[object Object]".
    """
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        content = result.get("content")
        if isinstance(content, list):
            parts = [c.get("text", "") for c in content if isinstance(c, dict)]
            if any(parts):
                return "".join(parts)
        for key in ("structuredContent", "text", "output"):
            if isinstance(result.get(key), str):
                return result[key]
    if isinstance(result, list):
        parts = [c.get("text", "") for c in result if isinstance(c, dict)]
        if any(parts):
            return "".join(parts)
    return str(result)


def _warn_requalify_failed() -> None:
    """Say once that the history hop still carries the bare tool name."""
    global _REQUALIFY_WARNED
    if _REQUALIFY_WARNED:
        return
    _REQUALIFY_WARNED = True
    logger.warning(
        "history hop still carries the bare tool name — RequestContext no "
        "longer returns a live dict. PDP evaluations are unaffected (they use "
        "the qualified id); only policies reading context.history.resource.id "
        "are. Needs an SDK fix: record_mcp_hop should take resource_id.")


def _replay_text(result) -> str:
    """A replayed call's answer as plain text: the MCP content, with the tool
    Lambda's {"statusCode", "body"} envelope unwrapped. No model rewrites it, so
    what this returns is what the clinician reads."""
    content = getattr(result, "content", None)
    raw = "".join(getattr(c, "text", "") or "" for c in content) \
        if isinstance(content, list) else ""
    raw = raw or _text(result)
    try:
        envelope = json.loads(raw)
    except ValueError:
        return raw.strip()
    if isinstance(envelope, dict) and "body" in envelope:
        body = envelope["body"]
        try:
            body = json.loads(body)      # the Lambda JSON-encodes plain text too
        except (TypeError, ValueError):
            pass
        raw = body if isinstance(body, str) else json.dumps(body)
    return raw.strip()


def can_replay(role: str, tool_name: str) -> bool:
    """Whether THIS runtime can repeat a decided call by itself. Only through the
    gateway (elsewhere _call_mcp_tool makes no authorization check), and only for
    its own tool (a sub-agent's call has to be made by that sub-agent)."""
    return bool(HS_GATEWAY_URL) and tool_name in {s[0] for s in _spec_for(role)}


async def replay_decided(role: str, tool_name: str, arguments: dict) -> str:
    """Repeat the ONE call a person just decided on, with the same arguments.

    Not a re-run of the conversation: that plans the turn again, places a new
    order and asks to sign that one, which the approval does not cover.

    Approved, the call carries Reva's approval token. Rejected, it carries the
    verdict and no token, so the refusal is Reva's own decision in the log; the
    `ask` that stopped the call the first time still stops it without a token.
    """
    from common.request_state import ctx  # noqa: PLC0415

    approved = (ctx().get("hitl") or {}).get("status") == "approved"
    rid = entities.mcp_tool(tool_name)
    arguments = dict(arguments or {})
    step = activity.start("tool", entities.ID_BY_ROLE[role], rid, activity.args_text(arguments))
    failed = True
    try:
        text = _replay_text(await _call_mcp_tool(tool_name, arguments, role=role))
        reva.mark_answered()
        failed = False
    except GatewayApproval:
        # Reva still asks: the approval ran out, or it was the app's own and an
        # `ask` policy covers the same tool (quickstart/UPGRADING.md: never both).
        text = ("Reva still asks for approval, so nothing was carried out. Please "
                "raise the request again. If this keeps happening, the app and a Reva "
                "policy are both asking: use only one." if approved else
                "This action was not approved, so it was not carried out.")
    except reva.PolicyDenied as d:
        text = reva.deny_message(str(d), action=tool_name, resource=rid)
        failed = False
    except reva.PdpUnavailable as e:
        text = reva.unavailable_message(str(e), action=tool_name, timed_out=reva.timed_out(e))
    except Exception as e:  # noqa: BLE001
        text = _explain(e, tool_name)
    activity.settle(step, text, rid)
    if failed:
        step["outcome"] = "error"
    return text


def mcp_tools_for(role: str):
    """The role's clinical tools, as MCP calls through the Reva proxy."""
    from langchain_core.tools import StructuredTool

    from common.request_state import ctx

    tools = []

    for name, description, args_schema in _spec_for(role):
        resource_id = entities.mcp_tool(name)

        def make(tool_name, rid):
            async def run(**kwargs):
                st = ctx()

                gated = tool_name in entities.REQUIRES_APPROVAL_TOOLS
                verdict = (st.get("hitl") or {}).get("status")

                # Gated, and nobody has been asked yet: stop before anything is
                # issued, so no token is minted for an action a clinician has
                # not agreed to. Mirrors the topology's requiresHumanApproval.
                if gated and not verdict:
                    msg = ("This action needs a second clinician to approve it "
                           "before it can be carried out.")
                    # Through reva.set_pending rather than writing the key here,
                    # so this and a sub-agent's re-raised approval share ONE
                    # writer with one no-clobber guard. Two gated tools in a
                    # turn can only put one action on the wire; the guard makes
                    # the dropped one a log line instead of silence.
                    reva.set_pending({
                        "tool": tool_name,
                        "arguments": dict(kwargs),
                        "display_message": msg,
                        "requester": st.get("principal", "unknown"),
                        "session_id": st.get("session_id", "unknown"),
                        # trace_prompt, not prompt: the approval record shows a
                        # clinician what was asked, and the actor line is
                        # scaffolding for the model, not part of the request.
                        "prompt": st.get("trace_prompt") or st.get("prompt", ""),
                    })
                    return msg

                # Evaluate DIRECTLY first, on the two hops where Cedar needs to
                # read something the SDK path cannot carry. This is an EXTRA
                # decision, not a replacement: the issue/validate pair below
                # still runs, so the hop still appears governed end to end. It
                # only adds a third Direct Evaluation row, and only here.
                #
                # Two things need it, both for the same underlying reason —
                # proxy.mcp's enrich envelope has no way to set Cedar `context`:
                #
                #   the human verdict   without it a clinician's REJECTION is
                #                       invisible to the forbid policy, so the
                #                       replay of a refused action is allowed.
                #   tool arguments      the PDP receives them in the body but
                #                       does not lift them into `context`, so an
                #                       mrn-conditioned policy never fires
                #                       (reva.ARG_CONTEXT_TOOLS).
                #   intent drift        the evaluator reads context.conversation
                #                       and context.hops. On the enrich path the
                #                       baseline lands in nested rtg/a2a.history
                #                       and context.promptIntent arrives empty,
                #                       so /ibac/score compares the hop against
                #                       itself and answers ALIGNED however far
                #                       the agent has wandered. Here we build
                #                       the conversation and the hop chain, so
                #                       there is something real to disagree with
                #                       (reva.DRIFT_CONTEXT_TOOLS).
                #
                # Both sets are scoped, because each one costs a decision row
                # on every call. They decide what goes IN the payload; whether a
                # payload is sent at all is reva._evaluates_direct(), which
                # answers per MODE and says yes for every tool here.
                #
                # Refuse BEFORE the tool runs.
                #
                # HS_AUTHZ_MODE=evaluate AND hybrid. In both it is the ONLY
                # authorization on the hop, so it runs for every tool — scoping
                # it would leave the rest unchecked. In sdk mode it does not run
                # at all: proxy.mcp authorizes the hop and cedar_context carries
                # the mrn and the HITL verdict, so a second evaluation would
                # duplicate the decision rather than add one.
                #
                # That duplication was the OLD hybrid, which ran BOTH legs and
                # put a Direct Evaluation row carrying the real verdict next to
                # an Issue row contradicting it. The current hybrid does not:
                # _evaluates_direct() and the transport branch below read the
                # same flag, so exactly one leg runs. Change one without the
                # other and the contradiction comes straight back.
                if reva._evaluates_direct(rid):
                    # [ADAPTATION] With HS_GATEWAY_URL set, _call_mcp_tool()
                    # below routes this same hop through the interceptor
                    # Lambda, which builds and sends the equivalent payload
                    # itself (healthsphere/interceptor/handler.py). Calling
                    # _evaluate_direct() here too would be this hop decided
                    # twice — the same class of bug the HS_GATEWAY_URL skip
                    # in common/a2a.py's delegation_tools() fixes for the
                    # agent -> agent hop. record_hop() below still runs
                    # unconditionally: the hop happens either way, and the
                    # NEXT hop's context.hops needs it whether this one was
                    # authorized here or by the interceptor.
                    if not HS_GATEWAY_URL:
                        try:
                            # transmission.content is what THIS HOP asks for, not
                            # what the user originally said. It used to pass
                            # st["prompt"] — the user's own words — which made
                            # transmission.content and conversation.messages[0]
                            # the same sentence, so the payload agreed with itself
                            # and drift had nothing to find. Same mistake the SDK
                            # path made with `message`; it was on both paths.
                            reva._evaluate_direct(
                                role, rid, dict(kwargs),
                                st.get("principal", "unknown"),
                                reva.hop_intent(tool_name, kwargs),
                                st.get("session_id", "unknown"),
                                st.get("hitl"),
                                thread_id=st.get("thread_id") or st.get("session_id", "unknown"))
                        except reva.PolicyDenied as d:
                            return reva.deny_message(str(d), action=tool_name, resource=rid)
                        except reva.PdpUnavailable as e:
                            return reva.unavailable_message(str(e), action=tool_name,
                                                            timed_out=reva.timed_out(e))

                    # AFTER it is allowed, so the next hop sees it as prior and
                    # this hop is not in its own evidence. Without it context.hops
                    # shows user -> supervisor -> records and stops, and the
                    # detour into a tool — the thing drift is about — is missing
                    # from the payload that judges the next one.
                    reva.record_hop(entities.ID_BY_ROLE[role], "invokeTool",
                                    "Tool", rid)

                # ── the transport ────────────────────────────────────────
                #
                # Unprotected: authorization already happened above, in a payload
                # that could carry Cedar context. All that is left is to run the
                # tool. Same MCP server, same wire protocol, no token.
                if not SDK_TOOL_HOPS:
                    # Opened BEFORE the await, closed after. The hop above is
                    # already in the chain; if the content only appeared after
                    # the call returned, a sibling tool authorized during the
                    # await saw the hop with no exchange beside it. Failure
                    # included, because a tool that errored is still a detour
                    # the next hop is judged against.
                    hop_prompt = reva.hop_intent(tool_name, kwargs)
                    ex = reva.open_exchange("tool", hop_prompt, name=tool_name)
                    # [ADAPTATION] thread_id/threadId used to ride along as
                    # tool ARGUMENTS here — redundant now that _call_mcp_tool()
                    # sends the same value as a real X-Reva-Thread-Id header
                    # (what the interceptor and the RTG actually read), and it
                    # cluttered the Decision Log's tool-call arguments/Prompt
                    # display with session plumbing that isn't part of what
                    # the tool was asked to do (confirmed against a parallel
                    # fix in another deployment, 23 Nov 2026).
                    call_args = dict(kwargs)
                    try:
                        result = await _call_mcp_tool(tool_name, call_args, role=role)
                    except GatewayApproval as a:
                        # An `ask` policy: nothing ran. Raised through the same
                        # writer as the gate above, with the token its replay needs.
                        msg = ("This action needs a clinician to approve it "
                               "before it can be carried out.")
                        reva.set_pending({
                            "tool": tool_name,
                            "arguments": call_args,
                            "display_message": msg,
                            "requester": st.get("principal", "unknown"),
                            "session_id": st.get("session_id", "unknown"),
                            "prompt": st.get("trace_prompt") or st.get("prompt", ""),
                            "approval_token": a.token,
                            "approval_expires_at": a.expires_at,
                        })
                        reva.close_exchange(ex, msg)
                        return msg
                    # These two mirror the SDK/protected branch's own
                    # PolicyDenied/PdpUnavailable handling further down this
                    # file — only reachable when HS_GATEWAY_URL is set and
                    # `_reclassify_gateway_error()` recognised the failure, so
                    # a gateway-side refusal reads as a refusal rather than as
                    # "the tool could not be reached" (see that function's
                    # docstring for what is and is not verified here).
                    except reva.PolicyDenied as d:
                        msg = reva.deny_message(str(d), action=tool_name, resource=rid)
                        reva.close_exchange(ex, msg)
                        return msg
                    except reva.PdpUnavailable as e:
                        msg = reva.unavailable_message(str(e), action=tool_name,
                                                       timed_out=reva.timed_out(e))
                        reva.close_exchange(ex, msg)
                        return msg
                    except Exception as e:  # noqa: BLE001
                        msg = _explain(e, tool_name)
                        reva.close_exchange(ex, msg)
                        return msg
                    # Gated tool, no verdict yet, answered by the interceptor
                    # rather than the PDP — see hitl_pending()'s docstring.
                    # Only reachable once MCP_URL points at the gateway; the
                    # loopback sidecar never emits this tag, so this is a
                    # no-op today and a prerequisite once that cutover happens.
                    pending = hitl_pending(result)
                    if pending is not None:
                        reva.set_pending(pending)
                        msg = pending.get("display_message") or (
                            "This action needs a second clinician to approve "
                            "it before it can be carried out.")
                        reva.close_exchange(ex, msg)
                        return msg
                    text = _text(result)
                    reva.close_exchange(ex, text)
                    reva.mark_answered()
                    return text

                # ── protected: the SDK path ──────────────────────────────────
                from reva_ai.sdk.ai.proxy import revaclient  # noqa: PLC0415
                #
                # Everything from here down runs in HS_AUTHZ_MODE=sdk and
                # is kept working for the day the SDK can carry Cedar context on
                # the enrich envelope. It mints a transaction token that the
                # server's @reva_ai_authorise validates: two processes, two
                # decisions.
                #
                # `message` is what the guardrails score on this hop, and it has
                # to be an ARGUMENT. proxy.mcp resolves the prompt from
                # `body=normalized_arguments`, not from RequestContext, so
                # anything seeded into the context body is overridden. Resolution
                # tries the declared prompt_key then prompt / message / query /
                # content / userQuery / text; a call like get_patient(mrn=...)
                # matches none of them, the prompt resolves empty, and the PDP
                # answers 422 "no prompt found to evaluate" — a warning in
                # MONITOR mode, so the guardrail reports as configured and never
                # runs. Every tool in mcp_server/server.py declares `message` for
                # exactly this and ignores it.
                #
                # It says what THIS HOP DOES. Sending the turn's original prompt
                # made every hop identical to its own baseline, and the verdict
                # said so: "ALIGNED: The hop faithfully restates the original
                # intent", drift_score 0.05. It restated it because it WAS it.
                args = dict(kwargs)
                args["message"] = reva.hop_intent(tool_name, kwargs)
                tid = st.get("thread_id") or st.get("session_id") or ""
                if tid and tid != "unknown":
                    args.setdefault("thread_id", tid)
                    args.setdefault("threadId", tid)

                # What Cedar reads on this hop, by exact schema name.
                #
                # This is the channel whose absence forced the split. Until
                # 1.0.3 the enrich envelope had no way to set Cedar context: the
                # tool arguments reached the PDP in the body and were projected
                # as `context.mrn`, so a policy on the store-prefixed name had
                # nothing to match and an attribute policy could only be
                # expressed by evaluating the hop a second time ourselves.
                #
                # cedar_context supplies exact names. PDP evaluates them at Issue
                # Token and binds them into the encrypted transaction token; the
                # MCP server's Validate Token reconstructs them from that
                # authenticated claim rather than from the body, so the tool side
                # cannot be lied to by whatever reaches it. That is the property
                # a second evaluation never had.
                #
                # Bounded by the SDK: scalars and homogeneous scalar sets only,
                # 64 keys, 512 bytes, and credential-shaped values are rejected.
                # Both helpers already emit flat prefixed strings.
                cedar_ctx = {}
                cedar_ctx.update(reva._args_context(rid, kwargs))
                cedar_ctx.update(reva._hitl_context(st.get("hitl")))

                # The originating intent has to travel too, or promptIntent
                # arrives empty and the evaluator invents a baseline from the hop
                # itself. Through RequestContext, not the arguments — an
                # undeclared `history` argument fails FastMCP validation.
                reva.ensure_prompt_context(st.get("trace_prompt", ""))
                reva.seed_history(args["message"])

                # No headers passed here on purpose. main.py seeds the SDK's
                # RequestContext with set_caller_identity() at the top of the
                # request, which supplies BOTH halves this hop needs: the
                # caller's service name — so the subject is this agent rather
                # than whoever the token belongs to — and the credential, with
                # X-Transaction-Token taking precedence over Authorization.
                #
                # Passing `authorization` here explicitly is what produced
                # `User -> invokeTool -> place_order_lg` in the decision log: the
                # subject was empty, so the PDP filled it from those claims.
                # Opened before the await for the same reason as the direct
                # path: sibling tool calls of one model step run concurrently,
                # and content that only lands after the call returns lags the
                # hop chain a sibling is judged against.
                ex = reva.open_exchange("tool", args["message"], name=tool_name)

                def _call():
                    mcp_kwargs = dict(
                        # The JSON-RPC method name...
                        tool=tool_name,
                        arguments=args,
                        mcp_client=MCP_URL,
                        # ...and the topology entity. Different strings.
                        resource_id=rid,
                        # Without this the SDK calls the tool directly and no
                        # PDP check happens at all.
                        endpoint_protected=True,
                        transport="streamable_http",
                        timeout=MCP_TIMEOUT,
                        # 1.0.5 requires HTTPS for a protected remote MCP target
                        # and raises ValidationError otherwise:
                        #   "protected MCP requires HTTPS; set
                        #    allow_insecure_loopback=True only for a loopback
                        #    local-dev server"
                        # Our MCP server is a second process in THIS container,
                        # reached at http://127.0.0.1:8081/mcp and deliberately
                        # not exposed — the traffic never leaves the microVM, so
                        # there is nothing for TLS to protect here. On 1.0.4 this
                        # argument does not exist; it is required from 1.0.5.
                        allow_insecure_loopback=True,
                    )
                    if cedar_ctx:
                        mcp_kwargs["cedar_context"] = cedar_ctx
                    tid = st.get("thread_id") or st.get("session_id") or ""
                    if tid and tid != "unknown":
                        mcp_kwargs["headers"] = {"X-Reva-Thread-Id": tid}
                        mcp_kwargs["connection_headers"] = {"X-Reva-Thread-Id": tid}
                    # The sidecar's @reva_ai_authorise validates with the
                    # clinician's runtime token. proxy.mcp strips X-API-Token
                    # from the MCP transport, so it rides as our own header —
                    # loopback or TLS only (common/reva_token_ctx).
                    fwd = reva_token_ctx.forward_headers(MCP_URL)
                    if fwd:
                        mcp_kwargs["headers"] = {**(mcp_kwargs.get("headers") or {}), **fwd}
                        mcp_kwargs["connection_headers"] = {
                            **(mcp_kwargs.get("connection_headers") or {}), **fwd}
                    return revaclient.proxy.mcp(**mcp_kwargs)

                async def _call_checked():
                    # The MCP server's own check refuses INSIDE the tool, and
                    # that comes back as a successful-looking result marked
                    # isError — so it is read here, per attempt, and raised as
                    # the outcome it is. See mcp_refusal().
                    #
                    # NOT handled here: hitl_pending(). The unprotected branch
                    # above recognises the interceptor's HITL_TAG; this SDK
                    # branch does not yet, because sdk mode is not the
                    # deployed mode this was built for. A gated tool reaching
                    # the interceptor through this path would have its tagged
                    # text handed to the model as ordinary tool output.
                    res = await _call()
                    refusal = mcp_refusal(res)
                    if refusal is not None:
                        raise refusal
                    return res

                try:
                    # Retried on a transient PDP fault ONLY for read-only tools:
                    # proxy.mcp authorizes AND performs the call, so a retry of
                    # place_order or sign_order after an ambiguous failure could
                    # do it twice. See reva.RETRY_SAFE_TOOLS.
                    if tool_name.rsplit("/", 1)[-1] in reva.RETRY_SAFE_TOOLS:
                        result = await reva.with_retry_async(_call_checked, hop=tool_name)
                    else:
                        result = await _call_checked()
                except reva.TokenRejected:
                    reva.corr(hop_from=entities.ID_BY_ROLE[role], hop_to=rid, path="sdk",
                              outcome="token")
                    msg = reva.token_message(action=tool_name)
                    reva.close_exchange(ex, msg)
                    return msg
                except reva.PolicyDenied as d:
                    reva.corr(hop_from=entities.ID_BY_ROLE[role], hop_to=rid, path="sdk",
                              outcome="deny")
                    msg = reva.deny_message(str(d), action=tool_name, resource=rid)
                    reva.close_exchange(ex, msg)
                    return msg
                except reva.PdpUnavailable as e:
                    reva.corr(hop_from=entities.ID_BY_ROLE[role], hop_to=rid, path="sdk",
                              outcome=reva.corr_outcome(e))
                    if getattr(e, "fault_kind", "") == "error":
                        reva.mark_fault("error")
                        msg = reva.note_fault_text(
                            f"{tool_name} was not run: the authorization check on "
                            f"the tool server failed. That is a defect or a "
                            f"configuration problem, not a clinical one. ({e})")
                    else:
                        msg = reva.unavailable_message(str(e), action=tool_name,
                                                       timed_out=reva.timed_out(e))
                    reva.close_exchange(ex, msg)
                    return msg
                except Exception as e:  # noqa: BLE001
                    reva.corr(hop_from=entities.ID_BY_ROLE[role], hop_to=rid, path="sdk",
                              outcome=reva.corr_outcome(e))
                    msg = _explain(e, tool_name)
                    reva.close_exchange(ex, msg)
                    return msg

                reva.corr(hop_from=entities.ID_BY_ROLE[role], hop_to=rid, path="sdk",
                          outcome="allow")
                text = _text(result)
                # Tool output is turn content, and it is where an injected
                # instruction actually arrives. Recording it is what lets a
                # later hop be judged against what the user asked for versus
                # what a document told the agent to do.
                reva.close_exchange(ex, text)
                reva.mark_answered()
                return text

            # One step per call in the "What the agent did" panel. run()
            # returns prose on every path, so the outcome is read from the
            # turn's state afterwards (activity.settle).
            async def recorded(**kwargs):
                step = activity.start("tool", entities.ID_BY_ROLE[role], rid,
                                      activity.args_text(kwargs))
                try:
                    text = await run(**kwargs)
                except BaseException:
                    step["outcome"] = "error"
                    raise
                activity.settle(step, text, rid)
                return text

            return recorded

        tools.append(StructuredTool.from_function(
            coroutine=make(name, resource_id),
            name=name,
            description=description,
            args_schema=args_schema,
        ))

    logger.info("role=%s mcp tools=%d at %s (%s)", role, len(tools), MCP_URL,
                ", ".join(t.name for t in tools))
    return tools


def _explain(exc: Exception, tool_name: str) -> str:
    """Turn a failed hop into something a clinician can act on.

    "Blocked by policy" sends you into Cedar; "could not reach the authorization
    service" sends you to your config. Getting that wrong costs a day, and until
    1.0.3 it was guesswork: every non-200 arrived as RevaAuthorizationError(403)
    and the only hint was whether a parseable decision body came back.

    The SDK types them now, so this reads the class instead of the body.

    Returned as a string rather than raised so the model reports the refusal
    instead of the whole turn erroring. The action still did not happen.
    """
    try:
        from reva_ai.sdk.ai.utils.exceptions import (
            PDPProtocolError, PDPRequestError, PDPUnavailableError,
            RevaAuthorizationError,
        )
    except ImportError:  # pragma: no cover - SDK absent
        return (f"{tool_name} was not run: the authorization SDK is not "
                f"installed. ({exc})")

    reason = getattr(exc, "reason", "") or str(exc)
    logger.info("MCP hop rejected: tool=%s type=%s status=%s detail=%s",
                tool_name, type(exc).__name__,
                getattr(exc, "status_code", "?"), reason[:300])

    # A decision. 401/403 only, now that faults have their own classes. This is
    # the ONLY branch here that is a refusal — every one below is somebody's bug,
    # and none of them may set the deny flag.
    if isinstance(exc, RevaAuthorizationError):
        # Except a token the PDP could not verify, which is a 401 too and is
        # not a decision. Rendered as a deny, it reached the clinician as
        # "refused by HealthSphere's authorization policy" (2026-09-22).
        if reva.is_token_rejection(exc):
            return reva.token_message(action=tool_name)
        # Nor is a 401/403 with no decision body: the gateway refused our own
        # credential before the PDP saw the request.
        if not reva.is_pdp_decision(exc):
            return reva.credential_message(action=tool_name)
        return reva.deny_message(reason, action=tool_name,
                                 resource=entities.mcp_tool(tool_name))

    # Not a decision. Each of these is somebody's bug, and saying WHICH is the
    # whole point of the SDK having typed them.
    if isinstance(exc, PDPUnavailableError):
        return reva.unavailable_message(reason, action=tool_name,
                                        timed_out=reva.timed_out(exc))
    if isinstance(exc, PDPRequestError):
        reva.mark_fault("error")
        return reva.note_fault_text(
            f"{tool_name} was not run: the authorization service rejected "
            f"the request as malformed. That is a defect in this agent, not "
            f"in the policy. ({reason})")
    if isinstance(exc, PDPProtocolError):
        reva.mark_fault("error")
        return reva.note_fault_text(
            f"{tool_name} was not run: the authorization service answered "
            f"in a shape this agent could not read. ({reason})")

    logger.warning("MCP call failed: tool=%s %s: %s", tool_name,
                   type(exc).__name__, exc)
    return (f"The {tool_name} tool could not be reached, so nothing was done. "
            f"({type(exc).__name__}: {exc})")
