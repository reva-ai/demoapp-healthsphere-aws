#!/usr/bin/env bash
# Connect the HealthSphere app to a Reva quickstart stack
# (cloudformation/reva-agentcore-quickstart.json).
#
#   1. reads the stack outputs
#   2. writes the app's .config           (gateway route + sign-in, Cognito or Entra)
#   3. writes the agents' env profile     (HS_ENV=quickstart ./deploy.sh)
#   4. with --deploy-interceptor: downloads the interceptor from the public Reva repository
#      (github.com/reva-ai/reva-agentcore-gateway-authorization), zips handler.py and
#      interceptor/ and uploads them to the stack's interceptor function
#      with --deploy-tools: uploads the app's tools_lambda.py to the stack's tools
#      function (the stack creates it empty, so the code lives only in the app)
#   5. with --register: adds the three agent runtimes as gateway targets, and
#      with --lock-runtimes also restricts each runtime to the gateway's role
#
# It never deploys the agents (that needs Docker and takes minutes) and never
# touches AWS unless you pass --deploy-interceptor, --deploy-tools or --register. --dry-run prints every AWS change
# instead of making it. Needs: bash, awk, and the AWS CLI (v2) signed in to the
# account that holds the stack.
#
# It finds the app by itself when the repository is laid out as downloaded
# (healthsphere/healthsphere/run.sh next to quickstart/) or when it sits next to
# the app's run.sh. Otherwise pass --app-dir (and --agents-dir).
set -euo pipefail

STACK=""; REGION="${AWS_REGION:-}"; PROFILE=""
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR=""; AGENTS_DIR=""
PUBLIC_URL="http://localhost:8500"
DRY=0; REGISTER=0; LOCK=0; DEPLOY_TOOLS=0; TOOLS_FILE=""; DEPLOY_INTERCEPTOR=0; INTERCEPTOR_REF="main"
HITL_PREFIX=""; MODEL_ID=""; AUTHZ_MODE="hybrid"; APPROVALS=""

usage() {
  cat <<'EOF'
Usage: connect-stack.sh --stack NAME [options]

  --stack NAME          CloudFormation stack to read (required)
  --region R            default: $AWS_REGION, else the AWS CLI's configured region
  --profile P           AWS CLI profile to use
  --public-url URL      where the app is reached (default http://localhost:8500); it
                        must be one of the stack's HumanAppCallbackUrlsCsv hosts
  --app-dir DIR         the app (the folder with run.sh)          default: found next to this script
  --agents-dir DIR      the agents (the folder with deploy.sh)    default: healthsphere-agents beside the app
  --deploy-interceptor  download the interceptor from GitHub (reva-ai/reva-agentcore-gateway-authorization),
                        zip it and upload it to the stack's interceptor function
  --interceptor-ref R   branch, tag or commit to download         default: main, the latest version (recommended)
  --deploy-tools        upload the app's tools_lambda.py to the stack's tools function
  --tools-file FILE     the tools code to upload                  default: tools/tools_lambda.py beside the app
  --hitl-prefix P       prefix for custom attribute names, only if your store declares them prefixed.
                        Default: none, the bare names mrn, hitl_status, hitl_approver, hitl_approval_id
  --approvals WHO       who decides that signing an order needs approval. Use one, never both:
                          app    the agent always asks, whatever your policies say
                          reva   only a Reva policy with an "ask" does (see POLICIES.md)
                        Default: app the first time, then whatever the agents' env file already says.
                        Redeploy the agents after changing it
  --model-id ID         Bedrock inference profile id, if the default is not valid in this account
  --authz-mode M        sdk | evaluate | hybrid   (default hybrid)
  --register            add clinical-orders / records / admissions as gateway targets
                        (the agent runtimes must already be deployed)
  --lock-runtimes       with --register: allow invoking each runtime only from the gateway's role
  --dry-run             print AWS changes and file edits instead of making them
EOF
}

die() { printf 'error: %s\n' "$*" >&2; exit 1; }
say() { printf '\n== %s\n' "$*"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --stack) STACK="${2:?}"; shift 2 ;;
    --region) REGION="${2:?}"; shift 2 ;;
    --profile) PROFILE="${2:?}"; shift 2 ;;
    --public-url) PUBLIC_URL="${2:?}"; shift 2 ;;
    --app-dir) APP_DIR="${2:?}"; shift 2 ;;
    --agents-dir) AGENTS_DIR="${2:?}"; shift 2 ;;
    --hitl-prefix) HITL_PREFIX="${2:?}"; shift 2 ;;
    --model-id) MODEL_ID="${2:?}"; shift 2 ;;
    --approvals) APPROVALS="${2:?}"; shift 2 ;;
    --authz-mode) AUTHZ_MODE="${2:?}"; shift 2 ;;
    --deploy-interceptor) DEPLOY_INTERCEPTOR=1; shift ;;
    --interceptor-ref) INTERCEPTOR_REF="${2:?}"; shift 2 ;;
    --deploy-tools) DEPLOY_TOOLS=1; shift ;;
    --tools-file) TOOLS_FILE="${2:?}"; shift 2 ;;
    --register) REGISTER=1; shift ;;
    --lock-runtimes) LOCK=1; shift ;;
    --dry-run) DRY=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; die "unknown option: $1" ;;
  esac
