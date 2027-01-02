"""job 引擎：12 态状态机、提交协议与崩溃恢复、租约/退避/ticker、对账与尾部修复。"""
import json, os, subprocess, sys, threading, time; import pytest
from approvals_helpers import FakeCtx, load_approval, opened_ts, send, write_decision
from jobs_helpers import Adapter, call, jobs, load_job, ready, seed_job, sent
from wop_mcp import http_utils, records
STATES = ("pending_approval", "ready", "unknown", "running", "waiting_human", "waiting_review", "succeeded", "partial_failed", "failed", "rejected", "cancelled", "expired")
TERMINAL = {"succeeded", "partial_failed", "failed", "cancelled"}
EDGES = {"pending_approval": "ready rejected expired unknown", "ready": "unknown expired pending_approval",
         "unknown": "ready pending_approval running waiting_human waiting_review succeeded partial_failed failed expired",
         "running": "succeeded partial_failed failed waiting_human waiting_review expired", "waiting_human": "running succeeded cancelled expired",
         "waiting_review": "running succeeded failed expired", "rejected": "pending_approval", "expired": "pending_approval"}
ILLEGAL = [("succeeded", "running"), ("partial_failed", "ready"), ("failed", "unknown"), ("cancelled", "running"), ("ready", "succeeded"), ("ready", "running"), ("pending_approval", "succeeded"), ("running", "ready"), ("unknown", "cancelled"), ("unknown", "pending_approval_x"), ("waiting_human", "failed"), ("waiting_review", "cancelled"), ("rejected", "ready"), ("expired", "unknown")]
CHILD_PRELUDE = "import asyncio, json, os, sys\nfrom wop_mcp import approvals, http_utils\n"
CRASH_HOOK = "def boom(*a, **k): os._exit(137)\nhttp_utils.call_api_response = boom"
def _child(extra: str, **env):
    return subprocess.run([sys.executable, "-c", CHILD_PRELUDE + extra], capture_output=True, text=True, env={**os.environ, **env}, timeout=60)
def _crash_send(hook: str):
    return _child(hook + "\nasyncio.run(approvals.send_write(None, tool='wop_test_write', job_id='job_j1', api_path='/staffing/open/v1/sign/create', method='POST', body=json.dumps({'batchNo': 'B-J1'}), idempotency_key='wopmcp.job_j1.apply', proceed=True))\n")
def _clock(monkeypatch):
    mod, box = jobs(), {"t": time.time()}; monkeypatch.setattr(mod, "now", lambda: box["t"])
    monkeypatch.setattr(mod, "uniform", lambda lo, hi: hi); return box
def _unknown_job(harness, monkeypatch):
    """真实走一遍「ready → 发写失败 → unknown」，返回 (aid, clock)。"""; box, aid = _clock(monkeypatch), ready(harness)
    harness.reply = http_utils.ApiCallError("network down")
    assert send(None, proceed=True, **call())["status"] == "failed"; return aid, box
def test_state_machine_legal_edges_and_illegal_rejected(monkeypatch):
    mod = jobs(); _clock(monkeypatch); tr = mod.transition
    assert tuple(mod.STATES) == STATES and mod.TERMINAL == TERMINAL
    assert {k: set(v) for k, v in mod.TRANSITIONS.items()} == {k: set(v.split()) for k, v in EDGES.items()}
    for src, targets in EDGES.items():
        for dst in targets.split():
            new = tr({"job_id": "j", "state": src, "polls": 2}, dst, at=1000.0, reason="t")
            assert (new["state"], new["updated_at"]) == (dst, mod.iso(1000.0)) and "since" in new
    with pytest.raises(mod.IllegalTransition):
        tr({"job_id": "j", "state": "ready"}, "no_such_state")
    for src, dst in ILLEGAL:
        with pytest.raises(mod.IllegalTransition): tr({"job_id": "j", "state": src}, dst, at=1000.0)
    same = tr({"job_id": "j", "state": "ready", "lease": {"owner": "x"}}, "ready", at=1000.0)
    assert same["state"] == "ready" and same["lease"] == {"owner": "x"}
    run = tr({"job_id": "j", "state": "unknown", "polls": 3}, "running", at=1000.0)
    assert (run["ttl_at"], run["next_check_at"], run["polls"]) == (1000.0 + 6 * 3600, 1005.0, 0)
    waits = [tr({"job_id": "j", "state": "running"}, d, at=1000.0) for d in ("waiting_human", "waiting_review")]
    assert [(w["ttl_at"], w["next_check_at"]) for w in waits] == [(1000.0 + 7 * 86400, 1000.0 + 1800), (1000.0 + 14 * 86400, 1000.0 + 1800)]
    unk = tr({"job_id": "j", "state": "ready"}, "unknown", at=1000.0)
    fin = tr({"job_id": "j", "state": "unknown"}, "succeeded", at=1000.0, reason="done")
    back = tr({"job_id": "j", "state": "rejected", "lease": {"owner": "x"}}, "pending_approval", at=1.0)
    assert (unk["next_check_at"], unk["ttl_at"]) == (1005.0, 1000.0 + 6 * 3600) and (fin["final"], fin["next_check_at"]) == ({"reason": "done"}, None)
    assert back["lease"] is None and back["ttl_at"] is None
