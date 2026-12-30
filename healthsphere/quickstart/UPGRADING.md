# Upgrading from 1.0.0 to 2.0.0

## What is new

| Change | What it means for you |
|---|---|
| **Reva sees which agent is calling** | In 1.0.0 every call the agents made was judged as the signed-in person's. Policies that name an agent never applied, and nothing said so. Now they apply |
| **Approvals work with Reva's `ask` policies** | A Reva policy can stop a call until somebody approves it. The app shows Approve and Reject in the chat and on the Tasks page. Slack is still supported |
| **The approved order is the one that gets signed** | 1.0.0 ran the whole request again after an approval, which placed a second order and tried to sign that one |
| **Microsoft Entra ID sign-in** | Optional. Cognito stays the default. See [ENTRA.md](ENTRA.md) |
| **Tokens are no longer logged** | 1.0.0 wrote each user's full access token to the app's log |

## Expect some calls to be refused that used to go through

All four sample policies in [POLICIES.md](../POLICIES.md) name an agent as the caller, so none of them ever applied in 1.0.0. If
they are in your store, they start to work after the upgrade. Do this before you upgrade:

1. **Look for policies whose `principal` is an agent.** Those are the ones that will start to apply.
2. **Add the new Policy 3.** You can keep the 1.0.0 version beside it, because the 2.0.0 agents send the patient number it
   reads. Deploy the agents again as part of the upgrade: with older ones, the 1.0.0 version would refuse every chart Lily
   Armstrong asks for, her own patients included.

## Steps

Run everything from the repository root, in a terminal set up as in [step 0](README.md#set-up-your-terminal-step-0).

**1. Get the new version of this repository.** Your `.config` and `env/quickstart.env` are kept.

**2. Update the interceptor and the app's settings.** This installs the latest interceptor. You need 2.0.0 or later.

```bash
./healthsphere/quickstart/connect-stack.sh --stack "$STACK" --region "$AWS_REGION" --deploy-interceptor
```

**3. Deploy the agents again.** This is the step that lets Reva see them.

```bash
(cd healthsphere/healthsphere-agents && HS_ENV=quickstart ./deploy.sh)
```

**4. Delete the app's old log and start the app again.** The log holds access tokens.

```bash
(cd healthsphere/healthsphere && ./run.sh stop; rm -f .runtime/logs/app.log; ./run.sh start)
```

You don't need to update the CloudFormation stack unless you want Entra sign-in.

## Check it

Ask for a patient's lab results, then open Reva's decision log for that chat. The first call is the person's. The calls after
it should show an agent as the caller, on behalf of that person. If they all still show the person, the agents weren't deployed
again.

## Who asks for approval

Signing an order needs approval. Either the app or Reva can ask for it. Use one, never both: with both, the app stops the
order before Reva is asked, and the approved order is then refused with "Reva still asks for approval".

| | How to set it | When it asks |
|---|---|---|
| **The app** (default, as in 1.0.0) | `connect-stack.sh --approvals app` | Always, for `sign_order` |
| **Reva** | `connect-stack.sh --approvals reva`, and an `ask` policy ([example](../POLICIES.md#ask-for-approval-before-signing)) | When the policy says so |

Deploy the agents again after changing it. With `reva` and no `ask` policy, orders are signed without any approval. Reva's
approvals are short-lived, a few minutes in our tests. After that the request closes and has to be made again.
