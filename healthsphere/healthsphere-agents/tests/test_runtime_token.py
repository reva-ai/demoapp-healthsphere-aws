"""The per-clinician Reva runtime token (REVA_TOKEN_SOURCE=browser).

Pins down:
  * every PDP call of an invocation authorizes with THAT invocation's token —
    the direct evaluation, and the SDK's own enrich / validate builders
  * two concurrent invocations never see each other's token, across tasks and
    the threadpool LangChain runs tools on
  * no token is a credentials fault, never the runtime's RTG_AUTH_TOKEN, and a
    thread that lost the context sends nothing rather than a stale token
  * the entrypoint scopes the payload's token to the invocation
  * the supervisor forwards it to a sub-agent and to its loopback MCP sidecar,
    and the sidecar scopes it to the tools/call
  * REVA_TOKEN_SOURCE=config is the old behaviour, unchanged

Run from healthsphere-agents:  python -m pytest tests/   (no network)
"""
import asyncio
import json
import os
import threading

for k, v in {"RTG_URL": "https://pdp.test", "POLICYSTORE_ID": "store-test",
             "HS_AUTHZ_MODE": "sdk",
             "HS_RECORDS_ARN": "arn:aws:bedrock-agentcore:us-west-2:111111111111:runtime/records_agent-TEST",
             "HS_ADMISSIONS_ARN": "arn:aws:bedrock-agentcore:us-west-2:111111111111:runtime/admissions_agent-TEST",
             }.items():
    os.environ.setdefault(k, v)

import httpx  # noqa: E402
import pytest  # noqa: E402
from reva_ai.sdk.ai.adapters import core as sdk_core  # noqa: E402
from reva_ai.sdk.ai.auth import decorator as sdk_decorator  # noqa: E402
from reva_ai.sdk.ai.proxy import revaclient  # noqa: E402

from common import a2a, mcp_tools, request_state, reva, reva_patches, reva_token_ctx  # noqa: E402

reva_patches.apply()

TOK_A = "eyJhbGciOiJkaXIifQ..aaaa.bbbb.tokenA"
TOK_B = "eyJhbGciOiJkaXIifQ..cccc.dddd.tokenB"


@pytest.fixture(autouse=True)
def _browser(monkeypatch):
    monkeypatch.setenv("REVA_TOKEN_SOURCE", "browser")
    # A runtime token that must NEVER be used in browser mode.
    monkeypatch.setenv("RTG_AUTH_TOKEN", "runtime-wide-token")
    request_state.begin(principal="emma-sub", session_id="s" * 40, turn=1)


def _with_token(tok, fn):
    h = reva_token_ctx.set_token(tok)
    try:
        return fn()
    finally:
        reva_token_ctx.reset(h)


# ---- the token itself ------------------------------------------------------

@pytest.mark.parametrize("raw, want", [
    ("  Bearer abc.def.ghi ", "abc.def.ghi"),
    ("abc\r\nX-Evil: 1", ""),
    ("x" * (reva_token_ctx.MAX_LEN + 1), ""),
    (None, ""),
])
def test_clean(raw, want):
    assert reva_token_ctx.clean(raw) == want


def test_browser_mode_never_reads_the_runtime_token():
    assert _with_token("", reva_token_ctx.current) == ""
    assert _with_token(TOK_A, reva_token_ctx.current) == TOK_A


def test_a_thread_without_the_context_sends_nothing():
    """No fallback to the last invocation's token: it may be someone else's."""
    seen = []
    h = reva_token_ctx.set_token(TOK_A)
    try:
        t = threading.Thread(target=lambda: seen.append(reva_token_ctx.current()))
        t.start(); t.join()
    finally:
        reva_token_ctx.reset(h)
    assert seen == [""]


def test_config_mode_is_the_runtime_token(monkeypatch):
    monkeypatch.setenv("REVA_TOKEN_SOURCE", "config")
    assert _with_token(TOK_A, reva_token_ctx.current) == "runtime-wide-token"


def test_browser_mode_is_enabled_without_a_runtime_token(monkeypatch):
    monkeypatch.delenv("RTG_AUTH_TOKEN")
    assert reva.enabled()          # so a missing token is a FAULT, not "RTG disabled"
    monkeypatch.setenv("REVA_TOKEN_SOURCE", "config")
    assert not reva.enabled()


# ---- the SDK patch ---------------------------------------------------------

@pytest.mark.parametrize("mod", [revaclient, sdk_decorator])
def test_sdk_helper_uses_the_invocation_token(mod):
    h = {"Authorization": "Bearer user-jwt", "X-API-Token": "spoofed",
         reva_token_ctx.HEADER: TOK_A}
    out = _with_token(TOK_A, lambda: mod._apply_rtg_auth_token_header(h))
    assert out["X-API-Token"] == TOK_A
    assert reva_token_ctx.HEADER not in out
    assert out["Authorization"] == "Bearer user-jwt"


@pytest.mark.parametrize("mod", [revaclient, sdk_decorator])
def test_sdk_helper_sends_nothing_without_a_token(mod):
    out = _with_token("", lambda: mod._apply_rtg_auth_token_header({"X-API-Token": "spoofed"}))
    assert not any(k.lower() == "x-api-token" for k in out)


