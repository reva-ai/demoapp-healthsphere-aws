// What the app says when the gateway refuses a question. Run: npm test
const { test } = require("node:test");
const assert = require("node:assert");

process.env.GATEWAY_LIVE = "true";
process.env.GATEWAY_URL = "https://gateway.test";
delete process.env.HS_SUPERVISOR_ARN;
const { invokeSupervisor } = require("../src/healthsphere/agent");

async function ask(status, body) {
  global.fetch = async () => ({ status, ok: false, text: async () => body });
  return invokeSupervisor({ prompt: "Get me the record for MRN-1001.", user: { sub: "u" }, bearer: "t", sessionId: "s" });
}
const refusal = (error) => JSON.stringify({ error });

for (const [name, status, body] of [
  ["a 401", 401, ""],
  ["a 403 with no code", 403, JSON.stringify({ message: "Forbidden" })],
  ["a 403 with only a number", 403, refusal({ code: -32002, message: "Authorization error" })],
  ["a 403 that isn't JSON", 403, "Forbidden"],
]) {
  test(`${name} is about the sign-in, not a policy`, async () => {
    const r = await ask(status, body);
    assert.equal(r.fault, "signin");
    assert.equal(r.denied, false);
    assert.equal(r.deny, null);
    assert.match(r.text, /sign in again/i);
    assert.doesNotMatch(r.text, /policy/i);
  });
}

for (const [name, error] of [
  ["policy_denied", { code: "policy_denied", message: "Blocked." }],
  ["policy_denied on a JSON-RPC route", { code: -32001, message: "Blocked.", data: { code: "policy_denied" } }],
]) {
  test(`${name} is still a refusal by policy`, async () => {
    const r = await ask(403, refusal(error));
    assert.equal(r.denied, true);
    assert.equal(r.fault, "");
    assert.equal(r.deny.reason, "Blocked.");
  });
}

test("Reva's other refusals keep their own messages", async () => {
  assert.equal((await ask(403, refusal({ code: "rtg_unavailable" }))).fault, "unavailable");
  assert.equal((await ask(403, refusal({ code: "rtg_rejected" }))).fault, "error");
});