def test_lease_until_poll_delay_and_clock():
    mod = jobs(); assert [mod.lease_until(1000.0, i) for i in (5.0, 1800.0, 100.0)] == [1060.0, 4600.0, 1200.0]
    assert [mod.poll_delay(n) for n in (0, 1, 2, 6, 7, 20)] == [5.0, 10.0, 20.0, 300.0, 300.0, 300.0]
    assert mod.iso(0) == "1970-01-01T00:00:00.000000Z" and abs(mod.now() - time.time()) < 5
    assert 2.5 <= mod.uniform(2.5, 5.0) <= 5.0
def test_submit_protocol_pairs_once_and_job_succeeds(harness):
    harness.seed(); aid, res = sent(harness, reply='{"code":"OK","traceId":"t-1"}')
    assert res["status"] == "sent" and res["data"]["approval_id"] == aid; rows = harness.rows()
    prep, resp = [r for r in rows if r["type"] == "request_prepared"], [r for r in rows if r["type"] == "response_received"]
    assert len(prep) == 1 and len(resp) == 1 and resp[0]["pair_seq"] == prep[0]["seq"]
    assert harness.calls[0]["headers"]["Idempotency-Key"] == "wopmcp.job_j1.apply"
    job = load_job(harness)
    assert (job["state"], job["attempts"], job["lease"], job["approval_id"]) == ("succeeded", 1, None, aid)
    assert (job["request"]["method"], job["request"]["idempotency_key"]) == ("POST", "wopmcp.job_j1.apply")
    head = json.loads((harness.bucket() / "HEAD.json").read_text(encoding="utf-8"))
    assert head["active_jobs"] == [] and [x["job_id"] for x in head["recent_done"]] == ["job_j1"]
    assert load_approval(harness, aid)["status"] == "consumed"
    again = send(None, proceed=True, **call())
    assert again["status"] == "consumed" and len(harness.calls) == 1
def test_job_follows_approval_states_and_rejected_reapproval_reuses_key(harness):
    harness.seed(); first = send(None, **call())
    assert first["status"] == "awaiting_approval" and load_job(harness)["state"] == "pending_approval"
    assert send(FakeCtx("accept", "REJECT"), **call())["status"] == "rejected" and load_job(harness)["state"] == "rejected"
    reopened = send(None, **call()); aid = reopened["data"]["approval_id"]
    assert reopened["status"] == "awaiting_approval" and load_job(harness)["state"] == "pending_approval" and aid != first["data"]["approval_id"]
    write_decision(harness, aid, "APPROVE", after=opened_ts(load_approval(harness, aid)))
    assert send(None, **call())["status"] == "approved" and load_job(harness)["state"] == "ready"
    assert send(None, proceed=True, **call())["status"] == "sent"
    assert harness.calls[0]["headers"]["Idempotency-Key"] == "wopmcp.job_j1.apply" and load_job(harness)["state"] == "succeeded"
    prepared = [r for r in harness.rows() if r["type"] == "request_prepared"]
    assert len(prepared) == 1 and prepared[0]["approval_id"] == aid
def test_ready_job_not_auto_sent_on_recover(harness, monkeypatch):
    _clock(monkeypatch); harness.seed(); aid = ready(harness); job = load_job(harness)
    assert (job["state"], job["lease"], job["approval_id"]) == ("ready", None, aid)
    head = json.loads((harness.bucket() / "HEAD.json").read_text(encoding="utf-8"))
    assert head["active_jobs"] == [{"job_id": "job_j1", "state": "ready", "updated_at": job["updated_at"]}]
    assert jobs().recover(adapter=Adapter({"verdict": "found"})) == {"repaired": [], "polled": []}
    assert harness.calls == [] and load_job(harness)["state"] == "ready"
