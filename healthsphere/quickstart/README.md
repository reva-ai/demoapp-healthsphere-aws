# Reva + Amazon Bedrock AgentCore quickstart (HealthSphere demo)

Run one CloudFormation stack, point the HealthSphere app at it with one script, and see every agent-to-agent and
agent-to-tool call go through Reva.

The stack builds everything between the app and Reva: the interceptor Lambda (its code comes from Reva's public repository, step 2), its roles,
the RTG token secret, a Cognito user pool with the HealthSphere sign-in users, an AgentCore Gateway with the interceptor
already attached, the HealthSphere tools function registered on that gateway as a target, and Bedrock model access.

```
                                                      ┌──► agent runtimes         (step 3: deploy.sh)
HealthSphere app ──► AgentCore Gateway ──► Reva  ─────┤
   (sign-in)            (this stack)       interceptor└──► clinical tools Lambda  (this stack)
                                           (this stack)
```

Every call through the gateway, agent to agent or agent to tool, is checked by the interceptor before it goes on.

People sign in with Amazon Cognito, which the stack sets up for you. To use Microsoft Entra ID instead, see [ENTRA.md](ENTRA.md).
Already running version 1.0.0? See [UPGRADING.md](UPGRADING.md).

## What is in this repository

Run every command from the repository root, the folder you downloaded, which contains `healthsphere/`.

| Path | What it is |
|---|---|
| `healthsphere/quickstart/reva-agentcore-quickstart.json` | The stack this guide uses: interceptor + gateway + Cognito + tools + model access |
| `healthsphere/quickstart/connect-stack.sh` | Writes the app's config, installs the interceptor and tools code, registers the agents |
| [`healthsphere/quickstart/CONFIGURATION.md`](CONFIGURATION.md) | Every setting, every name the stack creates, the permissions boundary list |
| [`healthsphere/quickstart/ENTRA.md`](ENTRA.md) | Optional: sign in with Microsoft Entra ID |
| [`healthsphere/quickstart/UPGRADING.md`](UPGRADING.md) | From version 1.0.0 to 2.0.0 |
| `healthsphere/healthsphere/` | The app (`run.sh`) |
| `healthsphere/healthsphere-agents/` | The three agents (`deploy.sh`) |
| `healthsphere/tools/tools_lambda.py` | The tools code the stack's function runs (uploaded by `--deploy-tools`) |
| [`reva-ai/reva-agentcore-gateway-authorization`](https://github.com/reva-ai/reva-agentcore-gateway-authorization) | The interceptor code, on GitHub. It is not copied into this repository: `--deploy-interceptor` downloads it (step 2) |

## What you need

- An AWS account and credentials that can create IAM roles, Lambda functions, Cognito pools, Secrets Manager secrets
  and an AgentCore Gateway, in a region where Amazon Bedrock AgentCore is available. The AWS CLI v2 is signed in and
  up to date: step 4 registers the agents as AgentCore Runtime targets, which older releases (2.34.9 is one) do not know
  and reject before the call reaches AWS. `brew upgrade awscli`, or the AWS installer, updates it.
- Your **Reva RTG token**. It is the only required input.
- Anthropic Claude models that your account can call. Check this after the next section, because a block here only shows up at the first question:
  `aws bedrock-runtime converse --region "$AWS_REGION" --model-id us.anthropic.claude-sonnet-4-6 --messages '[{"role":"user","content":[{"text":"hi"}]}]' --query "output.message.content[0].text" --output text`
  must print a reply. If it says `Access to Anthropic models is not allowed for this account`, the account owner or AWS Support has to lift that first.
- Your Reva tenant must hold the HealthSphere topology, schema and policies (the schema and policies are in [`healthsphere/POLICIES.md`](../POLICIES.md) and [`healthsphere-agents/schema/healthsphere-clinical-assistant-schema.json`](../healthsphere-agents/schema/healthsphere-clinical-assistant-schema.json); they use the bare attribute names `mrn`, `hitl_status`, `hitl_approver` and `hitl_approval_id`, with no prefix). Reva decides each call against them, so without them questions cannot be answered. The policies name three users by their
  Cognito id, which is different in every pool: replace the placeholders as [`POLICIES.md`](../POLICIES.md#policies-4) shows, once the stack has created the users. Ask your Reva contact.
- Your account's naming rules, permissions boundary and KMS key, if it has any (step 1a).
- A named AWS CLI profile (`deploy.sh` in step 3 runs `aws --profile <name>`).
- Docker with buildx, to build the agents (step 3), and Node.js 18 or newer, to run the app (step 5).

**macOS, Linux or Windows.** Commands are written for bash or zsh (macOS and Linux). Where Windows needs something different
there is a **Windows (PowerShell)** block next to it. Three scripts in this repository are bash scripts (`connect-stack.sh`,
`deploy.sh`, `run.sh`), so on Windows run them from **Git Bash** (installed with Git for Windows) or from **WSL**; the AWS
commands themselves are the same everywhere. In PowerShell, write a variable such as `$AWS_REGION` as `$env:AWS_REGION`, and
end a continued line with a backtick instead of `\`. Windows 10 and later include `curl.exe` and `tar.exe`, which is all the
download and zip steps below need (Windows does not ship `zip`).

## Set up your terminal (step 0)

Do this once in the terminal you will use, from the repository root. Every later command reads these variables, so a new
terminal needs them again. Replace the values with yours (`BUCKET` is any S3 bucket you own: the CLI needs it in 1b to upload the template, which is too big to send directly. You can skip it if you create the stack in the console. No bucket yet? `aws s3 mb s3://my-unique-bucket-name --region "$AWS_REGION"` makes one, and any name works if it is unused) (a placeholder in angle brackets would be read by zsh as a
redirect, so none is used).

**Working from temporary keys** (an SSO or assumed-role session whose keys you copied as `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and
`AWS_SESSION_TOKEN`) and have no named profile yet? Make one from them first, before the `export` below, because the profile
must exist when `AWS_PROFILE` points at it, and step 3's `deploy.sh` reads only a profile. The keys expire, so repeat this with
fresh keys when they do. This example calls the profile `hs-quickstart`; use that name for `my-profile` below:

```bash
aws configure set aws_access_key_id "$(printf %s "$AWS_ACCESS_KEY_ID" | tr -d '\r')" --profile hs-quickstart
aws configure set aws_secret_access_key "$(printf %s "$AWS_SECRET_ACCESS_KEY" | tr -d '\r')" --profile hs-quickstart
aws configure set aws_session_token "$(printf %s "$AWS_SESSION_TOKEN" | tr -d '\r')" --profile hs-quickstart
aws configure set region us-east-2 --profile hs-quickstart
```

**Windows (PowerShell):**

```powershell
aws configure set aws_access_key_id $env:AWS_ACCESS_KEY_ID --profile hs-quickstart
aws configure set aws_secret_access_key $env:AWS_SECRET_ACCESS_KEY --profile hs-quickstart
aws configure set aws_session_token $env:AWS_SESSION_TOKEN --profile hs-quickstart
aws configure set region us-east-2 --profile hs-quickstart
```

Then set the variables, using your own profile name (or `hs-quickstart` from above) for `my-profile`:

```bash
export AWS_PROFILE=my-profile AWS_PROFILE_NAME=my-profile AWS_REGION=us-east-2 AWS_DEFAULT_REGION=us-east-2 STACK=reva-quickstart BUCKET=a-bucket-you-own
```

**Windows (PowerShell):**

```powershell
$env:AWS_PROFILE="my-profile"; $env:AWS_PROFILE_NAME="my-profile"; $env:AWS_REGION="us-east-2"; $env:AWS_DEFAULT_REGION="us-east-2"; $env:STACK="reva-quickstart"; $env:BUCKET="a-bucket-you-own"
```

Then, on any system:

```bash
aws sts get-caller-identity --query Account --output text; aws --version
```

The first line should print your account number and the second a current CLI. `AWS_PROFILE_NAME` is the name step 3's
`deploy.sh` reads. Exported keys without a profile also work for the other steps, but not for `deploy.sh` (see step 3).

**Terms.** *Interceptor*: the Lambda on the gateway that asks Reva whether each call may go on. *RTG token*: the token Reva
gives you, which the interceptor presents to Reva. *Target*: something the gateway can call, here the tools function and
each agent runtime.

## Run order at a glance

Steps 0 to 5 were run in this order against a real account (details in [Status](#status-and-known-limitations)). Check the right-hand column before you go on: if it does
not match, fix that step, because the next one depends on it.

| # | Do | You should see |
|---|---|---|
| 0 | [Set up your terminal](#set-up-your-terminal-step-0), check the [requirements](#what-you-need) | `aws sts get-caller-identity` prints your account number; `aws --version` is current |
| 1 | [Create the stack](#1b-create-it) with the token loaded as in 1b | `Successfully created/updated stack` (status `CREATE_COMPLETE`) |
| 1c | [Check the gateway](#1c-check-what-it-created) | gateway `READY`, `CUSTOM_JWT`, protocol `null`, interceptors `REQUEST` and `RESPONSE`; one target, `healthsphere-tools`, `READY` |
| 2 | [Install the interceptor and tools code, point the app at the stack](#2-install-the-code-and-point-the-app-at-the-stack), dry run first | `downloading ...`, `handler.py + interceptor/ -> <function>`, the tools upload, then `.config` and `env/quickstart.env` written |
| 3 | [Deploy the agents](#3-deploy-the-agents-once), once the runtime-name check prints nothing | a table with `records_agent`, `admissions_agent` and `clinical_orders_agent` all `READY` (about ten minutes) |
| 4 | [Register the agents](#4-register-the-agents-on-the-gateway) | four targets `READY`: `healthsphere-tools`, `clinical-orders`, `records`, `admissions` |
| 5 | [Run the app](#5-run-it) and sign in | the sign-in page, then a signed-in chat. An answer needs the Reva tenant and Anthropic access from the requirements. If a question fails, go to [When a question fails](#when-a-question-fails) |

## 1. Create the stack

Only your Reva token is required. Everything else has a default that works, so the shortest run is the one in
[1b](#1b-create-it). Read [1a](#1a-decide-your-configuration) first if your account has naming rules, a permissions boundary
or a required KMS key.

### 1a. Decide your configuration

Find your account's rules in the left column and set the parameters on the right. Everything you leave empty gets a neutral
name that is unique to the stack. The full list of settings is in [CONFIGURATION.md](CONFIGURATION.md), and its
[names table](CONFIGURATION.md#2-every-name-the-stack-creates) shows every name the stack will create, so you can check it
against your convention before you run anything.

| If your account... | Set |
|---|---|
| Has a naming convention for functions, roles and policies | `FunctionName` (up to 40 characters), `ExecutionRoleName` (up to 50), `PolicyNamePrefix`. The helper functions, roles and policies are built from these three, each with a fixed suffix |
| Requires a permissions boundary on every role | `PermissionsBoundaryArn`. It must already exist and must allow what the roles do: [the list](CONFIGURATION.md#5-what-a-permissions-boundary-must-allow). The stack's boundary does not reach the agents' role that step 3 creates: see step 3 |
| Requires your own KMS key for secrets | `TokenSecretKmsKeyArn`, the key's ARN (not an alias). It covers the Reva token secret. The sign-in users' password secrets use the account's default key |
| Has a naming rule for secrets | `TokenSecretName` |
| Keeps the Reva token in a secret you manage | `ExistingTokenSecretName` or `ExistingTokenSecretArn` instead of `RevaRtgToken`. The secret holds the token itself, or a JSON object with it under `RTG_TOKEN` (`TokenSecretKey` renames the field). Add `TokenSecretKmsKeyArn` if it uses a customer key |
| Wants its own gateway name | `AgentCoreGatewayName` (letters, numbers and single hyphens, up to 48) |
| Already has a role for the gateway | `CreateGatewayServiceRole=false` and `GatewayServiceRoleName=<existing role name>`. Its trust policy must let the AgentCore service assume it; the stack only adds an invoke policy |
| Already has the gateway | `ExistingGatewayIdentifier=<gateway id>`. The stack then only updates it (its sign-in check and interceptor) and never creates or deletes it |
| Signs people in with Microsoft Entra ID | `IdentityProvider=entra` and the `Entra...` settings. [ENTRA.md](ENTRA.md) has the steps |
| Names the Cognito pool or sign-in domain | `CognitoUserPoolName`, `CognitoDomainPrefix` (lower case; the prefix must be unused across AWS in that region) |
| Hosts the app somewhere other than your machine | `HumanAppCallbackUrlsCsv` and `HumanAppLogoutUrlsCsv` with your real addresses. They must equal the app's `COGNITO_REDIRECT_URI` and `HS_POST_LOGOUT` exactly |
| Has Bedrock model access already | `CreateModelAccess=false` |
| Registers its own tools | `CreateToolsTarget=false` |
| Needs tags on resources | Stack tags (`--tags Owner=my-team` on the CLI): CloudFormation applies them to every resource that supports tags |
| Deploys through a CloudFormation service role | Add `--role-arn <role>` to the CLI command; the role needs the permissions of the person creating the stack |

IAM names (`ExecutionRoleName`, `PolicyNamePrefix`, `GatewayServiceRoleName`) are account-wide, so a second stack in the
same account needs different ones. A role, policy or domain name that already exists makes the stack fail at
that resource, and CloudFormation then rolls everything back.

### 1b. Create it

**Console (simplest).** CloudFormation → Create stack → Upload a template file → pick
`healthsphere/quickstart/reva-agentcore-quickstart.json` → paste your token into `RevaRtgToken` → set the parameters from 1a, leave the rest →
tick "I acknowledge that AWS CloudFormation might create IAM resources with custom names" → Create. The form shows the
settings in the same groups as [CONFIGURATION.md](CONFIGURATION.md#3-settings).

**CLI.** The template is about 73 KB with whitespace removed, over the 51,200 byte limit of `--template-body`, so give
the CLI a bucket (any bucket you own) to upload it to. This bucket is only for the template and is not part of the stack; the stack itself no longer creates or needs one. The console does the upload for you, so it needs no bucket.

**Load your token first.** Pasting it into a command leaves it in your shell history, and a token that came with a
trailing space, quotes, a line break or a `Bearer ` prefix is refused (`Parameter RevaRtgToken failed to satisfy
constraint`). This reads it without showing it, then checks it against what the stack accepts and prints only its length:

```bash
read -rs "RTG_TOKEN?Paste your Reva token, then press Enter: "; echo
```

```bash
case "$RTG_TOKEN" in ""|*[^A-Za-z0-9._~+/=-]*) echo "length ${#RTG_TOKEN}: REJECTED" ;; *) echo "length ${#RTG_TOKEN}: OK" ;; esac
```

**Windows (PowerShell):**

```powershell
$t = Read-Host "Paste your Reva token, then press Enter" -AsSecureString
$env:RTG_TOKEN = [System.Net.NetworkCredential]::new("", $t).Password
if ($env:RTG_TOKEN -match '^[A-Za-z0-9._~+/=-]+$') { "length $($env:RTG_TOKEN.Length): OK" } else { "length $($env:RTG_TOKEN.Length): REJECTED" }
```

The two lines above are zsh, the macOS default. In bash use `read -rsp "Paste your Reva token, then press Enter: " RTG_TOKEN; echo`. The check
says `[^...]` on purpose: an interactive shell reads a `!` there as a history lookup. Compare the length with your token's,
because a terminal's line limit (1,024 characters on macOS) can cut a very long token and a cut token still passes.

Then the shortest run, with every name made up for you:

```bash
aws cloudformation deploy --stack-name "$STACK" --region "$AWS_REGION" \
  --template-file healthsphere/quickstart/reva-agentcore-quickstart.json --s3-bucket "$BUCKET" \
  --capabilities CAPABILITY_NAMED_IAM --parameter-overrides RevaRtgToken="$RTG_TOKEN"
```

**Windows (PowerShell):**

```powershell
aws cloudformation deploy --stack-name $env:STACK --region $env:AWS_REGION `
  --template-file healthsphere/quickstart/reva-agentcore-quickstart.json --s3-bucket $env:BUCKET `
  --capabilities CAPABILITY_NAMED_IAM --parameter-overrides "RevaRtgToken=$env:RTG_TOKEN"
```

When the stack is created, clear the token from your shell with `unset RTG_TOKEN` (PowerShell: `Remove-Item Env:RTG_TOKEN`). The console never puts it in a shell.

**With your own names, boundary and key.** It uses the same `$STACK` (change that variable if you want another stack name). This sets every name the stack lets you set, using an example convention
(`acme-hs-qa-...`); swap in yours. Your account supplies the permissions boundary and the key: put the ARN of an existing
policy in `BOUNDARY_ARN` and of an existing key in `KMS_ARN`.

```bash
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
```

*If you have no boundary or key and only want to try this,* these two commands create a test pair (in PowerShell, save the policy JSON to `boundary.json` and pass `--policy-document file://boundary.json`, because inline JSON quoting differs) (a key costs about a
dollar a month until it is deleted):

