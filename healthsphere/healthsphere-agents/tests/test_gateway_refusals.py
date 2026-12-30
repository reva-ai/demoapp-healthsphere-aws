"""a2a._via_gateway: what a gateway / interceptor refusal on an agent -> agent
hop becomes, and that an empty delegation prompt is never sent.

The interceptor answers every refusal with HTTP 403 and names the cause in
error.code; the gateway's own JWT authorizer answers 401 before it runs.
"""
import json

import pytest

from common import a2a, reva

BODY = {"input": {"prompt": "labs for MRN-1003"}, "thread_id": "t1",
        "user_access_token": "A", "user_token": "U", "reva_token": "R"}


class _Resp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = json.dumps(body)

    def json(self):
        return self._body


def _via(monkeypatch, status, body, payload=BODY):
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append(url)
        return _Resp(status, body)

    monkeypatch.setattr(a2a, "HS_GATEWAY_URL", "https://gw.test")
    monkeypatch.setattr(a2a.httpx, "post", fake_post)
    out = a2a._via_gateway("records", payload, "", "ACCESS")
    return out, calls


@pytest.mark.parametrize("status,body,expect", [
    (401, {"message": "Unauthorized"}, {"fault": "token"}),
    (403, {"error": {"type": "permission_denied", "code": "policy_denied", "message": "Blocked"}},
     {"denied": True}),
    (403, {"error": {"code": "rtg_unavailable", "message": "Blocked"}}, {"fault": "unavailable"}),
    (403, {"error": {"code": "traceparent_missing", "message": "Blocked"}}, {"fault": "error"}),
    # The old custom handler's JSON-RPC envelope has a numeric code: still a deny.
    (403, {"jsonrpc": "2.0", "error": {"code": -32003, "message": "old deny"}}, {"denied": True}),
    (502, {}, {"fault": "unavailable"}),
    (429, {}, {"fault": "unavailable"}),
    (404, {"message": "not found"}, {"fault": "error"}),
])
def test_refusal_is_classified(monkeypatch, status, body, expect):
    out, calls = _via(monkeypatch, status, body)
    o = out["output"]
    assert calls, "the gateway was not called"
    for key, value in expect.items():
        assert o.get(key) == value, o
    # A fault is never also a deny, and a deny never also a fault.
    assert not (o.get("denied") and o.get("fault")), o


def test_policy_deny_names_the_refused_agent(monkeypatch):
    out, _ = _via(monkeypatch, 403, {"error": {"code": "policy_denied", "message": "Blocked"}})
    assert out["output"]["deny"] == {"resource": "records_agent_new", "reason": "Blocked"}


def test_success_passes_the_body_through(monkeypatch):
    out, _ = _via(monkeypatch, 200, {"output": {"message": "ok"}})
    assert out == {"output": {"message": "ok"}}


@pytest.mark.parametrize("prompt", ["", "   ", None])
def test_empty_prompt_is_never_sent(monkeypatch, prompt):
    out, calls = _via(monkeypatch, 200, {}, payload={**BODY, "input": {"prompt": prompt}})
    assert calls == []
    assert "fault" not in out["output"] and "denied" not in out["output"]


def _sent(monkeypatch, prompt):
    sent = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        sent.update(json)
        return _Resp(200, {"output": {"message": "ok"}})

    monkeypatch.setattr(a2a, "HS_GATEWAY_URL", "https://gw.test")
    monkeypatch.setattr(a2a.httpx, "post", fake_post)
    monkeypatch.setattr(reva, "HITL_ATTR_PREFIX", "")
    a2a._via_gateway("records", {**BODY, "input": {"prompt": prompt}}, "", "ACCESS")
    return sent


@pytest.mark.parametrize("prompt,metadata", [
    ("Get the latest vitals for patient MRN-1004.", {"mrn": "MRN-1004"}),
    ("Get the chart for mrn 1001", {"mrn": "MRN-1001"}),
    ("Compare MRN-1001 and MRN-1004", None),
    ("Who is on the ward today?", None),
])
def test_the_patient_travels_as_a2a_metadata(monkeypatch, prompt, metadata):
    sent = _sent(monkeypatch, prompt)
    message = sent["params"]["message"]
    assert (sent["jsonrpc"], sent["method"]) == ("2.0", "message/send")
    assert message["parts"] == [{"kind": "text", "text": prompt}]
    assert message.get("metadata") == metadata
    # What the sub-agent reads is unchanged, and no token is in the message.
    assert sent["input"] == {"prompt": prompt} and sent["thread_id"] == "t1"
    assert not {"U", "R", "ACCESS"} & set(json.dumps(message).split('"'))


@pytest.mark.parametrize("code,expect", [
    ("policy_denied", "denied"), ("rtg_unavailable", "unavailable"), ("rtg_rejected", "error")])
def test_a2a_refusal_reads_the_cause_from_data(monkeypatch, code, expect):
    out, _ = _via(monkeypatch, 403, {"jsonrpc": "2.0", "id": "1", "error": {
        "code": -32003, "message": "Blocked", "data": {"code": code}}})
    o = out["output"]
    assert o.get("denied") is True if expect == "denied" else (o.get("fault") == expect and not o.get("denied"))