def test_crash_after_request_prepared_repaired_to_unknown_without_resend(harness, monkeypatch):
    mod = jobs(); _clock(monkeypatch); harness.seed(); ready(harness); proc = _crash_send(CRASH_HOOK)
    assert proc.returncode == 137, proc.stderr; job = load_job(harness)
    assert (job["state"], job["attempts"]) == ("unknown", 1) and job["lease"]["owner"] and harness.calls == []
    mod.save(harness.bucket(), {**job, "state": "ready", "lease": None, "since": job["since"]})
    prepared, before = next(r for r in harness.rows() if r["type"] == "request_prepared"), len(harness.rows())
    assert mod.repair_tail() == [{"job_id": "job_j1", "pair_seq": prepared["seq"], "from": "ready", "to": "unknown"}]
    rows = harness.rows()
    assert len(rows) == before + 1 and harness.calls == [] and rows[-1]["type"] == "journal_repaired"
    assert (rows[-1]["job_id"], rows[-1]["pair_seq"], rows[-1]["tool"]) == ("job_j1", prepared["seq"], "wop_test_write")
    assert load_job(harness)["state"] == "unknown" and load_job(harness)["lease"] is None
    assert mod.repair_tail() == [] and len(harness.rows()) == len(rows) and harness.calls == []
def test_crash_after_unknown_no_resend_only_reconcile(harness, monkeypatch):
    mod, box = jobs(), _clock(monkeypatch); harness.seed(); ready(harness)
    assert _crash_send(CRASH_HOOK).returncode == 137; job = load_job(harness)
    assert (job["state"], job["attempts"], job["next_check_at"]) == ("unknown", 1, None)
    out = mod.recover(adapter=Adapter({"verdict": "found"}))
    prep_seq = next(r for r in harness.rows() if r["type"] == "request_prepared")["seq"]
    assert out == {"repaired": [{"job_id": "job_j1", "pair_seq": prep_seq, "from": "unknown", "to": "unknown"}], "polled": []} and harness.calls == []
    job = load_job(harness); assert job["next_check_at"] == box["t"] + 5.0 and job["lease"]["owner"]
    box["t"] = job["next_check_at"]
    assert mod.tick(adapter=Adapter({"verdict": "found"})) == [{"job_id": "job_j1", "to": "unknown", "reason": "leased"}] and harness.calls == []
    box["t"] = job["lease"]["until"] + 1
    assert mod.tick(adapter=Adapter({"verdict": "found"}))[-1]["to"] == "running" and harness.calls == []
    job = load_job(harness)
    assert (job["state"], job["attempts"], job["next_check_at"]) == ("running", 1, box["t"] + 5.0)
    box["t"] = job["next_check_at"]
    assert mod.tick(adapter=Adapter({"verdict": "done"}))[-1]["to"] == "succeeded"
    assert harness.calls == [] and load_job(harness)["attempts"] == 1
def test_crash_recovery_missing_goes_ready_and_resends_only_on_explicit_proceed(harness, monkeypatch):
    mod, box = jobs(), _clock(monkeypatch); harness.seed(); aid = ready(harness)
    assert _crash_send(CRASH_HOOK).returncode == 137
    prep_seq = next(r for r in harness.rows() if r["type"] == "request_prepared")["seq"]
    assert mod.recover(adapter=Adapter({"verdict": "missing"})) == {"repaired": [{"job_id": "job_j1", "pair_seq": prep_seq, "from": "unknown", "to": "unknown"}], "polled": []}
    box["t"] = load_job(harness)["lease"]["until"] + 1  # 崩溃遗留发送租约到期后才 probe；审批（600s）未过期、attempts=1
    assert mod.tick(adapter=Adapter({"verdict": "missing"})) == [{"job_id": "job_j1", "from": "unknown", "to": "ready", "reason": "reconcile.missing"}]
    job = load_job(harness)
    assert (job["state"], job["attempts"], job["request"]["idempotency_key"], job["approval_id"], harness.calls) == ("ready", 1, "wopmcp.job_j1.apply", aid, [])  # T33：不自动重发
    harness.reply, harness.status = "{}", 200
    assert send(None, proceed=True, **call())["status"] == "sent" and harness.calls[-1]["headers"]["Idempotency-Key"] == "wopmcp.job_j1.apply"
    assert (load_job(harness)["state"], load_job(harness)["attempts"], load_approval(harness, aid)["status"]) == ("succeeded", 2, "consumed")
