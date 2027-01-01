"""安全与可靠性：金丝雀脱敏、失败重试、并发、崩溃恢复、决定文件攻击面。"""
from __future__ import annotations

import json
import multiprocessing as mp
import os
import subprocess
import sys
import time

import pytest

from approvals_helpers import (
    FakeCtx,
    approval_path,
    decision_path,
    load_approval,
    opened_ts,
    send,
    write_decision,
)
from wop_mcp import http_utils

PRIVATE_KEY = chr(45) * 5 + "BEGIN RSA PRIVATE KEY" + chr(45) * 5 + chr(10) + "MIIE" + "A" * 120 + chr(10) + chr(45) * 5 + "END RSA PRIVATE KEY" + chr(45) * 5
CANARY_TOKEN = "sk-wop-" + "Z" * 43
COOKIE = chr(123) * 2 + "SECRET_CANARY" + chr(125) * 2 + "; csrftoken=" + "Q" * 32
ID_NO = "11010119900307001X"
MOBILE = "1" + "3" + "80013" + "8000"
ACCOUNT_NAME = "金丝雀账户"


def test_canary_redaction_everywhere(harness):
    harness.seed()
    body = json.dumps(
        {
            "batchNo": "B-CANARY-1",
            "token": CANARY_TOKEN,
            "cookie": COOKIE,
            "privateKey": PRIVATE_KEY,
            "idCard": ID_NO,
            "mobile": MOBILE,
            "accountName": ACCOUNT_NAME,
            "remark": f"联系 {MOBILE} 身份证 {ID_NO}",
        },
        ensure_ascii=False,
    )
    harness.reply = json.dumps(
        {
            "code": "0000",
            "traceId": "tr-canary",
            "data": {
                "idCard": ID_NO,
                "mobile": MOBILE,
                "privateKey": PRIVATE_KEY,
                "cookie": COOKIE,
                "token": CANARY_TOKEN,
                "accountName": ACCOUNT_NAME,
            },
        },
        ensure_ascii=False,
    )
    ctx = FakeCtx("accept", "APPROVE")
    res = send(ctx, body=body)
    # 先证明请求确实走到了网关，响应也确实拿到了
    assert res["status"] == "sent"
    assert len(harness.calls) == 1
    assert harness.calls[0]["body"] == body
    assert ID_NO in harness.reply
    result_text = json.dumps(res, ensure_ascii=False)
    assert "tr-canary" in result_text

    raw = harness.raw().decode("utf-8", errors="ignore")
    assert "B-CANARY-1" in raw and "tr-canary" in raw
    forbidden = [
        PRIVATE_KEY,
        chr(45) * 5 + "BEGIN RSA PRIVATE KEY",
        CANARY_TOKEN,
        COOKIE,
        "SECRET_CANARY",
        ID_NO,
        MOBILE,
        ACCOUNT_NAME,
        "sk-wop-" + "a" * 43,
    ]
    for secret in forbidden:
        assert secret not in raw, secret
        assert secret not in result_text, secret
    types = [row["type"] for row in harness.rows()]
    assert "request_prepared" in types and "response_received" in types
    record = json.loads(next((harness.bucket() / "approvals").glob("apr_*.json")).read_text(encoding="utf-8"))
    record_text = json.dumps(record, ensure_ascii=False)
    for secret in forbidden:
        assert secret not in record_text
    assert len(record["summary"]) <= 300


def test_retry_after_send_failure_within_ttl(harness):
    harness.seed()
    first = send(None)
    aid = first["data"]["approval_id"]
    rec = load_approval(harness, aid)
    write_decision(harness, aid, "APPROVE", after=opened_ts(rec))
    approved = send(None)
    assert approved["status"] == "approved"
    harness.calls.clear()

    harness.reply = http_utils.ApiCallError("network down")
    failed = send(None, proceed=True)
    assert failed["status"] == "failed"
    assert failed["data"]["approval_id"] == aid
    assert len(harness.calls) == 1
    rec1 = load_approval(harness, aid)
    assert rec1["status"] == "approved" and rec1["send_count"] == 1
    rows = harness.rows()
    types = [row["type"] for row in rows]
    assert types[-1] == "request_failed" and "approval_consumed" not in types
    prepared = [row for row in rows if row["type"] == "request_prepared"]
    failed_row = rows[-1]
    assert failed_row["pair_seq"] == prepared[-1]["seq"]

    harness.reply = '{"code":"OK"}'
    harness.status = 200
    ok = send(None, proceed=True)
    assert ok["status"] == "sent"
    assert len(harness.calls) == 2
    rec2 = load_approval(harness, aid)
    assert rec2["status"] == "consumed" and rec2["send_count"] == 2
    rows = harness.rows()
    assert [row["type"] for row in rows].count("request_prepared") == 2
    assert [row["type"] for row in rows].count("approval_consumed") == 1
    assert [row["type"] for row in rows].count("approval_opened") == 1


