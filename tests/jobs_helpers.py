"""MR3a job 引擎测试共用：延迟导入、造 ready/已发送状态、种子任务与假域适配器。"""
import importlib, json
import pytest
from approvals_helpers import load_approval, opened_ts, send, write_decision
DEFAULT_SEND = {"tool": "wop_test_write", "job_id": "job_j1", "api_path": "/staffing/open/v1/sign/create", "idempotency_key": "wopmcp.job_j1.apply"}
BODY = json.dumps({"batchNo": "B-J1"})
def jobs():
    try:
        return importlib.import_module("wop_mcp.jobs")
    except ModuleNotFoundError as exc:
        pytest.fail(f"job 引擎尚未实现：{exc}")
def call(**overrides):
    return {**DEFAULT_SEND, "body": BODY, **overrides}
def ready(harness, **overrides):
    """开审批单并写 APPROVE 决定文件，proceed=false 读决定 → 审批 approved、任务 ready、未发送。"""
    kw = call(**overrides); aid = send(None, **kw)["data"]["approval_id"]
    write_decision(harness, aid, "APPROVE", after=opened_ts(load_approval(harness, aid)))
    assert send(None, **kw)["status"] == "approved"
    return aid
def sent(harness, reply="{}", status=200, **overrides):
    aid = ready(harness, **overrides)
    harness.reply, harness.status = reply, status
    return aid, send(None, proceed=True, **call(**overrides))
def load_job(harness, job_id="job_j1"):
    return jobs().load(harness.bucket(), job_id)
def seed_job(harness, job_id="job_j1", state="running", **fields):
    """直接种一个任务 JSON，供 ticker/对账测试。"""
    mod, at = jobs(), 1_000_000.0
    job = {"job_id": job_id, "kind": "wop_test_write", "state": state, "since": mod.iso(at), "created_at": mod.iso(at), "updated_at": mod.iso(at), "approval_id": None, "business_keys": {}, "request": {}, "attempts": 1, "polls": 0, "next_check_at": at, "ttl_at": at + 3600.0, "lease": None, "last_poll": None, "final": None, **fields}
    mod.save(harness.bucket(), job)
    return job
class Adapter:
    """假域适配器：按队列返回 probe 结论，并记录被问到的 job_id。"""
    def __init__(self, *verdicts):
        self.verdicts, self.seen = list(verdicts), []
    def probe(self, job):
        self.seen.append(job["job_id"])
        item = self.verdicts.pop(0) if self.verdicts else {"verdict": "unclear"}
        if isinstance(item, BaseException):
            raise item
        return item
