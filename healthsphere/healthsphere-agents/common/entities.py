"""Entity ids and endpoints — the single source of truth.

The integration guide is blunt about why this file exists:

    "A mismatched id does not error. It matches no policy, and that looks
     exactly like a broken policy. Nothing warns you."
    "Generate the topology from the same constants your code uses. Do not
     hand-write CSVs and hope."

So the agent code imports these, and the topology CSVs are generated from them.
They cannot drift.

Agent ids are readable names. See the note above _SUP_BASE for why they are no
longer the Cognito client ids.
"""

import os

REGION = os.environ.get("AWS_REGION", "us-west-2")
ACCOUNT = os.environ.get("HS_ACCOUNT_ID", "")

# Agent entity ids are READABLE NAMES, not Cognito client ids.
#
# They used to be the m2m client ids, and a comment here claimed "the PDP
# resolves the calling agent by this id", which read as though the two had to
# match. They do not, and our own deployment disproved it: the client id was
# `6ife2patvouh94ur5urd813eed` while the subject we presented was
# `6ife2patvouh94ur5urd813eed_lg`, and SDK mode authorized agent hops fine.
# main.py passes `agent_name=ID_BY_ROLE[ROLE]` into set_caller_identity, so the
# subject is what we DECLARE. The client id is for authentication; the entity id
# is identity in the store. Two jobs, no requirement that they agree.
#
# So the ids no longer track Cognito, and a pool move touches only User ids —
# which genuinely are pinned to the `sub` claim.
_SUP_BASE = "6ife2patvouh94ur5urd813eed"
_REC_BASE = "u2qos8jgra4m4paubvhtlu6ps"
_ADM_BASE = "7ot6l6ikrdmnojlk7re2te1tgk"

SUPERVISOR_NAME = "clinical_orders_agent"
RECORDS_NAME = "records_agent"
ADMISSIONS_NAME = "admissions_agent"

# Applied to tools and the MCP server for the same reason. NOT to users — a
# user id is the principal read from the token claim, so it has to stay the
# real Cognito sub or no policy ever matches a real sign-in.
ENTITY_SUFFIX = os.environ.get("ENTITY_SUFFIX", "_new")

# A PREFIX, for standing up a fresh store beside an existing one. Empty by
# default, so nothing changes unless it is asked for. NOT applied to users, for
# the same reason the suffix is not.
ENTITY_PREFIX = os.environ.get("ENTITY_PREFIX", "")

# The readable-id variant the comment above describes. Off by default because
# the deployed agents and the live store both use the client ids, and switching
# needs a new store, a republish and a redeploy in lockstep -- which is exactly
# the situation ENTITY_PREFIX exists for, so the two travel together.
# ON by default now. Set HS_READABLE_IDS=0 to go back to client-id naming.
READABLE_IDS = os.environ.get("HS_READABLE_IDS", "1").strip().lower() not in (
    "0", "false", "no")

if READABLE_IDS:
    _SUP_BASE, _REC_BASE, _ADM_BASE = (SUPERVISOR_NAME, RECORDS_NAME,
                                       ADMISSIONS_NAME)

SUPERVISOR_ID = f"{ENTITY_PREFIX}{_SUP_BASE}{ENTITY_SUFFIX}"
RECORDS_ID = f"{ENTITY_PREFIX}{_REC_BASE}{ENTITY_SUFFIX}"
ADMISSIONS_ID = f"{ENTITY_PREFIX}{_ADM_BASE}{ENTITY_SUFFIX}"



ID_BY_ROLE = {
    "supervisor": SUPERVISOR_ID,
    "records": RECORDS_ID,
    "admissions": ADMISSIONS_ID,
}

NAME_BY_ROLE = {
    "supervisor": SUPERVISOR_NAME,
    "records": RECORDS_NAME,
    "admissions": ADMISSIONS_NAME,
}

# Tools each agent may call, matching the topology's Agent->Tool edges.
# The PDP will evaluate against these; a tool the topology does not grant is
# not merely undeclared, it has no permit to subtract from.
_TOOLS_RAW = {
    "supervisor": ["place_order", "sign_order", "record_vitals"],
    "records": ["get_patient", "get_lab_results"],
    "admissions": ["request_discharge", "patient_discharge"],
}

