const express = require("express");
const path = require("path");
const auth = require("./auth");
const { clinicianFor, censusFor, patientById } = require("./data");
const { invokeAgent, invokeSupervisor } = require("./agent");
const { newTraceId } = require("./trace");
const approvals = require("./approvals");
const slack = require("../integrations/slack");
const { resolveApprover } = require("./principals");
const runtime = require("./runtime");
const revaToken = require("./reva-token");

const router = express.Router();

// ---- Auth (Cognito PKCE) ----
// Step 1 (the Reva token, on /signin) before step 2 (Cognito).
router.get("/auth/login", revaToken.requireRevaTokenToSignIn, (req, res) => {
  const state = auth.randomState();
  const { verifier, challenge } = auth.pkce();
  req.session.hsOauth = { state, verifier };
  res.redirect(auth.authorizeUrl(state, challenge, req.query.hint));
});

// The profile picker. The product ask: "I don't want to keep pasting username and password
// in front of the customer" — so a demo starts by clicking a face, not typing.
//
// Clicking a profile sends login_hint, which prefills the email on Cognito's
// page. The password field is filled by the browser's saved credential; there
// is no Cognito parameter for a password and there should not be. Sign in once
// on the demo machine, let the browser save it, and thereafter it is one click
// then Sign in.
//
// This is NOT a shortcut around authentication. Cognito still authenticates and
// still issues the tokens — the app never asserts who it is acting for, which
// is the property the whole demo rests on.
const PROFILES = [
  { email: "emma.davis@healthsphere.com",     name: "Dr. Emma Davis",    role: "Attending Physician · Cardiology" },
  { email: "sarah.johnson@healthsphere.com",  name: "Dr. Sarah Johnson", role: "Attending Physician · Neurology" },
  { email: "david.brown@healthsphere.com",    name: "Dr. David Brown",   role: "Attending Physician · Orthopedics" },
  { email: "lily.armstrong@healthsphere.com", name: "Lily Armstrong",    role: "Registered Nurse" },
  { email: "james.porter@healthsphere.com",   name: "James Porter",      role: "Registered Nurse" },
];