done
[ -n "$STACK" ] || { usage >&2; die "--stack is required"; }
[ "$LOCK" = 0 ] || [ "$REGISTER" = 1 ] || die "--lock-runtimes needs --register"
case "$AUTHZ_MODE" in sdk|evaluate|hybrid) ;; *) die "--authz-mode must be sdk, evaluate or hybrid" ;; esac
case "$APPROVALS" in ""|app|reva) ;; *) die "--approvals must be app or reva" ;; esac
if [ -z "$APP_DIR" ]; then
  for d in "$HERE" "$HERE/../../healthsphere/healthsphere" "$HERE/../../healthsphere"; do
    if [ -f "$d/run.sh" ]; then APP_DIR="$(cd "$d" && pwd)"; break; fi
  done
  [ -n "$APP_DIR" ] || die "cannot find the HealthSphere app (a folder with run.sh) near this script. Pass --app-dir."
fi
if [ -z "$AGENTS_DIR" ]; then
  AGENTS_DIR="$APP_DIR/../healthsphere-agents"
  [ -d "$AGENTS_DIR" ] || AGENTS_DIR="$APP_DIR/healthsphere-agents"
fi

if [ -z "$TOOLS_FILE" ]; then
  for f in "$APP_DIR/../tools/tools_lambda.py" "$APP_DIR/tools/tools_lambda.py"; do
    if [ -f "$f" ]; then TOOLS_FILE="$f"; break; fi
  done
fi

AWS_ARGS=()
[ -z "$PROFILE" ] || AWS_ARGS+=(--profile "$PROFILE")
[ -z "$REGION" ] || AWS_ARGS+=(--region "$REGION")
aws_() { aws ${AWS_ARGS[@]+"${AWS_ARGS[@]}"} "$@"; }

# AWS changes go through here so --dry-run can show them instead.
change() {
  if [ "$DRY" = 1 ]; then printf '  [dry-run] aws'; printf ' %q' "$@"; printf '\n'; else aws_ "$@" >/dev/null; fi
}

# Packaging helpers that work on macOS, Linux, and Windows (Git Bash or WSL). Windows has no `zip` or
# `unzip` in Git Bash and its `python3` is often only a Store stub, so try each tool in turn.
PYBIN=""
for _p in python3 python; do
  if command -v "$_p" >/dev/null 2>&1 && "$_p" -c 'import sys' >/dev/null 2>&1; then PYBIN="$_p"; break; fi
