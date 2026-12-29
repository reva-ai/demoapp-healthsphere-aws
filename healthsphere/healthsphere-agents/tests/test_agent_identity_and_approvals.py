"""Which agent Reva is told is calling, and what happens around an approval.

Run from healthsphere-agents:  python -m pytest tests/   (no network)
"""
import asyncio
import json
import os
from types import SimpleNamespace

# Before any project import, and the same values as test_authz_resilience.py:
# whichever file is collected first decides them for the whole run.
os.environ.update({
    "RTG_URL": "https://pdp.test", "RTG_AUTH_TOKEN": "test-token",
    "POLICYSTORE_ID": "store-test", "HS_AUTHZ_MODE": "sdk",
    "REVA_TOKEN_SOURCE": "config",
    "HS_RECORDS_ARN": "arn:aws:bedrock-agentcore:us-west-2:111111111111:runtime/records_agent-TEST",
    "HS_ADMISSIONS_ARN": "arn:aws:bedrock-agentcore:us-west-2:111111111111:runtime/admissions_agent-TEST",
})

import pytest  # noqa: E402

import main  # noqa: E402
from common import mcp_tools, request_state  # noqa: E402
from common.request_state import ctx  # noqa: E402

SUPERVISOR_TOOLS = {s[0] for s in mcp_tools._spec_for("supervisor")}


# ---- which agent is calling -------------------------------------------------

def _token(monkeypatch, headers):
    monkeypatch.setattr(main.BedrockAgentCoreContext, "get_request_headers",
                        staticmethod(lambda: headers))
    return main._gateway_txn_token_from_headers()


@pytest.mark.parametrize("headers,expect", [
    # X-Transaction-Token is the CALLER's token: read first, it names the wrong agent.
    ({"X-Transaction-Token": "caller", "Txn-Token": "mine"}, "mine"),
    ({"x-transaction-token": "caller", "x-reva-token": "mine"}, "mine"),
    ({"X-Transaction-Token": "only"}, "only"),
    ({}, ""),
    (None, ""),
])
def test_this_calls_own_token_comes_first(monkeypatch, headers, expect):
    assert _token(monkeypatch, headers) == expect


def test_tool_calls_carry_the_agents_token(monkeypatch):
    monkeypatch.setattr(mcp_tools, "HS_GATEWAY_URL", "https://gw.test")
    st = {"access_token": "USER", "gateway_txn_token": "AGENT"}
    h = mcp_tools._gateway_mcp_headers("supervisor", st, "t1")
    assert h["Authorization"] == "Bearer USER"
    assert h["X-Transaction-Token"] == "AGENT"
    st.pop("gateway_txn_token")
    assert "X-Transaction-Token" not in mcp_tools._gateway_mcp_headers("supervisor", st, "t1")


# ---- an `ask` policy --------------------------------------------------------

def _refusal(status=403, data=None, headers=None, text=None):
    body = text if text is not None else json.dumps({"error": {"data": data or {}}})
    exc = Exception(f"{status}")
    exc.response = SimpleNamespace(status_code=status, text=body, headers=headers or {})
    return exc


def test_an_ask_refusal_becomes_an_approval_request():
    a = mcp_tools._approval_from_leaf(_refusal(data={
        "approval_token": "TOK", "ask_reason": "Needs a doctor", "expires_at": "2030-01-01T00:00:00Z"}))
    assert (a.token, a.reason, a.expires_at) == ("TOK", "Needs a doctor", "2030-01-01T00:00:00Z")
    assert "TOK" not in str(a), "the token is a credential and must not reach a message or a log"


def test_the_token_is_also_read_from_the_response_header():
    a = mcp_tools._approval_from_leaf(_refusal(text="", headers={"x-reva-approval-token": "TOK"}))
    assert a.token == "TOK"


@pytest.mark.parametrize("exc", [
    _refusal(data={}), _refusal(text="not json"), _refusal(text='{"error": {"data": "x"}}'),
    _refusal(status=500, data={"approval_token": "TOK"}), Exception("no response"),
])
def test_an_ordinary_refusal_is_not_an_approval_request(exc):
    assert mcp_tools._approval_from_leaf(exc) is None


