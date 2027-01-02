"""审批主流程：决定文件降级、elicitation 主通道、TTL、状态机与不变量。"""
from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timedelta, timezone

import pytest

from approvals_helpers import (
    FakeCtx,
    approval_path,
    approvals,
    decision_path,
    load_approval,
    opened_ts,
    parse_iso,
    send,
    write_decision,
)
from wop_mcp import records

GATEWAY_CALL = {
    "api_path": "/staffing/open/v1/sign/create",
    "body": json.dumps({"batchNo": "B-1"}),
    "idempotency_key": "wopmcp.job_t1.apply",
}
W3_CALL = {
    "api_path": "/staffing/open/v1/payment/apply",
    "body": json.dumps({
        "batchNo": "B-233",
        "totalCount": 30,
        "totalAmt": 30000,
        "payAmt": 29700,
        "details": [{"idCard": "11010119900307001X"}],
    }),
    "idempotency_key": "wopmcp.job_w3.apply",
}


def _head() -> dict:
    return json.loads(records.head_json())


def test_w1_decision_file_demo3(harness):
    harness.seed()
    res = send(None)
    assert res["status"] == "awaiting_approval"
    assert harness.calls == []
    data = res["data"]
    aid = data["approval_id"]
    assert aid.startswith("apr_")
    assert data["level"] == "W1"
    assert data["channel"] == "decision_file"
    assert "approvals" in data["how_to_decide"] and ".decision" in data["how_to_decide"]
    assert "proceed" in data["how_to_decide"]
    assert parse_iso(data["expires_at"]) > datetime.now(timezone.utc) - timedelta(seconds=1)
    rec = load_approval(harness, aid)
    assert rec["status"] == "pending"
    assert rec["channel"] == "decision_file"
    types = [row["type"] for row in harness.rows()]
    assert types == ["approval_opened"]
    row = harness.rows()[0]
    assert row["approval_id"] == aid and row["channel"] == "decision_file"
    assert row["level"] == "W1" and row["request_mac"] == rec["request_mac"]
    assert _head()["pending_approvals"]

    write_decision(harness, aid, "APPROVE", after=opened_ts(rec))
    res2 = send(None, proceed=True)
    assert res2["status"] == "sent"
    assert len(harness.calls) == 1
    call = harness.calls[0]
    assert call["url"] == "https://gw.example.com/staffing/open/v1/sign/create"
    assert call["body"] == GATEWAY_CALL["body"]
    assert call["headers"]["Authorization"] == "Bearer sk-wop-" + "a" * 43
    assert call["headers"]["Idempotency-Key"] == GATEWAY_CALL["idempotency_key"]
    rec2 = load_approval(harness, aid)
    assert rec2["status"] == "consumed" and rec2["send_count"] == 1 and rec2["decided_at"]
    types = [row["type"] for row in harness.rows()]
    assert types == [
        "approval_opened",
        "approval_approved",
        "request_prepared",
        "response_received",
        "approval_consumed",
    ]
    assert _head()["pending_approvals"] == []
    # 已消费的审批单不会被再次发送
    again = send(None, proceed=True)
    assert again["status"] == "consumed"
    assert len(harness.calls) == 1


def test_w2_decision_file_demo3(harness):
    harness.seed()
    body = json.dumps({"batchNo": "B-W2"})
    res = send(None, api_path="/logistics/lgi-trans-order/wop/order/create",
               idempotency_key="wopmcp.job_t1.w2", body=body)
    assert res["status"] == "awaiting_approval"
    assert res["data"]["level"] == "W2" and res["data"]["channel"] == "decision_file"
    assert harness.calls == []
    aid = res["data"]["approval_id"]
    rec = load_approval(harness, aid)
    assert rec["status"] == "pending" and rec["level"] == "W2"
    assert [row["type"] for row in harness.rows()] == ["approval_opened"]
    assert parse_iso(rec["expires_at"]) - parse_iso(rec["opened_at"]) == timedelta(seconds=600)
    write_decision(harness, aid, "APPROVE", after=opened_ts(rec))
    sent = send(None, api_path="/logistics/lgi-trans-order/wop/order/create",
                idempotency_key="wopmcp.job_t1.w2", body=body, proceed=True)
    assert sent["status"] == "sent"
    assert len(harness.calls) == 1
    assert harness.calls[0]["url"] == "https://gw.example.com/logistics/lgi-trans-order/wop/order/create"
    assert load_approval(harness, aid)["status"] == "consumed"


