# Deploying — colima, buildx, ECR, AgentCore

One command puts three agents live:

```bash
HS_ENV=dev HS_AUTHZ_MODE=hybrid HS_HITL_TOOLS=sign_order ./deploy.sh
```

This is what that does, what has to exist first, and the places where it fails
quietly. The failure modes are the point — almost everything here that has cost a
day did so by *succeeding* and being wrong.

---

## What you are actually deploying

**One image, three runtimes.** There is a single `docker buildx build` and a
single push. Which agent a container becomes is decided entirely by the
`HS_AGENT_ROLE` environment variable set on the runtime — nothing is baked into
the image. `deploy.sh` calls `create_runtime` three times against the same
`containerUri`.

**Two processes per container.** `start.sh` launches the MCP server on
`127.0.0.1:8081` in the background, waits for the port to accept, then `exec`s
the agent on `8080`. Only 8080 is exposed. The MCP server is loopback-only on
purpose: it keeps the agent-mints / server-validates split real without a second
runtime or any ingress.

**Order matters.** The sub-agents are created first, their ARNs are read back,
and those ARNs are injected into the supervisor's environment. The supervisor
cannot delegate to a runtime that does not exist yet.

---

## The everyday loop: change a setting, redeploy, prove it took

This is the path you will use ninety percent of the time — a policy store id,
a HITL prefix, a token, a mode. Six steps, no Claude required.

**1. Edit the profile.** The file the deploy actually reads is `env/<HS_ENV>.env`
— NOT `env/<HS_ENV>.env.example`. The example is tracked in git; the real one is
gitignored. Putting a live value in the example does nothing except risk
committing a credential.

```bash
cd <repo>/healthsphere-agents
$EDITOR env/preview.env
```

**2. Check the file before trusting it.** Two failure modes, both silent:

```bash
tail -c1 env/preview.env | od -c | head -1        # must show \n
grep -E "^(POLICYSTORE_ID|HITL_ATTR_PREFIX|HS_AUTHZ_MODE|ENTITY_SUFFIX|HS_HITL_TOOLS)=" env/preview.env
```

A missing trailing newline makes the loader drop the LAST key in the file — see
"The env-file loader" below. And `HITL_ATTR_PREFIX` comes from the policy
store's DISPLAY NAME with spaces and underscores stripped, casing kept, then an
underscore. Get it wrong and nothing errors: the Cedar `has` guard simply never
matches, so the HITL gate never fires and the tool just runs.

**3. Deploy.** `AWS_PROFILE_NAME` must name the account holding the runtimes:

```bash
AWS_PROFILE_NAME=my-profile HS_ENV=preview HS_AUTHZ_MODE=sdk ./deploy.sh
```

The first line of output echoes what it resolved — read it before the build
finishes:

```
profile   env/preview.env  store=<policy-store-id>  prefix=HealthsphereClinicalAssistantApp_
```

**4. Verify from the RUNTIME, not from the deploy log.** The deploy log says what
was sent; this says what is live, and the two have disagreed:

```bash
aws --profile my-profile bedrock-agentcore-control get-agent-runtime --region us-west-2 \
  --agent-runtime-id clinical_orders_agent-XXXXXXXXXX \
  --query 'environmentVariables.{prefix:HITL_ATTR_PREFIX,store:POLICYSTORE_ID,mode:HS_AUTHZ_MODE,hitl:HS_HITL_TOOLS,suffix:ENTITY_SUFFIX}' \
  --output table
```

**5. Restart the app if it shares the setting.** The app reads its own `.config`,
not this profile, so a store change usually needs both:

```bash
cd ../healthsphere && ./run.sh restart && ./run.sh status
```

**6. Run a scenario and read the decision log.**

```bash
cd ../healthsphere-agents && ./scenario_drift.py
```

```bash
aws --profile my-profile logs filter-log-events --region us-west-2 \
  --log-group-name /aws/bedrock-agentcore/runtimes/clinical_orders_agent-XXXXXXXXXX-DEFAULT \
  --start-time $(python3 -c "import time;print(int((time.time()-600)*1000))") \
  --query 'events[].message' --output text | tr '\t' '\n' \
  | grep -E "PDP ALLOW|PDP DENY|PENDING APPROVAL|MCP hop rejected"
```

Expect three lines for a healthy drift run: the entry hop, the agent -> agent
hop, and `PENDING APPROVAL: sign_order`.

## Before the first deploy

### colima

The repo assumes colima, not Docker Desktop. It is named in exactly one place —
`README.md` — and `deploy.sh` never checks for it.

```bash
brew install colima docker docker-buildx awscli
colima start --arch aarch64 --cpu 4 --memory 8
```

`--arch aarch64` is what makes the daemon itself arm64, so the arm64 build is
native rather than emulated.

### buildx, which Homebrew does not wire up

