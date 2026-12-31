"""审批子系统：敏感分级、审批单与 request_mac、elicitation、决定文件降级与统一写发送。"""
from __future__ import annotations

import calendar
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import time
from datetime import datetime, timedelta, timezone
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel

from . import config, http_utils, records

TTL_SECONDS = {"W0": 0, "W1": 600, "W2": 600, "W3": 300}
LEVELS = (
    ("payment/calc", "W0"), ("payment/query", "W0"), ("sign/query", "W0"), ("receipt/query", "W0"),
    ("sub-mch/query", "W0"), ("app/apis", "W0"), ("app/capabilities", "W0"), ("transaction/query", "W0"),
    ("sign/create", "W1"), ("sub-mch/apply", "W1"),
    ("logistics/lgi-trans-order/wop/order/create", "W2"), ("order/cancel", "W2"), ("sub-mch/withdraw", "W2"),
    ("payment/apply", "W3"),
)
MAC_KEY_LABEL = b"wop-mcp:request_mac"
TOKEN_RE = re.compile(r"sk-wop-[0-9A-Za-z]{43}")
KEY_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")
JOB_RE = re.compile(r"[A-Za-z0-9._:-]{1,64}")
AID_RE = re.compile(r"apr_[0-9a-f]{8}")
ALLOWED_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}
MAX_BODY_BYTES = 1024 * 1024
MAX_DECISION_BYTES = 64
EVENT = {"approved": "approval_approved", "rejected": "approval_rejected",
         "expired": "approval_expired", "consumed": "approval_consumed"}


class Decision(BaseModel):
    decision: Literal["APPROVE", "REJECT"]


def level_for(api_path: str) -> str:
    """集中分级表；未归类接口按就高原则取 W2。"""
    path = (api_path or "").rstrip("/").lower()
    for suffix, level in LEVELS:
        if path == "/" + suffix or path.endswith("/" + suffix):
            return level
    return "W2"


def _load_body(text: str) -> dict:
    def pairs(items):
        out = {}
        for key, value in items:
            if key in out:
                raise ValueError("body 含重复键")
            out[key] = value
        return out
    value = json.loads(text, object_pairs_hook=pairs)
    if not isinstance(value, dict):
        raise ValueError("body 必须是 JSON 对象")
    return value


