"""wop_call_api 与 main 基线（60431aa）的契约 A/B：工具 schema、签名、docstring、各分支返回值逐字相同。

基线是仓库内的源码快照：CI 的浅克隆拿不到 origin/main，快照比 golden 更直接。
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import types
from pathlib import Path

import pytest

from wop_mcp import http_utils
from wop_mcp import main as wop_main

SNAPSHOT = Path(__file__).parent / "fixtures" / "wop_mcp_main_60431aa.txt"
CASES = [
    ({}, {"path": "/a/read", "method": "GET", "body": "{}"}),
    ({}, {"path": "/a/write", "body": '{"batchNo":"B1"}'}),
    ({}, {"path": "/a/write", "method": "PUT", "idempotency_key": "k-1"}),
    ({}, {"path": "/a/read", "method": "GET", "idempotency_key": "k-1"}),
    ({}, {"path": "/a/x", "body": ""}),
    ({}, {"path": "/a/x", "method": "delete"}),
    ({}, {"path": "no-slash", "idempotency_key": "bad key!"}),
    ({"WOP_TOKEN": ""}, {"path": "/a"}),
    ({}, {"method": "HEAD", "path": "/a"}),
    ({"WOP_GATEWAY_URL": "http://gw.example.com"}, {"path": "/a"}),
]
REPLIES = ["{}", http_utils.ApiCallError('HTTP 500 url=https://gw.example.com/a 响应={"msg":"x"}')]


@pytest.fixture(scope="module")
def baseline():
    raw = SNAPSHOT.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == "9a8dc6aab3632e9182985b3acb6a9aaa6bdaee0fd467312c7bd5cd098598d1b8"
    module = types.ModuleType("_baseline_main_60431aa")  # __name__ 不挂在 wop_mcp 下：否则覆盖率把快照当成源码统计
    module.__package__ = "wop_mcp"  # 包名留给相对导入解析
    exec(compile(raw, str(SNAPSHOT), "exec"), module.__dict__)
    return module


def _schema(server) -> str:
    tools = asyncio.run(server.list_tools())
    return json.dumps([tool.model_dump(mode="json") for tool in tools], sort_keys=True, ensure_ascii=False)


def _shape(calls) -> list:
    """自动幂等键每次随机，请求头只比对名称与取值长度。"""
    return [{**call, "headers": {name: len(value) for name, value in call["headers"].items()}} for call in calls]


def test_five_tool_schemas_are_identical_to_the_baseline(baseline):
    tools = json.loads(_schema(wop_main.mcp))
    assert len(tools) == 5
    assert _schema(wop_main.mcp) == _schema(baseline.mcp)


def test_wop_call_api_signature_docstring_and_annotations_are_unchanged(baseline):
    old, new = baseline.wop_call_api, wop_main.wop_call_api
    assert inspect.signature(old) == inspect.signature(new)
    assert old.__doc__ == new.__doc__ and old.__annotations__ == new.__annotations__


@pytest.mark.parametrize("reply", REPLIES, ids=["ok", "gateway-error"])
@pytest.mark.parametrize("env, kwargs", CASES)
def test_returns_and_gateway_calls_match_the_baseline(harness, monkeypatch, baseline, env, kwargs, reply):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    harness.reply = reply
    expected = baseline.wop_call_api(**kwargs)
    old_calls, harness.calls = harness.calls, []

    assert wop_main.wop_call_api(**kwargs) == expected
    assert _shape(harness.calls) == _shape(old_calls)
    assert [call["headers"].get("Authorization") for call in harness.calls] == [call["headers"].get("Authorization") for call in old_calls]
