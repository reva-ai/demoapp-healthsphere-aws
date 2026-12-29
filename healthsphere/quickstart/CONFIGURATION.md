# Configuration reference

Every setting of the quickstart stack (`reva-agentcore-quickstart.json`), in the order the CloudFormation console shows
them, and every name the stack gives to the things it creates. Read it before the first run if your account has naming
rules, a permissions boundary or a required KMS key. The walk-through is in [README.md](README.md).

## 1. How it works

1. **Only the Reva token is required.** Everything else has a default that works. Give `RevaRtgToken`, or point the
   stack at a secret you already have (`ExistingTokenSecretArn` or `ExistingTokenSecretName`).
2. **Every name is optional.** Left empty, the stack makes up a neutral name that is unique to the stack: it uses the first
   8 characters of the stack id (`<id>` in the tables). Set a parameter and the stack uses exactly what you wrote.
3. **Some names are your name plus a suffix.** You name the interceptor function, its role and the policy prefix. The
   helper functions, roles and policies are built from those, so they follow your convention without your naming each.
   A few things have fixed names (the last section lists them).
4. **IAM names are account-wide, the rest are per region.** Two stacks in one account (also in two regions) cannot use the
   same `ExecutionRoleName`, `PolicyNamePrefix` or `GatewayServiceRoleName`. Function, secret and gateway names only need
   to be unused in the region. The Cognito domain prefix must be unused across AWS in that region.
