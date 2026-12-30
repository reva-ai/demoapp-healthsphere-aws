# Sign in with Microsoft Entra ID

HealthSphere signs people in with Amazon Cognito by default. This page switches it to Microsoft Entra ID. It is optional:
skip it if Cognito is fine for you.

You can switch a stack you already have, or start a new one this way. Switching back is one command.

## What changes

| Part | With Cognito | With Entra |
|---|---|---|
| Sign-in page | Cognito's | Microsoft's |
| Tokens the gateway accepts | From the stack's user pool | From your tenant, issued for your API app |
| How Reva identifies a person | `sub` | `oid`, the Entra object id |
| Agents, tools, Reva policies' structure | | No change |

The stack still creates its Cognito user pool, but nobody signs in with it.

**You need two Entra apps, and none for the agents.** On every call the agents pass on the signed-in person's token, and the
interceptor tells Reva which agent is calling. An Entra app per agent would not be used.

## What you need

- The quickstart running, or at least steps 0 and 1 of [README.md](README.md) ready to go.
- Reva's AgentCore interceptor **2.0.0 or later**. Older versions identify Entra users to Reva by the wrong id after the first
  call, so policies that name a person are skipped without any error. Step 4 below installs the latest one.
- The Azure CLI (`az`) signed in to your tenant, and `jq`.
- Someone who can create app registrations and grant admin consent in your tenant.

## 1. Create the two apps

The first app stands for the gateway. The second is the one people sign in with. Neither has a secret.

```bash
TENANT=$(az account show --query tenantId -o tsv); GRAPH=https://graph.microsoft.com/v1.0
API=$(az ad app create --display-name healthsphere-api --sign-in-audience AzureADMyOrg --requested-access-token-version 2 --query appId -o tsv)
az ad app update --id "$API" --identifier-uris "api://$API"
az rest --method PATCH --url "$GRAPH/applications(appId='$API')" --headers Content-Type=application/json \
  --body "$(jq -nc --arg id "$(uuidgen | tr A-Z a-z)" '{api:{requestedAccessTokenVersion:2,oauth2PermissionScopes:[{id:$id,value:"access_as_user",type:"User",isEnabled:true,adminConsentDisplayName:"Use HealthSphere",adminConsentDescription:"Call the HealthSphere gateway as the signed-in user"}]}}')"
az ad sp create --id "$API" --query id -o tsv
```

```bash
ROLES=$(jq -nc --arg d "$(uuidgen | tr A-Z a-z)" --arg n "$(uuidgen | tr A-Z a-z)" '[{id:$d,value:"doctors"},{id:$n,value:"nurses"}] | map(. + {displayName:.value,description:.value,isEnabled:true,allowedMemberTypes:["User"]})')
WEB=$(az ad app create --display-name healthsphere-web --sign-in-audience AzureADMyOrg --app-roles "$ROLES" \
  --public-client-redirect-uris http://localhost:8500/healthsphere/auth/callback http://localhost:8500/healthsphere/signin --query appId -o tsv)
WEB_SP=$(az ad sp create --id "$WEB" --query id -o tsv)
echo "tenant $TENANT"; echo "api    $API"; echo "web    $WEB"
```

If the app doesn't run on `http://localhost:8500`, use its real address in both redirect addresses.

## 2. Allow the sign-in

This grants consent for your whole tenant, for the web app only. It lets the web app call the gateway as the person who
signed in, and read their name and email.

```bash
az ad app permission grant --id "$WEB" --api "$API" --scope access_as_user
az ad app permission grant --id "$WEB" --api 00000003-0000-0000-c000-000000000000 --scope "openid profile email"
```

## 3. Give people a role

The demo's patients belong to fixed clinicians, matched by the part of the sign-in name before the `@`. So use accounts such
as `emma.davis@<your domain>`, `sarah.johnson@<your domain>` and `david.brown@<your domain>`. Their role decides whether the
app shows them the doctor's or the nurse's view.

