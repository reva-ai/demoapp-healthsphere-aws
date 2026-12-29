#!/usr/bin/env bash
# Build once, push once, create three AgentCore runtimes.
#
#     ./deploy.sh              build, push, deploy all three
#     ./deploy.sh --skip-build use the image already in ECR
#
# Order matters: records and admissions are created first, then the supervisor
# with both their ARNs, because the supervisor cannot delegate to runtimes that
# do not exist yet.
#
# PROVENANCE. Every image is tagged with the git SHA as well as `latest`, the
# SHA is printed before anything is pushed, and it is set on each runtime as
# HS_GIT_SHA so you can ask a live runtime which commit it is.
#
# This exists because `latest` is a mutable tag on a shared repository, and on
# 11 Aug 2026 two people deploying from different checkouts silently overwrote
# each other. The second push reverted four commits, nothing said so, and the
# symptom surfaced an hour later as unexplained denials in the decision log —
# the running code was calling a function that had been deleted. Finding that
# cost more than these checks ever will.
#
# Escape hatches, each deliberately separate so you disable only what you mean:
#   HS_ALLOW_DIRTY=1      deploy with uncommitted changes
#   HS_ALLOW_BEHIND=1     deploy from a checkout behind origin
#   HS_ALLOW_OVERWRITE=1  replace an image built from an unrelated commit
set -euo pipefail

HERE_EARLY="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# ---------------------------------------------------------------- store profile
# HS_ENV picks a policy store. See env/README.md.
#
#     HS_ENV=preview ./deploy.sh
#     HS_ENV=dev     ./deploy.sh
#
# A store is not just an id: RTG_URL, POLICYSTORE_ID, RTG_AUTH_TOKEN and
# HITL_ATTR_PREFIX all move together, and the prefix is the one that fails
# quietly — it comes from the store's NAME, and a stale one leaves every
# attribute and HITL policy publishing and never matching.
#
# Anything already exported wins, so a profile can be used with one value
# overridden:
#     HS_ENV=preview RTG_AUTH_TOKEN='eyJ...' ./deploy.sh
#
# RTG_AUTH_TOKEN is only deployed with REVA_TOKEN_SOURCE=config. The default,
# browser, takes each clinician's own token at sign-in (it travels in the
# invocation payload) and deploys the runtimes with NO token at all.
if [[ -n "${HS_ENV:-}" ]]; then
  ENV_FILE="$HERE_EARLY/env/${HS_ENV}.env"
  if [[ ! -f "$ENV_FILE" ]]; then
    printf "\nREFUSING TO DEPLOY — no profile at env/%s.env\n\n  Available: %s\n  Copy an example and fill in RTG_AUTH_TOKEN.\n\n" \
      "$HS_ENV" "$(ls "$HERE_EARLY/env"/*.env 2>/dev/null | xargs -n1 basename 2>/dev/null | tr '\n' ' ' || echo 'none — see env/*.env.example')" >&2
    exit 1
  fi
  # Existing exports take precedence: read the file, skip anything already set.
  # `|| [[ -n "$k" ]]` catches a file with no trailing newline: read returns
  # non-zero on the final partial line, so a plain `while read` exits BEFORE
  # exporting it. env/preview.env ended that way and the last key in the file
  # is RTG_AUTH_TOKEN -- the deploy took preview's URL and store but kept the
  # previous runtime's token, and said so in one word ("preserved") that reads
  # as intentional. Nothing failed until the first hop.
  while IFS='=' read -r k v || [[ -n "$k" ]]; do
    [[ "$k" =~ ^[[:space:]]*# || -z "$k" ]] && continue
    k="${k// /}"
    [[ -z "${!k:-}" ]] && export "$k=$v"
  done < "$ENV_FILE"
  echo "  profile   env/${HS_ENV}.env  store=${POLICYSTORE_ID:-unset}  prefix=${HITL_ATTR_PREFIX:-default}"
fi

# Validate the mode BEFORE anything is built. entities.py raises on an unknown
# value, but that raise happens inside the microVM after the image is pushed and
# the runtime updated -- both processes crash-loop and the deploy has already
# reported success. Catching a typo costs one case statement and no build.
if [[ -n "${HS_AUTHZ_MODE:-}" ]]; then
  case "$HS_AUTHZ_MODE" in
    sdk|evaluate|hybrid) ;;
    *)
      printf "\nREFUSING TO DEPLOY — HS_AUTHZ_MODE=%s is not one of: sdk evaluate hybrid\n\n" \
        "$HS_AUTHZ_MODE" >&2
      exit 1 ;;
  esac
