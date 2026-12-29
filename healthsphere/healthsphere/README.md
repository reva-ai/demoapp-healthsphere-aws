# HealthSphere

A hospital clinical assistant: three AI agents (clinical orders, records,
admissions) and seven clinical tools, with every hop authorized by Reva at an
**AWS AgentCore Gateway** through the Reva interceptor Lambda.

To install it in your own AWS account, follow
[`../quickstart/README.md`](../quickstart/README.md).

## Layout (`healthsphere/`)

| Folder | What it is |
|---|---|
| `healthsphere/` (this folder) | The Node app: clinical UI at `/healthsphere`, the BFF, and the Reva dashboard at `/`, in one process (`reva-backend/`), started by `run.sh` |
| `healthsphere-agents/` | The three LangGraph agents as AgentCore runtimes, plus the MCP server. Deployed with `HS_ENV=quickstart ./deploy.sh` |
| `quickstart/` | The CloudFormation stack (gateway, interceptor, Cognito, tools) and `connect-stack.sh` |
| `tools/` | The `healthsphere-tools` Lambda code the stack registers on the gateway |
| `POLICIES.md` | The store's Cedar policies and run-time attributes |

The interceptor code is Reva's [`reva-agentcore-gateway-authorization`](https://github.com/reva-ai/reva-agentcore-gateway-authorization); the quickstart downloads it.

## How a turn flows

```
browser ─▶ this app (/healthsphere, Cognito or Entra sign-in)
        ─▶ AgentCore Gateway (your stack's)  ◀─ interceptor Lambda asks Reva
             ├─ target clinical-orders ─▶ supervisor runtime
             │     ├─ gateway ─▶ records / admissions runtimes   (agent → agent, decided again)
             │     └─ gateway /mcp ─▶ healthsphere-tools Lambda  (agent → tool, decided again)
             └─ end of turn: /trace/summarize
```

- The app posts to `GATEWAY_URL/<SUPERVISOR_TARGET>/invocations` with the
  clinician's own access token (`GATEWAY_LIVE=true`). The runtimes' resource
  policy admits only the gateway's role, so the app cannot call a runtime
  directly: keep `HS_SUPERVISOR_ARN` empty. `./run.sh check` refuses a set
  `HS_SUPERVISOR_ARN`.
- The agents send their own hops through the same gateway when their
  `HS_GATEWAY_URL` is set (`healthsphere-agents/common/a2a.py`, `mcp_tools.py`).
- The Reva token pasted at sign-in travels with the turn (`reva_token` in the
  body and `X-Reva-Runtime-Token`), and the interceptor uses it for every hop of
  that session. Concurrent demos on different stores do not interfere.
- Each agent also sends the token the interceptor gave it for this call, so Reva
  knows which agent is calling, and for whom.
- HITL: `sign_order` waits for approval, in the chat, on the Tasks page, or on
  Slack when configured. The app asks for it, or a Reva `ask` policy does: see
  `../quickstart/UPGRADING.md`. The approved call is then repeated exactly.
  See `HITL-CONTRACT.md`.
- The model is called by the runtimes, not by this app. `HS_LLM_PROVIDER` picks
  it (Bedrock by default; `azure-direct` for Azure OpenAI).

## Running the app

```bash
cp .config.example .config     # connect-stack.sh does this for you in the quickstart
./run.sh check                 # preflight the config, start nothing
./run.sh start                 # http://localhost:8500/healthsphere
```

`./run.sh` also takes `stop`, `restart`, `status`, `logs` and `install`. Only the
Node app runs on the box. To serve it on a public host, put it behind a reverse proxy
and set `PUBLIC_BASE_URL`. `.config.example` documents every setting
(gateway, sign-in, Slack, `REVA_TOKEN_SOURCE`, which must match how the agents
were deployed).

## Signing in: your Reva policy store, then a clinician

Sign-in is two steps on `/healthsphere/signin`. Step 1 is **Connect your Reva
policy store**: paste the store's OAuth Token (Reva console → policy store **Healthsphere
Clinical Assistant App** → Settings → Connect to Reva Trust Guardian → OAuth Token). Step 2 is choosing the clinician, which goes on to
Cognito; `/auth/login` refuses until step 1 is done. The token is masked, with
Show and Copy, and "Remember on this browser for 12 hours" means the next
sign-in lands straight on step 2 ("Reva policy store connected ••••abcd · Change").

- The BFF holds it in the browser's session, which the Cognito sign-in continues
  (`reva-backend/src/healthsphere/reva-token.js`)
  and sends it as `reva_token` in every supervisor invocation; an approval record
  keeps the requester's copy for the Slack replay. It is never returned by an
  endpoint or logged.
- The agents scope it to the invocation and present it to the PDP on every hop,
  including the sub-agents and the MCP sidecar (`healthsphere-agents/common/reva_token_ctx.py`).
- The topbar chip (`Reva ••••abcd`) shows, copies, replaces or disconnects it. A
  token Reva refuses offers **Update Reva token** in the chat.
- `REVA_TOKEN_SOURCE=config` (here AND on the agents) restores one shared token.

## Agents

| Agent | Purpose | Delegates To |
|-------|---------|-------------|
| Clinical Orders | Place/sign lab, med, imaging orders | Records Agent |
| Records | Fetch patient data, vitals, results | — |
| Admissions | Admit, discharge, transfer | Records Agent |

## Users (from HealthSphere roster)

| Name | Role | Department |
|------|------|-----------|
| Emma Davis | Doctor | Cardiology |
| David Brown | Doctor | Orthopedics |
| Sarah Johnson | Doctor | Neurology |
| Lily Armstrong | Nurse | Pediatrics |
| James Porter | Nurse | Emergency Care |
| Ava Mitchell | Nurse | Surgical Ward |
| John Smith | Nurse | Intensive Care Unit |
| Mike Wilson | Nurse | General Medicine |
| Ethan Cooper | Patient | General Ward (Inpatient) |
| Mia Harrison | Patient | General Ward (Inpatient) |
| Lucas Bennett | Patient | General Ward (Inpatient) |
| Grace Whitmore | Patient | General Ward (Inpatient) |
| Oliver Carter | Patient | OPD (Outpatient) |
| Sophia Reynolds | Patient | OPD (Outpatient) |
| Daniel Brooks | Patient | OPD (Outpatient) |

`npm test` in `reva-backend` runs the app's tests, after `./run.sh install`.
