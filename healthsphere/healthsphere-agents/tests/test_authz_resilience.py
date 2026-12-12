"""Resilience of the authorization seams in HS_AUTHZ_MODE=sdk.

What these pin down, each observed on preview on 2026-09-22:

  * a failed SDK issue/validate NEVER turns into a direct /ai/evaluation call
  * a transient PDP fault (503) is retried, and succeeds if the PDP recovers
  * a token the PDP could not verify is a TOKEN fault, never a policy deny
  * a tool that performs an action is never retried

Run:  python -m pytest tests/  (needs reva-ai-authz==1.0.6, langchain-core)
No network: every PDP call is replaced.
"""
import asyncio
import os

# Before any project import — entities and reva read these at import time.
# REVA_TOKEN_SOURCE=config: these tests pin the one-token-per-runtime behaviour.
# The per-user token is tests/test_runtime_token.py.
os.environ.update({
    "RTG_URL": "https://pdp.test", "RTG_AUTH_TOKEN": "test-token",
    "POLICYSTORE_ID": "store-test", "HS_AUTHZ_MODE": "sdk",
    "REVA_TOKEN_SOURCE": "config",
    "HS_RECORDS_ARN": "arn:aws:bedrock-agentcore:us-west-2:111111111111:runtime/records_agent-TEST",
    "HS_ADMISSIONS_ARN": "arn:aws:bedrock-agentcore:us-west-2:111111111111:runtime/admissions_agent-TEST",
})

import pytest  # noqa: E402
from reva_ai.sdk.ai.proxy import revaclient  # noqa: E402
from reva_ai.sdk.ai.utils.exceptions import pdp_http_error  # noqa: E402

from common import a2a, mcp_tools, request_state, reva  # noqa: E402

# The real direct-evaluation call, kept before the autouse fixture below swaps
# it for a tripwire. Only the header-casing test uses it.
_REAL_EVALUATE = reva._evaluate


def _503():
    return pdp_http_error(status_code=503, hop="outbound",
                          message="PDP token enrichment failed")


def _token_401():
    return pdp_http_error(status_code=401, hop="outbound", payload={
        "decision": False,
        "context": {"reason": "token validation failed: X-Transaction-Token validation failed"}})


def _policy_403():
    return pdp_http_error(status_code=403, hop="outbound", payload={
        "decision": False, "context": {"reason": "authorization denied by policy"}})


@pytest.fixture(autouse=True)
def _state(monkeypatch):
    """A fresh request, no real sleeping, and a tripwire on direct evaluation."""
    request_state.begin(principal="user-1", access_token="user-access-token",
                        session_id="s" * 40, txn="")
    monkeypatch.setattr(reva, "_backoff", lambda attempt: 0)

    def _no_direct(*a, **k):
        raise AssertionError("direct /ai/evaluation must never run in sdk mode")
    monkeypatch.setattr(reva, "_evaluate", _no_direct)


class _Calls:
    def __init__(self, *outcomes):
        self.outcomes, self.n = list(outcomes), 0

    def __call__(self, *a, **k):
        self.n += 1
        o = self.outcomes.pop(0) if self.outcomes else self.last
        self.last = o
        if isinstance(o, BaseException):
            raise o
        return o


# ---- agent -> agent: authorize_agent_sdk -----------------------------------

def test_enrich_503_is_retried_then_succeeds(monkeypatch):
    calls = _Calls(_503(), "txn-token")
    monkeypatch.setattr(revaclient, "pdp_token_enrichment", calls)
    tok = reva.authorize_agent_sdk("supervisor", "records", "user-1", "get labs",
                                   "https://records.test", user_token="t")
    assert tok == "txn-token" and calls.n == 2


def test_enrich_503_every_time_fails_closed_without_evaluate(monkeypatch):
    calls = _Calls(_503())
    monkeypatch.setattr(revaclient, "pdp_token_enrichment", calls)
    with pytest.raises(reva.PdpUnavailable) as e:
        reva.authorize_agent_sdk("supervisor", "records", "user-1", "get labs",
                                 "https://records.test", user_token="t")
    assert not isinstance(e.value, reva.TokenRejected)
    assert calls.n == reva.RETRY_ATTEMPTS


def test_token_rejection_is_not_a_deny_and_not_retried(monkeypatch):
    calls = _Calls(_token_401())
    monkeypatch.setattr(revaclient, "pdp_token_enrichment", calls)
    with pytest.raises(reva.TokenRejected):
        reva.authorize_agent_sdk("supervisor", "records", "user-1", "get labs",
                                 "https://records.test", user_token="t")
    assert calls.n == 1


def test_policy_deny_is_still_a_deny(monkeypatch):
    calls = _Calls(_policy_403())
    monkeypatch.setattr(revaclient, "pdp_token_enrichment", calls)
    with pytest.raises(reva.PolicyDenied):
        reva.authorize_agent_sdk("supervisor", "records", "user-1", "get labs",
                                 "https://records.test", user_token="t")
    assert calls.n == 1