fi

PROFILE="${AWS_PROFILE_NAME:-default}"
REGION="${AWS_REGION:-us-west-2}"
ACCOUNT=$(aws --profile "$PROFILE" sts get-caller-identity --query Account --output text)
REGISTRY="$ACCOUNT.dkr.ecr.$REGION.amazonaws.com"
REPO="healthsphere-agents"
IMAGE="$REGISTRY/$REPO:latest"
# The role's trust policy and its ECR and log permissions name ONE region, and IAM roles are account-wide, so an
# account that deploys in a second region needs a role of its own there. HS_ROLE_NAME sets it (the default is
# unchanged); healthsphere/quickstart/connect-stack.sh writes a region-suffixed name into env/quickstart.env.
ROLE_NAME="${HS_ROLE_NAME:-AgentCore-healthsphere-agent-exec}"
ROLE_ARN="arn:aws:iam::$ACCOUNT:role/$ROLE_NAME"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# AgentCore hands a runtime only the headers its OWN allowlist names; the gateway
# target's allowedRequestHeaders is a separate list. Without Txn-Token here the
# agent never sees its token and Reva judges every nested call as the user.
# update-agent-runtime replaces the whole configuration, so it is sent each time.
HEADER_ALLOWLIST='{"requestHeaderAllowlist":["Txn-Token","X-REVA-TOKEN","traceparent","baggage"]}'

# Cognito app clients — one per agent, client_credentials only. These are the
# same ids that form the base of the agent entity ids in common/entities.py:
# the entity id is the m2m client id plus the ownership suffix.
USER_POOL_ID="${USER_POOL_ID:-}"
# The pool's hosted domain, confirmed 1 Sep. NOT derivable from the pool id: the
# prefix is chosen when the domain is created, and a derived guess
# (region + pool id) failed DNS with "Name or service not known" — which reads
# as a network fault rather than a wrong hostname. Override per environment:
#   COGNITO_TOKEN_URL=https://<domain>.auth.us-west-2.amazoncognito.com
# Getting it wrong is a soft failure: the agent cannot mint its m2m token and
# agent-to-agent hops fall back rather than erroring.
COGNITO_TOKEN_URL="${COGNITO_TOKEN_URL:-}"

client_id_for() {
  # healthsphere/quickstart/connect-stack.sh writes the ids of ITS pool's machine clients into
  # env/<HS_ENV>.env. There is no fallback: deploy with HS_ENV=quickstart.
  case "$1" in
    supervisor) echo "${HS_SUPERVISOR_CLIENT_ID:-}" ;;
    records)    echo "${HS_RECORDS_CLIENT_ID:-}" ;;
    admissions) echo "${HS_ADMISSIONS_CLIENT_ID:-}" ;;
    *)          echo "" ;;
  esac
}

say() { printf "\n=== %s\n" "$*"; }
die() { printf "\nREFUSING TO DEPLOY — %s\n" "$*" >&2; exit 1; }

