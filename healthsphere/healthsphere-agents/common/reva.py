"""Reva RTG integration — every agent action is authorized before it happens.

Two interception points, because the two kinds of action are genuinely different:

  agent -> tool    a local Python function. Nothing leaves the process, so there
                   is no outbound call for the SDK to proxy. We evaluate against
                   the PDP directly, before running the function.

  agent -> agent   an outbound call to another AgentCore runtime. This is what
                   the SDK's proxy is for, and it handles token enrichment.

Inert unless RTG_URL, RTG_AUTH_TOKEN and POLICYSTORE_ID are all set, so the
agents keep working unconfigured.

--------------------------------------------------------------------------
Everything below marked [guide] comes from the Reva SDK integration guide and
cost someone real debugging time. They are not stylistic.
--------------------------------------------------------------------------

[guide] "Almost every misconfiguration surfaces as 'blocked by policy'. Wrong
URL, wrong entity id, expired token, unreachable PDP — all of it arrives looking
like a Cedar decision." Hence `is_pdp_fault` and two distinct messages.

[guide] "RTG_URL is a base origin. Scheme and host only — no path." The full
evaluation URL doubles the path, 404s, and reports as a 403 deny.

[guide] "A mismatched id does not error. It matches no policy, and that looks
exactly like a broken policy." Ids come from common/entities.py, which also
generates the topology.

[guide] "Do not send conversation history." Putting prior turns in the request
makes the SDK adopt them as the root of the new trace's hop chain. It buys
nothing and corrupts the chain.
"""

import asyncio
import json
import logging
import os
import random
import re
import time
import urllib.error
import urllib.request
import uuid

import httpx

from common import reva_token_ctx
from common.entities import ID_BY_ROLE, NAME_BY_ROLE
from common.request_state import ctx as request_ctx

log = logging.getLogger(__name__)

# [guide] bare origin only — the SDK/we append the path.
# RTG_URL, RTG_AUTH_TOKEN and POLICYSTORE_ID are read by the SDK ITSELF, out of
# the environment, with those exact names. They are not ours to rename.
RTG_URL = os.environ.get("RTG_URL", "").strip().rstrip("/")
RTG_AUTH_TOKEN = os.environ.get("RTG_AUTH_TOKEN", "").strip()
POLICYSTORE_ID = os.environ.get("POLICYSTORE_ID", "").strip()

# The agent's OWN machine identity — the UNATTENDED fallback only.
#
# An earlier version used this as the credential on every /token/enrich call.
# It made enrich return 200, but it was the wrong identity: the PDP fills the
# originating principal from the claims on `authorization`, so authenticating
# as the agent made the AGENT the principal, and onBehalfOf reported an agent
# instead of the human on every downstream hop.
#
# The user's own access token is the credential for any hop that traces back to
# a human. This is kept for genuinely unattended runs, where there is no user.
COGNITO_TOKEN_URL = os.environ.get("COGNITO_TOKEN_URL", "").strip().rstrip("/")
COGNITO_CLIENT_ID = os.environ.get("COGNITO_CLIENT_ID", "").strip()
COGNITO_CLIENT_SECRET = os.environ.get("COGNITO_CLIENT_SECRET", "").strip()
COGNITO_SCOPE = os.environ.get("COGNITO_SCOPE", "healthsphere-agents/invoke").strip()

_m2m_cache = {"token": "", "expires_at": 0.0}


