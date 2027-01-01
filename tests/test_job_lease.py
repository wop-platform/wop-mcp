"""lease 改造：持锁准备 → 放锁发送 → 持锁落账并校验租约；同 MAC 并发只发一次。"""
import fcntl, json, os, pytest, threading, time; from approvals_helpers import load_approval, send
from jobs_helpers import Adapter, call, jobs, load_job, ready, sent; from wop_mcp import http_utils, records
def _lock_free(bucket):
    fd = os.open(bucket / "LOCK", os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB); return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)
class Gate:
    """假网关：第一次调用阻塞到 release（3s 上限），用于撑开「HTTP 在途」窗口。"""
    def __init__(self):
        self.entered, self.release, self.hits = threading.Event(), threading.Event(), 0
    def fake(self, method, url, body="", headers=None, timeout=None):
        self.hits += 1
        if self.hits == 1:
            self.entered.set(); assert self.release.wait(3)
        return '{"code":"OK"}', 200
def _thread(fn):
    box, thread = {}, threading.Thread(target=lambda: box.setdefault("res", fn())); thread.start()
    return thread, box
def test_http_sent_outside_account_lock(harness, monkeypatch):
    harness.seed(); ready(harness); bucket, seen, real_append = harness.bucket(), {}, records._append
    def spy_append(path, data):
        if b'"request_prepared"' in data: seen["lock_held_in_prepare"] = not _lock_free(bucket)
        return real_append(path, data)
    def fake(method, url, body="", headers=None, timeout=None):
        seen["request"], seen["lock_free_in_http"] = (method, url, headers), _lock_free(bucket)
        if seen["lock_free_in_http"]:
            seen["concurrent_seq"] = records._commit(lambda seq, b, s: {"type": "noop_probe"})
        return '{"code":"OK"}', 200
    monkeypatch.setattr(records, "_append", spy_append)
    monkeypatch.setattr(http_utils, "call_api_response", fake)
    assert send(None, proceed=True, **call())["status"] == "sent"
    assert (seen["lock_held_in_prepare"], seen["lock_free_in_http"]) == (True, True)
    method, url, headers = seen["request"]
    assert (method, url) == ("POST", "https://gw.example.com/staffing/open/v1/sign/create")
    assert headers["Idempotency-Key"] == "wopmcp.job_j1.apply" and headers["Authorization"].startswith("Bearer sk-wop-")
    assert seen["concurrent_seq"] > 0 and load_job(harness)["state"] == "succeeded"
def test_same_mac_concurrent_only_one_http_and_second_gets_unknown(harness, monkeypatch):
    harness.seed(); ready(harness); gate = Gate()
    monkeypatch.setattr(http_utils, "call_api_response", gate.fake)
    thread, box = _thread(lambda: send(None, proceed=True, **call())); assert gate.entered.wait(10)
    second = send(None, proceed=True, **call()); gate.release.set(); thread.join(10)
    assert not thread.is_alive() and box["res"]["status"] == "sent" and gate.hits == 1 and second["status"] == "unknown" and second["data"]["in_progress"] is True
    rec, types, job = load_approval(harness, box["res"]["data"]["approval_id"]), [r["type"] for r in harness.rows()], load_job(harness)
    assert (rec["status"], rec["send_count"], types.count("request_prepared"), types.count("approval_consumed")) == ("consumed", 1, 1, 1)
    assert (job["state"], job["attempts"], job["lease"]) == ("succeeded", 1, None)