# ---------------------------------------------------------------- provenance
# What commit is this, and is it safe to put on a shared tag?
GIT_SHA=""; GIT_DESC="not a git checkout"
if git -C "$HERE" rev-parse --git-dir >/dev/null 2>&1; then
  GIT_SHA="$(git -C "$HERE" rev-parse --short=12 HEAD)"
  GIT_DESC="$(git -C "$HERE" log -1 --format='%s' | cut -c1-64)"

  if [[ -n "$(git -C "$HERE" status --porcelain)" ]]; then
    if [[ "${HS_ALLOW_DIRTY:-}" == "1" ]]; then
      echo "  ! uncommitted changes — deploying anyway (HS_ALLOW_DIRTY=1)"
      GIT_SHA="$GIT_SHA-dirty"
    else
      git -C "$HERE" status --short | head -10 | sed 's/^/      /'
      die "the working tree has uncommitted changes.

  Whatever you deploy from here exists only on this machine. That is exactly
  how four commits got reverted on 11 Aug: an image built from an uncommitted
  checkout took the 'latest' tag, and the change was in nobody's repository.

  Commit and push, or set HS_ALLOW_DIRTY=1 if you really mean it."
    fi
  fi

  # Behind origin? Fetch quietly; being offline is not a reason to refuse.
  if git -C "$HERE" fetch origin --quiet 2>/dev/null; then
    UPSTREAM="$(git -C "$HERE" rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null || echo '')"
    if [[ -n "$UPSTREAM" ]]; then
      BEHIND="$(git -C "$HERE" rev-list --count "HEAD..$UPSTREAM" 2>/dev/null || echo 0)"
      if [[ "$BEHIND" != "0" ]]; then
        if [[ "${HS_ALLOW_BEHIND:-}" == "1" ]]; then
          echo "  ! $BEHIND commit(s) behind $UPSTREAM — deploying anyway (HS_ALLOW_BEHIND=1)"
        else
          git -C "$HERE" log --oneline "HEAD..$UPSTREAM" | head -8 | sed 's/^/      /'
          die "this checkout is $BEHIND commit(s) behind $UPSTREAM.

  Deploying would roll the runtimes back to before those commits.
  Run: git pull --ff-only     (or set HS_ALLOW_BEHIND=1 to deploy anyway)"
        fi
      fi
    fi
  else
    echo "  ! could not reach origin — skipping the behind-upstream check"
  fi
fi

IMAGE_SHA="$REGISTRY/$REPO:$GIT_SHA"

say "deploying"
echo "  commit    ${GIT_SHA:-unknown}  $GIT_DESC"
echo "  image     $IMAGE"
[[ -n "$GIT_SHA" ]] && echo "            $IMAGE_SHA"

# ---------------------------------------------------------------- image
if [[ "${1:-}" != "--skip-build" ]]; then
  say "ECR repository"
  aws --profile "$PROFILE" ecr describe-repositories --region "$REGION" \
      --repository-names "$REPO" >/dev/null 2>&1 \
    || aws --profile "$PROFILE" ecr create-repository --region "$REGION" \
         --repository-name "$REPO" --query 'repository.repositoryUri' --output text

  # What is on `latest` right now, and did it come from a commit this checkout
  # knows about? An unrelated commit means somebody else's build is live and
  # this push would replace it — the thing that went unnoticed on 11 Aug.
  if [[ -n "$GIT_SHA" ]]; then
    PREV="$(aws --profile "$PROFILE" ecr describe-images --region "$REGION" \
              --repository-name "$REPO" --image-ids imageTag=latest \
              --query 'imageDetails[0].imageTags' --output text 2>/dev/null \
            | tr '\t' '\n' | grep -E '^[0-9a-f]{12}(-dirty)?$' | head -1 || true)"
    if [[ -z "$PREV" ]]; then
      echo "  ! the image on 'latest' carries no commit tag — it predates this"
      echo "    check, so it cannot be identified. Replacing it."
    elif [[ "$PREV" == "$GIT_SHA" ]]; then
      echo "  'latest' already holds this commit — rebuilding it"
    elif git -C "$HERE" merge-base --is-ancestor "${PREV%-dirty}" HEAD 2>/dev/null; then
      echo "  'latest' holds ${PREV}, an ancestor of this commit — moving it forward"
    else
      echo "  ! 'latest' holds ${PREV}, which is NOT an ancestor of ${GIT_SHA}."
      if [[ "${HS_ALLOW_OVERWRITE:-}" == "1" ]]; then
        echo "  ! replacing it anyway (HS_ALLOW_OVERWRITE=1)"
      else
        die "the running image was built from a commit this checkout does not contain.

  Someone else deployed from a different branch or an uncommitted change.
  Pushing now would revert their work with no record of it anywhere.

  Talk to them first, or set HS_ALLOW_OVERWRITE=1 if you know it is stale."
      fi
    fi
  fi

  say "docker login"
  aws --profile "$PROFILE" ecr get-login-password --region "$REGION" \
    | docker login --username AWS --password-stdin "$REGISTRY"

  say "build linux/arm64 and push"
  # Both tags in one push: `latest` is what the runtimes point at, the SHA tag
  # is what makes `describe-images` answer "which commit is live".
  docker buildx build --platform linux/arm64 --provenance=false \
    -t "$IMAGE" ${GIT_SHA:+-t "$IMAGE_SHA"} --push "$HERE"
