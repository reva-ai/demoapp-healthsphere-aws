// Single seam from the app to the gateway. Originates traceId + user principal on
// every call (interceptor-ready). When live, invokes the supervisor agent target
// through the gateway with the user's token and returns the agent's text reply.
const { traceparent, newSpanId, newTraceId } = require("./trace");
const runtime = require("./runtime");

const gw = {
  url: process.env.GATEWAY_URL || "",
  supervisorTarget: process.env.SUPERVISOR_TARGET || "clinical-orders",
  live: (process.env.GATEWAY_LIVE || "false") === "true",
};

// The runtime streams Strands events as SSE `data: {json}` lines. Accumulate the
// assistant text from contentBlockDelta events; fall back to plain JSON/text.

// Token logging, off unless HS_TOKEN_LOG=true. It writes each user's FULL access token
// to the app's log, and anyone holding it can act as that user until it expires. For
// debugging sign-in on your own machine only; delete the log afterwards.
const TOKEN_LOG = String(process.env.HS_TOKEN_LOG || "").trim().toLowerCase() === "true";
function decodeJwt(t) {
  try {
    var parts = String(t).split(".");
    if (parts.length < 2) return null;
    var pad = parts[1].replace(/-/g, "+").replace(/_/g, "/");
    while (pad.length % 4) pad += "=";
    return JSON.parse(Buffer.from(pad, "base64").toString("utf8"));
  } catch (_) { return null; }
}
function logToken(label, token) {
  if (!TOKEN_LOG || !token) return;
  var c = decodeJwt(token) || {};
  console.log("[TOKEN] " + label);
  console.log("        client_id : " + (c.client_id || "-"));
  console.log("        sub       : " + (c.sub || "-"));
  console.log("        username  : " + (c.username || c["cognito:username"] || c.email || "-"));
  console.log("        scope     : " + (c.scope || "-"));
  console.log("        token_use : " + (c.token_use || "-"));
  console.log("        iss       : " + (c.iss || "-"));
  console.log("        exp       : " + (c.exp ? new Date(c.exp * 1000).toISOString() : "-"));
  console.log("        raw       : " + token);
}

function extractText(raw) {
  let out = "";
  let sawData = false;
  for (const line of String(raw).split(/\r?\n/)) {
    const m = line.match(/^data:\s*(.*)$/);
    if (!m) continue;
    sawData = true;
    let ev;
    try { ev = JSON.parse(m[1]); } catch (_) { continue; }
    if (ev && ev.error) { out += String(ev.error) + "\n"; continue; }
    const e = (ev && ev.event) || ev || {};
    const delta = e.contentBlockDelta && e.contentBlockDelta.delta;
    if (delta && typeof delta.text === "string") out += delta.text;
  }
  if (!sawData) {
    try {
      const j = JSON.parse(raw);
      if (typeof j === "string") return j;
      return j.output || j.text || j.result || j.completion || raw;
    } catch (_) { return String(raw); }
  }
  return out.trim();
}

async function invokeAgent({ user, traceId, target, prompt, bearer, actor, idToken,
                             chatId, chatStartedAt, turn, sessionMessages, revaToken }) {
  // The LangGraph three-agent orchestration is deployed as AgentCore runtimes
  // rather than gateway targets, so there is no target name to route to. When
  // HS_SUPERVISOR_ARN is set, go straight to the supervisor and let it delegate
  // to records/admissions inside AWS. Unset, everything below is unchanged.
  if (runtime.enabled()) {
    // bearer is the signed-in user's access token. The Reva SDK reads the
    // principal claim from it, so the agent needs the token itself, not just
    // the actor fields derived from it.
    // Session fields forwarded explicitly. This wrapper destructures a fixed
    // set of names, so anything routes.js starts sending is dropped here unless
    // it is named — silently, because the argument below is an object literal
    // and a missing key is only ever undefined. That is exactly what happened
    // to chatId: the browser sent it, routes.js passed it, and it disappeared
    // one hop before the runtime, which then fell back to the per-message trace
    // id and gave every message its own session.
    return runtime.invokeSupervisor({ user, traceId, prompt, actor, bearer, idToken,
                                      chatId, chatStartedAt, turn, sessionMessages,
                                      revaToken });
  }

  return invokeViaGateway({ user, traceId, target, prompt, bearer, actor, idToken,
                           chatId, chatStartedAt, turn, sessionMessages, revaToken });
}

