// Sign-in with Cognito (the default) and with Microsoft Entra ID. Run: npm test
const { test } = require("node:test");
const assert = require("node:assert");

const COGNITO = {
  COGNITO_ISSUER: "https://cognito-idp.us-east-1.amazonaws.com/pool", COGNITO_DOMAIN: "https://login.test",
  COGNITO_CLIENT_ID: "human", COGNITO_REDIRECT_URI: "http://localhost:8500/healthsphere/auth/callback",
};
const ENTRA = {
  ...COGNITO, HS_IDP: "entra", ENTRA_TENANT_ID: "tenant", ENTRA_CLIENT_ID: "web", ENTRA_API_APP_ID: "api",
  ENTRA_LOGIN_DOMAIN: "contoso.test", HS_POST_LOGOUT: "http://localhost:8500/healthsphere/signin",
};

function load(file, env) {
  for (const k of Object.keys(process.env)) if (/^(HS_|ENTRA_|COGNITO_|SLACK_)/.test(k)) delete process.env[k];
  Object.assign(process.env, env);
  const path = require.resolve(`../src/healthsphere/${file}`);
  delete require.cache[path];
  return require(path);
}
const params = (url) => new URL(url).searchParams;

for (const env of [COGNITO, { ...COGNITO, HS_IDP: "" }, { ...COGNITO, HS_IDP: "Cognito" }]) {
  test(`Cognito with HS_IDP=${env.HS_IDP ?? "(unset)"}`, () => {
    const auth = load("auth", env);
    const url = auth.authorizeUrl("s", "c", "emma.davis@healthsphere.com");
    assert.ok(url.startsWith("https://login.test/oauth2/authorize?"));
    assert.equal(params(url).get("client_id"), "human");
    assert.equal(params(url).get("login_hint"), "emma.davis@healthsphere.com");
    assert.ok(auth.logoutUrl().startsWith("https://login.test/logout?"));
    const u = auth.userFromClaims({ sub: "S", oid: "O", email: "emma.davis@healthsphere.com", "cognito:groups": ["doctors"], roles: ["nurses"] });
    assert.deepEqual([u.sub, u.email, u.persona], ["S", "emma.davis@healthsphere.com", "physician"]);
  });
}

test("Entra asks for a token for the gateway, not for Microsoft Graph", () => {
  const url = load("auth", ENTRA).authorizeUrl("s", "c", "emma.davis@healthsphere.com");
  assert.ok(url.startsWith("https://login.microsoftonline.com/tenant/oauth2/v2.0/authorize?"));
  assert.equal(params(url).get("client_id"), "web");
  assert.ok(params(url).get("scope").split(" ").includes("api://api/access_as_user"));
  assert.equal(params(url).get("code_challenge_method"), "S256");
  assert.equal(params(url).get("login_hint"), "emma.davis@contoso.test");
});

test("Entra identifies people by oid and takes their role from app roles", () => {
  const u = load("auth", ENTRA).userFromClaims({ sub: "S", oid: "O", preferred_username: "Emma.Davis@contoso.test", roles: ["doctors"] });
  assert.deepEqual([u.sub, u.email, u.name, u.persona], ["O", "emma.davis@healthsphere.com", "Emma Davis", "physician"]);
});

test("a wrong or incomplete setting stops the app and says what is missing", () => {
  assert.throws(() => load("auth", { ...COGNITO, HS_IDP: "entre" }), /HS_IDP=entre is not one of/);
  assert.throws(() => load("auth", { ...ENTRA, ENTRA_API_APP_ID: "" }), /ENTRA_API_APP_ID/);
});

test("Slack approvers get their Entra object id, or are refused", async () => {
  const map = "a@corp.test=emma.davis@healthsphere.com:OID-1, b@corp.test=david.brown@healthsphere.com";
  const { resolveApprover } = load("principals", { ...ENTRA, SLACK_APPROVER_MAP: map });
  assert.deepEqual(await resolveApprover("A@corp.test"), { sub: "oid-1", email: "emma.davis@healthsphere.com" });
  assert.equal(await resolveApprover("b@corp.test"), null);
  assert.equal(await resolveApprover("c@corp.test"), null);
});