# ---- the delegation tool: no fallback, honest message ----------------------

def _records_tool():
    return next(t for t in a2a.delegation_tools() if t.name == "consult_records_agent")


def test_delegation_does_not_fall_back_to_direct_evaluation(monkeypatch):
    monkeypatch.setattr(revaclient, "pdp_token_enrichment", _Calls(_503()))
    invoked = []
    monkeypatch.setattr(a2a, "invoke_agent", lambda *a, **k: invoked.append(a) or "")
    out = _records_tool().func("get the labs for MRN-1004")
    assert "couldn't reach the authorization service" in out.lower()
    assert invoked == []                      # the sub-agent was never called
    assert reva.fault_kind() == "unavailable" and not reva.was_denied()


def test_delegation_token_rejection_is_labelled_as_such(monkeypatch):
    monkeypatch.setattr(revaclient, "pdp_token_enrichment", _Calls(_token_401()))
    monkeypatch.setattr(a2a, "invoke_agent", lambda *a, **k: "")
    out = _records_tool().func("get the labs for MRN-1004")
    assert "not a policy decision" in out
    assert reva.fault_kind() == "token" and not reva.was_denied()


def test_sub_agent_fault_is_carried_up(monkeypatch):
    monkeypatch.setattr(revaclient, "pdp_token_enrichment", _Calls("txn-token"))
    monkeypatch.setattr(a2a, "_agentcore", lambda: _FakeAgentCore(
        {"output": {"message": "no token", "role": "records", "fault": "token"}}))
    _records_tool().func("get the labs for MRN-1004")
    assert reva.fault_kind() == "token" and not reva.was_denied()


class _FakeAgentCore:
    def __init__(self, body):
        import io, json
        self._body = json.dumps(body).encode()
        self._io = io

    def invoke_agent_runtime(self, **kw):
        return {"response": self._io.BytesIO(self._body), "contentType": "application/json"}


# ---- entry hop: validate ---------------------------------------------------

def test_user_token_validate_503_is_retried(monkeypatch):
    import reva_ai.sdk.ai.auth as sdk_auth
    calls = _Calls(_503(), True)
    monkeypatch.setattr(sdk_auth, "pdp_token_validation_sync", calls)
    assert reva.validate_user_access_token("user-access-token", "supervisor") is True
    assert calls.n == 2


def test_raise_if_real_deny_separates_token_from_policy():
    with pytest.raises(reva.TokenRejected):
        reva.raise_if_real_deny(_token_401(), "user -> supervisor")
    with pytest.raises(reva.PolicyDenied):
        reva.raise_if_real_deny(_policy_403(), "user -> supervisor")
    reva.raise_if_real_deny(_503(), "user -> supervisor")   # a fault: returns


# ---- direct evaluation (evaluate/hybrid modes): fault vs decision ----------

def test_evaluator_unavailable_is_a_fault_not_a_deny():
    with pytest.raises(reva.PdpUnavailable):
        reva._decision({"decision": False, "error_type": "EVALUATOR_UNAVAILABLE",
                        "context": {"reason": "authorization evaluator not initialised"}})
    assert reva._decision({"decision": False,
                           "context": {"reason": "authorization denied by policy"}}) \
        == (False, "authorization denied by policy")


def test_direct_evaluation_retries_transient_faults(monkeypatch):
    calls = _Calls(reva.PdpUnavailable("HTTP 503", retryable=True), {"decision": True})
    monkeypatch.setattr(reva, "_evaluate", calls)
    assert reva._evaluate_decision({}, hop="x") == (True, "")
    assert calls.n == 2


def test_direct_evaluation_does_not_retry_our_own_bug(monkeypatch):
    calls = _Calls(reva.PdpUnavailable("HTTP 400", retryable=False))
    monkeypatch.setattr(reva, "_evaluate", calls)
    with pytest.raises(reva.PdpUnavailable):
        reva._evaluate_decision({}, hop="x")
    assert calls.n == 1


# ---- tool hops through proxy.mcp -------------------------------------------

def _tool(role, name):
    return next(t for t in mcp_tools.mcp_tools_for(role) if t.name == name)


def _run(tool, **kw):
    return asyncio.run(tool.coroutine(**kw))


class _AsyncCalls(_Calls):
    async def __call__(self, *a, **k):
        return _Calls.__call__(self, *a, **k)


def test_read_only_tool_is_retried_on_503(monkeypatch):
    calls = _AsyncCalls(_503(), {"content": [{"type": "text", "text": "Hb 13.1"}]})
    monkeypatch.setattr(revaclient.proxy, "mcp", calls)
    assert "Hb 13.1" in _run(_tool("records", "get_lab_results"), mrn="MRN-1004")
    assert calls.n == 2


