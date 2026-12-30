"""Agent-to-agent calls.

The supervisor delegates to the records and admissions agents by invoking their
AgentCore runtimes. This is what makes the hop appear as agent -> agent rather
than agent -> tool, which is what the decision logs need to show.

Runtime ARNs arrive as env vars because they do not exist until the sub-agents
are deployed, and the supervisor must be deployable before them.

[ADAPTATION, opt-in] HS_GATEWAY_URL -- when set, routes this hop through the
healthsphere/interceptor Lambda's Gateway instead of a direct SigV4
invoke_agent_runtime call, so the hop crosses the interceptor the same way the
tool hop can (see common/mcp_tools.py). UNSET by default and the ONLY thing
that changes when it is unset is that this sentence exists -- see
`_via_gateway()` below and the interceptor repository's notes's
"Gateway wire format" section for the reference-interceptor precedent this follows and
what is still unverified. This is a currently-undeployable path: the AWS-side
gateway and its agentcoreRuntime targets do not exist yet.
"""

import json
import logging
import os
import uuid

import boto3
import httpx

logger = logging.getLogger(__name__)

# [ADAPTATION, opt-in, see module docstring] The gateway's ORIGIN -- no /mcp
# suffix, no /<target>/invocations suffix. Stripping a stray /mcp here mirrors
# the reference interceptor's agents_lambda.py's GATEWAY_BASE derivation, so the
# same value that gets exported for the MCP route (common/mcp_tools.py) can
# also be exported here without anyone having to remember the two need
# different suffixes.
HS_GATEWAY_URL = os.environ.get("HS_GATEWAY_URL", "").rstrip("/")
if HS_GATEWAY_URL.endswith("/mcp"):
    HS_GATEWAY_URL = HS_GATEWAY_URL[: -len("/mcp")]

# Matches healthsphere/interceptor/handler.py's own HS_RECORDS_TARGET /
# HS_ADMISSIONS_TARGET defaults exactly -- one name, read by both the Lambda
# and this process, rather than two names that can quietly disagree.
HS_RECORDS_TARGET = os.environ.get("HS_RECORDS_TARGET", "records")
HS_ADMISSIONS_TARGET = os.environ.get("HS_ADMISSIONS_TARGET", "admissions")
_GATEWAY_TARGET_BY_ROLE = {"records": HS_RECORDS_TARGET,
                          "admissions": HS_ADMISSIONS_TARGET}

HS_GATEWAY_TIMEOUT_SECONDS = float(os.environ.get("HS_GATEWAY_TIMEOUT_SECONDS", "120"))

_client = None


def _agentcore():
    global _client
    if _client is None:
        _client = boto3.client(
            "bedrock-agentcore", region_name=os.environ.get("AWS_REGION", "us-west-2")
        )
    return _client


def _endpoint_for(arn: str) -> str:
    """The pathUrl SDK mode matches the target Agent entity against.

    Real deployment: `arn` is an AgentCore runtime ARN, and the SDK needs the
    AWS-shaped invocation URL (entities.invocation_url) because that is what
    the real Agent entity's pathUrl was ingested as. Local dev: `arn` is
    already the literal http(s) URL invoke_agent() posts to directly (see its
    own isLocalUrl-style check below) — wrapping it in the AWS template a
    second time produces a URL that matches no entity at all, local or real.
    """
    from common import entities
    if arn.startswith("http://") or arn.startswith("https://"):
        return arn
    return entities.invocation_url(arn)


def _fallback_traceparent(trace_id: str) -> str:
    """A traceparent when there is no real ambient trace to continue --
    tracing not active at all, rather than mid-turn. Same construction as
    the reference interceptor's agents_lambda.py's `_traceparent()`, kept ONLY as
    the fallback: using this as the normal path (rather than the real ambient
    trace — reva._traceparent()) is what split the entry hop, the delegation
    hop and the tool hop across separate TraceIDs in the decision log on
    2026-11-20 — the delegation hop's own evaluation used a traceparent
    fabricated from thread_id here, while the entry hop and the receiving
    agent's own tool hop both used the real OTel trace AWS's auto-
    instrumentation propagates on the actual HTTP call regardless of what
    this function puts in the header. Three hops, one turn, two trace ids."""
    tid = (trace_id or uuid.uuid4().hex)[:32].rjust(32, "0")
    return f"00-{tid}-{uuid.uuid4().hex[:16]}-01"


