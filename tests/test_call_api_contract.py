"""wop_call_api 网关契约测试。

契约依据（gtsp-wop-gateway feature/009-app-token-auth）：
- GatewayServlet 仅接受 POST，其他方法 405 且不进过滤器链
- TokenChainTypeResolver：`Bearer + 空格 + sk-wop-` 开头才进 TOKEN 链
- TokenAuthFilter.TOKEN_FORMAT：`^(?i:bearer) +(sk-wop-[0-9A-Za-z]{43})$`，不符即 OP_GW_1032
- IdempotencyFilter.KEY_FORMAT：`^[A-Za-z0-9._:-]{1,128}$`；读/写按 API 定义 queryFlag，不看 HTTP 方法
全部 monkeypatch，零真网。
"""
import http.client
import io
import urllib.error

import pytest

from wop_mcp import config, http_utils
from wop_mcp import main as wop_main

VALID_TOKEN = "sk-wop-" + "a" * 43


def _capture_call(monkeypatch):
    cap = {}

    def fake_call(method, url, body="", headers=None, timeout=None):
        cap.clear()
        cap.update(method=method, url=url, body=body, headers=dict(headers or {}))
        return "{}", 200

    monkeypatch.setattr(wop_main.http_utils, "call_api_response", fake_call)
    return cap


def _fake_opener(monkeypatch, fn):
    monkeypatch.setattr(http_utils, "_OPENER", type("O", (), {"open": staticmethod(fn)})())


@pytest.fixture(autouse=True)
def _gateway_env(monkeypatch):
    monkeypatch.setenv("WOP_GATEWAY_URL", "https://gw.example.com")
    monkeypatch.setenv("WOP_TOKEN", VALID_TOKEN)


# ---------- HTTP 方法：恒 POST，业务 method 只决定幂等键 ----------


@pytest.mark.parametrize("method", ["GET", "PUT", "PATCH", "DELETE", "POST"])
def test_gateway_request_is_always_post(monkeypatch, method):
    cap = _capture_call(monkeypatch)
    wop_main.wop_call_api("/logistics/order/create", method=method, idempotency_key="k")
    assert cap["method"] == "POST"


def test_lower_case_method_normalised(monkeypatch):
    cap = _capture_call(monkeypatch)
    wop_main.wop_call_api("/logistics/order/query", method="get")
    assert cap["method"] == "POST"
    assert "Idempotency-Key" not in cap["headers"]


@pytest.mark.parametrize("method", ["TRACE", "HEAD", "OPTIONS", "", None])
def test_non_whitelisted_method_rejected_before_network(monkeypatch, method):
    cap = _capture_call(monkeypatch)
    result = wop_main.wop_call_api("/logistics/order/create", method=method, idempotency_key="k")
    if method in ("", None):
        assert cap["method"] == "POST"  # 空值回落默认 POST
    else:
        assert method in result
        assert cap == {}


# ---------- Token 格式与头 ----------


def test_bearer_header_matches_gateway_token_format(monkeypatch):
    cap = _capture_call(monkeypatch)
    wop_main.wop_call_api("/logistics/order/create", idempotency_key="k")
    assert cap["headers"]["Authorization"] == f"Bearer {VALID_TOKEN}"


def test_token_with_bearer_prefix_not_double_prefixed(monkeypatch):
    monkeypatch.setenv("WOP_TOKEN", f"Bearer {VALID_TOKEN}")
    cap = _capture_call(monkeypatch)
    wop_main.wop_call_api("/logistics/order/create", idempotency_key="k")
    assert cap["headers"]["Authorization"] == f"Bearer {VALID_TOKEN}"


@pytest.mark.parametrize(
    "token",
    [
        "",
        "not-a-token",
        "sk-wop-short",
        "sk-wop-" + "a" * 44,
        "sk-wop-" + "中" * 43,
        "sk-wop-" + "a" * 42 + "-",
        "sk-wop-" + "a" * 10 + "\r\nX-Injected: 1",
    ],
)
def test_malformed_token_rejected_locally_without_echo(monkeypatch, token):
    monkeypatch.setenv("WOP_TOKEN", token)
    cap = _capture_call(monkeypatch)
    result = wop_main.wop_call_api("/logistics/order/create", idempotency_key="k")
    assert "WOP_TOKEN" in result
    assert token.strip() == "" or token.strip() not in result
    assert "X-Injected" not in result
    assert cap == {}


