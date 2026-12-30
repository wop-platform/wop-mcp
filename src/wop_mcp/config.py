# -*- coding: utf-8 -*-
"""运行配置：环境变量可覆盖，默认值指向生产文档中心 CDN。

环境变量清单：
- WOP_DOC_BASE_URL       文档中心基址（默认 assets.wanlianyida.com …/doc-center）
- WOP_GATEWAY_URL        网关基址（默认 https://openapi.wanlianyida.com；须 https）
- WOP_TOKEN              访问 Token（sk-wop- + 43 位 base62，仅调用网关 API 时需要；可带 Bearer 前缀）
- WOP_KEYS_DIR           密钥对私钥落盘目录（默认 ./keys）
- WOP_INDEX_CACHE_TTL    llms.txt 索引进程内缓存秒数（默认 300；<=0 表示不缓存）
- WOP_HTTP_TIMEOUT       HTTP 超时秒数（默认 15）
- WOP_RECORD_DIR         留痕根目录（默认 ~/.wop-mcp/records）
- WOP_RECORD_RETENTION_DAYS 留痕保留天数（默认 30；非法或 <=0 按 30）
"""
from __future__ import annotations

import os
from pathlib import Path

DEFAULT_DOC_BASE_URL = (
    "https://assets.wanlianyida.com/gtsp/platformResource/wop/doc-center"
)
DEFAULT_GATEWAY_URL = "https://openapi.wanlianyida.com"
DEFAULT_KEYS_DIR = "./keys"
DEFAULT_INDEX_CACHE_TTL_SECONDS = 300.0
DEFAULT_HTTP_TIMEOUT_SECONDS = 15.0
DEFAULT_RECORD_DIR = "~/.wop-mcp/records"
DEFAULT_RECORD_RETENTION_DAYS = 30.0


def doc_base_url() -> str:
    """文档中心基址（去尾部斜杠）。"""
    return os.environ.get("WOP_DOC_BASE_URL", DEFAULT_DOC_BASE_URL).rstrip("/")


def keys_dir() -> Path:
    """私钥落盘目录。"""
    return Path(os.environ.get("WOP_KEYS_DIR", DEFAULT_KEYS_DIR))


def gateway_url() -> str:
    """网关基址（去尾部斜杠）。"""
    return os.environ.get("WOP_GATEWAY_URL", DEFAULT_GATEWAY_URL).rstrip("/")


def access_token() -> str:
    """访问 Token（未配置返回空串；`Bearer ` 前缀按网关头格式惯例剥离）。"""
    token = os.environ.get("WOP_TOKEN", "").strip()
    if token[:7].lower() == "bearer ":
        token = token[7:].strip()
    return token


def index_cache_ttl_seconds() -> float:
    """llms.txt 索引缓存 TTL（秒）。"""
    raw = os.environ.get("WOP_INDEX_CACHE_TTL", "")
    try:
        return float(raw)
    except ValueError:
        return DEFAULT_INDEX_CACHE_TTL_SECONDS


def http_timeout_seconds() -> float:
    """HTTP 下载超时（秒）。"""
    raw = os.environ.get("WOP_HTTP_TIMEOUT", "")
    try:
        return float(raw)
    except ValueError:
        return DEFAULT_HTTP_TIMEOUT_SECONDS


def record_dir() -> Path:
    """留痕根目录（支持 ~）。"""
    return Path(os.environ.get("WOP_RECORD_DIR", DEFAULT_RECORD_DIR)).expanduser()


def record_retention_days() -> float:
    """留痕保留天数（非法或 <=0 按 30）。"""
    try:
        days = float(os.environ.get("WOP_RECORD_RETENTION_DAYS", ""))
    except ValueError:
        return DEFAULT_RECORD_RETENTION_DAYS
    return days if days > 0 else DEFAULT_RECORD_RETENTION_DAYS