```bash
KMS_ARN=$(aws kms create-key --description "acme-hs-qa reva token secret" --query KeyMetadata.Arn --output text)
```

```bash
BOUNDARY_ARN=$(aws iam create-policy --policy-name acme-hs-qa-boundary --query Policy.Arn --output text --policy-document '{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "WhatTheStackNeeds",
      "Effect": "Allow",
      "Action": [
        "logs:*", "secretsmanager:*", "cognito-idp:*", "bedrock-agentcore:*",
        "bedrock:CreateFoundationModelAgreement", "bedrock:GetFoundationModelAvailability", "bedrock:ListFoundationModelAgreementOffers",
        "lambda:InvokeFunction", "kms:Decrypt", "iam:PassRole"
      ],
      "Resource": "*"
    },
    {
      "Sid": "NoIamChanges",
      "Effect": "Deny",
      "Action": ["iam:Create*", "iam:Put*", "iam:Attach*", "iam:Update*", "iam:Delete*"],
      "Resource": "*"
    }
  ]
}')
```

Then create the stack:

```bash
aws cloudformation deploy --stack-name "$STACK" --region "$AWS_REGION" \
  --template-file healthsphere/quickstart/reva-agentcore-quickstart.json --s3-bucket "$BUCKET" \
  --capabilities CAPABILITY_NAMED_IAM --tags Owner=acme-hs-qa --parameter-overrides \
    RevaRtgToken="$RTG_TOKEN" \
    FunctionName=acme-hs-qa-reva-interceptor \
    ExecutionRoleName=acme-hs-qa-reva-interceptor-exec \
    PolicyNamePrefix=acme-hs-qa-reva- \
    TokenSecretName=acme/hs-qa/reva/rtg-token \
    GatewayServiceRoleName=acme-hs-qa-gateway-role \
    AgentCoreGatewayName=acme-hs-qa-gateway \
    CognitoUserPoolName=acme-hs-qa-users \
    CognitoDomainPrefix=acme-hs-qa-login \
    PermissionsBoundaryArn=$BOUNDARY_ARN \
    TokenSecretKmsKeyArn=$KMS_ARN
```

