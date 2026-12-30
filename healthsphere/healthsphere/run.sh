#!/usr/bin/env bash
# run.sh — boot the HealthSphere clinical app on a VM box (no Docker).
#
#   ./run.sh              start (installs deps if needed, then runs)
#   ./run.sh stop         kill everything this script started
#   ./run.sh restart      stop then start
#   ./run.sh status       what is listening on the service port
#   ./run.sh logs         tail the log (Ctrl+C to exit)
#   ./run.sh install      install deps only, no boot
#   ./run.sh check        preflight the config without starting anything
#
# Reads `.config` (gitignored). The agents do NOT run here: the three LangGraph
# agents run as AgentCore runtimes in AWS and the model is called by THEM, not by this app. So the only
# process here is the Node app; everything it talks to is remote:
#
#     this box ──▶ AgentCore supervisor ──▶ records / admissions
#              ──▶ Reva PDP        ──▶ Cognito        ──▶ Slack
#
# That means a working demo needs credentials that reach AWS, and it will fail
# at the first clinical question rather than at boot if they are missing —
# which is why `check` exists and why `start` runs it.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="${SCRIPT_DIR}/reva-backend"
RUNTIME_DIR="${SCRIPT_DIR}/.runtime"
LOGS_DIR="${RUNTIME_DIR}/logs"
PIDS_DIR="${RUNTIME_DIR}/pids"
CONFIG_FILE="${SCRIPT_DIR}/.config"

mkdir -p "${LOGS_DIR}" "${PIDS_DIR}"

log()  { printf '  %s\n' "$*"; }
ok()   { printf '\033[0;32m✓\033[0m %s\n' "$*"; }
warn() { printf '\033[0;33m!\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[0;31m✗\033[0m %s\n' "$*" >&2; exit 1; }

# ─── Load .config ───────────────────────────────────────────────────────────
if [[ -f "$HOME/configs/healthsphere/.config" ]]; then
  cp "$HOME/configs/healthsphere/.config" "${CONFIG_FILE}"
fi

if [[ ! -f "${CONFIG_FILE}" && -f "${SCRIPT_DIR}/.config.example" ]]; then
  case "${1:-start}" in
    stop|status) ;;
    *)
      warn ".config not found — creating it from .config.example."
      warn "Fill in the credentials before the demo will answer."
      cp "${SCRIPT_DIR}/.config.example" "${CONFIG_FILE}"
      chmod 600 "${CONFIG_FILE}" 2>/dev/null || true
      ;;
  esac
fi
if [[ -f "${CONFIG_FILE}" ]]; then
  # NOTE: sourced as shell, so a value containing spaces must be quoted in
  # .config. An unquoted `FOO=a b` is a command, not an assignment, and bash
  # reports it as "command not found: b" — which does not obviously point at
  # the config file. HITL_ATTR_PREFIX has bitten us exactly this way.
  set -a; . "${CONFIG_FILE}"; set +a
fi

# ─── Defaults ───────────────────────────────────────────────────────────────
: "${HEALTHSPHERE_APP_PORT:=8500}"
: "${PUBLIC_BASE_URL:=http://localhost:${HEALTHSPHERE_APP_PORT}}"
: "${HS_ROOT_REDIRECT:=true}"

# The app reads PORT; APP_PUBLIC_URL is what it advertises to Cognito and Slack.
export PORT="${HEALTHSPHERE_APP_PORT}"
export APP_PUBLIC_URL="${APP_PUBLIC_URL:-${PUBLIC_BASE_URL}}"
export HS_ROOT_REDIRECT

# ─── HS_SESSION_SECRET: generate once, persist ──────────────────────────────
# The app falls back to the literal "dev-only-change-me" when this is unset, so
# session cookies would be forgeable by anyone who has read the source.
ensure_session_secret() {
  [[ -n "${HS_SESSION_SECRET:-}" ]] && return 0
  local secret
  secret="$(openssl rand -hex 32 2>/dev/null || python3 -c 'import secrets;print(secrets.token_hex(32))')"
  if grep -q '^HS_SESSION_SECRET=' "${CONFIG_FILE}" 2>/dev/null; then
    # macOS and GNU sed disagree on -i; write through a temp file instead.
    sed "s|^HS_SESSION_SECRET=.*|HS_SESSION_SECRET=${secret}|" "${CONFIG_FILE}" > "${CONFIG_FILE}.tmp"
    mv "${CONFIG_FILE}.tmp" "${CONFIG_FILE}"
  else
    printf '\nHS_SESSION_SECRET=%s\n' "${secret}" >> "${CONFIG_FILE}"
  fi
  chmod 600 "${CONFIG_FILE}" 2>/dev/null || true
  export HS_SESSION_SECRET="${secret}"
  log "generated HS_SESSION_SECRET and saved it to .config"
}

