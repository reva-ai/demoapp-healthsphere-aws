# Human approval in Slack, for an agent governed by a PDP

A clinician asks the assistant to sign an order. The agent stops, posts a card to
Slack, and waits. A second clinician clicks **Approve**. The agent replays the
turn, and this time the tool runs — with the approver's identity attached to the
authorization decision.

This is how that is built, end to end, and which parts are load-bearing.

Companion documents: `HITL-CONTRACT.md` is the wire contract between the app and
the agent (message shapes, the join key). This guide is the implementation
around it — Slack, identity, and the policy that makes a rejection binding.

---

## The shape of it

Four moving parts, and it matters which one does what:

```
  clinician ── ask ──▶ app ── invoke ──▶ agent
                                          │  gate: this tool needs approval
                                          │  nothing is issued, nothing runs
                        pending ◀─────────┘
      app: create record ──▶ Slack card
                                  │
                        approver clicks
                                  ▼
      app: verify signature, resolve identity, record verdict
                                  │
                     replay the turn ──▶ agent (carrying the verdict)
                                          │  gate passes
                                          │  verdict → Cedar context
                                          ▼
                                        PDP decides
```

**The pause is the application's. The refusal is the policy's.** The agent stops
before a rejected action because a gate says so; a *rejection* is only binding
because Cedar denies it. Those are two different mechanisms and both must be
built — see [Making a rejection binding](#making-a-rejection-binding), which is
where most of the risk lives.

---

## Part 1 — the agent stops

The gate sits inside the per-tool wrapper, before anything else in the tool body:
before any PDP call, before a transaction token is minted, before the MCP
request. `common/mcp_tools.py:189`:

```python
gated  = tool_name in entities.REQUIRES_APPROVAL_TOOLS
verdict = (st.get("hitl") or {}).get("status")

if gated and not verdict:
    reva.set_pending({...})
    return "This action needs a second clinician to approve it..."
```

**Read that condition carefully: it asks whether anyone has been *asked*, not
whether they said *yes*.** A `rejected` verdict passes this gate exactly as an
`approved` one does. That is deliberate — the agent is not the enforcement point
— but it means a rejection that Cedar does not deny is a rejection that does not
happen. Hold that thought.

The tool returns an ordinary string to the model, which keeps talking. The real
signal travels out of band, through request-scoped state:

```python
reva.set_pending({
    "tool": tool_name,              # BARE MCP method: sign_order
    "arguments": dict(kwargs),
    "display_message": msg,
    "requester": st.get("principal"),          # the Cognito sub
    "session_id": st.get("session_id"),
    "prompt": st.get("trace_prompt") or st.get("prompt", ""),
})
```

`trace_prompt` rather than `prompt`, deliberately: the approval card shows a
human what was asked, and the actor line the app prepends for the model is
scaffolding, not part of the request.

Two properties worth copying:

- **One writer.** `set_pending()` refuses to overwrite and logs loudly instead.
  A model that calls two gated tools in one turn puts only the first on the wire;
  the second becomes a log line rather than silence. Both the in-process gate and
  a sub-agent's re-raised approval go through this one function.
- **Request-scoped, not global.** `st` is a `ContextVar` scope. This replaced
  module-level dicts after two overlapping requests put one clinician's patient
  data into another's authorization payload.

The entrypoint drains the slot *after* the graph finishes and returns a flat
response with `status: "pending_approval"` alongside the model's prose.

### The sub-agent case

A gated tool may live in a sub-agent reached over an agent-to-agent call, so the
verdict has to travel there. `entities.has_gated_tool(role)` decides whether to
forward it:

> This NARROWS the reach of a verdict. It does not BIND it: two gated tools in
> the same agent still share one verdict, and the approved arguments are not
> re-checked.

Worth being precise about what that means. The verdict is
`{status, approver, approval_id}` — it names no action. **Any runtime holding one
can satisfy any gate it has.** Forwarding it only to agents that own a gated tool
limits the blast radius; it does not make the approval specific to the action
that was approved. Binding it properly needs the approved action and arguments to
travel back with the verdict and be re-checked. That is a change to the contract,
and it has not been made.

---

## Part 2 — the card

No Slack SDK. Three calls to `https://slack.com/api/<method>` with a bot token
(`src/integrations/slack.js:50`), which needs Node 18+ for global `fetch`.

`chat.postMessage` returns the message `ts`, which is stored on the record
(`setSlackTs`) and later used to update the card in place so a decided request
stops looking actionable.

The buttons carry the verdict in `action_id` and the approval id in `value`:

```js
{ type: "button", style: "primary",
  text: { type: "plain_text", text: "Approve" },
  action_id: "approval_approve", value: rec.approval_id }
```

**No PHI on the card.** It carries the approval id, the action, the requester and
a *redacted* patient reference — `MRN-1004` becomes `MRN••04`. The clinical
detail stays in the app. `SLACK_REDACT_PHI=false` turns redaction off so the
difference can be shown both ways in a demo; it should never be off anywhere
real. Slack is a different trust boundary from your application, and an approval
card is exactly the kind of thing that gets forwarded.

**A Slack failure must not block the approval.** The post is wrapped so that an
outage degrades to the in-app queue rather than stranding the turn:

```js
} catch (e) {
  // Slack is one route to a decision, not the only one.
  console.warn("[approvals] slack post failed: " + e.message);
}
```

---

## Part 3 — the click comes back

### Mount the raw body first, or nothing works

This is the single most load-bearing line of plumbing in the whole feature
(`src/server.js:13`):

```js
// MUST come before express.json(). Slack signs the RAW request body, and the
// global JSON middleware consumes and discards it — after which the HMAC can
// never be reproduced and every interactivity POST fails verification for a
// reason that looks like a wrong signing secret.
app.use("/healthsphere/slack/interactivity",
        express.raw({ type: "*/*", limit: "1mb" }));

app.use(express.json());
```

Slack sends `application/x-www-form-urlencoded` with a single `payload` field
containing JSON — hence `type: "*/*"`. The parser path is written absolutely in
`server.js` while the route is relative inside a mounted router; the two are
coupled by hand, so moving either breaks verification silently.

### Verify the signature — it is the only authentication

The interactivity endpoint has no session guard, and correctly so: a Slack click
carries no browser session. That makes the HMAC the *sole* gate on an endpoint
that decides whether a clinical action proceeds.

```js
const age = Math.abs(Date.now() / 1000 - Number(timestamp));
if (!Number.isFinite(age) || age > 300) return false;
const base = `v0:${timestamp}:${rawBody}`;
const mine = "v0=" + crypto.createHmac("sha256", SIGNING_SECRET)
                            .update(base).digest("hex");
return a.length === b.length && crypto.timingSafeEqual(a, b);
```

Five-minute replay window, constant-time comparison, and a `false` return if the
secret is unset — so a misconfigured deployment refuses clicks rather than
accepting them. Copy all four properties.

### Resolve who clicked, into the identity the PDP uses

A Slack display name is not an identity. Three hops:

```
Slack user id ──users.info──▶ email ──SLACK_APPROVER_MAP──▶ clinician email
                                                    │
                                          Cognito ListUsers
                                                    ▼
                                              the `sub`
```

The alias table exists because real Slack accounts live on a corporate domain
while demo clinicians are Cognito users on `healthsphere.com`. Without a mapping
every approver is unattributable and every decision is refused. In a real
deployment the Slack workspace and the identity provider are the same directory
and the table should be empty.

**Failures fail closed.** An unmappable clicker is not an approver:
`unknown_approver`, and the decision is refused. Guessing is not an option when
the output becomes an audit record.

Requires the `users:read.email` scope, and a workspace that does not hide email.

---

## Part 4 — the record

`approvals.js`. A record is created *before* the Slack post, so the approval
exists even if Slack never receives it.

`decide()` validates in this order, and each rejection is a distinct error the
clicker is told about:

| check | error |
|---|---|
| record exists | `not_found` |
| not past TTL | `expired` |
| still `pending` | `already_decided` |
| approver resolved to a principal | `unknown_approver` |
| not self-approval *(only if maker-checker on)* | `self_approval` |
| verdict is approve/reject | `bad_verdict` |

Telling the clicker *why* their click did not count matters: a refused decision
that does nothing is indistinguishable from a broken integration.

What travels back to the agent is deliberately small:

```js
function hitlFor(rec) {
  if (rec.status !== "approved" && rec.status !== "rejected") return null;
  return { status: rec.status, approver: rec.approver, approval_id: rec.approval_id };
}
```

Three fields, and `null` until a decision exists — mirroring the Cedar rule that
an absent attribute means *nobody has been asked*, not *pending*.

### Maker-checker is off by default

```js
const makerCheckerRequired = () =>
  String(process.env.HS_HITL_MAKER_CHECKER || "").toLowerCase() === "true";
```

Off, because a demo needs one person to drive both halves. The original spec
requires it and calls it non-negotiable, which is why this is a switch rather
than a decision made in code. **Turn it on anywhere real.** Note the Slack card
says "requires a second clinician" regardless, so with the switch off the card is
telling the reader something the system is not enforcing.

### The store is in memory

```js
const APPROVALS = new Map();
const TTL_MS = 30 * 60 * 1000;
```

Approvals do not survive a backend restart, and do not work across more than one
instance — a click can land on a process that has never heard of the record.
Fine for a demo, and the first thing to replace for anything else. The TTL is
enforced on read rather than by a sweeper.

---

## Making a rejection binding

**This is the part that is easy to get wrong and hard to notice.**

The agent's gate does not enforce rejection. The verdict is flattened into Cedar
context on the tool hop and the policy has to do the work:

```python
out = {f"{pfx}hitl_status": status}
if hitl.get("approver"):    out[f"{pfx}hitl_approver"]    = hitl["approver"]
if hitl.get("approval_id"): out[f"{pfx}hitl_approval_id"] = hitl["approval_id"]
```

Three things must all be true, and each fails silently on its own:

**1. The attributes must exist on the store's schema as Run Time Attributes.**
Sending one that does not exist fails schema validation, and the PDP reports that
as `authorization denied by policy` — a *denial*, not a schema error. So a typo
sends you to your policies, which are fine.

**2. The prefix must match the policy store's name.** Strip spaces and
underscores from the display name, keep the casing, append `_`:
`Healthsphere Clinical App` → `HealthsphereClinicalApp_`. Rename the store and
this changes, and a mismatched attribute is not an error — the policy's `has`
guard just never matches, and the rejection stops binding.

**3. The forbid policy must name the qualified tool entity.**

The only Cedar text in either repository is a docstring, and **copying it
verbatim produces a policy that matches nothing.** It reads:

```
forbid (principal, action == Action::"invokeTool",
        resource == AgenticAI::Tool::"place_order_lg")
when { context.hitl_status == "rejected" };
```

Two defects. The entity id is qualified — `healthsphere-mcp_lg/place_order_lg`,
not the bare method — and the context key is prefixed. What you want is:

```
forbid (principal, action == Action::"invokeTool",
        resource == AgenticAI::Tool::"healthsphere-mcp_lg/sign_order_lg")
when { context.HealthsphereClinicalApp_hitl_status == "rejected" };
```

### Prove it, do not assume it

All three failures are silent, so test the policy directly rather than trusting
that it published. Post an evaluation for the gated tool with the verdict varied
and nothing else:

| `context` | expected |
|---|---|
| `{}` | allow — nobody has been asked |
| `<prefix>hitl_status = "approved"` | allow |
| `<prefix>hitl_status = "rejected"` | **deny** |
| `hitl_status = "rejected"` *(unprefixed)* | allow — and this is the trap |

Run on the preview store on 27 Aug, that is exactly what came back: the first
three behaved, and the unprefixed rejection **allowed**. One missing prefix is
the difference between a binding refusal and a rejection that quietly does
nothing.

---

## Configuration

**App**

| variable | for |
|---|---|
| `SLACK_BOT_TOKEN` | `xoxb-…`, posts the card and reads user email |
| `SLACK_SIGNING_SECRET` | verifies the click — without it every click is refused |
| `SLACK_APPROVALS_CHANNEL` | where cards go |
| `SLACK_REDACT_PHI` | defaults to redacting; `false` only for a demo |
| `SLACK_APPROVER_MAP` | `slackEmail=clinicianEmail,…`; empty when the directories match |
| `APP_PUBLIC_URL` | the card's link back into the app |
| `COGNITO_USER_POOL_ID` | falls back to the last segment of `COGNITO_ISSUER` |
| `HS_HITL_MAKER_CHECKER` | `true` to forbid self-approval — **on, anywhere real** |

**Slack app**

- Bot scopes `chat:write` and `users:read.email`
- Interactivity enabled, request URL `https://<host>/healthsphere/slack/interactivity`
- The bot invited to the approvals channel

**Agent**

| variable | for |
|---|---|
| `HS_HITL_TOOLS` | comma-separated **bare** tool names, e.g. `sign_order` |
| `HITL_ATTR_PREFIX` | the store-name prefix; a code default, not a deploy flag |

`HS_HITL_TOOLS` deserves its own warning. It defaults to empty, and empty means
**HITL is entirely off** — no gate fires, no card is ever posted, and nothing
says so. You can build all of this, deploy, and never see a single pending
request. It is also deploy-time: `update-agent-runtime` replaces the whole
environment block, so a deploy that omits it silently ungates the tool. Pin it in
your env profile.

And the names must be **bare**. An MCP `tools/call` names the method
(`sign_order`); the topology entity is `sign_order_lg`. A suffixed entry in
`HS_HITL_TOOLS` never matches, and the tool just runs.

**Topology** — `requiresHumanApproval` on the tool row is the policy store's own
declaration of which tools need a human, and the code's gate list is supposed to
mirror it.

> Note, honestly: in the committed bundle every tool including `sign_order_lg`
> (risk tier CRITICAL) has `requiresHumanApproval=false`, while `HS_HITL_TOOLS`
> gates `sign_order`. The comment at `mcp_tools.py:188` says the gate "mirrors
> the topology's requiresHumanApproval"; today it does not. Generate both from
> one source, or they drift — and this drift is silent in the direction that
> matters.

---

## Known gaps

Stated plainly, because each is a real limitation rather than an oversight:

- **The verdict names no action.** Any gated tool in a runtime holding a verdict
  can consume it, and the approved arguments are never re-checked. Binding it
  needs the action and arguments to travel back and be verified on replay.
- **Rejection depends entirely on Cedar.** The agent's gate passes a rejected
  verdict through. No policy, no prefix, or no schema attribute means a rejection
  that does nothing.
- **One pending per turn.** The second gated call in a turn is dropped to a log
  line.
- **In-memory store.** No restart survival, no multi-instance.
- **Maker-checker off by default**, while the card claims a second clinician is
  required.
- **Slack is effectively the only decision surface.** The in-app decide and list
  endpoints exist and are wired, but nothing in the shipped clinical UI calls
  them.
- **The PDP returns no pending obligation.** The original spec has the PDP say
  "this needs approval"; it returns `{decision, threadId}` and no obligation
  field, so the application holding a list of gated tools is the only mechanism
  available. `HITL-CONTRACT.md` records this as a known deviation.
