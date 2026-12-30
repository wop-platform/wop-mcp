"""Record System 地基：脱敏表、输入边界、分桶与权限、分片与 blob、HEAD、残行修复、保留清理。"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import stat
import sys
import time

import pytest

from wop_mcp import http_utils
from wop_mcp import main as wop_main
from wop_mcp import records

V = "<REDACTED>"
KEY = "<REDACTED_PRIVATE_KEY>"
ID_NO = "110101199001011234"
MOBILE = "13800005678"
PEM = "-----BEGIN RSA PRIVATE KEY-----\n" + "MIIEow" * 40 + "\n-----END RSA PRIVATE KEY-----"
LONG_B64 = "QUJD" * 100
LINK = "https://gw.example.com/sign?token=abc&x=1#frag"
PAIR = ["request_prepared", "response_received"]
HEAD_KEYS = {
    "schema_version": 1,
    "updated_at": None,
    "raw_cursor": 0,
    "active_jobs": [],
    "recent_done": [],
    "pending_approvals": [],
    "pending_human_actions": [],
    "attention": [],
    "pending_event_count": 0,
    "next_recommended_action": None,
    "reminders_shown": {},
}


def masked(harness, key, value):
    return records._redact({key: value}, None, harness.salt)[key]


def compact(payload) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def line(seq: int, kind: str = "response_received", **extra) -> str:
    """手写一条 journal 行，用来摆出崩溃 / 过期等现场。"""
    row = {"seq": seq, "ts": 1, "type": kind, "tool": "wop_call_api", "job_id": None, "step": None, "trace_id": None}
    return json.dumps({**row, **extra}, separators=(",", ":")) + "\n"


def aged(path, days: float) -> None:
    moment = time.time() - days * 86400
    os.utime(path, (moment, moment))


# ---------- 信任边界：§4.6 脱敏表（默认打码，白名单放行对账句柄） ----------


@pytest.mark.parametrize("key", ["idCard", "userIdNo", "idNo", "accountNo", "userBankNo"])
def test_id_and_bank_card_keys_keep_last4_and_fingerprint(harness, key):
    assert masked(harness, key, ID_NO) == f"****1234#fp:{harness.fp(ID_NO)}"


@pytest.mark.parametrize("key", ["userMobile", "loginMobile", "contactUserMobile", "sendPhoneNumber", "receivePhoneNumber", "contactPhone", "bank_mobile"])
def test_mobile_keys_mask_the_middle_digits(harness, key):
    assert masked(harness, key, MOBILE) == f"138****5678#fp:{harness.fp(MOBILE)}"


@pytest.mark.parametrize("key", ["accountName", "idName", "userName", "contactRealName", "sendLinker", "receiveLinker"])
def test_name_keys_keep_surname_and_fingerprint(harness, key):
    assert masked(harness, key, "张三丰") == f"张*#fp:{harness.fp('张三丰')}"


@pytest.mark.parametrize("key", ["voucher", "nextActionUrl", "idNoFront", "idNoBack", "faceAuthRedirectUrl", "deliverables"])
@pytest.mark.parametrize(
    "value, kept",
    [
        (LINK, "https://gw.example.com/sign"),
        ("https://user:pass@GW.example.com:8443/p?q=1", "https://GW.example.com:8443/p"),
        ("不是链接", V),
        ("http://[::1", V),
    ],
)
def test_link_keys_drop_query_fragment_and_userinfo(harness, key, value, kept):
    expected = V if kept == V else f"{kept}#fp:{harness.fp(value)}"
    assert masked(harness, key, value) == expected


def test_masks_apply_at_any_depth_and_inside_lists(harness):
    value = {
        "operator": {"operatorName": "李四", "mobile": MOBILE},
        "deliverables": [LINK, "https://h/x?a=1"],
        "details": [{"message": "hi 13800005678"}],
        "cards": ["6222020200012345678"],
    }
    assert records._redact(value, None, harness.salt) == {
        "operator": {"operatorName": f"李*#fp:{harness.fp('李四')}", "mobile": f"138****5678#fp:{harness.fp(MOBILE)}"},
        "deliverables": [f"https://gw.example.com/sign#fp:{harness.fp(LINK)}", f"https://h/x#fp:{harness.fp('https://h/x?a=1')}"],
        "details": [{"message": f"hi 138****5678#fp:{harness.fp(MOBILE)}"}],
        "cards": [V],
    }


def test_free_text_keys_keep_the_text_with_only_the_patterns_masked(harness):
    text = f"给 {MOBILE} 打款，凭证 sk-wop-{'z' * 43}，附 {PEM}"
    assert masked(harness, "remark", text) == f"给 138****5678#fp:{harness.fp(MOBILE)} 打款，凭证 {V}，附 {KEY}"
    assert masked(harness, "serviceContent", 12) == V


@pytest.mark.parametrize("key", ["uscc", "batchNo", "merchantOrderNo", "subMchId", "code", "traceId"])
def test_reconciliation_and_summary_fields_pass_through(harness, key):
    assert masked(harness, key, "91440300MA5E2X8L") == "91440300MA5E2X8L"


@pytest.mark.parametrize(
    "key, value, expected",
    [
        ("subMchId", 123456, 123456),
        ("batchNo", "sk-wop-" + "z" * 43, V),
        ("traceId", "A" * 300, KEY),
        ("code", PEM, KEY),
        ("serviceContent", "ok", "ok"),
        ("msg", "ok", V),
    ],
)
def test_whitelist_still_scans_secret_shapes_and_unknown_keys_default_to_redacted(harness, key, value, expected):
    assert masked(harness, key, value) == expected


@pytest.mark.parametrize(
    "key",
    ["accessToken", "client_secret", "password", "passwd", "pwd", "apiKey", "api_key", "privateKey", "private_key", "accessKey", "x-api-key", "Authorization", "Cookie", "Set-Cookie"],
)
def test_secret_named_keys_are_never_persisted(harness, key):
    assert masked(harness, key, "whatever") == V


@pytest.mark.parametrize("value", ["text", 13800005678, True, None])
def test_unknown_keys_and_top_level_scalars_default_to_redacted(harness, value):
    assert records._redact({"unknown": value, "nested": {"x": value}}, None, harness.salt) == {"unknown": V, "nested": {"x": V}}
    assert records._redact(value, None, harness.salt) == V


@pytest.mark.parametrize("key, value", [("userMobile", None), ("userMobile", 138), ("idCard", "1234"), ("accountName", "张"), ("userMobile", "1234567"), ("voucher", 12)])
def test_masks_refuse_values_they_cannot_hide(harness, key, value):
    assert masked(harness, key, value) == V


def test_private_keys_and_secrets_never_reach_disk(harness):
    harness.seed()
    harness.reply = http_utils.ApiCallError(
        "HTTP 请求失败 url=https://gw.example.com/pay 原因=" + PEM + " " + LONG_B64 + " " + harness.token
    )
    body = json.dumps({"privateKey": PEM, "pem": LONG_B64, "uscc": PEM, "batchNo": LONG_B64, "nested": {"password": "p@ss", "api_token": "t"}})
    result = wop_main.wop_call_api("/pay", body=body)

    rows = harness.rows()
    assert [row["type"] for row in rows] == ["request_prepared", "request_failed"]
    assert rows[0]["request"] == {"privateKey": V, "pem": V, "uscc": KEY, "batchNo": KEY, "nested": {"password": V, "api_token": V}}
    assert rows[1]["error"] == "HTTP 请求失败 url=https://gw.example.com/pay#fp:" + harness.fp("https://gw.example.com/pay") + f" 原因={KEY} {KEY} {V}"
    raw = harness.raw()
    for secret in ("MIIEow", "QUJDQUJD", harness.token, "p@ss"):
        assert secret.encode() not in raw
    assert result == str(harness.reply)  # 返回值照旧带原文


def test_error_summary_is_scrubbed_and_bounded(harness):
    harness.seed()
    url = "https://user:secret@gw.example.com/query?idCard=" + ID_NO
    harness.reply = http_utils.ApiCallError("HTTP 请求失败 url=" + url + " 原因=" + MOBILE + " 很长的原因说明，" * 100)
    wop_main.wop_call_api("/query?idCard=" + ID_NO, method="GET")

    rows = harness.rows()
    assert [row["type"] for row in rows] == ["request_prepared", "request_failed"]
    assert rows[0]["api"] == f"/query?idCard=****1234#fp:{harness.fp(ID_NO)}"
    error = rows[1]["error"]
    assert error.startswith(f"HTTP 请求失败 url=https://gw.example.com/query#fp:{harness.fp(url)} 原因=138****5678#fp:{harness.fp(MOBILE)} 很长的原因说明，")
    assert len(error) == 512
    raw = harness.raw().decode()
    for secret in (ID_NO, MOBILE, "secret", "user:"):
        assert secret not in raw


# ---------- 输入边界 ----------


@pytest.mark.parametrize("body, size", [("", 0), ("   ", 3), ("not json {", 10), (None, 0)])
def test_non_json_bodies_are_redacted_with_byte_counts(harness, body, size):
    harness.reply = "OK"
    wop_main.wop_call_api("/pay", body=body)

    rows = harness.rows()
    assert [row["type"] for row in rows] == PAIR
    assert (rows[0]["request"], rows[0]["blob"], rows[0]["request_bytes"]) == (V, None, size)
    assert (rows[1]["response"], rows[1]["bytes"]) == (V, 2)


@pytest.mark.parametrize(
    "body, expected",
    [
        ("123", V),
        ('"abc"', V),
        ("null", V),
        ("true", V),
        ("[1, 2]", [V, V]),
        ('{"a": [1, {"b": null}]}', {"a": [V, {"b": V}]}),
    ],
)
def test_json_bodies_keep_structure_and_redact_every_leaf(harness, body, expected):
    wop_main.wop_call_api("/pay", body=body)

    rows = harness.rows()
    assert [row["type"] for row in rows] == PAIR
    assert rows[0]["request"] == expected


def test_payload_over_64kib_goes_to_a_blob_file(harness, monkeypatch):
    monkeypatch.setattr(records, "BLOB_BYTES", 64)
    harness.seed()
    expected = {"data": {f"k{i}": V for i in range(10)}}  # 脱敏后仍超过阈值
    harness.reply = json.dumps({"data": {f"k{i}": i for i in range(10)}})
    wop_main.wop_call_api("/pay", body=json.dumps({"req": {"data": {f"k{i}": i for i in range(10)}}}))

    rows = harness.rows()
    assert [row["type"] for row in rows] == PAIR
    prepared, received = rows
    for row, field, value in ((prepared, "request", {"req": expected}), (received, "response", expected)):
        data = compact(value).encode()
        digest = hashlib.sha256(data).hexdigest()
        blob = harness.bucket() / "blobs" / f"{row['seq']}-{digest[:12]}.json"
        assert (row[field], row["blob"], blob.read_bytes()) == (None, {"file": blob.name, "sha256": digest, "bytes": len(data)}, data)
    assert prepared["request_bytes"] == len(harness.calls[0]["body"].encode())
    assert received["bytes"] == len(harness.reply.encode())


def test_inline_blob_threshold_is_64kib_after_redaction(harness, monkeypatch):
    monkeypatch.setattr(records, "BLOB_BYTES", 64)

    def sized(extra: int) -> str:
        return compact({"k0": V, "k1": V, "x" * (11 + extra): V})

    assert len(sized(0)) == 64
    wop_main.wop_call_api("/pay", body=sized(0))
    wop_main.wop_call_api("/pay", body=sized(1))

    rows = harness.rows()
    assert [row["type"] for row in rows] == PAIR * 2
    assert [row["blob"] is None for row in rows[:3]] == [True, True, False]  # 恰好 64 字节仍内联
    assert rows[2]["blob"]["file"].startswith("3-") and rows[2]["request"] is None
    assert rows[3]["blob"] is None


@pytest.mark.parametrize(
    "env, age, kept",
    [("7", 8, False), ("2.5", 3, False), ("7", 6, True), ("", 31, False), ("abc", 31, False), ("0", 31, False), ("-3", 31, False), ("abc", 29, True)],
)
def test_expired_shards_are_deleted_on_the_next_write(harness, monkeypatch, env, age, kept):
    """非法 / 非正的保留天数回落到 30 天；过期分片在下次写入时才清。"""
    monkeypatch.setenv("WOP_RECORD_RETENTION_DAYS", env)
    bucket = harness.seed()
    old = bucket / "journal" / "000001.jsonl"
    old.write_text(line(1, "request_prepared", api="/x") + line(2, pair_seq=1))
    aged(old, age)

    wop_main.wop_call_api("/pay", body="{}")

    rows = harness.rows()
    assert [row["seq"] for row in rows] == ([1, 2, 3, 4] if kept else [1, 2])
    assert (rows[0]["api"] == "/x") is kept  # 删光后新分片会复用 000001.jsonl 这个名字，看内容不看文件是否存在


def test_shard_with_an_unanswered_request_is_never_expired(harness):
    bucket = harness.seed()
    old = bucket / "journal" / "000001.jsonl"
    old.write_text(line(1, "request_prepared", api="/x") + line(2, pair_seq=1) + line(3, "request_prepared", api="/y"))
    aged(old, 400)

    wop_main.wop_call_api("/pay", body="{}")

    assert old.exists()
    assert [row["seq"] for row in harness.rows()] == [1, 2, 3, 4, 5]


def test_unparseable_line_blocks_all_cleanup(harness):
    bucket = harness.seed()
    broken, stale = bucket / "journal" / "000001.jsonl", bucket / "journal" / "000002.jsonl"
    broken.write_text("{not json\n" + line(1, pair_seq=0))
    stale.write_text(line(2, pair_seq=1))
    aged(broken, 400)
    aged(stale, 400)

    wop_main.wop_call_api("/pay", body="{}")

    assert broken.exists() and stale.exists()
    assert [json.loads(row)["seq"] for row in stale.read_text().splitlines()] == [2, 3, 4]


def test_blobs_of_an_expired_shard_are_deleted_and_salt_stays(harness):
    bucket = harness.seed()
    old = bucket / "journal" / "000001.jsonl"
    old.write_text(line(1, "request_prepared", api="/x") + line(2, pair_seq=1))
    aged(old, 400)
    blobs = [bucket / "blobs" / name for name in ("1-aaaaaaaaaaaa.json", "2-bbbbbbbbbbbb.json", "9-cccccccccccc.json")]
    for blob in blobs:
        blob.write_text("{}")

    wop_main.wop_call_api("/pay", body="{}")

    assert [row.get("api") for row in harness.rows()[:2]] == ["/pay", None]  # 旧分片已删，新行从 seq 1 重新起
    assert [blob.name for blob in blobs if blob.exists()] == ["9-cccccccccccc.json"]
    assert (harness.root / ".salt").read_bytes() == harness.salt


def test_seq_does_not_restart_after_every_shard_is_expired(harness, monkeypatch):
    """T20：分片删光后 seq 接着 HEAD.raw_cursor 走，新分片按新 seq 命名，不回绕。"""
    monkeypatch.setenv("WOP_RECORD_RETENTION_DAYS", "7")
    bucket = harness.seed()
    old = bucket / "journal" / "000001.jsonl"
    old.write_text(line(1, "request_prepared", api="/x") + line(2, pair_seq=1))
    aged(old, 8)
    (bucket / "HEAD.json").write_text(json.dumps({**HEAD_KEYS, "updated_at": 5, "raw_cursor": 40}))

    wop_main.wop_call_api("/pay", body="{}")

    assert [path.name for path in (bucket / "journal").iterdir()] == ["000041.jsonl"]
    assert [row["seq"] for row in harness.rows()] == [41, 42]


# ---------- 分桶、权限与降级 ----------


def test_bucket_name_follows_the_spec_and_local_account_is_separate(harness, monkeypatch):
    salt = os.urandom(32)
    scope = f"{harness.gateway}\n{harness.token}".encode()
    assert records._bucket_name(salt) == "acct-" + hmac.new(salt, scope, "sha256").hexdigest()[:12]
    monkeypatch.setenv("WOP_TOKEN", "")
    assert records._bucket_name(salt) == "acct-local"


def test_accounts_get_separate_buckets_and_seq_spaces(harness, monkeypatch):
    other = harness.seed(harness.other_token)
    monkeypatch.setenv("WOP_TOKEN", harness.other_token)
    wop_main.wop_call_api("/pay", body="{}")
    monkeypatch.setenv("WOP_TOKEN", harness.token)
    wop_main.wop_call_api("/pay", body="{}")

    assert [row["seq"] for row in harness.rows(harness.other_token)] == [1, 2]
    assert [row["seq"] for row in harness.rows()] == [1, 2]
    assert harness.bucket() != other


def test_root_dir_readable_by_others_refuses_journal_writes(harness, capsys):
    harness.root.mkdir()
    os.chmod(harness.root, 0o755)

    wop_main.wop_call_api("/pay", body="{}")
    out, err = capsys.readouterr()

    assert harness.calls[0]["url"] == harness.gateway + "/pay" and not list(harness.root.iterdir())
    assert out == "" and "chmod 700" in err and err.count("\n") == 1
    os.chmod(harness.root, 0o700)
    wop_main.wop_call_api("/pay", body="{}")
    assert [row["seq"] for row in harness.rows()] == [1, 2]


def test_records_under_a_git_checkout_suggest_gitignore_once(harness, monkeypatch, tmp_path, capsys):
    (tmp_path / ".git").mkdir()
    monkeypatch.setenv("WOP_RECORD_DIR", str(tmp_path / "records"))
    wop_main.wop_call_api("/pay", body="{}")
    wop_main.wop_call_api("/pay", body="{}")
    out, err = capsys.readouterr()

    assert [row["seq"] for row in harness.rows()] == [1, 2, 3, 4]
    assert out == "" and "留痕失败" not in err and ".gitignore" in err and err.count("\n") == 1


def test_directories_are_0700_and_files_0600(harness):
    wop_main.wop_call_api("/pay", body="{}")

    paths = list(harness.root.rglob("*"))
    assert {stat.S_IMODE(path.stat().st_mode) for path in paths if path.is_dir()} == {0o700}
    assert {stat.S_IMODE(path.stat().st_mode) for path in paths if path.is_file()} == {0o600}


def test_unwritable_stderr_does_not_break_the_tool(harness, monkeypatch):
    class Closed:
        def write(self, text):
            raise ValueError("I/O operation on closed file")

    monkeypatch.setattr(sys, "stderr", Closed())
    harness.root.mkdir()
    os.chmod(harness.root, 0o755)

    assert wop_main.wop_call_api("/pay", body="{}") == "{}"


def test_missing_fcntl_degrades_to_one_stderr_warning_per_call(harness, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "fcntl", None)

    assert [wop_main.wop_call_api("/pay", body="{}") for _ in range(2)] == ["{}", "{}"]
    out, err = capsys.readouterr()

    assert not harness.bucket().exists()
    assert out == "" and "留痕失败" in err and err.count("\n") == 2


# ---------- 分片、HEAD 与数据丢失路径 ----------


def test_shard_rotates_when_full_and_sequence_stays_contiguous(harness, monkeypatch):
    monkeypatch.setattr(records, "SHARD_BYTES", 200)
    for _ in range(6):
        wop_main.wop_call_api("/pay", body="{}")

    shards = sorted((harness.bucket() / "journal").glob("*.jsonl"))
    assert len(shards) > 1
    assert all(shard.stat().st_size >= 200 for shard in shards[:-1])  # 只有写满的分片才会被换下
    assert [int(shard.name[:6]) for shard in shards] == [json.loads(shard.read_text().splitlines()[0])["seq"] for shard in shards]
    assert [row["seq"] for row in harness.rows()] == list(range(1, 13))


def test_head_tracks_the_last_committed_row_and_leaves_no_temp_files(harness):
    wop_main.wop_call_api("/pay", body="{}")

    bucket = harness.bucket()  # 调用之后再取：没预置盐时目录名取决于实现自己生成的盐
    rows = harness.rows()
    head = bucket / "HEAD.json"
    assert [row["type"] for row in rows] == PAIR and head.exists()
    assert json.loads(head.read_text()) == {**HEAD_KEYS, "updated_at": rows[-1]["ts"], "raw_cursor": 2}
    assert sorted(path.name for path in bucket.iterdir()) == ["HEAD.json", "LOCK", "blobs", "journal"]


@pytest.mark.parametrize("state", ["lagging", "missing", "corrupt"])
def test_head_is_rebuilt_from_the_journal_on_the_next_write(harness, state):
    bucket = harness.seed()
    wop_main.wop_call_api("/pay", body="{}")
    head = bucket / "HEAD.json"
    assert head.exists(), "没有落 HEAD.json"
    if state == "lagging":
        head.write_text(json.dumps({**HEAD_KEYS, "updated_at": 1, "raw_cursor": 1}))
    elif state == "missing":
        head.unlink()
    else:
        head.write_text("{torn")

    wop_main.wop_call_api("/pay", body="{}")

    rows = harness.rows()
    assert [row["seq"] for row in rows] == [1, 2, 3, 4]
    assert json.loads(head.read_text()) == {**HEAD_KEYS, "updated_at": rows[-1]["ts"], "raw_cursor": 4}


def test_torn_tail_line_is_repaired_before_the_next_append(harness):
    bucket = harness.seed()
    shard = bucket / "journal" / "000001.jsonl"
    shard.write_text(line(1, "request_prepared", api="/x") + '{"seq":2,"ts":1,"type":"resp')  # 崩溃时只写了一半

    wop_main.wop_call_api("/pay", body="{}")

    text = shard.read_text()
    assert text.endswith("\n") and len(text.splitlines()) == 4
    repaired, prepared, received = harness.rows()[1:]
    assert (repaired["type"], repaired["seq"], repaired["tool"], repaired["shard"], repaired["line"]) == ("journal_repaired", 2, None, "000001.jsonl", 2)
    assert (prepared["seq"], received["seq"], received["pair_seq"]) == (3, 4, 3)


def test_invalid_complete_tail_line_is_truncated_and_repaired(harness):
    """尾行完整但不是合法 JSON：同样截断并补 journal_repaired，之后的 seq 接着走。"""
    bucket = harness.seed()
    shard = bucket / "journal" / "000001.jsonl"
    shard.write_text(line(1, "request_prepared", api="/x") + line(2, pair_seq=1) + "not json\n")

    wop_main.wop_call_api("/pay", body="{}")

    rows = harness.rows()
    assert [row["seq"] for row in rows] == [1, 2, 3, 4, 5]
    assert (rows[2]["type"], rows[2]["line"], rows[2]["tool"]) == ("journal_repaired", 3, None)
    assert [row["type"] for row in rows[3:]] == PAIR


def test_tail_scan_window_too_small_still_finds_the_last_row(harness, monkeypatch):
    monkeypatch.setattr(records, "TAIL_BYTES", 60)

    for _ in range(2):
        wop_main.wop_call_api("/pay", body="{}")

    assert [row["seq"] for row in harness.rows()] == [1, 2, 3, 4]


def test_tail_window_drops_the_partial_first_line(harness, monkeypatch):
    """分片比扫描窗口大：窗口开头的半行要丢掉，偏移仍按文件真实位置算，不能把好行当成残行截掉。"""
    monkeypatch.setattr(records, "TAIL_BYTES", 300)
    bucket = harness.seed()
    shard = bucket / "journal" / "000001.jsonl"
    shard.write_text("".join(line(seq, pair_seq=seq - 1) for seq in range(1, 7)))
    assert shard.stat().st_size > records.TAIL_BYTES + 1

    wop_main.wop_call_api("/pay", body="{}")

    assert shard.read_text().startswith(line(1, pair_seq=0))
    assert [row["seq"] for row in harness.rows()] == list(range(1, 9))


def test_a_shard_whose_only_line_is_torn_is_emptied_and_repaired(harness):
    bucket = harness.seed()
    (bucket / "journal" / "000001.jsonl").write_text('{"seq":1,"ts":1,"type":"reque')

    wop_main.wop_call_api("/pay", body="{}")

    rows = harness.rows()
    assert [row["seq"] for row in rows] == [1, 2, 3]
    assert (rows[0]["type"], rows[0]["line"]) == ("journal_repaired", 1)


def test_stray_files_in_journal_are_ignored(harness):
    bucket = harness.seed()
    (bucket / "journal" / "notes.txt").write_text("x")
    (bucket / "journal" / "000009.tmp").write_text("x")
    (bucket / "journal" / "abc-stale.jsonl").write_text(line(9, pair_seq=8))

    wop_main.wop_call_api("/pay", body="{}")

    shard = bucket / "journal" / "000001.jsonl"
    assert shard.exists(), "没有落留痕"
    assert [json.loads(row)["type"] for row in shard.read_text().splitlines()] == PAIR
    assert sorted(path.name for path in (bucket / "journal").iterdir()) == ["000001.jsonl", "000009.tmp", "abc-stale.jsonl", "notes.txt"]


def test_head_resource_serves_a_json_snapshot(harness):
    assert json.loads(wop_main.head_snapshot()) == HEAD_KEYS
    assert not harness.root.exists()  # 只读快照不产生任何副作用

    wop_main.wop_call_api("/pay", body="{}")
    wop_main.wop_call_api("/pay", body="{}")
    rows = harness.rows()
    head = json.loads(asyncio.run(wop_main.mcp.read_resource("wop://head"))[0].content)
    assert [row["type"] for row in rows] == PAIR * 2

    assert (head["raw_cursor"], head["updated_at"]) == (4, rows[-1]["ts"])
