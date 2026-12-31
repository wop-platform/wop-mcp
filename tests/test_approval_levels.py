"""分级表、请求 MAC 绑定与输入/信任边界。"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re

import pytest

from approvals_helpers import DEFAULT_SEND, FakeCtx, approvals, send


@pytest.mark.parametrize(
    "api_path,level",
    [
        ("/staffing/open/v1/payment/calc", "W0"),
        ("/staffing/open/v1/payment/query", "W0"),
        ("/staffing/open/v1/sign/query", "W0"),
        ("/staffing/open/v1/receipt/query", "W0"),
        ("/staffing/open/v1/sub-mch/query", "W0"),
        ("/staffing/open/v1/app/apis", "W0"),
        ("/staffing/open/v1/app/capabilities", "W0"),
        ("/staffing/open/v1/transaction/query", "W0"),
        ("/staffing/open/v1/sign/create", "W1"),
        ("/staffing/open/v1/sub-mch/apply", "W1"),
        ("/logistics/lgi-trans-order/wop/order/create", "W2"),
        ("/logistics/lgi-trans-order/wop/order/cancel", "W2"),
        ("/staffing/open/v1/sub-mch/withdraw", "W2"),
        ("/staffing/open/v1/payment/apply", "W3"),
        ("/staffing/open/v1/brand-new/endpoint", "W2"),
        ("/staffing/open/v1/sign/create-extra", "W2"),
    ],
)
def test_level_table_classification(api_path, level):
    mod = approvals()
    assert mod.level_for(api_path) == level


def test_request_mac_binds_every_field(harness):
    mod = approvals()
    salt = bytes(range(32))
    base = mod.request_mac("/staffing/open/v1/sign/create", "POST", "k1", '{"a": 1, "b": 2}', salt)
    assert re.fullmatch(r"[0-9a-f]{64}", base)
    # 规范化：方法大小写、JSON 空白与键序不影响同一次请求的绑定
    assert base == mod.request_mac("/staffing/open/v1/sign/create", "post", "k1", '{"b":2,"a":1}', salt)
    assert base != mod.request_mac("/staffing/open/v1/sign/create", "POST", "k1", '{"a":1,"b":3}', salt)
    assert base != mod.request_mac("/staffing/open/v1/sign/create", "PUT", "k1", '{"a":1,"b":2}', salt)
    assert base != mod.request_mac("/staffing/open/v1/sign/create", "POST", "k2", '{"a":1,"b":2}', salt)
    assert base != mod.request_mac("/staffing/open/v1/sign/create2", "POST", "k1", '{"a":1,"b":2}', salt)
    assert base != mod.request_mac("/staffing/open/v1/sign/create", "POST", "k1", '{"a":1,"b":2}', bytes(32))
    canonical = json.dumps(
        {
            "api_path": "/staffing/open/v1/sign/create",
            "method": "POST",
            "idempotency_key": "k1",
            "body": {"a": 1, "b": 2},
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    key = hmac.new(salt, b"wop-mcp:request_mac", hashlib.sha256).digest()
    assert base == hmac.new(key, canonical, hashlib.sha256).hexdigest()


def test_no_approval_bypass_switches(harness, monkeypatch):
    mod = approvals()
    import inspect

    params = set(inspect.signature(mod.send_write).parameters)
    assert params.isdisjoint({"confirm", "yes", "skip_approval", "force", "approved", "approve"})
    for name in ("WOP_SKIP_APPROVAL", "WOP_APPROVAL_DISABLED", "WOP_BYPASS_APPROVAL", "WOP_YES"):
        monkeypatch.setenv(name, "1")
    harness.seed()
    res = send(None)
    assert res["status"] == "awaiting_approval"
    assert harness.calls == []
    assert "skip_approval" not in inspect.getsource(mod)


@pytest.mark.parametrize(
    "case",
    [
        "empty_body",
        "bad_json",
        "duplicate_body_keys",
        "body_list",
        "body_too_large",
        "bad_method",
        "empty_key",
        "bad_key",
        "long_key",
        "empty_job",
        "long_job",
        "path_no_slash",
        "path_too_long",
        "path_query",
        "path_space",
        "bad_gateway",
    ],
)
def test_input_boundaries_reject_bad_requests(harness, monkeypatch, case):
    harness.seed()
    overrides = {}
    if case == "empty_body":
        overrides["body"] = ""
    elif case == "bad_json":
        overrides["body"] = "not json"
    elif case == "duplicate_body_keys":
        overrides["body"] = '{"batchNo": "A", "batchNo": "B"}'
    elif case == "body_list":
        overrides["body"] = "[1, 2]"
    elif case == "body_too_large":
        overrides["body"] = json.dumps({"x": "a" * 1_100_000})
    elif case == "bad_method":
        overrides["method"] = "TRACE"
    elif case == "empty_key":
        overrides["idempotency_key"] = ""
    elif case == "bad_key":
        overrides["idempotency_key"] = "bad key!"
    elif case == "long_key":
        overrides["idempotency_key"] = "k" * 129
    elif case == "empty_job":
        overrides["job_id"] = ""
    elif case == "long_job":
        overrides["job_id"] = "j" * 65
    elif case == "path_no_slash":
        overrides["api_path"] = "sign/create"
    elif case == "path_too_long":
        overrides["api_path"] = "/" + "a" * 200
    elif case == "path_query":
        overrides["api_path"] = "/staffing/open/v1/sign/create?x=1"
    elif case == "path_space":
        overrides["api_path"] = "/staffing/open/v1/sign /create"
    elif case == "bad_gateway":
        monkeypatch.setenv("WOP_GATEWAY_URL", "http://gw.example.com")
    with pytest.raises(ValueError):
        send(None, **overrides)
    assert harness.calls == []
    assert harness.rows() == []
    assert not list(harness.root.rglob("approvals"))


@pytest.mark.parametrize("bad_token", ["", "bad-token", "sk-wop-" + "a" * 42, "sk-wop-" + "a" * 44])
def test_trust_token_invalid_rejected(harness, monkeypatch, bad_token):
    harness.seed()
    monkeypatch.setenv("WOP_TOKEN", bad_token)
    with pytest.raises(ValueError) as excinfo:
        send(None)
    assert bad_token == "" or bad_token not in str(excinfo.value)
    assert harness.calls == []
    assert harness.rows() == []
    assert not list(harness.root.rglob("approvals"))


def test_trust_record_root_permission_wide(harness):
    harness.seed()
    os.chmod(harness.root, 0o755)
    try:
        with pytest.raises(PermissionError, match="chmod 700"):
            send(None)
        assert harness.calls == []
        assert not list(harness.root.rglob("approvals"))
    finally:
        os.chmod(harness.root, 0o700)


def test_w0_sends_directly_without_approval(harness):
    harness.seed()
    res = send(None, api_path="/staffing/open/v1/payment/calc", body=json.dumps({"amount": 100}))
    # W0 是只读/计算接口；send_write 仍作为统一出口，但不得建审批单
    assert res["status"] == "sent"
    assert len(harness.calls) == 1
    assert not list((harness.bucket() / "approvals").glob("*.json")) if (harness.bucket() / "approvals").exists() else True
    types = [row["type"] for row in harness.rows()]
    assert "approval_opened" not in types
