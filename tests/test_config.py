# -*- coding: utf-8 -*-
"""config 单元测试：网关地址与访问 Token 的环境变量覆盖。"""
from wop_mcp import config


def test_gateway_url_default_and_env_override(monkeypatch):
    monkeypatch.delenv("WOP_GATEWAY_URL", raising=False)
    assert config.gateway_url() == "https://openapi.wanlianyida.com"
    monkeypatch.setenv("WOP_GATEWAY_URL", "https://gw.example.com/")
    assert config.gateway_url() == "https://gw.example.com"


def test_access_token_empty_by_default_and_stripped(monkeypatch):
    monkeypatch.delenv("WOP_TOKEN", raising=False)
    assert config.access_token() == ""
    monkeypatch.setenv("WOP_TOKEN", "  sk-wop-abc  ")
    assert config.access_token() == "sk-wop-abc"
