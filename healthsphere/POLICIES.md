# HealthSphere — policies and run-time attributes

Every attribute name below is the bare name, with no prefix.

**The ids have to match your store.** The policies use the ids the quickstart sends to Reva, which end in `_new`. If your Reva
console shows other ids for the agents or the MCP server, use those here and in the stack's `TargetsJson` parameter. Reva is
asked about each tool as `<MCP server id>/<tool name>`, so it has to hold the tools under those ids too.

**These only take things away.** Keep your store's default policy that permits everything. The policies below restrict it.

**The agents have to be version 2.0.0 or later.** Before that, Reva saw every call as the signed-in person's, and a policy that
names an agent never applied.

## Run Time Attributes (Schema tab → Run Time Attributes)

Schema name for all four: `AgenticAI`. Type: `String`. Required: off. Default: leave empty.

| Attribute name | Actions | Values the agents send | Read by |
|---|---|---|---|
| `mrn` | `invokeTool`, `invokeAgent` | `MRN-1001` … `MRN-1004`, on tool calls and on calls to another agent | Policies 1, 3, 4 |
| `hitl_status` | `invokeTool` | `approved` or `rejected` | Policy 2 |
| `hitl_approver` | `invokeTool` | the approving clinician's user id (Cognito `sub`, or Entra object id) | Policy 4 |
| `hitl_approval_id` | `invokeTool` | the approval's id | none (sent with every verdict) |

### What to put in each box

One row per attribute (**+ New attribute**). The columns are, left to right:

| Box | `mrn` | `hitl_status` | `hitl_approver` | `hitl_approval_id` |
|---|---|---|---|---|
| **Schema Name** (dropdown) | `AgenticAI` | `AgenticAI` | `AgenticAI` | `AgenticAI` |
| **Attribute Name** (text) | `mrn` | `hitl_status` | `hitl_approver` | `hitl_approval_id` |
| **Attribute Type** (dropdown) | `String` | `String` | `String` | `String` |
| **Default Value** | leave empty (shows `-`) | leave empty | leave empty | leave empty |
| **Action** (multi-select) | tick **`invokeAgent`** and **`invokeTool`** | tick **`invokeTool`** only | tick **`invokeTool`** only | tick **`invokeTool`** only |
| **Required** (toggle) | off | off | off | off |

- The grey rows with a lock icon (`promptIntent`, `chain`, `geo`, `approvalToken` and so on) are built in. Leave them alone.
- The Action box for `mrn` shows `invokeAg… +1 more`. Open it and check that the two ticked values are `invokeAgent` and `invokeTool`.
- Save the schema (the Save or Publish control for the Schema tab, not the policy Save) before saving any policy.

- **Default empty and Required off.** Every policy tests `context has …` before reading an attribute, so "absent" has to be a possible state.
- **Declare each attribute for every action in its row.** An attribute only reaches Cedar on the actions it is declared for.
- **The patient is on tool calls and on calls to another agent.** On a tool call, `mrn` is an argument of the tool. On a call to another agent, it is there when the question names exactly one patient. It is not on the first call, from the app to the Clinical Orders Agent.
- **Save the schema before the policies.** A policy that reads an attribute the saved schema doesn't have for that action is rejected as "impossible: evaluates to false for all valid requests".

## Policies (4)

> **Before you save these policies, replace the three user placeholders.** Reva identifies a user by
> their Cognito `sub`, or by their Entra object id if you [sign in with Entra](quickstart/ENTRA.md). The ids are
> unique to your pool or tenant. A policy saved with a placeholder, or with somebody else's id, saves without
> error and never fires.

| Placeholder | User (Cognito username) | Used in |
|---|---|---|
| `<EMMA_DAVIS_SUB>` | `emma.davis@healthsphere.com` (Dr. Emma Davis) | Policy 1 |
| `<SARAH_JOHNSON_SUB>` | `sarah.johnson@healthsphere.com` (Dr. Sarah Johnson) | Policy 4 |
| `<LILY_ARMSTRONG_SUB>` | `lily.armstrong@healthsphere.com` (Lily Armstrong) | Policy 3 |