5. **A permissions boundary goes on every role.** Set `PermissionsBoundaryArn` once and each role the stack creates gets it.
6. **Tags:** the stack tags most of what it creates with `Application=reva-agentcore` and a `Name`. Tags you give the stack
   (`--tags Key=Value` on the CLI, or the console's Tags step) are applied by CloudFormation to every resource that supports tags.
7. **Region:** the stack runs in the region you create it in, and the region must offer Amazon Bedrock AgentCore.

## 2. Every name the stack creates

`<id>` is the first 8 characters of the stack id; `<ACCOUNT>` and `<REGION>` are yours. The fourth column shows what you
get with this convention, which is also the one in the README's example command:

```
FunctionName=acme-hs-qa-reva-interceptor
ExecutionRoleName=acme-hs-qa-reva-interceptor-exec
PolicyNamePrefix=acme-hs-qa-reva-
TokenSecretName=acme/hs-qa/reva/rtg-token
GatewayServiceRoleName=acme-hs-qa-gateway-role
AgentCoreGatewayName=acme-hs-qa-gateway
CognitoUserPoolName=acme-hs-qa-users
CognitoDomainPrefix=acme-hs-qa-login
```

| What | Created when | Name when the parameters are empty | Name with the example values above | Set by |
|---|---|---|---|---|
| **Lambda functions** | | | | |
| Interceptor | always | `reva-interceptor-<id>` | `acme-hs-qa-reva-interceptor` | `FunctionName` |
| Tools (HealthSphere tools) | the stack creates the gateway and `CreateToolsTarget=true` | `reva-interceptor-<id>-TOOLS` | `acme-hs-qa-reva-interceptor-TOOLS` | `FunctionName` + `-TOOLS` |
| Cognito users | `CreateCognito=true` | `reva-interceptor-<id>-COGNITO` | `acme-hs-qa-reva-interceptor-COGNITO` | `FunctionName` + `-COGNITO` |
| Gateway creation | `CreateAgentCoreGateway=true` | `reva-interceptor-<id>-GATEWAY` | `acme-hs-qa-reva-interceptor-GATEWAY` | `FunctionName` + `-GATEWAY` |
| Model access | `CreateModelAccess=true` | `reva-interceptor-<id>-MODELACCESS` | `acme-hs-qa-reva-interceptor-MODELACCESS` | `FunctionName` + `-MODELACCESS` |
| **IAM roles** | | | | |
| Interceptor execution role | always | `reva-interceptor-<id>-exec` | `acme-hs-qa-reva-interceptor-exec` | `ExecutionRoleName` |
| Gateway service role | `CreateGatewayServiceRole=true` | `reva-gateway-<id>-role` | `acme-hs-qa-gateway-role` | `GatewayServiceRoleName` |
| Tools execution role | same as the tools function | `reva-interceptor-<id>-exec_TOOLS` | `acme-hs-qa-reva-interceptor-exec_TOOLS` | `ExecutionRoleName` + `_TOOLS` |
| Cognito users role | `CreateCognito=true` | `reva-interceptor-<id>-exec_COGNITO` | `acme-hs-qa-reva-interceptor-exec_COGNITO` | `ExecutionRoleName` + `_COGNITO` |
| Gateway creation role | `CreateAgentCoreGateway=true` | `reva-interceptor-<id>-exec_GATEWAY` | `acme-hs-qa-reva-interceptor-exec_GATEWAY` | `ExecutionRoleName` + `_GATEWAY` |
| Model access role | `CreateModelAccess=true` | `reva-interceptor-<id>-exec_MODELACCESS` | `acme-hs-qa-reva-interceptor-exec_MODELACCESS` | `ExecutionRoleName` + `_MODELACCESS` |
| **IAM managed policies** | | | | |
| Interceptor (logs, token secret, key) | always | `reva-interceptor-<id>-ACCESS` | `acme-hs-qa-reva-ACCESS` | `PolicyNamePrefix` + `ACCESS` |
| Gateway invokes interceptor, tools and agents | a gateway service role exists | `reva-interceptor-<id>-INVOKE` | `acme-hs-qa-reva-INVOKE` | `PolicyNamePrefix` + `INVOKE` |
| Tools | same as the tools function | `reva-interceptor-<id>-TOOLS` | `acme-hs-qa-reva-TOOLS` | `PolicyNamePrefix` + `TOOLS` |
| Cognito users | `CreateCognito=true` | `reva-interceptor-<id>-COGNITO` | `acme-hs-qa-reva-COGNITO` | `PolicyNamePrefix` + `COGNITO` |
| Gateway creation | `CreateAgentCoreGateway=true` | `reva-interceptor-<id>-GATEWAY` | `acme-hs-qa-reva-GATEWAY` | `PolicyNamePrefix` + `GATEWAY` |
| Model access | `CreateModelAccess=true` | `reva-interceptor-<id>-MODELACCESS` | `acme-hs-qa-reva-MODELACCESS` | `PolicyNamePrefix` + `MODELACCESS` |
| **Secrets and storage** | | | | |
| Reva token secret | no `ExistingTokenSecretArn` or `ExistingTokenSecretName` | `reva/reva-interceptor-<id>/rtg-token` | `acme/hs-qa/reva/rtg-token` | `TokenSecretName` |
| Sign-in users' passwords (one secret per user) | `CreateCognito=true` | `reva/reva-interceptor-<id>/cognito-user/<username>` | `reva/acme-hs-qa-reva-interceptor/cognito-user/<username>` | `FunctionName`; the name ends with the username. Fixed pattern |
| **Cognito** | | | | |
| User pool | `CreateCognito=true` | `reva-users-<id>` | `acme-hs-qa-users` | `CognitoUserPoolName` |
| Hosted UI domain prefix | `CreateCognito=true` | `reva-<id>` | `acme-hs-qa-login` | `CognitoDomainPrefix` |
| App client for people signing in | `CreateCognito=true` | `reva-interceptor-<id>-human-ui` | `acme-hs-qa-reva-interceptor-human-ui` | `FunctionName` + `-human-ui` |
| Machine client, supervisor agent | `CreateCognito=true` | `reva-interceptor-<id>-supervisor-m2m` | `acme-hs-qa-reva-interceptor-supervisor-m2m` | `FunctionName` + `-supervisor-m2m` |
| Machine client, records agent | `CreateCognito=true` | `reva-interceptor-<id>-records-m2m` | `acme-hs-qa-reva-interceptor-records-m2m` | `FunctionName` + `-records-m2m` |
| Machine client, admissions agent | `CreateCognito=true` | `reva-interceptor-<id>-admissions-m2m` | `acme-hs-qa-reva-interceptor-admissions-m2m` | `FunctionName` + `-admissions-m2m` |
| Resource server identifier (the scope is `healthsphere-agents/invoke`) | `CreateCognito=true` | `healthsphere-agents` | `healthsphere-agents` | Fixed |
| Groups | `CreateCognito=true` | `doctors`, `nurses`, `patients` | `doctors`, `nurses`, `patients` | Fixed (`doctors`, `nurses`, `patients`) |
| **AgentCore Gateway** | | | | |
| Gateway | `CreateAgentCoreGateway=true` and no `ExistingGatewayIdentifier` | `reva-gateway-<id>` | `acme-hs-qa-gateway` | `AgentCoreGatewayName` |
| Tools target on the gateway | same as the tools function | `healthsphere-tools` | `healthsphere-tools` | Fixed |
| CloudWatch log group of each function | the function exists | generated by CloudFormation; it starts with the stack name | the same | Not settable. The interceptor's is in the `LogGroupName` output |

The stack name is yours (`--stack-name`; up to 128 letters, numbers and hyphens, starting with a letter).

## 3. Settings

Defaults come straight from the template. "Empty" means the stack makes up a neutral name or does not use the setting.

### Reva RTG token (required)

| Parameter | Default | Allowed | What it does |
|---|---|---|---|
| `RevaRtgToken` | empty | Letters, numbers and `. _ ~ + / = -` | Your Reva RTG token, the one Reva input. Stored in the token secret as `{"RTG_TOKEN": "<token>"}`. Hidden in the console. Required unless you give an existing secret. To rotate it, update the stack with the new value |

### Interceptor code

The stack takes no setting for this. It creates the interceptor function with a placeholder, and
`connect-stack.sh --deploy-interceptor` downloads the latest code from
[reva-ai/reva-agentcore-gateway-authorization](https://github.com/reva-ai/reva-agentcore-gateway-authorization) (`main`) and uploads it. Nothing in this repository or the stack holds a copy.

### Names and permissions boundary (all optional)

| Parameter | Default | Allowed | What it does |
|---|---|---|---|
| `FunctionName` | empty | Empty, or 1 to 40 letters, numbers, `-` and `_` | The interceptor function. Every other function and the Cognito client names are built from it (see the table above) |
| `ExecutionRoleName` | empty | Empty, or 1 to 50 letters, numbers and `+ = , . @ - _` | The interceptor's execution role. The other roles are this name plus a suffix, so it is capped at 50 to keep them within IAM's 64. IAM names are account-wide: the role must not exist yet |
| `PolicyNamePrefix` | empty | Empty, or 1 to 100 letters, numbers and `+ = , . @ - _` | The start of every managed policy name; the stack appends `ACCESS`, `INVOKE`, `TOOLS`, `COGNITO`, `GATEWAY` or `MODELACCESS`. End it with `-` or `_` if you want a separator. The policies must not exist yet |
| `PermissionsBoundaryArn` | empty | Empty, or `arn:aws:iam::<account>:policy/<name>` | A permissions boundary set on every role the stack creates. It must already exist and must allow what the roles do (see the boundary section) |

### Token secret (optional)

| Parameter | Default | Allowed | What it does |
|---|---|---|---|
| `TokenSecretName` | empty | Empty, or 1 to 512 letters, numbers and `/ _ + = . @ -` | Name of the secret the stack creates for the token. Ignored when you give an existing secret. The secret is kept when the stack is deleted |
| `TokenSecretKey` | `RTG_TOKEN` | A name: letters, numbers and `_`, not starting with a number | The field inside the secret's JSON that holds the token. Used for the secret the stack creates and for reading an existing one, whose field must have exactly this name (a secret holding only the bare token also works) |
| `TokenSecretKmsKeyArn` | empty | Empty, or `arn:aws:kms:<region>:<account>:key/<id>` (the key, not an alias) | A customer-managed key that encrypts the secret the stack creates. Empty uses the account's default Secrets Manager key. Also set it when an existing secret uses a customer key, so the function may decrypt it |
| `ExistingTokenSecretArn` | empty | Empty, or the full secret ARN including the `-XXXXXX` suffix | Use a secret you already have, in this account and region. When set, no secret is created or changed and `RevaRtgToken` is not needed. Not together with `ExistingTokenSecretName` |
| `ExistingTokenSecretName` | empty | Empty, or 1 to 512 letters, numbers and `/ _ + = . @ -` | The same, by name. Not together with `ExistingTokenSecretArn` |

### Reva RTG

| Parameter | Default | Allowed | What it does |
|---|---|---|---|
| `RtgAuthMode` | `api-token` | `api-token` or `bearer` | How the token is sent to Reva: `api-token` as `X-API-Token: Bearer <token>`, `bearer` as `Authorization: Bearer <token>` |
| `PromptKey` | `content` | Any non-empty name | The prompt field name in the request to Reva (`content`; older setups may use `userQuery`) |

### Sign-in

[ENTRA.md](ENTRA.md) has the steps for Entra.

| Parameter | Default | Allowed | What it does |
|---|---|---|---|
| `IdentityProvider` | `cognito` | `cognito` or `entra` | Where people sign in, and whose tokens the gateway accepts. `cognito` is the pool this stack creates. `entra` is Microsoft Entra ID and needs the three ids below, and `CreateAgentCoreGateway=true`. The pool is still created, but nobody signs in with it. Can be changed on an existing stack; run `connect-stack.sh` afterwards so the app follows |
| `EntraTenantId` | empty | Empty, or an id | Your directory (tenant) id. Required for `entra` |
| `EntraApiAppId` | empty | Empty, or an id | Application (client) id of the Entra app that stands for the gateway, which accepts only tokens issued for it. Required for `entra` |
| `EntraWebAppId` | empty | Empty, or an id | Application (client) id of the Entra app people sign in with. Required for `entra` |
| `EntraLoginDomain` | empty | Empty, or a domain | Domain of your users' sign-in names, for example `contoso.onmicrosoft.com`. The app uses it to fill in the name on Microsoft's page |

### Identity and policy mapping

| Parameter | Default | Allowed | What it does |
|---|---|---|---|
| `UserClaim` | `sub` | Any non-empty claim name | The JWT claim that identifies the user to Reva. With `IdentityProvider=entra`, `sub` means `oid`, the Entra object id, because Entra's `sub` is different for every application. The `UserClaimInUse` output shows the one in use |
| `TargetsJson` | see below | A JSON object; `{}` derives the ids from the target names | Maps each gateway target name to the Reva entity id it stands for. The default is the HealthSphere demo (ids end in `_new`); your Reva setup must hold the same ids (default below) |
| `ContextMapJson` | `{}` | A JSON object; `{}` for none | Maps a call's argument names to the Cedar context attributes your policies read, for example `{"countries": "Acme_req_countries"}` |

### Behaviour

| Parameter | Default | Allowed | What it does |
|---|---|---|---|
| `FailOpen` | `false` | `true` or `false` | `true` lets calls through when Reva cannot be reached. `false` (recommended) denies them. A policy denial is never let through |
| `MonitorMode` | `false` | `true` or `false` | `true` logs what Reva would deny but lets the call through. Useful for a first run: nothing is blocked while it is on |
| `DebugLogging` | `false` | `true` or `false` | `true` logs the request to Reva, which contains prompts. Development only |

### Function

| Parameter | Default | Allowed | What it does |
|---|---|---|---|
| `FunctionTimeout` | `60` | 20 to 900 seconds | Timeout of the interceptor. Keep it well above the 15 second call to Reva |
| `FunctionMemorySize` | `256` | 128 to 3008 MB | Memory of the interceptor |
| `LogRetentionDays` | `30` | A CloudWatch retention value: 1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288 or 3653 | Days to keep the logs of every function the stack creates |

### Gateway service role

| Parameter | Default | Allowed | What it does |
|---|---|---|---|
| `GatewayServiceRoleName` | empty | Empty, or a role name of 1 to 64 letters, numbers and `+ = , . @ - _` (a name, not an ARN) | The role the gateway runs as. With `CreateGatewayServiceRole=true` the stack creates it. With `false` it must exist, and the stack only adds the invoke policy to it |
| `CreateGatewayServiceRole` | `true` | `true` or `false` | `false` means you bring the role. The stack never edits its trust policy, so it must already let the AgentCore service assume it |

### Cognito identity (gateway authorizer)

| Parameter | Default | Allowed | What it does |
|---|---|---|---|
| `CreateCognito` | `true` | `true` or `false` | `true` creates the user pool, its app clients and the sign-in users. `false` creates none of them. The gateway needs the pool, so `false` requires `CreateAgentCoreGateway=false` |
| `CognitoUserPoolName` | empty | Empty, or 1 to 128 letters, numbers, spaces and `+ = , . @ - _` | The user pool |
| `CognitoDomainPrefix` | empty | Empty, or 3 to 63 lower-case letters, numbers and `-`, not starting or ending with `-`, without `aws`, `amazon` or `cognito` | The prefix of the sign-in domain `https://<prefix>.auth.<region>.amazoncognito.com`. It must be unused by anyone in the region |
| `HumanAppCallbackUrlsCsv` | `http://localhost:8500/healthsphere/auth/callback` | Comma-separated URLs | Where Cognito sends people after sign-in. Must equal the app's `COGNITO_REDIRECT_URI` exactly. Add your real address when the app is not on your machine |
| `HumanAppLogoutUrlsCsv` | `http://localhost:8500/healthsphere/signin` | Comma-separated URLs | Where Cognito sends people after sign-out. Must match the app's `HS_POST_LOGOUT` exactly |
| `TestUserUsernamesCsv` | see below | Comma-separated `username` or `username:group`; empty creates no users | The sign-in users to create. A username containing `@` also becomes the verified email. Each user gets a generated password in its own secret (default below) |

### AgentCore Gateway

| Parameter | Default | Allowed | What it does |
|---|---|---|---|
| `CreateAgentCoreGateway` | `true` | `true` or `false` | `true` creates the gateway with the interceptor attached on request and response. Needs `CreateCognito=true` and a gateway service role (created, or named). `false` creates and changes no gateway: attach the interceptor yourself |
| `AgentCoreGatewayName` | empty | Empty, or up to 48 letters, numbers and single hyphens | The gateway the stack creates. Ignored with `ExistingGatewayIdentifier` |
| `ExistingGatewayIdentifier` | empty | Empty, or a gateway id | Update a gateway you already have instead of creating one. The stack replaces its sign-in check with this stack's (Cognito or Entra) and never deletes it |
| `CreateToolsTarget` | `true` | `true` or `false` | `true` creates the HealthSphere tools function and registers it on the gateway as `healthsphere-tools`. It starts empty; `connect-stack.sh --deploy-tools` uploads the app's code. `false` if you register your own tools. Only used when the stack creates the gateway |

### Bedrock model access

| Parameter | Default | Allowed | What it does |
|---|---|---|---|
| `CreateModelAccess` | `true` | `true` or `false` | `true` accepts the Bedrock model agreement for the models below (a one-time, account-wide step that is never undone when the stack is deleted). `false` if access is already enabled |
| `FoundationModelIdsCsv` | `anthropic.claude-sonnet-4-6` | Comma-separated Bedrock model ids | The models to enable: the one the HealthSphere agents use |

The default of `TargetsJson` is:

```
{"clinical-orders":{"id":"clinical_orders_agent_new"},"records":{"id":"records_agent_new"},"admissions":{"id":"admissions_agent_new"},"healthsphere-tools":{"id":"healthsphere-mcp_new","endpoint":"http://127.0.0.1:8081/mcp"}}
```

The default of `TestUserUsernamesCsv` (the HealthSphere roster) is:

```
emma.davis@healthsphere.com:doctors,david.brown@healthsphere.com:doctors,sarah.johnson@healthsphere.com:doctors,lily.armstrong@healthsphere.com:nurses,james.porter@healthsphere.com:nurses,ava.mitchell@healthsphere.com:nurses,john.smith@healthsphere.com:nurses,mike.wilson@healthsphere.com:nurses,ethan.cooper@healthsphere.com:patients,mia.harrison@healthsphere.com:patients,lucas.bennett@healthsphere.com:patients,grace.whitmore@healthsphere.com:patients,oliver.carter@healthsphere.com:patients,sophia.reynolds@healthsphere.com:patients,daniel.brooks@healthsphere.com:patients
```

## 4. Combinations the stack checks

CloudFormation refuses the stack before creating anything when a rule is broken, with the message shown.

| Rule | What it requires |
|---|---|
| `RtgTokenNeeded` | `RevaRtgToken`, or `ExistingTokenSecretArn`, or `ExistingTokenSecretName` |
| `OneExistingSecretOnly` | Not both `ExistingTokenSecretArn` and `ExistingTokenSecretName` |
| `CognitoNeededForGateway` | `CreateCognito=true` when `CreateAgentCoreGateway=true` (the gateway's sign-in check reads the pool) |
| `GatewayNeedsARole` | With `CreateAgentCoreGateway=true`: `CreateGatewayServiceRole=true`, or `GatewayServiceRoleName` naming an existing role |

Other combinations:

- **An existing token secret** is read as it is: a JSON object with the token under `TokenSecretKey`, or just the token.
  The function re-reads it every 5 minutes, so rotating the secret needs no redeploy. If it is encrypted with a customer
  key, also set `TokenSecretKmsKeyArn` so the function's role may decrypt it.
- **`CreateToolsTarget`** only matters when the stack creates the gateway.

## 5. What a permissions boundary must allow

A boundary only limits; it grants nothing. For the stack to work, the boundary must allow (and not deny) the actions
each role's own policy grants:

| Role | Actions its policy grants |
|---|---|
| Interceptor | `kms:Decrypt`, `logs:CreateLogStream`, `logs:PutLogEvents`, `secretsmanager:GetSecretValue`. `kms:Decrypt` only when `TokenSecretKmsKeyArn` is set |
| Gateway service role | `bedrock-agentcore:InvokeAgentRuntime`, `lambda:InvokeFunction` |
| Tools | `logs:CreateLogStream`, `logs:PutLogEvents` |
| Cognito users | `cognito-idp:AdminAddUserToGroup`, `cognito-idp:AdminCreateUser`, `cognito-idp:AdminDeleteUser`, `cognito-idp:AdminGetUser`, `cognito-idp:AdminSetUserPassword`, `logs:CreateLogStream`, `logs:PutLogEvents`, `secretsmanager:CreateSecret`, `secretsmanager:DeleteSecret`, `secretsmanager:DescribeSecret`, `secretsmanager:PutSecretValue`, `secretsmanager:TagResource` |
| Gateway creation | `bedrock-agentcore:CreateGateway`, `bedrock-agentcore:CreateWorkloadIdentity`, `bedrock-agentcore:DeleteGateway`, `bedrock-agentcore:DeleteGatewayTarget`, `bedrock-agentcore:DeleteWorkloadIdentity`, `bedrock-agentcore:GetGateway`, `bedrock-agentcore:GetGatewayTarget`, `bedrock-agentcore:GetWorkloadIdentity`, `bedrock-agentcore:ListGatewayTargets`, `bedrock-agentcore:UpdateGateway`, `bedrock-agentcore:UpdateWorkloadIdentity`, `iam:PassRole`, `logs:CreateLogStream`, `logs:PutLogEvents` |
| Model access | `bedrock:CreateFoundationModelAgreement`, `bedrock:GetFoundationModelAvailability`, `bedrock:ListFoundationModelAgreementOffers`, `logs:CreateLogStream`, `logs:PutLogEvents` |

`iam:PassRole` is held by the gateway creation role, so the boundary must allow it. If your organization also requires a
boundary on whoever creates roles, the principal that runs the stack needs to be allowed to create roles with it.

## 6. What stays when the stack is deleted

| Kept | Why |
|---|---|
| The user pool (`CognitoUserPoolName`) | Retained, so the people in it survive |
| The token secret (`TokenSecretName`) | Retained; delete it yourself before you re-create a stack that uses the same name |
| The Bedrock model agreement | Account-wide and never undone |

The gateway, including any targets you added, the user pool's sign-in domain, the functions, roles, policies, log groups are removed. A secret you gave with `ExistingTokenSecretArn` or `ExistingTokenSecretName`, and a gateway you gave with
`ExistingGatewayIdentifier`, are never deleted.

A stack that failed to create cannot be updated. Delete it, then remove the kept secret (and the pool, if you do not
want it) before you create it again with the same names: the commands are under [Tear down](README.md#tear-down) in the README.

## 7. Stack outputs

The Outputs tab lists everything. These are the ones you may need; `connect-stack.sh` reads the marked ones for you.

| Output | Meaning | Read by `connect-stack.sh` |
|---|---|---|
| `NextStep` | What to do now, written for how you configured the stack |  |
| `AgentCoreGatewayId` | The gateway the stack created | yes |
| `AgentCoreGatewayUrl` | The address the app and the agents call | yes |
| `InterceptorFunctionName` | The interceptor function (for `aws lambda update-function-code`) |  |
| `InterceptorFunctionArn` | The interceptor's ARN, to attach to a gateway this stack did not create |  |
| `LogGroupName` | The interceptor's CloudWatch log group; each decision logs one line |  |
| `TokenSecretArn` | The secret holding the Reva token (or the existing one you named). A changed value is picked up within 5 minutes |  |
| `ExecutionRoleArn` | The interceptor's execution role |  |
| `GatewayServiceRoleArn` | The gateway's role; the agent runtimes can be locked to it | yes |
| `CognitoUserPoolId` | The user pool behind the gateway's sign-in check | yes |
| `CognitoIssuer` | The app's `COGNITO_ISSUER` | yes |
| `CognitoDomainUrl` | The app's `COGNITO_DOMAIN`, and where the agents get their tokens | yes |
| `CognitoHumanAppClientId` | The app's `COGNITO_CLIENT_ID` | yes |
| `CognitoSupervisorClientId` | Machine client of the supervisor agent | yes |
| `CognitoRecordsClientId` | Machine client of the records agent | yes |
| `CognitoAdmissionsClientId` | Machine client of the admissions agent | yes |
| `CognitoMachineScope` | The scope the agents request to authenticate as themselves | yes |
| `CognitoTestUserSecretsPrefix` | Each user's generated password is in the secret named this prefix plus the username |  |
| `ToolsFunctionName` | The tools function that `--deploy-tools` uploads the app's code to | yes |
| `ToolsFunctionArn` | The tools function's ARN |  |
| `Region` | The region of the stack | yes |

## 8. Fixed in the template

Not settable by a parameter. If your rules need different values, they are plain properties you can edit in the template.

- **Log group names** are generated by CloudFormation. Retention is `LogRetentionDays`.
- **Tags:** the stack's own `Application` and `Name` tags are fixed; add yours as stack tags (section 1).
- **Cognito:** the resource server identifier `healthsphere-agents` (so the machine scope is `healthsphere-agents/invoke`),
  the groups `doctors`, `nurses` and `patients`, and the app client names, which are built from `FunctionName`.
- **Sign-in users' passwords** are in secrets named `reva/<FunctionName>/cognito-user/<username>`, encrypted with the
  account's default Secrets Manager key (not `TokenSecretKmsKeyArn`).
- **The tools target** is named `healthsphere-tools`, with the Reva entity id from `TargetsJson`.
- **Lambda runtime:** Python 3.12 for every function.
- **The gateway is created without a `protocolType`.** That is what lets it carry the agent-runtime targets step 4 adds (a gateway
  typed `MCP` cannot). The SDK in the Lambda runtime lists the field as required, so
  the gateway function removes that one client-side check from its own copy of the SDK's model; the request it sends is unchanged.