def request_mac(api_path: str, method: str, idempotency_key: str, body: str, salt: bytes) -> str:
    """绑定确切请求的 HMAC-SHA256：UTF-8、键排序、紧凑分隔符，JSON 键序/空白不影响。"""
    parsed = _load_body(body)
    canonical = json.dumps(
        {"api_path": api_path, "method": str(method).upper(),
         "idempotency_key": idempotency_key, "body": parsed},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")
    key = hmac.new(salt, MAC_KEY_LABEL, hashlib.sha256).digest()
    return hmac.new(key, canonical, hashlib.sha256).hexdigest()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_iso(text: str) -> datetime:
    return datetime.fromisoformat(str(text).replace("Z", "+00:00")).astimezone(timezone.utc)


def _validate(tool, job_id, api_path, method, body, idempotency_key) -> dict:
    token = config.access_token()
    if not token or not TOKEN_RE.fullmatch(token):
        raise ValueError("WOP_TOKEN 缺失或格式不合规")
    gateway = config.gateway_url()
    parts = urlsplit(gateway)
    if parts.scheme != "https" or not parts.netloc or any(ch.isspace() for ch in gateway) or parts.query or parts.fragment:
        raise ValueError("WOP_GATEWAY_URL 必须是 https:// 地址")
    if not isinstance(tool, str) or not tool or len(tool) > 64 or any(ch.isspace() for ch in tool):
        raise ValueError("tool 不合法")
    if not isinstance(job_id, str) or not JOB_RE.fullmatch(job_id):
        raise ValueError("job_id 不合法")
    if not isinstance(api_path, str) or not re.fullmatch(r"/[A-Za-z0-9._~!$&'()*+,;=:@%/-]{1,127}", api_path) \
            or api_path.endswith("/") or "//" in api_path:
        raise ValueError("api_path 不合法")
    method = method.upper() if isinstance(method, str) else ""
    if method not in ALLOWED_METHODS:
        raise ValueError("method 不合法")
    if not isinstance(idempotency_key, str) or not KEY_RE.fullmatch(idempotency_key):
        raise ValueError("idempotency_key 不合法")
    if not isinstance(body, str) or not body or len(body.encode("utf-8")) > MAX_BODY_BYTES:
        raise ValueError("body 不合法或超长")
    try:
        parsed = _load_body(body)
    except ValueError as exc:
        raise ValueError(f"body 不合法：{exc}") from exc
    return {"tool": tool, "job_id": job_id, "api_path": api_path, "method": method, "body": body,
            "parsed_body": parsed, "idempotency_key": idempotency_key, "token": token, "gateway": gateway}


def _capable(ctx) -> bool:
    if ctx is None:
        return False
    caps = getattr(ctx, "client_capabilities", None)
    elic = getattr(caps, "elicitation", None) if caps is not None else None
    return bool(getattr(elic, "form", False))


def _approvals_dir(bucket) -> os.PathLike:
    path = bucket / "approvals"
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise PermissionError("approvals 目录不是普通目录")
    path.mkdir(mode=0o700, exist_ok=True)
    return path


def _save_record(bucket, rec: dict) -> None:
    path = _approvals_dir(bucket) / f"{rec['approval_id']}.json"
    records._replace(path, json.dumps(rec, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _load_record(path) -> dict | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size > 64 * 1024:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("approval_id") != path.stem or not AID_RE.fullmatch(path.stem):
        return None
    return data


def _all_records(bucket) -> list[dict]:
    path = bucket / "approvals"
    if path.is_symlink() or not path.is_dir():
        return []
    recs = []
    for item in sorted(path.glob("apr_*.json")):
        rec = _load_record(item)
        if rec is not None:
            recs.append(rec)
    return recs


def _reload(bucket, approval_id: str) -> dict | None:
    return _load_record(bucket / "approvals" / f"{approval_id}.json")


def _sync_pending(head: dict, rec: dict) -> dict:
    items = [x for x in (head.get("pending_approvals") or [])
             if isinstance(x, dict) and x.get("approval_id") != rec["approval_id"]]
    if rec["status"] == "pending":
        items.append({"approval_id": rec["approval_id"], "job_id": rec["job_id"], "level": rec["level"],
                      "opened_at": rec["opened_at"], "expires_at": rec["expires_at"]})
    out = dict(head)
    out["pending_approvals"] = items
    return out


def _emit_locked(bucket, salt, base: dict, *, maker=None, hook=None) -> int:
    def build(seq, b, s):
        row = dict(base)
        if maker is not None:
            row.update(maker(seq, b, s))
        return row
    return records._journal_locked(bucket, salt, build, head_hook=hook)


def _approval_row(rec: dict, kind: str) -> dict:
    return {"type": kind, "tool": rec["tool"], "job_id": rec["job_id"],
            "approval_id": rec["approval_id"], "channel": rec["channel"],
            "level": rec["level"], "request_mac": rec["request_mac"]}


def _transition_locked(bucket, salt, rec: dict, status: str) -> dict:
    now = _utcnow()
    new = dict(rec)
    new["status"] = status
    if status in ("approved", "rejected"):
        new["decided_at"] = _iso(now)
    elif status == "consumed" and not new.get("decided_at"):
        new["decided_at"] = _iso(now)

    def hook(head):
        _save_record(bucket, new)
        return _sync_pending(head, new)

    _emit_locked(bucket, salt, _approval_row(new, EVENT[status]), hook=hook)
    return new


def _summary(level, tool, api_path, mac, parsed_body, prepared, salt) -> str:
    snippet = prepared[1].decode("utf-8", "replace")[:60]
    minutes = TTL_SECONDS[level] // 60
    head = f"动作 {tool}({level}) → {api_path}"
    if level == "W3":
        recap = []
        for key in ("batchNo", "totalCount", "totalAmt", "payAmt"):
            if key in parsed_body:
                recap.append(f"{key}={records._scrub(str(parsed_body[key]), salt).replace(chr(10), ' ')[:30]}")
        return (f"{head}；参数 {' '.join(recap)}；指纹 {mac[:12]}；确认后立即发起支付，{minutes} 分钟内有效；"
                f"明细样例 {snippet}")[:300]
    return f"{head}；参数 {snippet}；指纹 {mac[:12]}；确认后立即发送写请求，{minutes} 分钟内有效。"[:300]


def _open_locked(bucket, salt, p: dict, mac: str, level: str, channel: str) -> dict:
    directory = _approvals_dir(bucket)
    for _ in range(10):
        approval_id = "apr_" + secrets.token_hex(4)
        if not (directory / f"{approval_id}.json").exists() and not (directory / f"{approval_id}.decision").exists():
            break
    else:
        raise RuntimeError("无法分配审批单号")
    opened = _utcnow()
    rec = {
        "approval_id": approval_id, "job_id": p["job_id"], "tool": p["tool"],
        "api_path": p["api_path"], "level": level, "request_mac": mac,
        "summary": _summary(level, p["tool"], p["api_path"], mac, p["parsed_body"],
                            records._prepared(p["body"], salt), salt),
        "channel": channel, "status": "pending",
        "opened_at": _iso(opened), "expires_at": _iso(opened + timedelta(seconds=TTL_SECONDS[level])),
        "decided_at": None, "send_count": 0,
    }

    def hook(head):
        _save_record(bucket, rec)
        return _sync_pending(head, rec)

    _emit_locked(bucket, salt, _approval_row(rec, "approval_opened"), hook=hook)
    return rec


def _find_locked(bucket, salt, mac: str):
    now = _utcnow()
    matching = []
    for rec in _all_records(bucket):
        if rec.get("request_mac") != mac:
            continue
        if rec.get("status") in ("pending", "approved") and now >= _parse_iso(rec["expires_at"]):
            rec = _transition_locked(bucket, salt, rec, "expired")
        matching.append(rec)
    if not matching:
        return None, None
    matching.sort(key=lambda r: str(r.get("opened_at", "")))
    active = [r for r in matching if r.get("status") in ("pending", "approved")]
    if active:
        return "active", active[-1]
    terminal = [r for r in matching if r.get("status") in ("rejected", "consumed")]
    if terminal:
        return "terminal", terminal[-1]
    return None, None


def _read_decision(bucket, rec: dict) -> str | None:
    path = bucket / "approvals" / f"{rec['approval_id']}.decision"
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_DECISION_BYTES:
        return None
    opened = _parse_iso(rec["opened_at"])
    opened_us = calendar.timegm(opened.utctimetuple()) * 1_000_000 + opened.microsecond
    if st.st_mtime_ns // 1000 <= opened_us:
        return None
    try:
        data = path.read_bytes()
        text = data.decode("utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return text if text in ("APPROVE", "REJECT") else None


def _how_to_decide(rec: dict) -> str:
    if rec["level"] == "W3":
        return "重新通过 elicitation 确认（W3 不支持决定文件降级）"
    text = f"本人写入 approvals/{rec['approval_id']}.decision（内容严格为 APPROVE 或 REJECT，mtime 晚于 opened_at），再以相同参数带 proceed=true 调用"
    if rec["channel"] == "elicitation_form":
        return "重新通过 elicitation 确认，或" + text
    return text


def _result(status: str, job_id: str, level: str, approval_id: str | None = None, **extra) -> dict:
    data = {"level": level, **extra}
    if approval_id is not None:
        data["approval_id"] = approval_id
    return {"status": status, "job_id": job_id, "data": data}


def _awaiting_result(job_id: str, rec: dict) -> dict:
    return _result("awaiting_approval", job_id, rec["level"], rec["approval_id"], summary=rec["summary"],
                   channel=rec["channel"], expires_at=rec["expires_at"], how_to_decide=_how_to_decide(rec))


def _approved_result(job_id: str, rec: dict) -> dict:
    return _result("approved", job_id, rec["level"], rec["approval_id"], expires_at=rec["expires_at"],
                   how_to_decide="以相同参数带 proceed=true 调用即发送")


def _status_result(job_id: str, rec: dict) -> dict:
    return _result(rec["status"], job_id, rec["level"], rec["approval_id"])


def _blocked(job_id: str) -> dict:
    return _result("blocked", job_id, "W3", message="W3 资金写接口必须走 form elicitation 审批，当前客户端不支持；"
                   "请改用支持 elicitation 的客户端或平台控制台提交，不开审批单、不发送。")


def _sent_result(job_id: str, rec: dict | None, status: int, value, level: str) -> dict:
    return _result("sent", job_id, level, rec["approval_id"] if rec else None, http_status=status, response=value)


def _failed_result(job_id: str, rec: dict | None, status: int | None, value, level: str) -> dict:
    extra = {"http_status": status}
    if value is not None:
        extra["response"] = value
    return _result("failed", job_id, level, rec["approval_id"] if rec else None, **extra)


def _deliver_locked(bucket, salt, rec: dict | None, p: dict, mac: str, level: str) -> dict:
    job_id, tool = p["job_id"], p["tool"]
    if rec is not None:
        now = _utcnow()
        if rec.get("status") != "approved" or rec.get("request_mac") != mac:
            return _status_result(job_id, rec)
        if now >= _parse_iso(rec["expires_at"]):
            rec = _transition_locked(bucket, salt, rec, "expired")
            return _status_result(job_id, rec)
        rec = {**rec, "send_count": int(rec.get("send_count", 0)) + 1}
    prepared = records._prepared(p["body"], salt)
    base = {"type": "request_prepared", "tool": tool, "job_id": job_id,
            "api_path": p["api_path"], "method": p["method"], "idempotency_key": p["idempotency_key"],
            "request_mac": mac, "approval_id": rec["approval_id"] if rec else None}
    prep_hook = (lambda head: (_save_record(bucket, rec), head)[1]) if rec is not None else None
    start = time.monotonic()
    seq_prep = _emit_locked(bucket, salt, base,
                            maker=lambda seq, b, s: records._inline(b, seq, "request", "request_bytes", prepared),
                            hook=prep_hook)
    headers = {"Authorization": f"Bearer {p['token']}", "Idempotency-Key": p["idempotency_key"]}
    status, response_text, failed = None, None, None
    try:
        response_text, status = http_utils.call_api_response("POST", p["gateway"] + p["api_path"],
                                                              body=p["body"], headers=headers)
    except http_utils.ApiCallError as exc:
        failed, status = exc, getattr(exc, "status", None)
        if status is not None:
            response_text = getattr(exc, "body", None)
    except Exception as exc:
        failed = exc
    elapsed = int((time.monotonic() - start) * 1000)
    if status is None:
        error = records._scrub(f"{type(failed).__name__}: {failed}", salt)[:records.ERROR_CHARS]
        _emit_locked(bucket, salt, {
            "type": "request_failed", "tool": tool, "job_id": job_id, "pair_seq": seq_prep,
            "http_status": None, "elapsed_ms": elapsed, "error_class": type(failed).__name__,
            "error": error, "request_mac": mac, "approval_id": rec["approval_id"] if rec else None})
        return _failed_result(job_id, rec, None, None, level)
    value, compact, size = records._prepared(response_text, salt)
    code = value.get("code") if isinstance(value, dict) else None
    trace = value.get("traceId") if isinstance(value, dict) else None
    row = {"type": "response_received", "tool": tool, "job_id": job_id, "pair_seq": seq_prep,
           "elapsed_ms": elapsed, "http_status": status, "code": code, "trace_id": trace,
           "request_mac": mac, "approval_id": rec["approval_id"] if rec else None}
    _emit_locked(bucket, salt, row,
                 maker=lambda seq, b, s: records._inline(b, seq, "response", "response_bytes",
                                                         (value, compact, size)))
    if isinstance(status, int) and 200 <= status < 300:
        if rec is not None:
            rec = _transition_locked(bucket, salt, rec, "consumed")
        return _sent_result(job_id, rec, status, value, level)
    return _failed_result(job_id, rec, status, value, level)


def _prepare_locked(bucket, salt, p: dict, mac: str, level: str, capable: bool, proceed: bool) -> dict:
    state, rec = _find_locked(bucket, salt, mac)
    if state == "terminal":
        return {"kind": "result", "result": _status_result(p["job_id"], rec)}
    if rec is None:
        rec = _open_locked(bucket, salt, p, mac, level, "elicitation_form" if capable else "decision_file")
    if rec["status"] == "approved":
        if not proceed:
            return {"kind": "result", "result": _approved_result(p["job_id"], rec)}
        return {"kind": "result", "result": _deliver_locked(bucket, salt, rec, p, mac, level)}
    decision = _read_decision(bucket, rec) if level != "W3" else None
    if decision == "APPROVE":
        rec = _transition_locked(bucket, salt, rec, "approved")
        if proceed:
            return {"kind": "result", "result": _deliver_locked(bucket, salt, rec, p, mac, level)}
        return {"kind": "result", "result": _approved_result(p["job_id"], rec)}
    if decision == "REJECT":
        rec = _transition_locked(bucket, salt, rec, "rejected")
        return {"kind": "result", "result": _status_result(p["job_id"], rec)}
    if capable:
        return {"kind": "elicit", "rec": rec}
    return {"kind": "result", "result": _awaiting_result(p["job_id"], rec)}


def _after_elicit_error(bucket, salt, rec: dict, p: dict, mac: str, level: str, proceed: bool) -> dict:
    with records._locked(bucket / "LOCK"):
        cur = _reload(bucket, rec["approval_id"]) or rec
        if cur["status"] == "pending":
            if level == "W3":
                _transition_locked(bucket, salt, cur, "rejected")
                return _blocked(p["job_id"])
            cur = {**cur, "channel": "decision_file"}
            _save_record(bucket, cur)
            return _awaiting_result(p["job_id"], cur)
        if cur["status"] == "approved":
            if proceed:
                return _deliver_locked(bucket, salt, cur, p, mac, level)
            return _approved_result(p["job_id"], cur)
        return _status_result(p["job_id"], cur)


async def send_write(ctx=None, *, tool: str, job_id: str, api_path: str, method: str = "POST",
                     body: str = "{}", idempotency_key: str, proceed: bool = False) -> dict:
    """统一写发送函数：分级 → 审批（elicitation / 决定文件降级）→ 校验 MAC 后发送。"""
    p = _validate(tool, job_id, api_path, method, body, idempotency_key)
    bucket, salt = records._account()
    level = level_for(p["api_path"])
    mac = request_mac(p["api_path"], p["method"], p["idempotency_key"], p["body"], salt)
    if level == "W0":
        with records._locked(bucket / "LOCK"):
            return _deliver_locked(bucket, salt, None, p, mac, level)
    capable = _capable(ctx)
    if level == "W3" and not capable:
        return _blocked(job_id)
    with records._locked(bucket / "LOCK"):
        step = _prepare_locked(bucket, salt, p, mac, level, capable, proceed)
    if step["kind"] == "result":
        return step["result"]
    rec = step["rec"]
    try:
        result = await ctx.elicit(rec["summary"], Decision)
    except Exception:
        return _after_elicit_error(bucket, salt, rec, p, mac, level, proceed)
    action = getattr(result, "action", None)
    decision = None
    if action == "accept":
        data = getattr(result, "data", None)
        decision = getattr(data, "decision", None)
    with records._locked(bucket / "LOCK"):
        cur = _reload(bucket, rec["approval_id"]) or rec
        if cur["status"] == "pending":
            if decision == "APPROVE":
                cur = _transition_locked(bucket, salt, cur, "approved")
                return _deliver_locked(bucket, salt, cur, p, mac, level)
            if decision == "REJECT" or action == "decline":
                cur = _transition_locked(bucket, salt, cur, "rejected")
                return _status_result(job_id, cur)
            return _awaiting_result(job_id, cur)
        if cur["status"] == "approved":
            if proceed or decision == "APPROVE":
                return _deliver_locked(bucket, salt, cur, p, mac, level)
            return _approved_result(job_id, cur)
        return _status_result(job_id, cur)