With Cognito, list every user with their `sub` (the pool id is the stack's `CognitoUserPoolId` output):

```bash
POOL=$(aws cloudformation describe-stacks --stack-name "$STACK" --region "$AWS_REGION" --query "Stacks[0].Outputs[?OutputKey=='CognitoUserPoolId'].OutputValue" --output text)
aws cognito-idp list-users --user-pool-id "$POOL" --region "$AWS_REGION" --query "Users[].[Username,Attributes[?Name=='sub'].Value|[0]]" --output text
```

With Entra, print one person's object id:

```bash
az ad user show --id emma.davis@contoso.onmicrosoft.com --query id -o tsv
```

The same ids must be on the `Identity::User` entities in your Reva topology.

### Policy 1 — `Deny invokeTool for records_agent_new`
Denies records_agent_new calling get_lab_results on behalf of Dr. Emma Davis for MRN-1003.

```cedar
forbid (
    principal == AgenticAI::Agent::"records_agent_new",
    action == AgenticAI::Action::"invokeTool",
    resource == AgenticAI::Tool::"healthsphere-mcp_new/get_lab_results"
)
when {
    context has onBehalfOf &&
    context.onBehalfOf == Identity::User::"<EMMA_DAVIS_SUB>" &&
    context has mrn &&
    context.mrn == "MRN-1003"
};
```

### Policy 2 — `Forbid clinical_orders_agent_new from invoking healthsphere-mcp_new/sign_order`
Denies clinical_orders_agent_new signing an order when the reviewing clinician rejected it.

```cedar
forbid (
    principal == AgenticAI::Agent::"clinical_orders_agent_new",
    action == AgenticAI::Action::"invokeTool",
    resource == AgenticAI::Tool::"healthsphere-mcp_new/sign_order"
)
when {
    context has hitl_status &&
    context.hitl_status == "rejected"
};
```

### Policy 3 — `Lily Armstrong reads charts only for her assigned patients`
Denies the Records Agent reading a chart or lab results for Lily Armstrong when the patient is not on her assignment (MRN-1003, MRN-1004).

New in 2.0.0: it checks the tool calls, so it covers charts and lab results whatever the question was. The 1.0.0 version decides on the intent of the question. It is below, and you can use both.

```cedar
forbid (
    principal == AgenticAI::Agent::"records_agent_new",
    action == AgenticAI::Action::"invokeTool",
    resource
)
when {
    (resource == AgenticAI::Tool::"healthsphere-mcp_new/get_patient" ||
     resource == AgenticAI::Tool::"healthsphere-mcp_new/get_lab_results") &&
    context has onBehalfOf &&
    context.onBehalfOf == Identity::User::"<LILY_ARMSTRONG_SUB>" &&
    !(context has mrn &&
      ["MRN-1003", "MRN-1004"].contains(context.mrn))
};
```

#### By intent

The same rule on the call between the two agents, decided on what the question is for: Reva matches it to the skills of the agent being called. It is the 1.0.0 version, unchanged. Keep the policy above as well, because it also covers questions Reva reads as something else, such as lab results only.

It needs two things:

- The skill `patient-records` on the Records Agent in Reva, with the description "Retrieve patient demographics and clinical records." Without it the policy never applies.
- The 2.0.0 agents. Earlier ones, 2.0.0-rc.1 and rc.2 included, don't send the patient number on this call, so with the skill loaded this policy would refuse her every chart.

```cedar
forbid (
    principal == AgenticAI::Agent::"clinical_orders_agent_new",
    action == AgenticAI::Action::"invokeAgent",
    resource == AgenticAI::Agent::"records_agent_new"
)
when {
    context has onBehalfOf &&
    context.onBehalfOf == Identity::User::"<LILY_ARMSTRONG_SUB>" &&
    context has promptIntent &&
    context.promptIntent.contains(AgenticAI::Skill::"patient-records") &&
    !(context has mrn &&
      ["MRN-1003", "MRN-1004"].contains(context.mrn))
};
```

### Policy 4 — `Separation of duties: Dr. Sarah Johnson may not approve orders for her brother`
Denies signing an order for Lucas Bennett (MRN-1003) when the approval came from his sister, Dr. Sarah Johnson.

```cedar
forbid (
    principal == AgenticAI::Agent::"clinical_orders_agent_new",
    action == AgenticAI::Action::"invokeTool",
    resource == AgenticAI::Tool::"healthsphere-mcp_new/sign_order"
)
when {
    context has hitl_approver &&
    context.hitl_approver == "<SARAH_JOHNSON_SUB>" &&
    context has mrn &&
    context.mrn == "MRN-1003"
};
```

## Optional policies

### Ask for approval before signing

Lets Reva decide when a signature needs approval, instead of the app. The app shows the text in `@obligation` with Approve and
Reject buttons. Before you add it, run `connect-stack.sh --approvals reva` and deploy the agents again: see
[who asks for approval](quickstart/UPGRADING.md#who-asks-for-approval).

```text
@obligation("A second clinician must approve this order before it can be signed.")
ask (
    principal == AgenticAI::Agent::"clinical_orders_agent_new",
    action == AgenticAI::Action::"invokeTool",
    resource == AgenticAI::Tool::"healthsphere-mcp_new/sign_order"
);
```

Policies 2 and 4 still apply, before and after an approval. `ask` works for the supervisor's own tools: `place_order`,
`sign_order` and `record_vitals`. The app can't resume a records or admissions call after an approval yet.

### Refuse callers Reva doesn't know

Anyone with a valid token from your user directory can reach the gateway, including another application with a token of its own.
Reva doesn't know such a caller, so a store that permits everything lets it through. This refuses it:

```cedar
forbid (
    principal,
    action,
    resource
)
when {
    principal is Identity::User &&
    !(principal has externalId)
};
```

**Check first that every `Identity::User` in your store has an `externalId`.** Anyone without one, or not in Reva at all, is
refused at their first question. Users imported by Reva's Microsoft Entra integration have it.

## Before you rely on these

- **The agents must send the bare names.** Set `HITL_ATTR_PREFIX=NONE` for the agents (the quickstart's `connect-stack.sh` writes it). With any other value they send prefixed names, these policies never match, and everything is allowed.
- **Save the schema first.** A policy that reads an attribute the saved schema lacks is rejected as "impossible".
- **Test each one.** A policy with a wrong id saves without error and never fires. Ask the question it should stop, and look for the refusal in Reva's decision log.