router.get("/signin", (req, res) => {
  // Step 1 is the Reva token; step 2, this picker. Both on this page: the token
  // form is React (hs-reva.jsx, shared with the workspace), the picker stays
  // server-rendered. Shown as step 2 straight away when this session has a
  // token; otherwise step 1 first, which also re-submits a token this browser
  // remembered without asking.
  const reva = revaToken.status(req);
  const askFirst = reva.required && !reva.connected;
  // Embedded for the token step. `<` escaped so the JSON cannot close the tag.
  const revaJson = JSON.stringify(reva).replace(/</g, "\\u003c");
  const cards = PROFILES.map((p) => `
      <a class="pick" href="/healthsphere/auth/login?hint=${encodeURIComponent(p.email)}">
        <span class="pick-n">${p.name}</span>
        <span class="pick-r">${p.role}</span>
        <span class="pick-e">${p.email}</span>
      </a>`).join("");
  // Links the workspace's own stylesheet rather than restating its colours, so
  // the picker cannot drift from the app it opens into. Only layout is added
  // here; every colour, border and radius comes from healthsphere.css.
  res.type("html").send(`<!doctype html>
<meta charset="utf-8"><title>HealthSphere — sign in</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="stylesheet" href="/healthsphere.css">
<style>
  body{background:var(--surface-2);display:grid;place-items:center;min-height:100vh;margin:0}
  .signin{width:min(760px,92vw);padding:40px 0;text-align:center}
  .signin .brand{justify-content:center;font-size:23px;color:var(--ink);margin-bottom:6px}
  .signin .brand .mark{width:26px;height:26px;border-radius:7px}
  .signin .brand small{color:var(--muted);font-weight:500}
  .signin .lede{color:var(--muted);font-size:14px;margin:0 0 30px}
  .picks{display:grid;grid-template-columns:repeat(auto-fit,minmax(214px,1fr));gap:12px}
  .pick{display:flex;flex-direction:column;gap:3px;padding:16px 17px;text-decoration:none;
    background:var(--surface);border:1px solid var(--line);border-radius:8px;
    box-shadow:0 1px 2px rgba(15,23,42,.06);text-align:left;transition:.14s}
  .pick:hover{border-color:var(--primary);box-shadow:0 2px 10px rgba(14,116,144,.13);
    transform:translateY(-1px)}
  .pick-n{font-weight:650;color:var(--text);font-size:15px}
  .pick-r{font-size:12.5px;color:var(--muted)}
  .pick-e{font-family:var(--mono);font-size:11px;color:var(--line-strong);margin-top:4px}
  .step{display:inline-block;font-size:11px;font-weight:600;letter-spacing:.06em;text-transform:uppercase;
    color:var(--primary);background:var(--primary-tint);border-radius:999px;padding:3px 10px;margin-bottom:14px}
  .signin .rv-card{margin:0 auto;text-align:left}
  .signin .rv-top .brand{font-size:15px;margin:0;justify-content:flex-start}
  .signin .rv-top .brand .mark{width:22px;height:22px;border-radius:6px}
  .rv-conn{display:inline-flex;align-items:center;gap:8px;margin:-14px 0 22px;padding:6px 12px;font-size:12.5px;
    color:#166534;background:#f0fdf4;border:1px solid #bbf7d0;border-radius:999px}
  .rv-conn .rv-fp{color:#15803d}
  .rv-wait{color:var(--muted);font-size:14px;padding:40px 0}
</style>
<div class="signin">
  <div id="rv-step1"></div>
  <div id="rv-step2"${askFirst ? " hidden" : ""}>
    ${reva.required ? '<span class="step">Step 2 of 2 · Choose a clinician</span>' : ""}
    <div class="brand"><span class="mark"></span>HealthSphere<small>Clinical Workspace</small></div>
    <p class="lede">Choose a clinician to sign in as</p>
    ${reva.required ? `<div class="rv-conn"><span class="rv-dot"></span>Reva policy store connected
      <span class="rv-fp" id="rv-fp">••••${reva.fingerprint}</span>
      <button type="button" class="rv-link" id="rv-change">Change</button></div>` : ""}
    <div class="picks">${cards}</div>
  </div>
</div>
${reva.required ? `<script>window.__HS_REVA__ = ${revaJson};</script>
<script src="https://unpkg.com/react@18.3.1/umd/react.development.js" integrity="sha384-hD6/rw4ppMLGNu3tX5cjIb+uRZ7UkRJ6BPkLpg4hAu/6onKUg4lLsHAs9EBPT82L" crossorigin="anonymous"></script>
<script src="https://unpkg.com/react-dom@18.3.1/umd/react-dom.development.js" integrity="sha384-u6aeetuaXnQ38mYT8rp6sbXaQe3NL9t+IBXmnYxwkUI2Hw4bsp2Wvmx4yRQF1uAm" crossorigin="anonymous"></script>
<script src="https://unpkg.com/@babel/standalone@7.29.0/babel.min.js" integrity="sha384-m08KidiNqLdpJqLq95G/LEi8Qvjl/xUYll3QILypMoQ65QorJ9Lvtp2RXYGBFj1y" crossorigin="anonymous"></script>
<script type="text/babel" src="/healthsphere/hs-reva.jsx"></script>
<script type="text/babel" src="/healthsphere/hs-signin.jsx"></script>` : ""}`);
});
router.get("/auth/callback", async (req, res) => {
  try {
    const { code, state } = req.query;
    const saved = req.session.hsOauth;
    if (!code || !state || !saved || state !== saved.state) {
      return res.status(400).send("Invalid sign-in response. <a href='/healthsphere'>Return</a>");
    }
    const tokens = await auth.exchangeCode(code, saved.verifier);
    const claims = await auth.verifyIdToken(tokens.id_token);
    req.session.hsUser = auth.userFromClaims(claims);
    req.session.hsTokens = { accessToken: tokens.access_token, idToken: tokens.id_token };
    delete req.session.hsOauth;
    res.redirect("/healthsphere");
  } catch (e) {
    res.status(500).send(`Sign-in failed: ${e.message}`);
  }
});
router.post("/auth/logout", (req, res) => {
  req.session.hsUser = null;
  req.session.hsTokens = null;
  req.session.hsReva = null;      // the clinician's Reva runtime token goes with them
  res.json({ logoutUrl: auth.logoutUrl() });
});

// ---- Guards (page redirects; api returns 401) ----
const pageGuard = (req, res, next) => (req.session.hsUser ? next() : res.redirect("/healthsphere/signin"));
const apiGuard = (req, res, next) => (req.session.hsUser ? next() : res.status(401).json({ error: "not_authenticated" }));

