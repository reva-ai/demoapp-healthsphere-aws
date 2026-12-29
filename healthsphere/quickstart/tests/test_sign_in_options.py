"""The sign-in and approval settings, from the stack template to the app's config files.

Run from healthsphere/quickstart:  python3 -m unittest discover tests
Needs only Python and bash. No AWS call is made: `aws` is replaced by a stand-in.
"""
import json
import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
TEMPLATE = json.loads((HERE / "reva-agentcore-quickstart.json").read_text())
TENANT, API, WEB = (f"{n}{n}{n}{n}{n}{n}{n}{n}-2222-3333-4444-555555555555" for n in "123")
ENTRA = {"IdentityProvider": "entra", "EntraTenantId": TENANT, "EntraApiAppId": API, "EntraWebAppId": WEB}
NOTHING = object()


class Stack:
    """Works out just enough of the template to see what AWS would be sent."""

    def __init__(self, **params):
        self.p = {k: str(v.get("Default", "")) for k, v in TEMPLATE["Parameters"].items()}
        self.p.update({"AWS::Region": "us-east-1", **params})

    def cond(self, name):
        return self.val(TEMPLATE["Conditions"][name])

    def val(self, x):
        if isinstance(x, list):
            return [self.val(i) for i in x]
        if not isinstance(x, dict):
            return x
        if len(x) != 1:
            return {k: v for k, v in ((k, self.val(v)) for k, v in x.items()) if v is not NOTHING}
        (k, v), = x.items()
        if k == "Ref":
            return NOTHING if v == "AWS::NoValue" else self.p.get(v, f"<{v}>")
        if k == "Condition":
            return self.cond(v)
        if k == "Fn::Equals":
            a, b = self.val(v)
            return a == b
        if k == "Fn::Not":
            return not self.val(v)[0]
        if k == "Fn::And":
            return all(self.val(v))
        if k == "Fn::Or":
            return any(self.val(v))
        if k == "Fn::If":
            return self.val(v[1] if self.cond(v[0]) else v[2])
        if k == "Fn::Sub" and isinstance(v, str):
            return re.sub(r"\$\{([^}]+)\}", lambda m: self.p.get(m[1], f"<{m[1]}>"), v)
        return f"<{k}>" if k.startswith("Fn::") else {k: self.val(v)}

    def authorizer(self):
        """What the gateway function would send, from its real code."""
        props = self.val(TEMPLATE["Resources"]["AgentCoreGateway"]["Properties"])
        code = {}
        exec(TEMPLATE["Resources"]["AgentCoreGatewayFunction"]["Properties"]["Code"]["ZipFile"], code)
        return code["_gateway_kwargs"](props)["authorizerConfiguration"]["customJWTAuthorizer"]

    def user_claim(self):
        return self.val(TEMPLATE["Resources"]["InterceptorFunction"]["Properties"]
                        ["Environment"]["Variables"]["REVA_USER_CLAIM"])

    def refusals(self):
        out = []
        for rule in TEMPLATE["Rules"].values():
            if self.val(rule.get("RuleCondition", True)):
                out += [a["AssertDescription"] for a in rule["Assertions"] if not self.val(a["Assert"])]
        return out

    def outputs(self):
        return {k: self.val(v["Value"]) for k, v in TEMPLATE["Outputs"].items()
                if "Condition" not in v or self.cond(v["Condition"])}


class Template(unittest.TestCase):
    def test_cognito_is_the_default_and_unchanged(self):
        s = Stack()
        self.assertEqual(s.authorizer(), {
            "discoveryUrl": "https://cognito-idp.us-east-1.amazonaws.com/<CognitoUserPool>/.well-known/openid-configuration",
            "allowedClients": ["<CognitoAppClientHuman>", "<CognitoAppClientSupervisor>",
                               "<CognitoAppClientRecords>", "<CognitoAppClientAdmissions>"]})
        self.assertEqual(s.user_claim(), "sub")
        self.assertFalse([k for k in s.outputs() if k.startswith("Entra")])

    def test_entra_checks_the_audience_and_never_the_client(self):
        s = Stack(**ENTRA)
        self.assertEqual(s.authorizer(), {
            "discoveryUrl": f"https://login.microsoftonline.com/{TENANT}/v2.0/.well-known/openid-configuration",
            "allowedAudience": [API]})
        self.assertEqual(s.user_claim(), "oid")

    def test_an_explicit_claim_is_kept(self):
        self.assertEqual(Stack(**ENTRA, UserClaim="email").user_claim(), "email")
        self.assertEqual(Stack(UserClaim="email").user_claim(), "email")

    def test_entra_needs_its_ids(self):
        ok = {"RevaRtgToken": "t"}
        self.assertEqual(Stack(**ok).refusals(), [])
        self.assertEqual(Stack(**ok, **ENTRA).refusals(), [])
        for k in ("EntraTenantId", "EntraApiAppId", "EntraWebAppId"):
            self.assertEqual(Stack(**ok, **{**ENTRA, k: ""}).refusals(), [f"IdentityProvider is entra, so set {k}."])