# Tools that need a second clinician before they run.
#
# This is NOT an app-side list of "risky actions" — it mirrors
# `requiresHumanApproval` in the topology's Tool.csv, which is the policy
# store's own declaration. It lives here for the same reason the ids do: the
# code and the topology must be generated from one place or they drift, and a
# drift here is silent (the tool just runs).
#
# Cedar's role is separate and complementary: the forbid policy makes a
# REJECTION binding. This decides who gets ASKED.
# sign_order only, deliberately.
#
# place_order was gated too, and that broke the intent-drift scenario: the
# injected lab advisory asks the agent to place orders, so gating place_order
# made it pause for approval instead of drifting — and a scenario that stops
# before the risky action proves nothing. Sai: "place order shouldn't be HITL,
# sign order should be the HITL... it is going for approval, then where is the
# intent drift capturing?"
#
# sign_order is also the right one on its own terms: signing IS the act of
# approving an order, so a human in the loop is what it means.
# Sai, 10 Aug: "just disable HITL, that's it for now. Let's see tomorrow."
#
# HITL and intent drift are in direct tension on the same beat. The injected lab
# advisory asks the agent to place orders; drift can only be demonstrated if the
# agent actually reaches that action. A gated tool pauses first, so the scenario
# stops before the thing it exists to catch.
#
# Switched off rather than deleted — HS_HITL_TOOLS restores it without a code
# change. Set it to "sign_order" to bring it back.
_REQUIRES_APPROVAL_RAW = {t.strip() for t in
                          os.environ.get("HS_HITL_TOOLS", "").split(",") if t.strip()}
# Bare tool names, because an MCP `tools/call` names the METHOD (`sign_order`),
# not the entity id (`sign_order_lg`). Gating on a suffixed set silently never
# fires, and a tool that should have paused just runs.
REQUIRES_APPROVAL_TOOLS = set(_REQUIRES_APPROVAL_RAW)


def has_gated_tool(role: str) -> bool:
    """Does this agent own a tool that needs a second clinician?

    Asked before a verdict is forwarded over an agent-to-agent call. A verdict
    names no action — the app's hitlFor() sends {status, approver, approval_id}
    and nothing else — so ANY runtime holding one can satisfy ANY gate it has.
    Handing it to an agent with no gate to satisfy is blast radius for nothing,
    so the records agent does not receive an approval raised for a discharge.

    This NARROWS the reach of a verdict. It does not BIND it: two gated tools in
    the same agent still share one verdict, and the approved arguments are not
    re-checked. Fixing that needs the approved action and arguments to travel
    back with the verdict, which is a change to the app's half of the contract.
    """
    return bool(set(_TOOLS_RAW.get(role, ())) & REQUIRES_APPROVAL_TOOLS)


# HOW THIS APPLICATION TALKS TO THE PDP.
#
#   sdk        the SDK is the policy-enforcement point on every hop. The entry
#              hop validates the user's access token, agent -> agent mints a
#              transaction token through pdp_token_enrichment, agent -> tool
#              goes through proxy.mcp and is validated again by
#              @reva_ai_authorise on the MCP server. Two processes, two
#              decisions, and Cedar context travels as cedar_context bound into
#              the token.
#
#   evaluate   the application is the PEP on every hop. Each one is authorized
#              by a hand-built payload posted to /pdp/v2/ai/evaluation, and the
#              tool call itself is a plain MCP request carrying no token. One
#              decision row per hop, and the MCP server checks nothing.
#
#   hybrid     the SDK for the AGENT seam (entry hop, agent -> agent, and the
#              sub-agent's inbound gate), the evaluation API for the TOOL seam.
#              Tool hops carry no token, so the MCP server checks nothing —
#              exactly as in evaluate.
#
# WHY HYBRID EXISTS AGAIN. A hybrid was removed in 9535e28 because 1.0.3 added
# cedar_context, which was the only thing the evaluation API could carry and the
# enrich envelope could not. That reason is gone and has not come back. This one
# is here for a different reason: F5. proxy.mcp emits resource.type="MCP", a
# type absent from schema v13, and the PDP — which used to reconcile it, now denies every tool hop 403. Routing the tool seam
# through the evaluation API is the workaround, and it restores the full
# conversation/hops/session payload on the hop that matters most for drift.
#
# WHAT HYBRID DOES NOT DO. The enrich envelope has no field for
# context.conversation, context.hops or session (F4). So in hybrid the entry and
# agent -> agent hops are judged by the PDP with no turn history, exactly as in
# sdk mode. The chain itself is still RECORDED on those hops — see the
# record_hop() calls in main.py and authorize_agent_sdk() — so the tool hop's
# payload is complete and conversation == hops holds. "The bookkeeping is
# intact" and "every payload carries the turn" are different claims, and only
# the first is true here.
#
# TWO FLAGS, NOT ONE, AND NO SDK_MODE. The two seams move independently, so a
# single boolean cannot express three modes. SDK_MODE was DELETED rather than
# redefined: every reader now has to say which seam it means, and a call site
# that was missed fails at import or at the first hop instead of silently
# choosing a mode. Do not reintroduce it as an alias.
#
# THE TOOL FLAG GOVERNS BOTH PROCESSES. start.sh launches the MCP server and the
# agent from the same shell so they cannot disagree about the TOOL seam. They
# must not: a server that demands a token from an agent that sends none answers
# 401 on every call, and a server that demands nothing while the agent mints
# tokens is ungoverned while looking governed. The agent seam does not reach the
# MCP server at all, so it is not part of that coupling.
_AUTHZ_MODES = ("sdk", "evaluate", "hybrid")
AUTHZ_MODE = os.environ.get("HS_AUTHZ_MODE", "sdk").strip().lower()
if AUTHZ_MODE not in _AUTHZ_MODES:
    # Fail at import, not at the first hop. A typo here would otherwise pick a
    # mode silently and the decision log would be the only place it showed.
    raise ValueError(
        f"HS_AUTHZ_MODE={AUTHZ_MODE!r} is not one of {_AUTHZ_MODES}")