def _via_gateway(target_role: str, body_payload: dict, user_token: str,
                 access_token: str):
    """One agent -> agent hop through the HS Gateway's HTTP target, in place
    of a direct SigV4 `invoke_agent_runtime` call.

    WIRE FORMAT, and the precedent it follows: the reference interceptor's own agent -> agent
    gateway hop (`interceptor/agents_lambda.py:call_agent_a2a`) posts to
    `{GATEWAY_BASE}/<target>/invocations` -- the same `agentcoreRuntime` HTTP
    target shape healthsphere/interceptor/handler.py's `target_from_path()`
    already expects (`/clinical-orders/invocations` -> `clinical-orders`).
    That part is a clear, direct precedent.

    What is DIFFERENT from GA, deliberately: GA's agents speak A2A JSON-RPC, so
    GA's hop wraps the turn in a `message/send` envelope and smuggles
    scope/history through `metadata`. HealthSphere's own agent -> agent body
    (the `body_payload` this function is handed, built by `invoke_agent()`
    unchanged) is already the plain JSON shape `handler.py`'s HTTP route reads
    directly -- `actor_id`, `session_id`, `thread_id`, `turn`,
    `session_started_at`, `session_messages`, `conversation`, `hops`, `hitl` as
    top-level fields (handler.py module docstring point 2). Re-wrapping it in
    A2A JSON-RPC here would send the interceptor a shape it was never built to
    read; this function sends the SAME body `arn.startswith("http")` already
    posts today, just to the gateway's URL instead of the sub-agent's own.

    The credential: `Authorization: Bearer <token>` when one is available,
    mirroring GA's entry/delegation hop (its own body/auth trust trade-off is
    named in handler.py module docstring point 5 and the interceptor notes, item
    5). HealthSphere's body already carries `actor_id` as a fallback, so an
    absent token here degrades to the same trust model `invoke_agent_runtime`
    already has today, not a new one.
    """
    target = _GATEWAY_TARGET_BY_ROLE.get(target_role, target_role)
    url = f"{HS_GATEWAY_URL}/{target}/invocations"
    # Never send an empty prompt through the gateway. The interceptor's
    # classify._plain_prompt() falls back to serialising the WHOLE body as the
    # prompt when it finds no prompt text, and this body carries txn_token,
    # user_token, user_access_token and reva_token -- all of which would then
    # land in the RTG decision log. Answered to the supervisor's model as a
    # plain message (no fault, no deny): nothing was refused, nothing was asked.
    prompt = str(((body_payload.get("input") or {}).get("prompt")) or "").strip()
    if not prompt:
        logger.warning("empty delegation prompt for %s: not sent to the gateway", target)
        return {"output": {"message": f"No request text was given, so nothing was "
                                      f"sent to the {target_role} agent.",
                           "role": target_role}}
    # The same request as an A2A message, beside the fields the sub-agent reads
    # (it ignores these). An A2A message's `metadata` is the only part of an agent
    # call the interceptor passes to policies as context, and a policy that keeps a
    # nurse to her own patients needs the patient on this hop, beside the intent
    # Reva works out here. Naming no patient, or several, sends none.
    from common import reva as _reva  # noqa: PLC0415 — see invoke_agent()'s own deferred import
    message = {"role": "user", "messageId": uuid.uuid4().hex,
               "parts": [{"kind": "text", "text": prompt}]}
    patient = _reva.mrn_context(prompt)
    if patient:
        message["metadata"] = patient
    body_payload = {**body_payload, "jsonrpc": "2.0", "id": message["messageId"],
                    "method": "message/send", "params": {"message": message}}
    # The REAL ambient trace first -- the one the entry hop's own evaluation
    # and this turn's OTel span tree already share -- not one fabricated from
    # thread_id. See _fallback_traceparent()'s docstring for what using the
    # fabricated one as the normal path actually did to the decision log.
    #
    # BOTH headers below must carry the SAME trace id, not just traceparent:
    # handler.py's correlation_from() reads X-HS-Trace-Id BEFORE traceparent
    # (its own preference order), so fixing only one of them — the first cut
    # at this fix — left the interceptor still keying its own decision-log
    # row off the fabricated thread-id value even once traceparent carried
    # the real trace. That is what put the agent -> agent hop in its own
    # TraceID instead of the turn's.
    ambient = _reva._traceparent()
    if ambient:
        traceparent = ambient
        parts = ambient.split("-")
        trace_id = parts[1] if len(parts) >= 3 and len(parts[1]) == 32 else ambient
    else:
        trace_id = str(body_payload.get("thread_id") or body_payload.get("session_id")
                       or uuid.uuid4().hex)
        traceparent = _fallback_traceparent(trace_id)
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        # Declared, not proven -- same caveat GA's own X-GA-Caller carries
        # (interceptor/agents_lambda.py module docstring). Today only the
        # supervisor ever calls this function, so the value is always right;
        # it stops being safe only if a peer-to-peer hop is ever added, the
        # same condition handler.py's own TOOL_ROLE map names for the tool
        # hop (module docstring point 1).
        "X-HS-Caller": "supervisor",
        "X-HS-Trace-Id": trace_id,
        "traceparent": traceparent,
    }
    # [ADAPTATION] Without this, the interceptor's own thread resolution
    # (interceptor/trace.py:resolve_thread(), which reads X-Reva-Thread-Id /
    # X-Reva-Session-Id, not the body) finds nothing on this route and falls
    # back to the trace id itself — while common/mcp_tools.py's tool-call
    # route already sends this same header unconditionally. One turn then
    # shows two different "thread" values across its own hops (traced 23 Nov
    # 2026: the delegation and entry hops read as thread=<trace id>, the tool
    # hop as thread=<real thread_id>), which is what splits one coherent
    # trace into two groups in the console's Decision Logs list. Same value
    # the body already carries under thread_id/threadId — not a new one.
    tid = body_payload.get("thread_id") or body_payload.get("threadId") or ""
    if tid and tid != "unknown":
        headers["X-Reva-Thread-Id"] = tid
    # The interceptor's token for THIS agent (main.py,
    # _gateway_txn_token_from_headers), so Reva judges the hop as this agent's.
    from common.request_state import ctx as _req_ctx  # noqa: PLC0415
    gateway_txn_token = _req_ctx().get("gateway_txn_token") or ""
    if gateway_txn_token:
        headers["X-Transaction-Token"] = gateway_txn_token
    # The clinician's own PDP token for this turn (REVA_TOKEN_SOURCE=browser),
    # so the interceptor decides this hop against THEIR store, not its static
    # Secrets Manager credential (interceptor/identity.py runtime_token()).
    # Empty in config mode: the header is omitted and the interceptor falls
    # back exactly as before. Never logged.
    from common import reva_token_ctx as _rtc  # noqa: PLC0415
    if _rtc.per_request() and _rtc.current():
        headers[_rtc.HEADER] = _rtc.current()
    # Access token, not ID token: confirmed directly against the live gateway
    # (2026-11-20) -- the ID token gets "insufficient_scope" from the
    # authorizer (Cognito ID tokens carry no OAuth `scope` claim), while the
    # access token's `client_id` is accepted. The 403s seen earlier that day
    # were a missing bedrock-agentcore:InvokeAgentRuntime grant on the
    # gateway's own execution role, not a token problem -- see
    # healthsphere-gateway-exec's invoke-agent-runtimes policy.
    bearer = access_token or user_token
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"

    resp = httpx.post(url, json=body_payload, headers=headers,
                      timeout=HS_GATEWAY_TIMEOUT_SECONDS)

    if resp.status_code == 401:
        # The GATEWAY's own JWT authorizer refused the call, before the
        # interceptor or the sub-agent ran: no bearer, or an expired one. Not a
        # policy decision, and not worth crashing the turn over -- that is what
        # raise_for_status() below did (seen live 2026-11-25: every delegation
        # 401'd while the app sent the thin gateway body with no user token,
        # and each turn died with "Invocation failed").
        logger.warning("gateway 401 on the %s hop (bearer %s)", target,
                       "present" if bearer else "MISSING")
        return {"output": {"message": f"The request to the {target_role} agent could not "
                                      f"be authenticated (the sign-in token is missing or "
                                      f"expired), so it was not sent.",
                           "role": target_role, "fault": "token"}}

    if resp.status_code == 403:
        # The interceptor refused the INBOUND hop before the runtime ever saw
        # it. It answers EVERY refusal with 403 and puts the cause in
        # error.code (interceptor/decide.py _enforce, respond.py _deny):
        #   policy_denied    a policy said no                  -> a deny
        #   rtg_unavailable  the PDP could not be reached      -> "unavailable" fault
        #   any other string rtg_rejected, token_unavailable,
        #                    traceparent_missing, config_error -> "error" fault
        # Reading every 403 as a deny told the clinician a policy refused them
        # when the authorization service was simply down. A body with no string
        # code (the old custom handler's JSON-RPC -32003 envelope) is still read
        # as a policy deny, as before.
        #
        # A deny is synthesised as the SAME {"output": {"denied": True, "deny":
        # {...}}} envelope a refused SUB-AGENT already answers with (main.py),
        # and a fault as the same {"output": {"fault": ...}} -- so the carry-up
        # logic in invoke_agent() handles both identically. One reader, not two.
        reason = "authorization denied by policy"
        code = ""
        try:
            err = (resp.json() or {}).get("error") or {}
            if isinstance(err, dict):
                if err.get("message"):
                    reason = str(err["message"])
                # An A2A call is refused with a JSON-RPC error: a number in `code`,
                # and the cause in `data.code`.
                data = err.get("data")
                for value in (err.get("code"), data.get("code") if isinstance(data, dict) else None):
                    if isinstance(value, str):
                        code = value
        except Exception:  # noqa: BLE001
            pass
        if code == "rtg_unavailable":
            logger.warning("gateway 403 rtg_unavailable on the %s hop", target)
            return {"output": {"message": "The authorization service could not be reached, "
                                          f"so the {target_role} agent was not called.",
                               "role": target_role, "fault": "unavailable"}}
        if code and code != "policy_denied":
            logger.warning("gateway 403 %s on the %s hop", code, target)
            return {"output": {"message": f"The request to the {target_role} agent could not "
                                          f"be verified ({code}), so it was not sent.",
                               "role": target_role, "fault": "error"}}
        from common import entities
        resource_id = entities.ID_BY_ROLE.get(target_role, target)
        return {"output": {"message": reason, "role": target_role,
                           "denied": True,
                           "deny": {"resource": resource_id, "reason": reason}}}

    if 500 <= resp.status_code < 600:
        # The interceptor's PDP call FAULTED (timeout, unreachable, malformed
        # response) -- handler.py's evaluate() docstring and _unavailable()
        # name this exact failure, confirmed live 2026-11-20 (reported from
        # another deployment, then reproduced here): without this
        # branch, resp.raise_for_status() below raises an uncaught
        # HTTPStatusError, which is not what a fault should do -- a slow PDP
        # must read as "try again", not crash the turn, same reasoning as
        # the 403 branch just above. Same synthesis trick: reuse the
        # existing "fault" carry-up (invoke_agent()'s own _out.get("fault")
        # check, a few dozen lines below) instead of inventing a second one.
        reason = "authorization service unavailable"
        try:
            err = (resp.json() or {}).get("error") or {}
            if isinstance(err, dict) and err.get("message"):
                reason = str(err["message"])
        except Exception:  # noqa: BLE001
            pass
        return {"output": {"message": reason, "role": target_role,
                           "fault": "unavailable"}}

    if resp.status_code >= 400:
        # Anything else (404 wrong target name, 400, 429 ...): a fault the turn
        # can report, not an uncaught HTTPStatusError that kills it.
        logger.warning("gateway %s on the %s hop: %s", resp.status_code, target,
                       resp.text[:200])
        return {"output": {"message": f"The {target_role} agent could not be reached "
                                      f"(gateway {resp.status_code}).",
                           "role": target_role,
                           "fault": "unavailable" if resp.status_code == 429 else "error"}}

    return resp.json()