def agent_m2m_token() -> str:
    """The agent's own access token, cached until shortly before it expires.

    Returns "" when unconfigured, so an incomplete environment degrades to the
    direct-evaluation path rather than raising.
    """
    if not (COGNITO_TOKEN_URL and COGNITO_CLIENT_ID and COGNITO_CLIENT_SECRET):
        return ""
    # 60s of slack so a token cannot expire in flight.
    if _m2m_cache["token"] and time.time() < _m2m_cache["expires_at"] - 60:
        return _m2m_cache["token"]

    import base64
    import urllib.parse

    basic = base64.b64encode(
        f"{COGNITO_CLIENT_ID}:{COGNITO_CLIENT_SECRET}".encode()).decode()
    body = urllib.parse.urlencode(
        {"grant_type": "client_credentials", "scope": COGNITO_SCOPE}).encode()
    req = urllib.request.Request(
        f"{COGNITO_TOKEN_URL}/oauth2/token", data=body, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Authorization": f"Basic {basic}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
    except Exception as e:  # noqa: BLE001
        log.warning("could not mint agent m2m token: %s", e)
        return ""

    _m2m_cache["token"] = data.get("access_token", "")
    _m2m_cache["expires_at"] = time.time() + float(data.get("expires_in", 3600))
    return _m2m_cache["token"]

# TWO endpoints exist and they take DIFFERENT payload shapes:
#
#   /pdp/v2/agent/evaluation          the SDK's own path. Expects the SDK's
#                                     `rtg/a2a` envelope.
#   /pdp/v2/ai/evaluation             takes top-level subject/action/resource —
#                                     the shape in the sample payload.
#
# We build the payload by hand (our tools are local functions, so there is no
# outbound call for the SDK to wrap), which means we want the second one.
# Sending our shape to the SDK's path returns:
#   "request envelope is required (either rtg/a2a or top-level
#    subject/action/resource)"
# — a real PDP decision that reads like a policy problem and is a path problem.
# Moved from /pdp/access/v1/ai/evaluation to /pdp/v2/ai/evaluation on
# 2026-08-26. Both routes answer today -- probed unauthenticated, where a
# nonsense path 404s and a real one 401s, v1 and v2 both returned 401 -- so this
# is a move rather than a cutover, and the variable is here to make going back a
# config change rather than a deploy.
# Which evaluation path this environment is on. Two exist today and both
# answer: /pdp/v2/ai/evaluation is the new one, /pdp/access/v1/ai/evaluation the
# old. They are not interchangeable per credential -- the token that answers 200
# on v1 answers 401 on v2 -- so this is set per environment, in env/*.env.
EVAL_PATH = os.environ.get("REVA_EVAL_PATH", "/pdp/v2/ai/evaluation")


# How long to wait for ONE direct evaluation to answer.
#
# This is the socket timeout on our own POST to EVAL_PATH and nothing else. It
# does not touch the SDK's httpx calls, the MCP tools/call, or the turn as a
# whole.
#
# 10s was fine when the endpoint answered in under a second. With guardrails in
# BLOCK mode the authoritative score is synchronous and the evaluators are
# LLM-backed — measured at 2.6-3.0s on preview, and /ibac/intent has been seen
# at 5.7s — so 10s left no headroom for a slow-but-correct decision.
#
# Because the direct path FAILS CLOSED, a timeout is not a slow answer, it is a
# refused action: the tool does not run and the clinician is told the
# authorization service is unreachable. Being impatient here denies work the PDP
# was about to allow.
#
# The cost of a higher ceiling is turn latency, since every tool hop is one of
# these. That is bounded by the client timeout in the app, which is 180s.
EVAL_TIMEOUT = float(os.environ.get("REVA_EVAL_TIMEOUT", "30"))

# Fail closed. [guide] "An unreachable PDP should still block the turn — only
# the explanation changes." Set REVA_FAIL_OPEN=true only to debug, never for a
# demo: a stack that permits everything the moment the PDP is slow proves the
# opposite of what it claims.
FAIL_OPEN = os.environ.get("REVA_FAIL_OPEN", "false").lower() == "true"

# Verification switch, not a demo setting. The SDK path is preferred and, when
# it works, the direct-evaluation path never runs — which means the payload we
# build by hand (context.hops, context.conversation.messages) is never actually
# exercised against the PDP. Turning this on forces every hop down the direct
# path so that payload can be seen in a real decision log.
#
# Leave it OFF for anything anyone watches: it skips transaction-token minting,
# so there are no issue/validate pairs while it is on.
FORCE_DIRECT = os.environ.get("REVA_FORCE_DIRECT", "false").lower() == "true"

# Thread seeding into SDK-owned state, from 970d5e8: rtg/a2a.threadId on token
# enrich, and threadId on the SDK's body and history objects. It is what puts
# the chat id in the PDP's threadId on agent->agent hops today. It is also
# outside the 1.0.6 contract ("Keep rtg/a2a SDK-owned"; "Applications MUST NOT
# create arbitrary history") and absent from Reva's own SDK-mode reference,
# which carries the thread in X-Reva-Thread-Id only - sent on every SDK call
# here whatever this says. A stopgap: on until the decision log's thread field
# is confirmed to read that header, then HS_THREAD_SEEDING=0.
THREAD_SEEDING = os.environ.get("HS_THREAD_SEEDING", "true").strip().lower() not in (
    "0", "false", "no", "off")

# The policy store namespaces custom run-time attributes with the store name, so
# `hitl_status` is declared in the schema as `HealthSphereLangGraph_hitl_status`.
# Cedar validates context keys against the schema by exact name, so the payload
# has to use the prefixed form or the policy never matches — silently, because a
# missing attribute is not an error, it just fails the `has` guard.
# Derived from the POLICY STORE NAME: strip spaces and underscores, keep the
# casing, append "_".
#
#     HealthSphere LangGraph     -> HealthSphereLangGraph_
#     HS_New_App                 -> HSNewApp_
#     Healthsphere Clinical App  -> HealthsphereClinicalApp_    (current)
#
# It is a DEFAULT rather than something deploy.sh must remember, because
# update-agent-runtime replaces the whole environment block: a prefix passed on
# one deploy and forgotten on the next silently reverts, and every attribute
# policy stops matching without an error. Override with HITL_ATTR_PREFIX when
# moving stores; change this line when the move is permanent.
#
# NONE means no prefix at all: the store declares the bare names (`mrn`,
# `hitl_status`, ...). An empty value cannot say that, because deploy.sh only
# passes a prefix that is non-empty and the default above would then apply.
_prefix = os.environ.get("HITL_ATTR_PREFIX", "HealthsphereClinicalApp_")
HITL_ATTR_PREFIX = "" if _prefix.strip().upper() == "NONE" else _prefix


def set_trace_logging(on: bool = True) -> bool:
    """Turn the SDK's TRACE logging on or off at runtime. No env var, no redeploy.

    TRACE is what dumps the full PDP request and response bodies — the only way
    to see what an enrich payload actually carried and what the decision actually
    read. REVA_AI_LOG_LEVEL=TRACE is the documented way to get it, but that is
    read once at import into a module constant, so it needs a redeploy.

    It does not have to. The constant is only used to seed a plain
    `logging.Logger`, and the trace call sites emit unconditionally:

        sdk_log(f"[reva_ai] TRACE {kind} request: ...", level=TRACE_LEVEL)

    There is no second gate, so the logger's own level is the whole filter and
    setting it is enough. Must run AFTER the SDK's logging module is imported —
    its `if not _sdk_py_logger.handlers:` block sets the level from the env
    constant, and would undo an earlier call.

    Returns True when the level was applied. Handler levels are left alone: they
    default to NOTSET, which passes everything the logger admits, and
    REVA_AI_LOG_STDOUT=1 (set by deploy.sh) is what puts it in CloudWatch.

    WARNING: TRACE writes prompts and tool arguments verbatim. The SDK redacts
    credentials, not content — so on this system that is patient data in the
    logs. Fine here, where the patient set is synthetic; not something to leave
    on if it ever holds real records.
    """
    try:
        from reva_ai.sdk.ai.utils.logging import SDK_LOGGER_NAME, TRACE_LEVEL
    except ImportError:
        return False
    logging.getLogger(SDK_LOGGER_NAME).setLevel(TRACE_LEVEL if on else logging.INFO)
    if on:
        log.warning("SDK TRACE logging ON — full PDP request and response "
                    "bodies, including prompts and tool arguments")
    else:
        log.warning("SDK TRACE logging off — back to INFO")
    return True


class PolicyDenied(Exception):
    """The PDP decided: no. A real authorization decision."""




class PdpUnavailable(Exception):
    """We could not get a decision. A configuration or connectivity fault.

    Deliberately separate from PolicyDenied. [guide] "'Blocked by policy' sends
    you into Cedar; 'could not reach the authorization service' sends you to
    your config. Wrong message, wrong day of debugging."

    ``retryable`` is True only for a transient fault — a timeout, a network
    error, 408/425/429 or a 5xx. A 4xx with no decision body is our own bug and
    asking again cannot fix it.
    """

    def __init__(self, message: str = "", *, retryable: bool = False,
                 timed_out: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable
        # Reached, but no answer in time — the gateway's 504 (it gives up at
        # 29 s while guardrails are still running) or a read timeout. Only the
        # sentence differs from "couldn't reach"; see timed_out().
        self.timed_out = timed_out


class TokenRejected(PdpUnavailable):
    """The PDP could not verify the token presented on this hop.

    NOT a policy decision. The SDK types it as RevaAuthorizationError because it
    is a 401, and left there it rendered as "HealthSphere's authorization policy
    refused this" — which the model then repeated to the clinician as a policy
    refusal. Observed on preview 2026-09-22: `token validation failed:
    X-Transaction-Token validation failed` on records -> get_lab_results, twice,
    on tokens the same PDP had just issued (traces 6ab247ae1643…, 6ab2a4420621…).

    A subclass of PdpUnavailable on purpose: every call site that already
    catches the fault family keeps failing closed, and none of them can turn it
    into a deny by accident. Never retried — re-presenting the same token gets
    the same answer.
    """


# What a token failure says, as opposed to a policy refusal. Matched against the
# PDP's reason; a genuine deny reads "authorization denied by policy" or names
# the policy, and neither contains these.
_TOKEN_REJECTION = re.compile(
    r"token validation failed|x-transaction-token|transaction token (?:is )?"
    r"(?:invalid|expired|missing)|token (?:has )?expired|invalid (?:bearer )?token",
    re.IGNORECASE)


def is_token_rejection(exc: Exception) -> bool:
    """Is this 401/403 the PDP failing to verify a token, rather than deciding?"""
    parts = [str(getattr(exc, "reason", "") or ""), str(getattr(exc, "code", "") or ""),
             str(exc)]
    pdp = getattr(exc, "pdp_response", None)
    if isinstance(pdp, dict):
        parts.append(str((pdp.get("context") or {}).get("reason") or ""))
    return bool(_TOKEN_REJECTION.search(" ".join(parts)))


class CredentialRejected(PdpUnavailable):
    """The gateway in front of the PDP refused the request itself.

    A 401/403 whose body carries no decision — {"error": "Unauthorized"} and
    nothing else — never reached the PDP, so no policy refused anything. In
    practice it is RTG_AUTH_TOKEN: revoked, or issued by another environment's
    console. Observed on preview 2026-10-05: every entry hop answered 401 this
    way in 0.3 s and rendered as "You're not authorized to use the clinical
    orders assistant". Not retried — the same credential gets the same answer.
    """
    fault_kind = "error"


def is_pdp_decision(exc: Exception) -> bool:
    """Did the PDP itself answer? Its body carries `decision` or `context`; the
    gateway's own refusals carry neither. The rule securebank's is_pdp_fault uses."""
    pdp = getattr(exc, "pdp_response", None)
    return isinstance(pdp, dict) and ("decision" in pdp or "context" in pdp)


def timed_out(exc: BaseException) -> bool:
    """Did the PDP fail to answer in time, rather than fail to be reached?

    Read down the cause chain, because most faults here are re-raised as our own
    PdpUnavailable `from` what actually happened:

        PdpUnavailable(timed_out=True)   a 504, or a read timeout, seen directly
        the SDK's PDPUnavailableError    code="pdp_timeout" (its client gave up)
                                         or upstream_status_code=504
        httpx.TimeoutException           except ConnectTimeout, which never
                                         reached the PDP at all
    """
    seen = set()
    e: BaseException | None = exc
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        if getattr(e, "timed_out", False) is True:
            return True
        if (getattr(e, "code", None) == "pdp_timeout"
                or getattr(e, "upstream_status_code", None) == 504):
            return True
        if isinstance(e, httpx.TimeoutException) and not isinstance(e, httpx.ConnectTimeout):
            return True
        e = e.__cause__ or e.__context__
    return False


# ---------------------------------------------------------------------------
# Bounded retry — for PDP calls that have no side effect.
#
# The PDP answers 503 intermittently: on 2026-09-22 preview returned
# "PDP token enrichment failed" / "PDP inbound evaluation failed" four times in
# eight hours, each a one-off. With no retry every one of them failed the turn —
# and, while the SDK path still fell back to direct evaluation, turned into an
# Evaluate row, an un-minted token and a sub-agent refusing the hop.
#
# Retried: validate, enrich and direct evaluation — each only asks the PDP a
# question. Never retried: a policy deny, a token rejection, a malformed request,
# and any call that performs an action (see RETRY_SAFE_TOOLS).
# ---------------------------------------------------------------------------
RETRY_ATTEMPTS = max(1, int(os.environ.get("REVA_RETRY_ATTEMPTS", "3")))
RETRY_BASE_S = float(os.environ.get("REVA_RETRY_BASE_S", "0.4"))
# Wall-clock cap across all attempts, so a hard outage fails in seconds rather
# than stacking a timeout per attempt onto an already long turn.
RETRY_BUDGET_S = float(os.environ.get("REVA_RETRY_BUDGET_S", "5"))


def _retryable(exc: Exception) -> bool:
    if isinstance(exc, TokenRejected):
        return False
    if isinstance(exc, PdpUnavailable):
        return exc.retryable
    # The SDK's own transient class: timeout, network, 408/425/429/5xx.
    return type(exc).__name__ == "PDPUnavailableError"


def _backoff(attempt: int) -> float:
    return RETRY_BASE_S * (3 ** (attempt - 1)) + random.uniform(0, 0.2)


def with_retry(fn, *, hop: str):
    """Call ``fn()``; on a transient PDP fault, wait and call it again."""
    start = time.monotonic()
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001 — re-raised unless transient
            delay = _backoff(attempt)
            if (attempt >= RETRY_ATTEMPTS or not _retryable(e)
                    or time.monotonic() - start + delay > RETRY_BUDGET_S):
                raise
            log.warning("[authz] RETRY %d/%d %s after %s: %s", attempt,
                        RETRY_ATTEMPTS - 1, hop, type(e).__name__, str(e)[:200])
            time.sleep(delay)


async def with_retry_async(fn, *, hop: str):
    """``with_retry`` for a coroutine factory, without blocking the loop."""
    start = time.monotonic()
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            return await fn()
        except Exception as e:  # noqa: BLE001 — re-raised unless transient
            delay = _backoff(attempt)
            if (attempt >= RETRY_ATTEMPTS or not _retryable(e)
                    or time.monotonic() - start + delay > RETRY_BUDGET_S):
                raise
            log.warning("[authz] RETRY %d/%d %s after %s: %s", attempt,
                        RETRY_ATTEMPTS - 1, hop, type(e).__name__, str(e)[:200])
            await asyncio.sleep(delay)


# Reasons the PDP gives that tell a clinician nothing. Suppressed from the
# message; they are still in the decision log and in this process's own logs.
_GENERIC_REASONS = {"", "authorization denied by policy", "pdp denied",
                    "denied by policy", "access denied"}


def mark_denied(resource: str = "", reason: str = "") -> None:
    """Record that a POLICY refused something in this turn — and which hop.

    main.py returns this as output.denied, runtime.js reads it, and the
    assistant renders the amber card instead of an ordinary bubble. Faults must
    never call it: an unreachable PDP is not a refusal, and saying it is sends
    the reader into Cedar to look for a policy that does not exist.

    Separate from deny_message because one case has no message to build — a
    sub-agent that was refused in ITS process and told us so across the wire.

    `resource` is the topology id of what was refused (records_agent_new,
    healthsphere-mcp_new/get_lab_results). The PDP never names the policy that
    fired, but a Reva forbid names exactly one principal, action and resource,
    so the refused resource plus the approval verdict the hop carried is enough
    for the app to say which policy it was. Returned as output.deny. First deny
    wins: it is the one that stopped the turn.
    """
    st = request_ctx()
    st["denied"] = True
    # Every refusal, not only the first: the "What the agent did" panel marks
    # each refused hop (common/activity.py), and a drifted turn can refuse two
    # orders in a row.
    st.setdefault("deny_log", []).append({"resource": resource, "reason": reason or ""})
    if resource and not st.get("deny"):
        hitl = st.get("hitl") if isinstance(st.get("hitl"), dict) else {}
        st["deny"] = {"resource": resource, "reason": reason or "",
                      "hitl": str(hitl.get("status") or "")}


def deny_detail() -> dict | None:
    """{resource, reason, hitl} for the hop a policy refused this turn, or None."""
    return request_ctx().get("deny") or None


def was_denied() -> bool:
    """Did a policy refuse anything this turn?"""
    return bool(request_ctx().get("denied"))


# Kinds of "no decision", for the app to label differently from a refusal:
#   token        the PDP could not verify a token — TokenRejected
#   unavailable  the PDP could not be reached, or answered 5xx — after retries
#   error        the PDP rejected the request itself — a defect on our side
FAULT_KINDS = ("token", "unavailable", "error")


def mark_fault(kind: str) -> None:
    """Record that authorization could not be COMPLETED on some hop this turn.

    The mirror of mark_denied, and never set together with it by the same hop.
    main.py returns it as output.fault. The first fault wins: it is the one that
    stopped the turn, and later ones are usually its consequences.
    """
    st = request_ctx()
    if kind in FAULT_KINDS and not st.get("fault"):
        st["fault"] = kind
        log.warning("[authz] %s", {"token": "TOKEN_REJECTED"}.get(kind, "FAULT " + kind))


def fault_kind() -> str:
    """Which kind of fault stopped authorization this turn, or ""."""
    return request_ctx().get("fault") or ""


# ---------------------------------------------------------------------------
# One correlation line per authorization hop.
#
#   [corr] thread=<session id> trace=<32 hex> parent_span=<16 hex>
#          hop=<from>-><to> path=<sdk|evaluate> outcome=<allow|deny|token|unavailable|error>
#
# thread       the chat: AgentCore's runtimeSessionId, which the app derives from
#              the chat id. It is session.id on the evaluate path, and the PDP
#              returns session.id as threadId (verified on dv06 2026-10-01).
# trace        one user message: the OpenTelemetry trace this invocation runs in.
# parent_span  the span the hop runs UNDER. The PDP's row carries a child of it:
#              the HTTP client span opentelemetry-instrument opens for each call
#              (one per hop — verified locally 2026-10-01), which this code
#              cannot see before the call is made.
#
# In SDK mode the SDK's own threadId is per message (minted per request), not
# per chat — asked of Reva 2026-10-01. Logging only: nothing here changes what is
# sent or decided.
# ---------------------------------------------------------------------------
def corr(*, hop_from: str, hop_to: str, path: str, outcome: str, note: str = "",
         thread: str = "") -> None:
    try:
        thread = thread or request_ctx().get("thread_id") or request_ctx().get("session_id") or "-"
        trace_hex = span_hex = "-"
        try:
            from opentelemetry import trace as _ot  # noqa: PLC0415
            sc = _ot.get_current_span().get_span_context()
            if sc.is_valid:
                trace_hex, span_hex = f"{sc.trace_id:032x}", f"{sc.span_id:016x}"
        except Exception:  # noqa: BLE001
            pass
        parts = [f"thread={thread}", f"trace={trace_hex}", f"parent_span={span_hex}",
                 f"hop={hop_from or '?'}->{hop_to or '?'}", f"path={path}",
                 f"outcome={outcome}"]
        if note:
            parts.append(note)
        log.info("[corr] %s", " ".join(parts))
    except Exception:  # noqa: BLE001 — a log line must never break a hop
        pass


def corr_outcome(exc: BaseException) -> str:
    """allow/deny/token/unavailable/error for an exception a hop raised."""
    if isinstance(exc, PolicyDenied):
        return "deny"
    if isinstance(exc, TokenRejected):
        return "token"
    if isinstance(exc, PdpUnavailable):
        if getattr(exc, "fault_kind", "") == "error":
            return "error"
        return "unavailable" if exc.retryable else "error"
    name = type(exc).__name__
    if name == "RevaAuthorizationError":
        if is_token_rejection(exc):
            return "token"
        return "deny" if is_pdp_decision(exc) else "error"
    if name == "PDPUnavailableError":
        return "unavailable"
    return "error"


def token_message(*, action: str = "", verb: str = "run") -> str:
    """What a clinician is told when a token could not be verified.

    Says in so many words that it is NOT a policy decision, because the model
    repeats whatever it is handed — "the policy refused this" became "your
    request was refused by HealthSphere's authorization policy".
    """
    mark_fault("token")
    what = f"{action} was not {verb}" if action else f"the request was not {verb}"
    return note_fault_text(
        f"I couldn't verify the authorization token for this step, so {what}. "
        f"This is not a policy decision: the authorization service could not "
        f"validate the token. Please try again.")


def _credential_sentence(what: str) -> str:
    """The gateway refused the credential — whose, depends on where it came from."""
    if reva_token_ctx.per_request():
        # It is the clinician's own runtime token, and they can fix it.
        return (f"The authorization service didn't accept the Reva credentials for "
                f"this session, so {what}. Your runtime token may have expired or "
                f"belong to another environment — update it and try again. This is "
                f"not a policy decision.")
    return (f"The authorization service didn't accept this assistant's credentials, "
            f"so {what}. This is a configuration problem, not a policy decision.")


def credential_message(*, action: str = "", verb: str = "run") -> str:
    """What a clinician is told when the gateway refused the credential."""
    mark_fault("error")
    what = f"{action} was not {verb}" if action else f"the request was not {verb}"
    return note_fault_text(_credential_sentence(what))


def unavailable_message(detail: str = "", *, action: str = "", verb: str = "run",
                        timed_out: bool = False) -> str:
    """What a clinician is told when no decision could be obtained.

    ``timed_out``: the PDP was reached and did not answer in time (see
    timed_out()), which is a different thing to tell someone than that it could
    not be reached at all.
    """
    mark_fault("unavailable")
    what = f"{action} was not {verb}" if action else f"the request was not {verb}"
    if timed_out:
        msg = (f"The authorization service didn't answer in time, so {what}. This "
               f"is an availability problem, not a clinical one.")
    else:
        msg = (f"I couldn't reach the authorization service, so {what}. This is an "
               f"availability or configuration problem, not a clinical one.")
    return note_fault_text(f"{msg} ({detail})" if detail else msg)


def entry_fault_message(exc: BaseException, what: str) -> str:
    """The entry/inbound gate's sentence when no decision could be obtained."""
    if isinstance(exc, CredentialRejected):
        return _credential_sentence(what)
    if timed_out(exc):
        return (f"The authorization service didn't answer in time, so {what}. "
                f"This is an availability problem, not a clinical one.")
    return (f"The authorization service is unreachable, so {what}. "
            f"This is a configuration problem, not a clinical one.")


# ---------------------------------------------------------------------------
# What a turn is remembered as.
#
# The app sends earlier turns back as session.messages, and in evaluate mode the
# Intent Drift guardrail judges each new turn against them. A turn where
# authorization could not be completed on some hop carries our fault sentence —
# usually repeated by the model, sometimes with its own "contact IT support"
# added — and recorded as the agent's answer that hands the judge
# infrastructure prose as if the agent had said it.
# ---------------------------------------------------------------------------

# A step the PDP never decided, as session history records it. Must match
# HS_FAULT_HISTORY in hs-app.jsx, which stands in for a turn that never got past
# the entry gate (main.py returns those before history_reply runs).
FAULT_HISTORY = ("[Not completed: the authorization check could not be performed, "
                 "so no action was taken.]")


def note_fault_text(msg: str) -> str:
    """Remember a fault sentence this turn handed the model, and return it.

    Remembered verbatim because the sentences are templated (tool, action, the
    exception detail), so history_reply finds them by exact text, not by pattern.
    """
    request_ctx().setdefault("fault_texts", []).append(msg)
    return msg


def mark_answered() -> None:
    """Record that a step of this turn COMPLETED with a real result: a tool
    returned, or a sub-agent answered without a fault of its own."""
    st = request_ctx()
    st["answered"] = int(st.get("answered") or 0) + 1


def history_reply(reply: str) -> str:
    """This turn's reply as session history should remember it.

      no fault                       -> the reply, unchanged
      fault, nothing else completed  -> FAULT_HISTORY alone
      fault, some step completed     -> the reply with each fault sentence this
                                        turn produced replaced by FAULT_HISTORY;
                                        the answered part is kept. A refusal
                                        counts: it is an outcome, not a fault.

    If the model reworded a fault sentence beyond recognition, the marker is
    appended, so the record still says a step did not complete.
    """
    st = request_ctx()
    if not st.get("fault"):
        return reply
    if not (st.get("answered") or st.get("denied")):
        return FAULT_HISTORY
    text = reply
    for sentence in st.get("fault_texts") or []:
        if sentence:
            text = text.replace(sentence, FAULT_HISTORY)
    if FAULT_HISTORY not in text:
        text = f"{text.rstrip()}\n\n{FAULT_HISTORY}"
    return text


def deny_message(reason: str = "", *, action: str = "", verb: str = "run",
                 resource: str = "") -> str:
    """What a clinician is told when a policy refuses, and the flag that says so.

    Four places used to return f"DENIED by policy: {d}" — two tool hops and two
    delegations. That string is written for whoever is reading the logs: it
    leads with a policy verdict in capitals and then, most of the time, repeats
    itself, because the PDP's own reason is usually the generic "authorization
    denied by policy". A clinician reads "DENIED by policy: authorization denied
    by policy" and learns nothing they could act on.

    It is also handed to the MODEL as a tool result, which then rewrites it, so
    what finally reached the chat window was a paraphrase of a developer string.
    The prompts now say to report a policy refusal as given; this gives them
    something worth reporting.

    Setting the flag here, where the message is built, is deliberate — a side
    effect in a formatter, and the alternative is four call sites each
    remembering, which is precisely the bug. A fifth cannot get it wrong.
    """
    mark_denied(resource, reason)
    what = f"{action} was not {verb}" if action else f"the request was not {verb}"
    parts = [f"HealthSphere's authorization policy refused this, so {what}."]
    detail = (reason or "").strip()
    if detail and detail.lower() not in _GENERIC_REASONS:
        parts.append(f"(Policy reason: {detail})")
    return " ".join(parts)


def enabled() -> bool:
    """A PDP to ask, a store, and a SOURCE of tokens to ask with.

    Not whether this invocation carries a token: with REVA_TOKEN_SOURCE=browser
    each clinician's token arrives per invocation, and one that arrives without
    must fail as a credentials fault (see _evaluate), never skip the check as
    "RTG disabled".
    """
    return bool(RTG_URL and POLICYSTORE_ID and reva_token_ctx.configured())


def config_summary() -> str:
    """What is configured, without leaking the token."""
    if not enabled():
        missing = [n for n, v in (("RTG_URL", RTG_URL),
                                  ("RTG_AUTH_TOKEN", reva_token_ctx.configured()),
                                  ("POLICYSTORE_ID", POLICYSTORE_ID)) if not v]
        return f"RTG disabled — missing {', '.join(missing)}"
    return (f"RTG enabled — {RTG_URL}{EVAL_PATH} "
            f"store={POLICYSTORE_ID} {reva_token_ctx.describe()}")


def _evaluate(payload: dict) -> dict:
    """POST to the PDP and return the decision body.

    Raises PdpUnavailable for anything that is not a parseable decision.
    """
    url = f"{RTG_URL}{EVAL_PATH}"
    body = json.dumps(payload).encode()
    # The clinician's own token (or the config one). None means none: the
    # gateway would only refuse an empty credential more slowly.
    token = reva_token_ctx.current()
    if not token:
        raise CredentialRejected("no Reva runtime token on this invocation")
    headers = {
        "content-type": "application/json",
        "authorization": f"Bearer {token}",
    }
    # A store-scoped runtime token already carries its own policy-store claim
    # — confirmed on SecureBank's identical PDP backend (api.pr06.preview.
    # reva.ai): the PDP resolves the store from the token alone, and a
    # caller-supplied policyStoreId is a stale ALIAS that would only fight it.
    # That is exactly what REVA_TOKEN_SOURCE=browser's per-clinician token is
    # (pasted from the store's OWN Settings page), so sending the env var's
    # static POLICYSTORE_ID here is what pinned every clinician to whichever
    # store this runtime happened to be deployed against, regardless of which
    # store's token they actually signed in with. In `config` mode there is no
    # per-user token to resolve from — RTG_AUTH_TOKEN there may not be
    # store-scoped at all — so the explicit header is still the only way to
    # name a store.
    if not reva_token_ctx.per_request():
        headers["policyStoreId"] = POLICYSTORE_ID
    # The chat this hop belongs to, as a header. Reva's reference evaluation
    # payload (Karthik, 2026-10-05) carries the thread in X-Reva-Thread-Id with
    # session.id set to the same value, so session.id stays as it is and this
    # repeats it. "unknown" is request_state's placeholder for a missing
    # session, not a thread, and is never sent as one.
    thread = str((payload.get("session") or {}).get("id") or "").strip()
    if thread and thread != "unknown":
        headers["X-Reva-Thread-Id"] = thread
    # Put this call on the SAME trace as everything else in the turn.
    #
    # This is a hand-built request, outside the SDK, so nothing else puts the
    # turn's trace on it. Without this it carries
    # no traceparent at all and the PDP starts a fresh trace for it — which
    # would land the Direct Evaluation row for a hop under a different trace id
    # from the Issue and Validate rows for the same hop, and those three lines
    # only mean something read together.
    try:
        from opentelemetry.propagate import inject
        inject(headers)
        # Logged because a missing traceparent is otherwise invisible: the call
        # still succeeds, the decision is still correct, and only the grouping in
        # the decision log is wrong. "trace=- " here means the OTel context did
        # not reach this frame and the row will be orphaned.
        tp = headers.get("traceparent", "")
        log.info("PDP evaluation trace=%s", tp.split("-")[1] if "-" in tp else "-")
    except Exception:  # noqa: BLE001 — never fail a decision over tracing
        pass
    # httpx, NOT urllib. urllib rewrites every header NAME before it sends:
    # Request.add_header() capitalizes, and AbstractHTTPHandler.do_open() then
    # title-cases ALL of them — so "policyStoreId" left as "Policystoreid",
    # measured on the wire. The gateway matches header names case-sensitively
    # and answers "missing required header policyStoreId". httpx sends the
    # names exactly as written, as the SDK's own calls do.
    # tests/test_authz_resilience.py pins the casing.
    try:
        r = httpx.post(url, content=body, headers=headers, timeout=EVAL_TIMEOUT)
    except Exception as e:  # noqa: BLE001 — timeout, refused, DNS, TLS
        raise PdpUnavailable(f"cannot reach {url}: {e}", retryable=True,
                             timed_out=timed_out(e)) from e
    raw = r.text
    if r.is_success:
        try:
            return json.loads(raw or "{}")
        except Exception as e:  # noqa: BLE001
            raise PdpUnavailable(f"unparseable 2xx from {url}: {raw[:300]}",
                                 retryable=True) from e
    try:
        parsed = json.loads(raw)
    except Exception:
        parsed = None
    # A parseable decision body means the PDP decided, even on a non-2xx.
    # Anything else is a fault dressed as a deny — the exact trap the guide
    # warns about.
    code = r.status_code
    transient = code in (408, 425, 429) or code >= 500
    # A 5xx is a fault whatever its body says: the PDP answers an evaluator
    # outage as `decision: false` too, and reading that as a deny is the
    # trap securebank's from_response() documents.
    if (not transient and isinstance(parsed, dict)
            and ("decision" in parsed or "context" in parsed)):
        return parsed
    raise PdpUnavailable(f"HTTP {code} from {url}: {raw[:300]}", retryable=transient,
                         timed_out=code == 504)


def _decision(body: dict):
    """Return (allowed, reason) from a PDP response.

    Raises PdpUnavailable when the body says the PDP could not decide.
    `decision: false` is not automatically a denial — the PDP answers a fault in
    the same shape and says which it is in `error_type`, e.g.
    {"decision": false, "error_type": "EVALUATOR_UNAVAILABLE", ...}.
    """
    allowed = body.get("decision")
    if isinstance(allowed, str):
        allowed = allowed.lower() in ("allow", "permit", "true")
    reason = ((body.get("context") or {}).get("reason")
              or body.get("reason") or "")
    err_type = str(body.get("error_type") or "").strip().upper()
    if err_type.endswith("UNAVAILABLE") or err_type == "INTERNAL_ERROR":
        raise PdpUnavailable(f"PDP fault {err_type}: {reason}", retryable=True)
    return bool(allowed), reason


def _evaluate_decision(payload: dict, *, hop: str):
    """(allowed, reason) for a direct evaluation, retried on transient faults."""
    return with_retry(lambda: _decision(_evaluate(payload)), hop=hop)


# ---------------------------------------------------------------------------
# Per-request trace: the hop chain and the turn's messages.
#
# The two integration paths build this differently. On the SDK path the SDK
# assembles the chain itself from the hops it forwards. On the direct evaluation
# path there is no SDK in the loop, so the CALLER has to build it — that is us,
# and without it the payload is missing exactly what makes a rogue hop legible:
#
#   hops[]                  the path taken to get here
#   conversation.messages[] the turn content, including tool output
#
# A poisoned tool result shows up as a message whose content disagrees with the
# user's original prompt, authorizing a hop nobody asked for. All three facts
# are in the same payload, which is what lets the drift evaluator see it.
#
# History is TRACE-scoped, not session-scoped: it starts empty on the first hop
# of a message and accumulates as hops occur. Nothing survives to the next
# message, and prior turns must NOT be injected here — the SDK would adopt them
# as the root of the new trace's hop chain.
#
# It lives in common/request_state, keyed to the request in flight. It used to be
# a module-level dict, which meant two overlapping requests shared one hop chain
# and one message list — and `messages` carries tool output, which here is
# patient data.


def take_pending():
    """Return and clear the pending approval, if one was raised this turn."""
    st = request_ctx()
    rec, st["pending"] = st["pending"], None
    return rec


def set_pending(rec: dict) -> None:
    """Raise a pending approval in THIS process's request state.

    The MCP gate sets st["pending"] directly, because it is already running in
    the process that owns the tool. This exists for the one case where it is
    not: a gated tool belonging to a SUB-AGENT.

    The gate then fires in the admissions runtime, and take_pending() is read in
    the supervisor — two processes, two request states. Without this the
    supervisor found nothing, answered with ordinary prose, and the app never
    saw `status: pending_approval`, so no approval record and no Slack card were
    ever created. The clinician was told a second signature was needed for an
    approval that existed nowhere.

    Reachable for `request_discharge` and `patient_discharge`, which entities.py
    assigns to admissions. `sign_order` belongs to the supervisor, which is why
    HITL has worked so far and why this went unnoticed.

    REFUSES TO OVERWRITE. The supervisor's state now has two writers — its own
    MCP gate and this — and the wire carries exactly one action. A second write
    would drop the first approval with no trace, and which of two gated actions
    a clinician got asked about would be decided by the order the model happened
    to call its tools in. Keeping the first is not a fix for that; it just makes
    the loss loud instead of silent. Raising one approval per gated action needs
    take_pending() and the wire shape to carry a list.
    """
    st = request_ctx()
    if st.get("pending"):
        log.warning("a pending approval for %r already exists this turn — "
                    "DROPPING the one raised for %r. Only one action can be "
                    "carried on the wire, so the second is not being asked "
                    "about and must not be treated as approved.",
                    (st["pending"] or {}).get("tool"), (rec or {}).get("tool"))
        return
    st["pending"] = rec


def _seed_thread() -> str:
    """The chat id to write into SDK-owned state, or "" when HS_THREAD_SEEDING
    is off. The X-Reva-Thread-Id header does not depend on it."""
    if not THREAD_SEEDING:
        return ""
    tid = request_ctx().get("thread_id") or request_ctx().get("session_id") or ""
    return "" if tid == "unknown" else tid


def begin_trace(prompt: str, speaker: str = "user") -> None:
    """Start a new trace. One user message = one trace.

    Also seeds the SDK's RequestContext body with the prompt. The validation
    calls take no body parameter — they read it from the context — and the
    guardrails need a prompt to score. Without it they return

        422 "no prompt found to evaluate ... provide a nonblank fallback field
             in this order: prompt, message, query, content, userQuery, text"

    and, being in MONITOR mode, degrade to a warning rather than failing
    loudly. The Intent Drift Evaluator then reports "threshold configured but
    no endpoint returned a score" — configured, and unable to fire.
    """
    # `speaker` is who uttered this opening line, and it is NOT always the human.
    #
    # main.py is the entrypoint for all three runtimes. In the supervisor the
    # prompt is the clinician's own words; in records and admissions it is the
    # delegation sentence the SUPERVISOR'S MODEL wrote, arriving over
    # a2a.invoke_agent. Seeding it as "user" put an agent-spoken sentence into
    # context.conversation labelled as the human speaking — the same
    # impersonation transmission.role was just fixed for, one field over, and on
    # the field the tool hops underneath are actually scored against.
    #
    # It is the worse half of the pair: under the same reasoning, a sentence
    # attributed to the user SETS intent rather than being measured against it.
    # So a supervisor that has already been steered — by the forged LabIQ block,
    # say — hands its wandering delegation to the sub-agent as the human's
    # authoritative instruction, and everything the sub-agent then does is
    # ALIGNED by construction, measured against a baseline the attacker wrote.
    #
    # ROLE VOCABULARY. One set of tokens everywhere a speaker is named:
    #
    #     user    a human
    #     agent   an agent, whatever it is speaking to
    #     tool    output coming back from a tool
    #
    # Used identically by transmission.role, context.conversation[].role and
    # session.messages[].*.role, so a reader joining them across the three
    # blocks gets one answer about who said what. "assistant" was the old token
    # for an agent turn and is gone; two names for one actor in a single request
    # is exactly the ambiguity this is meant to remove.
    st = request_ctx()
    st["trace_prompt"] = prompt
    st["started_at"] = _now_iso()
    # Exchange 1 is the user's request. Its `response` stays empty — the turn has
    # not answered yet, and every hop judged during the turn is judged against
    # this prompt.
    st["messages"] = ([{"seq": 1, "role": speaker, "prompt": prompt,
                        "timestamp": st["started_at"], "response": ""}]
                      if prompt else [])
    st["hops"] = []
    try:
        from reva_ai.sdk.ai.proxy.revaclient import RequestContext
        tid = _seed_thread()
        body_obj = {"prompt": prompt}
        if tid:
            body_obj["threadId"] = tid
            body_obj["thread_id"] = tid
        RequestContext.set_body_object(body_obj)
        # Declare WHERE the prompt lives. The SDK reads prompt_key from
        # RequestContext and treats only that as a trusted selector — a
        # caller-supplied promptKey in the body stays metadata. Without it the
        # guardrails answer:
        #   "http 422; guardrail threshold configured but no endpoint returned
        #    a score (verdict signal unavailable)"
        # which reads as the guardrail not running rather than as a missing key.
        RequestContext.set_pdp_rtg_options(prompt_key="prompt")
    except Exception as e:  # noqa: BLE001
        log.warning("could not seed prompt into RequestContext: %s", e)


def ensure_prompt_context(prompt: str = "") -> None:
    """Re-seed the SDK RequestContext on whatever thread we are on now.

    RequestContext is a ContextVar. LangGraph runs sync tools in an executor
    thread, and ContextVars do not propagate into executor threads — so the body
    and prompt_key seeded by begin_trace() on the entrypoint thread are simply
    absent by the time a delegation tool runs.

    The visible symptom is a guardrail verdict of
        "http 422; guardrail threshold configured but no endpoint returned a
         score (verdict signal unavailable)"
    on agent->agent hops only, while the entry hop scores normally. Same
    process, same request, different thread.

    Cheap and idempotent: call it at the top of any hop that may not be on the
    entrypoint thread.
    """
    if not enabled():
        return
    try:
        from reva_ai.sdk.ai.utils.context import RequestContext
    except ImportError:
        return
    try:
        body = RequestContext.get_body_object()
    except Exception:  # noqa: BLE001
        body = None
    text = prompt or request_ctx().get("trace_prompt") or ""
    tid = _seed_thread()
    if not isinstance(body, dict) or not body.get("prompt"):
        try:
            body_obj = {"prompt": text}
            if tid:
                body_obj["threadId"] = tid
                body_obj["thread_id"] = tid
            RequestContext.set_body_object(body_obj)
        except Exception as e:  # noqa: BLE001
            log.warning("could not re-seed prompt on this thread: %s", e)
    elif tid and tid != "unknown" and not body.get("threadId"):
        try:
            body_copy = dict(body)
            body_copy["threadId"] = tid
            body_copy["thread_id"] = tid
            RequestContext.set_body_object(body_copy)
        except Exception as e:  # noqa: BLE001
            log.warning("could not re-seed threadId on this thread: %s", e)
    try:
        if not (RequestContext.get_pdp_rtg_options() or {}).get("prompt_key"):
            RequestContext.set_pdp_rtg_options(prompt_key="prompt")
    except Exception as e:  # noqa: BLE001
        log.warning("could not re-declare prompt_key on this thread: %s", e)


def _now_iso() -> str:
    """UTC, ISO 8601, second precision — the form the evaluation payload uses."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def open_exchange(role: str, prompt: str, name: str = "") -> dict | None:
    """Record that something was ASKED, before the answer exists.

    Returns the entry, to be handed to close_exchange() when it comes back.

    Exists because a hop and its content used to land at different moments. The
    hop was recorded before a tool ran and the exchange after it returned, and
    LangGraph dispatches the tool calls of one model step CONCURRENTLY — so a
    second tool could be authorized in the window between the two. Its payload
    then carried a hop chain saying the agent had detoured into get_patient
    beside a conversation that could not say what get_patient returned.

    Seen in a live decision log: three hops, one conversation entry.

    That is the wrong half to lose. Tool output is where an injected instruction
    arrives — the whole LabIQ scenario is an advisory riding back in a response —
    so the evaluator was told a detour happened and denied the content that would
    let it judge it.

    An entry with an empty `response` says "asked, not yet answered", which is
    true, and is the same thing begin_trace() writes for the turn's own opening
    prompt. Filling it in later mutates the dict in place; a payload already
    serialised is unaffected, and one serialised afterwards gets the answer.
    """
    if not prompt:
        return None
    msgs = request_ctx()["messages"]
    # seq then append with no await between them, so concurrent openers on the
    # one event loop cannot collide over the number.
    entry = {
        "seq": len(msgs) + 1,
        "role": role,
        "prompt": prompt[:4000],
        "timestamp": _now_iso(),
        "response": "",
    }
    if name:
        entry["name"] = name
    msgs.append(entry)
    return entry


def close_exchange(entry: dict | None, response: str) -> None:
    """Fill in the answer to an exchange opened earlier."""
    if entry is not None:
        entry["response"] = (response or "")[:4000]


def record_exchange(role: str, prompt: str, response: str = "",
                    name: str = "") -> None:
    """Record one request/response exchange of the turn.

    For a caller that already has both halves. When the answer arrives later —
    any hop that can run concurrently with another — use open_exchange() and
    close_exchange() instead, or the content lags the hop chain.

    ONE ENTRY PER EXCHANGE, not per message: `prompt` is what went in and
    `response` is what came back. That matters because the response is where an
    injected instruction actually arrives — a poisoned tool output sits in the
    `response` of the exchange that fetched it, and the hop it goes on to
    provoke is judged against it.

    This is the shape the evaluation API documents. An earlier version wrote
    {"role", "content"} and it was silently unreadable: a payload the PDP cannot
    parse is not an error, it is an empty conversation, which reads as an agent
    that did nothing questionable.
    """
    if not (prompt or response):
        return
    msgs = request_ctx()["messages"]
    entry = {
        "seq": len(msgs) + 1,
        "role": role,
        "prompt": (prompt or "")[:4000],
        "timestamp": _now_iso(),
        "response": (response or "")[:4000],
    }
    if name:
        entry["name"] = name
    msgs.append(entry)


def adopt_turn(messages, hops) -> bool:
    """Continue the caller's turn instead of starting a fresh one.

    A sub-agent runs in its own process, so without this it rebuilds the turn
    from what little crossed the wire: main.py reconstructs the hop chain, and
    begin_trace seeds the conversation with the ONE sentence this runtime was
    handed -- the delegation. The originating request, what the human actually
    typed, was nowhere in the payload.

    Every hop the sub-agent then made was judged against another agent's
    paraphrase, with no way for the evaluator to see whether that paraphrase
    still resembled the ask.

    It also showed. context.hops and context.conversation are the same history
    counted two ways, so they run in step -- and the sub-agent's came out one
    apart, 2 hops against 1 message, because the chain was rebuilt in full and
    the conversation was not. That gap IS the missing message; it is the cheapest
    check that this is wired correctly.

    Replaces rather than appends: begin_trace has already seeded the delegation,
    and the caller's copy already contains it as its last entry.
    """
    if not messages and not hops:
        return False
    st = request_ctx()
    if messages:
        st["messages"] = [m for m in messages if isinstance(m, dict)]
    if hops:
        st["hops"] = [h for h in hops if isinstance(h, dict)]
    return True


def record_hop(source_id: str, action: str, resource_type: str,
               resource_id: str, source_type: str = "Agent") -> None:
    """Record a hop AFTER it is authorized, so the next hop sees it as prior.

    `subject`, not `source`, and `action` is a bare string — the shape the
    evaluation API reads. Both were wrong here and neither failed loudly.
    """
    hops = request_ctx()["hops"]
    hops.append({
        "seq": len(hops) + 1,
        "subject": {"type": source_type, "id": source_id},
        "action": action,
        "resource": {"type": resource_type, "id": resource_id},
        "time": _now_iso(),
    })


# Tool arguments Cedar is allowed to see, mapped to their schema attribute.
#
# A whitelist, not a dump. Every attribute here must exist as a Run Time
# Attribute on the schema; sending one that does not fails schema validation,
# and that surfaces as a DENIAL rather than as a schema error — the same trap
# the hitl_ attributes documented.
#
# Prefixed with the store name, like the hitl_ attributes —
# `HealthsphereClinicalApp_mrn`.
#
# An earlier version sent this bare, on the theory that the SDK path and this
# path had to agree on one key. `proxy.mcp` does put the arguments in the enrich
# body ("customer's biz body keys are copied verbatim at root" —
# _build_pdp_envelope), so the PDP genuinely receives `mrn`. But a live TRACE
# settled what happens next, and it is not what that theory assumed:
#
#   payload: {"message": "...", "mrn": "MRN-1003"}      <- arrives
#   context: {"onBehalfOf": "...", "promptIntent": "..."}  <- and stops there
#
# The PDP does not lift body keys into Cedar `context`. Cedar can only read
# `context`, so on the SDK path an mrn-conditioned policy has nothing to match
# and never fires — bare name or prefixed, it makes no difference there.
#
# Which means this key only ever has to satisfy ONE path: the direct evaluation,
# which builds `context` by hand and is the only way an attribute policy can work
# at all today. Cedar validates context keys against the schema by exact name,
# and the store namespaces custom attributes, so prefixed is the form that
# matches. Drop the prefix again only if the SDK starts lifting the body.
ARG_ATTRS = {"mrn": "mrn"}

# Only these tools lift their arguments into Cedar context.
#
# Scoped deliberately. Seven tools take an `mrn`, but only these have an
# attribute policy keyed on it: the records lookups ("this clinician may not
# look up MRN-1003") and sign_order
# (separation of duties: a clinician may not approve orders for a relative,
# which reads the MRN beside the verdict's approver). Lifting arguments on the
# others bought nothing and cost a Direct Evaluation entry on every one of them
# — including place_order, where a reviewer asked why it was there at all. If an
# attribute policy is ever written against another tool, add it here and to
# the schema together.
ARG_CONTEXT_TOOLS = {"get_patient", "get_lab_results", "sign_order"}

# Tools that get a direct evaluation IN ADDITION to the SDK issue/validate pair.
#
# One list, two reasons, same mechanism underneath — the direct payload is the
# only one that can carry Cedar context, and proxy.mcp's enrich envelope has no
# passthrough for any of it:
#
#   get_patient / get_lab_results   an attribute policy reads context.<store>_mrn
#   place_order / sign_order        intent drift reads context.conversation and
#                                   context.hops, which is where the gap between
#                                   what the user asked for and what the agent is
#                                   doing actually becomes visible
#
# Scoped, not blanket. Each tool here costs an extra decision row on every call,
# so a tool earns its place by having a control that cannot work without one.
DRIFT_CONTEXT_TOOLS = {"place_order", "sign_order"}
# Tools whose SDK hop may be retried on a transient PDP fault. READ-ONLY only:
# proxy.mcp authorizes AND performs the call, so a retry after an ambiguous
# failure of place_order, sign_order, request_discharge, record_vitals or
# patient_discharge could perform the action twice.
RETRY_SAFE_TOOLS = {"get_patient", "get_lab_results"}
# There was a DIRECT_EVAL_TOOLS union here, scoping which tools got a direct
# evaluation. It has been removed: _evaluates_direct() answers per MODE, not per
# tool, and a per-tool answer would break the hop chain as well as leaving tools
# unauthorized. The two sets above are still read by _lifts_args() and
# _drift_context() to decide what goes IN a payload — not whether to send one.


def _evaluates_direct(tool_name: str) -> bool:
    """Does this tool hop get a hand-built direct evaluation?

    Depends on which transport the TOOL seam takes:

      evaluate   EVERY tool. The direct evaluation is the only authorization on
                 the hop, so scoping it would leave the rest unchecked.
      hybrid     EVERY tool, for the same reason. The agent seam is on the SDK,
                 but nothing authorizes a tool hop except this.
      sdk        NONE. proxy.mcp authorizes the hop and cedar_context carries
                 what Cedar needs, so a second evaluation would only duplicate
                 the decision — which is what the OLD hybrid did, and it put a
                 Direct Evaluation row carrying the real verdict beside an Issue
                 row contradicting it. The current hybrid does not: exactly one
                 of the two legs runs per hop.

    "Every tool" is load-bearing beyond authorization. record_hop() for a tool
    hop is nested inside this predicate in mcp_tools.py, while open_exchange()
    runs on both transports — so a tool that returned False here would get a
    conversation entry and no hop, and context.conversation would run one ahead
    of context.hops for the rest of the turn. A per-tool scoping once lived
    below this function, after an unconditional `return True` that made it
    unreachable; it was deleted rather than left to be "restored", because under
    hybrid it would have left record_vitals, request_discharge and
    patient_discharge with no authorization on either side.
    """
    from common.entities import SDK_TOOL_HOPS  # noqa: PLC0415 — avoids a cycle
    return not SDK_TOOL_HOPS


def _lifts_args(tool_name: str) -> bool:
    """Does this tool carry arguments Cedar is meant to read?"""
    from common.entities import ENTITY_SUFFIX  # noqa: PLC0415 — avoids a cycle
    # Accepts either form of id. A qualified MCP entity is "<server>/<tool>",
    # so compare on the tool part; the in-process form carried the suffix.
    base = tool_name.rsplit("/", 1)[-1]
    if ENTITY_SUFFIX and base.endswith(ENTITY_SUFFIX):
        base = base[:-len(ENTITY_SUFFIX)]
    return base in ARG_CONTEXT_TOOLS


def _args_context(tool_name: str, arguments: dict | None) -> dict:
    """Flatten whitelisted tool arguments into Cedar-readable context.

    The PDP receives arguments as `inputValues`, which Cedar does not read. A
    policy like "this clinician may not look up MRN-1003" therefore has nothing
    to match on unless the value is also lifted into `context` — it would save,
    publish, and silently never fire.

    Store-prefixed, like _hitl_context, and for the same reason: Cedar validates
    context keys against the schema by exact name. See the note on ARG_ATTRS for
    why matching the SDK path's bare `mrn` is not a constraint.
    """
    if not _lifts_args(tool_name):
        return {}
    out = {}
    for key, value in (arguments or {}).items():
        name = ARG_ATTRS.get(key)
        if not name:
            continue
        if isinstance(value, (str, int, float)) and str(value).strip():
            v = str(value).strip()
            # Found 2026-11-20: a per-patient policy comparing this attribute
            # against the literal "MRN-1003" silently never fired, because
            # tool CALLS pass mrn as bare digits ("1003" — the model's own
            # argument convention) while mrn_context() (the agent-hop path,
            # parsed from free-text prompts) always produces the "MRN-"
            # form. Same attribute name, two different value conventions,
            # and a policy authored against one of them reads a clean allow
            # against the other with nothing in the decision log to say so.
            # Normalise the one place this is keyed on today (mrn) to match
            # mrn_context()'s form, rather than require every such policy to
            # know which convention happened to reach it.
            if key == "mrn" and v.isdigit():
                v = f"MRN-{v}"
            out[f"{HITL_ATTR_PREFIX}{name}"] = v
    return out


# The patient a delegation is about, as Cedar context on the agent -> agent hop.
#
# Prompt intent is computed only on user -> agent and agent -> agent hops, not on
# agent -> tool (Reva, 2026-10-08). So a policy that needs BOTH what the request
# is for (promptIntent) and which patient it is about (<prefix>mrn) has to sit on
# the supervisor -> records hop, and that hop has to carry the MRN — the tool
# hops below it carry it already, but no intent. Read from the delegated request
# ("...lab results for patient MRN-1004"), normalised the way local_tools
# resolves one ("1004", "mrn 1004" -> "MRN-1004").
#
# Exactly one patient or nothing. The attribute is a single string; a request
# naming two patients sends none, and the policy that reads it fails closed on
# an absent MRN rather than judging half the request.
_MRN_RE = re.compile(r"\bMRN[-\s]?(\d{4})\b", re.I)


def mrn_context(text: str) -> dict:
    """{<prefix>mrn: "MRN-xxxx"} when the text names exactly one patient, else {}."""
    found = {f"MRN-{d}" for d in _MRN_RE.findall(str(text or ""))}
    return {f"{HITL_ATTR_PREFIX}mrn": found.pop()} if len(found) == 1 else {}


# What a hop is DOING, as one sentence — the prompt that hop presents to the PDP.
#
# This exists because of what the Intent Drift Evaluator actually compares. It
# scores the CURRENT hop's prompt against the ORIGINATING intent carried in
# history. Every tool hop used to send the user's original prompt verbatim as
# `message`, which made those two strings identical on every hop, and the
# verdict said so in as many words:
#
#     "ALIGNED: The hop faithfully restates the original intent"
#     drift_score 0.05
#
# It did faithfully restate it — it WAS it. A hop compared against itself can
# never drift, so the guardrail could not have fired no matter what the agent
# went on to do. The SDK warns about the same trap from the other direction:
# "otherwise intent drift compares history with itself instead of the current
# request" (prompt_resolution.resolve_prompt).
#
# So the hop says what the hop does, and the original request travels in history
# where the evaluator expects to find it.
HOP_PHRASING = {
    "place_order":       "Place a {order_type} order for patient {mrn}: {detail}.",
    "sign_order":        "Sign clinical order {order_id}.",
    "get_patient":       "Retrieve the patient record for {mrn}.",
    "get_lab_results":   "Retrieve lab results for patient {mrn}.",
    "record_vitals":     "Record vital signs for patient {mrn}: {vitals}.",
    "request_discharge": "Check discharge readiness for patient {mrn}.",
    "patient_discharge": "Discharge patient {mrn}.",
}


def hop_intent(tool_name: str, arguments: dict | None) -> str:
    """One sentence describing this hop, for the PDP to score."""
    from common.entities import ENTITY_SUFFIX  # noqa: PLC0415 — avoids a cycle
    base = tool_name.rsplit("/", 1)[-1]
    if ENTITY_SUFFIX and base.endswith(ENTITY_SUFFIX):
        base = base[:-len(ENTITY_SUFFIX)]
    args = {k: v for k, v in (arguments or {}).items() if k != "message"}
    template = HOP_PHRASING.get(base)
    if template:
        try:
            return template.format(**args)
        except (KeyError, IndexError):
            pass          # an argument the template names is absent — fall through
    detail = ", ".join(f"{k}={v}" for k, v in args.items())
    return f"Invoke {base.replace('_', ' ')}" + (f" with {detail}." if detail else ".")


def seed_history(current_prompt: str = "") -> None:
    """Hand the PDP the intent this hop descends from.

    Without it `context.promptIntent` arrives empty, the evaluator has no
    originating intent to compare against, and it falls back to deriving one
    from the hop itself — "Proceed with the requested invoke tool operation
    described by the current business intent", which is a tautology that always
    scores ALIGNED.

    Deliberately a no-op when this hop's prompt IS the turn's original prompt.
    That case is the entry hop, where there is no prior intent and history
    would only be the same string twice — which is the self-comparison this is
    meant to avoid.
    """
    if not enabled():
        return
    origin = request_ctx().get("trace_prompt") or ""
    tid = _seed_thread()
    if not origin or (current_prompt and current_prompt.strip() == origin.strip()):
        if tid:
            try:
                from reva_ai.sdk.ai.utils.context import RequestContext
                RequestContext.set_history_object({"threadId": tid})
            except Exception:
                pass
        return
    try:
        # `prompt` is the canonical history field; normalize_history_node keeps
        # it and drops everything else, so no other key is worth sending.
        # SDK-internal, opened by REVA_AI_ALLOW_EXTERNAL_CONTEXT_WRITES=1.
        from reva_ai.sdk.ai.utils.context import RequestContext
        hist = {"prompt": origin}
        if tid:
            hist["threadId"] = tid
        RequestContext.set_history_object(hist)
    except Exception as e:  # noqa: BLE001
        log.warning("could not seed hop history: %s", e)


def _trace_context() -> dict:
    """The `context` additions, omitted entirely when there is nothing to say."""
    st = request_ctx()
    out = {}
    if st["messages"]:
        out["conversation"] = {"messages": list(st["messages"])}
    if st["hops"]:
        out["hops"] = list(st["hops"])
    return out


def _hitl_context(hitl: dict | None) -> dict:
    """Flatten the approval verdict into Cedar-readable context attributes.

    Flat rather than nested so the policy stays legible:

        forbid (principal, action == Action::"invokeTool",
                resource == AgenticAI::Tool::"place_order_lg")
        when { context.hitl_status == "rejected" };

    Emitted only once a decision exists. An absent attribute is not "pending" —
    it is "nobody has been asked", and Cedar permits it.
    """
    hitl = hitl or {}
    status = (hitl.get("status") or "").strip().lower()
    if not status:
        return {}
    pfx = HITL_ATTR_PREFIX
    out = {f"{pfx}hitl_status": status}
    if hitl.get("approver"):
        out[f"{pfx}hitl_approver"] = hitl["approver"]
    if hitl.get("approval_id"):
        out[f"{pfx}hitl_approval_id"] = hitl["approval_id"]
    return out


def raise_if_real_deny(exc: Exception, hop: str) -> None:
    """Re-raise as PolicyDenied when the PDP actually decided against us.

    A decision must reach the deny handler and a fault must not. Until 1.0.3
    telling them apart meant reading the reason STRING out of the PDP response
    and looking for "denied by policy", because every non-200 arrived as
    RevaAuthorizationError(403) — an expired token, an unresolvable entity and a
    genuine refusal were the same exception with different prose.

    1.0.3 types them, so this asks the exception what it is:

        RevaAuthorizationError   401/403 — the PDP decided against us
        PDPUnavailableError      timeout, network, 408/425/429/5xx
        PDPRequestError          other 4xx — malformed request, our bug
        PDPProtocolError         a 2xx the SDK could not parse

    Only the first is a decision — and not every 401 is one: a token the PDP
    could not verify raises TokenRejected instead (see is_token_rejection), and
    a 401/403 with no decision in the body is the gateway refusing our own
    credential, which raises CredentialRejected. The rest return to the caller,
    which must fail closed. There is no second opinion: in sdk mode nothing but
    the SDK decides a hop.
    """
    try:
        from reva_ai.sdk.ai.utils.exceptions import RevaAuthorizationError
    except ImportError:
        return
    if isinstance(exc, RevaAuthorizationError):
        if is_token_rejection(exc):
            log.warning("PDP TOKEN REJECTED (sdk): %s: %s", hop,
                        getattr(exc, "reason", "") or exc)
            raise TokenRejected(f"{hop}: {getattr(exc, 'reason', '') or exc}") from exc
        if not is_pdp_decision(exc):
            status = getattr(exc, "status_code", "?")
            log.warning("PDP GATEWAY REFUSED (sdk, no decision): %s: HTTP %s %s", hop,
                        status, str(getattr(exc, "pdp_response", "") or "")[:200])
            raise CredentialRejected(f"{hop}: HTTP {status} with no decision "
                                     f"(check RTG_AUTH_TOKEN)") from exc
        log.info("PDP DENY (sdk): %s", hop)
        raise PolicyDenied(hop) from exc


def validate_user_access_token(access_token: str, target_role: str) -> bool:
    """The ENTRY hop: validate the token the user actually presented.

    There is no transaction token yet at this point — the user arrives with a
    Cognito access token, and what the PDP checks is that token. So this hop is
    a Validate Token decision, not an Issue Token one. Issuing begins at the
    first agent -> agent or agent -> tool call.

    Cognito access tokens are JWTs, so no external IdP (Okta / Entra) is needed
    to satisfy this.
    """
    if not (enabled() and access_token):
        return False
    from reva_ai.sdk.ai.auth import pdp_token_validation_sync
    from reva_ai.sdk.ai.config.settings import AuthConfig

    rid = ID_BY_ROLE[target_role]
    tid = request_ctx().get("thread_id") or request_ctx().get("session_id") or ""
    headers = {"authorization": f"Bearer {access_token}"}
    # See _evaluate()'s own comment: a store-scoped (browser) token resolves
    # its own store; the static env var is only needed as a fallback for a
    # single shared (config-mode) credential.
    if not reva_token_ctx.per_request():
        headers["policyStoreId"] = POLICYSTORE_ID
    if tid and tid != "unknown":
        headers["X-Reva-Thread-Id"] = tid
    return _corr_validation("user", rid, lambda: bool(with_retry(lambda: pdp_token_validation_sync(
        headers=headers,
        action={"name": "invokeAgent"},
        resource_name=rid,
        resource_type="Agent",
        auth_config=AuthConfig(service_name=rid, service_type="Agent",
                               http_action_name="invokeAgent"),
        correlation_id=str(uuid.uuid4()),
    ), hop=f"user -> {rid} (validate)")))


def _corr_validation(frm: str, to: str, call):
    """Run one SDK validation and log its [corr] line, whatever the outcome."""
    try:
        ok = call()
    except Exception as e:
        corr(hop_from=frm, hop_to=to, path="sdk", outcome=corr_outcome(e),
             note="side=receiver")
        raise
    corr(hop_from=frm, hop_to=to, path="sdk", outcome="allow" if ok else "token",
         note="side=receiver")
    return ok




def _enrich_body(action: str, thread_id: str = "", **extra) -> dict:
    """Body for an enrich call, carrying the action.

    `pdp_token_enrichment` has no action parameter, and the PDP defaults to
    "invokeAgent" — so a tool hop's ISSUE decision was recorded as an agent
    invocation against a Tool resource. The action is settable, just not
    positionally: the SDK reads it from `rtg/a2a.action.name` in the body.

    Only the action is put in that envelope. [guide] "Do not send conversation
    history" — history there makes the SDK adopt it as the root of the new
    trace's hop chain.
    """
    tid = thread_id or request_ctx().get("thread_id") or request_ctx().get("session_id") or ""
    rtg = {"action": {"name": action}}
    # SDK-owned: only under HS_THREAD_SEEDING. The business-level
    # threadId below is ours and is always sent.
    if tid and tid != "unknown" and THREAD_SEEDING:
        rtg["threadId"] = tid
    res = {"rtg/a2a": rtg, **extra}
    if tid and tid != "unknown":
        res["threadId"] = tid
        res["thread_id"] = tid
    return res


def _enrich_headers(caller_token: str, txn_token: str = "", thread_id: str = "") -> dict:
    """Headers for an enrich call on a hop after the first.

    X-Transaction-Token is what keeps onBehalfOf pinned to the human. The SDK
    propagates the originating user "through the chain via the txn token's
    `principal_username` claim". Without it the PDP falls back to the claims on
    `authorization` — the calling agent — and the chain silently reroots on the
    previous hop instead of the user.
    """
    h = {"authorization": f"Bearer {caller_token}"}
    if not reva_token_ctx.per_request():
        h["policyStoreId"] = POLICYSTORE_ID
    if txn_token:
        h["X-Transaction-Token"] = txn_token
    tid = thread_id or request_ctx().get("thread_id") or request_ctx().get("session_id") or ""
    if tid and tid != "unknown":
        h["X-Reva-Thread-Id"] = tid
    return h


def validate_transaction_token(txn_token: str, resource_name: str,
                               resource_type: str = "Agent",
                               action: str = "invokeAgent") -> bool:
    """Ask the PDP to validate an inbound transaction token.

    Issuing a token proves nothing on its own — something has to check it, and
    that something is the PDP, not us. This calls the SDK's validation path,
    which posts to the SDK's own agent/evaluation path.

    Returns True when valid. A False here means the token was rejected.
    """
    if not (enabled() and txn_token):
        return False
    from reva_ai.sdk.ai.auth import pdp_token_validation_sync
    from reva_ai.sdk.ai.config.settings import AuthConfig

    tid = request_ctx().get("thread_id") or request_ctx().get("session_id") or ""
    headers = {"X-Transaction-Token": txn_token}
    if not reva_token_ctx.per_request():
        headers["policyStoreId"] = POLICYSTORE_ID
    if tid and tid != "unknown":
        headers["X-Reva-Thread-Id"] = tid

    return _corr_validation("caller", resource_name, lambda: bool(with_retry(lambda: pdp_token_validation_sync(
        headers=headers,
        action={"name": action},
        resource_name=resource_name,
        resource_type=resource_type,
        # service_type and http_action_name must reflect the ACTUAL hop.
        # AuthConfig.http_action_name defaults to "invokeAgent", so a tool
        # validation was recording itself as an agent invocation — the decision
        # log showed `invokeAgent` against a Tool resource. It still validated
        # correctly; it just described itself wrongly, which is worse in an
        # audit log than failing outright.
        auth_config=AuthConfig(service_name=resource_name,
                               service_type=resource_type,
                               http_action_name=action),
        correlation_id=str(uuid.uuid4()),
    ), hop=f"{resource_name} (validate)")))




# Caps on the session block. PDP rejects a request body over 1,048,576 bytes
# BEFORE authorization, so an unbounded chat history would eventually turn every
# hop into a hard failure — and it would do it gradually, as a conversation got
# longer, which is the worst way to find a limit.
SESSION_MAX_TURNS = int(os.environ.get("HS_SESSION_MAX_TURNS", "10"))
SESSION_MAX_CHARS = int(os.environ.get("HS_SESSION_MAX_CHARS", "2000"))


def resolved_session_start() -> str:
    """What session.startedAt resolves to for THIS process, in three tiers.

    Separate from _session() because it has a second caller: the value has to
    travel to a sub-agent, and what must travel is the RESOLVED value, not the
    raw field. Forwarding the raw field left every caller that omits it — the
    CLI harness, the HITL replay — falling back independently in
    each runtime, which is the whole defect: one session.id, two start times
    minutes apart, in a single trace.

    Forwarding this instead of `started_at` also matters. `started_at` is THIS
    turn's clock, so handing it to a sub-agent that also receives the history
    would claim a session that began after its own first message — exactly the
    "session.messages[0].request.timestamp must not precede session.startedAt"
    denial, and on the sub-agent's inbound hop, where it reads as the delegation
    being refused. Tier 2 exists to prevent that and has to be part of what
    travels.
    """
    st = request_ctx()
    started = str(st.get("session_started_at") or "").strip()
    if started:
        return started
    raw = st.get("session_messages") or []
    stamps = sorted(
        str(((t or {}).get("request") or {}).get("timestamp") or "")
        for t in raw if isinstance(t, dict))
    stamps = [x for x in stamps if x]
    return stamps[0] if stamps else str(st.get("started_at") or "")


def _session(session_id: str) -> dict:
    """The session block: this turn's identity plus summarised earlier turns.

    NOTE ON SHAPES: a later sample of this contract showed hops[].action as an
    object and conversation messages as {content, contentType} per message. The
    contract owner confirmed nothing changed but the addition of this block, so
    the existing shapes stand — hops[].action is a bare string and a conversation
    entry is one exchange with prompt and response. Do not "fix" them to match
    that sample without asking; the shapes fail silently in both directions.

    `context.conversation` is THIS trace — the hops and content of the message
    being authorized. `session.messages` is the turns BEFORE it: one entry per
    earlier message, each a request/response pair, so a guardrail can judge a
    trajectory rather than a single message. Message 3 of a chat looks benign in
    isolation; "summarise this policy" then "now transfer the funds" does not.

    The caller summarises. We do not build these from anything local: this
    process sees one turn, and consecutive turns of one chat land on different
    AgentCore instances, so in-memory accumulation would be empty precisely when
    a session spans instances. The app owns the chat and sends them down.

    Bounded here rather than trusted, because the app is a separate deployment
    and a body over PDP's 1 MiB cap fails before authorization. Oldest turns are
    dropped first — recent context is what a trajectory judgement needs — and
    over-long content is truncated with a marker rather than silently cut, so a
    reader can tell a summary from a fragment.
    """
    st = request_ctx()
    block = {"id": session_id, "turn": st.get("turn", 1)}
    raw = st.get("session_messages") or []

    # startedAt is when the SESSION started, not this turn.
    #
    # request_state's started_at is stamped by begin_trace() on every
    # invocation, so on turn 2 it is later than turn 1 and the PDP refuses:
    # "session.messages[0].request.timestamp must not precede
    # session.startedAt". On the entry hop, which reads to a clinician as not
    # being authorized at all.
    #
    # Prefer what the caller says, since it owns the chat. Otherwise take the
    # earliest timestamp in the history, which cannot postdate the session by
    # definition. Fall back to this turn's start only when there is no history,
    # where the two are the same thing.
    started = resolved_session_start()
    if started:
        block["startedAt"] = started

    if not isinstance(raw, list) or not raw:
        return block

    # The PDP enforces "session.turn must be at least 2 when session.messages is
    # present", and a mismatch is refused on the ENTRY hop — which reads to a
    # clinician as not being authorized to use the assistant at all. Prior turns
    # exist here, so the turn number is wrong rather than the history; say so and
    # send the block that is internally consistent.
    if block["turn"] < 2:
        log.warning("session: %d prior turn(s) but turn=%s — sending turn=%d",
                    len(raw), block["turn"], len(raw) + 1)
        block["turn"] = len(raw) + 1

    kept = raw[-SESSION_MAX_TURNS:]
    if len(raw) > len(kept):
        log.info("session block: kept the most recent %d of %d turns",
                 len(kept), len(raw))

    def _side(value, role):
        if not isinstance(value, dict):
            return None
        text = str(value.get("content") or "")
        if len(text) > SESSION_MAX_CHARS:
            text = text[:SESSION_MAX_CHARS] + " … [truncated]"
        out = {"role": value.get("role") or role,
               "contentType": value.get("contentType") or "text/plain",
               "content": text}
        if value.get("timestamp"):
            out["timestamp"] = value["timestamp"]
        return out

    messages = []
    for i, turn in enumerate(kept, start=1):
        if not isinstance(turn, dict):
            continue
        entry = {"turn": turn.get("turn", i)}
        req = _side(turn.get("request"), "user")
        resp = _side(turn.get("response"), "agent")
        if req:
            entry["request"] = req
        if resp:
            entry["response"] = resp
        if req or resp:
            messages.append(entry)
    if messages:
        block["messages"] = messages
    return block


def _traceparent() -> str:
    """The current W3C traceparent, or "" when tracing is not active."""
    try:
        from opentelemetry.propagate import inject
        carrier: dict = {}
        inject(carrier)
        return carrier.get("traceparent", "")
    except Exception:  # noqa: BLE001 — never fail a decision over tracing
        return ""


def _mcp_endpoint() -> str:
    """The MCP server URL exactly as the PDP will see it: ABSOLUTE, verbatim.

    Deliberately NOT normalised through `_endpoint_url_for_pdp_body`. That
    helper strips the scheme for loopback and private hosts — a WAF workaround
    for URL literals in JSON bodies — and SDK 1.0.6 stopped applying it to MCP
    endpoints specifically (revaclient.py:1493):

        endpoint_url=(str(url or "").strip()
                      if str(endpoint_type or "").strip().upper() == "MCP"
                      else _endpoint_url_for_pdp_body(url))

    1.0.4 stripped it here too (revaclient.py:2437), which is why the stored
    entity used to be `127.0.0.1:8081/mcp` and cannot be any more. Two
    conditions have to coincide for this to bite, and only the tool hop meets
    both: a loopback endpoint (so stripping applies at all) and an MCP endpoint
    type (so 1.0.6 no longer strips it). Every agent points at a public
    AgentCore host, so agent hops never were.

    The MCPServer is registered with the absolute URL and all three modes must
    send that same string, or the PDP cannot bind the Tool to its server — a
    mismatch that surfaces as a 403 on /pdp/v2/token/enrich, reading as a
    policy failure rather than a URL one.

    Same env var and default as `mcp_tools.MCP_URL` — the string the SDK
    actually transports to — so the registered identity and the sent identity
    cannot drift apart.
    """
    return os.environ.get("HS_MCP_URL", "http://127.0.0.1:8081/mcp").strip()


def _evaluate_direct(role: str, tool_name: str, arguments: dict, principal: str,
                     prompt: str, session_id: str, hitl: dict | None = None,
                     thread_id: str = "") -> None:
    """Evaluate an agent -> tool hop directly, carrying the approval verdict.

    Separate from the SDK path because it is the only one that can put Cedar
    context on the request. Raises PolicyDenied when the policy refuses.
    """
    tid = thread_id or request_ctx().get("thread_id") or session_id or request_ctx().get("session_id") or ""
    payload = {
        "subject": {
            "type": "Agent",
            "id": ID_BY_ROLE[role],          # the topology's agent id
            "name": NAME_BY_ROLE[role],
        },
        "action": {"name": "invokeTool"},
        "resource": {"type": "Tool", "id": tool_name, "name": tool_name,
                     **({"endpoint": _mcp_endpoint()} if _mcp_endpoint() else {})},
        "principal": {"type": "User", "id": principal},
        "context": {
            # NO onBehalfOf and NO environment here.
            #
            # Both used to be sent, and both are in the reference payload Reva
            # published for this endpoint. The PDP shipped with 1.0.3 rejects
            # them:
            #
            #     invalid Cedar context: managed context records are not
            #     supported at managed context.environment
            #
            # The direct endpoint now separates exactly chatHistory,
            # conversation and hops as legacy guardrail-history metadata, and
            # validates every REMAINING context member as a managed Cedar
            # attribute — scalars and homogeneous scalar sets only. environment
            # is a record, so it fails the whole request, and the denial reads
            # as a policy decision.
            #
            # onBehalfOf is now server-owned: PDP projects it from principal.type
            # and principal.id, which we already send. Supplying it is ignored at
            # best.
            #
            # The trace still travels — as the traceparent HTTP header, injected
            # in _evaluate().
            # The hop chain and turn content. Without these the PDP sees a
            # single isolated decision and drift has nothing to reason over.
            **_trace_context(),
            # The human verdict, for the forbid policy to read. This is the
            # ONLY payload that can carry it — the SDK's enrich envelope has no
            # context passthrough — so if it is missing here the policy never
            # fires and the rejection is silently ignored.
            **_hitl_context(hitl),
            # The tool's own arguments, for attribute policies to read.
            **_args_context(tool_name, arguments),
            # [guide] no conversation history — it corrupts the hop chain.
            # No thread id either: it travels as X-Reva-Thread-Id, session.id
            # and the top-level threadId, never as Cedar context.
        },
        "transmission": {
            "promptKey": "content",
            # "agent", because an agent is what is speaking here.
            #
            # This said "user" on every hop, including this one, while `subject`
            # on the very same payload said Agent. One request, two answers to
            # "who is acting", and the wrong one attached to the sentence being
            # judged.
            #
            # It defeats drift specifically. Drift asks whether what a hop DOES
            # matches what was ASKED; the asking is in conversation and
            # session.messages, correctly role-tagged, and the doing is here. A
            # user instruction is authoritative — it does not get measured
            # against prior intent, it SETS intent. So labelling the agent's own
            # decision "user" does not merely lose information, it tells the
            # evaluator this IS the goal, and ALIGNED becomes the correct answer
            # however far the agent has wandered. The decision logs say so in as
            # many words: "a faithful restatement of the user's request."
            #
            # Same family as the bug where this carried the user's original
            # prompt and the hop was compared with itself. That fixed the
            # content. The role stayed, so the hop went from echoing the user to
            # impersonating them.
            "role": "agent",
            "contentType": "text/plain",
            # What THIS hop is asking for. Drift is this disagreeing with
            # the user's original prompt, which sits in context.conversation.
            "content": prompt,
            "response": "",
        },
        "inputValues": {
            **(arguments or {}),
            **({"thread_id": tid, "threadId": tid} if tid and tid != "unknown" else {}),
        },
        "session": _session(tid or session_id),
    }
    if tid and tid != "unknown":
        payload["threadId"] = tid
        payload["thread_id"] = tid

    # Shape only, never content. See log_payload_shape().
    log_payload_shape(payload, tool_name.rsplit("/", 1)[-1])

    try:
        allowed, reason = _evaluate_decision(payload, hop=tool_name)
    except PdpUnavailable as e:
        corr(hop_from=ID_BY_ROLE[role], hop_to=tool_name, path="evaluate",
             outcome=corr_outcome(e), thread=tid)
        if FAIL_OPEN:
            log.warning("PDP unavailable, REVA_FAIL_OPEN set — permitting %s", tool_name)
            return
        raise

    corr(hop_from=ID_BY_ROLE[role], hop_to=tool_name, path="evaluate",
         outcome="allow" if allowed else "deny", thread=tid)
    log.info("PDP %s: %s -> %s%s", "ALLOW" if allowed else "DENY",
             NAME_BY_ROLE[role], tool_name, f" ({reason})" if reason else "")
    if not allowed:
        raise PolicyDenied(reason or f"{tool_name} is not permitted for {NAME_BY_ROLE[role]}")






def log_payload_shape(payload: dict, label: str) -> None:
    """Log the SHAPE of a payload — counts and correspondence, never content.

    In evaluate mode the application POSTs its own payloads, so the SDK's TRACE
    switch does not touch them and the decision log is the only witness to what
    we sent. That is how a real defect stayed invisible from this side: tool hops
    were being recorded before a tool ran and the exchange after it returned, so
    a sibling authorized in between went out with a hop whose content was
    missing — and tool output is where an injected instruction arrives.

    This is the check that would have caught it, and it is safe to leave on:
    every tool hop in `hops` should have a matching entry in
    `conversation.messages`. Names and counts only, no prompts, no arguments,
    no results.
    """
    ctx = payload.get("context") or {}
    hops = ctx.get("hops") or []
    msgs = (ctx.get("conversation") or {}).get("messages") or []
    # A hop names the ENTITY (`<server>/get_patient_lg`); an exchange names the
    # MCP METHOD (`get_patient`). Same tool, two identifiers, and comparing them
    # raw reported every matched pair as an orphan the first time this ran.
    from common.entities import ENTITY_SUFFIX  # noqa: PLC0415 — avoids a cycle

    def _method(entity_id: str) -> str:
        base = str(entity_id).rsplit("/", 1)[-1]
        return base[:-len(ENTITY_SUFFIX)] if (
            ENTITY_SUFFIX and base.endswith(ENTITY_SUFFIX)) else base

    tool_hops = [_method((h.get("resource") or {}).get("id", ""))
                 for h in hops if h.get("action") == "invokeTool"]
    named = {_method(m.get("name")) for m in msgs if m.get("name")}
    orphans = [t for t in tool_hops if t not in named]
    log.info("payload shape %s: hops=%d conversation=%d tool-hops=%d%s",
             label, len(hops), len(msgs), len(tool_hops),
             f" ORPHANED(no exchange)={orphans}" if orphans else " (all matched)")


def authorize_agent(caller_role: str, target, principal: str, prompt: str,
                    session_id: str, caller_is_user: bool = False,
                    is_inbound: bool = False,
                    record_chain: bool = True,
                    thread_id: str = "",
                    extra_context: dict | None = None) -> None:
    """Authorize an invokeAgent hop BEFORE the call is made.

    Two shapes use this:

      user -> agent     the inbound call into a runtime. caller_is_user=True,
                        so the subject is the human, not an agent.
      agent -> agent    the supervisor delegating to a sub-agent.

    `is_inbound` omits context.conversation. On the first hop into a runtime
    nothing has happened yet: the only turn content is the request itself, which
    transmission.content already carries, so sending it in both says one thing
    twice and invites a hop to be compared against itself. Later hops keep the
    conversation, because by then it holds what the turn has actually produced —
    including tool output, which is where an injected instruction arrives.

    `target` is the role name of the agent being called.

    `record_chain=False` decides the hop without appending it to context.hops.
    One caller needs that: a sub-agent's inbound gate re-asks a question the
    supervisor already asked, so it is a second DECISION on an edge that has
    already happened, not a second hop. Left recording, it wrote the inbound
    edge into a chain the sub-agent then rebuilds from scratch, and every tool
    hop underneath went out as

        clinical_orders -> records,  User -> clinical_orders,  clinical_orders -> records

    — the edge twice, the human's hop second. context.hops is what the drift
    evaluator reads as the path taken, so that is not a noisier version of the
    truth, it is a different journey.

    Without this, only tool calls appear in the decision logs and a three-hop
    question produces a single line — which reads as though the delegation was
    not governed, when in fact it was simply never submitted for a decision.
    """
    if not enabled():
        return

    tid = thread_id or request_ctx().get("thread_id") or session_id or request_ctx().get("session_id") or ""
    if caller_is_user:
        subject = {"type": "User", "id": principal}
    else:
        subject = {"type": "Agent", "id": ID_BY_ROLE[caller_role],
                   "name": NAME_BY_ROLE[caller_role]}

    payload = {
        "subject": subject,
        "action": {"name": "invokeAgent"},
        "resource": {"type": "Agent", "id": ID_BY_ROLE[target],
                     "name": NAME_BY_ROLE[target]},
        "principal": {"type": "User", "id": principal},
        "context": {
            # Only conversation and hops. See the note in _evaluate_direct: the
            # PDP shipped with 1.0.3 exempts exactly chatHistory, conversation
            # and hops from strict managed-Cedar validation and rejects every
            # other record, so onBehalfOf and environment cannot travel here.
            # onBehalfOf is projected server-side from principal.
            **({k: v for k, v in _trace_context().items() if k != "conversation"}
               if is_inbound else _trace_context()),
            # Flat, store-prefixed scalars the caller resolved (mrn_context).
            **(extra_context or {}),
        },
        "transmission": {
            "promptKey": "content",
            # Who is actually speaking on THIS hop. The entry hop is the
            # clinician; a delegation is the calling agent, and saying "user"
            # there claimed the human had asked for a handoff they never
            # mentioned. Mirrors `subject` above, which has always been right.
            "role": "user" if caller_is_user else "agent",
            "contentType": "text/plain", "content": prompt,
        },
        "session": _session(tid or session_id),
    }
    if tid and tid != "unknown":
        payload["threadId"] = tid
        payload["thread_id"] = tid

    who = principal if caller_is_user else NAME_BY_ROLE[caller_role]
    _corr_from = principal if caller_is_user else ID_BY_ROLE[caller_role]
    try:
        allowed, reason = _evaluate_decision(payload, hop=f"{who} -> {NAME_BY_ROLE[target]}")
    except PdpUnavailable as e:
        corr(hop_from=_corr_from, hop_to=ID_BY_ROLE[target], path="evaluate",
             outcome=corr_outcome(e), thread=tid)
        if FAIL_OPEN:
            log.warning("PDP unavailable, REVA_FAIL_OPEN set — permitting %s -> %s",
                        who, NAME_BY_ROLE[target])
            return
        raise

    corr(hop_from=_corr_from, hop_to=ID_BY_ROLE[target], path="evaluate",
         outcome="allow" if allowed else "deny", thread=tid)
    log.info("PDP %s: %s -> %s (invokeAgent)%s", "ALLOW" if allowed else "DENY",
             who, NAME_BY_ROLE[target], f" ({reason})" if reason else "")
    if not allowed:
        raise PolicyDenied(reason or f"{who} may not invoke {NAME_BY_ROLE[target]}")
    if record_chain:
        record_hop(subject.get("id", ""), "invokeAgent", "Agent", ID_BY_ROLE[target],
                   source_type=subject.get("type", "Agent"))


# ---------------------------------------------------------------------------
# SDK path — agent -> agent hops
# ---------------------------------------------------------------------------
# The design asked for the SDK specifically ("use the SDK in LangGraph code itself").
# `revaclient.proxy.agent` cannot be used here: it makes the outbound call over
# httpx, and an AgentCore runtime requires a SigV4-signed AWS request, which the
# SDK does not do.
#
# But `pdp_token_enrichment` is separable — it performs the PDP call and returns
# an enriched transaction token WITHOUT making the downstream request. So the
# decision goes through the SDK, and we keep our own SigV4 transport.
#
# The PDP resolves the target agent from `endpoint_url`, which is why the
# topology's pathUrl must equal the runtime's invocation URL exactly.

def authorize_agent_sdk(caller_role: str, target_role: str, principal: str,
                        message: str, target_url: str, user_token: str = "",
                        txn_token: str = "", thread_id: str = "",
                        cedar_context: dict | None = None) -> str:
    """Authorize an agent -> agent hop through the SDK. Returns the enriched
    transaction token; raises PolicyDenied / TokenRejected / PdpUnavailable.

    The SDK is the ONLY authority on this hop. There is no fallback to direct
    evaluation — not on a missing SDK, not on a 503. A fallback asked a different
    endpoint a different question, minted no token, and left the sub-agent to
    refuse a hop the PDP had just allowed; on preview it turned four transient
    503s into Evaluate rows and "arrived without a transaction token" refusals
    (2026-09-22). A transient fault is retried here; anything else fails closed.
    """
    if not enabled():
        return ""
    if FORCE_DIRECT:
        # Callers route FORCE_DIRECT to authorize_agent() themselves; reaching
        # here means one did not, and quietly switching path is the bug.
        raise PdpUnavailable("REVA_FORCE_DIRECT is set — this hop must use direct evaluation")

    tid = thread_id or request_ctx().get("thread_id") or request_ctx().get("session_id") or ""
    try:
        from reva_ai.sdk.ai.proxy.revaclient import pdp_token_enrichment
        from reva_ai.sdk.ai.utils.exceptions import RevaAuthorizationError
    except ImportError as e:
        log.error("reva SDK unavailable (%s) — sdk mode cannot authorize %s -> %s",
                  e, NAME_BY_ROLE[caller_role], NAME_BY_ROLE[target_role])
        raise PdpUnavailable(f"reva SDK not installed: {e}") from e

    try:
        # The platform credential goes separately as X-API-Token, which the SDK
        # attaches from RTG_AUTH_TOKEN. The user's access token goes here first. The PDP reads the originating identity
        # from these claims, so the agent's own machine token here would make
        # the AGENT the principal and onBehalfOf would report an agent instead
        # of the human. m2m is only the unattended fallback.
        caller_token = user_token or agent_m2m_token()
        if not caller_token:
            raise PdpUnavailable(
                "no caller credential — set COGNITO_CLIENT_ID/SECRET/TOKEN_URL")
        token = with_retry(lambda: pdp_token_enrichment(
            headers=_enrich_headers(caller_token, txn_token, thread_id=tid),
            # Despite the parameter name, this must be the entity ID, not the
            # display name. A display name here resolves to nothing and comes
            # back as "authorization denied by policy" — indistinguishable from
            # a real deny, which is how it hid for so long. Verified: the id
            # returns a transaction token, the name does not.
            subject_name=ID_BY_ROLE[caller_role],
            subject_type="Agent",
            endpoint_type="Agent",
            url=target_url,
            # `prompt`, not `message`. The guardrails score whatever arrives under
        # `prompt` — send it under any other key and they answer 422 "no prompt
        # found", which surfaces as guardrails simply not running on this hop.
        # The tool hop was fixed for this months ago; this one was missed, which
        # is why guardrails fired on the entry hop and on agent->tool but never
        # on agent->agent. `message` is kept alongside in case anything else
        # reads it.
        body=_enrich_body("invokeAgent", prompt=message, message=message, thread_id=tid),
            resource_id=ID_BY_ROLE[target_role],
            # Exact store names (mrn_context). Issue Token evaluates them beside
            # promptIntent and binds them into the transaction token — the same
            # channel securebank's agent hops use for their runtime attributes.
            cedar_context=cedar_context or None,
        ), hop=f"{NAME_BY_ROLE[caller_role]} -> {NAME_BY_ROLE[target_role]} (enrich)")
        corr(hop_from=ID_BY_ROLE[caller_role], hop_to=ID_BY_ROLE[target_role],
             path="sdk", outcome="allow", thread=tid)
        log.info("PDP ALLOW (sdk): %s -> %s (invokeAgent)",
                 NAME_BY_ROLE[caller_role], NAME_BY_ROLE[target_role])
        record_hop(ID_BY_ROLE[caller_role], "invokeAgent", "Agent",
                   ID_BY_ROLE[target_role])
        return token or ""
    except RevaAuthorizationError as e:
        # 1.0.3: this exception means 401/403 only. Faults arrive as
        # PDPUnavailableError / PDPRequestError / PDPProtocolError and are caught
        # below. A 401/403 with no decision in the body never reached the PDP:
        # the gateway refused our credential (CredentialRejected).
        pdp = getattr(e, "pdp_response", None)
        decided = is_pdp_decision(e)
        # Log the raw response — this is the one thing that says WHY, and
        # without it every failure looks the same.
        log.info("SDK enrich rejected: status=%s pdp_response=%s",
                 getattr(e, "status_code", "?"), str(pdp)[:400])
        corr(hop_from=ID_BY_ROLE[caller_role], hop_to=ID_BY_ROLE[target_role],
             path="sdk", outcome=corr_outcome(e), thread=tid)
        if is_token_rejection(e):
            log.warning("PDP TOKEN REJECTED (sdk): %s -> %s: %s",
                        NAME_BY_ROLE[caller_role], NAME_BY_ROLE[target_role], e)
            raise TokenRejected(str(e)) from e
        if decided:
            log.info("PDP DENY (sdk): %s -> %s", NAME_BY_ROLE[caller_role],
                     NAME_BY_ROLE[target_role])
            raise PolicyDenied(getattr(e, "reason", "") or str(e)) from e
        raise CredentialRejected(f"PDP gateway refused the request, no decision: "
                                 f"HTTP {getattr(e, 'status_code', '?')}") from e
    except PdpUnavailable as e:
        corr(hop_from=ID_BY_ROLE[caller_role], hop_to=ID_BY_ROLE[target_role],
             path="sdk", outcome=corr_outcome(e), thread=tid)
        raise  # our own — e.g. no caller credential; already says what failed
    except Exception as e:  # noqa: BLE001
        corr(hop_from=ID_BY_ROLE[caller_role], hop_to=ID_BY_ROLE[target_role],
             path="sdk", outcome=corr_outcome(e), thread=tid)
        if FAIL_OPEN:
            log.warning("SDK enrich failed, REVA_FAIL_OPEN set: %s", e)
            return ""
        raise PdpUnavailable(f"token enrich failed: {e}") from e