done
is_bsdtar() { tar --version 2>/dev/null | grep -qi bsdtar; }   # macOS and Windows tar; it reads and writes zip files
# make_zip OUT PATH...   run inside the folder that holds PATH...; names inside the zip use /
make_zip() {
  local out="$1"; shift
  if command -v zip >/dev/null 2>&1; then zip -qr "$out" "$@" -x '*/__pycache__/*'
  elif [ -n "$PYBIN" ]; then "$PYBIN" -m zipfile -c "$out" "$@"
  elif is_bsdtar; then tar -a -c -f "$out" "$@"
  else return 1; fi
}
# unpack_zip ZIP DEST
unpack_zip() {
  local f="$1" d="$2"
  if command -v unzip >/dev/null 2>&1; then unzip -q "$f" -d "$d"
  elif [ -n "$PYBIN" ]; then "$PYBIN" -m zipfile -e "$f" "$d"
  elif is_bsdtar; then tar -xf "$f" -C "$d"
  else return 1; fi
}

# ── 1. stack outputs ────────────────────────────────────────────────────────
say "reading stack $STACK"
status="$(aws_ cloudformation describe-stacks --stack-name "$STACK" --query 'Stacks[0].StackStatus' --output text)" \
  || die "cannot read stack $STACK (right account, region and profile?)"
case "$status" in
  CREATE_COMPLETE|UPDATE_COMPLETE|UPDATE_ROLLBACK_COMPLETE) ;;
  *) die "stack is $status; wait for CREATE_COMPLETE (or fix the failure) and run this again" ;;
esac
while IFS=$'\t' read -r k v; do
  [ -n "$k" ] && printf -v "O_$k" '%s' "$v"
done < <(aws_ cloudformation describe-stacks --stack-name "$STACK" \
           --query 'Stacks[0].Outputs[].[OutputKey,OutputValue]' --output text)
out() { local n="O_$1"; printf '%s' "${!n:-}"; }
for k in AgentCoreGatewayId AgentCoreGatewayUrl CognitoIssuer CognitoUserPoolId CognitoHumanAppClientId \
         CognitoDomainUrl CognitoMachineScope CognitoSupervisorClientId CognitoRecordsClientId CognitoAdmissionsClientId \
         Region GatewayServiceRoleArn; do
  [ -n "$(out $k)" ] || die "the stack has no $k output. Was it created with CreateCognito and CreateAgentCoreGateway both true?"
done
[ -n "$REGION" ] || REGION="$(out Region)"
GATEWAY_ORIGIN="$(out AgentCoreGatewayUrl)"; GATEWAY_ORIGIN="${GATEWAY_ORIGIN%/}"; GATEWAY_ORIGIN="${GATEWAY_ORIGIN%/mcp}"
PUBLIC_URL="${PUBLIC_URL%/}"
echo "  gateway   $GATEWAY_ORIGIN"
# A stack made before this setting existed has no such output, and it signs in with Cognito.
IDP="$(out IdentityProviderInUse)"; IDP="${IDP:-cognito}"
if [ "$IDP" = entra ]; then
  echo "  sign-in   Microsoft Entra ID   tenant $(out EntraTenantId)   app $(out EntraWebAppId)"
else
  echo "  sign-in   Cognito   pool $(out CognitoUserPoolId)   client $(out CognitoHumanAppClientId)"
fi

# ── 2/3. config files ───────────────────────────────────────────────────────
# Replace KEY=... in FILE, or append it. Keeps every other line (AWS keys, Slack, comments).
set_kv() {
  local f="$1" k="$2" v="$3" tmp; tmp="$(mktemp)"
  K="$k" V="$v" awk 'BEGIN{k=ENVIRON["K"]; v=ENVIRON["V"]}
    index($0, k "=")==1 { print k "=" v; seen=1; next } { print }
    END { if (!seen) print k "=" v }' "$f" > "$tmp" && cat "$tmp" > "$f" && rm -f "$tmp"
}

