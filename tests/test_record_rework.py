"""MR1 返工验收：自动幂等键落值、真实 http_status、五个工具返回值与基线逐字一致。

只依赖 wop_mcp 公开模块与标准库：放在修前代码基线（63c06074）上也必须能收集并因缺能力而失败，而非 ImportError。
"""
from __future__ import annotations

import hashlib
import json
import os
import types
import urllib.error
from pathlib import Path

import pytest

from wop_mcp import doc_center, http_utils
from wop_mcp import main as wop_main

GATEWAY = "https://gw.example.com"
TOKEN = "sk-wop-" + "d" * 43
OK = '{"code":"OP_0000","traceId":"trace-1","data":{"amount":1}}'
SNAPSHOT = Path(__file__).parent / "fixtures" / "wop_mcp_main_60431aa.txt"
INDEX_TEXT = """\
# 万联易达开放平台 API 文档

## 灵活用工（staffing）

- [开票申请](staffing/api/staffing/open/v1/invoice/apply.20260922233115293.md)：按项目提交开票申请 — `POST /staffing/open/v1/invoice/apply` · 能力：灵活用工转账交易能力
- [转账提交](staffing/api/staffing/open/v1/payment/apply.20260922233125402.md)：批量发放灵工服务费 — `POST /staffing/open/v1/payment/apply` · 能力：灵活用工转账交易能力
- [转账提交（旧）](staffing/api/staffing/open/v1/payment/apply-old.20260922233125403.md)：批量发放 — `POST /staffing/open/v1/payment/apply-old` · 能力：灵活用工转账交易能力
"""


@pytest.fixture(autouse=True)
def _gateway_env(monkeypatch):
    monkeypatch.setenv("WOP_GATEWAY_URL", GATEWAY)
    monkeypatch.setenv("WOP_TOKEN", TOKEN)
    monkeypatch.delenv("WOP_DOC_BASE_URL", raising=False)
    monkeypatch.delenv("WOP_KEYS_DIR", raising=False)
    monkeypatch.delenv("WOP_INDEX_CACHE_TTL", raising=False)


class _FakeResponse:
    def __init__(self, payload, status: int = 200):
        self._payload = payload.encode("utf-8") if isinstance(payload, str) else payload
        self.status = status

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            payload, self._payload = self._payload, b""
            return payload
        payload, self._payload = self._payload[:size], self._payload[size:]
        return payload

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class _FakeOpener:
    def __init__(self, response=None, exc: BaseException | None = None):
        self.response, self.exc, self.requests = response, exc, []

    def open(self, request, timeout=None):
        self.requests.append(request)
        if self.exc is not None:
            raise self.exc
        return self.response


def _http_error(status: int, payload: bytes) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(GATEWAY + "/pay", status, "err", {}, _FakeResponse(payload))


def _use(monkeypatch, response=None, exc=None) -> _FakeOpener:
    opener = _FakeOpener(response=response, exc=exc)
    monkeypatch.setattr(http_utils, "_OPENER", opener)
    return opener


def _rows() -> list[dict]:
    root = Path(os.environ["WOP_RECORD_DIR"])
    shards = sorted(root.glob("acct-*/journal/*.jsonl"))
    return [json.loads(line) for shard in shards for line in shard.read_text(encoding="utf-8").splitlines()]


def _raw() -> str:
    root = Path(os.environ["WOP_RECORD_DIR"])
    return "".join(
        path.read_bytes().decode("utf-8", errors="replace")
        for path in sorted(root.rglob("*"))
        if path.is_file() and path.name != ".salt"
    )


# ---------- 自动幂等键落值 ----------


def test_auto_idempotency_key_value_is_persisted(monkeypatch):
    opener = _use(monkeypatch, response=_FakeResponse(OK))
    wop_main.wop_call_api("/pay", body="{}")

    key = opener.requests[0].get_header("Idempotency-key")
    rows = _rows()
    assert [row["type"] for row in rows] == ["request_prepared", "response_received"]
    assert (rows[0]["idempotency_key"], rows[0]["idempotency_key_source"]) == (key, "auto")
    assert key and key in _raw()


def test_explicit_key_and_auto_key_share_the_same_scrub(monkeypatch):
    secretish = "sk-wop-" + "e" * 43
    _use(monkeypatch, response=_FakeResponse("{}"))
    wop_main.wop_call_api("/pay", idempotency_key=secretish, body="{}")

    rows = _rows()
    assert (rows[0]["idempotency_key"], rows[0]["idempotency_key_source"]) == ("<REDACTED>", "explicit")
    assert secretish not in _raw()


