#!/usr/bin/env sh
# One container, two processes: the clinical MCP server and the agent.
#
# They are separate processes on purpose. The whole point of moving the tools
# behind MCP is that the token the agent mints is validated by something that is
# not the agent — a real tools/call over HTTP, evaluated by the server's own
# @reva_ai_authorise. Running the tools in-process is what made the previous
# issue/validate pair meaningless.
#
# Loopback keeps that true without new infrastructure: nothing is exposed, no
# runtime or ingress is added, and pointing HS_MCP_URL at a standalone host
# later is a config change rather than a code change.
set -eu

MCP_HOST="${HS_MCP_HOST:-127.0.0.1}"
MCP_PORT="${HS_MCP_PORT:-8081}"

echo "[start] clinical MCP server on ${MCP_HOST}:${MCP_PORT}"
python -m mcp_server.server &
MCP_PID=$!

# Take the agent down with the MCP server. A container that keeps serving with
# no tool side would answer clinical questions out of the model's head, and the
# failure would look like a bad answer rather than a dead dependency.
trap 'kill -TERM "$MCP_PID" 2>/dev/null || true' TERM INT

# Wait for the port before starting the agent. The graph is built on the first
# request, not at boot, so a slow start here is not fatal — but failing the
# first tools/call of a demo because the sidecar was half a second behind is a
# bad way to find that out.
i=0
while [ "$i" -lt 40 ]; do
  if python -c "import socket,sys; s=socket.socket(); s.settimeout(0.5); sys.exit(0 if s.connect_ex(('${MCP_HOST}', ${MCP_PORT}))==0 else 1)" 2>/dev/null; then
    echo "[start] MCP server ready after ${i} attempt(s)"
    break
  fi
  if ! kill -0 "$MCP_PID" 2>/dev/null; then
    echo "[start] FATAL: MCP server exited during startup — the agent would run with no tools"
    exit 1
  fi
  i=$((i + 1))
  sleep 0.25
done
[ "$i" -lt 40 ] || echo "[start] WARNING: MCP server not accepting connections yet; starting the agent anyway"

# opentelemetry-instrument produces the traces. On the CodeZip path the CLI adds
# this wrapper for you; here it is ours, and omitting it does not break the
# agent — it silently removes observability.
echo "[start] agent role=${HS_AGENT_ROLE:-supervisor}"
exec opentelemetry-instrument python main.py
