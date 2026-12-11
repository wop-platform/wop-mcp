# -*- coding: utf-8 -*-
"""HTTP 下载工具：stdlib urllib 实现，零额外依赖；失败重试一次后抛 DownloadError。"""
from __future__ import annotations

import urllib.error
import urllib.request

from . import __version__, config

RETRIES = 1


class DownloadError(RuntimeError):
    """下载失败（含 URL 与原因，供 MCP 工具直接以字符串外显）。"""


class ApiCallError(RuntimeError):
    """网关调用失败（含 HTTP 状态与响应体，供 MCP 工具直接以字符串外显）。"""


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
        method: HTTP 方法（GET/POST/...）。
        url: 完整 URL。
        body: 请求体（JSON 文本；GET 忽略）。
        headers: 额外请求头（Authorization / Idempotency-Key 等）。
        timeout: 超时秒数。

    Returns:
        响应正文文本。

    Raises:
        ApiCallError: 网络失败或 HTTP 非 2xx。
    """
    if timeout is None:
        timeout = config.http_timeout_seconds()
    request_headers = {"User-Agent": f"wop-mcp/{__version__}", "Content-Type": "application/json"}
    request_headers.update(headers or {})
    data = None if method.upper() == "GET" else body.encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=request_headers, method=method.upper())
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise ApiCallError(f"HTTP {exc.code} url={url} 响应={detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ApiCallError(f"HTTP 请求失败 url={url} 原因={exc}") from exc