def test_read_without_key_records_none(monkeypatch):
    _use(monkeypatch, response=_FakeResponse("{}"))
    wop_main.wop_call_api("/pay", method="GET")

    rows = _rows()
    assert (rows[0]["idempotency_key"], rows[0]["idempotency_key_source"]) == (None, "none")


# ---------- 真实 http_status ----------


def test_success_records_real_http_status_and_code(monkeypatch):
    _use(monkeypatch, response=_FakeResponse(OK, status=200))
    result = wop_main.wop_call_api("/pay", body="{}")

    received = _rows()[1]
    assert (received["type"], received["http_status"], received["code"], received["trace_id"]) == (
        "response_received",
        200,
        "OP_0000",
        "trace-1",
    )
    assert received["response"] == {"code": "OP_0000", "traceId": "trace-1", "data": {"amount": "<REDACTED>"}}
    assert received["bytes"] == len(OK.encode())
    assert result == OK


@pytest.mark.parametrize("status", [302, 400, 409, 500, 503])
def test_http_error_response_records_real_status_and_scrubbed_body(monkeypatch, status):
    payload = json.dumps(
        {"code": "OP_GW_1001", "traceId": "trace-err", "msg": "余额不足", "userMobile": "13800005678"},
        ensure_ascii=False,
    )
    raw = payload.encode()
    _use(monkeypatch, exc=_http_error(status, raw))
    result = wop_main.wop_call_api("/pay", body="{}")

    rows = _rows()
    assert [row["type"] for row in rows] == ["request_prepared", "response_received"]
    received = rows[1]
    assert (received["http_status"], received["code"], received["trace_id"]) == (status, "OP_GW_1001", "trace-err")
    assert received["response"]["msg"] == "<REDACTED>"
    assert received["response"]["userMobile"].startswith("138****5678#fp:")
    assert received["bytes"] == len(raw)
    assert result == f"HTTP {status} url={GATEWAY}/pay 响应={payload}"
    assert TOKEN not in result


def test_non_json_error_body_is_redacted_with_byte_count(monkeypatch):
    payload = b"<html>bad gateway</html>"
    _use(monkeypatch, exc=_http_error(502, payload))
    result = wop_main.wop_call_api("/pay", body="{}")

    received = _rows()[1]
    assert (received["type"], received["http_status"], received["code"], received["trace_id"]) == (
        "response_received",
        502,
        None,
        None,
    )
    assert received["response"] == "<REDACTED>"
    assert (received["blob"], received["bytes"]) == (None, len(payload))
    assert result == f"HTTP 502 url={GATEWAY}/pay 响应={payload.decode()}"


@pytest.mark.parametrize("exc", [urllib.error.URLError("name resolution failed"), TimeoutError("timed out")])
def test_no_http_response_records_request_failed_with_null_status(monkeypatch, exc):
    _use(monkeypatch, exc=exc)
    result = wop_main.wop_call_api("/pay", body="{}")

    rows = _rows()
    assert [row["type"] for row in rows] == ["request_prepared", "request_failed"]
    assert rows[1]["http_status"] is None
    assert rows[1]["error_class"] == "ApiCallError"
    assert result.startswith(f"HTTP 请求失败 url={GATEWAY}/pay 原因=")


def test_call_api_response_exposes_status_and_error_details(monkeypatch):
    _use(monkeypatch, response=_FakeResponse("ok", status=201))
    response = http_utils.call_api_response("POST", GATEWAY + "/pay", body="{}")
    assert (response.body, response.status) == ("ok", 201)

    _use(monkeypatch, exc=_http_error(409, b'{"code":"OP_GW_1002"}'))
    with pytest.raises(http_utils.ApiCallError) as conflict:
        http_utils.call_api_response("POST", GATEWAY + "/pay", body="{}")
    assert (conflict.value.status, conflict.value.body) == (409, '{"code":"OP_GW_1002"}')

    _use(monkeypatch, exc=urllib.error.URLError("dns"))
    with pytest.raises(http_utils.ApiCallError) as offline:
        http_utils.call_api_response("POST", GATEWAY + "/pay", body="{}")
    assert (offline.value.status, offline.value.body) == (None, None)


# ---------- 五个工具返回值与基线（60431aa）A/B ----------


@pytest.fixture(scope="module")
def baseline():
    raw = SNAPSHOT.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == "9a8dc6aab3632e9182985b3acb6a9aaa6bdaee0fd467312c7bd5cd098598d1b8"
    module = types.ModuleType("_rework_baseline_main_60431aa")
    module.__package__ = "wop_mcp"
    exec(compile(raw, str(SNAPSHOT), "exec"), module.__dict__)
    return module


