"""记录目录与保留天数的配置读取：沿用 config 的「环境变量 + 解析失败回落」惯例。"""
from __future__ import annotations

from pathlib import Path

import pytest

from wop_mcp import config


def test_record_dir_defaults_to_home_and_expands_user(monkeypatch, tmp_path):
    monkeypatch.delenv("WOP_RECORD_DIR", raising=False)
    assert config.record_dir() == Path("~/.wop-mcp/records").expanduser()
    monkeypatch.setenv("WOP_RECORD_DIR", str(tmp_path / "r"))
    assert config.record_dir() == tmp_path / "r"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("WOP_RECORD_DIR", "~/r")
    assert config.record_dir() == tmp_path / "r"


@pytest.mark.parametrize(
    "env, expected",
    [(None, 30.0), ("", 30.0), ("abc", 30.0), ("nan", 30.0), ("0", 30.0), ("-3", 30.0), ("7", 7.0), ("2.5", 2.5)],
)
def test_retention_days_fall_back_to_30_when_unset_or_invalid(monkeypatch, env, expected):
    if env is None:
        monkeypatch.delenv("WOP_RECORD_RETENTION_DAYS", raising=False)
    else:
        monkeypatch.setenv("WOP_RECORD_RETENTION_DAYS", env)
    assert config.record_retention_days() == expected