def test_w3_ignores_decision_file(harness):
    harness.seed()
    body = json.dumps({"batchNo": "B-W3", "totalCount": 1, "totalAmt": "1.00"})
    kw = {"api_path": "/staffing/open/v1/payment/apply", "idempotency_key": "wopmcp.job_t1.w3", "body": body}
    res = send(FakeCtx(action="cancel"), **kw)
    assert res["status"] == "awaiting_approval"
    assert res["data"]["how_to_decide"] == "重新通过 elicitation 确认（W3 不支持决定文件降级）"
    rec = load_approval(harness, res["data"]["approval_id"])
    assert rec["channel"] == "elicitation_form"
    write_decision(harness, rec["approval_id"], "APPROVE", after=opened_ts(rec))
    again = send(FakeCtx(action="cancel"), proceed=True, **kw)
    assert again["status"] == "awaiting_approval" and harness.calls == []
    assert load_approval(harness, rec["approval_id"])["status"] == "pending"
    sent = send(FakeCtx(action="accept", decision="APPROVE"), proceed=True, **kw)
    assert sent["status"] == "sent" and len(harness.calls) == 1


@pytest.mark.parametrize("ctx_factory", [lambda: None, lambda: FakeCtx(capable=False)])
def test_w3_without_elicitation_blocked_q9(harness, ctx_factory):
    harness.seed()
    res = send(ctx_factory(), **W3_CALL)
    assert res["status"] == "blocked"
    assert harness.calls == []
    assert harness.rows() == []
    approvals_dir = harness.bucket() / "approvals"
    assert not list(approvals_dir.glob("*.json")) if approvals_dir.exists() else True
    assert not list(approvals_dir.glob("*.decision")) if approvals_dir.exists() else True
    text = json.dumps(res, ensure_ascii=False)
    assert "elicitation" in text or "控制台" in text


def test_w3_with_elicitation_requires_recap_and_ttl(harness):
    harness.seed()
    ctx = FakeCtx("accept", "APPROVE")
    res = send(ctx, **W3_CALL)
    assert res["status"] == "sent"
    assert len(harness.calls) == 1
    assert harness.calls[0]["body"] == W3_CALL["body"]
    records_list = list((harness.bucket() / "approvals").glob("apr_*.json"))
    assert len(records_list) == 1
    rec = json.loads(records_list[0].read_text(encoding="utf-8"))
    aid = rec["approval_id"]
    assert rec["level"] == "W3" and rec["channel"] == "elicitation_form"
    assert rec["status"] == "consumed" and rec["send_count"] == 1
    assert rec["tool"] == "wop_test_write" and rec["job_id"] == "job_t1"
    assert len(rec["request_mac"]) == 64
    assert opened_ts(rec)
    ttl = parse_iso(rec["expires_at"]) - parse_iso(rec["opened_at"])
    assert ttl == timedelta(seconds=300)
    assert rec["decided_at"]
    summary = rec["summary"]
    assert len(summary) <= 300
    assert "/staffing/open/v1/payment/apply" in summary
    assert "B-233" in summary and "30" in summary and "30000" in summary and "29700" in summary
    assert "5 分钟" in summary
    assert rec["request_mac"][:12] in summary
    assert "11010119900307001X" not in summary
    assert ctx.messages == [summary]
    schema = ctx.schemas[0]
    assert list(schema.model_fields) == ["decision"]
    prop = schema.model_json_schema()["properties"]["decision"]
    assert set(prop["enum"]) == {"APPROVE", "REJECT"}
    assert prop["type"] == "string"
    types = [row["type"] for row in harness.rows()]
    assert types == [
        "approval_opened",
        "approval_approved",
        "request_prepared",
        "response_received",
        "approval_consumed",
    ]
    assert load_approval(harness, aid)["status"] == "consumed"