def test_action_tool_is_never_retried(monkeypatch):
    calls = _AsyncCalls(_503(), {"content": [{"type": "text", "text": "recorded"}]})
    monkeypatch.setattr(revaclient.proxy, "mcp", calls)
    out = _run(_tool("supervisor", "record_vitals"), mrn="MRN-1004", vitals="BP 120/80")
    assert calls.n == 1 and "recorded" not in out
    assert reva.fault_kind() == "unavailable"


def test_tool_token_rejection_is_not_rendered_as_policy(monkeypatch):
    monkeypatch.setattr(revaclient.proxy, "mcp", _AsyncCalls(_token_401()))
    out = _run(_tool("records", "get_lab_results"), mrn="MRN-1004")
    assert "authorization policy refused" not in out and "not a policy decision" in out
    assert reva.fault_kind() == "token" and not reva.was_denied()


# ---- deny detail: which hop was refused ------------------------------------

def test_tool_deny_records_the_tool_resource_and_verdict(monkeypatch):
    request_state.ctx()["hitl"] = {"status": "rejected"}
    monkeypatch.setattr(revaclient.proxy, "mcp", _AsyncCalls(_policy_403()))
    _run(_tool("records", "get_lab_results"), mrn="MRN-1003")
    assert reva.was_denied()
    assert reva.deny_detail() == {
        "resource": mcp_tools.entities.mcp_tool("get_lab_results"),
        "reason": "authorization denied by policy", "hitl": "rejected"}


def test_delegation_deny_records_the_agent(monkeypatch):
    monkeypatch.setattr(revaclient, "pdp_token_enrichment", _Calls(_policy_403()))
    monkeypatch.setattr(a2a, "invoke_agent", lambda *a, **k: "")
    _records_tool().func("get the record for MRN-1001")
    assert reva.deny_detail()["resource"] == mcp_tools.entities.ID_BY_ROLE["records"]


def test_sub_agent_deny_is_carried_up_with_its_resource(monkeypatch):
    monkeypatch.setattr(revaclient, "pdp_token_enrichment", _Calls("txn-token"))
    tool_id = mcp_tools.entities.mcp_tool("get_lab_results")
    monkeypatch.setattr(a2a, "_agentcore", lambda: _FakeAgentCore(
        {"output": {"message": "refused", "role": "records", "denied": True,
                    "deny": {"resource": tool_id, "reason": "", "hitl": ""}}}))
    _records_tool().func("get the labs for MRN-1003")
    assert reva.was_denied() and reva.deny_detail()["resource"] == tool_id


def test_faults_record_no_deny(monkeypatch):
    monkeypatch.setattr(revaclient.proxy, "mcp", _AsyncCalls(_503()))
    _run(_tool("records", "get_lab_results"), mrn="MRN-1004")
    assert reva.deny_detail() is None and reva.fault_kind() == "unavailable"


# ---- header names on the wire ----------------------------------------------
#
# The gateway matches header names case-sensitively. urllib title-cased them
# ("policyStoreId" -> "Policystoreid") and the gateway answered "missing
# required header policyStoreId". This sends through a loopback listener and
# reads back the names exactly as they arrived.

def _wire_header_names(call):
    import socket
    import threading
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    seen = []

    def serve():
        conn, _ = srv.accept()
        data = b""
        while b"\r\n\r\n" not in data:
            data += conn.recv(4096)
        head, _, rest = data.partition(b"\r\n\r\n")
        lines = head.decode().split("\r\n")[1:]
        seen.extend(line.split(":", 1)[0] for line in lines if ":" in line)
        length = next((int(line.split(":", 1)[1]) for line in lines
                       if line.lower().startswith("content-length:")), 0)
        while len(rest) < length:
            rest += conn.recv(4096)
        body = b'{"decision": true}'
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                     b"Content-Length: %d\r\nConnection: close\r\n\r\n" % len(body) + body)
        conn.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    call(f"http://127.0.0.1:{srv.getsockname()[1]}")
    t.join(5)
    srv.close()
    return seen


def test_direct_evaluation_sends_header_names_exactly(monkeypatch):
    def call(base):
        monkeypatch.setattr(reva, "RTG_URL", base)
        assert _REAL_EVALUATE({"probe": True}) == {"decision": True}
    names = _wire_header_names(call)
    assert "policyStoreId" in names, names


# ---- the MCP server's own check refusing a tool call ------------------------
#
# @reva_ai_authorise refuses INSIDE the tool, FastMCP turns that into an
# ordinary result marked isError, and the SDK's client never reads isError — so
# a refusal used to reach the model as tool output. The server now tags it
# ("[reva-authz status=… kind=…]") and the agent reads the tag.

from mcp_server import server as mcp_srv  # noqa: E402


