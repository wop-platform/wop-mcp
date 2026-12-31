# -*- coding: utf-8 -*-
"""Record System 地基（设计稿 §4 的 MR1 子集）：wop_call_api 的留痕流水、脱敏与 HEAD 快照。

留痕失败绝不改变工具的返回值或异常，只向 stderr 打一行警告。
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from . import config

SHARD_BYTES = 8 * 1024 * 1024
BLOB_BYTES = 64 * 1024
TAIL_BYTES = 2 * BLOB_BYTES + 4096
ERROR_CHARS = 512
REDACTED = "<REDACTED>"
PRIVATE_KEY = "<REDACTED_PRIVATE_KEY>"
_PEM = re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----", re.DOTALL)
_PEM_HEAD = re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----.*", re.DOTALL)
_TOKEN = re.compile(r"sk-wop-[0-9A-Za-z]{43,}")
_B64 = re.compile(r"[A-Za-z0-9+/=]{256,}")
_LINK = re.compile(r"https?://\S+")
_ID_NO = re.compile(r"(?<![0-9Xx])\d{17}[0-9Xx](?![0-9Xx])")
_MOBILE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_SECRETS = ("token", "secret", "password", "passwd", "pwd", "apikey", "privatekey", "accesskey", "authorization", "cookie")


def _norm(key) -> str:
    return re.sub(r"[_\-]", "", str(key).lower())


_CLEAR = frozenset(map(_norm, ("uscc", "batchNo", "merchantOrderNo", "subMchId", "code", "traceId")))
_IDS = frozenset(map(_norm, ("idCard", "userIdNo", "idNo", "accountNo", "userBankNo")))
_NAMES = frozenset(map(_norm, ("accountName", "idName", "userName", "contactRealName", "sendLinker", "receiveLinker", "operatorName")))
_LINKS = frozenset(map(_norm, ("voucher", "nextActionUrl", "idNoFront", "idNoBack", "faceAuthRedirectUrl", "deliverables")))
_FREETEXT = frozenset(map(_norm, ("remark", "serviceContent", "message")))
_SALTS: dict = {}
_READY: set = set()
_HINTED: set = set()


def _fp(value: str, salt: bytes) -> str:
    return hmac.new(salt, value.encode(), "sha256").hexdigest()[:6]


def _mask_link(value: str, salt: bytes) -> str:
    try:
        parts = urlsplit(value)
    except ValueError:
        return REDACTED
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return REDACTED
    return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}{parts.path}#fp:{_fp(value, salt)}"


def _scrub(text: str, salt: bytes, pii: bool = False) -> str:
    """先清密钥形状（私钥 / Token / 超长 Base64）；pii=True 再打码链接、证件号、手机号。"""
    text = _PEM.sub(PRIVATE_KEY, text)
    text = _PEM_HEAD.sub(PRIVATE_KEY, text)
    text = _TOKEN.sub(REDACTED, text)
    text = _B64.sub(PRIVATE_KEY, text)
    if pii:
        text = _LINK.sub(lambda match: _mask_link(match.group(0), salt), text)
        text = _ID_NO.sub(lambda match: f"****{match.group(0)[-4:]}#fp:{_fp(match.group(0), salt)}", text)
        text = _MOBILE.sub(lambda match: f"{match.group(0)[:3]}****{match.group(0)[-4:]}#fp:{_fp(match.group(0), salt)}", text)
    return text


def _redact(value, key, salt: bytes):
    """§4.6：默认打码，白名单放行对账与汇总句柄；按键名逐层下推。"""
    if isinstance(value, dict):
        return {_scrub(str(name), salt, pii=True): _redact(item, name, salt) for name, item in value.items()}
    if isinstance(value, list):
        return [_redact(item, key, salt) for item in value]
    name = _norm(key)
    if not isinstance(value, str):
        return value if name in _CLEAR else REDACTED
    if not name or any(part in name for part in _SECRETS):
        return REDACTED
    if name in _CLEAR:
        return _scrub(value, salt)
    if name in _FREETEXT:
        return _scrub(value, salt, pii=True)
    if name in _IDS:
        return f"****{value[-4:]}#fp:{_fp(value, salt)}" if len(value) > 4 else REDACTED
    if "phone" in name or "mobile" in name:
        return f"{value[:3]}****{value[-4:]}#fp:{_fp(value, salt)}" if len(value) > 7 else REDACTED
    if name in _NAMES:
        return f"{value[0]}*#fp:{_fp(value, salt)}" if len(value) > 1 else REDACTED
    if name in _LINKS:
        return _mask_link(value, salt)
    return REDACTED


def _prepared(text, salt: bytes):
    """请求 / 响应体 → (脱敏后的值, 紧凑 JSON 字节, 原文字节数)；非 JSON 只留字节数。"""
    if not isinstance(text, str):
        return REDACTED, b"", 0
    try:
        value = _redact(json.loads(text), None, salt)
    except ValueError:
        return REDACTED, b"", len(text.encode("utf-8", "replace"))
    compact = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    return value, compact, len(text.encode("utf-8", "replace"))


def _write(path: Path, data: bytes) -> None:
    handle = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        os.write(handle, data)
        os.fsync(handle)
    finally:
        os.close(handle)


def _replace(path: Path, data: bytes) -> None:
    """先写同目录 .tmp 再 os.replace：读者只会看到完整的旧文件或新文件。"""
    _write(path.with_name(path.name + ".tmp"), data)
    os.replace(path.with_name(path.name + ".tmp"), path)


def _append(path: Path, data: bytes) -> None:
    handle = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
    try:
        while data:
            data = data[os.write(handle, data):]
        os.fsync(handle)
    finally:
        os.close(handle)


@contextlib.contextmanager
def _locked(path: Path):
    """排他锁每次打开、加锁、关闭：进程内不留 fd，fork 出的子进程才能各自竞争。"""
    import fcntl

    handle = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        os.close(handle)


def _say(message: str) -> None:
    try:
        print(f"wop-mcp {message}", file=sys.stderr)
    except Exception:
        pass  # stderr 写不出去也不能影响工具调用


def _salt(root: Path, create: bool = True) -> bytes:
    """账户指纹用的本地盐；每个进程每个根目录只读一次。"""
    key = (os.getpid(), str(root))
    if key not in _SALTS:
        path = root / ".salt"
        if create and not path.exists():
            with _locked(root / "LOCK"):
                if not path.exists():
                    _replace(path, os.urandom(32))
        _SALTS[key] = path.read_bytes()
    return _SALTS[key]


def _bucket_name(salt: bytes) -> str:
    """acct-<hex12>，hex12 = HMAC-SHA256(key=.salt, msg=gateway_url + "\\n" + token)[:12]；无 Token 用 acct-local。"""
    token = config.access_token()
    if not token:
        return "acct-local"
    scope = f"{config.gateway_url()}\n{token}".encode()
    return "acct-" + hmac.new(salt, scope, "sha256").hexdigest()[:12]


def _root() -> Path:
    root = config.record_dir()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if root.stat().st_mode & 0o077:
        raise PermissionError(f"记录根目录权限过宽，请执行 chmod 700 {root}")
    return root


def _account() -> tuple[Path, bytes]:
    """返回 (账户目录, 盐)；每个进程对每个账户只初始化一次。"""
    root = _root()
    salt = _salt(root)
    bucket = root / _bucket_name(salt)
    key = (os.getpid(), str(bucket))
    if key not in _READY:
        bucket.mkdir(mode=0o700, exist_ok=True)
        for part in ("journal", "blobs"):
            (bucket / part).mkdir(mode=0o700, exist_ok=True)
        with _locked(bucket / "LOCK"):
            _cleanup(bucket)
        _git_hint(root)
        _READY.add(key)
    return bucket, salt


def _git_hint(root: Path) -> None:
    """留痕目录落在 git 检出里时每个进程提醒一次加 .gitignore（不自动写任何文件）。"""
    for parent in (root, *root.parents):
        if (parent / ".git").exists():
            if parent not in _HINTED:
                _HINTED.add(parent)
                _say(f"留痕目录在 git 检出（{parent}）内，请把 {root} 加进 .gitignore")
            return


def _index(name: str) -> int:
    """文件名里的首 seq；不是 seq 前缀命名返回 -1。"""
    head = name.split("-", 1)[0].split(".", 1)[0]
    return int(head) if head.isdecimal() else -1


def _shards(journal: Path) -> list[Path]:
    """journal 下按首 seq 命名的分片，升序；临时文件与杂项不算。"""
    return sorted((path for path in journal.glob("*.jsonl") if _index(path.name) >= 0), key=lambda path: _index(path.name))


def _cleanup(bucket: Path) -> None:
    """删过期分片及其 blob；有未应答 request_prepared 的分片不删，任何一行解析不了就整体不动。"""
    try:
        shards = _shards(bucket / "journal")
        contents = [[json.loads(line) for line in shard.read_text(encoding="utf-8").splitlines()] for shard in shards]
        answered = {row["pair_seq"] for rows in contents for row in rows if "pair_seq" in row}
        pending = [{row["seq"] for row in rows if row.get("type") == "request_prepared"} - answered for rows in contents]
        spans = [(rows[0]["seq"], rows[-1]["seq"]) for rows in contents]
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return
    deadline = time.time() - config.record_retention_days() * 86400
    for shard, rows, waiting, (first, last) in zip(shards, contents, pending, spans, strict=True):
        if rows and not waiting and shard.stat().st_mtime < deadline:
            shard.unlink()
            for blob in (bucket / "blobs").glob("*.json"):
                if first <= _index(blob.name) <= last:
                    blob.unlink()


def _tail(shard: Path) -> tuple[int, int | None, int]:
    """返回 (最后一个完整行之后的偏移, 它的 seq 或 None, 它的起始偏移)；只扫尾部窗口，窗口里没有完整行就读整个分片。"""
    size = shard.stat().st_size
    with open(shard, "rb") as handle:
        handle.seek(max(0, size - TAIL_BYTES - 1))
        data = handle.read()
    base = 0
    if size > TAIL_BYTES + 1:
        cut = data.find(b"\n")
        if cut < 0 or cut == len(data) - 1:
            data = shard.read_bytes()
        else:
            base, data = size - len(data) + cut + 1, data[cut + 1:]
    end = data.rfind(b"\n")
    if end < 0:
        return 0, None, 0
    start = data.rfind(b"\n", 0, end) + 1
    try:
        row = json.loads(data[start:end])
        seq = row["seq"] if isinstance(row["seq"], int) else None
    except (KeyError, TypeError, ValueError):
        seq = None
    return base + end + 1, seq, base + start


def _encode(row: dict, salt: bytes) -> bytes:
    return (_scrub(json.dumps(row, ensure_ascii=False, separators=(",", ":")), salt) + "\n").encode()


def _repair(bucket: Path, salt: bytes, cursor: int) -> None:
    """尾分片末行没写完或不合法：截掉并补一条 journal_repaired；分片中部的损坏不动。"""
    shards = _shards(bucket / "journal")
    if not shards:
        return
    shard = shards[-1]
    end, seq, start = _tail(shard)
    if end == shard.stat().st_size and (seq is not None or not end):
        return
    with open(shard, "r+b") as handle:
        handle.truncate(start if seq is None else end)
        handle.flush()
        os.fsync(handle.fileno())
    row = {"seq": max(_tail(shard)[1] or 0, cursor) + 1, "ts": _now(), "type": "journal_repaired", "tool": None,
           "job_id": None, "step": None, "trace_id": None, "shard": shard.name, "line": shard.read_bytes().count(b"\n") + 1}
    _append(shard, _encode(row, salt))


def _inline(bucket: Path, seq: int, field: str, size_field: str, prepared: tuple) -> dict:
    """脱敏后的载荷不超过 BLOB_BYTES 就内联，否则落 blobs/ 并在行里留指针。"""
    value, compact, size = prepared
    if len(compact) <= BLOB_BYTES:
        return {field: value, "blob": None, size_field: size}
    digest = hashlib.sha256(compact).hexdigest()
    _write(bucket / "blobs" / f"{seq}-{digest[:12]}.json", compact)
    return {field: None, "blob": {"file": f"{seq}-{digest[:12]}.json", "sha256": digest, "bytes": len(compact)}, size_field: size}


def _read_head(bucket: Path) -> dict:
    try:
        head = json.loads((bucket / "HEAD.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        head = None
    return {**_initial_head(), **head} if isinstance(head, dict) else _initial_head()


def _initial_head() -> dict:
    return {"schema_version": 1, "updated_at": None, "raw_cursor": 0, "active_jobs": [], "recent_done": [],
            "pending_approvals": [], "pending_human_actions": [], "attention": [], "pending_event_count": 0,
            "next_recommended_action": None, "reminders_shown": {}}


def _journal_locked(bucket: Path, salt: bytes, build, head_hook=None) -> int:
    """桶锁内提交一行 journal 并替换 HEAD；head_hook 在 journal fsync 后、HEAD 替换前执行。"""
    head = _read_head(bucket)
    cursor = head.get("raw_cursor")
    cursor = cursor if isinstance(cursor, int) else 0
    _repair(bucket, salt, cursor)
    shards = _shards(bucket / "journal")
    tail = _tail(shards[-1])[1] if shards else None
    seq = max(tail or 0, cursor) + 1
    extra = build(seq, bucket, salt)
    row = {"seq": seq, "ts": _now(), "tool": "wop_call_api", "job_id": None, "step": None, "trace_id": None, **extra}
    if not shards or shards[-1].stat().st_size >= SHARD_BYTES:
        shards.append(bucket / "journal" / f"{seq:06d}.jsonl")
    _append(shards[-1], _encode(row, salt))
    head.update(raw_cursor=seq, updated_at=row["ts"])
    if head_hook is not None:
        head = head_hook(head) or head
    _replace(bucket / "HEAD.json", json.dumps(head, ensure_ascii=False, indent=2).encode())
    return seq


def _commit(build) -> int:
    """一次原子提交（桶锁内）：修残尾 → 定 seq → 追加并 fsync → 替换 HEAD；返回本次 seq。"""
    bucket, salt = _account()
    with _locked(bucket / "LOCK"):
        return _journal_locked(bucket, salt, build)


def _now() -> int:
    return int(time.time() * 1000)


def head_json() -> str:
    """HEAD.json 快照（只读：不建目录、不建盐）。"""
    head = _initial_head()
    try:
        root = config.record_dir()
        data = json.loads((root / _bucket_name(_salt(root, create=False)) / "HEAD.json").read_text(encoding="utf-8"))
        if isinstance(data, dict):
            head.update(data)
    except (OSError, ValueError):
        pass
    return json.dumps(head, ensure_ascii=False, separators=(",", ":"))


class CallSpan:
    """一次 wop_call_api 的留痕区间：进入时落 request_prepared，退出时落结果行；落盘失败只警告一次。"""

    def __init__(self, api: str, idempotency_key: str | None, key_source: str, request: str | None) -> None:
        self.api, self.key, self.source, self.request = api, idempotency_key, key_source, request
        self.response: str | None = None
        self.status: int | None = None
        self.seq: int | None = None
        self._start = 0.0
        self._warned = False

    def __enter__(self):
        self._start = time.monotonic()
        try:
            self.seq = _commit(_request_row(self))
        except Exception as exc:
            self._warn(exc)
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is None or issubclass(exc_type, Exception):
            try:
                _commit(_result_row(self, exc_type, exc))
            except Exception as fail:
                self._warn(fail)
        return False

    def _warn(self, exc: Exception) -> None:
        if not self._warned:
            self._warned = True
            _say(f"留痕失败（本次调用照常执行）：{type(exc).__name__}: {' '.join(str(exc).split())[:ERROR_CHARS]}")


def _request_row(span: CallSpan):
    def build(seq: int, bucket: Path, salt: bytes) -> dict:
        row = {"type": "request_prepared", "api": _scrub(span.api, salt, pii=True),
               "idempotency_key": _scrub(span.key, salt) if span.key else None,
               "idempotency_key_source": span.source}
        row.update(_inline(bucket, seq, "request", "request_bytes", _prepared(span.request, salt)))
        return row
    return build


def _result_row(span: CallSpan, exc_type, exc):
    def build(seq: int, bucket: Path, salt: bytes) -> dict:
        elapsed = int((time.monotonic() - span._start) * 1000)
        if exc_type is None:
            value, compact, size = _prepared(span.response, salt)
            status = span.status
        elif getattr(exc, "status", None) is not None:
            value, compact, size = _prepared(getattr(exc, "body", None), salt)
            status = exc.status
        else:
            return {"type": "request_failed", "pair_seq": span.seq, "http_status": None, "elapsed_ms": elapsed,
                    "error_class": exc_type.__name__, "error": _scrub(str(exc), salt, pii=True)[:ERROR_CHARS]}
        code, trace = (value.get("code"), value.get("traceId")) if isinstance(value, dict) else (None, None)
        row = {"type": "response_received", "pair_seq": span.seq, "elapsed_ms": elapsed, "http_status": status,
               "code": code if isinstance(code, str) else None, "trace_id": trace if isinstance(trace, str) else None}
        row.update(_inline(bucket, seq, "response", "bytes", (value, compact, size)))
        return row
    return build