@pytest.mark.parametrize(
    "action,decision",
    [("accept", "REJECT"), ("decline", None)],
    ids=["accept-reject", "decline"],
)
def test_elicitation_reject_and_decline(harness, action, decision):
    harness.seed()
    ctx = FakeCtx(action, decision)
    res = send(ctx)
    assert res["status"] == "rejected"
    assert harness.calls == []
    aid = res["data"]["approval_id"]
    rec = load_approval(harness, aid)
    assert rec["status"] == "rejected" and rec["decided_at"]
    types = [row["type"] for row in harness.rows()]
    assert types == ["approval_opened", "approval_rejected"]
    assert _head()["pending_approvals"] == []
    # 同一请求被拒后，同参再调（换个客户端口径也行）会重新开审批单；新单批准前不发送
    res2 = send(None, proceed=True)
    assert res2["status"] == "awaiting_approval"
    assert res2["data"]["approval_id"] != aid
    assert load_approval(harness, res2["data"]["approval_id"])["status"] == "pending"
    assert harness.calls == []
    assert load_approval(harness, aid)["status"] == "rejected"
    assert len(list((harness.bucket() / "approvals").glob("*.json"))) == 2


def _reject_first(harness, mode) -> str:
    """经指定通道把首个审批单置为 rejected，返回其 approval_id。"""
    if mode == "decision_file":
        aid = send(None)["data"]["approval_id"]
        write_decision(harness, aid, "REJECT", after=opened_ts(load_approval(harness, aid)))
        assert send(None)["status"] == "rejected"
    else:
        aid = send(FakeCtx(*mode))["data"]["approval_id"]
        assert load_approval(harness, aid)["status"] == "rejected"
    return aid


@pytest.mark.parametrize("mode", [("accept", "REJECT"), ("decline", None), "decision_file"],
                         ids=["elicit-reject", "decline", "decision-file"])
def test_rejected_same_params_reopens_and_resends_with_same_key(harness, mode):
    harness.seed()
    aid1 = _reject_first(harness, mode)
    harness.reply = '{"code":"0000"}'
    reopened = send(FakeCtx("cancel"))
    assert reopened["status"] == "awaiting_approval"
    aid2 = reopened["data"]["approval_id"]
    assert aid2 != aid1 and load_approval(harness, aid2)["status"] == "pending"
    sent = send(FakeCtx("accept", "APPROVE"))
    assert sent["status"] == "sent" and sent["data"]["approval_id"] == aid2
    assert sent["data"]["response"] == {"code": "0000"} and sent["data"]["http_status"] == 200
    assert [call["headers"]["Idempotency-Key"] for call in harness.calls] == [GATEWAY_CALL["idempotency_key"]]
    assert load_approval(harness, aid2)["status"] == "consumed"
    assert load_approval(harness, aid1)["status"] == "rejected"
    journal = [(row["type"], row["approval_id"]) for row in harness.rows()]
    assert ("approval_rejected", aid1) in journal and ("approval_opened", aid2) in journal


def test_consumed_same_params_neither_resends_nor_reopens(harness):
    harness.seed()
    aid = send(FakeCtx("accept", "APPROVE"))["data"]["approval_id"]
    ctx = FakeCtx("accept", "APPROVE")
    again = send(ctx, proceed=True)
    assert again["status"] == "consumed" and again["data"]["approval_id"] == aid
    assert ctx.messages == []
    assert len(harness.calls) == 1
    assert [row["type"] for row in harness.rows()].count("approval_opened") == 1


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE", "GET", "TRACE"])
def test_non_post_method_rejected_before_opening_approval(harness, method):
    harness.seed()
    with pytest.raises(ValueError, match="method 不合法"):
        send(FakeCtx("accept", "APPROVE"), method=method)
    assert harness.calls == []
    assert harness.rows() == []
    approvals_dir = harness.bucket() / "approvals"
    assert not approvals_dir.exists() or not list(approvals_dir.glob("*.json"))


def test_send_uses_post_method_bound_in_mac(harness):
    harness.seed()
    res = send(FakeCtx("accept", "APPROVE"), method="POST")
    assert res["status"] == "sent"
    rec = load_approval(harness, res["data"]["approval_id"])
    mac = approvals().request_mac(GATEWAY_CALL["api_path"], "POST", GATEWAY_CALL["idempotency_key"],
                                  GATEWAY_CALL["body"], harness.salt)
    assert rec["request_mac"] == mac
    assert [call["method"] for call in harness.calls] == ["POST"]


