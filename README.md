# HealthSphere on AWS: a Reva demo app

HealthSphere is a hospital clinical assistant: three AI agents (clinical orders, records, admissions) and seven
clinical tools, running on **Amazon Bedrock AgentCore**. Every call between them, agent to agent and agent to tool,
goes through an AgentCore Gateway where Reva's interceptor asks Reva whether it may go on.

This repository installs the whole demo in **your own AWS account**:

1. One CloudFormation stack: the gateway, the Reva interceptor Lambda, a Cognito pool with the sign-in users, the
   clinical tools Lambda and Bedrock model access. People can sign in with Microsoft Entra ID instead of Cognito.
2. One script that installs the code and points the app at the stack.
3. The three agents deployed as AgentCore runtimes and registered on the gateway.
4. The web app, run locally with `run.sh`.

**Start here: [`healthsphere/quickstart/README.md`](healthsphere/quickstart/README.md).** Every setting is in
[`healthsphere/quickstart/CONFIGURATION.md`](healthsphere/quickstart/CONFIGURATION.md).

- **Sign in with Microsoft Entra ID:** [`healthsphere/quickstart/ENTRA.md`](healthsphere/quickstart/ENTRA.md)
- **Upgrade from 1.0.0:** [`healthsphere/quickstart/UPGRADING.md`](healthsphere/quickstart/UPGRADING.md)
- **Run the demo:** [scenario guide (PDF)](healthsphere/HealthSphere-scenario-guide.pdf). Who signs in, what to click, what to expect, and which policy decides it.

## What you need

- An AWS account in a region where Amazon Bedrock AgentCore is available, and Anthropic Claude models your account
  can call.
- A Reva tenant with the HealthSphere schema, policies and topology, and its RTG token. Ask your Reva contact.
- AWS CLI v2 (current), Docker with buildx, Node.js 18 or newer, bash (Git Bash or WSL on Windows).

## Layout

| Path | What it is |
|---|---|
| [`healthsphere/quickstart/`](healthsphere/quickstart/) | The CloudFormation template, `connect-stack.sh` and the step-by-step guide |
| [`healthsphere/healthsphere/`](healthsphere/healthsphere/) | The web app (Node), started with `run.sh` |
| [`healthsphere/healthsphere-agents/`](healthsphere/healthsphere-agents/) | The three LangGraph agents and the MCP server, deployed with `deploy.sh` |
| [`healthsphere/tools/`](healthsphere/tools/) | The clinical tools Lambda |
| [`healthsphere/POLICIES.md`](healthsphere/POLICIES.md) | The Cedar policies and run-time attributes the Reva store needs |
| [`healthsphere/HealthSphere-scenario-guide.pdf`](healthsphere/HealthSphere-scenario-guide.pdf) | The seven demo scenarios, step by step |

The interceptor code lives in [`reva-ai/reva-agentcore-gateway-authorization`](https://github.com/reva-ai/reva-agentcore-gateway-authorization);
the quickstart downloads it, so it is not copied here.

## Demo data only

All patients, clinicians and records are fictional. Do not put real patient data into this app.

## License

[Apache License 2.0](LICENSE).