def test_reconcile_missing_retries_once_then_exhausted(harness, monkeypatch):
    mod = jobs(); harness.seed(); aid, box = _unknown_job(harness, monkeypatch); job = load_job(harness)
    assert (job["state"], job["attempts"], job["next_check_at"]) == ("unknown", 1, box["t"] + 5.0)
    box["t"] = job["next_check_at"]
    assert mod.tick(adapter=Adapter({"verdict": "missing"})) == [{"job_id": "job_j1", "from": "unknown", "to": "ready", "reason": "reconcile.missing"}]
    harness.reply = http_utils.ApiCallError("network down")
    assert send(None, proceed=True, **call())["status"] == "failed"
    assert [c["headers"]["Idempotency-Key"] for c in harness.calls] == ["wopmcp.job_j1.apply"] * 2
    job = load_job(harness)
    assert (job["state"], job["attempts"], job["approval_id"]) == ("unknown", 2, aid)
    box["t"] = job["next_check_at"]
    assert mod.tick(adapter=Adapter({"verdict": "missing"})) == [{"job_id": "job_j1", "from": "unknown", "to": "failed", "reason": "retry_exhausted"}]
    assert len(harness.calls) == 2
    seed_job(harness, job_id="job_noaid", state="unknown", next_check_at=box["t"], ttl_at=box["t"] + 60.0)
    assert mod.tick(adapter=Adapter({"verdict": "missing"}))[0]["to"] == "ready"
def test_reconcile_missing_with_expired_approval_requires_reapproval(harness, monkeypatch):
    mod = jobs(); harness.seed(); aid, box = _unknown_job(harness, monkeypatch)
    box["t"] += 700.0  # 超过审批 expires_at（600s），未到任务 TTL（6h）
    assert mod.tick(adapter=Adapter({"verdict": "missing"})) == [{"job_id": "job_j1", "from": "unknown", "to": "pending_approval", "reason": "reconcile.missing.reapproval"}]
    assert load_job(harness)["approval_id"] == aid and len(harness.calls) == 1
    seed_job(harness, job_id="job_ghost", state="unknown", approval_id="apr_missing", next_check_at=box["t"], ttl_at=box["t"] + 60.0)
    assert mod.tick(adapter=Adapter({"verdict": "missing"}))[0]["to"] == "pending_approval"
def test_unclear_backoff_reaches_ttl_expired_with_attention(harness, monkeypatch):
    mod, pairs = jobs(), []; box = _clock(monkeypatch)
    monkeypatch.setattr(mod, "uniform", lambda lo, hi: pairs.append((lo, hi)) or hi); harness.seed()
    seed_job(harness, job_id="job_u", state="unknown", next_check_at=box["t"], ttl_at=box["t"] + 40.0)
    assert mod.tick() == [{"job_id": "job_u", "to": "unknown", "reason": "wait", "next_check_at": box["t"] + 10.0}] and pairs[-1] == (5.0, 10.0)
    job = load_job(harness, "job_u")
    assert (job["polls"], job["lease"], job["last_poll"]) == (1, None, mod.iso(box["t"])) and mod.tick() == []
    for expected, polls in [((10.0, 20.0), 2), ((20.0, 40.0), 3)]:
        box["t"] = load_job(harness, "job_u")["next_check_at"]; mod.tick()
        assert pairs[-1] == expected and load_job(harness, "job_u")["polls"] == polls
    box["t"] = load_job(harness, "job_u")["next_check_at"]; ad = Adapter({"verdict": "found"})
    assert mod.tick(adapter=ad) == [{"job_id": "job_u", "from": "unknown", "to": "expired", "reason": "ttl_expired"}]
    head = json.loads((harness.bucket() / "HEAD.json").read_text(encoding="utf-8"))
    assert ad.seen == [] and load_job(harness, "job_u")["state"] == "expired" and head["attention"] == [{"job_id": "job_u", "reason": "job.unknown", "at": mod.iso(box["t"])}]
    assert [r["type"] for r in harness.rows()].count("job_transition") == 1