# edit FILE KEY VALUE ...  (works on a scratch copy in --dry-run and prints the result)
edit_file() {
  local target="$1"; shift
  local work="$target" base=""
  if [ "$DRY" = 1 ]; then work="$(mktemp)"; fi
  if [ -f "$target" ]; then base="$target"
  elif [ -f "$target.example" ]; then base="$target.example"; fi
  if [ "$DRY" = 1 ]; then [ -z "$base" ] || cp "$base" "$work"
  else
    if [ -f "$target" ]; then cp "$target" "$target.bak.$(date +%s)"
    elif [ -n "$base" ]; then cp "$base" "$target"
    else : > "$target"; fi
    chmod 600 "$target"
  fi
  while [ $# -gt 0 ]; do set_kv "$work" "$1" "$2"; shift 2; done
  if [ "$DRY" = 1 ]; then
    echo "  [dry-run] would write $target"; { sed 's/^/    /' "$work" | grep -E '^    [A-Z_]+=' | head -40; } || true; rm -f "$work"
  else echo "  wrote $target"; fi
}

say "app config"
[ -d "$APP_DIR" ] || die "app dir not found: $APP_DIR"
PORT="$(printf '%s' "$PUBLIC_URL" | sed -n 's|^https\{0,1\}://[^/:]*:\([0-9][0-9]*\).*|\1|p')"
edit_file "$APP_DIR/.config" \
  AWS_REGION "$REGION" \
  GATEWAY_LIVE true \
  GATEWAY_URL "$GATEWAY_ORIGIN" \
  SUPERVISOR_TARGET clinical-orders \
  HS_SUPERVISOR_ARN "" \
  COGNITO_ISSUER "$(out CognitoIssuer)" \
  COGNITO_USER_POOL_ID "$(out CognitoUserPoolId)" \
  COGNITO_CLIENT_ID "$(out CognitoHumanAppClientId)" \
  COGNITO_DOMAIN "$(out CognitoDomainUrl)" \
  COGNITO_REDIRECT_URI "$PUBLIC_URL/healthsphere/auth/callback" \
  COGNITO_SCOPES '"openid email phone"' \
  HS_IDP "$IDP" \
  ENTRA_TENANT_ID "$(out EntraTenantId)" \
  ENTRA_CLIENT_ID "$(out EntraWebAppId)" \
  ENTRA_API_APP_ID "$(out EntraApiAppId)" \
  ENTRA_LOGIN_DOMAIN "$(out EntraLoginDomain)" \
  HS_POST_LOGOUT "$PUBLIC_URL/healthsphere/signin" \
  PUBLIC_BASE_URL "$PUBLIC_URL" \
  APP_PUBLIC_URL "$PUBLIC_URL" \
  ${PORT:+HEALTHSPHERE_APP_PORT "$PORT"}

say "agents env profile"
if [ -d "$AGENTS_DIR" ]; then
  # deploy.sh reads env/$HS_ENV.env.
  # Without --approvals, keep the choice made earlier.
  if [ -z "$APPROVALS" ] && ! grep -q '^HS_HITL_TOOLS=' "$AGENTS_DIR/env/quickstart.env" 2>/dev/null; then APPROVALS=app; fi
  HITL=()
  case "$APPROVALS" in app) HITL=(HS_HITL_TOOLS sign_order) ;; reva) HITL=(HS_HITL_TOOLS "") ;; esac
  edit_file "$AGENTS_DIR/env/quickstart.env" \
    AWS_REGION "$REGION" \
    USER_POOL_ID "$(out CognitoUserPoolId)" \
    COGNITO_TOKEN_URL "$(out CognitoDomainUrl)" \
    COGNITO_SCOPE "$(out CognitoMachineScope)" \
    HS_ROLE_NAME "AgentCore-healthsphere-agent-exec-$REGION" \
    HS_SUPERVISOR_CLIENT_ID "$(out CognitoSupervisorClientId)" \
    HS_RECORDS_CLIENT_ID "$(out CognitoRecordsClientId)" \
    HS_ADMISSIONS_CLIENT_ID "$(out CognitoAdmissionsClientId)" \
    HS_GATEWAY_URL "$GATEWAY_ORIGIN" \
    HS_AUTHZ_MODE "$AUTHZ_MODE" \
    REVA_TOKEN_SOURCE browser \
    ENTITY_SUFFIX _new \
    ${HITL[@]+"${HITL[@]}"} \
    HITL_ATTR_PREFIX "${HITL_PREFIX:-NONE}" \
    ${MODEL_ID:+HS_MODEL_ID "$MODEL_ID"}