def test_elicitation_cancel_keeps_pending(harness):
    harness.seed()
    ctx = FakeCtx("cancel")
    res = send(ctx)
    assert res["status"] == "awaiting_approval"
    aid = res["data"]["approval_id"]
    rec = load_approval(harness, aid)
    assert rec["status"] == "pending" and rec["decided_at"] is None
    types = [row["type"] for row in harness.rows()]
    assert types == ["approval_opened"]
    assert harness.calls == []
    assert _head()["pending_approvals"]
    # 误关后同一审批单仍在，后续明确同意可以继续
    ctx2 = FakeCtx("accept", "APPROVE")
    res2 = send(ctx2, proceed=True)
    assert res2["status"] == "sent"
    assert res2["data"]["approval_id"] == aid
    assert len(harness.calls) == 1
    assert load_approval(harness, aid)["status"] == "consumed"


def test_elicitation_exception_degrades_w1_blocks_w3(harness, monkeypatch, tmp_path):
    harness.seed()
    ctx = FakeCtx(error=RuntimeError("transport down"))
    res = send(ctx)
    assert res["status"] == "awaiting_approval"
    assert harness.calls == []
    aid = res["data"]["approval_id"]
    rec = load_approval(harness, aid)
    assert rec["status"] == "pending" and rec["channel"] == "decision_file"
    write_decision(harness, aid, "APPROVE", after=opened_ts(rec))
    res2 = send(None, proceed=True)
    assert res2["status"] == "sent" and len(harness.calls) == 1
    assert load_approval(harness, aid)["status"] == "consumed"

    # W3 在 elicitation 调用出错时按无能力处理：不降级、不发写请求
    monkeypatch.setenv("WOP_RECORD_DIR", str(tmp_path / "records-w3"))
    harness.calls.clear()
    harness.seed()
    ctx3 = FakeCtx(error=RuntimeError("transport down"))
    res3 = send(ctx3, **W3_CALL)
    assert res3["status"] == "blocked"
    assert harness.calls == []
    files = list((harness.bucket() / "approvals").glob("apr_*.json"))
    statuses = [json.loads(p.read_text(encoding="utf-8"))["status"] for p in files]
    assert all(item not in {"pending", "approved"} for item in statuses)
    ctx4 = FakeCtx("accept", "APPROVE")
    res4 = send(ctx4, proceed=True, **W3_CALL)
    assert res4["status"] == "sent" and len(harness.calls) == 1


def test_ttl_expiry_marks_expired_and_requires_new_approval(harness, monkeypatch):
    mod = approvals()
    clock = [datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)]
    monkeypatch.setattr(mod, "_utcnow", lambda: clock[0])
    harness.seed()
    first = send(None)
    aid1 = first["data"]["approval_id"]
    rec1 = load_approval(harness, aid1)
    assert parse_iso(rec1["expires_at"]) - parse_iso(rec1["opened_at"]) == timedelta(seconds=600)
    clock[0] += timedelta(seconds=601)
    second = send(None)
    assert second["status"] == "awaiting_approval"
    aid2 = second["data"]["approval_id"]
    assert aid2 != aid1
    assert load_approval(harness, aid1)["status"] == "expired"
    assert load_approval(harness, aid2)["status"] == "pending"
    types = [row["type"] for row in harness.rows()]
    assert types == ["approval_opened", "approval_expired", "approval_opened"]
    pending = _head()["pending_approvals"]
    assert [item["approval_id"] for item in pending] == [aid2]
    assert harness.calls == []


def test_approved_expired_before_send_not_sent(harness, monkeypatch):
    mod = approvals()
    clock = [datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)]
    monkeypatch.setattr(mod, "_utcnow", lambda: clock[0])
    harness.seed()
    first = send(None)
    aid = first["data"]["approval_id"]
    rec = load_approval(harness, aid)
    write_decision(harness, aid, "APPROVE", after=opened_ts(rec))
    approved = send(None)
    assert approved["status"] == "approved"
    assert harness.calls == []
    assert load_approval(harness, aid)["status"] == "approved"
    clock[0] += timedelta(seconds=601)
    res = send(None, proceed=True)
    assert res["status"] == "awaiting_approval"
    assert harness.calls == []
    assert load_approval(harness, aid)["status"] == "expired"
    new_aid = res["data"]["approval_id"]
    assert new_aid != aid
    types = [row["type"] for row in harness.rows()]
    assert "approval_expired" in types and types.count("approval_opened") == 2
    assert "request_prepared" not in types