def test_http_error_response_keeps_approval_retryable(harness):
    harness.seed()
    first = send(None)
    aid = first["data"]["approval_id"]
    rec = load_approval(harness, aid)
    write_decision(harness, aid, "APPROVE", after=opened_ts(rec))
    assert send(None)["status"] == "approved"
    harness.calls.clear()
    harness.reply = http_utils.ApiCallError("HTTP 500", status=500, body='{"code":"ERR"}')
    failed = send(None, proceed=True)
    assert failed["status"] == "failed"
    assert len(harness.calls) == 1
    rows = harness.rows()
    types = [row["type"] for row in rows]
    assert types[-1] == "response_received"
    response_row = rows[-1]
    assert response_row["http_status"] == 500
    assert response_row["pair_seq"] == [r for r in rows if r["type"] == "request_prepared"][-1]["seq"]
    assert "approval_consumed" not in types
    assert load_approval(harness, aid)["status"] == "approved"
    assert load_approval(harness, aid)["send_count"] == 1
    harness.reply = '{"code":"OK"}'
    harness.status = 200
    assert send(None, proceed=True)["status"] == "sent"
    assert len(harness.calls) == 2
    assert load_approval(harness, aid)["status"] == "consumed"


def test_decision_file_symlink_and_oversize_rejected(harness, tmp_path):
    harness.seed()
    first = send(None)
    aid = first["data"]["approval_id"]
    rec = load_approval(harness, aid)
    stamp = opened_ts(rec) + 5
    target = tmp_path / "evil-approve.txt"
    target.write_text("APPROVE", encoding="utf-8")
    os.utime(target, (stamp, stamp))
    link = decision_path(harness, aid)
    link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, link)
    res = send(None, proceed=True)
    assert res["status"] == "awaiting_approval" and res["data"]["approval_id"] == aid
    assert harness.calls == []
    link.unlink()
    link.write_text("APPROVE" + " " * 200, encoding="utf-8")
    os.utime(link, (stamp, stamp))
    res = send(None, proceed=True)
    assert res["status"] == "awaiting_approval" and harness.calls == []
    assert load_approval(harness, aid)["status"] == "pending"
    write_decision(harness, aid, "APPROVE", after=opened_ts(rec))
    assert send(None, proceed=True)["status"] == "sent"
    assert len(harness.calls) == 1


def _child_open(barrier, queue):
    import asyncio

    from wop_mcp import approvals

    barrier.wait(15)
    res = asyncio.run(
        approvals.send_write(
            None,
            tool="wop_test_write",
            job_id="job_t1",
            api_path="/staffing/open/v1/sign/create",
            method="POST",
            body=json.dumps({"batchNo": "B-1"}),
            idempotency_key="wopmcp.job_t1.apply",
        )
    )
    queue.put(res["data"]["approval_id"])


def test_concurrent_open_creates_single_approval(harness):
    harness.seed()
    ctx = mp.get_context("fork")
    barrier = ctx.Barrier(2)
    queue = ctx.Queue()
    procs = [ctx.Process(target=_child_open, args=(barrier, queue)) for _ in range(2)]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(30)
    assert [proc.exitcode for proc in procs] == [0, 0]
    ids = {queue.get(timeout=5), queue.get(timeout=5)}
    assert len(ids) == 1
    aid = ids.pop()
    files = list((harness.bucket() / "approvals").glob("apr_*.json"))
    assert len(files) == 1 and files[0].stem == aid
    types = [row["type"] for row in harness.rows()]
    assert types.count("approval_opened") == 1
    assert harness.calls == []