class ConnectStack(unittest.TestCase):
    """connect-stack.sh against a stand-in for the AWS CLI."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        for d in ("bin", "app", "agents/env"):
            (self.root / d).mkdir(parents=True)
        (self.root / "app/run.sh").write_text("")
        (self.root / "app/.config.example").write_text((HERE.parent / "healthsphere/.config.example").read_text())
        fake = self.root / "bin/aws"
        fake.write_text(f'#!/usr/bin/env bash\ncase "$*" in *StackStatus*) echo CREATE_COMPLETE ;; '
                        f'*Outputs*) cat "{self.root}/outputs" ;; *) echo "unexpected: $*" >&2; exit 1 ;; esac\n')
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)

    def run_it(self, *args, drop=(), **params):
        outs = {k: v for k, v in Stack(**params).outputs().items() if k not in drop}
        (self.root / "outputs").write_text("".join(f"{k}\t{v}\n" for k, v in outs.items()))
        r = subprocess.run(["bash", str(HERE / "connect-stack.sh"), "--stack", "s", "--region", "us-east-1",
                            "--app-dir", str(self.root / "app"), "--agents-dir", str(self.root / "agents"), *args],
                           capture_output=True, text=True,
                           env={**os.environ, "PATH": f"{self.root}/bin:{os.environ['PATH']}"})
        return r

    def read(self, name):
        text = (self.root / name).read_text()
        return dict(line.split("=", 1) for line in text.splitlines() if re.match(r"[A-Z_]+=", line))

    def settings(self, *args, **kw):
        r = self.run_it(*args, **kw)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return self.read("app/.config"), self.read("agents/env/quickstart.env")

    def test_cognito(self):
        app, agents = self.settings()
        self.assertEqual((app["HS_IDP"], app["ENTRA_TENANT_ID"], app["COGNITO_CLIENT_ID"]),
                         ("cognito", "", "<CognitoAppClientHuman>"))
        self.assertEqual(agents["HS_HITL_TOOLS"], "sign_order")

    def test_a_stack_from_before_this_setting_is_cognito(self):
        app, _ = self.settings(drop=("IdentityProviderInUse", "UserClaimInUse"))
        self.assertEqual(app["HS_IDP"], "cognito")

    def test_entra_and_back(self):
        app, _ = self.settings(**ENTRA, EntraLoginDomain="contoso.test")
        self.assertEqual([app[k] for k in ("HS_IDP", "ENTRA_TENANT_ID", "ENTRA_CLIENT_ID", "ENTRA_API_APP_ID", "ENTRA_LOGIN_DOMAIN")],
                         ["entra", TENANT, WEB, API, "contoso.test"])
        app, _ = self.settings()
        self.assertEqual((app["HS_IDP"], app["ENTRA_CLIENT_ID"]), ("cognito", ""))

    def test_the_last_step_says_how_to_sign_in(self):
        self.assertIn("get-secret-value", self.run_it().stdout)
        entra = self.run_it(**ENTRA).stdout
        self.assertIn("Microsoft account", entra)
        self.assertNotIn("get-secret-value", entra)

    def test_who_asks_for_approval_is_kept_until_changed(self):
        self.assertEqual(self.settings()[1]["HS_HITL_TOOLS"], "sign_order")
        self.assertEqual(self.settings("--approvals", "reva")[1]["HS_HITL_TOOLS"], "")
        self.assertEqual(self.settings()[1]["HS_HITL_TOOLS"], "")
        self.assertEqual(self.settings("--approvals", "app")[1]["HS_HITL_TOOLS"], "sign_order")
        self.assertNotEqual(self.run_it("--approvals", "both").returncode, 0)


if __name__ == "__main__":
    unittest.main()