def test_settle_rejected_after_lease_takeover(harness, monkeypatch):
    mod, box = jobs(), {"t": time.time()}; monkeypatch.setattr(mod, "now", lambda: box["t"])
    harness.seed(); aid = ready(harness); gate = Gate()
    monkeypatch.setattr(http_utils, "call_api_response", gate.fake)
    thread, first = _thread(lambda: send(None, proceed=True, **call())); assert gate.entered.wait(10)
    box["t"] += 61.0  # 发送租约 until = now + max(60, 15×2) 已过期
    second = send(None, proceed=True, **call()); gate.release.set(); thread.join(10)
    assert not thread.is_alive() and second["status"] == "sent" and first["res"]["status"] == "lease_lost"
    rows = harness.rows(); types = [r["type"] for r in rows]
    prep, rej = [r for r in rows if r["type"] == "request_prepared"], next(r for r in rows if r["type"] == "lease_rejected")
    assert (types.count("request_prepared"), types.count("response_received"), types.count("lease_rejected"), types.count("approval_consumed")) == (2, 1, 1, 1)
    assert (rej["job_id"], rej["pair_seq"], rej["approval_id"], load_approval(harness, aid)["send_count"]) == ("job_j1", prep[0]["seq"], aid, 2)
    job = load_job(harness)
    assert (job["state"], job["attempts"], job["lease"]) == ("succeeded", 2, None) and job["final"] is not None
def test_lease_released_after_failure_and_w0_direct(harness):
    harness.seed(); aid, res = sent(harness, reply=http_utils.ApiCallError("network down"))
    assert res["status"] == "failed" and res["data"]["approval_id"] == aid; job = load_job(harness)
    assert (job["state"], job["lease"], job["attempts"]) == ("unknown", None, 1)
    harness.reply, harness.status = "{}", 200
    w0 = {"tool": "wop_test_write", "job_id": "job_w0", "api_path": "/staffing/open/v1/payment/calc", "body": json.dumps({"amount": 100}), "idempotency_key": "wopmcp.job_w0.calc"}
    assert send(None, **w0)["status"] == "sent" and len(harness.calls) == 2
    job0 = load_job(harness, "job_w0")
    assert (job0["state"], job0["approval_id"]) == ("succeeded", None) and [p.stem for p in (harness.bucket() / "approvals").glob("apr_*.json")] == [aid]
    again = send(None, **w0)
    assert (again["status"], again["data"]["job_state"]) == ("terminal", "succeeded") and len(harness.calls) == 2

@pytest.mark.parametrize("expired", [False, True])
def test_settle_requires_unexpired_lease(harness, monkeypatch, expired):
    mod, box = jobs(), {"t": time.time()}; monkeypatch.setattr(mod, "now", lambda: box["t"])
    harness.seed(); aid = ready(harness); gate = Gate(); monkeypatch.setattr(http_utils, "call_api_response", gate.fake)
    thread, res = _thread(lambda: send(None, proceed=True, **call())); assert gate.entered.wait(10)
    box["t"] += 61.0 if expired else 0.0  # 发送租约 until = now + max(60, 15×2)；expired 时已过期但无人接管
    gate.release.set(); thread.join(10); assert not thread.is_alive()
    job, rec, rows = load_job(harness), load_approval(harness, aid), harness.rows()
    types = [r["type"] for r in rows]; prep = next(r for r in rows if r["type"] == "request_prepared")
    assert res["res"]["status"] == ("lease_lost" if expired else "sent") and (job["state"], rec["status"], rec["send_count"]) == (("unknown", "approved", 1) if expired else ("succeeded", "consumed", 1))
    assert (types.count("request_prepared"), types.count("response_received"), types.count("lease_rejected"), types.count("approval_consumed")) == ((1, 0, 1, 0) if expired else (1, 1, 0, 1))
    if not expired:  # 租约未过期、未被接管：2xx 正常落账
        return
    rej = next(r for r in rows if r["type"] == "lease_rejected")
    assert rej["pair_seq"] == prep["seq"] and not [r for r in rows if r["type"] == "response_received" and r["pair_seq"] == prep["seq"]]
    assert (job["attempts"], job["next_check_at"]) == (1, None)  # 仍 unknown 且无下次检查时间 → 由 tick 兜底对账
    ad = Adapter({"verdict": "done"}); assert mod.tick(adapter=ad, at=box["t"] + 1.0) == [{"job_id": "job_j1", "from": "unknown", "to": "succeeded", "reason": "reconcile.done"}] and ad.seen == ["job_j1"]