# ─── Service table ──────────────────────────────────────────────────────────
# name | dir | target | port | kind
# One row today. Kept in this shape so a second service (a locally-run agent,
# say) is a row rather than a rewrite.
services() {
  cat <<EOF
app|reva-backend|src/server.js|${HEALTHSPHERE_APP_PORT}|node
EOF
}

field() { echo "$1" | cut -d'|' -f"$2"; }

# ─── check ──────────────────────────────────────────────────────────────────
# The app boots happily with nothing configured and then fails at the first
# question. These checks turn that into a message at start time.
cmd_check() {
  local fail=0
  _need() {  # _need VAR "why it matters"
    if [[ -z "${!1:-}" ]]; then warn "missing ${1} — ${2}"; fail=1
    else log "ok  ${1}"; fi
  }
  echo
  log "── credentials the app needs to reach AWS ──"
  if [[ "${GATEWAY_LIVE:-false}" == "true" ]]; then
    log "ok  AWS keys not needed: the signed-in person's token authenticates the gateway call"
  else
    _need AWS_ACCESS_KEY_ID     "the app invokes the AgentCore supervisor; without this every question fails"
    _need AWS_SECRET_ACCESS_KEY "as above"
  fi
  _need AWS_REGION            "defaults to us-west-2 in code, but be explicit"
  if [[ "${GATEWAY_LIVE:-false}" == "true" ]]; then
    _need GATEWAY_URL         "the AgentCore gateway the app calls (GATEWAY_LIVE=true)"
    _need SUPERVISOR_TARGET   "the gateway target name of the supervisor (clinical-orders)"
    [[ -n "${HS_SUPERVISOR_ARN:-}" ]] && { warn "HS_SUPERVISOR_ARN is set — it overrides the gateway and the runtime lock refuses direct invokes; leave it empty"; fail=1; }
    if [[ "${SUPERVISOR_TARGET:-}" == "clinical-orders-agent" ]]; then
      warn "SUPERVISOR_TARGET=clinical-orders-agent is not a target on the gateway — use clinical-orders"; fail=1
    fi
  else
    _need HS_SUPERVISOR_ARN   "which deployed supervisor to call (or set GATEWAY_LIVE=true)"
  fi

  log "── sign-in ──"
  case "${HS_IDP:-cognito}" in
    cognito)
      log "ok  HS_IDP: people sign in with Cognito"
      _need COGNITO_ISSUER        "token validation and the pool the app trusts"
      _need COGNITO_CLIENT_ID     "the browser app client"
      _need COGNITO_DOMAIN        "hosted UI + token exchange" ;;
    entra)
      log "ok  HS_IDP: people sign in with Microsoft Entra ID"
      _need ENTRA_TENANT_ID       "the directory your users are in"
      _need ENTRA_CLIENT_ID       "the Entra app people sign in with"
      _need ENTRA_API_APP_ID      "the Entra app the gateway accepts tokens for" ;;
    *) warn "HS_IDP=${HS_IDP} is not one of: cognito entra"; fail=1 ;;
  esac
  _need COGNITO_REDIRECT_URI  "must be registered as a callback on the app people sign in with (Cognito or Entra)"

  log "── optional ──"
  [[ -n "${SLACK_BOT_TOKEN:-}"      ]] && log "ok  SLACK_BOT_TOKEN"      || log "--  SLACK_BOT_TOKEN unset (Slack approvals disabled; in-app queue still works)"
  [[ -n "${SLACK_SIGNING_SECRET:-}" ]] && log "ok  SLACK_SIGNING_SECRET" || log "--  SLACK_SIGNING_SECRET unset (interactivity callbacks will be refused)"

  # Cheap consistency checks that catch the mistakes we actually made.
  if [[ -n "${HS_SUPERVISOR_ARN:-}" && -n "${AWS_ACCESS_KEY_ID:-}" ]]; then
    local arn_acct; arn_acct="$(echo "${HS_SUPERVISOR_ARN}" | cut -d: -f5)"
    if command -v aws >/dev/null; then
      local key_acct
      key_acct="$(AWS_ACCESS_KEY_ID="${AWS_ACCESS_KEY_ID}" AWS_SECRET_ACCESS_KEY="${AWS_SECRET_ACCESS_KEY:-}" \
                  aws sts get-caller-identity --query Account --output text 2>/dev/null || echo "")"
      if [[ -n "$key_acct" && "$key_acct" != "$arn_acct" ]]; then
        warn "AWS key is account ${key_acct} but HS_SUPERVISOR_ARN is in ${arn_acct} — InvokeAgentRuntime will be denied"
        fail=1
      elif [[ -n "$key_acct" ]]; then
        log "ok  AWS key and supervisor ARN are both account ${key_acct}"
      fi
    fi
  fi
  if [[ -n "${COGNITO_REDIRECT_URI:-}" && -n "${APP_PUBLIC_URL:-}" ]]; then
    case "${COGNITO_REDIRECT_URI}" in
      "${APP_PUBLIC_URL}"*) log "ok  COGNITO_REDIRECT_URI matches APP_PUBLIC_URL" ;;
      *) warn "COGNITO_REDIRECT_URI (${COGNITO_REDIRECT_URI}) does not start with APP_PUBLIC_URL (${APP_PUBLIC_URL}) — sign-in will redirect-mismatch"; fail=1 ;;
    esac
  fi
  echo
  [[ $fail -eq 0 ]] && ok "preflight passed" || warn "preflight found problems — the app will start but the demo will not work"
  return 0
}