def test_adapter_verdicts_for_running_and_waiting(harness, monkeypatch):
    mod = jobs(); box = _clock(monkeypatch); harness.seed()
    seed_job(harness, job_id="job_w", state="waiting_human", next_check_at=box["t"], ttl_at=box["t"] + 9e9)
    ad = Adapter(RuntimeError("probe down"))
    assert mod.tick(adapter=ad)[0]["reason"] == "wait" and ad.seen == ["job_w"]
    job = load_job(harness, "job_w")
    assert (job["state"], job["next_check_at"], job["polls"]) == ("waiting_human", box["t"] + 1800, 1)
    box["t"] = job["next_check_at"]
    assert mod.tick(adapter=Adapter({"verdict": "found"}))[0]["reason"] == "wait" and load_job(harness, "job_w")["state"] == "waiting_human"
    box["t"] += 1800; assert mod.tick(adapter=Adapter({"verdict": "done"}))[0]["to"] == "succeeded"
    seed_job(harness, job_id="job_r", state="running", next_check_at=box["t"], ttl_at=box["t"] + 9e9)
    assert mod.tick(adapter=Adapter({"verdict": "found", "state": "waiting_review"}))[0]["to"] == "waiting_review"
    job = load_job(harness, "job_r")
    assert (job["ttl_at"], job["next_check_at"]) == (box["t"] + 14 * 86400, box["t"] + 1800)
    box["t"] = job["next_check_at"]
    assert mod.tick(adapter=Adapter({"verdict": "failed", "reason": "biz.fail"}))[0] == {"job_id": "job_r", "from": "waiting_review", "to": "failed", "reason": "biz.fail"}
    seed_job(harness, job_id="job_i", state="running", next_check_at=box["t"], ttl_at=box["t"] + 9e9)
    assert mod.tick(adapter=Adapter({"verdict": "found", "state": "pending_approval"}))[0]["reason"] == "illegal" and load_job(harness, "job_i")["state"] == "running"
    seed_job(harness, job_id="job_i", state="succeeded")
    seed_job(harness, job_id="job_ra", state="running", next_check_at=box["t"], ttl_at=box["t"] + 9e9)
    mod.tick(adapter=Adapter({"verdict": "unclear", "retry_after": 77.0}))
    assert load_job(harness, "job_ra")["next_check_at"] == box["t"] + 77.0
    seed_job(harness, job_id="job_t", state="running", next_check_at=box["t"] + 50, ttl_at=box["t"] + 10.0)
    box["t"] += 20.0; ad = Adapter({"verdict": "done"})
    assert mod.tick(adapter=ad) == [{"job_id": "job_t", "from": "running", "to": "expired", "reason": "ttl_expired"}] and ad.seen == []
def test_tick_bounded_to_three_and_lease_skip_takeover_and_lost(harness, monkeypatch):
    mod, box = jobs(), _clock(monkeypatch); harness.seed()
    for i in range(5):
        seed_job(harness, job_id=f"job_{i}", state="running", next_check_at=box["t"], ttl_at=box["t"] + 3600.0)
    seed_job(harness, job_id="job_leased", state="unknown", next_check_at=box["t"], ttl_at=box["t"] + 3600.0, lease={"owner": "other", "until": box["t"] + 60.0})
    ad = Adapter(*[{"verdict": "done"}] * 9); out = mod.tick(adapter=ad)
    assert ad.seen == ["job_0", "job_1", "job_2"] and [o["to"] for o in out] == ["succeeded"] * 3
    out = mod.tick(adapter=ad)
    assert ad.seen == ["job_0", "job_1", "job_2", "job_3", "job_4"] and out[-1]["reason"] == "leased" and [o["to"] for o in out[:2]] == ["succeeded", "succeeded"]
    dock = load_job(harness, "job_leased"); assert dock["state"] == "unknown" and dock["polls"] == 0
    box["t"] = dock["lease"]["until"]
    assert mod.tick(adapter=Adapter({"verdict": "found"})) == [{"job_id": "job_leased", "from": "unknown", "to": "running", "reason": "reconcile.found"}]
    assert load_job(harness, "job_leased")["state"] == "running" and load_job(harness, "job_leased")["lease"] is None
    class Intruder:
        def probe(self, job):
            cur = mod.load(harness.bucket(), job["job_id"])
            mod.save(harness.bucket(), {**cur, "lease": {"owner": "intruder", "until": box["t"] + 60.0}})
            return {"verdict": "done"}
    seed_job(harness, job_id="job_x", state="running", next_check_at=box["t"], ttl_at=box["t"] + 3600.0)
    assert mod.tick(adapter=Intruder())[-1]["reason"] == "lease_lost" and load_job(harness, "job_x")["state"] == "running"
