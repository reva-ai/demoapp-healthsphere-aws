// OIDC sign-in, Cognito or Microsoft Entra ID (authorization-code + PKCE, public client — no secret).
const crypto = require("node:crypto");

const cfg = {
  issuer: process.env.COGNITO_ISSUER || "",
  domain: process.env.COGNITO_DOMAIN || "",
  clientId: process.env.COGNITO_CLIENT_ID || "",
  redirectUri: process.env.COGNITO_REDIRECT_URI || "",
  scopes: (process.env.COGNITO_SCOPES || "openid email").split(/\s+/),
  // Sign-out lands on the clinician picker, so the demo loops straight back to
  // "choose who to be" instead of a dead end.
  //
  // This value must EXACTLY match a registered sign-out URL on the app client —
  // Cognito compares the whole string, and a mismatch renders as a bare
  // "Invalid request" that names nothing. It was previously unregistered
  // entirely, which is why sign-out failed.
  postLogout: process.env.HS_POST_LOGOUT
    || "",
};

// HS_IDP picks the identity provider: cognito (default) or entra. Anything else
// stops the app, because a typo would otherwise sign people in with the wrong one.
const idp = String(process.env.HS_IDP || "cognito").trim().toLowerCase();
if (idp !== "cognito" && idp !== "entra") throw new Error(`HS_IDP=${idp} is not one of: cognito, entra`);

// Microsoft Entra ID, only with HS_IDP=entra:
//   ENTRA_TENANT_ID     directory (tenant) id
//   ENTRA_CLIENT_ID     the sign-in app, a public client (no secret, PKCE)
//   ENTRA_API_APP_ID    the API app the gateway accepts as the token's audience
//   ENTRA_LOGIN_DOMAIN  domain of the users' Entra sign-in names, for the picker
const entra = idp === "entra" ? {
  tenant: process.env.ENTRA_TENANT_ID || "",
  api: process.env.ENTRA_API_APP_ID || "",
  loginDomain: process.env.ENTRA_LOGIN_DOMAIN || "",
} : null;
const DEMO_DOMAIN = "healthsphere.com";
const endpoints = {
  authorize: `${cfg.domain}/oauth2/authorize`,
  token: `${cfg.domain}/oauth2/token`,
  jwks: `${cfg.issuer}/.well-known/jwks.json`,
};
if (entra) {
  const missing = ["ENTRA_TENANT_ID", "ENTRA_CLIENT_ID", "ENTRA_API_APP_ID"].filter((k) => !process.env[k]);
  if (missing.length) throw new Error(`HS_IDP=entra also needs ${missing.join(", ")}`);
  const base = `https://login.microsoftonline.com/${entra.tenant}`;
  cfg.issuer = `${base}/v2.0`;
  cfg.clientId = process.env.ENTRA_CLIENT_ID || "";
  // The API scope is what makes the access token one for the gateway. Without
  // it Entra issues a Microsoft Graph token, which the gateway refuses.
  cfg.scopes = ["openid", "profile", "email", `api://${entra.api}/access_as_user`];
  endpoints.authorize = `${base}/oauth2/v2.0/authorize`;
  endpoints.token = `${base}/oauth2/v2.0/token`;
  endpoints.jwks = `${base}/discovery/v2.0/keys`;
}

const b64url = (buf) => buf.toString("base64").replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

function pkce() {
  const verifier = b64url(crypto.randomBytes(32));
  const challenge = b64url(crypto.createHash("sha256").update(verifier).digest());
  return { verifier, challenge };
}
const randomState = () => b64url(crypto.randomBytes(16));

// loginHint prefills the email on Cognito's page, so a demo never involves
// typing an address in front of a customer. Cognito has no equivalent for the
// password — there is no parameter for it and there should not be — so the
// browser's saved credential is what fills that field. See the profile picker.
function authorizeUrl(state, challenge, loginHint) {
  const p = new URLSearchParams({
    response_type: "code", client_id: cfg.clientId, redirect_uri: cfg.redirectUri,
    scope: cfg.scopes.join(" "), state, code_challenge: challenge, code_challenge_method: "S256",
  });
  if (loginHint) {
    p.set("login_hint", entra && entra.loginDomain
      ? `${String(loginHint).split("@")[0]}@${entra.loginDomain}` : loginHint);
  }
  return `${endpoints.authorize}?${p.toString()}`;
}
function logoutUrl() {
  if (entra) {
    return `https://login.microsoftonline.com/${entra.tenant}/oauth2/v2.0/logout?` +
      new URLSearchParams({ post_logout_redirect_uri: cfg.postLogout }).toString();
  }
  const p = new URLSearchParams({ client_id: cfg.clientId, logout_uri: cfg.postLogout });
  return `${cfg.domain}/logout?${p.toString()}`;
}
async function exchangeCode(code, verifier) {
  const body = new URLSearchParams({
    grant_type: "authorization_code", client_id: cfg.clientId, code,
    redirect_uri: cfg.redirectUri, code_verifier: verifier, // PKCE — no client_secret
  });
  const res = await fetch(endpoints.token, {
    method: "POST", headers: { "content-type": "application/x-www-form-urlencoded" }, body,
  });
  if (!res.ok) throw new Error(`token exchange ${res.status}: ${await res.text()}`);
  return res.json();
}
async function verifyIdToken(idToken) {
  const jose = await import("jose"); // dynamic import — jose is ESM, reva-backend is CJS
  const jwks = jose.createRemoteJWKSet(new URL(endpoints.jwks));
  const { payload } = await jose.jwtVerify(idToken, jwks, { issuer: cfg.issuer, audience: cfg.clientId });
  return payload;
}
function personaFromGroups(groups) {
  const g = (groups || []).map((x) => String(x).toLowerCase());
  if (g.includes("doctors")) return "physician";
  if (g.includes("nurses")) return "nurse";
  if (g.includes("patients")) return "patient";
  return "patient";
}
function titleFromEmail(email) {
  return String(email).split("@")[0].split(/[._]/).map((s) => s.charAt(0).toUpperCase() + s.slice(1)).join(" ");
}
function userFromClaims(payload) {
  if (entra) {
    // oid, not sub: Entra's sub differs per application, so the gateway's token
    // and this one would name two different people. App roles stand in for the
    // Cognito groups, and the demo's data is keyed by @healthsphere.com.
    const login = payload.preferred_username || payload.email || "";
    const groups = payload.roles || [];
    return {
      sub: payload.oid, email: login ? `${login.split("@")[0].toLowerCase()}@${DEMO_DOMAIN}` : "", groups,
      name: payload.name || (login ? titleFromEmail(login) : "User"),
      persona: personaFromGroups(groups),
    };
  }
  const groups = payload["cognito:groups"] || [];
  const email = payload.email || "";
  return {
    sub: payload.sub, email, groups,
    name: payload.name || (email ? titleFromEmail(email) : "User"),
    persona: personaFromGroups(groups),
  };
}

module.exports = { cfg, pkce, randomState, authorizeUrl, logoutUrl, exchangeCode, verifyIdToken, userFromClaims };