else
  echo "  agents dir not found ($AGENTS_DIR): skipped. Pass --agents-dir."
fi

# ── 4. tools function code ──────────────────────────────────────────────────
# The stack creates the function with a placeholder so the tools code has one home, the app.
if [ "$DEPLOY_INTERCEPTOR" = 1 ]; then
  say "interceptor function"
  ICPT_FN="$(out InterceptorFunctionName)"
  [ -n "$ICPT_FN" ] || die "the stack has no InterceptorFunctionName output"
  # REVA_INTERCEPTOR_URL overrides the download address (used by the tests).
  url="${REVA_INTERCEPTOR_URL:-https://codeload.github.com/reva-ai/reva-agentcore-gateway-authorization/zip/$INTERCEPTOR_REF}"
  work="$(mktemp -d)"
  echo "  downloading $url"
  curl -fsSL "$url" -o "$work/src.zip" || { rm -rf "$work"; die "cannot download the interceptor from $url"; }
  mkdir "$work/src"
  unpack_zip "$work/src.zip" "$work/src" || { rm -rf "$work"; die "need unzip, python (3) or a tar that reads zip files to unpack the interceptor"; }
  # a GitHub archive has one top-level folder; the function needs handler.py at the root of its zip
  root="$(find "$work/src" -name handler.py -not -path '*/tests/*' | head -1 | xargs -I{} dirname {})"
  { [ -n "$root" ] && [ -d "$root/interceptor" ]; } || { rm -rf "$work"; die "the download has no handler.py and interceptor/ folder"; }
  (cd "$root" && make_zip "$work/interceptor.zip" handler.py interceptor) \
    || { rm -rf "$work"; die "need zip, python (3) or a tar that writes zip files to package the interceptor"; }
  echo "  handler.py + interceptor/ -> $ICPT_FN"
  change lambda update-function-code --function-name "$ICPT_FN" --zip-file "fileb://$work/interceptor.zip"
  change lambda wait function-updated --function-name "$ICPT_FN"
  rm -rf "$work"
fi

if [ "$DEPLOY_TOOLS" = 1 ]; then
  say "tools function"
  TOOLS_FN="$(out ToolsFunctionName)"
  [ -n "$TOOLS_FN" ] || die "the stack has no tools function (it was created with CreateToolsTarget=false)"
  [ -n "$TOOLS_FILE" ] && [ -f "$TOOLS_FILE" ] || die "cannot find the tools code (tools/tools_lambda.py in the app). Pass --tools-file."
  pkg="$(mktemp -d)"
  cp "$TOOLS_FILE" "$pkg/index.py"; chmod 644 "$pkg/index.py"   # the function's handler is index.lambda_handler
  (cd "$pkg" && make_zip tools.zip index.py) || { rm -rf "$pkg"; die "need zip, python (3) or a tar that writes zip files to package the tools code"; }
  echo "  $TOOLS_FILE -> $TOOLS_FN"
  change lambda update-function-code --function-name "$TOOLS_FN" --zip-file "fileb://$pkg/tools.zip"
  change lambda wait function-updated --function-name "$TOOLS_FN"
  rm -rf "$pkg"
fi