def test_unknown_without_next_check_is_polled_by_tick_unless_lease_alive(harness, monkeypatch):
    mod, box = jobs(), _clock(monkeypatch); harness.seed()
    seed_job(harness, state="unknown", next_check_at=None, ttl_at=box["t"] + 21600.0)  # 崩溃后 recover 未执行：没有下次检查时间
    ad = Adapter({"verdict": "found"})
    assert mod.tick(adapter=ad, at=box["t"] + 120.0) == [{"job_id": "job_j1", "from": "unknown", "to": "running", "reason": "reconcile.found"}] and ad.seen == ["job_j1"]
    assert load_job(harness)["state"] == "running" and harness.calls == []  # 只对账，不重发 HTTP
    seed_job(harness, state="unknown", next_check_at=None, ttl_at=box["t"] + 21600.0, lease={"owner": "dead", "until": box["t"] + 60.0})
    ad = Adapter({"verdict": "done"})
    assert mod.tick(adapter=ad, at=box["t"] + 10.0) == [{"job_id": "job_j1", "to": "unknown", "reason": "leased"}] and ad.seen == []  # 崩溃遗留租约未到期不抢
    assert mod.tick(adapter=ad, at=box["t"] + 61.0) == [{"job_id": "job_j1", "from": "unknown", "to": "succeeded", "reason": "reconcile.done"}] and ad.seen == ["job_j1"]
    seed_job(harness, state="unknown", next_check_at=None, ttl_at=box["t"] + 60.0)
    assert mod.tick(adapter=ad, at=box["t"] + 61.0) == [{"job_id": "job_j1", "from": "unknown", "to": "expired", "reason": "ttl_expired"}] and ad.seen == ["job_j1"]  # TTL 优先于对账
@pytest.mark.parametrize("status,value,expected", [
    (200, {"code": "OK"}, ("ok", None)), (201, None, ("ok", None)), (200, {"code": "OP_GW_1001"}, ("gateway_rejected", "OP_GW_1001")),
    (200, {"code": "OP_GW_1037"}, ("idempotency_conflict", "OP_GW_1037")), (409, {"code": "OP_GW_1037"}, ("idempotency_conflict", "OP_GW_1037")),
    (400, {"code": "OP_GW_4001"}, ("gateway_rejected", "OP_GW_4001")), (400, {"code": "BAD_PARAM"}, ("unknown", "http_400")),
    (429, {"code": "OP_GW_9999"}, ("unknown", "http_429")), (503, None, ("unknown", "http_503")), (None, None, ("unknown", "network")),
])
def test_classify_write(status, value, expected):
    assert jobs().classify_write(status, value) == expected
@pytest.mark.parametrize("status,value,expected", [
    (200, {"code": "OK"}, "ok"), (204, None, "ok"), (200, {"code": "OP_GW_1001"}, "terminal"), (400, {"code": "OP_GW_4001"}, "terminal"),
    (404, None, "retry"), (429, None, "retry"), (500, None, "retry"), (None, None, "retry"),
])
def test_classify_read(status, value, expected):
    assert jobs().classify_read(status, value) == expected
def test_write_outcomes_drive_job_states(harness, monkeypatch):
    harness.seed(); aid, res = sent(harness, reply='{"code":"OP_GW_4001","message":"bad"}', status=400)
    assert res["status"] == "failed" and res["data"]["approval_id"] == aid; job = load_job(harness)
    assert job["state"] == "failed" and job["final"]["reason"] == "OP_GW_4001" and job["lease"] is None
    again = send(None, proceed=True, **call())
    assert again["status"] == "terminal" and again["data"]["job_state"] == "failed" and len(harness.calls) == 1
    judge = lambda status, value: ("failed", "business_rejected") if value.get("code") == "E100" else None
    for jid, reply, expected in [("job_j2", '{"code":"E100","message":"余额不足"}', "failed"), ("job_j3", '{"code":"E100"}', "failed"), ("job_j4", '{"code":"0000"}', "succeeded")]:
        w = call(job_id=jid, idempotency_key=f"wopmcp.{jid}.apply"); aid_x = ready(harness, **w)
        harness.reply, harness.status = reply, 200
        assert send(None, proceed=True, on_response=judge, **w)["status"] == "sent"
        assert load_job(harness, jid)["state"] == expected and load_approval(harness, aid_x)["status"] == "consumed"
    assert load_job(harness, "job_j2")["final"]["reason"] == "business_rejected"
    w5 = call(job_id="job_j5", idempotency_key="wopmcp.job_j5.apply"); ready(harness, **w5)
    def boom(*a, **k):
        raise RuntimeError("socket closed")
    monkeypatch.setattr(http_utils, "call_api_response", boom)
    assert send(None, proceed=True, **w5)["status"] == "failed" and load_job(harness, "job_j5")["state"] == "unknown"
    assert [r for r in harness.rows() if r["type"] == "request_failed"][-1]["error_class"] == "RuntimeError"