// ---- Clinical API (custom-app operations only; nothing audited here) ----
router.get("/api/me", apiGuard, (req, res) => {
  const u = req.session.hsUser;
  // demoExplainDenies: the assistant's deny card names the store policy that
  // fired, from a table transcribed out of the store. DEMO_EXPLAIN_DENIES=0
  // turns that panel off and leaves only what the agent actually reported.
  res.json({ ...u, clinician: clinicianFor(u.email),
             demoExplainDenies: process.env.DEMO_EXPLAIN_DENIES !== "0",
             // Whether this session has connected a Reva policy store token,
             // and the non-secret facts the Connect step shows. Never the token.
             reva: revaToken.status(req) });
});
// The Reva runtime token: step 1 of sign-in, status, disconnect.
revaToken.register(router);
router.get("/api/patients", apiGuard, (req, res) => res.json(censusFor(req.session.hsUser)));
router.get("/api/patients/:id", apiGuard, (req, res) => {
  const p = patientById(req.params.id);
  if (!p) return res.status(404).json({ error: "not_found", message: "No patient with that id." });
  res.json(p);
});
router.post("/api/agent/ask", apiGuard, revaToken.requireRevaToken, async (req, res) => {
  const user = req.session.hsUser;
  const traceId = newTraceId();
  const { prompt, patientId, chatId, chatStartedAt, turn, sessionMessages } = req.body || {};
  // When a chart is open, pass the patient id as context so the agent can look it up.
  const fullPrompt = patientId ? (prompt || "") + "\n\n[Patient in context: " + patientId + "]" : (prompt || "");
  const _c = (typeof clinicianFor === "function") ? clinicianFor(user.email) : {};
  const actor = { email: user.email || "", name: (_c && _c.name) || user.name || user.email || "", role: user.persona || "" };
  const result = await invokeAgent({
    user, traceId, prompt: fullPrompt, actor,
    // The chat this message belongs to. One chat is one runtime session, so
    // consecutive turns are recognisably the same conversation downstream.
    chatId, chatStartedAt, turn, sessionMessages,
    bearer: req.session.hsTokens && req.session.hsTokens.accessToken, // user's Cognito token → gateway inbound
    // The ID token, not the access token, for the PDP. Cognito access tokens
    // carry token_use:"access" and no user claims; ID tokens carry the claims
    // an authorization service expects to identify a principal.
    idToken: req.session.hsTokens && req.session.hsTokens.idToken,
    // This clinician's Reva runtime token. Every hop of the turn authorizes
    // with it (agents: common/reva_token_ctx.py). "" in REVA_TOKEN_SOURCE=config.
    revaToken: revaToken.sessionToken(req),
  });
  // A gated action came back pending. Raise the approval, post it to Slack,
  // and tell the browser to wait — nothing has been executed.
  if (result.pending) {
    const rec = approvals.create({
      action: result.pending.action,
      arguments: result.pending.arguments,
      requester: (user && user.sub) || "",
      requesterName: actor.name || actor.email,
      sessionId: result.pending.session_id,
      prompt: fullPrompt,
      patientRef: patientId || (result.pending.arguments || {}).mrn || "",
      displayMessage: result.pending.display_message,
      approvalToken: result.pending.approval_token,
      approvalExpiresAt: result.pending.approval_expires_at,
      // Held so the replay runs as the requesting clinician. A Slack click has
      // no session of its own.
      bearer: req.session.hsTokens && req.session.hsTokens.accessToken,
      idToken: req.session.hsTokens && req.session.hsTokens.idToken,
      // And their Reva runtime token, for the same reason.
      revaToken: revaToken.sessionToken(req),
    });
    try {
      const ts = await slack.postApproval(rec);
      if (ts) approvals.setSlackTs(rec.approval_id, ts);
    } catch (e) {
      // Slack is one route to a decision, not the only one. The in-app queue
      // still works, so a Slack outage degrades rather than blocks.
      console.warn("[approvals] slack post failed: " + e.message);
    }
    return res.json({
      traceId, ok: true, stub: false,
      status: "pending_approval",
      approval_id: rec.approval_id,
      reply: rec.display_message,
    });
  }

  var reply = (result.ok && result.text)
    ? result.text
    : (result.stub ? "The assistant isn't connected yet." : "I couldn't complete that just now. Please try again.");
  // One line per user message: the chat (thread), the message (trace) and how
  // it ended. The agents print a [corr] line per hop with the same thread and
  // trace, so the BFF log and CloudWatch join on them.
  console.log("[corr] thread=" + (result.sessionId || "-") + " trace=" + (result.traceId || traceId) +
              " user=" + (user.email || "-") + " turn=" + (Number(turn) || 1) +
              " outcome=" + (!result.ok ? "error" : result.denied ? "deny" : (result.fault || "allow")));
  // Forward the policy-deny flag so the assistant can render a refusal as a
  // refusal. Named explicitly, like every other field here: this object is the
  // app<->browser contract and it drops what it does not name.
  res.json({ traceId, stub: result.stub, ok: result.ok, reply: reply,
             denied: result.denied === true,
             // WHICH hop was refused, and a fault that is not a refusal. The
             // assistant maps `deny.resource` onto the store's forbids.
             deny: result.denied === true ? (result.deny || null) : null,
             fault: result.fault || "",
             // What session history should record as this turn's answer, when
             // that is not the reply (set only with a fault). The assistant
             // records it instead of `reply` — see hs-app.jsx, turnsRef.
             historyMessage: result.historyMessage || "",
             // What the agents did: each hop with how it ended, and any LabIQ
             // block a tool returned, marked. The "What the agent did" panel.
             steps: Array.isArray(result.steps) ? result.steps : [],
             // Whose turn this was, from the session this request carried.
             ranAs: user.email || "" });
});