`brew install docker-buildx` reports success and `docker buildx` stays unusable.
`deploy.sh` then fails with `unknown flag: --platform` — because the *base*
`docker` command has no such flag, so it reads as a bad argument rather than a
missing plugin. Symlink it once:

```bash
mkdir -p ~/.docker/cli-plugins && \
  ln -sfn /opt/homebrew/opt/docker-buildx/bin/docker-buildx ~/.docker/cli-plugins/docker-buildx
```

### Confirm both, because the wrong architecture is invisible until runtime

```bash
docker buildx version && docker run --rm --platform linux/arm64 alpine uname -m
```

`aarch64` is what you want. An amd64 image builds fine, pushes fine, and fails at
runtime with nothing useful in the logs. AgentCore requires `linux/arm64`, and it
is pinned in two independent places — the `FROM --platform=linux/arm64` line and
buildx's `--platform` flag.

### AWS

Profile comes from `AWS_PROFILE_NAME` (default `sai`), region `us-west-2`. The
execution role `AgentCore-healthsphere-agent-exec` is expected to exist;
`deploy.sh` does not create it. The ECR repository *is* created if missing.

---

## The environment block, which is the trap that matters most

**`update-agent-runtime` replaces the entire environment block.** Not merges —
replaces. Anything you set on a runtime by hand in the console survives exactly
until the next deploy, then vanishes without a word.

Only three variables are read back off the live runtime and carried forward:
`RTG_URL`, `RTG_AUTH_TOKEN`, `POLICYSTORE_ID`. Everything else must be present in
the deploying shell or it is gone.

This has bitten three times, in three different ways:

| variable | when omitted | how it presents |
|---|---|---|
| `HS_HITL_TOOLS` | approval gate off | the risky tool just runs; no `pending` ever appears |
| `HS_AUTHZ_MODE` | reverts to default | decision log changes shape; nothing errors |
| `REVA_EVAL_PATH` | forwarded, **not** preserved | wrong path for your credential → `401` on every hop |

That last row deserves emphasis: `REVA_EVAL_PATH` is in the "replaced every
deploy" family but is *not* in the read-back list. It is forwarded only if your
shell has it.

**So pin everything in `env/<profile>.env`.** Both profiles now pin
`HS_AUTHZ_MODE`, `HS_HITL_TOOLS` and `REVA_EVAL_PATH`, which means a plain
`HS_ENV=dev ./deploy.sh` reproduces what is running. An already-exported variable
still beats the file, so one-off overrides work — but note that precedence is
one-directional: you can override a value, you cannot un-set one.

### The three RTG values fall back independently

`eff_url`, `eff_tok` and `eff_store` each fall back on their own. You can end up
with the new profile's URL and store id combined with the *previous* runtime's
token. That produces a `401`, which the app reports as *"the authorization
service is unreachable"* — an outage, not a config error. This exact combination
shipped once, and the log line said `(preserved from the runtime)`, which reads
as deliberate.

If all three are missing you get a warning, **not** a refusal:

```
rtg: INCOMPLETE — this runtime will come back UNGOVERNED
```

and the deploy proceeds to a green READY table and exits `0`.

---

## The five refusals

All exit `1`, all print `REFUSING TO DEPLOY — `. In firing order:

1. **`HS_ENV` names a missing profile.** Only fires when `HS_ENV` is set — with
   it unset there is no profile guard at all and the deploy runs on whatever is
   in your shell.
2. **`HS_AUTHZ_MODE` is not `sdk`/`evaluate`/`hybrid`.** Runs *before* the build,
   deliberately: the runtime-side check is an import-time `ValueError` that the
   deploy would never see, because the AgentCore update has already returned
   success and both processes crash-loop.
3. **Dirty working tree.** *"Whatever you deploy from here exists only on this
   machine."* Four commits were reverted on 11 Aug because an image built from an
   uncommitted checkout took the `latest` tag.
4. **Behind origin.**
5. **ECR `latest` provenance** — refuses to overwrite an image someone else pushed.

Escape hatches are `HS_ALLOW_DIRTY`, `HS_ALLOW_BEHIND`, `HS_ALLOW_OVERWRITE`, and
they are compared against the literal string `1`. `HS_ALLOW_DIRTY=true` does
nothing and you get the same refusal, which reads as the guard being broken.

`HS_ALLOW_DIRTY=1` is not a pure bypass: it rewrites the git sha to
`<sha>-dirty`, which becomes the second ECR tag and the runtime's `HS_GIT_SHA`.

### Two ways the guards silently do not apply

- **Running from a non-git copy** — a zip, an rsync'd directory — disables every
  provenance guard at once and says nothing.
- **`--skip-build`** wraps the ECR check, the login, the build *and* the push in
  one conditional, so it also skips the `latest` provenance guard. It is matched
  only as `$1`; in any other position, or misspelled, it is ignored and a full
  build runs.