# ---------- Token 不泄漏到错误文本 ----------


def test_call_api_value_error_does_not_echo_authorization(monkeypatch):
    """http.client 对非法 header 抛 ValueError，消息含 header 原文；ApiCallError 不得透传。"""
    def fake_open(request, timeout=None):
        conn = http.client.HTTPConnection("gw.example.com")
        conn.putrequest("POST", "/x")
        conn.putheader("Authorization", request.get_header("Authorization"))
        raise AssertionError("unreachable")

    _fake_opener(monkeypatch, fake_open)
    with pytest.raises(http_utils.ApiCallError) as exc:
        http_utils.call_api(
            "POST",
            "https://gw.example.com/x",
            headers={"Authorization": "Bearer " + VALID_TOKEN + "\r\nX-Injected: 1"},
        )
    assert "X-Injected" not in str(exc.value)
    assert VALID_TOKEN not in str(exc.value)
    assert "不合法" in str(exc.value)


# ---------- 幂等键 ----------


def test_write_without_key_generates_fresh_uuid_each_call(monkeypatch):
    cap = _capture_call(monkeypatch)
    keys = set()
    for _ in range(5):
        wop_main.wop_call_api("/logistics/order/create")
        key = cap["headers"]["Idempotency-Key"]
        assert wop_main.IDEMPOTENCY_KEY_PATTERN.fullmatch(key)
        keys.add(key)
    assert len(keys) == 5


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE"])
def test_write_method_without_key_gets_generated_key(monkeypatch, method):
    cap = _capture_call(monkeypatch)
    wop_main.wop_call_api("/logistics/order/create", method=method)
    assert wop_main.IDEMPOTENCY_KEY_PATTERN.fullmatch(cap["headers"]["Idempotency-Key"])


def test_explicit_key_overrides_generation(monkeypatch):
    cap = _capture_call(monkeypatch)
    wop_main.wop_call_api("/logistics/order/create", idempotency_key="order-20261210-0001")
    assert cap["headers"]["Idempotency-Key"] == "order-20261210-0001"


def test_explicit_key_on_get_is_forwarded(monkeypatch):
    cap = _capture_call(monkeypatch)
    wop_main.wop_call_api("/logistics/order/query", method="GET", idempotency_key="k")
    assert cap["headers"]["Idempotency-Key"] == "k"


@pytest.mark.parametrize("key", ["has space", "bad/slash", "x" * 129, "k\r\nX: 1", "键"])
def test_illegal_explicit_key_rejected_before_network(monkeypatch, key):
    cap = _capture_call(monkeypatch)
    assert "idempotency_key" in wop_main.wop_call_api("/logistics/order/create", idempotency_key=key)
    assert cap == {}


@pytest.mark.parametrize("key", ["a", "x" * 128, "order-20261210.0001:A_b"])
def test_idempotency_key_boundaries_accepted(monkeypatch, key):
    cap = _capture_call(monkeypatch)
    wop_main.wop_call_api("/logistics/order/create", idempotency_key=key)
    assert cap["headers"]["Idempotency-Key"] == key


# ---------- 路径与配置 ----------


def test_path_cannot_escape_gateway_host(monkeypatch):
    cap = _capture_call(monkeypatch)
    for path in ("//evil.example/x", "https://evil.example/x", "/logistics/order/create", "logistics/x"):
        wop_main.wop_call_api(path, idempotency_key="k")
        assert cap["url"].startswith("https://gw.example.com/")


def test_gateway_url_with_path_prefix_is_kept(monkeypatch):
    monkeypatch.setenv("WOP_GATEWAY_URL", "https://gw.example.com/gtsp-wop-gateway/")
    cap = _capture_call(monkeypatch)
    wop_main.wop_call_api("/x", idempotency_key="k")
    assert cap["url"] == "https://gw.example.com/gtsp-wop-gateway/x"


