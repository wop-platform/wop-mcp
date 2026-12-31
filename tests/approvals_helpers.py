"""MR2 审批子系统测试共用的小工具：假 Context、模块延迟导入、审批单/决定文件读写。"""
from __future__ import annotations

import asyncio
import importlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest


class FakeCtx:
    """模拟 MCP Context：按需声明 form elicitation 能力，并记录 elicit 调用。"""

    def __init__(self, action=None, decision=None, capable=True, error=None):
        self.capable = capable
        self.action = action
        self.decision = decision
        self.error = error
        self.messages: list[str] = []
        self.schemas: list[type] = []

    @property
    def client_capabilities(self):
        if not self.capable:
            return SimpleNamespace(elicitation=None)
        return SimpleNamespace(elicitation=SimpleNamespace(form=True, url=False))

    async def elicit(self, message, schema):
        self.messages.append(message)
        self.schemas.append(schema)
        if self.error is not None:
            raise self.error
        data = SimpleNamespace(decision=self.decision) if self.action == "accept" else None
        return SimpleNamespace(action=self.action, data=data)


def approvals():
    """模块尚未实现时给出显式失败，保证修前红是真实 FAIL 而不是收集期跳过。"""
    try:
        return importlib.import_module("wop_mcp.approvals")
    except ModuleNotFoundError as exc:
        pytest.fail(f"审批子系统尚未实现：{exc}")


DEFAULT_SEND = {
    "tool": "wop_test_write",
    "job_id": "job_t1",
    "api_path": "/staffing/open/v1/sign/create",
    "idempotency_key": "wopmcp.job_t1.apply",
}


def send(ctx=None, **overrides):
    mod = approvals()
    kwargs = {**DEFAULT_SEND, "body": json.dumps({"batchNo": "B-1"}), **overrides}
    return asyncio.run(mod.send_write(ctx, **kwargs))


def approval_path(harness, approval_id: str) -> Path:
    return harness.bucket() / "approvals" / f"{approval_id}.json"


def decision_path(harness, approval_id: str) -> Path:
    return harness.bucket() / "approvals" / f"{approval_id}.decision"


def load_approval(harness, approval_id: str) -> dict:
    return json.loads(approval_path(harness, approval_id).read_text(encoding="utf-8"))


def write_decision(harness, approval_id: str, text: str, *, after: float | None = None,
                   offset: float = 5.0) -> Path:
    """写决定文件；默认把 mtime 设成 opened_at + offset 秒，确保晚于审批单开启时间。"""
    path = decision_path(harness, approval_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if after is not None:
        stamp = after + offset
        os.utime(path, (stamp, stamp))
    return path


def opened_ts(record: dict) -> float:
    return datetime.fromisoformat(record["opened_at"].replace("Z", "+00:00")).timestamp()


def utc_ts(record: dict, field: str = "opened_at") -> float:
    return datetime.fromisoformat(record[field].replace("Z", "+00:00")).timestamp()


def parse_iso(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)