def _child_proceed(barrier, queue, hits_path):
    import asyncio

    from wop_mcp import approvals, http_utils

    def fake(method, url, body="", headers=None, timeout=None):
        fd = os.open(hits_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, b"hit\n")
            os.fsync(fd)
        finally:
            os.close(fd)
        time.sleep(0.4)  # 撑开 HTTP 在途窗口：并发的第二个 proceed 看到发送租约持有时不得再发
        return http_utils.ApiResponse('{"code":"OK"}', 200)

    http_utils.call_api_response = fake
    barrier.wait(15)
    res = asyncio.run(
        approvals.send_write(
            None,
            tool="wop_test_write",
            job_id="job_t1",
            api_path="/staffing/open/v1/sign/create",
            method="POST",
            body=json.dumps({"batchNo": "B-1"}),
            idempotency_key="wopmcp.job_t1.apply",
            proceed=True,
        )
    )
    queue.put(res["status"])


def test_concurrent_proceed_sends_once(harness, tmp_path):
    harness.seed()
    first = send(None)
    aid = first["data"]["approval_id"]
    rec = load_approval(harness, aid)
    write_decision(harness, aid, "APPROVE", after=opened_ts(rec))
    assert send(None)["status"] == "approved"
    harness.calls.clear()
    hits = tmp_path / "hits.txt"
    ctx = mp.get_context("fork")
    barrier = ctx.Barrier(2)
    queue = ctx.Queue()
    procs = [ctx.Process(target=_child_proceed, args=(barrier, queue, str(hits))) for _ in range(2)]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(30)
    assert [proc.exitcode for proc in procs] == [0, 0]
    statuses = {queue.get(timeout=5), queue.get(timeout=5)}
    # 发送租约在途：另一并发 proceed 不重复发 HTTP，返回 unknown（结果待对账）而非 consumed
    assert statuses == {"sent", "unknown"}
    assert hits.read_text(encoding="utf-8").splitlines() == ["hit"]
    final = load_approval(harness, aid)
    assert final["status"] == "consumed" and final["send_count"] == 1
    rows = harness.rows()
    assert [row["type"] for row in rows].count("request_prepared") == 1
    assert [row["type"] for row in rows].count("approval_consumed") == 1
    assert harness.calls == []


def test_crash_after_open_recovers_without_duplicate(harness):
    harness.seed()
    script = (
        "import asyncio, json, os\n"
        "from wop_mcp import approvals\n"
        "res = asyncio.run(approvals.send_write(None, tool='wop_test_write', "
        "job_id='job_crash', api_path='/staffing/open/v1/sign/create', method='POST', "
        "body=json.dumps({'batchNo': 'B-C'}), idempotency_key='wopmcp.job_crash.apply'))\n"
        "print(json.dumps(res), flush=True)\n"
        "os._exit(137)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=os.environ.copy(),
        timeout=30,
    )
    assert proc.returncode == 137, proc.stderr
    lines = [line for line in proc.stdout.splitlines() if line.startswith("{")]
    assert lines, proc.stdout + proc.stderr
    res = json.loads(lines[-1])
    assert res["status"] == "awaiting_approval"
    aid = res["data"]["approval_id"]
    rec = load_approval(harness, aid)
    assert rec["status"] == "pending"
    rows = harness.rows()
    assert [row["type"] for row in rows] == ["approval_opened"]
    assert harness.calls == []
    assert len(list((harness.bucket() / "approvals").glob("apr_*.json"))) == 1
    write_decision(harness, aid, "APPROVE", after=opened_ts(rec))
    res2 = send(None, job_id="job_crash", body=json.dumps({"batchNo": "B-C"}),
                idempotency_key="wopmcp.job_crash.apply", proceed=True)
    assert res2["status"] == "sent"
    assert res2["data"]["approval_id"] == aid
    assert len(harness.calls) == 1
    rows = harness.rows()
    assert [row["type"] for row in rows].count("approval_opened") == 1
    assert len(list((harness.bucket() / "approvals").glob("apr_*.json"))) == 1
    assert load_approval(harness, aid)["status"] == "consumed"
