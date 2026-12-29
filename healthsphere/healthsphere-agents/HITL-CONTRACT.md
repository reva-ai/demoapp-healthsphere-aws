# HITL wire contract

This is the wire format between the app and the agent. For how the whole
approval loop is actually built — the Slack app, signature verification,
identity resolution, and the Cedar policy that makes a rejection binding —
see `SLACK-HITL-GUIDE.md`.

The shape passed between the agent runtime (`healthsphere-agents`) and the
clinical app (`healthsphere-agentic`) when an action needs a human.

**This file is committed to both repos and must stay identical.** The two sides
are deployed separately — the agents to AgentCore, the app to Render — so
nothing but this document stops them drifting.

---

## The join key

**`session_id`**, and it must equal the AgentCore `runtimeSessionId`.

The app computes it once, stores it on the approval record, and reuses it
verbatim on the replay. It must **not** be recomputed: `sessionIdFor()` derives
it from the trace id and pads to 33 characters, so recomputing invites a
mismatch that would silently address a different session.

---

## 1. Pending — agent to app

Returned when a gated tool is reached and nobody has decided yet. **Nothing has
been executed and no transaction token has been minted.**

The fields are **flat**, not nested under `pending`, and the tool is named by
`action` using its **bare** name — the name an MCP `tools/call` carries, not the
suffixed entity id. This document said otherwise until 2026-08-15; both
implementations always did it this way.

```json
{
  "output": {
    "message": "This action needs a second clinician to approve it before it can be carried out.",
    "role": "supervisor"
  },
  "status": "pending_approval",
  "action": "patient_discharge",
  "arguments": { "mrn": "MRN-1004", "destination": "home" },
  "display_message": "This action needs a second clinician to approve it before it can be carried out.",
  "requester": "<user id of the clinician who asked>",
  "session_id": "<runtimeSessionId — the join key>",
  "prompt": "<the user's original words>",
  "approval_token": "<Reva's token, only when a Reva ask policy raised this>",
  "approval_expires_at": "<when that token expires>"
}
```

`approval_token` is a credential. The app keeps it on its server: it never reaches
the browser, Slack or a log.

`display_message` is what a clinician sees. It never contains the words Cedar,
PDP, Reva, policy store or governance.

### When the gated tool belongs to a sub-agent

`sign_order` is the supervisor's. `request_discharge` and `patient_discharge`
belong to **admissions** — a different runtime, with its own request state.

The gate therefore fires in one process and this block is emitted from another,
so both directions have to cross the agent-to-agent call explicitly:

| direction | what crosses | without it |
|---|---|---|
| up | the pending block, re-raised in the supervisor's request state | the supervisor answers with prose; no approval record, no Slack card |
| down | `hitl` on the A2A payload | the approved action re-enters the sub-agent with no verdict and pends **again**, forever |

Nothing about the app-facing shape changes — the supervisor emits exactly the
block above either way. This is only a note that a gated tool moving between
agents is a wire change, not a config change.

## 2. Resume — app to agent

Sent when someone decides. Same `session_id`, so the trace continues.

```json
{
  "input": { "prompt": "<the original prompt, verbatim>" },
  "actor_id": "<requester's user id>",
  "actor_name": "...", "actor_role": "...", "actor_email": "...",
  "hitl": {
    "status": "approved" | "rejected",
    "approver": "<approver's user id>",
    "approval_id": "<the app's approval record id>",
    "action": "<the tool that was decided on>",
    "arguments": { "<exactly as they were shown>": "" },
    "approval_token": "<Reva's token, only when approved>"
  }
}
```

With `action` present, and the tool one of the agent's own on the gateway route, the
agent repeats exactly that call. Otherwise it runs the prompt again.

`approver` is the **user id Reva knows** (the Cognito `sub`, or the Entra object
id), not a display name and not a Slack user id.
An approver who cannot be mapped to one is not an approver, and the approval
is refused.

## 3. Terminal — agent to app