def test_idempotency_conflict_1037_retries_once_then_fails(harness, monkeypatch):
    mod, box = jobs(), _clock(monkeypatch); harness.seed(); ready(harness)
    harness.reply, harness.status = '{"code":"OP_GW_1037"}', 409
    assert send(None, proceed=True, **call())["status"] == "failed"; job = load_job(harness)
    assert job["state"] == "unknown" and job["attempts"] == 1 and [r["type"] for r in harness.rows()].count("idempotency.conflict") == 0
    box["t"] = job["next_check_at"]
    assert mod.tick(adapter=Adapter({"verdict": "missing"}))[0]["to"] == "ready"
    assert send(None, proceed=True, **call())["status"] == "failed"
    assert [c["headers"]["Idempotency-Key"] for c in harness.calls] == ["wopmcp.job_j1.apply"] * 2
    job = load_job(harness); assert job["state"] == "unknown" and job["attempts"] == 2
    conflicts = [r for r in harness.rows() if r["type"] == "idempotency.conflict"]
    assert len(conflicts) == 1 and conflicts[0]["job_id"] == "job_j1"; box["t"] = job["next_check_at"]
    out = mod.tick(adapter=Adapter({"verdict": "missing"}))
    assert out[0]["to"] == "failed" and out[0]["reason"] == "retry_exhausted"
def test_tail_repair_coexists_with_records_physical_repair(harness, monkeypatch):
    mod = jobs(); _clock(monkeypatch); harness.seed(); ready(harness)
    assert _crash_send(CRASH_HOOK).returncode == 137
    shard = sorted((harness.bucket() / "journal").glob("*.jsonl"))[-1]
    with open(shard, "ab") as handle: handle.write(b'{"seq": 99, "type": "half_written')
    ghost = records._commit(lambda seq, b, s: {"type": "request_prepared", "job_id": "job_ghost"})
    seed_job(harness, job_id="job_done", state="succeeded")
    done = records._commit(lambda seq, b, s: {"type": "request_prepared", "job_id": "job_done"})
    assert [r["job_id"] for r in mod.repair_tail()] == ["job_j1"]; rows = harness.rows()
    fixed = [r for r in rows if r["type"] == "journal_repaired"]
    physical, business = [r for r in fixed if "line" in r][0], [r for r in fixed if "pair_seq" in r][0]
    assert len(fixed) == 2 and physical["job_id"] is None and physical["shard"] == shard.name
    assert business["pair_seq"] == [r for r in rows if r["type"] == "request_prepared"][0]["seq"] and business["job_id"] == "job_j1"
    assert ghost > 0 and done > ghost and load_job(harness, "job_j1")["state"] == "unknown"
    assert mod.repair_tail() == [] and len(harness.rows()) == len(rows)
def test_ticker_thread_lifecycle(harness, monkeypatch):
    mod, seen = jobs(), []
    monkeypatch.setattr(mod, "tick", lambda adapter=None: seen.append(adapter) or [])
    ticker = mod.Ticker(interval=0.01, adapter="A").start(); ticker.start()
    deadline = time.monotonic() + 5
    while not seen and time.monotonic() < deadline: time.sleep(0.005)
    assert seen and seen[0] == "A" and "wop-job-ticker" in [t.name for t in threading.enumerate()]
    ticker.stop(timeout=2.0)
    assert "wop-job-ticker" not in [t.name for t in threading.enumerate()] and mod.Ticker(interval=0.01).stop() is None
    def boom(adapter=None):
        seen.append("boom"); raise RuntimeError("tick failed")
    seen.clear(); monkeypatch.setattr(mod, "tick", boom)
    second = mod.Ticker(interval=0.01).start(); deadline = time.monotonic() + 5
    while len(seen) < 2 and time.monotonic() < deadline: time.sleep(0.005)
    assert len(seen) >= 2; second.stop(timeout=2.0)
    assert "wop-job-ticker" not in [t.name for t in threading.enumerate()]