// The supervisor through the gateway -- the SAME body and the SAME reply
// parsing as runtime.invokeSupervisor (runtime.buildPayload / parseResult), so
// hitl, actor_id, turn/history, the user tokens, denial cards and the
// pending-approval card all behave identically on either transport. The
// gateway path used to send a thin body of its own and return text only,
// which silently dropped the approval flow.
//
// `sessionId` and `hitl` are the approval REPLAY's inputs (routes.js
// decideAndResume): the replay continues the original session with the
// clinician's verdict attached.
async function invokeViaGateway({ user, traceId, target, prompt, bearer, actor, idToken,
                                  sessionId: sessionIdOverride, hitl,
                                  chatId, chatStartedAt, turn, sessionMessages, revaToken }) {
  const tid = traceId || newTraceId();
  const t = target || gw.supervisorTarget;
  const url = `${gw.url}/${t}/invocations`;
  // Same sessionIdFor() as the direct path. The X-Reva-Session-Id HEADER is
  // what the interceptor's trace.py:resolve_thread() reads on this entry hop
  // (headers, not the body); without it one turn showed two different
  // "thread" values across its own hops (traced 23 Nov 2026).
  const sessionId = sessionIdOverride || runtime.sessionIdFor(chatId || tid, user);
  const headers = {
    "content-type": "application/json",
    "accept": "application/json",
    traceparent: traceparent(tid, newSpanId()),
    "X-Amzn-Bedrock-AgentCore-Runtime-User-Id": (user && user.sub) || "",
    "X-Reva-Session-Id": sessionId,
  };
  if (bearer) headers.authorization = `Bearer ${bearer}`;
  // The clinician's PDP token for the interceptor's decision on THIS hop
  // (interceptor/identity.py runtime_token). It also rides in the body
  // (buildPayload's reva_token) because AgentCore strips custom headers before
  // the runtime, and the agents re-send it on every hop they make.
  if (revaToken) headers["X-Reva-Runtime-Token"] = revaToken;
  const body = JSON.stringify(runtime.buildPayload({
    sessionId, user, prompt, actor, bearer, idToken, hitl,
    chatStartedAt, turn, sessionMessages, revaToken }));

  // ---- Reference logging ----
  logToken("INBOUND app -> gateway  (user access token, presented as bearer)", bearer);
  console.log("[CALL]  app -> gateway" + (hitl ? "  (approval replay)" : ""));
  console.log("        target      : " + t);
  console.log("        url         : " + url);
  console.log("        session     : " + sessionId);
  console.log("        traceparent : " + headers.traceparent);
  console.log("        actor       : " + ((actor && actor.name) || "-"));
  console.log("        reva token  : " + (revaToken ? "forwarded" : "none (interceptor fallback)"));

  if (!gw.live) {
    console.log("[CALL]  gateway not live (GATEWAY_LIVE!=true) - stub");
    return { ok: true, stub: true, traceId: tid, sessionId, target: t, text: "" };
  }
  // Never send an empty prompt. The interceptor's classify._plain_prompt()
  // falls back to serialising the WHOLE body as the prompt when it finds no
  // prompt text, and this body carries user_access_token, user_token and
  // reva_token -- all of which would then land in the RTG decision log.
  if (!String(prompt || "").trim()) {
    console.warn("[agent] empty prompt: not sent to the gateway");
    return { ok: false, stub: false, traceId: tid, sessionId, target: t, text: "",
             error: "empty prompt" };
  }
  try {
    const res = await fetch(url, { method: "POST", headers, body });
    const raw = await res.text();
    console.log("[RESP]  gateway -> app  status=" + res.status + "  bytes=" + raw.length);
    const refusal = gatewayRefusal(res.status, raw);
    if (refusal) {
      return { ok: true, stub: false, status: res.status, traceId: tid, sessionId,
               threadId: sessionId, target: t, raw, steps: [], denied: false, deny: null,
               fault: "", ...refusal,
               ...(refusal.denied ? { deny: { resource: t, reason: refusal.text } } : {}) };
    }
    if (!res.ok) {
      console.warn("[agent] gateway " + res.status + ": " + raw.slice(0, 600));
      return { ok: false, stub: false, status: res.status, traceId: tid, sessionId, target: t,
               text: "", raw };
    }
    return { ...runtime.parseResult(raw, tid, sessionId), status: res.status, target: t };
  } catch (e) {
    console.warn("[agent] gateway call failed: " + e.message);
    return { ok: false, stub: false, traceId: tid, sessionId, target: t, text: "", error: e.message };
  }
}