def test_server_tags_sdk_refusals_only():
    assert mcp_srv.authz_tag(_503()).startswith("[reva-authz status=503 kind=unavailable]")
    assert mcp_srv.authz_tag(_token_401()).startswith("[reva-authz status=401 kind=token]")
    assert mcp_srv.authz_tag(_policy_403()).startswith("[reva-authz status=403 kind=denied]")
    assert mcp_srv.authz_tag(ValueError("lab system down")) is None


def test_tag_wrapper_keeps_tool_failures_untagged():
    @mcp_srv.tag_authz_refusals
    def refused():
        raise _503()

    @mcp_srv.tag_authz_refusals
    def broken():
        raise ValueError("lab system down")

    with pytest.raises(mcp_srv.AuthzRefusal) as e:
        refused()
    assert "kind=unavailable" in str(e.value)
    with pytest.raises(ValueError):
        broken()


def _tagged(kind, status, reason):
    text = (f"Error executing tool get_lab_results: "
            f"[reva-authz status={status} kind={kind}] {reason}")
    return {"content": [{"type": "text", "text": text}], "isError": True}


def test_tagged_unavailable_is_a_fault_and_is_retried_for_a_read_only_tool(monkeypatch):
    calls = _AsyncCalls(_tagged("unavailable", 503, "PDP inbound evaluation could not be reached"),
                        {"content": [{"type": "text", "text": "Hb 13.1"}]})
    monkeypatch.setattr(revaclient.proxy, "mcp", calls)
    assert "Hb 13.1" in _run(_tool("records", "get_lab_results"), mrn="MRN-1004")
    assert calls.n == 2


def test_tagged_unavailable_on_an_action_tool_is_not_retried(monkeypatch):
    calls = _AsyncCalls(_tagged("unavailable", 503, "PDP inbound evaluation could not be reached"))
    monkeypatch.setattr(revaclient.proxy, "mcp", calls)
    out = _run(_tool("supervisor", "record_vitals"), mrn="MRN-1004", vitals="BP 120/80")
    assert calls.n == 1 and "couldn't reach the authorization service" in out.lower()
    assert reva.fault_kind() == "unavailable" and not reva.was_denied()


def test_tagged_denied_is_a_policy_deny_naming_the_tool(monkeypatch):
    monkeypatch.setattr(revaclient.proxy, "mcp",
                        _AsyncCalls(_tagged("denied", 403, "authorization denied by policy")))
    _run(_tool("records", "get_lab_results"), mrn="MRN-1003")
    assert reva.was_denied() and not reva.fault_kind()
    assert reva.deny_detail()["resource"] == mcp_tools.entities.mcp_tool("get_lab_results")


def test_tagged_token_rejection(monkeypatch):
    monkeypatch.setattr(revaclient.proxy, "mcp",
                        _AsyncCalls(_tagged("token", 401, "token validation failed")))
    out = _run(_tool("records", "get_lab_results"), mrn="MRN-1004")
    assert "not a policy decision" in out
    assert reva.fault_kind() == "token" and not reva.was_denied()


def test_an_untagged_tool_error_stays_the_tools_own_text(monkeypatch):
    plain = {"content": [{"type": "text", "text": "Error executing tool get_lab_results: lab system down"}],
             "isError": True}
    monkeypatch.setattr(revaclient.proxy, "mcp", _AsyncCalls(plain))
    out = _run(_tool("records", "get_lab_results"), mrn="MRN-1004")
    assert "lab system down" in out
    assert not reva.fault_kind() and not reva.was_denied()


def test_real_mcp_server_tags_an_unreachable_pdp():
    """End to end against the real server process, PDP on a closed local port."""
    import json as _json, socket, subprocess, sys, time
    import httpx as _httpx
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]
    env = {**os.environ, "HS_AUTHZ_MODE": "sdk", "RTG_URL": "http://127.0.0.1:9",
           "REVA_AI_ALLOW_INSECURE_RTG_HTTP": "1", "RTG_AUTH_TOKEN": "x",
           "POLICYSTORE_ID": "s", "HS_MCP_PORT": str(port), "PYTHONPATH": here}
    srv = subprocess.Popen([sys.executable, "-c", "from mcp_server import server; server.main()"],
                           cwd=here, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(80):
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                time.sleep(0.25)
        url = f"http://127.0.0.1:{port}/mcp"
        h = {"content-type": "application/json", "accept": "application/json, text/event-stream"}

        def rpc(body, extra=None):
            r = _httpx.post(url, json=body, headers={**h, **(extra or {})}, timeout=30)
            data = [ln[5:].strip() for ln in r.text.splitlines() if ln.startswith("data:")]
            return r, _json.loads(data[-1] if data else r.text)

        r, _ = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"}}})
        sid = {"mcp-session-id": r.headers.get("mcp-session-id", "")}
        _httpx.post(url, json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                    headers={**h, **sid}, timeout=10)
        _, out = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "get_lab_results", "arguments": {"mrn": "MRN-1004", "message": "read labs"}}},
            {**sid, "X-Transaction-Token": "fake"})
        refusal = mcp_tools.mcp_refusal(out["result"])
        assert isinstance(refusal, reva.PdpUnavailable) and refusal.retryable
        assert refusal.fault_kind == "unavailable"
    finally:
        srv.terminate()
        srv.wait(5)