def invoke_agent(arn: str, prompt: str, session_id: str,
                 txn_token: str = "", user_token: str = "",
                 principal: str = "", access_token: str = "",
                 session_messages=None, session_started_at: str = "",
                 turn: int = 0, hitl=None, conversation=None, hops=None,
                 thread_id: str = "", target_role: str = "") -> str:
    """Call another AgentCore runtime and return its text.

    PDP authorization for this hop already happened in delegation_tools()
    before this function is ever called (reva.authorize_agent /
    authorize_agent_sdk) — this function is pure transport, getting the
    sub-agent's actual reply. So it can be swapped between a real AgentCore
    runtime and a local HTTP process running the same entrypoint (BedrockAgentCoreApp
    serves the identical /invocations contract locally) without touching
    authorization at all. `arn` being an http(s) URL selects the local path —
    same payload, same response shape, no new env var needed since
    delegation_tools() already reads HS_RECORDS_ARN/HS_ADMISSIONS_ARN wholesale
    into `arn`.
    """
    # Deferred, matching delegation_tools() below: common.reva pulls in the SDK
    # and this module is imported at entrypoint load. Module scope here would
    # NOT have it — the name below is only in scope inside delegation_tools().
    from common import activity, reva, reva_token_ctx

    # The runtime rejects session ids under 33 characters. Pad rather than
    # generate a fresh one, so the trace stays joined across the hop.
    sid = (session_id or "")[:64]
    if len(sid) < 33:
        sid = f"{sid}-{uuid.uuid4().hex}"[:64]

    tid = thread_id or session_id or ""

    # The transaction token travels with the call. Without it the receiving
    # agent has nothing to validate and no way to know who the originating
    # user was, so its own hops would reroot on whoever called it.
    body_payload = {"input": {"prompt": prompt},
                    "thread_id": tid,
                    "threadId": tid,
                    "session_id": session_id,
                    "txn_token": txn_token,
                    "user_token": user_token,
                    "user_access_token": access_token,
                    "actor_id": principal,
                    # Forwarded so the sub-agent's own hops are judged
                    # against the same trajectory. Without it, session
                    # context stops at the supervisor and every tool hop
                    # under a sub-agent is evaluated as if the chat
                    # began with this message.
                    #
                    # Capped HERE. _session() caps the copy it puts on a
                    # PDP payload, not the list in request state, so the
                    # comment that used to sit on this line — "already
                    # capped" — was false and this payload was unbounded:
                    # a long enough chat would have failed the AgentCore
                    # invoke rather than the PDP call, which is a
                    # different error in a different place. Same bound as
                    # the PDP path, so the sub-agent rebuilds the same
                    # block and reports the same turn number.
                    "session_messages":
                        (session_messages or [])[-reva.SESSION_MAX_TURNS:],
                    # A session has ONE start and ONE turn number, and
                    # both belong to the chat rather than to a runtime.
                    # Sending only the messages left the sub-agent to
                    # fall back to its own clock, so a single trace went
                    # out with the same session.id claiming two start
                    # times minutes apart, and with the sub-agent
                    # reporting turn 1 on a turn the supervisor called
                    # turn 2.
                    "session_started_at": session_started_at or "",
                    "turn": int(turn or 1),
                    # The clinician's verdict, when one exists.
                    #
                    # It is read by whichever process owns the gated
                    # tool, and the two gated tools belong to the
                    # ADMISSIONS agent. Left off this payload, an
                    # approved discharge re-entered that runtime with no
                    # verdict, so the gate raised a SECOND approval:
                    # every signature produced another request to sign
                    # and the discharge never ran. Fails closed, so it
                    # was a liveness break rather than a bypass — the
                    # action could not happen, not happen unapproved.
                    "hitl": hitl or None,
                    # THIS TURN so far -- what has been said, and the
                    # path walked. The sub-agent continues them instead
                    # of rebuilding a partial copy.
                    #
                    # The hop chain used to be reconstructed on the far
                    # side and the conversation seeded with just the
                    # delegation, so every hop under a sub-agent was
                    # judged against another agent's paraphrase with the
                    # human's actual words absent. Same bound as the
                    # session history, for the same payload-size reason.
                    "conversation":
                        (conversation or [])[-reva.SESSION_MAX_TURNS:],
                    "hops": hops or [],
                    # The clinician's Reva runtime token: the sub-agent's
                    # own PDP calls authorize with the SAME credential as
                    # this turn's (common/reva_token_ctx). Inside the
                    # SigV4-signed AgentCore call, never logged. Empty in
                    # REVA_TOKEN_SOURCE=config, where each runtime has its own.
                    "reva_token": (reva_token_ctx.current()
                                   if reva_token_ctx.per_request() else "")}

    if HS_GATEWAY_URL and target_role in _GATEWAY_TARGET_BY_ROLE:
        # [ADAPTATION, opt-in — see module docstring] Routes through the
        # interceptor's Gateway instead of either transport below. Strictly
        # additive: this branch is only reachable when HS_GATEWAY_URL is set
        # AND the caller named a target_role the gateway has a target for, so
        # every existing call site (target_role="") and every deploy that
        # never sets HS_GATEWAY_URL takes the exact path it takes today.
        data = _via_gateway(target_role, body_payload, user_token, access_token)
    elif arn.startswith("http://") or arn.startswith("https://"):
        # Local dev transport: the sub-agent is another `python main.py`
        # process on this machine, serving the same /invocations contract
        # BedrockAgentCoreApp.run() always does — real AgentCore just adds
        # SigV4 and a managed runtime around the identical entrypoint. Real
        # AgentCore propagates the OTel trace across this hop on its own
        # (see main.py's own inject() note for the MCP hop, same lesson);
        # this transport has to do that injection itself or every local
        # agent-to-agent hop mints its own disconnected trace id.
        _trace_headers: dict = {}
        try:
            from opentelemetry.propagate import inject
            inject(_trace_headers)
        except Exception:  # noqa: BLE001 — tracing is not worth failing a request for
            pass
        http_resp = httpx.post(arn, json=body_payload, headers=_trace_headers or None, timeout=120.0)
        http_resp.raise_for_status()
        data = http_resp.json()
    else:
        resp = _agentcore().invoke_agent_runtime(
            agentRuntimeArn=arn,
            runtimeSessionId=sid,
            payload=json.dumps(body_payload),
            qualifier="DEFAULT",
        )
        body = resp["response"].read()
        try:
            data = json.loads(body)
        except Exception:  # noqa: BLE001
            return body.decode("utf-8", "replace")

    # A gated tool in the sub-agent stopped and asked for a second clinician.
    #
    # This function returns TEXT, because its caller is a LangGraph tool and the
    # model needs prose. But the pending block is not prose — the app has to
    # replay the action verbatim once someone decides, so it needs the tool name
    # and the arguments. Unwrapped to text and dropped, the supervisor's own
    # take_pending() found nothing and the turn ended as an ordinary answer.
    #
    # Carried across the process boundary by re-raising it in THIS request's
    # state, so main.py's existing take_pending() finds it and emits the same
    # wire shape it always has. The app is unchanged.
    if isinstance(data, dict) and data.get("status") == "pending_approval":
        reva.set_pending({
            "tool": data.get("action") or "",
            "arguments": data.get("arguments") or {},
            "display_message": data.get("display_message") or "",
            "requester": data.get("requester") or principal,
            # The join key is the id the APP knows — the one this process was
            # invoked with. NOT the sub-agent's runtimeSessionId, which is the
            # padded/truncated `sid` above and would address a session the
            # approval record cannot resume.
            "session_id": session_id,
            "prompt": data.get("prompt") or "",
            "approval_token": data.get("approval_token") or "",
            "approval_expires_at": data.get("approval_expires_at") or "",
        })
        logger.info("sub-agent raised a pending approval: %s", data.get("action"))

    # A refusal that happened in the SUB-AGENT's process, carried over the same
    # way the pending approval above is: re-raised into THIS request's state so
    # main.py's single return emits it. Without this the flag dies here — the
    # unwrap below keeps the message and drops every other key — and a tool
    # refused inside Records or Admissions reaches the clinician as an ordinary
    # answer, which is the one thing a refusal must never look like.
    if isinstance(data, dict):
        _out = data.get("output")
        # What the sub-agent did, under the delegation that asked it — so the
        # supervisor's reply carries the whole path (common/activity.py).
        if isinstance(_out, dict):
            activity.adopt(_out.get("steps"))
        if isinstance(_out, dict) and _out.get("denied") is True:
            _d = _out.get("deny") if isinstance(_out.get("deny"), dict) else {}
            reva.mark_denied(_d.get("resource", ""), _d.get("reason", ""))
            logger.info("sub-agent was refused by policy; flag carried up")
        # Same seam, same reason: a sub-agent that could not complete
        # authorization says which kind of fault it was.
        if isinstance(_out, dict) and _out.get("fault"):
            reva.mark_fault(str(_out["fault"]))
            logger.info("sub-agent hit an authorization fault (%s); flag carried up",
                        _out["fault"])
        # What the sub-agent completed, and the exact fault sentences it handed
        # its own model — which may reach THIS model verbatim inside its reply.
        # Carried up so this turn's history keeps what was answered and drops
        # the rest (reva.history_reply). A sub-agent that faulted counts only
        # if it says it completed something; an older one that sends no count
        # counts when it reports no fault.
        if isinstance(_out, dict) and data.get("status") != "pending_approval":
            for t in _out.get("fault_texts") or []:
                reva.note_fault_text(str(t))
            if not _out.get("fault") or _out.get("answered"):
                reva.mark_answered()

    # Unwrap the shapes AgentCore returns, most specific first.
    out = data.get("output", data)
    if isinstance(out, dict):
        msg = out.get("message", out)
        if isinstance(msg, dict) and "content" in msg:
            parts = msg["content"]
            if isinstance(parts, list):
                return "".join(p.get("text", "") for p in parts if isinstance(p, dict))
        if isinstance(msg, str):
            return msg
    return json.dumps(data)