/* Record a verdict and, if approved, replay the original request with it.
 *
 * Shared by the in-app route and the Slack receiver so the two cannot drift —
 * maker-checker, idempotency and the replay all have to behave identically
 * whichever way the decision arrives.
 */
async function decideAndResume({ approvalId, verdict, approverPrincipal,
                                 approverDisplay, note, bearer, idToken, revaToken: revaTok, user }) {
  const d = approvals.decide({ approvalId, verdict, approverPrincipal, approverDisplay, note });
  if (!d.ok) {
    const codes = { not_found: 404, self_approval: 403, unknown_approver: 403,
                    already_decided: 409, expired: 410, bad_verdict: 400 };
    return { ok: false, error: d.error, code: codes[d.error] || 400, rec: d.rec };
  }
  const rec = d.rec;

  // Update the Slack card so the buttons cannot be clicked again and the
  // channel shows the outcome.
  try { await slack.resolveMessage(rec); }
  catch (e) { console.warn("[approvals] slack update failed: " + e.message); }

  // Replay on the SAME session, with the verdict attached. On a rejection this
  // still goes to the agent: the forbid policy is what refuses it, so the
  // denial is a real authorization decision in the log rather than the app
  // quietly declining to call.
  try {
    // agent.invokeSupervisor: direct runtime OR gateway, whichever this app
    // is configured for -- not runtime.invokeSupervisor, which the runtime
    // lock (gateway role only) refuses in gateway mode.
    const replay = await invokeSupervisor({
      user: user || { sub: rec.requester },
      traceId: null,
      sessionId: rec.session_id,
      prompt: rec.prompt,
      actor: { name: rec.requester_name },
      // The requester's tokens, not the approver's: the action is carried out
      // on behalf of the clinician who asked for it.
      bearer: rec.bearer || bearer,
      idToken: rec.id_token || idToken,
      // The requester's Reva token too: their store, their credential. The
      // approver's is only a fallback for a record created before it was held.
      revaToken: rec.reva_token || revaTok || "",
      hitl: approvals.hitlFor(rec),
    });
    // The replay's OUTCOME as well as its text. A rejection is replayed so the
    // forbid policy refuses it for real; without the outcome the browser only
    // ever saw "Not approved" and could not show that the policy fired.
    console.log("[corr] thread=" + (replay.sessionId || rec.session_id || "-") +
                " trace=" + (replay.traceId || "-") + " user=" + (rec.requester_name || "-") +
                " outcome=" + (!replay.ok ? "error" : replay.denied ? "deny" : (replay.fault || "allow")) +
                " replay=" + (rec.status || "-"));
    approvals.setResult(rec.approval_id, replay.text || "", {
      denied: replay.denied === true,
      deny: replay.denied === true ? (replay.deny || null) : null,
      fault: replay.fault || "",
      traceId: replay.traceId || "",
      steps: Array.isArray(replay.steps) ? replay.steps : [],
    });
  } catch (e) {
    console.warn("[approvals] replay failed: " + e.message);
    approvals.setResult(rec.approval_id,
      "The decision was recorded but the action could not be completed. Please retry.");
  }
  return { ok: true, rec: approvals.get(rec.approval_id) };
}