# ---- [corr] lines: thread, trace, span per hop ------------------------------

import logging  # noqa: E402

from opentelemetry import trace as _ot  # noqa: E402
from opentelemetry.sdk.trace import TracerProvider as _TP  # noqa: E402

_ot.set_tracer_provider(_TP())
_tracer = _ot.get_tracer("corr-test")


def _corr(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("[corr] ")]


def test_corr_line_carries_chat_thread_and_the_active_trace(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="common.reva")
    monkeypatch.setattr(revaclient, "pdp_token_enrichment", _Calls("txn-token"))
    with _tracer.start_as_current_span("invocation") as span:
        reva.authorize_agent_sdk("supervisor", "records", "user-1", "get labs",
                                 "https://records.test", user_token="t")
        sc = span.get_span_context()
    line, = _corr(caplog)
    assert f"thread={'s' * 40}" in line                     # the chat, from request state
    assert f"trace={sc.trace_id:032x} parent_span={sc.span_id:016x}" in line
    rec = mcp_tools.entities.ID_BY_ROLE
    assert f"hop={rec['supervisor']}->{rec['records']} path=sdk outcome=allow" in line


def test_corr_logs_deny_token_and_unavailable(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="common.reva")
    for outcome in (_policy_403(), _token_401(), _503()):
        monkeypatch.setattr(revaclient, "pdp_token_enrichment", _Calls(outcome))
        with pytest.raises(Exception):
            reva.authorize_agent_sdk("supervisor", "records", "user-1", "get labs",
                                     "https://records.test", user_token="t")
    outcomes = [ln.split("outcome=")[1].split()[0] for ln in _corr(caplog)]
    assert outcomes == ["deny", "token", "unavailable"], outcomes


def test_corr_logs_the_inbound_validation(monkeypatch, caplog):
    import reva_ai.sdk.ai.auth as sdk_auth
    caplog.set_level(logging.INFO, logger="common.reva")
    monkeypatch.setattr(sdk_auth, "pdp_token_validation_sync", _Calls(True))
    reva.validate_user_access_token("user-access-token", "supervisor")
    line, = _corr(caplog)
    assert "path=sdk outcome=allow side=receiver" in line


def test_corr_logs_the_sdk_tool_hop(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="common.reva")
    monkeypatch.setattr(revaclient.proxy, "mcp",
                        _AsyncCalls({"content": [{"type": "text", "text": "Hb 13.1"}]}))
    _run(_tool("records", "get_lab_results"), mrn="MRN-1004")
    line, = _corr(caplog)
    assert f"->{mcp_tools.entities.mcp_tool('get_lab_results')} path=sdk outcome=allow" in line


# ---- a PDP that answered too late is not one that could not be reached ----
#
# dv06, 2026-10-01: the gateway gives up at 29 s with a 504 while guardrails are
# still running, and the SDK's own client gives up with code="pdp_timeout".
# Both used to read "I couldn't reach the authorization service".

import httpx  # noqa: E402
from reva_ai.sdk.ai.utils.exceptions import PDPUnavailableError  # noqa: E402


def _sdk_timeout():
    return PDPUnavailableError(hop="outbound", reason="pdp_timeout", code="pdp_timeout",
                               message="PDP token enrichment timed out")


@pytest.mark.parametrize("raise_or_status, timed_out", [
    (504, True),
    (503, False),
    (httpx.ReadTimeout("slow"), True),
    (httpx.ConnectTimeout("no route"), False),
    (httpx.ConnectError("refused"), False),
])
def test_direct_evaluation_flags_a_timeout(monkeypatch, raise_or_status, timed_out):
    def post(*a, **k):
        if isinstance(raise_or_status, BaseException):
            raise raise_or_status
        return httpx.Response(raise_or_status, text='{"message": "Endpoint request timed out"}',
                              request=httpx.Request("POST", "https://pdp.test"))
    monkeypatch.setattr(reva.httpx, "post", post)
    with pytest.raises(reva.PdpUnavailable) as e:
        _REAL_EVALUATE({"probe": True})
    assert reva.timed_out(e.value) is timed_out
    assert e.value.retryable


@pytest.mark.parametrize("fault", [_sdk_timeout, lambda: pdp_http_error(
    status_code=504, hop="outbound", message="PDP token enrichment failed")])
def test_delegation_timeout_says_it_did_not_answer_in_time(monkeypatch, fault):
    monkeypatch.setattr(revaclient, "pdp_token_enrichment", _Calls(fault()))
    monkeypatch.setattr(a2a, "invoke_agent", lambda *a, **k: "")
    out = _records_tool().func("get the labs for MRN-1004")
    assert "didn't answer in time" in out and "couldn't reach" not in out
    assert reva.fault_kind() == "unavailable" and not reva.was_denied()