# ── 5. gateway targets ──────────────────────────────────────────────────────
if [ "$REGISTER" = 1 ]; then
  say "gateway targets"
  GW="$(out AgentCoreGatewayId)"; ROLE_ARN="$(out GatewayServiceRoleArn)"
  runtimes="$(aws_ bedrock-agentcore-control list-agent-runtimes --query 'agentRuntimes[].[agentRuntimeName,agentRuntimeArn]' --output text)"
  have="$(aws_ bedrock-agentcore-control list-gateway-targets --gateway-identifier "$GW" --query 'items[].name' --output text || true)"
  # Headers the interceptor and the agents read; AgentCore drops any header not listed here.
  HEADERS='["X-Reva-Runtime-Token","X-HS-Caller","X-Reva-Thread-Id","X-Reva-Session-Id","X-Reva-Token","X-REVA-TOKEN","Txn-Token","X-Transaction-Token","X-Reva-Approval-Token"]'
  missing=0
  for pair in clinical-orders:clinical_orders_agent records:records_agent admissions:admissions_agent; do
    target="${pair%%:*}"; rt="${pair##*:}"
    arn="$(printf '%s\n' "$runtimes" | awk -F'\t' -v n="$rt" '$1==n {print $2}')"
    if [ -z "$arn" ]; then echo "  MISSING runtime $rt: deploy the agents first (healthsphere-agents/deploy.sh)"; missing=1; continue; fi
    case " $have " in
      *" $target "*) echo "  $target already registered" ;;
      *)
        echo "  registering $target -> $rt"
        change bedrock-agentcore-control create-gateway-target --gateway-identifier "$GW" --name "$target" \
          --target-configuration "{\"http\":{\"agentcoreRuntime\":{\"arn\":\"$arn\",\"qualifier\":\"DEFAULT\"}}}" \
          --credential-provider-configurations '[{"credentialProviderType":"GATEWAY_IAM_ROLE"}]' \
          --metadata-configuration "{\"allowedRequestHeaders\":$HEADERS}" ;;
    esac
    if [ "$LOCK" = 1 ]; then
      echo "  locking $rt to $ROLE_ARN"
      policy="{\"Version\":\"2012-10-17\",\"Statement\":[
{\"Sid\":\"AllowOnlyGatewayRole\",\"Effect\":\"Allow\",\"Principal\":{\"AWS\":\"$ROLE_ARN\"},\"Action\":\"bedrock-agentcore:InvokeAgentRuntime\",\"Resource\":\"$arn*\"},
{\"Sid\":\"DenyOtherPrincipals\",\"Effect\":\"Deny\",\"Principal\":\"*\",\"Action\":\"bedrock-agentcore:InvokeAgentRuntime\",\"Resource\":\"$arn*\",
 \"Condition\":{\"ArnNotEquals\":{\"aws:PrincipalArn\":\"$ROLE_ARN\"}}}]}"
      change bedrock-agentcore-control put-resource-policy --resource-arn "$arn" --policy "$policy"
    fi
  done
  [ "$missing" = 0 ] || die "some runtimes are not deployed yet; deploy them, then run this again with --register"
fi

say "next"
cat <<EOF
  1. Interceptor and tools code:    $0 --stack $STACK --deploy-interceptor --deploy-tools   (skip if you just did)
  2. Agents (once; needs Docker):   (cd $AGENTS_DIR && AWS_PROFILE_NAME=${AWS_PROFILE_NAME:-<profile>} HS_ENV=quickstart ./deploy.sh)
  3. Register them on the gateway:  $0 --stack $STACK --register
  4. Run the app:                   (cd $APP_DIR && ./run.sh check; ./run.sh start)
EOF
if [ "$IDP" = entra ]; then
  echo "  5. Sign in at $PUBLIC_URL/healthsphere/signin with a Microsoft account that has a role on the web app (quickstart/ENTRA.md, step 3)"
else
  cat <<EOF
  5. Sign in at $PUBLIC_URL/healthsphere/signin as a user from the stack's secrets:
     aws secretsmanager get-secret-value --secret-id $(out CognitoTestUserSecretsPrefix)emma.davis@healthsphere.com --query SecretString --output text
EOF
fi