def test_main_entry_starts_and_stops_ticker(monkeypatch):
    from wop_mcp import main as wop_main; order, alive = [], []
    monkeypatch.setattr(wop_main.jobs, "recover", lambda *a, **k: order.append("recover"))
    monkeypatch.setattr(wop_main.mcp, "run", lambda **kw: (order.append(("run", kw)), alive.extend(t.name for t in threading.enumerate())))
    monkeypatch.setattr(sys, "argv", ["wop-mcp"]); wop_main.main()
    assert order == ["recover", ("run", {"transport": "stdio"})]
    assert "wop-job-ticker" in alive and "wop-job-ticker" not in [t.name for t in threading.enumerate()]
    def broken(*a, **k):
        raise OSError("records dir unavailable")
    monkeypatch.setattr(wop_main.jobs, "recover", broken); order.clear(); wop_main.main()
    assert order == [("run", {"transport": "stdio"})] and "wop-job-ticker" not in [t.name for t in threading.enumerate()]
def test_recover_repairs_tail_then_ticks(harness, monkeypatch):
    mod, box = jobs(), _clock(monkeypatch); harness.seed()
    seed_job(harness, job_id="job_due", state="ready", next_check_at=box["t"], ttl_at=box["t"] + 3600.0)
    records._commit(lambda seq, b, s: {"type": "request_prepared", "job_id": "job_due"})
    out = mod.recover(adapter=Adapter({"verdict": "done"}))
    assert out["repaired"] == [{"job_id": "job_due", "pair_seq": 1, "from": "ready", "to": "unknown"}] and out["polled"] == []
    assert load_job(harness, "job_due")["state"] == "unknown"
    box["t"] = load_job(harness, "job_due")["next_check_at"]
    assert mod.tick(adapter=Adapter({"verdict": "done"}))[0]["to"] == "succeeded" and mod.recover() == {"repaired": [], "polled": []}
def test_on_approval_edge_cases_bucket_arg_and_guards(harness, monkeypatch, tmp_path):
    mod = jobs(); harness.seed(); bucket = harness.bucket()
    head = {"active_jobs": [], "recent_done": []}
    assert mod.on_approval(head, bucket, {"status": "unknown_status"}) == head
    assert mod.on_approval(head, bucket, {"status": "approved", "job_id": "job_ghost", "approval_id": "apr_x"}) == head
    rec = {"status": "pending", "job_id": "job_new", "tool": "wop_test_write", "approval_id": "apr_new", "api_path": "/x", "request_mac": "m"}
    new_head = mod.on_approval(head, bucket, rec)
    assert [x["job_id"] for x in new_head["active_jobs"]] == ["job_new"] and load_job(harness, "job_new")["state"] == "pending_approval"
    assert mod.on_approval(new_head, bucket, {**rec, "status": "rejected", "approval_id": "apr_other"}) == new_head
    real_load = mod.load
    monkeypatch.setattr(mod, "load", lambda *a, **k: (_ for _ in ()).throw(OSError("boom")))
    assert mod.on_approval(head, bucket, rec) == head; monkeypatch.setattr(mod, "load", real_load)
    seed_job(harness, job_id="job_done", state="succeeded")
    assert mod.tick(bucket) == [] and mod.repair_tail(bucket) == []; _, salt = records._account()
    assert mod._poll(bucket, salt, "no_job", None, 1.0)["reason"] == "skip"
    (bucket / "jobs" / "big.json").write_text("x" * (mod.MAX_JOB_BYTES + 1)); (bucket / "jobs" / "bad.json").write_text("[]")
    assert mod.load(bucket, "big") is None and mod.load(bucket, "bad") is None and mod.load(bucket, "missing") is None
    weird = tmp_path / "weird"; weird.mkdir(); (weird / "jobs").write_text("not a dir")
    with pytest.raises(PermissionError): mod.save(weird, {"job_id": "job_x"})
    assert mod._all_jobs(weird) == []
    for i, name in enumerate(("nosalt", "salt_only")):
        root = tmp_path / name; root.mkdir()
        if i: (root / ".salt").write_bytes(b"x" * 32)
        monkeypatch.setenv("WOP_RECORD_DIR", str(root)); assert mod.tick() == [] and mod.repair_tail() == []
