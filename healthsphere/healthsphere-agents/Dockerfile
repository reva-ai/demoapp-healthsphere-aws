# HealthSphere LangGraph agents — one image, three runtimes.
#
# Which agent this process is comes from HS_AGENT_ROLE, set per runtime rather
# than baked in. So one build and one push covers supervisor, records and
# admissions.
#
# The four AgentCore requirements, three of which fail in misleading ways:
#   1. linux/arm64   — an amd64 image builds and pushes fine, then fails at runtime
#   2. port 8080
#   3. POST /invocations   } both served by BedrockAgentCoreApp
#   4. GET  /ping          }

FROM --platform=linux/arm64 ghcr.io/astral-sh/uv:python3.13-bookworm-slim

WORKDIR /app

# Dependencies in their own layer, and --no-install-project is load-bearing:
# pyproject declares readme = "README.md" and builds itself as a package, so
# installing the project before the source is copied dies with
# "OSError: Readme file does not exist" — which reads like a missing file
# rather than a layer-ordering problem.
COPY pyproject.toml README.md ./
RUN uv sync --no-install-project --no-cache

COPY . ./
RUN uv sync --no-cache

# PATH rather than an absolute path to the binary: calling
# /app/.venv/bin/opentelemetry-instrument with a bare `python` argument execs
# the SYSTEM python, which cannot import anything the venv installed. This also
# avoids `uv run`, which re-syncs on every start — cold-start cost on every
# microVM for work already done at build time.
ENV PATH="/app/.venv/bin:$PATH"

EXPOSE 8080

# Two processes, started by start.sh: the clinical MCP server on loopback, then
# the agent. Only 8080 is published — the MCP server is reached at 127.0.0.1 by
# the agent in this same container and is deliberately not exposed.
#
# It is a separate process rather than an in-process call on purpose: the token
# the agent mints has to be validated by something that is not the agent, and
# the server's own @reva_ai_authorise is what does that.
RUN chmod +x /app/start.sh
CMD ["/app/start.sh"]