def _docs(monkeypatch, payload=None, exc=None) -> list[str]:
    calls = []

    def fake_download(url, *args, **kwargs):
        calls.append(url)
        if exc is not None:
            raise exc
        return payload

    monkeypatch.setattr(http_utils, "download_content", fake_download)
    doc_center.reset_cache()
    return calls


def _same(monkeypatch, baseline, name: str, *args, **kwargs):
    doc_center.reset_cache()
    expected = getattr(baseline, name)(*args, **kwargs)
    doc_center.reset_cache()
    actual = getattr(wop_main, name)(*args, **kwargs)
    assert actual == expected
    return actual


def test_wop_overview_returns_identical_text(monkeypatch, baseline):
    _docs(monkeypatch, payload=INDEX_TEXT)
    assert "# 万联易达开放平台 API 文档" in _same(monkeypatch, baseline, "wop_overview")
    _docs(monkeypatch, exc=http_utils.DownloadError("下载失败 url=https://doc.example.com/llms.txt"))
    assert "下载失败" in _same(monkeypatch, baseline, "wop_overview")


@pytest.mark.parametrize("query", ["/staffing/open/v1/invoice/apply", "开票申请", "https://doc.example.com/x.md", "转账", "/nope", ""])
def test_wop_api_detail_returns_identical_text(monkeypatch, baseline, query):
    _docs(monkeypatch, payload="# 详情" if query.startswith("https://") else INDEX_TEXT)
    _same(monkeypatch, baseline, "wop_api_detail", query)


def test_wop_api_detail_error_path_returns_identical_text(monkeypatch, baseline):
    _docs(monkeypatch, exc=http_utils.DownloadError("下载失败"))
    assert "下载失败" in _same(monkeypatch, baseline, "wop_api_detail", "/staffing/open/v1/invoice/apply")


def test_wop_link_detail_returns_identical_text(monkeypatch, baseline):
    _docs(monkeypatch, payload="# 页面内容")
    for url in ("https://doc.example.com/page.md", "staffing/page.md"):
        assert _same(monkeypatch, baseline, "wop_link_detail", url) == "# 页面内容"
    _docs(monkeypatch, exc=http_utils.DownloadError("下载失败"))
    assert "下载失败" in _same(monkeypatch, baseline, "wop_link_detail", "https://doc.example.com/page.md")
    _same(monkeypatch, baseline, "wop_link_detail", "")


@pytest.mark.parametrize("algorithm", ["RSA2048", "RSA", "SM2"])
def test_wop_gen_key_pair_result_shape_matches_baseline(monkeypatch, baseline, tmp_path, algorithm):
    monkeypatch.setenv("WOP_KEYS_DIR", str(tmp_path))
    old = baseline.wop_gen_key_pair(algorithm)
    new = wop_main.wop_gen_key_pair(algorithm)
    assert set(new) == set(old)
    assert (new["algorithm"], new["message"]) == (old["algorithm"], old["message"])
    assert len(new["publicKey"]) == len(old["publicKey"])
    assert Path(new["privateKeyFile"]).exists()


def test_wop_gen_key_pair_error_message_matches_baseline(monkeypatch, baseline, tmp_path):
    monkeypatch.setenv("WOP_KEYS_DIR", str(tmp_path))
    with pytest.raises(ValueError) as old:
        baseline.wop_gen_key_pair("DSA")
    with pytest.raises(ValueError) as new:
        wop_main.wop_gen_key_pair("DSA")
    assert str(new.value) == str(old.value)


@pytest.mark.parametrize(
    "scenario", ["ok", "302", "400", "503", "network", "invalid-token", "http-gateway", "bad-key", "bad-method"]
)
def test_wop_call_api_returns_identical_text(monkeypatch, baseline, scenario):
    kwargs = {"path": "/pay", "body": '{"a":1}'}

    def arm():
        if scenario in ("302", "400", "503"):
            _use(monkeypatch, exc=_http_error(int(scenario), b'{"code":"OP_GW_1001","msg":"x"}'))
        elif scenario == "network":
            _use(monkeypatch, exc=urllib.error.URLError("dns"))
        else:
            _use(monkeypatch, response=_FakeResponse(OK, status=200))

    if scenario == "invalid-token":
        monkeypatch.setenv("WOP_TOKEN", "bad")
    elif scenario == "http-gateway":
        monkeypatch.setenv("WOP_GATEWAY_URL", "http://gw.example.com")
    elif scenario == "bad-key":
        kwargs["idempotency_key"] = "bad key!"
    elif scenario == "bad-method":
        kwargs["method"] = "HEAD"

    arm()
    expected = baseline.wop_call_api(**kwargs)
    arm()
    actual = wop_main.wop_call_api(**kwargs)
    assert actual == expected