@pytest.mark.parametrize("gateway", ["http://gw.example.com", "HTTPS://gw.example.com", "gw.example.com"])
def test_non_https_gateway_rejected_before_network(monkeypatch, gateway):
    monkeypatch.setenv("WOP_GATEWAY_URL", gateway)
    cap = _capture_call(monkeypatch)
    assert "https" in wop_main.wop_call_api("/x", idempotency_key="k")
    assert cap == {}


def test_default_gateway_is_production(monkeypatch):
    monkeypatch.delenv("WOP_GATEWAY_URL", raising=False)
    assert config.gateway_url() == "https://openapi.wanlianyida.com"


def test_body_forwarded_verbatim(monkeypatch):
    cap = _capture_call(monkeypatch)
    wop_main.wop_call_api("/x", body='{"orderNo":"A0001"}')
    assert cap["body"] == '{"orderNo":"A0001"}'


# ---------- http_utils.call_api 行为 ----------


def test_call_api_never_retries_network_failure(monkeypatch):
    calls = []

    def fake_open(request, timeout=None):
        calls.append(request.full_url)
        raise urllib.error.URLError("connection reset")

    _fake_opener(monkeypatch, fake_open)
    with pytest.raises(http_utils.ApiCallError):
        http_utils.call_api("POST", "https://gw.example.com/x", body="{}")
    assert len(calls) == 1


def test_call_api_409_conflict_surfaces_gateway_code(monkeypatch):
    def fake_open(request, timeout=None):
        raise urllib.error.HTTPError(
            request.full_url, 409, "Conflict", {}, io.BytesIO(b'{"code":"OP_GW_1037"}')
        )

    _fake_opener(monkeypatch, fake_open)
    with pytest.raises(http_utils.ApiCallError) as exc:
        http_utils.call_api("POST", "https://gw.example.com/x", body="{}")
    assert "409" in str(exc.value) and "OP_GW_1037" in str(exc.value)


def test_call_api_302_not_followed_and_reported(monkeypatch):
    def fake_open(request, timeout=None):
        raise urllib.error.HTTPError(
            request.full_url, 302, "Found", {"Location": "https://evil.example/x"}, io.BytesIO(b"")
        )

    _fake_opener(monkeypatch, fake_open)
    with pytest.raises(http_utils.ApiCallError) as exc:
        http_utils.call_api("POST", "https://gw.example.com/x", body="{}")
    assert "302" in str(exc.value)


def test_call_api_truncates_error_body_to_excerpt_limit(monkeypatch):
    def fake_open(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 500, "Err", {}, io.BytesIO(b"x" * 70000))

    _fake_opener(monkeypatch, fake_open)
    with pytest.raises(http_utils.ApiCallError) as exc:
        http_utils.call_api("POST", "https://gw.example.com/x", body="{}")
    limit = http_utils.MAX_ERROR_EXCERPT_CHARS
    assert "x" * limit in str(exc.value)
    assert "x" * (limit + 1) not in str(exc.value)


def test_call_api_http_exception_wrapped(monkeypatch):
    def fake_open(request, timeout=None):
        raise http.client.HTTPException("bad status line")

    _fake_opener(monkeypatch, fake_open)
    with pytest.raises(http_utils.ApiCallError):
        http_utils.call_api("POST", "https://gw.example.com/x", body="{}")


def test_call_api_invalid_url_wrapped_without_echo(monkeypatch):
    def fake_open(request, timeout=None):
        raise ValueError("unknown url type")

    _fake_opener(monkeypatch, fake_open)
    with pytest.raises(http_utils.ApiCallError) as exc:
        http_utils.call_api("POST", "https://gw.example.com/x", body="{}")
    assert "unknown url type" not in str(exc.value)


def test_call_api_non_utf8_body_decoded_with_replace(monkeypatch):
    _fake_opener(monkeypatch, lambda request, timeout=None: _FakeResponse(b'{"msg":"\xff"}'))
    assert "\ufffd" in http_utils.call_api("POST", "https://gw.example.com/x", body="{}")


class _FakeResponse:
    def __init__(self, payload: bytes):
        self._payload = payload
        self.status = 200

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