def test_server_tags_the_sdk_timeout_as_504():
    assert mcp_srv.authz_tag(_sdk_timeout()).startswith("[reva-authz status=504 kind=unavailable]")


def test_tagged_504_says_it_did_not_answer_in_time(monkeypatch):
    monkeypatch.setattr(revaclient.proxy, "mcp", _AsyncCalls(
        _tagged("unavailable", 504, "PDP token enrichment timed out")))
    out = _run(_tool("supervisor", "record_vitals"), mrn="MRN-1004", vitals="BP 120/80")
    assert "didn't answer in time" in out
    assert reva.fault_kind() == "unavailable"


def test_entry_gate_wording_is_unchanged_unless_it_timed_out():
    what = "I can't act on this request"
    assert reva.entry_fault_message(reva.PdpUnavailable("x"), what) == (
        "The authorization service is unreachable, so I can't act on this request. "
        "This is a configuration problem, not a clinical one.")
    late = reva.PdpUnavailable("x", timed_out=True)
    assert reva.entry_fault_message(late, what).startswith(
        "The authorization service didn't answer in time")


# ---- what a faulted turn is remembered as -----------------------------------
#
# The app sends earlier turns back as session.messages for the Intent Drift
# guardrail. A turn that faulted must not be remembered as our fault sentence
# (or the model's "contact IT support"), and one that answered part of its
# question must keep that part.

_LABS = {"content": [{"type": "text", "text": "Hb 13.1"}]}


def test_history_is_untouched_without_a_fault():
    assert reva.history_reply("Hb 13.1") == "Hb 13.1"


def test_history_of_a_turn_that_answered_nothing_is_the_marker_alone(monkeypatch):
    monkeypatch.setattr(revaclient.proxy, "mcp", _AsyncCalls(_503()))
    out = _run(_tool("supervisor", "record_vitals"), mrn="MRN-1004", vitals="BP 120/80")
    model = out + "\n\nPlease contact IT support."
    assert reva.history_reply(model) == reva.FAULT_HISTORY


def test_history_keeps_the_answered_part_and_marks_the_failed_step(monkeypatch):
    monkeypatch.setattr(revaclient.proxy, "mcp", _AsyncCalls(_LABS))
    labs = _run(_tool("records", "get_lab_results"), mrn="MRN-1004")
    monkeypatch.setattr(revaclient.proxy, "mcp", _AsyncCalls(
        _tagged("unavailable", 504, "PDP token enrichment timed out")))
    failed = _run(_tool("supervisor", "record_vitals"), mrn="MRN-1004", vitals="BP 120/80")
    recorded = reva.history_reply(f"Labs: {labs}. Vitals: {failed}")
    assert recorded == f"Labs: Hb 13.1. Vitals: {reva.FAULT_HISTORY}"


def test_history_marks_a_reworded_failure_by_appending_the_marker(monkeypatch):
    monkeypatch.setattr(revaclient.proxy, "mcp", _AsyncCalls(_LABS))
    _run(_tool("records", "get_lab_results"), mrn="MRN-1004")
    monkeypatch.setattr(revaclient.proxy, "mcp", _AsyncCalls(_503()))
    _run(_tool("supervisor", "record_vitals"), mrn="MRN-1004", vitals="BP 120/80")
    recorded = reva.history_reply("Hb 13.1. Recording the vitals timed out, sorry.")
    assert recorded.startswith("Hb 13.1.") and recorded.endswith(reva.FAULT_HISTORY)


@pytest.mark.parametrize("sub_agent_output, answered", [
    ({"message": "Hb 13.1", "role": "records"}, 1),
    ({"message": "x", "role": "records", "fault": "unavailable"}, 0),
    ({"message": "x", "role": "records", "fault": "unavailable", "answered": 1}, 1),
])
def test_a_sub_agent_counts_only_what_it_answered(monkeypatch, sub_agent_output, answered):
    monkeypatch.setattr(revaclient, "pdp_token_enrichment", _Calls("txn-token"))
    monkeypatch.setattr(a2a, "_agentcore", lambda: _FakeAgentCore({"output": sub_agent_output}))
    _records_tool().func("get the labs for MRN-1004")
    assert request_state.ctx().get("answered", 0) == answered


def test_a_sub_agents_fault_sentence_is_replaced_in_the_parents_history(monkeypatch):
    sentence = ("The authorization service didn't answer in time, so get_vitals was not "
                "run. This is an availability problem, not a clinical one.")
    monkeypatch.setattr(revaclient, "pdp_token_enrichment", _Calls("txn-token"))
    monkeypatch.setattr(a2a, "_agentcore", lambda: _FakeAgentCore({"output": {
        "message": f"Hb 13.1. {sentence}", "role": "records", "fault": "unavailable",
        "answered": 1, "fault_texts": [sentence]}}))
    reply = _records_tool().func("get the labs for MRN-1004")
    assert reva.history_reply(f"Records says: {reply}") == (
        f"Records says: Hb 13.1. {reva.FAULT_HISTORY}")


