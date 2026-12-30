// Direct AgentCore Runtime invocation — the LangGraph supervisor path.
//
// The existing seam in agent.js calls the gateway at {url}/{target}/invocations.
// That still works and is untouched. This is an alternative destination for the
// three-agent LangGraph orchestration, which is deployed as runtimes rather
// than as gateway targets, so there is no target name to point at.
//
// Enabled by setting HS_SUPERVISOR_ARN. Unset, nothing here runs and the app
// behaves exactly as before.
//
// The supervisor delegates to the records and admissions agents itself, inside
// AWS. The app only ever talks to the supervisor — which is what makes the
// sub-agent calls appear as agent-to-agent hops rather than as three separate
// calls from the application.

const { BedrockAgentCoreClient, InvokeAgentRuntimeCommand } =
  require("@aws-sdk/client-bedrock-agentcore");
const { newTraceId, traceparent } = require("./trace");

// .trim() is load-bearing. Pasting an ARN into a hosting provider's env-var UI
// very easily carries a trailing newline, and the resulting error —
// "No endpoint or agent found with qualifier 'DEFAULT'" — names a real ARN and
// looks like a missing runtime rather than whitespace.
const REGION = (process.env.AWS_REGION || "us-west-2").trim();
const SUPERVISOR_ARN = (process.env.HS_SUPERVISOR_ARN || "").trim();

let _client = null;
function client() {
  if (!_client) _client = new BedrockAgentCoreClient({ region: REGION });
  return _client;
}

function enabled() {
  return Boolean(SUPERVISOR_ARN);
}

// AgentCore rejects session ids under 33 characters. Derive one from the trace
// id so a conversation stays on the same runtime session, and pad if short.
// One chat = one runtime session. The first argument used to be a per-message
// trace id, which gave every message its own session: `session.turn` was always
// 1 and no two turns of a conversation shared an id, so nothing downstream could
// tell a trajectory from a first message. It is now the browser's chat id, reset
// only by "New session".
//
// Still padded and truncated, and still not to be recomputed on a HITL replay —
// the approval record stores the id it was raised under and the resume must
// reproduce it exactly.
function sessionIdFor(chatOrTraceId, user) {
  let sid = `hs-${chatOrTraceId || ""}-${(user && user.sub) || "anon"}`.replace(/[^a-zA-Z0-9_-]/g, "");
  while (sid.length < 33) sid += "0";
  return sid.slice(0, 64);
}

// The agent returns { output: { message, role } }. Unwrap defensively — a
// changed shape should degrade to readable text, not to "[object Object]".
function extractText(data) {
  if (typeof data === "string") return data;
  const out = (data && data.output) || data || {};
  if (typeof out.message === "string") return out.message;
  if (out.message && Array.isArray(out.message.content)) {
    return out.message.content.map((p) => (p && p.text) || "").join("");
  }
  if (typeof out.text === "string") return out.text;
  return JSON.stringify(data);
}

// Did a POLICY refuse this turn? main.py already sets output.denied on an entry
// or inbound hop deny — it has done since those paths were written — and this
// function is the only reason the browser ever finds out. extractText reads
// output.message and nothing else, so the flag died here, one hop short of the
// contract, and every deny rendered as an ordinary assistant answer.
//
// That is the third thing lost at this exact seam: chatId went the same way,
// and so did the HITL fields, both for the same reason — an object literal
// drops what it does not name, silently, because a missing key is only ever
// undefined. Anything main.py starts sending needs a line here.
//
// A fault is NOT a deny. main.py's PdpUnavailable branches deliberately omit
// the flag, so "the authorization service is unreachable" stays an ordinary
// message rather than claiming a policy refused something.
function extractDenied(data) {
  if (!data || typeof data !== "object") return false;
  const out = data.output || data;
  return out.denied === true;
}

// WHICH hop a policy refused — {resource, reason, hitl} — and whether
// authorization could not be COMPLETED ("token" | "unavailable" | "error").
// agent.js adds "signin", for a request the gateway refused before Reva.
// Same seam, same trap as extractDenied: anything main.py sends that is not
// named here dies here.
function extractDeny(data) {
  if (!data || typeof data !== "object") return null;
  const d = (data.output || data).deny;
  if (!d || typeof d !== "object") return null;
  return { resource: String(d.resource || ""), reason: String(d.reason || ""),
           hitl: String(d.hitl || "") };
}
function extractFault(data) {
  if (!data || typeof data !== "object") return "";
  const f = (data.output || data).fault;
  return typeof f === "string" ? f : "";
}
// What session history should record as this turn's answer when that is not
// the message — main.py sets it only with a fault: the answered part kept, the
// fault sentence replaced by a neutral marker. Same seam, same trap: not named
// here, it dies here.
function extractHistoryMessage(data) {
  if (!data || typeof data !== "object") return "";
  const h = (data.output || data).history_message;
  return typeof h === "string" ? h : "";
}

// What the agents did this turn — each hop with how it ended, and any LabIQ
// block a tool returned, marked (healthsphere-agents/common/activity.py).
// Display only. Same seam, same trap: not named here, it dies here.
function extractSteps(data) {
  if (!data || typeof data !== "object") return [];
  const s = (data.output || data).steps;
  return Array.isArray(s) ? s.slice(0, 40) : [];
}

/* The supervisor's /invocations body. ONE builder for both transports (direct
 * InvokeAgentRuntime here, and the gateway in agent.js) so a field added for
 * one cannot silently go missing on the other -- which is how the gateway path
 * ended up without hitl/actor_id/turn and the approval flow broke on it. */
