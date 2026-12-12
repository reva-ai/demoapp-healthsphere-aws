# HealthSphere — policies and run-time attributes

Store: Healthsphere Clinical Assistant App. Entities use the `_new` suffix.
Every attribute name below is the bare name. Nothing carries the
`HealthsphereClinicalAssistantApp_` prefix.

## Run Time Attributes (Schema tab → Run Time Attributes)

Schema name for all four: `AgenticAI`. Type: `String`. Required: off. Default: leave empty.

| Attribute name | Actions | Values the agents send | Read by |
|---|---|---|---|
| `mrn` | `invokeTool`, `invokeAgent` | `MRN-1001` … `MRN-1004` | Policies 1, 3, 4 |
| `hitl_status` | `invokeTool` | `approved` or `rejected` | Policy 2 |
| `hitl_approver` | `invokeTool` | the approving clinician's Cognito sub | Policy 4 |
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
- **Declare each attribute for every action in its row.** An attribute only reaches Cedar on the actions it is declared for. `mrn` declared for `invokeTool` only was missing on `invokeAgent` hops.
- **Save the schema before the policies.** A policy that reads an attribute the saved schema doesn't have for that action is rejected as "impossible: evaluates to false for all valid requests".

## Policies (4)

> **Before you save these policies, replace the three user placeholders.** Reva identifies a user by
> their Cognito `sub`, and your stack created its own users, so the ids are unique to your pool. A
> policy saved with a placeholder, or with another pool's id, saves without error and never fires.

| Placeholder | User (Cognito username) | Used in |
|---|---|---|
| `<EMMA_DAVIS_SUB>` | `emma.davis@healthsphere.com` (Dr. Emma Davis) | Policy 1 |
| `<SARAH_JOHNSON_SUB>` | `sarah.johnson@healthsphere.com` (Dr. Sarah Johnson) | Policy 4 |
| `<LILY_ARMSTRONG_SUB>` | `lily.armstrong@healthsphere.com` (Lily Armstrong) | Policy 3 |

List every user with their `sub` (the pool id is the stack's `CognitoUserPoolId` output):

```bash
POOL=$(aws cloudformation describe-stacks --stack-name "$STACK" --region "$AWS_REGION" --query "Stacks[0].Outputs[?OutputKey=='CognitoUserPoolId'].OutputValue" --output text)
aws cognito-idp list-users --user-pool-id "$POOL" --region "$AWS_REGION" --query "Users[].[Username,Attributes[?Name=='sub'].Value|[0]]" --output text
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
Denies the Clinical Orders Agent consulting the Records Agent for a chart on behalf of Lily Armstrong when the patient is not on her assignment (MRN-1003, MRN-1004).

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

## Before you rely on these

- **The agents must send the bare names.** Set `HITL_ATTR_PREFIX=NONE` for the agents (the quickstart's `connect-stack.sh` writes it). With any other value they send prefixed names, these policies never match, and everything is allowed.
- **Save the schema first.** A policy that reads an attribute the saved schema lacks is rejected as "impossible".
- Every policy here is a `forbid`; the topology generates the allows.