// ---- Approvals ----

// The queue a clinician may act on. Their own requests are excluded — the
// approver must not be the requester.
router.get("/api/approvals", apiGuard, (req, res) => {
  res.json(approvals.listFor(req.session.hsUser.sub).map(approvals.publicView));
});

// Single record, for the chat card to poll while it waits.
router.get("/api/approvals/:id", apiGuard, (req, res) => {
  const rec = approvals.get(req.params.id);
  if (!rec) return res.status(404).json({ error: "not_found" });
  res.json(approvals.publicView(rec));
});

// Record a verdict in-app, then replay the original request with it attached.
router.post("/api/approvals/:id/decide", apiGuard, async (req, res) => {
  const u = req.session.hsUser;
  const { verdict, note } = req.body || {};
  const out = await decideAndResume({
    approvalId: req.params.id,
    verdict,
    approverPrincipal: u.sub,
    approverDisplay: (clinicianFor(u.email) || {}).name || u.email,
    note,
    bearer: req.session.hsTokens && req.session.hsTokens.accessToken,
    idToken: req.session.hsTokens && req.session.hsTokens.idToken,
    revaToken: revaToken.sessionToken(req),
  });
  if (!out.ok) return res.status(out.code || 400).json({ error: out.error });
  res.json(approvals.publicView(out.rec));
});


// ---- Slack interactivity ----
//
// Mounted with a RAW body parser in server.js, before the global express.json.
// The signature is an HMAC over the raw bytes; once JSON middleware has parsed
// and discarded them, the HMAC can never be reproduced and every request would
// fail verification for a reason that looks like a bad secret.
//
// Slack expects a reply within 3 seconds, so this acknowledges immediately and
// does the decision and replay afterwards.
router.post("/slack/interactivity", async (req, res) => {
  const raw = Buffer.isBuffer(req.body) ? req.body.toString("utf8") : String(req.body || "");
  const ok = slack.verifySignature({
    rawBody: raw,
    timestamp: req.get("x-slack-request-timestamp"),
    signature: req.get("x-slack-signature"),
  });
  if (!ok) {
    console.warn("[slack] signature verification failed");
    return res.status(401).send("bad signature");
  }

  let payload;
  try {
    const params = new URLSearchParams(raw);
    payload = JSON.parse(params.get("payload") || "{}");
  } catch (e) {
    return res.status(400).send("bad payload");
  }

  const action = (payload.actions || [])[0] || {};
  const approvalId = action.value;
  const verdict = action.action_id === "approval_approve" ? "approve"
                : action.action_id === "approval_reject" ? "reject" : null;
  if (!approvalId || !verdict) return res.status(200).send();

  // Acknowledge first. Everything below runs after Slack has its 200.
  res.status(200).send();

  try {
    // A Slack identity is not an identity the PDP knows. Resolve it to the
    // Cognito sub, and refuse if it cannot be resolved — an approver we cannot
    // attribute is not an approver.
    const email = await slack.emailForUser(payload.user && payload.user.id);
    const who = email ? await resolveApprover(email) : null;
    const sub = who && who.sub;
    if (!sub) {
      console.warn("[slack] unmappable approver: " + ((payload.user || {}).id || "?")
        + " email=" + (email || "none"));
      await slack.postRefusal(payload.user && payload.user.id, "unknown_approver");
      return;
    }
    const out = await decideAndResume({
      approvalId, verdict,
      approverPrincipal: sub,
      // The clinician the decision is attributed to, not the Slack username —
      // the audit trail records that sub, and the channel must say the same.
      approverDisplay: (clinicianFor(who.email) || {}).name || who.email,
      note: null,
    });
    if (!out.ok) {
      console.warn("[slack] decision refused: " + out.error);
      await slack.postRefusal(payload.user && payload.user.id, out.error);
    }
  } catch (e) {
    console.warn("[slack] interactivity failed: " + e.message);
  }
});

// ---- App shell (guarded page) ----
router.get("/", pageGuard, (_req, res) =>
  res.sendFile(path.join(__dirname, "../../dashboard/healthsphere.html")));

module.exports = router;
