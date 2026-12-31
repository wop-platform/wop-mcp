# -*- coding: utf-8 -*-
"""http_utils 单元测试：成功、重试、耗尽、配置默认超时。全部 monkeypatch，零真网。"""
import urllib.error

import pytest

from wop_mcp import http_utils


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

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def close(self):
        pass


class _FakeOpener:
    def __init__(self, fn):
        self._fn = fn

    def open(self, request, timeout=None):
        return self._fn(request, timeout)


def test_download_success_sends_ua_and_returns_text(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["timeout"] = timeout
        captured["ua"] = request.get_header("User-agent")
        return _FakeResponse("你好 WOP".encode("utf-8"))

    monkeypatch.setattr(http_utils.urllib.request, "urlopen", fake_urlopen)
    text = http_utils.download_content("https://example.com/a.md", timeout=3.0)
    assert text == "你好 WOP"
    assert captured["url"] == "https://example.com/a.md"
    assert captured["timeout"] == 3.0
    assert captured["ua"].startswith("wop-mcp/")


def test_download_retries_once_then_succeeds(monkeypatch):
    attempts = []

    def fake_urlopen(request, timeout):
        attempts.append(1)
        if len(attempts) == 1:
            raise urllib.error.URLError("transient")
        return _FakeResponse(b"ok")

    monkeypatch.setattr(http_utils.urllib.request, "urlopen", fake_urlopen)
    assert http_utils.download_content("https://example.com/b.md") == "ok"
    assert len(attempts) == 2


def test_download_error_after_retries_carries_url(monkeypatch):
    def fake_urlopen(request, timeout):
        raise urllib.error.HTTPError(
            url="x", code=404, msg="Not Found", hdrs=None, fp=None
        )

    monkeypatch.setattr(http_utils.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(http_utils.DownloadError) as exc_info:
        http_utils.download_content("https://example.com/missing.md")
    assert "https://example.com/missing.md" in str(exc_info.value)
    assert "404" in str(exc_info.value)


def test_default_timeout_reads_env(monkeypatch):
    monkeypatch.setenv("WOP_HTTP_TIMEOUT", "7.5")
    captured = {}

    def fake_urlopen(request, timeout):
        captured["timeout"] = timeout
        return _FakeResponse(b"ok")

    monkeypatch.setattr(http_utils.urllib.request, "urlopen", fake_urlopen)
    http_utils.download_content("https://example.com/c.md")
    assert captured["timeout"] == 7.5


def test_invalid_env_timeout_falls_back(monkeypatch):
    monkeypatch.setenv("WOP_HTTP_TIMEOUT", "not-a-number")
    captured = {}

    def fake_urlopen(request, timeout):
        captured["timeout"] = timeout
        return _FakeResponse(b"ok")

    monkeypatch.setattr(http_utils.urllib.request, "urlopen", fake_urlopen)
    http_utils.download_content("https://example.com/d.md")
    assert captured["timeout"] == http_utils.config.DEFAULT_HTTP_TIMEOUT_SECONDS


def test_call_api_posts_json_with_headers(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["method"] = request.get_method()
        captured["data"] = request.data
        captured["auth"] = request.get_header("Authorization")
        captured["key"] = request.get_header("Idempotency-key")
        return _FakeResponse(b'{"ok":true}')

    monkeypatch.setattr(http_utils, "_OPENER", _FakeOpener(fake_urlopen))
    text = http_utils.call_api(
        "post",
        "https://gw.example.com/a",
        body='{"a":1}',
        headers={"Authorization": "Bearer t", "Idempotency-Key": "k1"},
    )
    assert text == '{"ok":true}'
    assert captured["url"] == "https://gw.example.com/a"
    assert captured["method"] == "POST"
    assert captured["data"] == b'{"a":1}'
    assert captured["auth"] == "Bearer t"
    assert captured["key"] == "k1"


def test_call_api_get_sends_no_body(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout):
        captured["method"] = request.get_method()
        captured["data"] = request.data
        return _FakeResponse(b"ok")

    monkeypatch.setattr(http_utils, "_OPENER", _FakeOpener(fake_urlopen))
    http_utils.call_api("GET", "https://gw.example.com/a", body='{"ignored":1}')
    assert captured["method"] == "GET"
    assert captured["data"] is None


def test_call_api_http_error_includes_status_and_body(monkeypatch):
    def fake_urlopen(request, timeout):
        raise urllib.error.HTTPError(
            "https://gw.example.com/a", 403, "Forbidden", {}, _FakeResponse(b"OP_GW_1033")
        )

    monkeypatch.setattr(http_utils, "_OPENER", _FakeOpener(fake_urlopen))
    with pytest.raises(http_utils.ApiCallError) as exc:
        http_utils.call_api("POST", "https://gw.example.com/a", body="{}")
    assert "HTTP 403" in str(exc.value)
    assert "OP_GW_1033" in str(exc.value)


def test_call_api_http_error_redacts_credentials_and_escapes(monkeypatch):
    body = (
        '{"code":"OP_GW_1033","note":"Authorization: auth-tok-1234\n'
        'Bearer sk-test-bearer-5678","refresh_token":"rt_test_9012","detail":"line1\n\u202eline2"}'
    ).encode("utf-8")

    def fake_urlopen(request, timeout):
        raise urllib.error.HTTPError(
            "https://gw.example.com/a", 403, "Forbidden", {}, _FakeResponse(body)
        )

    monkeypatch.setattr(http_utils, "_OPENER", _FakeOpener(fake_urlopen))
    with pytest.raises(http_utils.ApiCallError) as exc:
        http_utils.call_api("POST", "https://gw.example.com/a", body="{}")
    msg = str(exc.value)
    assert "OP_GW_1033" in msg
    assert "[REDACTED]" in msg
    for secret in ("auth-tok-1234", "sk-test-bearer-5678", "rt_test_9012"):
        assert secret not in msg
    assert "\n" not in msg
    assert "\u202e" not in msg


@pytest.mark.parametrize(
    "raw, secret",
    [
        ("Authorization: Bearer DUMMY_A_TOK", "DUMMY_A_TOK"),
        ('{"Authorization":"Bearer DUMMY_B_TOK"}', "DUMMY_B_TOK"),
        ('{"Authorization":"Basic DUMMY_C_TOK"}', "DUMMY_C_TOK"),
        ("Authorization: Basic DUMMY_D_TOK", "DUMMY_D_TOK"),
        ("Set-Cookie: session=DUMMY_E_TOK; Path=/", "DUMMY_E_TOK"),
        ("Cookie: session=DUMMY_E2_TOK", "DUMMY_E2_TOK"),
        ('{"password":"DUMMY_F_TOK"}', "DUMMY_F_TOK"),
        ('{"access_token":"DUMMY_G_TOK"}', "DUMMY_G_TOK"),
        ('{"refresh_token":"DUMMY_H_TOK"}', "DUMMY_H_TOK"),
        ("https://gw/x?token=DUMMY_I_TOK", "DUMMY_I_TOK"),
        ("Authorization: Digest QZ7J", "QZ7J"),
        ("Authorization: Token QZ8K", "QZ8K"),
        ('{"Authorization":"Bearer \\"QZ9L\\""}', "QZ9L"),
        ('authorization="Bearer QZ0M"', "QZ0M"),
    ],
)
def test_error_excerpt_redacts_credentials(raw, secret):
    out = http_utils._error_excerpt(raw.encode("utf-8"))
    assert secret not in out
    assert "[REDACTED]" in out

def test_error_excerpt_caps_at_512_chars():
    out = http_utils._error_excerpt(("Z" * 600).encode("utf-8"))
    assert out == "Z" * 512

def test_call_api_http_error_body_truncated(monkeypatch):
    body = b"E" * 70000

    def fake_urlopen(request, timeout):
        raise urllib.error.HTTPError(
            "https://gw.example.com/a", 502, "Bad Gateway", {}, _FakeResponse(body)
        )

    monkeypatch.setattr(http_utils, "_OPENER", _FakeOpener(fake_urlopen))
    with pytest.raises(http_utils.ApiCallError) as exc:
        http_utils.call_api("POST", "https://gw.example.com/a", body="{}")
    msg = str(exc.value)
    assert "HTTP 502" in msg
    assert len(msg) < 1000
    assert "E" * (http_utils.MAX_ERROR_EXCERPT_CHARS + 1) not in msg


def test_call_api_network_error_wrapped(monkeypatch):
    def fake_urlopen(request, timeout):
        raise urllib.error.URLError("boom")

    monkeypatch.setattr(http_utils, "_OPENER", _FakeOpener(fake_urlopen))
    with pytest.raises(http_utils.ApiCallError):
        http_utils.call_api("POST", "https://gw.example.com/a", body="{}")


def test_call_api_refuses_redirects():
    assert http_utils._NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://evil") is None


def test_call_api_rejects_oversized_response(monkeypatch):
    big = b"x" * (http_utils.MAX_RESPONSE_BYTES + 1)
    monkeypatch.setattr(http_utils, "_OPENER", _FakeOpener(lambda request, timeout: _FakeResponse(big)))
    with pytest.raises(http_utils.ApiCallError, match="上限"):
        http_utils.call_api("POST", "https://gw.example.com/a", body="{}")


def test_call_api_enforces_total_deadline(monkeypatch):
    ticks = iter([0.0, 0.0, 99.0])
    monkeypatch.setattr(http_utils.time, "monotonic", lambda: next(ticks, 99.0))
    payload = b"x" * (http_utils._READ_CHUNK * 2)
    monkeypatch.setattr(http_utils, "_OPENER", _FakeOpener(lambda request, timeout: _FakeResponse(payload)))
    with pytest.raises(http_utils.ApiCallError, match="超时"):
        http_utils.call_api("POST", "https://gw.example.com/a", body="{}", timeout=1.0)


def test_call_api_invalid_url_wrapped(monkeypatch):
    def fake_urlopen(request, timeout):
        raise ValueError("unknown url type")

    monkeypatch.setattr(http_utils, "_OPENER", _FakeOpener(fake_urlopen))
    with pytest.raises(http_utils.ApiCallError):
        http_utils.call_api("GET", "https://gw.example.com/a")
