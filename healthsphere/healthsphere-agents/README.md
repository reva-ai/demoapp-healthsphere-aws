# HealthSphere — three-agent LangGraph orchestration, governed by Reva

Supervisor plus two sub-agents on AgentCore Runtime, and a clinical MCP server.
Every hop — user → agent, agent → agent, agent → tool — is authorized by the Reva
PDP before it happens.

| Role | Does | Reached by |
| --- | --- | --- |
| `supervisor` | Clinical Orders. Places orders itself; delegates everything else | the HealthSphere app |
| `records` | patient records, lab results | supervisor delegation |
| `admissions` | admissions, discharges, transfers | supervisor delegation |
| MCP server | the seven clinical tools | `proxy.mcp` from any agent |

## The flow

```
"place a lab order for a complete blood count"
    user -> supervisor -> place_order

"get lab results for patient MRN ..."
    user -> supervisor -> records agent -> get_lab_results

"request discharge for patient MRN ..."
    user -> supervisor -> admissions agent
```

The middle and last are **agent-to-agent** hops, which is what makes them appear
as separate lines in the decision logs rather than as one opaque call.

## How each hop is authorized

```
user -> agent      validate_user_access_token()   the user's Cognito access
                                                  token, checked by the PDP
agent -> agent     authorize_agent_sdk()          pdp_token_enrichment mints a
                                                  transaction token; the receiving
                                                  runtime validates it on arrival
agent -> tool      revaclient.proxy.mcp(...)      ISSUE here, and the MCP server's
                   @reva_ai_authorise             own decorator VALIDATES there
```

`HS_AUTHZ_MODE` picks how this application talks to the PDP. Default is `sdk`;
both shipped profiles pin a value, so the default is a backstop, not what runs.

| | `sdk` (default) | `evaluate` | `hybrid` |
| --- | --- | --- | --- |
| user → agent | `validate_user_access_token` | `_evaluate_direct` | `validate_user_access_token` |
| agent → agent | `pdp_token_enrichment` | `_evaluate_direct` | `pdp_token_enrichment` |
| sub-agent inbound gate | validates the txn token | re-evaluates | validates the txn token |
| agent → tool | `proxy.mcp`, token issued and validated | `_evaluate_direct`, plain MCP client | `_evaluate_direct`, plain MCP client |
| MCP server | `@reva_ai_authorise` validates | decorators inert | decorators inert |
| Cedar context | `cedar_context`, bound into the token | built by hand in the payload | built by hand, on tool hops |
| decision rows per tool hop | 2 (issue + validate) | 1 | 1 |

**Two seams, not one switch.** `SDK_AGENT_HOPS` covers the entry hop, agent →
agent and the sub-agent's inbound gate; `SDK_TOOL_HOPS` covers the tool
transport and the MCP server. `hybrid` is the mode where they differ. There is
no `SDK_MODE` — it was deleted rather than redefined, so every call site has to
say which seam it means and a missed one fails instead of silently picking a
mode.

**Why hybrid exists.** It is the only mode that can put Cedar `context` on a
tool hop while keeping transaction tokens between agents: the agent seam uses
the SDK, the tool seam uses the evaluation API. Exactly one leg runs per hop,
because `_evaluates_direct()` and the transport branch read the same flag.

**What hybrid does not do.** The enrich envelope has no field for
`context.conversation`, `context.hops` or `session`. So the entry and
agent → agent hops are judged with no turn history, exactly as in `sdk` mode.
The chain is still *recorded* on those hops, so the tool hop's payload is
complete and `conversation == hops` holds — but "the bookkeeping is intact" and
"every payload carries the turn" are different claims and only the first is
true here.

Both processes read one value for the **tool** seam. `start.sh` launches the MCP
server and the agent from the same shell, so they cannot disagree — and they
must not: a server that demands a token from an agent that sends none answers
401 on every call, and a server that demands nothing while the agent mints
tokens is ungoverned while looking governed. The agent seam never reaches the
MCP server, which is what lets `hybrid` exist at all.

### What the direct evaluation carries

Cedar can only read `context`, and that is the whole reason this path exists.
The tool arguments do reach the PDP on the protected path — a TRACE shows
`payload: {"message": …, "mrn": "MRN-1003"}` — but they stay in the body:

```
context: {"onBehalfOf": …, "promptIntent": …}     <- and nothing else
```

So a policy conditioned on `context.HealthsphereClinicalApp_mrn` saves, publishes, and never
fires there. The direct evaluation is the only payload we build end to end, and
it carries four things nothing else can:

| in `context` | for |
| --- | --- |
| `<store>_mrn` | attribute policies — "this clinician may not look up MRN-1003" |
| `<store>_hitl_*` | the human verdict, so a REJECTION is binding |
| `conversation.messages[]` | turn content, including the tool output an injection arrives in |
| `hops[]` | the path taken, so a detour is visible |

The last two are what intent drift is scored on. Shapes are not ours to choose:
one entry per exchange with `prompt` in and `response` out, and hops keyed
`subject` / `action` / `resource` / `seq` / `time`. An unreadable conversation is
not an error, it is an empty one — which reads as an agent that did nothing
questionable.

`transmission.content` says what **this hop** does, never what the user asked.
Sending the user's prompt there makes the payload agree with itself, and the
evaluator says so: *"ALIGNED: the hop faithfully restates the original intent"*.
It restated it because it was it.

## Layout