@pytest.mark.parametrize("mod", [revaclient, sdk_decorator])
def test_sdk_helper_config_mode_is_the_original(mod, monkeypatch):
    monkeypatch.setenv("REVA_TOKEN_SOURCE", "config")
    out = _with_token(TOK_A, lambda: mod._apply_rtg_auth_token_header({}))
    assert out["X-API-Token"] == "runtime-wide-token"


def test_adapter_pdp_headers_use_the_invocation_token():
    out = _with_token(TOK_A, lambda: sdk_core._build_pdp_eval_headers({"X-API-Token": "spoofed"}))
    assert out["X-API-Token"] == TOK_A and out["policyStoreId"] == "store-test"


def test_patch_is_idempotent():
    before = revaclient._apply_rtg_auth_token_header
    reva_patches.apply()
    assert revaclient._apply_rtg_auth_token_header is before


def test_sdk_validation_request_carries_the_invocation_token():
    def build():
        _url, headers, _body = sdk_decorator._prepare_pdp_token_validation_request(
            {"Authorization": "Bearer user-jwt"}, {"name": "invokeAgent"},
            "clinical_orders_agent_new", "Agent")
        return headers
    assert _with_token(TOK_A, build)["X-API-Token"] == TOK_A


class _FakeClient:
    seen: list = []

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def post(self, url, headers=None, content=None, **k):
        _FakeClient.seen.append(dict(headers or {}))
        return httpx.Response(200, json={"decision": True, "token": "txn-token"},
                              request=httpx.Request("POST", url))


def test_concurrent_invocations_enrich_with_their_own_tokens(monkeypatch):
    monkeypatch.setattr(revaclient.httpx, "Client", _FakeClient)
    _FakeClient.seen = []

    def enrich():
        revaclient.pdp_token_enrichment(
            headers={"Authorization": "Bearer user-jwt"},
            subject_name="clinical_orders_agent_new", subject_type="Agent",
            endpoint_type="Agent", url="https://records.test", body={"message": "labs"})
        return reva_token_ctx.current()

    async def clinician(tok):
        h = reva_token_ctx.set_token(tok)
        try:
            await asyncio.sleep(0)
            return await asyncio.to_thread(enrich)
        finally:
            reva_token_ctx.reset(h)

    async def both():
        return await asyncio.gather(clinician(TOK_A), clinician(TOK_B),
                                    clinician(TOK_A), clinician(TOK_B))

    assert asyncio.run(both()) == [TOK_A, TOK_B, TOK_A, TOK_B]
    assert sorted(h["X-API-Token"] for h in _FakeClient.seen) == sorted([TOK_A, TOK_B] * 2)


# ---- the direct evaluation -------------------------------------------------

def test_direct_evaluation_sends_the_invocation_token(monkeypatch):
    seen = {}

    def fake_post(url, content=None, headers=None, timeout=None):
        seen.update(headers)
        return httpx.Response(200, json={"decision": True}, request=httpx.Request("POST", url))
    monkeypatch.setattr(reva.httpx, "post", fake_post)
    _with_token(TOK_A, lambda: reva._evaluate({"session": {"id": "t1"}}))
    assert seen["authorization"] == f"Bearer {TOK_A}"


def test_direct_evaluation_without_a_token_is_a_credentials_fault(monkeypatch):
    def fake_post(*a, **k):
        raise AssertionError("the PDP must not be asked with no credential")
    monkeypatch.setattr(reva.httpx, "post", fake_post)
    with pytest.raises(reva.CredentialRejected):
        _with_token("", lambda: reva._evaluate({}))


def test_credentials_sentence_points_at_the_runtime_token():
    msg = reva.entry_fault_message(reva.CredentialRejected("x"), "I can't act on this request")
    assert "credentials" in msg and "runtime token" in msg and "not a policy decision" in msg


# ---- the entrypoint --------------------------------------------------------

def test_entrypoint_scopes_the_payload_token(monkeypatch):
    import main
    seen = []

    async def fake_invoke(payload, context):
        seen.append(reva_token_ctx.current())
        return {"output": {"message": "ok"}}
    monkeypatch.setattr(main, "_invoke", fake_invoke)

    async def run():
        await main.invoke({"reva_token": f"Bearer {TOK_A}", "input": {"prompt": "hi"}}, None)
        await main.invoke({"reva_token": TOK_B, "input": {"prompt": "hi"}}, None)
        return reva_token_ctx.current()      # reset afterwards
    assert asyncio.run(run()) == ""
    assert seen == [TOK_A, TOK_B]


# ---- forwarding: sub-agent and MCP sidecar ---------------------------------

class _CapturingAgentCore:
    def __init__(self):
        self.payloads = []

    def invoke_agent_runtime(self, **kw):
        import io
        self.payloads.append(json.loads(kw["payload"]))
        return {"response": io.BytesIO(json.dumps({"output": {"message": "ok"}}).encode()),
                "contentType": "application/json"}


