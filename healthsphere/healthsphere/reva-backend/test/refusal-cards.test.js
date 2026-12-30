// The card that explains a refusal has to match the policies in healthsphere/POLICIES.md. Run: npm test
const { test } = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const page = fs.readFileSync(path.join(__dirname, "../dashboard/healthsphere/hs-app.jsx"), "utf8");
const policies = fs.readFileSync(path.join(__dirname, "../../../POLICIES.md"), "utf8");
const cut = (from, to) => page.slice(page.indexOf(from), page.indexOf(to, page.indexOf(from)));
const { HS_POLICIES, HS_GUARDRAILS, hsMatch } = vm.runInNewContext(
  cut("const HS_POLICIES", "const HS_GENERIC_REASONS") + cut("function hsMatch", "// The scripted panel") +
  "({ HS_POLICIES, HS_GUARDRAILS, hsMatch })");

const EMMA = "emma.davis@healthsphere.com", LILY = "lily.armstrong@healthsphere.com";
const tool = (name) => "healthsphere-mcp_new/" + name;
const card = (deny, email, prompt) => (hsMatch(HS_POLICIES, deny, email, prompt) || {}).name || "";

test("every refusal the demo sets up gets the right explanation", () => {
  const lily = "Get me the patient record details for MRN-1001.";
  assert.match(card({ resource: tool("get_patient") }, LILY, lily), /assigned patients/);
  assert.match(card({ resource: tool("get_lab_results") }, LILY, lily), /assigned patients/);
  assert.match(card({ resource: "records_agent_new" }, LILY, lily), /assigned patients/);
  assert.match(card({ resource: tool("get_lab_results") }, EMMA, "Get the lab results for patient MRN-1003"), /records_agent_new/);
  const sign = { resource: tool("sign_order") };
  assert.match(card({ ...sign, hitl: "rejected" }, LILY, "MRN-1004"), /sign_order/);
  assert.match(card({ ...sign, hitl: "approved" }, LILY, "MRN-1003"), /Separation of duties/);
  assert.equal(hsMatch(HS_GUARDRAILS, { resource: tool("place_order") }, EMMA, "MRN-1004").name, "Intent drift");
});

test("a refusal no policy names gets no explanation", () => {
  assert.equal(card({ resource: tool("get_patient") }, EMMA, "MRN-1001"), "");
  assert.equal(card({ resource: "records_agent_new" }, EMMA, "MRN-1001"), "");
});

test("each card names a policy in POLICIES.md that covers its resource", () => {
  for (const rule of HS_POLICIES) {
    const start = policies.indexOf("`" + rule.name + "`");
    assert.ok(start > 0, rule.name);
    const text = policies.slice(start, policies.indexOf("\n### ", start));
    assert.ok(text.includes(`::"${rule.resource}"`), `${rule.name} doesn't cover ${rule.resource}`);
  }
});