# ─── install ────────────────────────────────────────────────────────────────
cmd_install() {
  command -v node >/dev/null || die "node not found (need Node 18+ — slack.js uses global fetch)."
  local major; major="$(node -p 'process.versions.node.split(".")[0]')"
  [[ "${major}" -ge 18 ]] || die "node ${major} is too old; need 18+ for global fetch."
  log "using node $(node -v)"
  log "installing app deps..."
  if [[ -f "${APP_DIR}/package-lock.json" ]]; then
    (cd "${APP_DIR}" && npm ci --no-audit --no-fund --silent)
  else
    (cd "${APP_DIR}" && npm install --no-audit --no-fund --silent)
  fi
  ok "install complete"
}

deps_ready() { [[ -d "${APP_DIR}/node_modules" ]]; }

# ─── start ──────────────────────────────────────────────────────────────────
spawn() {  # spawn <name> <logfile> <cmd...>
  local name="$1" logfile="$2"; shift 2
  # setsid/nohup so the service survives the shell that launched it. This is a
  # VM box reached over SSH: without it, logging out sends SIGHUP to the
  # process group and the demo dies some time after you walk away, which looks
  # like a crash rather than a disconnect.
  if command -v setsid >/dev/null 2>&1; then
    setsid nohup "$@" >"${logfile}" 2>&1 < /dev/null &
  else
    nohup "$@" >"${logfile}" 2>&1 < /dev/null &   # macOS has no setsid
  fi
  echo $! > "${PIDS_DIR}/${name}.pid"
}