Normal shape. On rejection the refusal is business-contextual, and the Cedar
forbid — not the application — is what stopped it.

```json
{ "output": { "message": "...", "role": "supervisor" } }
```

---

## What the verdict becomes inside the agent

| | |
|---|---|
| `hitl.status` | `HealthsphereClinicalApp_hitl_status` in Cedar `context` |
| `hitl.approver` | `HealthsphereClinicalApp_hitl_approver` |
| `hitl.approval_id` | `HealthsphereClinicalApp_hitl_approval_id` |

The prefix comes from the policy store's application name and is set by
`HITL_ATTR_PREFIX`, derived from the store name by stripping spaces and
underscores. **Change the store's name and this changes**, and a
mismatch produces no error — the forbid simply never matches.

Carried on whichever leg authorizes the **tool** hop, and both can carry it:

- `evaluate` and `hybrid` — hand-built `context` on the direct evaluation.
- `sdk` — `cedar_context` bound into the transaction token by `proxy.mcp`
  (`common/mcp_tools.py:359` merges `_hitl_context()` into it).

Exactly one of the two runs per hop, so the verdict reaches Cedar in every mode.
An earlier version of this file said the SDK path could not carry it and that a
rejection would be silently ignored — that was wrong, and it would lead a reader
to think HITL is unenforceable under `sdk`.

What genuinely cannot carry it is the **agent** seam. `pdp_token_enrichment`'s
envelope has no context field at all, so the entry hop and agent-to-agent
hops never see the verdict in any mode. That is why the gate is enforced on the
tool hop and nowhere else.

The approval is **not** recorded as a separate hop — see deviation 4. Who
decided is carried on the tool hop's own decision, in the context attributes
above, and nowhere else.

---

## Which tools are gated

`HS_HITL_TOOLS`, an env var read by `common/entities.py`. Empty disables HITL.

**It is not in any env profile, and it defaults to empty.** `deploy.sh` forwards
it only when it is already exported, so `HS_ENV=dev ./deploy.sh` ships with the
gate OFF and nothing says so — the order is placed *and* signed with no approval
step. Export it on every deploy, or pin it in `env/*.env`:

    HS_ENV=dev HS_AUTHZ_MODE=hybrid HS_HITL_TOOLS=sign_order ./deploy.sh

Names are **bare** — `sign_order`, not `sign_order_lg`. An MCP `tools/call` names
the method, so a suffixed entry silently never matches and the tool just runs.

**This is a known deviation from the original spec**, which requires the PDP to
return a pending obligation and forbids the application holding a list of risky
actions. The PDP returns `{decision, threadId}` and no obligation field, so the
app-side list is currently the only mechanism. The topology's
`requiresHumanApproval` should mirror this list, so the store and the code agree.

`place_order` is deliberately **not** gated: gating it stops the intent-drift
scenario before the risky action it exists to demonstrate.

## Known deviations from the original spec

1. **No LangGraph checkpointer.** The turn is replayed rather than resumed.
   Verified empirically: three invocations with the same `runtimeSessionId`
   landed on **two different microVMs**, so `MemorySaver` would lose suspended
   state and the resume would fail silently. A correct implementation needs a
   DynamoDB-backed checkpointer.
2. **The PDP returns no HITL obligation**, so the gated list lives in the app.
3. **Maker-checker is off.** The spec requires approver ≠ requester; the later
   instruction was that anyone in the channel may approve, including the
   requester. Controlled by `HS_HITL_MAKER_CHECKER`.
4. **The approval is not a hop in the decision log.** An earlier draft of this
   file said the agent records `approveAction` / `rejectAction` against an
   `Approval` resource. It does not, and there is no plan to. The verdict, the
   approver and the approval id all reach the PDP as context attributes on the
   tool hop's own decision — the direct evaluation under `evaluate` and
   `hybrid`, the Issue Token's `cedar_context` under `sdk` — which is what the
   forbid policy reads; a second
   entity and a second decision would add a row to the log without adding a
   control. Read the approver off the tool hop, not off a hop of its own.