The names this
produces, resource by resource, are the fourth column of the [names table](CONFIGURATION.md#2-every-name-the-stack-creates).

Add `--disable-rollback` while you are trying a new configuration: if a resource fails, CloudFormation then keeps what it
built so you can read the error. A stack that failed that way has to be deleted before you try again.

### 1c. Check what it created

The stack takes several minutes. When it reports `CREATE_COMPLETE`, list every resource and the name it was given:

```bash
aws cloudformation describe-stack-resources --stack-name "$STACK" --region "$AWS_REGION" \
  --query "StackResources[].[ResourceType,LogicalResourceId,PhysicalResourceId]" --output table
```

If you set a boundary, every role should carry it (the stack creates up to 7 roles):

```bash
for r in $(aws cloudformation describe-stack-resources --stack-name "$STACK" --region "$AWS_REGION" --query "StackResources[?ResourceType=='AWS::IAM::Role'].PhysicalResourceId" --output text); do echo "$r -> $(aws iam get-role --role-name "$r" --query Role.PermissionsBoundary.PermissionsBoundaryArn --output text)"; done
```

Check the gateway the stack created. The first command reads its id from the stack's outputs:

```bash
GW=$(aws cloudformation describe-stacks --stack-name "$STACK" --region "$AWS_REGION" --query "Stacks[0].Outputs[?OutputKey=='AgentCoreGatewayId'].OutputValue" --output text); echo "$GW"
aws bedrock-agentcore-control get-gateway --region "$AWS_REGION" --gateway-identifier "$GW" --query '{status:status,auth:authorizerType,protocol:protocolType,interceptors:interceptorConfigurations[].interceptionPoints}'
aws bedrock-agentcore-control list-gateway-targets --region "$AWS_REGION" --gateway-identifier "$GW" --query "items[].[name,status]" --output text
```

You should see `"status": "READY"`, `"auth": "CUSTOM_JWT"`, `"protocol": null` (on purpose, see [CONFIGURATION.md](CONFIGURATION.md#8-fixed-in-the-template)),
interceptors `REQUEST` and `RESPONSE`, and `healthsphere-tools  READY`.

If it failed, this shows the resource and the reason:

```bash
aws cloudformation describe-stack-events --stack-name "$STACK" --region "$AWS_REGION" \
  --query "StackEvents[?contains(ResourceStatus,'FAILED')].[LogicalResourceId,ResourceStatusReason]" --output table
```

| Reason you may see | Fix |
|---|---|
| A role, policy, secret or Cognito domain "already exists" | Choose another name. IAM names are shared by the whole account, the Cognito domain by everyone in the region |
| `AccessDenied` for a role, on an action in [the boundary list](CONFIGURATION.md#5-what-a-permissions-boundary-must-allow) | Your boundary does not allow that action |
| A rule message ("Set RevaRtgToken...", "CreateCognito must also be true...") | The combination is not allowed: see [CONFIGURATION.md](CONFIGURATION.md#4-combinations-the-stack-checks) |
| The secret cannot be decrypted | The key in `TokenSecretKmsKeyArn` is not the one the secret uses, or its key policy does not let the account's roles use it |
| `Parameter RevaRtgToken failed to satisfy constraint`, before anything is created | The value has a character outside letters, digits and `. _ ~ + / = -`: the clipboard held something else, or the token came with quotes, a space, a line break or a `Bearer ` prefix. Load it with the snippet in 1b |
| `AgentCoreGateway`: `Missing required parameter in input: "protocolType"` | An older copy of the template. The stack sends no `protocolType` on purpose (an untyped gateway can carry agent-runtime targets, one typed `MCP` cannot), and the SDK in the Lambda runtime insists on it, so the current template lifts that one client-side check. Use the current template |

To retry after a failed create, follow [Tear down](#tear-down) first.

## 2. Install the code and point the app at the stack

The stack you just created is not complete yet. It made the **interceptor function empty**, because the interceptor's code lives
in Reva's public repository, not in this one, and the tools function empty, because its code is in the app. This step fills
both. In order:

1. **Download** the latest interceptor code from [GitHub](https://github.com/reva-ai/reva-agentcore-gateway-authorization). Always take the
   latest version from its `main` branch, including when you reinstall or update: that is the version Reva supports.
2. **Zip** it, with `handler.py` and the `interceptor/` folder at the top of the zip (that is the layout the function runs).
3. **Upload** the zip to the interceptor function the stack created.
4. Upload the app's tools code to the tools function, and write the app's configuration.

Until the interceptor code is uploaded, every gateway request is denied.

The three commands below do items 1 to 3. Item 4 is the script in 2c. (`connect-stack.sh --deploy-interceptor` does 1 to 3 for you in
one go, see the end of 2b.)

### 2a. Download and zip the interceptor

This downloads a zip of the repository (no `git clone` needed) and builds `interceptor.zip` from it. Do it in a folder **outside
this repository**: files left in the repository make `deploy.sh` in step 3 refuse to run, because it treats them as uncommitted
changes. The first command makes that folder next to the repository and goes into it; 2b ends by coming back. It takes the
latest version, from the `main` branch.

**macOS or Linux** (needs `curl`, `unzip`, `zip`):

```bash
mkdir -p ../reva-interceptor-build && pushd ../reva-interceptor-build
curl -fsSL https://codeload.github.com/reva-ai/reva-agentcore-gateway-authorization/zip/main -o interceptor-src.zip
unzip -q interceptor-src.zip
(cd reva-agentcore-gateway-authorization-main && zip -qr ../interceptor.zip handler.py interceptor -x '*/__pycache__/*')
```

**Windows (PowerShell)** (Windows 10 or later; `curl.exe` and `tar.exe` come with it, `zip` is not needed):

```powershell
New-Item -ItemType Directory -Force ..\reva-interceptor-build | Out-Null; Push-Location ..\reva-interceptor-build
curl.exe -fsSL https://codeload.github.com/reva-ai/reva-agentcore-gateway-authorization/zip/main -o interceptor-src.zip
tar -xf interceptor-src.zip
Set-Location reva-agentcore-gateway-authorization-main
tar -a -c -f ..\interceptor.zip handler.py interceptor
Set-Location ..
```

If you prefer `git`: `git clone https://github.com/reva-ai/reva-agentcore-gateway-authorization` and then run the last zip command
(`zip` on macOS or Linux, `tar -a -c -f` on Windows) inside the cloned folder. Do not use PowerShell's `Compress-Archive`:
Windows PowerShell 5.1 writes `\` into the names inside the zip, and the function then cannot find `interceptor/`. In an account
with no access to GitHub, download the archive on another machine and continue from the unzip.

Check the zip has `handler.py` at its top:

```bash
unzip -l interceptor.zip | head
```

(Windows: `tar -tf interceptor.zip`; `Set-Location` is not needed for it.) You should see `handler.py` and `interceptor/...`, not a folder around them.

### 2b. Upload it to the stack's interceptor function

The function's name is in the stack's `InterceptorFunctionName` output.

**macOS or Linux:**

```bash
FN=$(aws cloudformation describe-stacks --stack-name "$STACK" --query "Stacks[0].Outputs[?OutputKey=='InterceptorFunctionName'].OutputValue" --output text)
aws lambda update-function-code --function-name "$FN" --zip-file fileb://interceptor.zip
```

**Windows (PowerShell):**

```powershell
$FN = aws cloudformation describe-stacks --stack-name $env:STACK --query "Stacks[0].Outputs[?OutputKey=='InterceptorFunctionName'].OutputValue" --output text
aws lambda update-function-code --function-name $FN --zip-file fileb://interceptor.zip
```

Then check the function has its code (the status should be `Successful`), and go back to the repository root, where the
remaining steps run (PowerShell: `Pop-Location` instead of `popd`):

```bash
aws lambda get-function-configuration --function-name "$FN" --query "LastUpdateStatus" --output text
popd
```

**The shortcut.** `connect-stack.sh --deploy-interceptor` (macOS, Linux, Git Bash or WSL) does 2a and 2b: it downloads, zips and
uploads, using `zip` and `unzip` if it finds them, else Python 3, else `tar`. It always takes the latest version
from `main`. Run it with `--dry-run` first to see the upload without making it. It is the same command as in 2c with one more flag:

```bash
./healthsphere/quickstart/connect-stack.sh --stack "$STACK" --region "$AWS_REGION" --deploy-interceptor --deploy-tools
```

### 2c. Upload the tools code and write the app's configuration

Run this from the root of this repository (add `--dry-run` first to see it):

```bash
./healthsphere/quickstart/connect-stack.sh --stack "$STACK" --region "$AWS_REGION" --deploy-tools
```

It prints `wrote ...` for each file and ends with a `next` list. It writes the app's `.config` (gateway route, and Cognito or Entra sign-in to match the stack) and
`healthsphere/healthsphere-agents/env/quickstart.env`, keeps every other line you already had, and backs the old file up. The
tools upload sends `healthsphere/tools/tools_lambda.py` to the tools function. If it cannot find the app, pass
`--app-dir <folder with run.sh>` (and `--agents-dir`, `--tools-file`). Add `--public-url https://your-host` if the app is not on
`http://localhost:8500`; the host must be one of the stack's `HumanAppCallbackUrlsCsv` URLs (the default is the localhost one,
so add yours there when you create the stack). The agents send the custom attributes under their bare
names (`mrn`, `hitl_status`, ...), which is what [`POLICIES.md`](../POLICIES.md) declares. Add `--hitl-prefix <prefix>` only if your
store declares them with a prefix. Signing an order always asks for approval in the app; add `--approvals reva` to let a Reva
policy decide instead ([how](UPGRADING.md#who-asks-for-approval)).

## 3. Deploy the agents (once)

(Windows: run `deploy.sh` in Git Bash or WSL, with Docker Desktop running; PowerShell cannot read the `VAR=value ./script` form.)

```bash
(cd healthsphere/healthsphere-agents && HS_ENV=quickstart ./deploy.sh)
```

The parentheses run it in a subshell, so you stay in the repository root for step 4. `deploy.sh` reads the profile name from
`AWS_PROFILE_NAME` (step 0). It builds one Docker image (Docker with buildx must be running), pushes it to an ECR repository
it creates, creates the execution role `AgentCore-healthsphere-agent-exec-<region>` if it is missing, and creates the three
agent runtimes. Expect about ten minutes, with long quiet stretches while the image builds.

**It refuses a checkout with uncommitted changes**, or one behind its remote (`REFUSING TO DEPLOY`). Edits you made count.
Commit or remove them, or set
`HS_ALLOW_DIRTY=1` (and `HS_ALLOW_BEHIND=1` for the second case) in front of the command.

**Accounts that need a permissions boundary on every role** must create the agents' role first, named
`AgentCore-healthsphere-agent-exec-<region>`, trusted by `bedrock-agentcore.amazonaws.com`, with the boundary and the
permissions of the inline policy `deploy.sh` attaches (around line 255). `deploy.sh` leaves an existing role as it is.

**Check the account and region first.** The runtime names are fixed (`clinical_orders_agent`, `records_agent`,
`admissions_agent`). If they already exist in that region, `deploy.sh` replaces their image and environment instead of
creating new ones, which breaks whatever uses them. This must print nothing:

```bash
aws bedrock-agentcore-control list-agent-runtimes --region "$AWS_REGION" --query "agentRuntimes[?agentRuntimeName=='clinical_orders_agent'||agentRuntimeName=='records_agent'||agentRuntimeName=='admissions_agent'].agentRuntimeName" --output text
```

If it prints names, deploy in another region (or account). The execution role `deploy.sh` creates is named
`AgentCore-healthsphere-agent-exec-<region>` (from `HS_ROLE_NAME`, which step 2 writes), so a second region of the same
account gets a role scoped to it and never reuses another region's. The image repository is per region already. A value
already exported in your shell wins over `env/quickstart.env`, so export `AWS_REGION` as the region you chose.

**Credentials.** `deploy.sh` runs every AWS command as `aws --profile <name>`, with the name from `AWS_PROFILE_NAME` (step 0). An
explicit profile ignores exported keys (`AWS_ACCESS_KEY_ID` and the others), so a profile holding expired temporary keys fails
with `ExpiredToken` even though `aws sts get-caller-identity` works in the same terminal on your exported keys. If you work from
temporary keys, the profile made from them in [step 0](#set-up-your-terminal-step-0) is the one to use; when the keys expire,
run those `aws configure set` commands again with fresh keys, and start the deploy soon after.

**The message `rtg: INCOMPLETE — this runtime will come back UNGOVERNED`** appears for each runtime, and the deploy still
succeeds. It means the agents' own Reva check, which needs the Reva address and a store that this quickstart does not ask
for, is switched off inside the runtimes. The interceptor on the gateway still decides every request that crosses the
gateway with your token. It only matters if you also want the agents to evaluate by themselves from inside their runtimes.

## 4. Register the agents on the gateway

The stack already registered the tools target (`healthsphere-tools`) and step 2 uploaded its code and the interceptor's. This step adds the three
agent runtimes from step 3. It needs an up-to-date AWS CLI (see [What you need](#what-you-need)): an older one rejects the agent-runtime target type before the call reaches AWS.

```bash
./healthsphere/quickstart/connect-stack.sh --stack "$STACK" --region "$AWS_REGION" --register
```

Add `--dry-run` first to see the calls. Add `--lock-runtimes` to also make each runtime invokable only through the
gateway (the control that makes "nothing goes around Reva" true; it blocks direct invokes, yours included).

Check that all four targets are there:

```bash
GW=$(aws cloudformation describe-stacks --stack-name "$STACK" --region "$AWS_REGION" --query "Stacks[0].Outputs[?OutputKey=='AgentCoreGatewayId'].OutputValue" --output text)
aws bedrock-agentcore-control list-gateway-targets --region "$AWS_REGION" --gateway-identifier "$GW" --query "items[].[name,status]" --output text
```

You should see `healthsphere-tools`, `clinical-orders`, `records` and `admissions`, each `READY`.

## 5. Run it

(Windows: run `run.sh` in Git Bash or WSL. Node.js can be the Windows install.)

```bash
(cd healthsphere/healthsphere && ./run.sh check; ./run.sh start)
```

`./run.sh check` only prints warnings and never stops the start. In gateway mode, which step 2 sets, the app needs no AWS keys:
the clinician's own token authenticates the call. The app uses keys only to invoke a runtime directly and to look up Slack
approvers.

Open `http://localhost:8500/healthsphere/signin`. The page first asks for your Reva token (the same one you gave the stack):
paste it, then sign in as a user. Each user's generated password is in Secrets Manager, under the stack's
`CognitoTestUserSecretsPrefix` output; the example fetches the clinician `emma.davis@healthsphere.com`, and every other
user has a secret under the same prefix:

```bash
PREFIX=$(aws cloudformation describe-stacks --stack-name "$STACK" --region "$AWS_REGION" \
  --query "Stacks[0].Outputs[?OutputKey=='CognitoTestUserSecretsPrefix'].OutputValue" --output text)
aws secretsmanager get-secret-value --secret-id "${PREFIX}emma.davis@healthsphere.com" --region "$AWS_REGION" \
  --query SecretString --output text
```

The [scenario guide (PDF)](../HealthSphere-scenario-guide.pdf) takes you through the suggestions in the chat: who signs in, what to
click, what to expect, and which policy decides it.

## When a question fails

The app logs every call it makes to the gateway. Read the last lines of `healthsphere/healthsphere/.runtime/logs/app.log`
(`./run.sh logs` follows the log and never returns). With `HS_TOKEN_LOG=true` in `.config` the log also holds clinicians' access
tokens: that is off by default, and such a log must not be shared. The line starting `[RESP]` or `[agent]` says where it stopped:

| What the app log says | What it means | Where to look |
|---|---|---|
| The sign-in page does not load or redirects wrongly | The Cognito callback does not match the app's address | `.config` (`COGNITO_REDIRECT_URI`, `APP_PUBLIC_URL`); the stack's `HumanAppCallbackUrlsCsv` |
| `gateway 403 code=rtg_unavailable` | The interceptor could not get a decision from Reva and denies by design (it never lets a request through unchecked) | The interceptor's log. Find the group with the command below, then read its latest events |
| `gateway 403` with another code (`policy_denied`, `rtg_rejected`) | Reva decided against the request, or did not accept the token or the user | The interceptor's log; and your Reva store must know this user's id (the Cognito `sub`, or the Entra object id) |
| `gateway 403 with no code`, and the chat says "Sign in again" | AWS refused the call before Reva was asked. Usually the sign-in has expired: with Cognito it lasts an hour | Sign out and sign in again. If it still happens, check that the gateway expects the sign-in you use (the stack's `IdentityProviderInUse` output) |
| `gateway 424 ... Received error (500) from runtime` | The request reached the agent, and the agent itself failed | The agent runtime's log, below |
| `ExpiredToken` in a terminal | Temporary AWS keys expired | Refresh them; step 3 |
| `gateway 424 ... Received error (500) from runtime`, and the agent's log ends `Access to Anthropic models is not allowed for this account` | Bedrock refuses the model call: the account has not accepted the Anthropic agreement in this region, or an organisation policy blocks the model or the region | `aws bedrock get-foundation-model-availability --model-id anthropic.claude-sonnet-4-6 --region "$AWS_REGION"`. If a direct `converse` call from your own terminal fails with the same message in every region and with the `global.` profile too, the block is on the account and only its owner or AWS Support can lift it. If the agreement is missing, update the stack with `CreateModelAccess=true` (it accepts the agreement for the whole account and cannot be undone) or enable the model in the Bedrock console; if a policy blocks it, use another region or ask whoever manages the organisation |

Find a log group by part of its name (Lambda and runtime log groups are not always named after the function):

```bash
aws logs describe-log-groups --region "$AWS_REGION" --query "logGroups[?contains(logGroupName,'<PART_OF_THE_FUNCTION_NAME>')].logGroupName" --output text
aws logs describe-log-groups --region "$AWS_REGION" --log-group-name-prefix /aws/bedrock-agentcore/runtimes/ --query "logGroups[].logGroupName" --output text
```

Then `aws logs tail <LOG_GROUP> --region "$AWS_REGION" --since 30m`. The interceptor logs the shape of each request, never tokens or
bodies. Each agent runtime has its own group; the supervisor is `clinical_orders_agent`.

## Tear down

Delete the stack. It removes the gateway, including the targets step 4 added, and the Cognito sign-in domain. It keeps, on
purpose, the Cognito user pool and the token secret (`DeletionPolicy: Retain`).

**Before you create a stack again with the same names**, for example after a first create that failed (a stack that failed to
create cannot be updated, only deleted), remove what was kept. The secret would otherwise fail with "already exists". These
delete permanently, so read them first. Read the pool and secret from the stack **before** deleting it, because the outputs
go with it:

```bash
POOL_ID=$(aws cloudformation describe-stacks --stack-name "$STACK" --region "$AWS_REGION" --query "Stacks[0].Outputs[?OutputKey=='CognitoUserPoolId'].OutputValue" --output text)
SECRET_ARN=$(aws cloudformation describe-stacks --stack-name "$STACK" --region "$AWS_REGION" --query "Stacks[0].Outputs[?OutputKey=='TokenSecretArn'].OutputValue" --output text)
echo "$POOL_ID $SECRET_ARN"
```

```bash
aws cloudformation delete-stack --stack-name "$STACK" --region "$AWS_REGION"
aws cloudformation wait stack-delete-complete --stack-name "$STACK" --region "$AWS_REGION"
aws cognito-idp delete-user-pool --user-pool-id "$POOL_ID" --region "$AWS_REGION"
```

Delete the secret only if the stack created it (you did not pass `ExistingTokenSecretName` or `ExistingTokenSecretArn`);
otherwise it is yours and stays:

```bash
aws secretsmanager delete-secret --secret-id "$SECRET_ARN" --force-delete-without-recovery --region "$AWS_REGION"
```

**The agents are not part of the stack.** Step 3 created three agent runtimes, an image repository and a role, and deleting the
stack leaves them. Delete them too if nothing else uses them:

```bash
IDS=$(aws bedrock-agentcore-control list-agent-runtimes --region "$AWS_REGION" --output text \
  --query "agentRuntimes[?contains(['clinical_orders_agent','records_agent','admissions_agent'], agentRuntimeName)].agentRuntimeId" | tr '\t' '\n')
echo "$IDS"
echo "$IDS" | while read -r ID; do
  aws bedrock-agentcore-control delete-agent-runtime --agent-runtime-id "$ID" --region "$AWS_REGION"
done
aws ecr delete-repository --repository-name healthsphere-agents --force --region "$AWS_REGION"
```

The agents take several minutes to go. When `list-agent-runtimes` no longer shows them, delete their logs and their role:

```bash
echo "$IDS" | while read -r ID; do
  aws logs delete-log-group --log-group-name "/aws/bedrock-agentcore/runtimes/$ID-DEFAULT" --region "$AWS_REGION"
done
ROLE="AgentCore-healthsphere-agent-exec-$AWS_REGION"
aws iam delete-role-policy --role-name "$ROLE" --policy-name permissions
aws iam delete-role --role-name "$ROLE"
```

A stack that failed early may have no outputs. Then set `POOL_ID` and `SECRET_ARN` from the names in the 1c listing
(`aws cognito-idp list-user-pools --max-results 60 --region "$AWS_REGION"` shows the pool ids).

## Status and known limitations

The template passes `cfn-lint`, and the Lambda code it embeds and `connect-stack.sh` are covered by offline tests in the Reva
interceptor repository. The interceptor function, its roles and the token secret are those of that repository's
`cloudformation/agentcore-gateway-interceptor.json`, which has been run in an account, with the differences in the table at
the end. The interceptor code itself is never copied here: it is downloaded from GitHub (step 2).

Confirmed on a real account:

- Creating the stack with your own names, a permissions boundary and a KMS key, including the gateway, its interceptor and the
  tools target.
- `connect-stack.sh`, including both code uploads, deploying the three agents and registering them (four targets `READY`).
- A fresh install in a region that had none, following this guide, up to a full chat turn. Reva's decisions were only logged
  for that turn (`MonitorMode=true`), because the store didn't hold that install's users yet.
- Switching a stack to Microsoft Entra ID with `IdentityProvider=entra`, and back to Cognito.
- Full chat turns with Entra sign-in and with Cognito sign-in, on interceptor 2.0.0: calls allowed, and calls refused by a
  policy that names an agent and a person (Policies 1 and 3 in [`POLICIES.md`](../POLICIES.md)).
- The intent version of Policy 3: the same question refused at the call to the Records Agent when the patient isn't Lily
  Armstrong's, and allowed for her own patients.
- Both ways of asking for approval: the app pausing an order until someone approves it, and a Reva `ask` policy on
  `sign_order`, approved and rejected (Policy 2).

These runs used Amazon Nova Pro (`HS_MODEL_ID`), not the default model.

Not run on AWS with this version, so check them in your own account first:

- The default model.
- Policy 4. It was run with an earlier build of 2.0.0.
- The Intent Drift guardrail, which stops the order hidden in a lab report (scenario 7 in the scenario guide). Without the
  guardrail, the order was placed and its signature waited for approval.
- Approvals in Slack.

The agents' own Reva check is off in this quickstart (see step 3).

| Limitation | What to do |
|---|---|
| `healthsphere-agents/deploy.sh` must read the stack's three machine client ids | It takes them from `HS_SUPERVISOR_CLIENT_ID`, `HS_RECORDS_CLIENT_ID` and `HS_ADMISSIONS_CLIENT_ID`, which step 2 writes into `env/quickstart.env`. Without them it falls back to another pool's ids, and each agent logs "no client secret". Calls through the gateway don't use these clients: they carry the signed-in person's token, and Reva learns which agent is calling from the interceptor. So with Entra you don't need an app per agent. Deploy with `HS_ENV=quickstart` so the file is read |
| Reva's policy store must know your identities | Its Cedar policies and topology are keyed to entity ids (the `_new` suffix) and to users. Your users have their own ids, so the store needs the HealthSphere topology and policies for your tenant. Ask your Reva contact |
| The interceptor reads one RTG token, from the secret | The HealthSphere app can also send a per-clinician token in `X-Reva-Runtime-Token`, which this interceptor does not use. Use the same token for the stack and at sign-in |
| The tools function keeps its orders in memory | `place_order` followed by `sign_order` in a later invocation can miss the order when the Lambda environment was recycled between the two calls. A DynamoDB table would fix it; it is not built |
| The tool list is in the template as well as in the app | The code is only in the app, but the seven tool definitions the gateway needs are also written into the template (`ToolsTarget`), mirroring the app's `target.json`. If the app adds or changes a tool, update the template's list too; a test compares them when the app is in the checkout |
| The app needs its settings before it can start working | Run step 2 before starting the app. `./run.sh check` lists what is missing |

## How this differs from `agentcore-gateway-interceptor.json`

(In the Reva interceptor repository.) The quickstart contains everything in that template, with the same parameters, and adds:

| | `agentcore-gateway-interceptor.json` | Quickstart |
|---|---|---|
| Names, boundary, KMS key | Required inputs | Optional; neutral names when empty, boundary and key only when given |
| RTG token | Generated placeholder; you put the real token in afterwards | `RevaRtgToken` parameter (hidden); a Rule requires it unless you give an existing secret |
| Interceptor code | Fetched by the stack (`GitHub`) or uploaded (`LocalZip`) | Never fetched by the stack: `connect-stack.sh --deploy-interceptor` downloads it from GitHub and uploads it (no bucket, no download function) |
| Gateway | You bring one and attach the interceptor | The stack creates it (no `protocolType`, which is what lets it take agent-runtime targets), with the interceptor on request and response; deleting the stack removes it and any targets added later |
| Sign-in | You bring one | Cognito pool, the app client, three machine clients, the `doctors` / `nurses` / `patients` groups, and the HealthSphere users with generated passwords |
| Gateway role | Optional | Also allowed to invoke the agent runtimes and the tools function registered on the gateway |
| Tools | Not covered | The HealthSphere tools function (code uploaded from the app by `connect-stack.sh --deploy-tools`) and its gateway target (`CreateToolsTarget`), plus a permission for gateways of the account to invoke the interceptor |
| Bedrock model access | Not covered | Accepted for the model in `FoundationModelIdsCsv` (switch off with `CreateModelAccess=false`) |
