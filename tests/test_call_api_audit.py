"""wop_call_api 留痕审计：一次调用恰好一组配对流水，脱敏落盘，返回值不变。

只依赖 wop_mcp.main / http_utils 与标准库：同一文件放到 main 基线上也必须能收集，
并因「没有留痕」而失败，而不是 ImportError。
"""
import json
import os

import pytest

from wop_mcp import http_utils
from wop_mcp import main as wop_main

PII_BODY = json.dumps(
    {
        "batchNo": "B20261230001",
        "payee": {"accountName": "张三丰", "accountNo": "6222020200012345678"},
        "userMobile": "13800005678",
        "amount": 1,
    }
)
OK_RESPONSE = json.dumps({"code": "OP_0000", "traceId": "trace-1", "data": {"uscc": "91440300MA5E2X8L", "amount": 1}})
PAIR = ["request_prepared", "response_received"]


def masked_body(harness) -> dict:
    """PII_BODY 经 §4.6 脱敏后的期望值（指纹按固定盐在测试里独立算出）。"""
    body = json.loads(PII_BODY)
    payee = body["payee"]
    return {
        "batchNo": body["batchNo"],
        "payee": {
            "accountName": f"张*#fp:{harness.fp(payee['accountName'])}",
            "accountNo": f"****{payee['accountNo'][-4:]}#fp:{harness.fp(payee['accountNo'])}",
        },
        "userMobile": f"138****5678#fp:{harness.fp(body['userMobile'])}",
        "amount": "<REDACTED>",
    }


def test_successful_call_leaves_exactly_one_paired_record(harness):
    harness.seed()
    harness.reply = OK_RESPONSE
    result = wop_main.wop_call_api("/logistics/order/create", body=PII_BODY)

    rows = harness.rows()
    assert [row["type"] for row in rows] == PAIR
    prepared, received = rows
    assert result == OK_RESPONSE
    assert (prepared["seq"], received["seq"], received["pair_seq"]) == (1, 2, 1)
    assert (prepared["api"], prepared["tool"]) == ("/logistics/order/create", "wop_call_api")
    assert {key: prepared[key] for key in ("job_id", "step", "trace_id")} == {"job_id": None, "step": None, "trace_id": None}
    assert isinstance(prepared["ts"], int) and received["ts"] >= prepared["ts"]
    assert isinstance(received["elapsed_ms"], int)


def test_persisted_request_and_response_are_redacted(harness):
    harness.seed()
    harness.reply = OK_RESPONSE
    wop_main.wop_call_api("/pay", body=PII_BODY)

    rows = harness.rows()
    assert [row["type"] for row in rows] == PAIR
    prepared, received = rows
    assert prepared["request"] == masked_body(harness)
    assert prepared["request_bytes"] == len(PII_BODY.encode())
    assert received["response"] == {"code": "OP_0000", "traceId": "trace-1", "data": {"uscc": "91440300MA5E2X8L", "amount": "<REDACTED>"}}
    assert (received["code"], received["trace_id"], received["http_status"]) == ("OP_0000", "trace-1", 200)
    assert received["bytes"] == len(OK_RESPONSE.encode())
    raw = harness.raw().decode()
    for secret in ("张三丰", "6222020200012345678", "13800005678"):
        assert secret not in raw


def test_token_and_authorization_never_reach_disk(harness):
    harness.seed()
    harness.reply = OK_RESPONSE
    wop_main.wop_call_api("/pay", body=PII_BODY)
    harness.reply = http_utils.ApiCallError("HTTP 500 url=https://gw.example.com/pay 响应={}")
    wop_main.wop_call_api("/pay", body=PII_BODY)

    assert len(harness.rows()) == 4
    assert harness.calls[0]["headers"]["Authorization"] == f"Bearer {harness.token}"  # 请求头照旧生成并传递
    raw = harness.raw().decode()
    for secret in (harness.token, "Bearer", "Authorization"):
        assert secret not in raw