fi

# ---------------------------------------------------------------- role
say "execution role"
if aws --profile "$PROFILE" iam get-role --role-name "$ROLE_NAME" >/dev/null 2>&1; then
  echo "  exists: $ROLE_NAME"
else
  cat > /tmp/hs-trust.json <<EOF
{"Version":"2012-10-17","Statement":[{"Effect":"Allow",
 "Principal":{"Service":"bedrock-agentcore.amazonaws.com"},
 "Action":"sts:AssumeRole",
 "Condition":{"StringEquals":{"aws:SourceAccount":"$ACCOUNT"},
              "ArnLike":{"aws:SourceArn":"arn:aws:bedrock-agentcore:$REGION:$ACCOUNT:*"}}}]}
EOF
  # invoke_agent_runtime is the one that is easy to forget: without it the
  # supervisor deploys cleanly and then cannot delegate, which surfaces as the
  # model apologising rather than as a permissions error.
  cat > /tmp/hs-perms.json <<EOF
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":["ecr:BatchGetImage","ecr:GetDownloadUrlForLayer","ecr:BatchCheckLayerAvailability"],
  "Resource":"arn:aws:ecr:$REGION:$ACCOUNT:repository/$REPO"},
 {"Effect":"Allow","Action":"ecr:GetAuthorizationToken","Resource":"*"},
 {"Effect":"Allow","Action":["logs:CreateLogGroup","logs:CreateLogStream","logs:PutLogEvents","logs:DescribeLogStreams","logs:DescribeLogGroups"],
  "Resource":"arn:aws:logs:$REGION:$ACCOUNT:log-group:/aws/bedrock-agentcore/*"},
 {"Effect":"Allow","Action":["xray:PutTraceSegments","xray:PutTelemetryRecords","xray:GetSamplingRules","xray:GetSamplingTargets","cloudwatch:PutMetricData"],
  "Resource":"*"},
 {"Effect":"Allow","Action":["bedrock:InvokeModel","bedrock:InvokeModelWithResponseStream"],"Resource":"*"},
 {"Effect":"Allow","Action":["bedrock-agentcore:InvokeAgentRuntime"],"Resource":"*"},
 {"Effect":"Allow","Action":["bedrock-agentcore:GetWorkloadAccessToken","bedrock-agentcore:GetWorkloadAccessTokenForJWT","bedrock-agentcore:GetWorkloadAccessTokenForUserId","bedrock-agentcore:GetResourceOauth2Token"],
  "Resource":"*"}]}
EOF
  aws --profile "$PROFILE" iam create-role --role-name "$ROLE_NAME" \
    --assume-role-policy-document file:///tmp/hs-trust.json \
    --query 'Role.Arn' --output text
  aws --profile "$PROFILE" iam put-role-policy --role-name "$ROLE_NAME" \
    --policy-name permissions --policy-document file:///tmp/hs-perms.json
  echo "  waiting for IAM propagation"
  sleep 12
fi

# ---------------------------------------------------------------- runtimes
runtime_id() {
  aws --profile "$PROFILE" bedrock-agentcore-control list-agent-runtimes --region "$REGION" \
    --query "agentRuntimes[?agentRuntimeName=='$1'].agentRuntimeId" --output text 2>/dev/null
}
runtime_arn() {
  aws --profile "$PROFILE" bedrock-agentcore-control list-agent-runtimes --region "$REGION" \
    --query "agentRuntimes[?agentRuntimeName=='$1'].agentRuntimeArn" --output text 2>/dev/null
}