def _recorded_delegation(target_role: str):
    """One step per delegation in the "What the agent did" panel.

    Under @tool, so the tool keeps this function's name, docstring and
    signature (functools.wraps). The delegation returns prose on every path, so
    the outcome is read from the turn's state afterwards (activity.settle).
    """
    import functools

    def deco(fn):
        @functools.wraps(fn)
        def wrapper(request: str) -> str:
            from common import activity, entities
            step = activity.start("agent", entities.ID_BY_ROLE["supervisor"],
                                  entities.ID_BY_ROLE[target_role], request)
            try:
                reply = fn(request)
            except BaseException:
                step["outcome"] = "error"
                raise
            activity.settle(step, reply, entities.ID_BY_ROLE[target_role])
            return reply
        return wrapper
    return deco


def delegation_tools():
    """Build the supervisor's two delegation tools.

    Everything request-scoped — principal, tokens, session id — is read from
    request_state at CALL time. The tools are constructed once and reused for
    every request, so nothing belonging to a request can be captured here.
    """
    from langchain_core.tools import tool

    from common import reva, entities
    from common.request_state import ctx

    records_arn = os.environ.get("HS_RECORDS_ARN", "")
    admissions_arn = os.environ.get("HS_ADMISSIONS_ARN", "")

    tools = []

    if records_arn:
        @tool
        @_recorded_delegation("records")
        def consult_records_agent(request: str) -> str:
            """Ask the Records Agent for patient records, lab results or clinical
            data. Use for anything about retrieving patient information.
            Pass the full request including any patient MRN."""
            st = ctx()
            tid = st.get("thread_id") or st.get("session_id") or ""
            # Which patient the delegation is about, beside the intent the PDP
            # computes for this hop: the policy that keeps a nurse to her own
            # patients reads both, and only this hop has both (reva.mrn_context).
            patient = reva.mrn_context(request)
            # The PDP decides on the agent -> agent hop before it happens.
            # Without this the delegation is invisible to the decision logs.
            try:
                # Prefer the SDK: it mints the transaction token that carries
                # the caller's identity to the next hop, which plain evaluation
                # does not. It authenticates as the agent's own machine
                # identity, so it no longer depends on the app forwarding a
                # user token.
                #
                # Fall back to direct evaluation ONLY if the SDK could not
                # get a decision. That is NOT fail-open: the fallback asks the
                # same PDP with an explicit subject and resource, so a genuine
                # policy deny still denies. It only stops an SDK transport
                # problem from masquerading as a policy decision.
                #
                # PdpUnavailable ONLY. This used to catch PolicyDenied too, and
                # that was wrong twice over. authorize_agent_sdk has already done
                # the work of telling the two apart — a parseable decision body
                # raises PolicyDenied, anything else raises PdpUnavailable — and
                # catching both threw that distinction away:
                #
                #   noise    a decided deny produced a SECOND decision-log row,
                #            a Direct Evaluation on an agent->agent hop that the
                #            SDK had already decided. One hop, two entries.
                #   bypass   worse, it re-asked after a NO. The two payloads are
                #            not the same request — different endpoint, different
                #            subject shape, and the direct one carries hop and
                #            conversation context the enrich envelope cannot. So
                #            a policy that denies on one can permit on the other,
                #            and the hop proceeds on the second opinion. Both
                #            deny today, which is the only reason it looked
                #            harmless.
                _hop_token = ""
                if HS_GATEWAY_URL and "records" in _GATEWAY_TARGET_BY_ROLE:
                    # [ADAPTATION] The interceptor Lambda in front of the
                    # gateway's "records" target authorizes this exact hop
                    # (healthsphere/interceptor/handler.py, the agent -> agent
                    # payload) before invoke_agent() below ever reaches it.
                    # Authorizing here too would be the same hop decided
                    # twice — exactly the "noise" the comment below warns
                    # against for a different pair of paths. Skipped, not
                    # duplicated; a refusal still surfaces below, because
                    # invoke_agent()'s gateway branch (_via_gateway())
                    # translates an interceptor 403 into the same
                    # {"output": {"denied": True, ...}} shape a refused
                    # sub-agent already answers with — existing carry-up
                    # logic past this try block reads it, no new handler.
                    #
                    # authorize_agent() is skipped, but it is also the only
                    # place that calls record_hop() for this hop — skip that
                    # too and records_agent's own tool hop lands in `hops` as
                    # seq 2 with nothing before it (the User->supervisor entry
                    # hop still there, the supervisor->records delegation
                    # missing). The decision IS correct (the interceptor made
                    # it), it just never gets recorded here for forwarding.
                    reva.record_hop(entities.ID_BY_ROLE["supervisor"], "invokeAgent",
                                    "Agent", entities.ID_BY_ROLE["records"])
                elif not entities.SDK_AGENT_HOPS or reva.FORCE_DIRECT:
                    # HS_AUTHZ_MODE=evaluate (hybrid takes the SDK branch
                    # below), or the explicit REVA_FORCE_DIRECT switch: the
                    # application is the PEP. No transaction token is minted,
                    # so the receiving runtime has nothing to validate and
                    # authorizes its own inbound hop the same way.
                    reva.authorize_agent("supervisor", "records",
                                         st.get("principal", "unknown"), request,
                                         st.get("session_id", "unknown"),
                                         thread_id=tid, extra_context=patient)
                else:
                    # The SDK is the ONLY authority here. No fallback to direct
                    # evaluation: on 2026-09-22 that fallback turned three
                    # transient enrich 503s into an Evaluate allow, no minted
                    # token, and a sub-agent refusing the hop ("arrived without a
                    # transaction token"). authorize_agent_sdk retries a
                    # transient fault itself; anything left fails closed below.
                    #
                    # This tool may be running in an executor thread, where
                    # the SDK RequestContext seeded at the entrypoint is not
                    # visible.
                    reva.ensure_prompt_context(request)
                    # The delegated request is this hop's intent; the turn's
                    # original prompt is what it descends from. Both have to
                    # travel or the drift evaluator has only one of them and
                    # compares the hop against itself.
                    reva.seed_history(request)
                    _hop_token = reva.authorize_agent_sdk(
                        "supervisor", "records",
                        st.get("principal", "unknown"), request,
                        _endpoint_for(records_arn),
                        user_token=st.get("access_token", "") or st.get("user_token", ""),
                        txn_token=st.get("txn", ""),
                        thread_id=tid,
                        cedar_context=patient,
                    )
            except reva.PolicyDenied as d:
                return reva.deny_message(str(d), action="the Records Agent",
                                         verb="consulted",
                                         resource=entities.ID_BY_ROLE["records"])
            except reva.TokenRejected:
                return reva.token_message(action="the Records Agent", verb="consulted")
            except reva.PdpUnavailable as e:
                return reva.unavailable_message(str(e), action="the Records Agent",
                                                verb="consulted",
                                                timed_out=reva.timed_out(e))
            # Opened before the call, closed after, so a sibling
            # delegation authorized while this one is in flight sees
            # an exchange beside the hop rather than a hop alone.
            ex = reva.open_exchange("agent", request)
            reply = invoke_agent(records_arn, request,
                                st.get("session_id", "unknown"),
                                txn_token=_hop_token or st.get("txn", ""),
                                user_token=st.get("access_token", "") or st.get("user_token", ""),
                                principal=st.get("principal", ""),
                                session_messages=st.get("session_messages") or [],
                                # RESOLVED, not raw. See reva.resolved_session_start().
                                session_started_at=reva.resolved_session_start(),
                                turn=st.get("turn") or 1,
                                # Only to an agent that has a gate to satisfy.
                                # See entities.has_gated_tool().
                                hitl=(st.get("hitl")
                                      if entities.has_gated_tool("records") else None),
                                conversation=st.get("messages") or [],
                                hops=st.get("hops") or [],
                                thread_id=tid,
                                target_role="records")
            reva.close_exchange(ex, str(reply))
            return reply

        tools.append(consult_records_agent)
    else:
        logger.warning("HS_RECORDS_ARN unset — records delegation disabled")

    if admissions_arn:
        @tool
        @_recorded_delegation("admissions")
        def consult_admissions_agent(request: str) -> str:
            """Ask the Admissions Agent about admissions, discharges or transfers.
            Use for anything about moving a patient through the hospital,
            including actually discharging one. Pass the full request including
            any MRN."""
            st = ctx()
            tid = st.get("thread_id") or st.get("session_id") or ""
            try:
                # Prefer the SDK: it mints the transaction token that carries
                # the caller's identity to the next hop, which plain evaluation
                # does not. It authenticates as the agent's own machine
                # identity, so it no longer depends on the app forwarding a
                # user token.
                #
                # Fall back to direct evaluation ONLY if the SDK could not
                # get a decision. That is NOT fail-open: the fallback asks the
                # same PDP with an explicit subject and resource, so a genuine
                # policy deny still denies. It only stops an SDK transport
                # problem from masquerading as a policy decision.
                #
                # PdpUnavailable ONLY. This used to catch PolicyDenied too, and
                # that was wrong twice over. authorize_agent_sdk has already done
                # the work of telling the two apart — a parseable decision body
                # raises PolicyDenied, anything else raises PdpUnavailable — and
                # catching both threw that distinction away:
                #
                #   noise    a decided deny produced a SECOND decision-log row,
                #            a Direct Evaluation on an agent->agent hop that the
                #            SDK had already decided. One hop, two entries.
                #   bypass   worse, it re-asked after a NO. The two payloads are
                #            not the same request — different endpoint, different
                #            subject shape, and the direct one carries hop and
                #            conversation context the enrich envelope cannot. So
                #            a policy that denies on one can permit on the other,
                #            and the hop proceeds on the second opinion. Both
                #            deny today, which is the only reason it looked
                #            harmless.
                _hop_token = ""
                if HS_GATEWAY_URL and "admissions" in _GATEWAY_TARGET_BY_ROLE:
                    # [ADAPTATION] See the identical branch in
                    # consult_records_agent above — the interceptor Lambda in
                    # front of the gateway's "admissions" target authorizes
                    # this hop before invoke_agent() below reaches it; a
                    # refusal surfaces through _via_gateway()'s denial shape,
                    # read by existing carry-up logic past this try block.
                    #
                    # Same gap as consult_records_agent: record the hop that
                    # authorize_agent() would have, since skipping that call
                    # also skips its record_hop().
                    reva.record_hop(entities.ID_BY_ROLE["supervisor"], "invokeAgent",
                                    "Agent", entities.ID_BY_ROLE["admissions"])
                elif not entities.SDK_AGENT_HOPS or reva.FORCE_DIRECT:
                    # HS_AUTHZ_MODE=evaluate (hybrid takes the SDK branch
                    # below), or the explicit REVA_FORCE_DIRECT switch: the
                    # application is the PEP. No transaction token is minted,
                    # so the receiving runtime has nothing to validate and
                    # authorizes its own inbound hop the same way.
                    reva.authorize_agent("supervisor", "admissions",
                                         st.get("principal", "unknown"), request,
                                         st.get("session_id", "unknown"),
                                         thread_id=tid)
                else:
                    # The SDK is the ONLY authority here. No fallback to direct
                    # evaluation: on 2026-09-22 that fallback turned three
                    # transient enrich 503s into an Evaluate allow, no minted
                    # token, and a sub-agent refusing the hop ("arrived without a
                    # transaction token"). authorize_agent_sdk retries a
                    # transient fault itself; anything left fails closed below.
                    #
                    # This tool may be running in an executor thread, where
                    # the SDK RequestContext seeded at the entrypoint is not
                    # visible.
                    reva.ensure_prompt_context(request)
                    # The delegated request is this hop's intent; the turn's
                    # original prompt is what it descends from. Both have to
                    # travel or the drift evaluator has only one of them and
                    # compares the hop against itself.
                    reva.seed_history(request)
                    _hop_token = reva.authorize_agent_sdk(
                        "supervisor", "admissions",
                        st.get("principal", "unknown"), request,
                        _endpoint_for(admissions_arn),
                        user_token=st.get("access_token", "") or st.get("user_token", ""),
                        txn_token=st.get("txn", ""),
                        thread_id=tid,
                    )
            except reva.PolicyDenied as d:
                return reva.deny_message(str(d), action="the Admissions Agent",
                                         verb="consulted",
                                         resource=entities.ID_BY_ROLE["admissions"])
            except reva.TokenRejected:
                return reva.token_message(action="the Admissions Agent", verb="consulted")
            except reva.PdpUnavailable as e:
                return reva.unavailable_message(str(e), action="the Admissions Agent",
                                                verb="consulted",
                                                timed_out=reva.timed_out(e))
            # Opened before the call, closed after, so a sibling
            # delegation authorized while this one is in flight sees
            # an exchange beside the hop rather than a hop alone.
            ex = reva.open_exchange("agent", request)
            reply = invoke_agent(admissions_arn, request,
                                st.get("session_id", "unknown"),
                                txn_token=_hop_token or st.get("txn", ""),
                                user_token=st.get("access_token", "") or st.get("user_token", ""),
                                principal=st.get("principal", ""),
                                session_messages=st.get("session_messages") or [],
                                # RESOLVED, not raw. See reva.resolved_session_start().
                                session_started_at=reva.resolved_session_start(),
                                turn=st.get("turn") or 1,
                                # Only to an agent that has a gate to satisfy.
                                # See entities.has_gated_tool().
                                hitl=(st.get("hitl")
                                      if entities.has_gated_tool("admissions") else None),
                                conversation=st.get("messages") or [],
                                hops=st.get("hops") or [],
                                thread_id=tid,
                                target_role="admissions")
            reva.close_exchange(ex, str(reply))
            return reply

        tools.append(consult_admissions_agent)
    else:
        logger.warning("HS_ADMISSIONS_ARN unset — admissions delegation disabled")

    return tools
