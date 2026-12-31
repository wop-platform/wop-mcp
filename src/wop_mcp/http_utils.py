# -*- coding: utf-8 -*-
"""HTTP 工具：stdlib urllib 实现，零额外依赖。

- download_content：文档下载，失败重试一次后抛 DownloadError。
- call_api：网关 API 调用，单次不重试（写操作靠 Idempotency-Key 去重），抛 ApiCallError。
"""
from __future__ import annotations

import http.client
import re
import time
import urllib.error
import urllib.request
from typing import NamedTuple

from . import __version__, config

RETRIES = 1
MAX_RESPONSE_BYTES = 10 * 1024 * 1024
MAX_ERROR_BODY_BYTES = 64 * 1024
MAX_ERROR_EXCERPT_CHARS = 512
_READ_CHUNK = 8192
# 错误响应体不可信：回显进对话前先脱敏凭据形态（Authorization/Bearer/token 等）
_CREDENTIAL_RE = re.compile(
    r"(?i)(?:"
    r"\bauthorization\b[\"']?[ \t]*[:=][ \t]*"
    r"(?:\"(?:[^\"\\\r\n]|\\.)*|'(?:[^'\\\r\n]|\\.)*|[^\s,;&\"']+(?:[ \t]+[^\s,;&\"']+)*)"
    r"|\bbearer\s+[\"']?[^\s,;&\"']+"
    r"|\b(?:access[_-]?|refresh[_-]?)?token\b[\"']?\s*[:=]\s*[\"']?[^\s,;&\"']+"
    r"|\b(?:password|secret|api[_-]?key)\b[\"']?\s*[:=]\s*[\"']?[^\s,;&\"']+"
    r"|\b(?:set-cookie|cookie)\b[\"']?\s*[:=]\s*(?:[^\s,;&\"']+=\s*)?[\"']?[^\s,;&\"']+"
    r")"
)

def _error_excerpt(raw: bytes) -> str:
    """网关错误体回显收窄：先脱敏凭据、再限长、最后转义非可打印字符（含换行/双向控制符）。"""
    text = _CREDENTIAL_RE.sub("[REDACTED]", raw.decode("utf-8", errors="replace"))
    text = text[:MAX_ERROR_EXCERPT_CHARS]
    return "".join(c if c.isprintable() else f"\\u{ord(c):04x}" for c in text)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """3xx 一律当错误：重定向会跨源转发 Authorization，且 301/302 把 POST 降级 GET。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class DownloadError(RuntimeError):
    """下载失败（含 URL 与原因，供 MCP 工具直接以字符串外显）。"""


class ApiResponse(NamedTuple):
    """网关响应：正文 + 真实 HTTP 状态码（供留痕记录 http_status）。"""

    body: str
    status: int


class ApiCallError(RuntimeError):
    """网关调用失败（含 HTTP 状态与响应体，供 MCP 工具直接以字符串外显）。"""

    def __init__(self, message: str, *, status: int | None = None, body: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.body = body


def download_content(url: str, timeout: float | None = None) -> str:
    """GET 下载文本内容（UTF-8）。

    Args:
        url: 完整 URL。
        timeout: 单次尝试超时秒数。

    Returns:
        响应正文文本。

    Raises:
        DownloadError: 重试耗尽仍失败。
    """
    if timeout is None:
        timeout = config.http_timeout_seconds()
    last_error: Exception | None = None
    for _ in range(RETRIES + 1):
        try:
            request = urllib.request.Request(
                url, headers={"User-Agent": f"wop-mcp/{__version__}"}
            )
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read().decode("utf-8", errors="replace")
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
    raise DownloadError(f"HTTP 请求失败 url={url} 原因={last_error}") from last_error


def call_api(
    method: str,
    url: str,
    body: str = "",
    headers: dict[str, str] | None = None,
    timeout: float | None = None,
) -> str:
    """调用网关 API（单次，不重试：写操作靠 Idempotency-Key 去重）。

    Args:
        method: HTTP 方法。
        url: 完整 URL。
        body: 请求体（JSON 文本；GET 忽略）。
        headers: 额外请求头（Authorization / Idempotency-Key 等）。
        timeout: 超时秒数。

    Returns:
        响应正文文本。

    Raises:
        ApiCallError: 网络失败或 HTTP 非 2xx。
    """
    return call_api_response(method, url, body=body, headers=headers, timeout=timeout).body


def call_api_response(
    method: str,
    url: str,
    body: str = "",
    headers: dict[str, str] | None = None,
    timeout: float | None = None,
) -> ApiResponse:
    """同 call_api，但返回正文与真实 HTTP 状态码，供留痕写 `response_received.http_status`。

    Raises:
        ApiCallError: 网络失败或 HTTP 非 2xx；HTTP 错误响应带 `status`/`body`，无 HTTP 响应时两者为 None。
    """
    if timeout is None:
        timeout = config.http_timeout_seconds()
    request_headers = {"User-Agent": f"wop-mcp/{__version__}", "Content-Type": "application/json"}
    request_headers.update(headers or {})
    data = None if method.upper() == "GET" else body.encode("utf-8")
    try:
        request = urllib.request.Request(
            url, data=data, headers=request_headers, method=method.upper()
        )
        with _OPENER.open(request, timeout=timeout) as response:
            return ApiResponse(_read_body(response, url, timeout), response.status)
    except urllib.error.HTTPError as exc:
        raw = exc.read(MAX_ERROR_BODY_BYTES)
        raise ApiCallError(
            f"HTTP {exc.code} url={url} 响应={_error_excerpt(raw)}",
            status=exc.code,
            body=raw.decode("utf-8", errors="replace"),
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        raise ApiCallError(f"HTTP 请求失败 url={url} 原因={exc}") from exc
    except ValueError:
        # http.client 对非法 header 抛 ValueError，消息含 header 原文（可能是 Authorization）
        raise ApiCallError(f"HTTP 请求失败 url={url} 原因=请求头或 URL 不合法") from None


def _read_body(response, url: str, timeout: float) -> str:
    """分块读取，限总时长与总字节：socket 超时只管单次操作，慢滴流能无限拖。"""
    deadline = time.monotonic() + timeout
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = response.read(_READ_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            raise ApiCallError(f"响应超过 {MAX_RESPONSE_BYTES} 字节上限 url={url}")
        chunks.append(chunk)
        if time.monotonic() > deadline:
            raise ApiCallError(f"HTTP 请求超时 url={url} 原因=响应超过 {timeout}s 总时限")
    return b"".join(chunks).decode("utf-8", errors="replace")