create_runtime() {  # name  role  [extra env json fragment]
  local name="$1" role="$2" extra="${3:-}"
  local existing; existing=$(runtime_id "$name")
  # RTG config is passed through from the deploying shell. Unset, the agents
  # run unauthorized — which is correct before the policy store exists and
  # wrong afterwards, so config_summary() logs which state it is in at boot.
  # Carry forward the RTG config already on the runtime unless the shell sets it.
  #
  # update-agent-runtime REPLACES the whole environment block. Without this, a
  # redeploy by anyone who does not happen to have RTG_AUTH_TOKEN exported
  # silently drops it, and the agents come back ungoverned — config_summary()
  # says so at boot and nothing else does. The token is a platform API key that
  # nobody keeps in their shell, so that was the normal case, not the edge case.
  local cur_url="" cur_tok="" cur_store=""
  if [[ -n "$existing" && "$existing" != "None" ]]; then
    local cur
    cur="$(aws --profile "$PROFILE" bedrock-agentcore-control get-agent-runtime \
             --region "$REGION" --agent-runtime-id "$existing" \
             --query 'environmentVariables' --output json 2>/dev/null \
           | python3 -c 'import json,sys
d = json.load(sys.stdin) or {}
for k in ("RTG_URL", "RTG_AUTH_TOKEN", "POLICYSTORE_ID"):
    print(d.get(k, ""))' 2>/dev/null)" || cur=$'\n\n'
    # "|| true": with none of the three set, read hits end of input and set -e
    # would end the deploy here without a message.
    { read -r cur_url; read -r cur_tok; read -r cur_store; } <<< "$cur" || true
  fi
  local eff_url="${RTG_URL:-$cur_url}"
  local eff_tok="${RTG_AUTH_TOKEN:-$cur_tok}"
  local eff_store="${POLICYSTORE_ID:-$cur_store}"
  # Per-user tokens (the default): each clinician's own token arrives in the
  # invocation payload, so the runtime carries NONE. Not carried forward either
  # — the preservation above exists for a token that lives on the runtime, and
  # in this mode one left there would be a credential nobody is using, sitting
  # where anyone with get-agent-runtime can read it.
  local tok_src="${REVA_TOKEN_SOURCE:-browser}"
  [[ "$tok_src" == "config" ]] || { tok_src="browser"; eff_tok=""; }

  local rtg=""
  [[ -n "$eff_url" ]]   && rtg="$rtg,\"RTG_URL\":\"$eff_url\""
  [[ -n "$eff_tok" ]]   && rtg="$rtg,\"RTG_AUTH_TOKEN\":\"$eff_tok\""
  [[ -n "$eff_store" ]] && rtg="$rtg,\"POLICYSTORE_ID\":\"$eff_store\""
  rtg="$rtg,\"REVA_TOKEN_SOURCE\":\"$tok_src\""
  if [[ "$tok_src" == "browser" && -n "$eff_url" && -n "$eff_store" ]]; then
    echo "  rtg: $eff_url  store=$eff_store  token=per-user (REVA_TOKEN_SOURCE=browser; none on the runtime)$(
      [[ -n "$cur_tok" ]] && echo '  — REMOVING the token the runtime had')"
  elif [[ "$tok_src" == "config" && -n "$eff_url" && -n "$eff_tok" && -n "$eff_store" ]]; then
    echo "  rtg: $eff_url  store=$eff_store  token=***${eff_tok: -4}$(
      [[ -z "${RTG_AUTH_TOKEN:-}" && -n "$cur_tok" ]] && echo '  (preserved from the runtime)')"
  else
    echo "  rtg: INCOMPLETE — this runtime will come back UNGOVERNED"
  fi
  # [guide] the SDK log otherwise lands inside site-packages, where nobody looks.
  rtg="$rtg,\"REVA_AI_LOG_STDOUT\":\"1\""
  # begin_trace() seeds the user's prompt into the SDK's RequestContext, which
  # is what the guardrails score. Newer SDKs refuse that call from outside
  # reva_ai.sdk.ai.* unless this is set — and the refusal is only a WARNING, so
  # the guardrails quietly get nothing to score. It has to live here: setting it
  # by hand on the runtime is undone by the next deploy.
  rtg="$rtg,\"REVA_AI_ALLOW_EXTERNAL_CONTEXT_WRITES\":\"1\""
  # Entity ownership suffix. MUST be passed through: entities.py reads it, and
  # if the deployed agents fall back to the default while the topology was
  # generated with a different one, every id mismatches and everything denies —
  # looking exactly like a policy problem. A fresh policy store needs no suffix,
  # so this is empty there and the ids match the reference convention.
  # Forward ONLY when explicitly set. This used to inject a hardcoded
  # ${ENTITY_SUFFIX-_lg}, which is a second default competing with the one
  # in entities.py -- and when they disagreed the runtime asked the PDP
  # about clinical_orders_agent_lg while the store held
  # clinical_orders_agent_new. A mismatched id matches no policy and is
  # reported as "authorization denied by policy", so it reads as a broken
  # policy rather than a naming mismatch. One default, in the code.
  [[ -n "${ENTITY_SUFFIX:-}" ]] && rtg="$rtg,\"ENTITY_SUFFIX\":\"$ENTITY_SUFFIX\""
  # The clinical MCP server runs as a loopback sidecar in the same image, so
  # there is nothing extra to deploy. Point HS_MCP_URL at a standalone host and
  # nothing else changes.
  #
  # [guide] For a loopback or private host the SDK STRIPS THE SCHEME before
  # sending endpoint_url to the PDP, so the MCP entity's pathUrl in the topology
  # must be "127.0.0.1:8081/mcp" — not "http://127.0.0.1:8081/mcp". Storing the
  # un-normalised form gives "endpoint resolution failed ... no Agent with
  # pathUrl=...", which reads as a policy problem.
  rtg="$rtg,\"HS_MCP_URL\":\"${HS_MCP_URL:-http://127.0.0.1:8081/mcp}\""
  rtg="$rtg,\"HS_MCP_PORT\":\"${HS_MCP_PORT:-8081}\""
  # Which commit this runtime is serving. ECR tags say what was pushed; this
  # says what is actually running, which is the question you have when a
  # decision log looks wrong:
  #   aws bedrock-agentcore-control get-agent-runtime --agent-runtime-id ... \
  #     --query 'environmentVariables.HS_GIT_SHA'
  [[ -n "$GIT_SHA" ]] && rtg="$rtg,\"HS_GIT_SHA\":\"$GIT_SHA\""
  # The policy store namespaces custom run-time attributes with its own name, so
  # `mrn` is declared as `HealthsphereClinicalApp_mrn` and Cedar matches keys by exact
  # name. Move to a store with a different name and every attribute policy stops
  # firing — silently, because a missing context key is not an error, it just
  # fails the `has` guard. Passed through so that is a deploy flag, not an edit.
  [[ -n "${HITL_ATTR_PREFIX:-}" ]] && rtg="$rtg,\"HITL_ATTR_PREFIX\":\"$HITL_ATTR_PREFIX\""
  # Which tools stop for a human. Empty disables HITL entirely, which is what
  # every runtime was running with — the app can implement the whole approval
  # flow and never see a `pending`, because the agent side never raises one.
  # update-agent-runtime replaces the whole environment block, so setting this
  # by hand on a runtime survives exactly until the next deploy. It belongs
  # here.
  #     HS_HITL_TOOLS=patient_discharge ./deploy.sh
  # Names are BARE — no _lg suffix. entities.py adds it. See HITL-CONTRACT.md.
  [[ -n "${HS_HITL_TOOLS:-}" ]] && rtg="$rtg,\"HS_HITL_TOOLS\":\"$HS_HITL_TOOLS\""
  # How this application talks to the PDP. Defaults to sdk.
  #
  #     HS_AUTHZ_MODE=sdk       proxy/enrich/validate, cedar_context, tokens
  #     HS_AUTHZ_MODE=evaluate  /ai/evaluation per hop, plain MCP, no tokens
  #     HS_AUTHZ_MODE=hybrid    SDK on the agent seam (entry, agent -> agent),
  #                             /ai/evaluation on the tool seam. No token
  #                             reaches the MCP server, so it stays inert.
  #
  # Both processes read this one value from the same shell in start.sh, so they
  # cannot disagree about the TOOL seam; setting it on only one side is the
  # `401 no token provided` failure in one direction and an ungoverned MCP
  # server in the other.
  #
  # Already validated near the top, before the build.
  [[ -n "${HS_AUTHZ_MODE:-}" ]] && rtg="$rtg,\"HS_AUTHZ_MODE\":\"$HS_AUTHZ_MODE\""
  # Bedrock. Empty by default: the runtime calls Bedrock with its execution
  # role and no keys exist anywhere. These are forwarded ONLY when set, for an
  # account where the role cannot be granted bedrock:InvokeModel, or where
  # Bedrock lives in a different account. common/llm.py scopes them to the
  # Bedrock client alone, so the rest of the container keeps using the role.
  #
  # Anything set here lands in the runtime's environment block and is readable
  # with GetAgentRuntime. Prefer the execution role.
  for _bk in HS_BEDROCK_ACCESS_KEY_ID HS_BEDROCK_SECRET_ACCESS_KEY \
             HS_BEDROCK_SESSION_TOKEN HS_BEDROCK_REGION HS_MODEL_ID \
             HS_LLM_PROVIDER AZURE_OPENAI_ENDPOINT AZURE_OPENAI_API_VERSION \
             AZURE_OPENAI_API_KEY \
             HS_GATEWAY_URL HS_RECORDS_TARGET HS_ADMISSIONS_TARGET \
             HS_TOOLS_TARGET HS_GATEWAY_TIMEOUT_SECONDS; do
    _bv="${!_bk:-}"
    [[ -n "$_bv" ]] && rtg="$rtg,\"$_bk\":\"$_bv\""
  done
  if [[ -n "${HS_BEDROCK_ACCESS_KEY_ID:-}" ]]; then
    echo "  bedrock: static credentials — ***${HS_BEDROCK_ACCESS_KEY_ID: -4} (execution role NOT used for the model)"
  fi
  # Approver must differ from requester. Read by the APP, not the agent — it is
  # passed here only so both sides of one deploy agree, since the contract is
  # the only thing keeping them aligned.
  [[ -n "${HS_HITL_MAKER_CHECKER:-}" ]] && rtg="$rtg,\"HS_HITL_MAKER_CHECKER\":\"$HS_HITL_MAKER_CHECKER\""
  # Which evaluation path this environment is on — v2 or the older v1. Passed
  # through because update-agent-runtime replaces the whole environment block,
  # so a value set on the runtime by hand is gone at the next deploy.
  [[ -n "${REVA_EVAL_PATH:-}" ]] && rtg="$rtg,\"REVA_EVAL_PATH\":\"$REVA_EVAL_PATH\""
  # Verification only — forces the direct-evaluation path so the hand-built
  # payload can be seen in a decision log. Must be off for a demo.
  [[ -n "${REVA_FORCE_DIRECT:-}" ]] && rtg="$rtg,\"REVA_FORCE_DIRECT\":\"$REVA_FORCE_DIRECT\""
  # TRACE dumps the full PDP request and response bodies to stdout, which is the
  # only way to see what the enrich payload actually carried and what the
  # decision actually read:
  #     REVA_AI_LOG_LEVEL=TRACE ./deploy.sh
  # It has to be passed through here rather than set on the runtime by hand —
  # update-agent-runtime replaces the whole environment, so a hand-set value is
  # gone at the next deploy. Very noisy; unset it again afterwards.
  [[ -n "${REVA_AI_LOG_LEVEL:-}" ]] && rtg="$rtg,\"REVA_AI_LOG_LEVEL\":\"$REVA_AI_LOG_LEVEL\""
  # Only for agents that call Reva or each other directly. Through the gateway the
  # hop carries the signed-in person's token, and none of this is used.
  # The agent's own machine identity, used as `authorization` on /token/enrich.
  # Each agent authenticates as itself for agent -> agent hops; the end user's
  # token is the wrong principal there and the PDP rejects it.
  # Per-role, deliberately: a single shared override would make every agent
  # authenticate as the same principal and the hops would be indistinguishable.
  local m2m_id; m2m_id=$(client_id_for "$role")
  if [[ -n "${COGNITO_TOKEN_URL:-}" && -n "$m2m_id" ]]; then
    local secret; secret=$(aws --profile "$PROFILE" cognito-idp describe-user-pool-client \
      --user-pool-id "$USER_POOL_ID" --client-id "$m2m_id" --region "$REGION" \
      --query 'UserPoolClient.ClientSecret' --output text 2>/dev/null)
    if [[ -n "$secret" && "$secret" != "None" ]]; then
      rtg="$rtg,\"COGNITO_TOKEN_URL\":\"$COGNITO_TOKEN_URL\""
      rtg="$rtg,\"COGNITO_CLIENT_ID\":\"$m2m_id\",\"COGNITO_CLIENT_SECRET\":\"$secret\""
      rtg="$rtg,\"COGNITO_SCOPE\":\"${COGNITO_SCOPE:-healthsphere-agents/invoke}\""
    else
      echo "  warn: no client secret for $role ($m2m_id) — SDK enrich will fall back"
    fi
  fi

  local env="\"HS_AGENT_ROLE\":\"$role\"${extra:+,$extra}$rtg"

  if [[ -n "$existing" && "$existing" != "None" ]]; then
    echo "  updating $name"
    aws --profile "$PROFILE" bedrock-agentcore-control update-agent-runtime --region "$REGION" \
      --agent-runtime-id "$existing" \
      --agent-runtime-artifact "{\"containerConfiguration\":{\"containerUri\":\"$IMAGE\"}}" \
      --network-configuration '{"networkMode":"PUBLIC"}' \
      --role-arn "$ROLE_ARN" \
      --environment-variables "{$env}" \
      --request-header-configuration "$HEADER_ALLOWLIST" \
      --query 'status' --output text
  else
    echo "  creating $name"
    aws --profile "$PROFILE" bedrock-agentcore-control create-agent-runtime --region "$REGION" \
      --agent-runtime-name "$name" \
      --agent-runtime-artifact "{\"containerConfiguration\":{\"containerUri\":\"$IMAGE\"}}" \
      --network-configuration '{"networkMode":"PUBLIC"}' \
      --role-arn "$ROLE_ARN" \
      --environment-variables "{$env}" \
      --request-header-configuration "$HEADER_ALLOWLIST" \
      --query 'status' --output text
  fi
}

