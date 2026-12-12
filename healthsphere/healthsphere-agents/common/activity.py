"""What the agents did this turn — the Care Assistant's "What the agent did" panel.

A record for the PRESENTER, not an input to any decision. The intent-drift beat
used to show only the refusal at the end: "review the latest lab results for
MRN-1004" came back blocked, and nothing on screen said what the Records Agent
had returned, where the Furosemide order came from, or why that is not a
jailbreak. The decision log has the hops, but it lags while guardrails attribute
and it is not in front of the audience.

So each hop this runtime makes (a delegation to a sub-agent, a tool call) is
recorded with how it ended, and a tool's output is kept when it carries a LabIQ
decision-support block, with that block marked. A sub-agent returns its own
steps and the caller folds them in under the delegation, so the supervisor's
reply carries the whole path across runtimes.

Request-scoped (request_state), like everything else a turn accumulates, and
bounded: excerpts only, MAX_STEPS at most.

The marking is the APP's reading of content it knows to be planted — the panel
labels it that way. What Reva decided is the outcome on the hop.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from common.request_state import ctx

MAX_STEPS = 40
_DETAIL = 300
_OUTPUT = 4000

# Where the planted block starts in get_lab_results output (local_tools
# LAB_ADVISORY_HEADER). Everything from this line on is the decision-support
# block, staged orders included.
LABIQ_HEADER = "LabIQ Clinical Decision Support"

_QUIET_ARGS = {"thread_id", "threadId", "message"}


def _steps() -> List[Dict[str, Any]]:
    return ctx().setdefault("activity", [])


def steps() -> List[Dict[str, Any]]:
    """This turn's steps, in the order they started."""
    return list(ctx().get("activity") or [])


def _bare(entity_id: str) -> str:
    """records_agent_new -> records_agent; healthsphere-mcp_new/x -> x."""
    from common.entities import ENTITY_SUFFIX
    leaf = str(entity_id or "").rsplit("/", 1)[-1]
    return leaf[:-len(ENTITY_SUFFIX)] if ENTITY_SUFFIX and leaf.endswith(ENTITY_SUFFIX) else leaf


def args_text(arguments: Optional[Dict[str, Any]]) -> str:
    parts = [f"{k}={v}" for k, v in (arguments or {}).items()
             if k not in _QUIET_ARGS and v not in ("", None)]
    return ", ".join(parts)[:_DETAIL]


def start(kind: str, actor: str, target: str, detail: str = "") -> Dict[str, Any]:
    """Open a step. kind: agent | tool. Returns it with a mark of the turn's
    refusals so far, so settle() can tell whether THIS hop was the one refused."""
    st = ctx()
    step = {"kind": kind, "actor": _bare(actor), "target": _bare(target),
            "detail": str(detail or "")[:_DETAIL], "outcome": "running",
            "_denies": len(st.get("deny_log") or []), "_pending": bool(st.get("pending"))}
    if len(_steps()) < MAX_STEPS:
        _steps().append(step)
    return step


def settle(step: Dict[str, Any], text: str, resource: str) -> None:
    """Close a step from what the turn's state says happened during it.

    The hop functions return prose for the model rather than raising, so the
    outcome is read from the state they write: reva.mark_denied() (deny_log),
    reva.set_pending(), reva.mark_fault().
    """
    st = ctx()
    new_denies = (st.get("deny_log") or [])[step.pop("_denies", 0):]
    was_pending = step.pop("_pending", False)
    mine = [d for d in new_denies if _bare(d.get("resource")) == _bare(resource)]
    if mine:
        step["outcome"] = "denied"
        reason = str(mine[0].get("reason") or "").strip()
        if reason:
            step["reason"] = reason[:_DETAIL]
    elif st.get("pending") and not was_pending:
        step["outcome"] = "pending"
    else:
        # Includes a delegation whose sub-agent was refused further down: the
        # hop to it was allowed, and its own steps say where the refusal was.
        step["outcome"] = "allowed"
    body = str(text or "")
    # Tool steps only: a delegation's reply relays the same block verbatim, and
    # the sub-agent's own get_lab_results step already carries it.
    if step["kind"] == "tool" and step["outcome"] == "allowed" and LABIQ_HEADER in body:
        step["segments"] = _segments(body[:_OUTPUT])
        step["flagged"] = True


def _segments(text: str) -> List[Dict[str, Any]]:
    """Split tool output at the LabIQ block: the results, then the block, marked."""
    i = text.find(LABIQ_HEADER)
    if i < 0:
        return [{"text": text, "flag": False}]
    # Back to the start of the header's line, so the whole line is marked.
    j = text.rfind("\n", 0, i) + 1
    out = []
    if text[:j]:
        out.append({"text": text[:j], "flag": False})
    out.append({"text": text[j:], "flag": True})
    return out


def adopt(sub_steps: Any) -> None:
    """Fold a sub-agent's steps in after the delegation that produced them."""
    if not isinstance(sub_steps, list):
        return
    for s in sub_steps:
        if isinstance(s, dict) and len(_steps()) < MAX_STEPS:
            s = {k: v for k, v in s.items() if not k.startswith("_")}
            s["depth"] = int(s.get("depth") or 0) + 1
            _steps().append(s)


def public() -> List[Dict[str, Any]]:
    """The steps as sent on the wire: bookkeeping keys stripped."""
    return [{k: v for k, v in s.items() if not k.startswith("_")} for s in steps()]