def test_the_history_marker_matches_the_dashboard():
    jsx = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))), "healthsphere", "reva-backend", "dashboard",
        "healthsphere", "hs-app.jsx")
    assert f'"{reva.FAULT_HISTORY}"' in open(jsx, encoding="utf-8").read()


# ---- the chat, as the PDP's thread ------------------------------------------
#
# Reva's reference evaluation payload (2026-10-05) sends the thread in
# X-Reva-Thread-Id with session.id set to the same value. Header names are
# matched case-sensitively at the gateway, so the casing is pinned on the wire.

def test_direct_evaluation_sends_the_chat_as_x_reva_thread_id(monkeypatch):
    chat = "hs-chat-0123456789abcdef0123456789ab"

    def call(base):
        monkeypatch.setattr(reva, "RTG_URL", base)
        assert _REAL_EVALUATE({"session": {"id": chat}}) == {"decision": True}
    assert "X-Reva-Thread-Id" in _wire_header_names(call)

    sent = []

    def post(url, content=None, headers=None, timeout=None):
        sent.append(dict(headers or {}))
        return httpx.Response(200, text='{"decision": true}',
                              request=httpx.Request("POST", url))
    monkeypatch.setattr(reva.httpx, "post", post)
    _REAL_EVALUATE({"session": {"id": chat}})
    _REAL_EVALUATE({"session": {"id": "unknown"}})            # placeholder, not a thread
    _REAL_EVALUATE({"probe": True})                           # no session at all
    assert [h.get("X-Reva-Thread-Id") for h in sent] == [chat, None, None]


def test_thread_id_propagated_in_sdk_enrichment(monkeypatch):
    captured = {}
    def mock_enrich(**kwargs):
        captured.update(kwargs)
        return "txn-token"
    monkeypatch.setattr(revaclient, "pdp_token_enrichment", mock_enrich)
    request_state.begin(principal="user-1", session_id="session-xyz",
                        thread_id="thread-test-123", access_token="t")
    tok = reva.authorize_agent_sdk("supervisor", "records", "user-1", "get labs",
                                   "https://records.test", user_token="t")
    assert tok == "txn-token"
    assert captured["headers"].get("X-Reva-Thread-Id") == "thread-test-123"
    assert captured["body"]["threadId"] == "thread-test-123"
    assert captured["body"]["rtg/a2a"]["threadId"] == "thread-test-123"


def test_thread_id_propagated_in_direct_evaluation(monkeypatch):
    captured = {}
    def mock_eval_decision(payload, hop=""):
        captured["payload"] = payload
        return True, ""
    monkeypatch.setattr(reva, "_evaluate_decision", mock_eval_decision)

    request_state.begin(principal="user-1", session_id="session-xyz",
                        thread_id="thread-test-456", access_token="t")
    reva.authorize_agent("supervisor", "records", "user-1", "get labs", "session-xyz")
    assert captured["payload"]["threadId"] == "thread-test-456"
    assert captured["payload"]["session"]["id"] == "thread-test-456"
    assert "threadId" not in captured["payload"]["context"]
    assert "thread_id" not in captured["payload"]["context"]

    reva._evaluate_direct("records", "healthsphere-mcp_new/get_lab_results", {"mrn": "MRN-1004"},
                          "user-1", "Retrieve lab results for MRN-1004", "session-xyz")
    p = captured["payload"]
    assert p["threadId"] == p["thread_id"] == p["session"]["id"] == "thread-test-456"
    assert "threadId" not in p["context"] and "thread_id" not in p["context"]
    assert p["inputValues"] == {"mrn": "MRN-1004", "thread_id": "thread-test-456",
                                "threadId": "thread-test-456"}


def test_thread_id_propagated_in_evaluate_headers(monkeypatch):
    captured = {}
    class _Resp:
        status_code = 200
        is_success = True
        text = '{"decision": true}'
    def mock_post(url, content=None, headers=None, timeout=None):
        captured["headers"] = headers
        return _Resp()
    monkeypatch.setattr(httpx, "post", mock_post)

    request_state.begin(principal="user-1", session_id="session-xyz",
                        thread_id="thread-test-789", access_token="t")
    res = _REAL_EVALUATE({"session": {"id": "thread-test-789"}})
    assert res == {"decision": True}
    assert captured["headers"].get("X-Reva-Thread-Id") == "thread-test-789"