# ---- repeating the call somebody decided on ---------------------------------

class _Session:
    calls = []

    def __init__(self, *_):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def initialize(self):
        pass

    async def call_tool(self, name, arguments, **kw):
        _Session.calls.append({"name": name, "arguments": arguments, **kw})
        body = json.dumps({"statusCode": 200, "body": json.dumps("Order ORD-1 signed.")})
        return SimpleNamespace(content=[SimpleNamespace(text=body)])


@pytest.fixture
def gateway(monkeypatch):
    """The MCP client replaced by a recorder. Returns (headers sent, calls made)."""
    import mcp
    import mcp.client.streamable_http as http
    sent = []

    class _Client:
        def __init__(self, url, headers=None, **_):
            sent.append(dict(headers or {}))

        async def __aenter__(self):
            return None, None, None

        async def __aexit__(self, *_):
            return False

    _Session.calls = []
    monkeypatch.setattr(mcp_tools, "HS_GATEWAY_URL", "https://gw.test")
    monkeypatch.setattr(mcp_tools, "MCP_URL", "https://gw.test/mcp")
    monkeypatch.setattr(http, "streamablehttp_client", _Client)
    monkeypatch.setattr(mcp, "ClientSession", _Session)
    request_state.begin(principal="u1", session_id="s" * 40)
    return sent, _Session.calls


def _verdict(status, **extra):
    return {"status": status, "approver": "u1", "approval_id": "a1", "action": "sign_order",
            "arguments": {"order_id": "ORD-1"}, "approval_token": "TOK", **extra}


def _replay(verdict):
    ctx().update({"hitl": verdict, "access_token": "USER", "gateway_txn_token": "AGENT",
                  "thread_id": "t1"})
    return asyncio.run(mcp_tools.replay_decided(
        "supervisor", verdict["action"], verdict["arguments"]))


def test_an_approved_call_is_repeated_exactly_with_revas_token(gateway):
    sent, calls = gateway
    assert _replay(_verdict("approved")) == "Order ORD-1 signed."
    assert len(calls) == 1
    assert calls[0]["name"].endswith("sign_order")
    assert calls[0]["arguments"] == {"order_id": "ORD-1"}
    assert sent[0]["X-Reva-Approval-Token"] == "TOK"
    assert sent[0]["X-Transaction-Token"] == "AGENT"


def test_a_rejected_call_carries_the_verdict_and_no_token(gateway):
    sent, calls = gateway
    _replay(_verdict("rejected"))
    assert "X-Reva-Approval-Token" not in sent[0]
    meta = calls[0]["meta"]
    assert [v for k, v in meta.items() if k.endswith("hitl_status")] == ["rejected"]


def test_the_token_goes_on_the_approved_call_only(gateway):
    sent, calls = gateway
    ctx().update({"hitl": _verdict("approved"), "access_token": "USER", "thread_id": "t1"})
    asyncio.run(mcp_tools._call_mcp_tool("place_order", {"mrn": "MRN-1001"}, role="supervisor"))
    assert "X-Reva-Approval-Token" not in sent[0]
    assert "meta" not in calls[0]


def test_an_expired_approval_carries_nothing_out(monkeypatch, gateway):
    async def asked_again(*_, **__):
        raise mcp_tools.GatewayApproval("NEW")
    monkeypatch.setattr(mcp_tools, "_call_mcp_tool", asked_again)
    text = _replay(_verdict("approved"))
    assert "nothing was carried out" in text
    assert "NEW" not in text


def test_only_the_agents_own_tools_are_repeated(monkeypatch):
    monkeypatch.setattr(mcp_tools, "HS_GATEWAY_URL", "https://gw.test")
    assert "sign_order" in SUPERVISOR_TOOLS
    assert mcp_tools.can_replay("supervisor", "sign_order")
    assert not mcp_tools.can_replay("records", "sign_order")
    # Without the gateway a repeat would run with no authorization check at all.
    monkeypatch.setattr(mcp_tools, "HS_GATEWAY_URL", "")
    assert not mcp_tools.can_replay("supervisor", "sign_order")