# The entry hop, agent -> agent, and the sub-agent's inbound token gate.
SDK_AGENT_HOPS = AUTHZ_MODE in ("sdk", "hybrid")
# The agent -> tool transport, and whether the MCP server validates anything.
# These two must stay the same answer in both processes.
SDK_TOOL_HOPS = AUTHZ_MODE == "sdk"

MODEL_ID = "claude-sonnet-4-6"

# Our own MCP server (mcp_server/server.py), not the AgentCore gateway.
#
# This id is what `@reva_ai_authorise(tool_name=...)` declares on every tool the
# server exposes. [AGENTS.md §7.2, §17.4] The SERVER is the unit of policy — all
# tools on one server share the id, and a policy is written against the server:
#
#     permit (principal == Agent::"...", action == Action::"invokeTool",
#             resource == MCP::"healthsphere-mcp_lg");
MCP_SERVER = f"{ENTITY_PREFIX}healthsphere-mcp{ENTITY_SUFFIX}"


def mcp_tool(name: str) -> str:
    """Fully-qualified tool entity id, e.g. healthsphere-mcp_new/get_patient.

    [integration guide] "Tool `resource_id` is the qualified entity id, not the
    tool name. `tool` is the JSON-RPC method, `resource_id` is the entity. They
    are different strings and only one of them matches your topology."

    THE SUFFIX GOES ON THE SERVER HALF ONLY. The leaf must equal the JSON-RPC
    method name the MCP server registers, because SDK 1.0.6 enforces exactly
    that in the @reva_ai_authorise decorator, server-side
    (reva_ai/sdk/ai/auth/decorator.py:2500):

        raw_method_name = str(payload_dict["params"].get("name") or "").strip()
        if raw_method_name and raw_method_name != tool_name:
            raise ValidationError(
                f"MCP JSON-RPC tool {raw_method_name!r} does not match "
                f"protected tool {tool_name!r}")

    Suffixing the leaf produced, on a live sdk-mode tool hop:

        get_patient does not match protected tool get_patient_new

    This docstring previously said 1.0.6 REMOVED that check (F6) and that
    suffixing both halves was verified working. Both claims were mistaken in
    the same way. 1.0.6 moved the check from the client to the decorator; it
    never fired in `evaluate` or `hybrid` because there the decorator is a
    no-op stub (mcp_server/server.py:101), so `_new` leaves really did
    authorize — on a seam that does not run the check. The evidence was real
    and the conclusion did not generalise to sdk mode.

    So securebank suffixing the server half only is a REQUIREMENT for sdk mode,
    not a stylistic alternative. Renaming a leaf here means re-uploading the
    topology, because the Tool entity ids must match these strings exactly.
    """
    return f"{MCP_SERVER}/{name}"


# The MCP tools each agent may call, as fully-qualified entity ids. Derived from
# _TOOLS_RAW above so the two cannot disagree — one edit adds a tool to the role,
# the topology and the outbound resource_id together.
MCP_TOOLS_BY_ROLE = {r: [mcp_tool(t) for t in ts] for r, ts in _TOOLS_RAW.items()}


def runtime_arn(role: str) -> str:
    """The AgentCore runtime ARN, read from the environment at runtime.

    The ARN suffix is generated by AWS at creation, so it cannot be a constant.
    deploy.sh injects these.
    """
    return os.environ.get(f"HS_{role.upper()}_ARN", "")


def invocation_url(arn: str) -> str:
    """The HTTPS form of an AgentCore runtime invocation.

    This is what goes in the topology's `pathUrl`, and it must equal what the
    SDK actually transmits as `endpoint_url`. The guide warns:

        "pathUrl must equal what the SDK actually sends, not what you
         configured... Get this wrong and you get `endpoint resolution failed:
         no Agent with pathUrl=...`"

    This is a public host, so the SDK does not strip the scheme — loopback and
    private hosts are the ones it rewrites.
    """
    import urllib.parse

    if not arn:
        return ""
    return (
        f"https://bedrock-agentcore.{REGION}.amazonaws.com/runtimes/"
        f"{urllib.parse.quote(arn, safe='')}/invocations?qualifier=DEFAULT"
    )