```bash
DOMAIN=contoso.onmicrosoft.com     # your users' domain
ROLE=$(jq -r '.[] | select(.value=="doctors").id' <<<"$ROLES")
for u in emma.davis sarah.johnson david.brown; do
  P=$(az ad user show --id "$u@$DOMAIN" --query id -o tsv); echo "$u  $P"
  az rest --method POST --url "$GRAPH/servicePrincipals/$WEB_SP/appRoleAssignedTo" --headers Content-Type=application/json \
    --body "{\"principalId\":\"$P\",\"resourceId\":\"$WEB_SP\",\"appRoleId\":\"$ROLE\"}" --query principalDisplayName -o tsv
done
```

Keep the ids it prints: they are the people's object ids, which step 5 needs.

## 4. Switch the stack and the app

`$STACK`, `$AWS_REGION` and `$BUCKET` are the ones from [README.md](README.md). Settings you don't name keep their value. For
a new stack, add `RevaRtgToken="$RTG_TOKEN"` and carry on with the README afterwards.

```bash
aws cloudformation deploy --stack-name "$STACK" --region "$AWS_REGION" \
  --template-file healthsphere/quickstart/reva-agentcore-quickstart.json --s3-bucket "$BUCKET" --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides IdentityProvider=entra EntraTenantId="$TENANT" EntraApiAppId="$API" EntraWebAppId="$WEB" EntraLoginDomain="$DOMAIN"
```

```bash
./healthsphere/quickstart/connect-stack.sh --stack "$STACK" --region "$AWS_REGION" --deploy-interceptor
```

```bash
./healthsphere/healthsphere/run.sh restart
```

The stack now accepts Entra tokens and identifies people by `oid`. `connect-stack.sh` wrote the matching values to the app's
`.config`. The agents don't need to be deployed again for this.

## 5. Use the object ids in Reva

A person's id has to be the same in three places: the token, the `Identity::User` entity in Reva, and any policy that names
them. With Entra that id is the object id from step 3.

- **Users in Reva:** their entity id has to be the object id. Users imported by Reva's Microsoft Entra integration already
  have it.
- **Policies:** in [POLICIES.md](../POLICIES.md), put object ids where it says `<EMMA_DAVIS_SUB>` and so on.
- **Slack approvals, if you use them:** add each clinician's object id to `SLACK_APPROVER_MAP`. The app's `.config.example`
  shows the format. Without it their decisions are refused.

## 6. Check it

Sign in as Emma and ask for a patient's lab results. In Reva's decision log, the user should be her object id on **every**
row of that chat, not only the first.

## When something fails

| What you see | Likely cause |
|---|---|
| Microsoft says the redirect address doesn't match | The app's address isn't registered on the web app exactly as in step 1 |
| Microsoft asks for a client secret | The redirect address was registered as "Web". It has to be a public client address, as in step 1 |
| Microsoft says the person or an admin has to consent | Step 2 wasn't run, or not by someone allowed to grant consent |
| Sign-in works, then every question says "Your sign-in has expired" or "authorization denied by policy", with no code after `gateway 403` in the app's log | The gateway still expects Cognito, or another API app. Check the stack's `IdentityProviderInUse` and `EntraApiAppId` outputs |
| A policy that names a person never applies | Their id differs in one of the three places in step 5, or the interceptor is older than 2.0.0 |
| The app doesn't start, and the log mentions `HS_IDP` | An `ENTRA_` value is missing from `.config`. Run `connect-stack.sh` again |

## Go back to Cognito

```bash
aws cloudformation deploy --stack-name "$STACK" --region "$AWS_REGION" \
  --template-file healthsphere/quickstart/reva-agentcore-quickstart.json --s3-bucket "$BUCKET" --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides IdentityProvider=cognito
```

Then run `connect-stack.sh` and `run.sh restart` as in step 4, and use the Cognito ids in Reva again.