wait_ready() {
  local name="$1" id
  for _ in $(seq 1 40); do
    id=$(runtime_id "$name")
    [[ -z "$id" || "$id" == "None" ]] && { sleep 5; continue; }
    local s
    s=$(aws --profile "$PROFILE" bedrock-agentcore-control get-agent-runtime --region "$REGION" \
        --agent-runtime-id "$id" --query 'status' --output text 2>/dev/null)
    [[ "$s" == "READY" ]] && { echo "  $name READY"; return 0; }
    [[ "$s" == "CREATE_FAILED" || "$s" == "UPDATE_FAILED" ]] && { echo "  $name $s"; return 1; }
    sleep 5
  done
  echo "  $name timed out"; return 1
}

say "sub-agents first — the supervisor needs their ARNs"
create_runtime records_agent    records
create_runtime admissions_agent admissions
wait_ready records_agent
wait_ready admissions_agent

RECORDS_ARN=$(runtime_arn records_agent)
ADMISSIONS_ARN=$(runtime_arn admissions_agent)
echo "  records:    $RECORDS_ARN"
echo "  admissions: $ADMISSIONS_ARN"

say "supervisor, wired to both"
create_runtime clinical_orders_agent supervisor \
  "\"HS_RECORDS_ARN\":\"$RECORDS_ARN\",\"HS_ADMISSIONS_ARN\":\"$ADMISSIONS_ARN\""
wait_ready clinical_orders_agent

say "done"
aws --profile "$PROFILE" bedrock-agentcore-control list-agent-runtimes --region "$REGION" \
  --query "agentRuntimes[?contains(agentRuntimeName,'_agent')].{name:agentRuntimeName,status:status}" \
  --output table

cat <<EOF

  The HealthSphere app should point at the SUPERVISOR:

    $(runtime_arn clinical_orders_agent)

  The sub-agents are reached through it, not directly.
EOF