def test_changed_params_after_approval_requires_new_approval(harness):
    harness.seed()
    first = send(None)
    aid = first["data"]["approval_id"]
    rec = load_approval(harness, aid)
    write_decision(harness, aid, "APPROVE", after=opened_ts(rec))
    assert send(None)["status"] == "approved"
    with pytest.raises(ValueError, match="method 不合法"):
        send(None, proceed=True, method="PUT")
    assert harness.calls == []
    assert load_approval(harness, aid)["status"] == "approved"
    variants = [
        {"body": json.dumps({"batchNo": "B-2"})},
        {"idempotency_key": "wopmcp.job_t1.apply2"},
        {"api_path": "/staffing/open/v1/sub-mch/apply"},
    ]
    seen = {aid}
    last_variant = None
    last_aid = None
    for variant in variants:
        params = {**GATEWAY_CALL, **variant}
        res = send(None, proceed=True, **params)
        assert res["status"] == "awaiting_approval", variant
        new_aid = res["data"]["approval_id"]
        assert new_aid not in seen
        seen.add(new_aid)
        last_variant, last_aid = variant, new_aid
    assert harness.calls == []
    assert load_approval(harness, aid)["status"] == "approved"
    rec_last = load_approval(harness, last_aid)
    write_decision(harness, last_aid, "APPROVE", after=opened_ts(rec_last))
    done = send(None, proceed=True, **{**GATEWAY_CALL, **last_variant})
    assert done["status"] == "sent"
    assert len(harness.calls) == 1
    assert load_approval(harness, last_aid)["status"] == "consumed"
    assert load_approval(harness, aid)["status"] == "approved"
    prepared = [row for row in harness.rows() if row["type"] == "request_prepared"]
    assert len(prepared) == 1
    assert prepared[0]["approval_id"] == last_aid


def test_tampered_record_mac_blocks_send(harness):
    harness.seed()
    first = send(None)
    aid = first["data"]["approval_id"]
    rec = load_approval(harness, aid)
    write_decision(harness, aid, "APPROVE", after=opened_ts(rec))
    approved = send(None)
    assert approved["status"] == "approved"
    path = approval_path(harness, aid)
    tampered = {**rec, "status": "approved", "decided_at": rec["decided_at"], "request_mac": "0" * 64}
    path.write_text(json.dumps(tampered), encoding="utf-8")
    res = send(None, proceed=True)
    assert res["status"] == "awaiting_approval"
    assert res["data"]["approval_id"] != aid
    assert harness.calls == []
    assert "request_prepared" not in [row["type"] for row in harness.rows()]


def test_decision_file_mtime_and_content_validation(harness):
    harness.seed()
    first = send(None)
    aid = first["data"]["approval_id"]
    rec = load_approval(harness, aid)
    opened = opened_ts(rec)
    # 提前放好的文件（mtime 不晚于 opened_at）不算
    write_decision(harness, aid, "APPROVE", after=opened, offset=-10)
    res = send(None, proceed=True)
    assert res["status"] == "awaiting_approval" and res["data"]["approval_id"] == aid
    assert harness.calls == []
    write_decision(harness, aid, "APPROVE", after=opened, offset=0)
    res = send(None, proceed=True)
    assert res["status"] == "awaiting_approval" and harness.calls == []
    # 内容不严格匹配也不算
    for text in ["MAYBE", "approve", "APPROVE NOW", "NO"]:
        write_decision(harness, aid, text, after=opened, offset=5)
        res = send(None, proceed=True)
        assert res["status"] == "awaiting_approval", text
        assert harness.calls == []
    assert load_approval(harness, aid)["status"] == "pending"
    write_decision(harness, aid, "REJECT\n", after=opened, offset=5)
    rejected = send(None, proceed=True)
    assert rejected["status"] == "rejected"
    assert harness.calls == []
    assert load_approval(harness, aid)["status"] == "rejected"

    # 新参数是新审批单：严格 APPROVE（带换行）+ 晚于 opened_at 的 mtime 放行
    other = send(None, body=json.dumps({"batchNo": "B-other"}))
    aid2 = other["data"]["approval_id"]
    rec2 = load_approval(harness, aid2)
    write_decision(harness, aid2, "APPROVE\n", after=opened_ts(rec2), offset=5)
    sent = send(None, body=json.dumps({"batchNo": "B-other"}), proceed=True)
    assert sent["status"] == "sent"
    assert len(harness.calls) == 1