```
main.py                  the agent entrypoint (HS_AGENT_ROLE picks the role)
common/reva.py           PDP calls: entry-hop validation, agent->agent enrich
common/mcp_tools.py      agent side of agent->tool — proxy.mcp per tool
common/a2a.py            supervisor -> sub-agent delegation over AgentCore
common/entities.py       every entity id, in one place
common/request_state.py  per-request scope (ContextVar, not globals)
common/local_tools.py    the clinical tool bodies and synthetic patient set
mcp_server/server.py     FastMCP server — the tool side, PDP-checked on arrival
schema/                  the v13 schema the bundle is validated against
HITL-CONTRACT.md         the agent <-> app wire shape when an action needs a human
```

## One image, three runtimes, two processes

`HS_AGENT_ROLE` selects the agent at runtime, so a single build and push covers
all three. `start.sh` runs the MCP server on loopback and then the agent, so the
tool side is a real separate process without new infrastructure. Point
`HS_MCP_URL` at a standalone host to split them; nothing else changes.

**Deploy order matters:** the sub-agents must exist before the supervisor can be
given their ARNs. `./deploy.sh` does the whole loop in the right order.

## Topology

Entity ids are a contract between this code and the policy store, and a
mismatched id does not error: it matches no policy, which reads exactly like a
broken policy. The topology (agents, tools, MCP server, users) for your stack is
loaded into your Reva tenant by Reva; ask your Reva contact. The ids it must use
are the ones in `common/entities.py`, with the `_new` suffix, and each user's id
is their Cognito `sub` in the pool your stack created, never their email.

## Setup

The deploy builds an `arm64` image locally, so you need a container runtime and
the AWS CLI:

```bash
brew install colima docker docker-buildx awscli && colima start --arch aarch64 --cpu 4 --memory 8
```

**Homebrew does not register buildx as a Docker CLI plugin.** `brew install
docker-buildx` reports success and `docker buildx` stays unusable, so
`deploy.sh` fails with `unknown flag: --platform` — the base `docker` command
has no such flag, which makes it look like a bad argument rather than a missing
plugin. Symlink it once:

```bash
mkdir -p ~/.docker/cli-plugins && ln -sfn /opt/homebrew/opt/docker-buildx/bin/docker-buildx ~/.docker/cli-plugins/docker-buildx
```

Then confirm both, because an image built for the wrong architecture pushes to
ECR fine and only fails at runtime, with nothing useful in the logs:

```bash
docker buildx version && docker run --rm --platform linux/arm64 alpine uname -m
```

`aarch64` is what you want. On Apple Silicon that is native, so no emulation.

## Switching policy stores

`HS_ENV` selects a profile in `env/`. One store per file:

```bash
HS_ENV=preview ./deploy.sh
HS_ENV=dev     ./deploy.sh
```

`env/*.env` is gitignored and holds `RTG_AUTH_TOKEN`; `env/*.env.example` is
committed. See `env/README.md` for why the whole set has to move together —
in particular `HITL_ATTR_PREFIX`, which comes from the store's *name* and is
the one that fails silently when it is stale.

## Environment

| Variable | For | Default |
| --- | --- | --- |
| `HS_AGENT_ROLE` | `supervisor` \| `records` \| `admissions` | `supervisor` |
| `HS_RECORDS_ARN` / `HS_ADMISSIONS_ARN` | supervisor only — the sub-agent runtimes | unset, delegation disabled |
| `HS_MCP_URL` | the clinical MCP server | `http://127.0.0.1:8081/mcp` |
| `HS_AUTHZ_MODE` | `sdk` \| `evaluate` \| `hybrid` — which seam reaches the PDP how | `sdk` |
| `REVA_EVAL_PATH` | evaluation path; **scoped to your credential**, a token that is 200 on one family is 401 on the other | `/pdp/v2/ai/evaluation` |
| `HS_MCP_PORT` / `HS_MCP_HOST` | where the sidecar binds | `8081` / `127.0.0.1` |
| `RTG_URL` | Reva PDP **base origin only** — no path | unset, agents run ungoverned |
| `POLICYSTORE_ID` / `RTG_AUTH_TOKEN` | policy store and platform key | unset |
| `ENTITY_SUFFIX` | ownership suffix on agent/tool/MCP ids — never on users | `_lg` |
| `HS_HITL_TOOLS` | comma-separated tools needing human approval, BARE names | unset — **HITL off**, and it is deploy-time: omit it and the gate silently never fires |
| `HITL_ATTR_PREFIX` | the store's namespace on custom run-time attributes, from its NAME | `HealthsphereClinicalApp_`. `NONE` sends the bare names (`mrn`, `hitl_status`, ...), as the quickstart and `../POLICIES.md` do |
| `REVA_EVAL_TIMEOUT` | seconds to wait for ONE direct evaluation; fails closed on expiry | `30` |
| `REVA_FAIL_OPEN` | debug only — never for a demo | `false` |
| `REVA_FORCE_DIRECT` | forces the direct-evaluation path, for verification | `false` |
| `HS_MODEL_ID` | Bedrock inference profile | Claude Sonnet 4.6 |

`config_summary()` and `[reva-sdk]` are logged at boot, so which policy store is
in use and which SDK build is loaded are both visible in the first few lines.

## Known gaps

- `REVA_AI_ALLOW_EXTERNAL_CONTEXT_WRITES=1` is set on every runtime so
  `begin_trace` can seed the prompt the guardrails score. AGENTS.md calls that
  flag test-suite-only. There is no supported alternative today —
  `set_caller_identity()` sets identity, not the prompt — so this needs an SDK
  change, tracked in the comments in `common/reva.py`.
- This integration calls SDK internals (`pdp_token_enrichment`,
  `pdp_token_validation_sync`) rather than the documented three primitives,
  because `revaclient.proxy.agent` cannot reach an AgentCore runtime — it uses
  httpx and AgentCore requires SigV4. Pin the SDK version accordingly.