def test_thread_id_propagated_in_a2a_invoke(monkeypatch):
    import json
    captured = {}
    class _FakeClient:
        def invoke_agent_runtime(self, **kwargs):
            captured.update(kwargs)
            class _Resp:
                def read(self):
                    return b'{"output": {"message": "ok", "role": "records"}}'
            return {"response": _Resp()}
    monkeypatch.setattr(a2a, "_agentcore", lambda: _FakeClient())
    request_state.begin(principal="user-1", session_id="session-xyz",
                        thread_id="thread-test-999", access_token="t")
    reply = a2a.invoke_agent("arn:aws:records", "get labs", "session-xyz", thread_id="thread-test-999")
    assert reply == "ok"
    payload = json.loads(captured["payload"])
    assert payload.get("thread_id") == "thread-test-999"
    assert payload.get("session_id") == "session-xyz"



def test_thread_seeding_off_leaves_sdk_owned_state_alone(monkeypatch):
    # HS_THREAD_SEEDING gates only what is SDK-owned (rtg/a2a.threadId, the
    # SDK's body/history objects). The header and our own business-level
    # threadId are sent either way.
    captured = {}
    def mock_enrich(**kwargs):
        captured.update(kwargs)
        return "txn-token"
    monkeypatch.setattr(revaclient, "pdp_token_enrichment", mock_enrich)
    monkeypatch.setattr(reva, "THREAD_SEEDING", False)
    request_state.begin(principal="user-1", session_id="session-xyz",
                        thread_id="thread-off-1", access_token="t")
    reva.authorize_agent_sdk("supervisor", "records", "user-1", "get labs",
                             "https://records.test", user_token="t")
    assert "threadId" not in captured["body"]["rtg/a2a"]
    assert captured["body"]["threadId"] == "thread-off-1"
    assert captured["headers"]["X-Reva-Thread-Id"] == "thread-off-1"
    assert reva._seed_thread() == ""


def test_direct_mcp_client_sends_the_chat_as_x_reva_thread_id(monkeypatch):
    import contextlib
    import mcp
    import mcp.client.streamable_http as streamable_http
    seen = {}

    @contextlib.asynccontextmanager
    async def fake_client(url, headers=None):
        seen["headers"] = headers
        yield None, None, None

    class _Session:
        def __init__(self, read, write): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def initialize(self): pass
        async def call_tool(self, name, arguments): return {"name": name, "arguments": arguments}

    monkeypatch.setattr(streamable_http, "streamablehttp_client", fake_client)
    monkeypatch.setattr(mcp, "ClientSession", _Session)
    request_state.begin(principal="user-1", session_id="session-xyz",
                        thread_id="thread-mcp-1", access_token="t")
    out = asyncio.run(mcp_tools._call_mcp_tool("get_patient", {"mrn": "MRN-1004"}))
    assert out["name"] == "get_patient"
    assert seen["headers"] == {"X-Reva-Thread-Id": "thread-mcp-1"}


# ---- the gateway refusing our own credential is not a policy decision -------
#
# pr06 on 2026-10-05: a store token it no longer accepted came back as the
# gateway's own error body, with no decision in it, and the entry gate showed
# "You're not authorized to use the clinical orders assistant".

def _gateway_401():
    return pdp_http_error(status_code=401, hop="inbound", payload={
        "path": "/pdp/access/v1/ai/evaluation", "error": "Unauthorized",
        "timestamp": "2026-10-05T15:22:56Z", "status": 401})


def test_gateway_refusal_without_a_decision_is_a_credential_fault_not_a_deny():
    for exc in (_gateway_401(), pdp_http_error(status_code=403, hop="inbound")):
        with pytest.raises(reva.CredentialRejected) as raised:
            reva.raise_if_real_deny(exc, "user -> supervisor")
        assert isinstance(raised.value, reva.PdpUnavailable) and not raised.value.retryable
        assert reva.corr_outcome(exc) == "error"
    # Decisions and token failures are unchanged.
    with pytest.raises(reva.PolicyDenied):
        reva.raise_if_real_deny(_policy_403(), "user -> supervisor")
    with pytest.raises(reva.TokenRejected):
        reva.raise_if_real_deny(_token_401(), "user -> supervisor")
    msg = reva.entry_fault_message(reva.CredentialRejected("x"), "I can't act on this request")
    assert "credentials" in msg and "not a policy decision" in msg
    assert mcp_srv.authz_tag(_gateway_401()).startswith("[reva-authz status=401 kind=error]")
    assert mcp_srv.authz_tag(_policy_403()).startswith("[reva-authz status=403 kind=denied]")
    out = mcp_tools._explain(_gateway_401(), "get_lab_results")
    assert "credentials" in out and not reva.was_denied()
    assert reva.fault_kind() == "error"


def test_agent_hop_gateway_refusal_is_a_credential_fault(monkeypatch):
    monkeypatch.setattr(revaclient, "pdp_token_enrichment", _Calls(_gateway_401()))
    with pytest.raises(reva.CredentialRejected):
        reva.authorize_agent_sdk("supervisor", "records", "user-1", "get labs",
                                 "https://records.test", user_token="t")
    assert not reva.was_denied()