// What a non-2xx from the gateway means, as {text, denied} or {text, fault};
// null for a status this does not classify (the caller's generic error).
//
// The interceptor answers EVERY refusal with HTTP 403 (REVA_DENY_STATUS) and the
// same generic message, and puts the real cause in error.code
// (interceptor/decide.py _enforce, respond.py _deny):
//   policy_denied    a policy said no                      -> a deny card
//   rtg_unavailable  the PDP failed: unreachable, timed out,
//                    or answered 401/5xx (an EXPIRED pasted
//                    Reva token lands here too)             -> "unavailable" fault
//   any other code   rtg_rejected, traceparent_missing,
//                    token_unavailable, config_error ...    -> "error" fault
// Reading every 403 as a deny showed an expired Reva token as "denied by
// policy" (seen live 2026-11-25, RTG: "API Key V2 token is expired").
// A 401, or a 403 with NO code, comes from the gateway itself, before the
// interceptor: every refusal by the interceptor has a code. The sign-in token is
// missing, expired or not one this gateway accepts, and Reva was never asked
// (an expired Cognito token got the 403, seen live 2026-12-30).
function gatewayRefusal(status, raw) {
  let err = {};
  try { err = (JSON.parse(raw) || {}).error || {}; } catch (_) { err = {}; }
  // On a JSON-RPC route error.code is a number and the cause is in error.data.
  const code = [err.code, (err.data || {}).code].find((c) => typeof c === "string") || "";
  const message = typeof err.message === "string" && err.message ? err.message
                                                                 : "authorization denied by policy";
  if (status === 401) {
    console.warn("[agent] gateway 401: sign-in token missing or expired");
    return { fault: "signin", text: "Your sign-in has expired, so this request was not sent. " +
                                     "Sign in again and retry." };
  }
  if (status === 403) {
    console.warn("[agent] gateway 403" + (code ? " code=" + code : " with no code: Reva was not asked"));
    if (!code) {
      return { fault: "signin", text: "AWS refused this request before Reva was asked, so nothing " +
               "was carried out. The sign-in has most likely expired. Sign out, sign in again " +
               "and retry." };
    }
    if (code === "rtg_unavailable") {
      return { fault: "unavailable", text: "The authorization service could not complete this " +
               "check, so the request was not carried out. If it keeps happening, the Reva " +
               "token you signed in with may have expired." };
    }
    if (code !== "policy_denied") {
      return { fault: "error", text: "This request could not be verified (" + code + "), " +
                                     "so it was not carried out." };
    }
    return { denied: true, text: message };
  }
  if (status >= 500 || status === 429) {
    console.warn("[agent] gateway " + status);
    return { fault: "unavailable", text: "The assistant could not be reached just now " +
                                         "(gateway " + status + "). Please try again." };
  }
  return null;
}

// Whichever transport this deployment uses: direct InvokeAgentRuntime when
// HS_SUPERVISOR_ARN is set, otherwise the gateway. The approval replay calls
// this rather than runtime.invokeSupervisor, which the runtimes' resource
// policy (gateway role only) refuses once the gateway is in front of them.
function invokeSupervisor(args) {
  return runtime.enabled() ? runtime.invokeSupervisor(args) : invokeViaGateway(args);
}

module.exports = { invokeAgent, invokeSupervisor };