def test_sub_agent_gets_the_same_token(monkeypatch):
    fake = _CapturingAgentCore()
    monkeypatch.setattr(a2a, "_agentcore", lambda: fake)
    _with_token(TOK_A, lambda: a2a.invoke_agent(
        os.environ["HS_RECORDS_ARN"], "labs for MRN-1004", "s" * 40))
    assert fake.payloads[0]["reva_token"] == TOK_A


def test_sub_agent_gets_no_token_in_config_mode(monkeypatch):
    monkeypatch.setenv("REVA_TOKEN_SOURCE", "config")
    fake = _CapturingAgentCore()
    monkeypatch.setattr(a2a, "_agentcore", lambda: fake)
    _with_token(TOK_A, lambda: a2a.invoke_agent(
        os.environ["HS_RECORDS_ARN"], "labs", "s" * 40))
    assert fake.payloads[0]["reva_token"] == ""


@pytest.mark.parametrize("url, sent", [
    ("http://127.0.0.1:8081/mcp", True),
    ("https://mcp.example.com/mcp", True),
    ("http://mcp.example.com/mcp", False),
])
def test_forward_only_over_loopback_or_tls(url, sent):
    out = _with_token(TOK_A, lambda: reva_token_ctx.forward_headers(url))
    assert (out == {reva_token_ctx.HEADER: TOK_A}) is sent


def test_sdk_tool_hop_forwards_the_token_to_the_sidecar(monkeypatch):
    captured = {}

    async def fake_mcp(**kw):
        captured.update(kw)
        return {"content": [{"type": "text", "text": "Hb 13.1"}]}
    monkeypatch.setattr(revaclient.proxy, "mcp", fake_mcp)
    tool = next(t for t in mcp_tools.mcp_tools_for("records") if t.name == "get_lab_results")

    async def run():
        h = reva_token_ctx.set_token(TOK_A)
        try:
            return await tool.coroutine(mrn="MRN-1004")
        finally:
            reva_token_ctx.reset(h)
    asyncio.run(run())
    assert captured["headers"][reva_token_ctx.HEADER] == TOK_A
    assert captured["connection_headers"][reva_token_ctx.HEADER] == TOK_A


def test_sidecar_scopes_the_forwarded_token_to_the_call():
    from mcp.server.lowlevel.server import request_ctx
    from mcp_server.server import tag_authz_refusals

    class _Req:
        headers = {reva_token_ctx.HEADER: TOK_B}

    class _RC:
        request = _Req()

    @tag_authz_refusals
    def tool():
        return reva_token_ctx.current()

    handle = request_ctx.set(_RC())
    try:
        assert tool() == TOK_B
    finally:
        request_ctx.reset(handle)
    assert _with_token("", tool) == ""      # no request, no token


# --- Gateway mode (HS_GATEWAY_URL): the interceptor decides every hop, so the
# clinician's token must ride on each gateway call as X-Reva-Runtime-Token. ---

class _Resp:
    status_code = 200

    def raise_for_status(self):
        pass

    def json(self):
        return {"output": {"message": "ok"}}


def _gateway_agent_headers(monkeypatch, tok):
    seen = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        seen.update(headers or {})
        return _Resp()

    monkeypatch.setattr(a2a, "HS_GATEWAY_URL", "https://gw.test")
    monkeypatch.setattr(a2a.httpx, "post", fake_post)
    # A real prompt: _via_gateway refuses to send an empty one (it would put the
    # body's tokens into the RTG decision log), and without one this helper
    # would see no headers at all -- making the "not in" tests pass vacuously.
    _with_token(tok, lambda: a2a._via_gateway(
        "records", {"input": {"prompt": "labs for MRN-1003"}, "thread_id": "t1"}, "", ""))
    assert seen, "_via_gateway did not call the gateway"
    return seen


def test_gateway_agent_hop_forwards_the_turns_token(monkeypatch):
    assert _gateway_agent_headers(monkeypatch, TOK_A)[reva_token_ctx.HEADER] == TOK_A


def test_gateway_agent_hop_sends_no_token_when_none_is_set(monkeypatch):
    assert reva_token_ctx.HEADER not in _gateway_agent_headers(monkeypatch, "")


def test_gateway_agent_hop_config_mode_never_sends_the_runtime_token(monkeypatch):
    monkeypatch.setenv("REVA_TOKEN_SOURCE", "config")
    assert reva_token_ctx.HEADER not in _gateway_agent_headers(monkeypatch, TOK_A)


def test_gateway_tool_hop_forwards_the_turns_token():
    st = request_state.ctx()
    out = _with_token(TOK_B, lambda: mcp_tools._gateway_mcp_headers("records", st, "t1"))
    assert out[reva_token_ctx.HEADER] == TOK_B


def test_gateway_tool_hop_omits_the_header_without_a_token(monkeypatch):
    st = request_state.ctx()
    assert reva_token_ctx.HEADER not in _with_token(
        "", lambda: mcp_tools._gateway_mcp_headers("records", st, "t1"))
    monkeypatch.setenv("REVA_TOKEN_SOURCE", "config")
    assert reva_token_ctx.HEADER not in _with_token(
        TOK_B, lambda: mcp_tools._gateway_mcp_headers("records", st, "t1"))
