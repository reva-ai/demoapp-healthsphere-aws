// Approvals: what the app keeps, what it hands out, and what it sends back. Run: npm test
const { test } = require("node:test");
const assert = require("node:assert");
delete process.env.HS_HITL_MAKER_CHECKER;
const approvals = require("../src/healthsphere/approvals");

const create = (extra) => approvals.create({
  action: "sign_order", arguments: { order_id: "ORD-1" }, requester: "u1", requesterName: "Emma",
  sessionId: "s1", prompt: "sign it", displayMessage: "Sign?", bearer: "B", idToken: "I", revaToken: "R",
  approvalToken: "TOK", ...extra,
});
const decide = (rec, verdict) => approvals.decide({ approvalId: rec.approval_id, verdict, approverPrincipal: "u2", approverDisplay: "David" });

test("no token ever leaves the server", () => {
  const seen = JSON.stringify(approvals.publicView(create()));
  for (const secret of ["TOK", "bearer", "id_token", "reva_token", "approval_token"]) assert.ok(!seen.includes(secret), secret);
});

test("only an approval releases Reva's token, for the exact call that was shown", () => {
  const yes = approvals.hitlFor(decide(create(), "approve").rec);
  assert.deepEqual([yes.status, yes.approval_token, yes.action, yes.arguments], ["approved", "TOK", "sign_order", { order_id: "ORD-1" }]);
  const no = approvals.hitlFor(decide(create(), "reject").rec);
  assert.deepEqual([no.status, no.approval_token, no.action], ["rejected", "", "sign_order"]);
});

test("an approval is never open for longer than Reva's token", () => {
  const soon = new Date(Date.now() + 60000).toISOString();
  assert.equal(create({ approvalExpiresAt: soon }).expires_at, soon);
  const late = new Date(Date.now() + 9e8).toISOString();
  assert.ok(create({ approvalExpiresAt: late }).expires_at < late);
  assert.ok(Date.parse(create({ approvalExpiresAt: "nonsense" }).expires_at) > Date.now());
});

test("the first decision wins", () => {
  const rec = create();
  assert.ok(decide(rec, "reject").ok);
  assert.equal(decide(rec, "approve").error, "already_decided");
});