def test_approved_requires_proceed_to_send(harness):
    harness.seed()
    first = send(None)
    aid = first["data"]["approval_id"]
    rec = load_approval(harness, aid)
    write_decision(harness, aid, "APPROVE", after=opened_ts(rec))
    res = send(None)
    assert res["status"] == "approved"
    assert res["data"]["approval_id"] == aid
    assert harness.calls == []
    assert load_approval(harness, aid)["status"] == "approved"
    types = [row["type"] for row in harness.rows()]
    assert types == ["approval_opened", "approval_approved"]
    res2 = send(None, proceed=True)
    assert res2["status"] == "sent"
    assert len(harness.calls) == 1
    types = [row["type"] for row in harness.rows()]
    assert types[-2:] == ["response_received", "approval_consumed"]


def test_lifecycle_journal_and_files_invariants(harness):
    harness.seed()
    res = send(None)
    aid = res["data"]["approval_id"]
    path = approval_path(harness, aid)
    rec = load_approval(harness, aid)
    expected = {
        "approval_id", "job_id", "tool", "api_path", "level", "request_mac",
        "summary", "channel", "status", "opened_at", "expires_at", "decided_at", "send_count",
    }
    assert set(rec) == expected
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert rec["status"] == "pending" and rec["send_count"] == 0 and rec["decided_at"] is None
    assert rec["job_id"] == "job_t1" and rec["tool"] == "wop_test_write"
    assert rec["api_path"] == GATEWAY_CALL["api_path"] and rec["level"] == "W1"
    pending = _head()["pending_approvals"]
    assert [item["approval_id"] for item in pending] == [aid]

    write_decision(harness, aid, "APPROVE", after=opened_ts(rec))
    res2 = send(None, proceed=True)
    assert res2["status"] == "sent"
    rows = harness.rows()
    for row in rows:
        assert isinstance(row["seq"], int) and isinstance(row["ts"], int)
        if row["type"].startswith("approval_"):
            assert row["approval_id"] == aid
            assert row["channel"] in {"decision_file", "elicitation_form"}
            assert row["level"] == "W1"
            assert row["request_mac"] == rec["request_mac"]
    types = [row["type"] for row in rows]
    assert types.count("approval_opened") == 1
    assert types.count("approval_approved") == 1
    assert types.count("request_prepared") == 1
    assert types.count("response_received") == 1
    assert types.count("approval_consumed") == 1
    prepared = next(row for row in rows if row["type"] == "request_prepared")
    response = next(row for row in rows if row["type"] == "response_received")
    assert prepared["approval_id"] == aid and prepared["job_id"] == "job_t1"
    assert prepared["tool"] == "wop_test_write"
    assert response["pair_seq"] == prepared["seq"]
    assert response["http_status"] == 200
    head = _head()
    assert head["raw_cursor"] == rows[-1]["seq"]
    assert head["pending_approvals"] == []
    final = load_approval(harness, aid)
    assert final["status"] == "consumed" and final["send_count"] == 1 and final["decided_at"]


def test_long_strings_summary_truncated(harness):
    harness.seed()
    ctx = FakeCtx("accept", "APPROVE")
    body = json.dumps({"batchNo": "B-LONG", "remark": "A" * 5000})
    res = send(ctx, body=body)
    assert res["status"] == "sent"
    assert len(harness.calls) == 1
    message = ctx.messages[0]
    assert len(message) <= 300
    assert "A" * 50 not in message
    aid = json.loads(next((harness.bucket() / "approvals").glob("apr_*.json")).read_text(encoding="utf-8"))["approval_id"]
    rec = load_approval(harness, aid)
    assert len(rec["summary"]) <= 300
    assert "A" * 50 not in rec["summary"]
    assert "A" * 50 not in json.dumps(rec, ensure_ascii=False)