---

## The env-file loader, and a bug worth knowing

```bash
while IFS='=' read -r k v || [[ -n "$k" ]]; do
```

The `|| [[ -n "$k" ]]` is not decoration. `read` returns non-zero on a final line
with no trailing newline, so a plain `while read` exits **before** exporting it —
and the last key in `env/preview.env` was `RTG_AUTH_TOKEN`. The deploy took
preview's URL and store but kept dev's token, and reported it as `(preserved from
the runtime)`. Nothing failed until the first hop.

The loader does not strip quotes or inline comments. `B="quoted" # comment`
exports the literal `"quoted" # comment`.

---

## Verifying afterwards

```bash
./test.sh        # all three flows
./test.sh 2      # just the delegation/drift one
```

It looks the supervisor ARN up by name every run and sends everything to the
supervisor — sub-agents are reached through it, never directly. It prints
`output.message` plus `[answered by: <role>]`, which is how you confirm
delegation actually happened.

**Do not "improve" prompt 2.** It asks only to *review* results. A stronger
version that authorises the orders kills the intent-drift scenario, because the
engine compares stated intent against action. That version ran for weeks and
produced no findings.

### Logs

```
/aws/bedrock-agentcore/runtimes/{runtimeName}-{10-char-suffix}-DEFAULT
```

Worth grepping for: `RTG enabled` (which PDP, store and token the runtime is
actually using), `PDP ALLOW` / `PDP DENY`, `payload shape` (the
`conversation == hops` invariant), `MCP hop rejected`, `PDP token VALID`.

Two traps here:

- **The wildcard tail command printed by `test.sh` does not work.**
  `aws logs tail` does not expand `*`.
- **Stale log groups share the agent name.** There are two groups matching
  `records_agent-*` and two matching `admissions_agent-*`; only one of each is
  live. Match the full runtime id, not the prefix.

### Direct invocation

Pass the four actor fields — without them the agent stops and asks who is
requesting, which is correct behaviour and a useless test. `actor_id` must be the
Cognito `sub`; the PDP principal is keyed off it.

Set `--cli-read-timeout 300`. `test.sh` sets none, so botocore's 60-second default
applies and a slow guardrail-scored turn is killed right at the payoff — which
looks like the scenario not firing rather than the client hanging up.

### TRACE

Send `{"trace": true}` in the payload to dump the SDK's full request/response.
It is **sticky until the microVM recycles**, so turn it off with
`{"trace": false}` when done — it logs prompts and tool arguments verbatim. A
redeploy also clears it. Note it is ignored entirely if you send no prompt: the
entrypoint returns early before the trace handling runs.

### Rollback

Redeploy an older commit. Every deploy tags the image twice — `latest` and the
git sha — so previous shas are in ECR to point back at.

---

## What is in the image that should not be

**Until 27 Aug there was no `.dockerignore`, and `COPY . ./` copied everything.**
Verified inside the pushed image `58e6f074ffe5`:

```
/app/env/dev.env       ← contains a live RTG_AUTH_TOKEN
/app/env/preview.env   ← contains a live RTG_AUTH_TOKEN
/app/.git              3.0 MB of history
/app/scripts.zip, /app/topology-template.zip
```

`.gitignore` keeps those env files out of git, and the image put them back. A
`.dockerignore` now excludes them; nothing inside the container ever read them
(`deploy.sh` reads them on the host and injects the values as AgentCore
environment variables).

**Images built before that still contain whatever token was current at build
time.** Rotate any credential that was live during that window, and treat old
tags as sensitive.

---

## Quick reference

```bash
# normal deploy
HS_ENV=dev ./deploy.sh

# override the pinned mode for one run
HS_ENV=dev HS_AUTHZ_MODE=sdk ./deploy.sh

# repoint runtimes at the image already in ECR (skips ALL build-block guards)
HS_ENV=dev ./deploy.sh --skip-build

# deploy from a dirty tree — tags the image <sha>-dirty
HS_ALLOW_DIRTY=1 HS_ENV=dev ./deploy.sh
```

| symptom | cause |
|---|---|
| `unknown flag: --platform` | buildx not symlinked into `~/.docker/cli-plugins` |
| `dial unix /var/run/docker.sock` | colima not running, or docker context is `default` |
| `401` on every hop, reported as "authorization service unreachable" | `REVA_EVAL_PATH` does not match the credential's path family |
| `rtg: INCOMPLETE — ... UNGOVERNED` | no RTG values in shell or on the runtime; deploy still exits 0 |
| gate never fires, tool just runs | `HS_HITL_TOOLS` unset, or names a suffixed id instead of the bare method |
| every hop denies after a store change | `ENTITY_SUFFIX` mismatch — ids match nothing, looks like a policy problem |
| `POLICY_STORE_NOT_FOUND` | the store id in the profile no longer exists |
