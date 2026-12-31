"""共享夹具：留痕目录隔离到 tmp_path。

既有用例直接调 wop_call_api，不隔离会写进真实的 ~/.wop-mcp/records，所以隔离是 autouse。
"""
from __future__ import annotations

import hmac
import json
import os
from pathlib import Path

import pytest

from wop_mcp import main as wop_main

TOKEN = "sk-wop-" + "a" * 43
OTHER_TOKEN = "sk-wop-" + "b" * 43
GATEWAY = "https://gw.example.com"
SALT = bytes(range(32))


class Harness:
    """网关替身（reply 是返回文本或要抛的异常）+ 按固定盐读取留痕目录的工具。"""

    token = TOKEN
    gateway = GATEWAY
    other_token = OTHER_TOKEN

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("WOP_GATEWAY_URL", GATEWAY)
        monkeypatch.setenv("WOP_TOKEN", TOKEN)
        monkeypatch.setattr(wop_main.http_utils, "call_api", self)
        monkeypatch.setattr(wop_main.http_utils, "call_api_response", self.call_api_response, raising=False)
        self.reply: object = "{}"
        self.status = 200
        self.calls: list[dict] = []

    @property
    def root(self) -> Path:
        return Path(os.environ["WOP_RECORD_DIR"])

    @property
    def salt(self) -> bytes:
        """没预置盐时实现会自己生成随机盐，指纹和账户目录名要跟着磁盘上的盐走。"""
        path = self.root / ".salt"
        return path.read_bytes() if path.exists() else SALT

    def __call__(self, method, url, body="", headers=None, timeout=None):
        self.calls.append({"method": method, "url": url, "body": body, "headers": dict(headers or {})})
        if isinstance(self.reply, BaseException):
            raise self.reply
        return self.reply

    def call_api_response(self, method, url, body="", headers=None, timeout=None):
        return self(method, url, body=body, headers=headers, timeout=timeout), self.status

    def fp(self, value: str) -> str:
        """§4.6 指纹：带本地盐的 HMAC-SHA256 取前 6 位十六进制。"""
        return hmac.new(self.salt, value.encode(), "sha256").hexdigest()[:6]

    def bucket(self, token: str = TOKEN) -> Path:
        """§4.1：acct-<hex12>，hex12 = HMAC-SHA256(key=.salt, msg=gateway_url + "\\n" + WOP_TOKEN) 的前 12 位。"""
        scope = f"{GATEWAY}\n{token}".encode()
        return self.root / ("acct-" + hmac.new(self.salt, scope, "sha256").hexdigest()[:12])

    def seed(self, token: str = TOKEN) -> Path:
        """预写固定盐，返回已建好 journal / blobs 的账户目录。"""
        self.root.mkdir(parents=True, mode=0o700)
        (self.root / ".salt").write_bytes(SALT)
        for path in (self.bucket(token), self.bucket(token) / "journal", self.bucket(token) / "blobs"):
            path.mkdir(mode=0o700)
        return self.bucket(token)

    def rows(self, token: str = TOKEN) -> list[dict]:
        """按分片名（首 seq）与行序读出账户 journal 的全部行；任何一行不是 JSON 都会抛错。"""
        shards = sorted((self.bucket(token) / "journal").glob("*.jsonl"))
        lines = [line for shard in shards for line in shard.read_text(encoding="utf-8").splitlines()]
        return [json.loads(line) for line in lines]

    def raw(self) -> bytes:
        """记录根下所有文件的内容拼接，用于金丝雀断言。"""
        if not self.root.exists():
            return b""
        return b"".join(path.read_bytes() for path in sorted(self.root.rglob("*")) if path.is_file() and path.name != ".salt")


@pytest.fixture(autouse=True)
def isolated_record_env(monkeypatch, tmp_path):
    monkeypatch.setenv("WOP_RECORD_DIR", str(tmp_path / "records"))
    monkeypatch.delenv("WOP_RECORD_RETENTION_DAYS", raising=False)


@pytest.fixture
def harness(monkeypatch) -> Harness:
    return Harness(monkeypatch)