def test_gateway_error_is_recorded_then_returned_as_before(harness):
    harness.seed()
    harness.reply = http_utils.ApiCallError('HTTP 400 url=https://gw.example.com/pay 响应={"msg":"余额不足，请联系 13800005678"}')
    result = wop_main.wop_call_api("/pay", idempotency_key="order-1", body="{}")

    rows = harness.rows()
    assert [(row["type"], row.get("pair_seq")) for row in rows] == [("request_prepared", None), ("request_failed", 1)]
    assert result == str(harness.reply)
    failed = rows[1]
    assert failed["http_status"] is None
    assert (failed["error_class"], rows[0]["idempotency_key"], rows[0]["idempotency_key_source"]) == (
        "ApiCallError",
        "order-1",
        "explicit",
    )
    assert failed["error"] == (
        "HTTP 400 url=https://gw.example.com/pay#fp:" + harness.fp("https://gw.example.com/pay")
        + ' 响应={"msg":"余额不足，请联系 138****5678#fp:' + harness.fp("13800005678") + '"}'
    )


def test_unexpected_exception_is_recorded_then_reraised(harness):
    harness.seed()
    harness.reply = RuntimeError("boom 13800005678")
    with pytest.raises(RuntimeError, match="boom 13800005678"):
        wop_main.wop_call_api("/pay", body="{}")

    rows = harness.rows()
    assert [row["type"] for row in rows] == ["request_prepared", "request_failed"]
    assert (rows[1]["error_class"], rows[1]["error"]) == ("RuntimeError", "boom 138****5678#fp:" + harness.fp("13800005678"))


def test_interrupt_leaves_the_request_unpaired(harness):
    harness.reply = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        wop_main.wop_call_api("/pay", body="{}")

    assert [row["type"] for row in harness.rows()] == ["request_prepared"]


def test_auto_idempotency_key_value_is_persisted(harness):
    harness.reply = OK_RESPONSE
    wop_main.wop_call_api("/pay", body="{}")

    rows = harness.rows()
    assert [row["type"] for row in rows] == PAIR
    key = harness.calls[0]["headers"]["Idempotency-Key"]
    assert (rows[0]["idempotency_key"], rows[0]["idempotency_key_source"]) == (key, "auto")
    assert key in harness.raw().decode()


def test_key_source_follows_the_request_header(harness):
    wop_main.wop_call_api("/query", method="GET")
    wop_main.wop_call_api("/query", method="GET", idempotency_key="read-1")

    sources = [(row["idempotency_key"], row["idempotency_key_source"]) for row in harness.rows() if row["type"] == "request_prepared"]
    assert sources == [(None, "none"), ("read-1", "explicit")]


@pytest.mark.parametrize(
    "env, kwargs, fragment",
    [
        ({"WOP_TOKEN": ""}, {}, "WOP_TOKEN 未配置或格式不合法"),
        ({}, {"method": "HEAD"}, "不支持的 method：HEAD"),
        ({}, {"idempotency_key": "bad key!"}, "idempotency_key 须为 1–128 位"),
        ({"WOP_GATEWAY_URL": "http://gw.example.com"}, {}, "网关地址须为 https"),
    ],
)
def test_rejected_before_sending_writes_nothing(harness, monkeypatch, env, kwargs, fragment):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    result = wop_main.wop_call_api("/logistics/order/create", **kwargs)

    assert fragment in result
    assert harness.calls == []
    assert not harness.root.exists()


def test_disk_full_warns_once_on_stderr_and_keeps_return(harness, monkeypatch, capsys):
    harness.seed()
    harness.reply = '{"code":"OP_0000"}'

    def no_space(fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fsync", no_space)
    assert wop_main.wop_call_api("/pay", body="{}") == harness.reply

    captured = capsys.readouterr()
    assert captured.out == ""
    warnings = captured.err.strip().splitlines()
    assert len(warnings) == 1
    assert "留痕失败" in warnings[0] and "No space left on device" in warnings[0]
    assert harness.calls[0]["headers"]["Authorization"] == f"Bearer {harness.token}"
