"""Per-request state, isolated between concurrent requests.

Ported from the SecureBank integration, where this was a live bug rather than a
theoretical one: process-wide globals meant two users in flight at once
overwrote each other's token and principal, so a tool call could run with the
*other* user's credential.

Replaces four module-level dicts that held request state:

    main._session    the session id
    main._request    principal, prompt, tokens, HITL verdict
    reva._trace      the turn's messages and hop chain
    reva._pending    the approval a gated tool raised this turn

`_trace` was the one that mattered most. Tool output is turn content and
`_trace_context()` ships it to the PDP — and here that output is patient data.
Two overlapping requests would have put one clinician's patient record into
another clinician's authorization payload.

Design note — why a ContextVar holding a *mutable dict* rather than one
ContextVar per value:

    asyncio.gather / create_task and LangChain's threadpool tool execution both
    COPY the context (LangChain uses `partial(copy_context().run, wrapper)`).
    A copied context shares the dict *reference*, so mutations made inside a
    gathered task or a sync tool are visible to the parent and to sibling tasks
    — which is the behaviour the old globals had, minus the cross-request bleed.
    Rebinding the ContextVar inside a child task would NOT propagate outward, so
    callers mutate the dict returned by ctx(); nothing calls begin() twice in a
    request.

Lifecycle: begin() once at the top of invoke(). Everything downstream uses ctx().
"""

import logging
from contextvars import ContextVar
from typing import Any, Dict, Optional

log = logging.getLogger(__name__)

_state: ContextVar[Dict[str, Any]] = ContextVar("reva_request_state")

# The most recent scope, used ONLY when the ContextVar is unset on this thread.
#
# A no-regression net, not a second source of truth. ensure_prompt_context() in
# common/reva.py records that the SDK's own RequestContext does not survive into
# LangGraph's executor threads. If that is true of ContextVars generally in this
# process, ctx() would otherwise hand a tool a blank scope and every hop would
# authorize as "unknown" with no token — worse than the globals this replaces.
#
# When the fallback fires it says so, once. If that line never appears in the
# logs then context IS propagating, and this — along with the re-seeding in
# ensure_prompt_context — can be deleted.
_fallback: Optional[Dict[str, Any]] = None
_warned = False


def _new_state() -> Dict[str, Any]:
    """A fresh scope.

    Built per call rather than copied from a module-level constant: `messages`
    and `hops` are mutable, and a shared default would accumulate every request's
    turn content forever — the exact leak this module exists to close.
    """
    return {
        # Who is acting, and with what credentials.
        "principal": "unknown",
        "actor_name": "",
        "actor_role": "",
        "user_token": "",
        "access_token": "",
        "txn": "",
        # What was asked, and where.
        "prompt": "",
        "session_id": "unknown",
        # Thread identifier across the multi-agent call graph (matches PDP session.id / X-Reva-Thread-Id).
        "thread_id": "",
        # Which message this is within the conversation. The session note calls
        # session.turn "the only evidence a prior message existed" — pinning it
        # at 1 makes every message look like the first.
        "turn": 1,
        # Prior turns of THIS chat, summarised by the caller, for session.messages.
        #
        # Supplied per request and never accumulated here. This process cannot
        # build them: request_state is per-invocation by design, and AgentCore
        # lands consecutive turns of one chat on different microVMs, so anything
        # kept in memory would be missing exactly when a session actually spans
        # instances. The app holds the chat, so the app sends them.
        "session_messages": [],
        # When the chat began, from the caller. session.startedAt.
        "session_started_at": "",
        # session.startedAt on the evaluation payload.
        "started_at": "",
        # The human-in-the-loop verdict the app attached, when replaying after a
        # decision. Absent is not "pending" — it means nobody has been asked.
        "hitl": None,
        # Trace scope: one user message = one trace. Seeded by begin_trace(),
        # accumulated by record_message() / record_hop(). Nothing survives to the
        # next message, and prior turns are never injected here.
        "trace_prompt": "",
        "messages": [],
        "hops": [],
        # Set when a gated tool needed approval and none had been given. The
        # entrypoint drains it after the graph returns.
        "pending": None,
        # True once a POLICY has refused something in this turn — a tool hop, a
        # delegation, or a sub-agent that was refused and said so. The entrypoint
        # returns it as output.denied and the app renders the refusal as a
        # refusal instead of as an answer.
        #
        # A FAULT never sets this. "Blocked by policy" sends you into Cedar; an
        # unreachable PDP sends you to your config, and confusing the two costs a
        # day. Only reva.deny_message() sets it.
        "denied": False,
        # Set when authorization could not be COMPLETED — "token", "unavailable"
        # or "error" (see reva.mark_fault). Returned as output.fault so the app
        # can say "couldn't verify" instead of "blocked by policy".
        "fault": "",
        # Steps of this turn that COMPLETED with a real result (reva.mark_answered),
        # and the exact fault sentences this turn handed the model
        # (reva.note_fault_text). Together they let reva.history_reply keep the
        # part of a faulted turn that was answered and drop our fault prose.
        "answered": 0,
        "fault_texts": [],
    }


def begin(**values: Any) -> Dict[str, Any]:
    """Start a fresh request scope and return its state dict."""
    global _fallback
    state = _new_state()
    state.update({k: v for k, v in values.items() if v is not None})
    if not state.get("thread_id") and state.get("session_id") and state.get("session_id") != "unknown":
        state["thread_id"] = state["session_id"]
    if not state.get("session_id") or state.get("session_id") == "unknown":
        if state.get("thread_id"):
            state["session_id"] = state["thread_id"]
    _state.set(state)
    _fallback = state
    return state


def ctx() -> Dict[str, Any]:
    """The state of the request currently in flight.

    Never raises: outside any request at all (imports, tests, a tool invoked
    before begin()) it opens a fresh scope, so callers do not have to guard.
    """
    try:
        return _state.get()
    except LookupError:
        pass
    if _fallback is not None:
        _warn_fallback()
        return _fallback
    return begin()


def _warn_fallback() -> None:
    """Say once that request state is being read outside its own context."""
    global _warned
    if _warned:
        return
    _warned = True
    log.warning(
        "request state read outside its context — falling back to the most "
        "recent request. ContextVars are not reaching this thread, so "
        "concurrent requests would cross-contaminate exactly as the old "
        "globals did. See common/request_state.py.")
