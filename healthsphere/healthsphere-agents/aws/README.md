# `deploy-policy.json`

The minimum permissions for `./deploy.sh` plus post-deploy verification, for
one account and region. Replace `ACCOUNT_ID` and `USER_POOL_ID` (the stack's
`CognitoUserPoolId` output) before you paste it, and `us-west-2` if you deploy elsewhere. Derived from the AWS calls the script
actually makes, not from a service-wide managed policy.

Paste it into **IAM → Policies → Create policy → JSON**.

**IAM policy documents accept only `Version`, `Id` and `Statement` at the top
level.** An earlier version of this file carried a `"Comment"` key for
readability and the console rejected it with *"The policy element comment is not
valid"*. There is no comment syntax in a policy document — per-statement `Sid`
values are the only place to say what something is for, which is why every
statement here has one.

## What each statement is for

| Sid | why |
|---|---|
| `Identity` | `sts:GetCallerIdentity` — deploy.sh resolves the account id to build the ECR registry host and the role ARN |
| `EcrLoginTokenIsAccountWide` | `ecr:GetAuthorizationToken` cannot be scoped to a repository; it is account-wide by design |
| `EcrRepoAndPush` | creates the repo on first run, then the layer upload sequence for `docker push` |
| `AgentCoreControlPlane` | list/get to decide create-vs-update, then create or update the three runtimes |
| `InvokeForVerification` | so the deploy can be tested afterwards; see the ARN note below |
| `ExecutionRoleLifecycleAndPassRole` | deploy.sh creates `AgentCore-healthsphere-agent-exec` itself if missing, and `PassRole` is required to hand it to a runtime |
| `AgentMachineIdentitySecret` | reads the m2m client secret for agents that call each other directly. Calls through the gateway don't use it |
| `ListLogGroupsIsAccountLevel` | `logs:DescribeLogGroups` cannot be scoped; see the ARN note below |
| `ReadRuntimeLogs` | the per-group reads, to confirm PDP decisions after a deploy |

## Notes

- The runtime ARNs are pinned to the three current runtimes. If a runtime is
  recreated the AWS-generated suffix changes and `InvokeForVerification` needs
  updating — the control-plane statement is `*` so deploys keep working either
  way.
- `bedrock-agentcore` is the IAM service prefix for both the control plane and
  the data plane, even though the CLI splits them into `bedrock-agentcore` and
  `bedrock-agentcore-control`.

## Two ARN shapes that are easy to get wrong

Both of these were wrong in the first version of this policy, and both denied
only at the moment of use — the deploy itself succeeded.

**`InvokeAgentRuntime` authorizes against the runtime-ENDPOINT child ARN**, not
the runtime ARN:

```
arn:...:runtime/clinical_orders_agent-XXXXXXXXXX/runtime-endpoint/DEFAULT
```

Granting `runtime/<id>` alone produces
`is not authorized to perform: bedrock-agentcore:InvokeAgentRuntime`, which
reads like a missing action rather than an unmatched resource. Both shapes are
granted here.

**`logs:DescribeLogGroups` is an account-level list and cannot be scoped.** The
denial names `arn:aws:logs:...:log-group::log-stream:` — an empty group name —
because there is no group to authorize against yet. It needs `Resource: "*"`.
The per-group reads stay scoped, and their ARN needs the trailing `:*` for
streams: `log-group:/aws/bedrock-agentcore/runtimes/*:*`.