function buildPayload({ sessionId, user, prompt, actor, bearer, idToken, hitl,
                        chatStartedAt, turn, sessionMessages, revaToken }) {
  return {
    input: { prompt: prompt || "" },
    thread_id: sessionId,
    session_id: sessionId,
    // The PDP keys User entities by Cognito `sub`, not email — email is
    // only the topology's displayName. Sending the email matches no
    // entity, which arrives as "denied by policy" rather than as an
    // unknown principal.
    actor_id: (user && user.sub) || "",
    actor_email: (actor && actor.email) || "",
    actor_name: (actor && actor.name) || "",
    actor_role: (actor && actor.role) || "",
    // Both Cognito tokens, because they are used for different things.
    // The ACCESS token is what the PDP validates at the entry hop — it
    // is the credential the user actually presented. The ID token
    // carries the profile claims. Both are JWTs, so no external IdP is
    // required to satisfy the transaction-token flow.
    // Which turn of this chat, and the turns before it. session.turn
    // and session.messages in the evaluation payload: the trajectory a
    // guardrail judges against, rather than one message in isolation.
    // The agent caps and truncates before anything reaches the PDP.
    turn: turn || 1,
    session_started_at: chatStartedAt || "",
    session_messages: Array.isArray(sessionMessages) ? sessionMessages : [],
    user_access_token: bearer || "",
    user_token: idToken || bearer || "",
    // The approval verdict, when replaying after a decision. Absent on
    // the first attempt — and absent is not "pending", it means nobody
    // has been asked, which the policy permits.
    hitl: hitl || null,
    // The clinician's Reva runtime token (reva-token.js). The runtimes
    // carry none of their own with REVA_TOKEN_SOURCE=browser. Inside
    // the SigV4-signed invoke; never logged.
    reva_token: revaToken || "",
  };
}

/* The supervisor's reply -> the result routes.js consumes (text, denial,
 * fault, pending approval, history, steps). Shared by both transports. */
function parseResult(raw, tid, sessionId) {
  let data;
  try {
    data = JSON.parse(raw);
  } catch (_) {
    data = raw;
  }
  const text = extractText(data);
  const denied = extractDenied(data);
  const deny = denied ? extractDeny(data) : null;
  const fault = extractFault(data);

  // A gated tool comes back as a structured pending response. Pass it up
  // rather than flattening it to prose — the caller needs the action and
  // arguments to replay the call verbatim once a clinician has decided.
  if (data && data.status === "pending_approval") {
    console.log("[PEND]  approval required: " + data.action);
    return {
      ok: true, stub: false, traceId: tid, sessionId, threadId: (data && (data.thread_id || (data.output && data.output.thread_id))) || sessionId, target: "hs_supervisor", text, raw,
      denied, deny, fault, steps: extractSteps(data),
      pending: {
        action: data.action,
        arguments: data.arguments || {},
        requester: data.requester,
        prompt: data.prompt,
        display_message: data.display_message,
        approval_token: data.approval_token || "",
        approval_expires_at: data.approval_expires_at || "",
        session_id: sessionId,
        thread_id: sessionId,
      },
    };
  }
  return { ok: true, stub: false, traceId: tid, sessionId, threadId: (data && (data.thread_id || (data.output && data.output.thread_id))) || sessionId, target: "hs_supervisor", text, raw,
           denied, deny, fault, historyMessage: extractHistoryMessage(data),
           steps: extractSteps(data) };
}

async function invokeSupervisor({ user, traceId, prompt, actor, bearer, idToken,
                                  sessionId: sessionIdOverride, hitl,
                                  chatId, chatStartedAt, turn, sessionMessages,
                                  revaToken }) {
  // On a replay the session id comes from the approval record rather than
  // being recomputed. sessionIdFor pads and truncates, so recomputing invites
  // a mismatch that would quietly start a different session.
  // One trace per user message, minted by the caller. A replay arrives with
  // none, and is a new request, so it gets its own.
  const tid = traceId || newTraceId();
  const sessionId = sessionIdOverride || sessionIdFor(chatId || tid, user);

  console.log("[CALL]  app -> agentcore runtime (direct)");
  console.log("        arn        : " + SUPERVISOR_ARN);
  console.log("        session    : " + sessionId);
  console.log("        trace      : " + tid);
  console.log("        actor      : " + ((actor && actor.name) || "-"));

  try {
    const res = await client().send(
      new InvokeAgentRuntimeCommand({
        agentRuntimeArn: SUPERVISOR_ARN,
        runtimeSessionId: sessionId,
        // W3C trace context INTO the runtime. Without it AgentCore started a
        // trace of its own, so the trace this app shows in the card footer was
        // never the one in the agents' logs or the PDP's decision log. The
        // runtime's opentelemetry-instrument picks this up as the parent.
        traceParent: traceparent(tid),
        qualifier: "DEFAULT",
        payload: new TextEncoder().encode(
          JSON.stringify(buildPayload({ sessionId, user, prompt, actor, bearer, idToken,
                                      hitl, chatStartedAt, turn, sessionMessages, revaToken }))
        ),
      })
    );

    const raw = await new Response(res.response).text();
    const out = parseResult(raw, tid, sessionId);
    console.log("[RESP]  runtime -> app  bytes=" + raw.length +
                (out.denied ? "  DENIED by policy" : ""));
    return out;
  } catch (e) {
    console.warn("[runtime] invoke failed: " + e.message);
    return { ok: false, stub: false, traceId: tid, sessionId, target: "hs_supervisor", text: "",
             error: e.message };
  }
}

module.exports = { enabled, invokeSupervisor, sessionIdFor, buildPayload, parseResult };
