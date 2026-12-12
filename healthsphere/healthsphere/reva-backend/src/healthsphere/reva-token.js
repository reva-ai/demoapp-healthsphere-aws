/* The clinician's Reva runtime token — the policy store's "OAuth Token".
 *
 * REVA_TOKEN_SOURCE=browser (default): there is no Reva token anywhere in this
 * app's config or on the AgentCore runtimes. Step 1 of sign-in, BEFORE choosing
 * a clinician: the store's runtime token is pasted on /healthsphere/signin,
 * checked here, held in this browser's session (httpOnly cookie, memory store)
 * — which the Cognito sign-in then continues, as nothing regenerates it — and
 * sent with every supervisor invocation as `reva_token`. /auth/login refuses to
 * start without one. The agents authorize that invocation
 * with it and nothing else (healthsphere-agents/common/reva_token_ctx.py).
 *
 * REVA_TOKEN_SOURCE=config: the old way. The runtimes carry RTG_AUTH_TOKEN, and
 * nothing here is asked for or sent. Must match how the agents were deployed.
 *
 * Never: returned by an endpoint (the status carries a 4-character
 * fingerprint), logged, put in a URL, or written to disk. An approval record
 * holds a copy for the replay, server-side only (approvals.HELD_SECRETS). The
 * browser keeps its own copy only so a re-login does not ask again
 * (dashboard/healthsphere/hs-app.jsx, RevaTokenStore).
 */

const TOKEN_PER_REQUEST =
  String(process.env.REVA_TOKEN_SOURCE || "browser").trim().toLowerCase() !== "config";

// A compact JWS (3 segments) or JWE (5, the second empty for "dir"). Bounded by
// the SDK's 6 KB PDP header budget, with room to spare.
const MAX_LEN = 8192;
const TOKEN_SHAPE = /^[A-Za-z0-9_\-+/=]+(\.[A-Za-z0-9_\-+/=]*){2,4}$/;

// Per session, so this endpoint cannot be used to test tokens at speed.
const PUT_LIMIT = 10;
const PUT_WINDOW_MS = 60_000;

function tokenRequired() {
  return TOKEN_PER_REQUEST;
}

/* The bare token, or an error a clinician can act on. Never echoes the input. */
function cleanToken(raw) {
  if (typeof raw !== "string") return { error: "Paste the OAuth Token from your policy store." };
  let tok = raw.trim().replace(/^bearer\s+/i, "").trim();
  if (!tok) return { error: "Paste the OAuth Token from your policy store." };
  if (/[\r\n\0]/.test(tok)) return { error: "That token contains line breaks. Copy it again as one line." };
  if (tok.length > MAX_LEN) return { error: "That is longer than an OAuth Token. Check that you copied only the token." };
  if (!TOKEN_SHAPE.test(tok)) {
    return { error: "That doesn't look like an OAuth Token. It should be one long string of letters, digits and dots." };
  }
  return { token: tok };
}

/* The token to send with this clinician's invocation, or "" (config / none). */
function sessionToken(req) {
  const s = req.session && req.session.hsReva;
  return TOKEN_PER_REQUEST && s && s.value ? s.value : "";
}

/* What the browser may know — before sign-in too. Never the token itself. */
function status(req) {
  const s = (req.session && req.session.hsReva) || null;
  return {
    required: tokenRequired(),
    connected: !!(s && s.value),
    fingerprint: (s && s.fingerprint) || "",
    connectedAt: (s && s.connectedAt) || "",
  };
}

/* Step 1 before step 2: no Cognito sign-in starts until this browser session
 * has a token. Back to the sign-in page, which shows step 1. */
function requireRevaTokenToSignIn(req, res, next) {
  if (!tokenRequired() || sessionToken(req)) return next();
  res.redirect("/healthsphere/signin");
}

/* 428 for an agent call from a session with no token, when one is required.
 * Not 401: the clinician IS signed in, and must not be sent back to Cognito. */
function requireRevaToken(req, res, next) {
  if (tokenRequired() && !sessionToken(req)) {
    return res.status(428).json({
      error: "reva_token_required",
      message: "Connect your Reva policy store to use the Care Assistant.",
    });
  }
  next();
}

function rateLimited(req) {
  const now = Date.now();
  const w = req.session.hsRevaPuts;
  if (!w || now - w.start > PUT_WINDOW_MS) {
    req.session.hsRevaPuts = { start: now, n: 1 };
    return false;
  }
  w.n += 1;
  return w.n > PUT_LIMIT;
}

// No apiGuard on these: the token is step 1, before anyone has signed in. The
// session they write to is the one the Cognito sign-in then continues.
function register(router) {
  router.get("/api/reva/token", (req, res) => {
    res.set("Cache-Control", "no-store");
    res.json(status(req));
  });

  router.put("/api/reva/token", (req, res) => {
    res.set("Cache-Control", "no-store");
    // JSON only. A cross-site form cannot send application/json without a CORS
    // preflight, so this also closes the CSRF route.
    if (!req.is("application/json")) return res.status(415).json({ error: "Send the token as JSON." });
    if (rateLimited(req)) return res.status(429).json({ error: "Too many attempts. Wait a minute and try again." });
    const { token, error } = cleanToken(req.body && req.body.token);
    if (!token) return res.status(400).json({ error });
    req.session.hsReva = { value: token, fingerprint: token.slice(-4), connectedAt: new Date().toISOString() };
    // Length only: not even the fingerprint goes to a log.
    const who = req.session.hsUser && req.session.hsUser.sub;
    console.log("[reva-token] connected " + (who ? "for " + who : "before sign-in") +
                " (" + token.length + " chars)");
    res.json(status(req));
  });

  router.delete("/api/reva/token", (req, res) => {
    res.set("Cache-Control", "no-store");
    req.session.hsReva = null;
    res.json(status(req));
  });
}

module.exports = { register, requireRevaToken, requireRevaTokenToSignIn, sessionToken, status,
                   tokenRequired, cleanToken };