cmd_start() {
  ensure_session_secret
  deps_ready || { log "dependencies missing — installing first"; cmd_install; }
  cmd_check

  while IFS= read -r row; do
    [[ -z "$row" ]] && continue
    local name dir target port kind logfile
    name=$(field "$row" 1); dir=$(field "$row" 2); target=$(field "$row" 3)
    port=$(field "$row" 4); kind=$(field "$row" 5)
    logfile="${LOGS_DIR}/${name}.log"

    if [[ -f "${PIDS_DIR}/${name}.pid" ]] && kill -0 "$(cat "${PIDS_DIR}/${name}.pid")" 2>/dev/null; then
      log "${name} already running (pid $(cat "${PIDS_DIR}/${name}.pid"))"
      continue
    fi
    export PORT="${port}"
    case "$kind" in
      node) ( cd "${SCRIPT_DIR}/${dir}" && spawn "$name" "$logfile" node "$target" ) ;;
      *) warn "unknown service kind '${kind}' for ${name}"; continue ;;
    esac
    log "started ${name} on :${port} (pid $(cat "${PIDS_DIR}/${name}.pid"))"
    sleep 1
  done < <(services)

  echo
  ok "HealthSphere is starting:"
  printf "  %-12s %s/healthsphere\n" "clinical app" "${APP_PUBLIC_URL}"
  printf "  %-12s %s/\n"             "reva dash"    "${APP_PUBLIC_URL}"
  # Same precedence as agent.js: an ARN means direct and wins; otherwise the
  # gateway, live only with GATEWAY_LIVE=true.
  if [[ -n "${HS_SUPERVISOR_ARN:-}" ]]; then
    printf "  %-12s %s\n"            "supervisor"   "direct  ${HS_SUPERVISOR_ARN}"
  elif [[ "${GATEWAY_LIVE:-false}" == "true" ]]; then
    printf "  %-12s %s\n"            "supervisor"   "gateway ${GATEWAY_URL:-<unset>}/${SUPERVISOR_TARGET:-<unset>}/invocations"
  else
    printf "  %-12s %s\n"            "supervisor"   "<none: GATEWAY_LIVE is not true and HS_SUPERVISOR_ARN is unset>"
  fi
  echo
  log "logs: ./run.sh logs    stop: ./run.sh stop"
}

# ─── stop ───────────────────────────────────────────────────────────────────
cmd_stop() {
  while IFS= read -r row; do
    [[ -z "$row" ]] && continue
    local name port pidfile
    name=$(field "$row" 1); port=$(field "$row" 4)
    pidfile="${PIDS_DIR}/${name}.pid"
    if [[ -f "$pidfile" ]]; then
      kill "$(cat "$pidfile")" 2>/dev/null && log "stopped ${name}" || true
      rm -f "$pidfile"
    fi
    # Belt and braces: a crashed-and-respawned node can leave an orphan on the port.
    if command -v lsof >/dev/null; then
      lsof -ti "tcp:${port}" 2>/dev/null | xargs kill -9 2>/dev/null || true
    fi
  done < <(services)
  ok "all services stopped"
}

# ─── status ─────────────────────────────────────────────────────────────────
cmd_status() {
  printf "%-12s %-6s %-10s %s\n" SERVICE PORT STATE PID
  while IFS= read -r row; do
    [[ -z "$row" ]] && continue
    local name port pidfile state pid
    name=$(field "$row" 1); port=$(field "$row" 4)
    pidfile="${PIDS_DIR}/${name}.pid"; pid="-"; state="stopped"
    if [[ -f "$pidfile" ]] && kill -0 "$(cat "$pidfile")" 2>/dev/null; then
      pid="$(cat "$pidfile")"; state="running"
    elif command -v lsof >/dev/null && lsof -ti "tcp:${port}" >/dev/null 2>&1; then
      pid="$(lsof -ti "tcp:${port}" | head -1)"; state="port-busy"
    fi
    printf "%-12s %-6s %-10s %s\n" "$name" "$port" "$state" "$pid"
  done < <(services)
}

# ─── logs ───────────────────────────────────────────────────────────────────
cmd_logs() {
  if [[ -n "${1:-}" ]]; then
    [[ -f "${LOGS_DIR}/$1.log" ]] || die "no log for '$1'. Try: app"
    tail -n 100 -F "${LOGS_DIR}/$1.log"
  else
    tail -n 60 -F "${LOGS_DIR}"/*.log
  fi
}

case "${1:-start}" in
  start)   cmd_start ;;
  stop)    cmd_stop ;;
  restart) cmd_stop; sleep 1; cmd_start ;;
  status)  cmd_status ;;
  logs)    shift; cmd_logs "${1:-}" ;;
  install) cmd_install ;;
  check)   cmd_check ;;
  *) die "usage: $0 {start|stop|restart|status|logs [service]|install|check}" ;;
esac
