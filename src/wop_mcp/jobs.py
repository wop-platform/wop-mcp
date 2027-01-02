"""任务状态机、提交协议、发送租约、ticker 与启动对账（§6.1/§6.2/§6.4/§6.5）。
域推进规则由调用方注入（adapter.probe 对账；send_write(on_response=...) 判业务码），不含域查询路径。
records._repair 管物理坏尾；repair_tail 管未配对 request_prepared（按 pair_seq 去重、互不吞并）；审批状态只投影 job.json/HEAD。
"""
import json, os, random, re, secrets, stat, threading, time
from datetime import datetime, timezone
from typing import Callable
from . import config, http_utils, records
STATES = ("pending_approval", "ready", "unknown", "running", "waiting_human", "waiting_review", "succeeded", "partial_failed", "failed", "rejected", "cancelled", "expired")
TERMINAL = frozenset({"succeeded", "partial_failed", "failed", "cancelled"})
TRANSITIONS = {
    "pending_approval": {"ready", "rejected", "expired", "unknown"}, "ready": {"unknown", "expired", "pending_approval"},
    "unknown": {"ready", "pending_approval", "running", "waiting_human", "waiting_review", "succeeded", "partial_failed", "failed", "expired"},
    "running": {"succeeded", "partial_failed", "failed", "waiting_human", "waiting_review", "expired"},
    "waiting_human": {"running", "succeeded", "cancelled", "expired"}, "waiting_review": {"running", "succeeded", "failed", "expired"},
    "rejected": {"pending_approval"}, "expired": {"pending_approval"},
}
SENDABLE = frozenset({"ready", "unknown", "pending_approval"})
POLLABLE = ("unknown", "running", "waiting_human", "waiting_review")
WAITING = ("waiting_human", "waiting_review")
TTL_SECONDS = {"unknown": 21600.0, "running": 21600.0, "waiting_human": 604800.0, "waiting_review": 1209600.0}
POLL_BASE, POLL_MAX, WAIT_INTERVAL, TICK_INTERVAL = 5.0, 300.0, 1800.0, 2.0
MAX_POLLS_PER_TICK, TAIL_WINDOW, MAX_JOB_BYTES = 3, 256 * 1024, 64 * 1024
APPROVAL_STATE = {"pending": "pending_approval", "approved": "ready", "rejected": "rejected", "expired": "expired"}
now: Callable[[], float] = time.time  # 可注入假时钟
uniform: Callable[[float, float], float] = random.uniform  # 可注入抖动源
class IllegalTransition(ValueError):
    pass
def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
def lease_until(at: float, interval: float) -> float:
    return at + max(60.0, interval * 2)
def poll_delay(polls: int) -> float:
    return min(POLL_MAX, POLL_BASE * (2 ** max(0, polls)))
def _backoff(at: float, polls: int = 0) -> float:
    return at + uniform(poll_delay(polls) / 2, poll_delay(polls))
def transition(job: dict, target: str, *, at: float | None = None, reason: str | None = None, final: dict | None = None) -> dict:
    """同态重入幂等；未知状态或非法迁移抛 IllegalTransition。"""
    at, cur = (now() if at is None else at), job.get("state")
    if target == cur:
        return {**job, "updated_at": iso(at)}
    if target not in STATES or target not in TRANSITIONS.get(cur, ()):
        raise IllegalTransition(f"{cur} → {target} 非法")
    out = {**job, "state": target, "since": iso(at), "updated_at": iso(at), "reason": reason, "lease": None, "next_check_at": None, "polls": 0}
    if target in TERMINAL:
        out["final"] = final or {"reason": reason}
    elif target in TTL_SECONDS:
        out |= {"ttl_at": at + TTL_SECONDS[target], "next_check_at": at + WAIT_INTERVAL if target in WAITING else _backoff(at)}
    elif target in ("ready", "pending_approval"):
        out["ttl_at"] = None
    return out
def _make_job(job_id: str, kind: str, state: str, at: float, approval_id=None, request=None) -> dict:
    return {"job_id": job_id, "kind": kind, "state": state, "approval_id": approval_id, "request": request or {}, "since": iso(at), "created_at": iso(at), "updated_at": iso(at), "business_keys": {}, "attempts": 0, "polls": 0, "next_check_at": None, "ttl_at": None, "lease": None, "last_poll": None, "final": None}
def _path(bucket, job_id: str):
    path = bucket / "jobs"
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise PermissionError("jobs 目录不是普通目录")
    path.mkdir(mode=0o700, exist_ok=True)
    return path / (re.sub(r"[^A-Za-z0-9._-]", lambda m: f"%{ord(m.group()):02x}", job_id) + ".json")  # ':' 转义
def _load_path(path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if stat.S_ISREG(os.lstat(path).st_mode) and path.stat().st_size <= MAX_JOB_BYTES else None
    except (OSError, ValueError):
        data = None
    return data if isinstance(data, dict) and isinstance(data.get("job_id"), str) else None
def load(bucket, job_id: str) -> dict | None:
    data = _load_path(_path(bucket, job_id))
    return data if data and data["job_id"] == job_id else None
def save(bucket, job: dict) -> None:
    records._replace(_path(bucket, job["job_id"]), json.dumps(job, ensure_ascii=False, separators=(",", ":")).encode())
def _all_jobs(bucket) -> list[dict]:
    path = bucket / "jobs"
    if path.is_symlink() or not path.is_dir():
        return []
    return [job for item in sorted(path.glob("*.json")) if (job := _load_path(item)) is not None]
def _sync_head(head: dict, job: dict) -> dict:
    jid, entry = job["job_id"], {"job_id": job["job_id"], "state": job["state"], "updated_at": job["updated_at"]}
    done = [x for x in head.get("recent_done") or [] if isinstance(x, dict) and x.get("job_id") != jid]
    active = [x for x in head.get("active_jobs") or [] if isinstance(x, dict) and x.get("job_id") != jid]
    return {**head, "active_jobs": active, "recent_done": (done + [entry])[-20:]} if job["state"] in TERMINAL else {**head, "active_jobs": ([entry] + active)[:50], "recent_done": done}
def _emit_locked(bucket, salt, base: dict, *, maker=None, hook=None) -> int:
    return records._journal_locked(bucket, salt, lambda seq, b, s: {**base, **(maker(seq, b, s) if maker else {})}, head_hook=hook)
def on_approval(head: dict, bucket, rec: dict) -> dict:
    """审批状态投影到 job.json/HEAD（不写 journal）；失败不抛，审批提交已 fsync。"""
    target = APPROVAL_STATE.get(rec.get("status"))
    if target is None:
        return head
    try:
        job = load(bucket, rec["job_id"])
        if job is None and target != "pending_approval":
            return head
        if job is None:
            job = _make_job(rec["job_id"], rec["tool"], target, now(), rec["approval_id"],
                            {"api_path": rec["api_path"], "request_mac": rec["request_mac"]})
        elif job.get("approval_id") != rec["approval_id"] and target != "pending_approval":
            return head
        else:
            job = {**transition(job, target, at=now(), reason=f"approval.{rec['status']}"), "approval_id": rec["approval_id"]}
        save(bucket, job)
        return _sync_head(head, job)
    except Exception:
        return head
def prepare_send_locked(bucket, salt, p: dict, mac: str, *, approval_id: str | None, hook=None, lease_seconds: float | None = None) -> dict:
    """桶锁内：校验可发送与租约 → job.json 置 unknown + 租约 → request_prepared（fsync）。"""
    at, job = now(), load(bucket, p["job_id"])
    if job is None:
        job = _make_job(p["job_id"], p["tool"], "ready" if approval_id is None else "pending_approval", at, approval_id)
    elif (job.get("lease") or {}).get("until", 0) > at:
        return {"refused": ("in_flight", job)}
    elif job.get("state") not in SENDABLE:
        return {"refused": ("terminal", job)}
    job = transition(job, "unknown", at=at, reason="request_prepared")
    req = {k: p[k] for k in ("api_path", "method", "idempotency_key")} | {"request_mac": mac}
    interval, token = config.http_timeout_seconds() if lease_seconds is None else lease_seconds, secrets.token_urlsafe(16)
    job = {**job, "attempts": job["attempts"] + 1, "request": req, "next_check_at": None, "updated_at": iso(at), "lease": {"owner": token, "until": lease_until(at, interval)}, "approval_id": approval_id if approval_id is not None else job.get("approval_id")}
    def journal_hook(head):
        head = _sync_head(head, job)
        save(bucket, job)
        return hook(head) if hook is not None else head
    base = {"type": "request_prepared", "tool": p["tool"], "job_id": p["job_id"], "approval_id": approval_id, **req}
    seq = _emit_locked(bucket, salt, base, hook=journal_hook,
                       maker=lambda s, b, _: records._inline(b, s, "request", "request_bytes", records._prepared(p["body"], salt)))
    return {"job_id": p["job_id"], "token": token, "seq_prep": seq, "method": p["method"], "gateway": p["gateway"], "api_path": p["api_path"], "body": p["body"], "headers": {"Authorization": f"Bearer {p['token']}", "Idempotency-Key": p["idempotency_key"]}}
def settle_send_locked(bucket, salt, prep: dict, status, text, failed, elapsed: int, *, tool=None, approval_id=None,
                       request_mac=None, on_response=None) -> dict:
    """桶锁内：校验发送租约仍归本次发送 → 写 response_received/request_failed → 推进状态；失约只记 lease_rejected。"""
    job_id, seq_prep, at = prep["job_id"], prep["seq_prep"], now()
    job = load(bucket, job_id)
    if job is None or (job.get("lease") or {}).get("owner") != prep["token"] or (job.get("lease") or {}).get("until", 0) <= at:  # 租约过期即失约，不论是否已被接管
        _emit_locked(bucket, salt, {"type": "lease_rejected", "tool": tool, "job_id": job_id, "pair_seq": seq_prep, "approval_id": approval_id, "request_mac": request_mac})
        return {"lease_lost": True, "job": job, "value": None}
    common = {"tool": tool, "job_id": job_id, "pair_seq": seq_prep, "elapsed_ms": elapsed, "approval_id": approval_id, "request_mac": request_mac}
    value, maker, target, reason, final = None, None, None, None, None
    if status is None:
        row = {"type": "request_failed", **common, "http_status": None, "error_class": type(failed).__name__, "error": records._scrub(f"{type(failed).__name__}: {failed}", salt)[:records.ERROR_CHARS]}
        outcome = "unknown"
    else:
        value, compact, size = records._prepared(text, salt)
        code, trace = (value.get("code"), value.get("traceId")) if isinstance(value, dict) else (None, None)
        row = {"type": "response_received", **common, "http_status": status, "code": code, "trace_id": trace}
        maker = lambda s, b, _: records._inline(b, s, "response", "response_bytes", (value, compact, size))
        outcome, reason = classify_write(status, value)
    if outcome == "ok":
        target, reason = (on_response(status, value) if on_response else None) or ("succeeded", None)
        final = {"http_status": status, "reason": reason}
    elif outcome == "gateway_rejected":
        target, final = "failed", {"http_status": status, "reason": reason}
    if target is not None:
        new = transition(job, target, at=at, reason=reason, final=final)
    else:
        new = {**job, "lease": None, "polls": 0, "ttl_at": job.get("ttl_at") or at + TTL_SECONDS["unknown"], "next_check_at": _backoff(at), "updated_at": iso(at)}
    def hook(head):
        save(bucket, new)
        return _sync_head(head, new)
    _emit_locked(bucket, salt, row, maker=maker, hook=hook)
    if outcome == "idempotency_conflict" and new["attempts"] >= 2:
        _emit_locked(bucket, salt, {"type": "idempotency.conflict", "tool": tool, "job_id": job_id, "pair_seq": seq_prep, "approval_id": approval_id, "code": reason})
    return {"lease_lost": False, "job": new, "value": value}
def submit(bucket, begin, settle) -> dict:
    """持锁准备 → 放锁 HTTP → 持锁落账并校验租约；审批写与域写共用此内核。"""
    with records._locked(bucket / "LOCK"): prep = begin()
    if "result" in prep:
        return prep["result"]
    started, status, text, failed = time.monotonic(), None, None, None
    try:
        text, status = http_utils.call_api_response(prep["method"], prep["gateway"] + prep["api_path"], body=prep["body"], headers=prep["headers"])
    except Exception as exc:  # ApiCallError 带 HTTP 状态/正文；其余异常按无响应失败
        status, text, failed = getattr(exc, "status", None), getattr(exc, "body", None), exc
    with records._locked(bucket / "LOCK"): return settle(prep, status, text, failed, int((time.monotonic() - started) * 1000))
def _gw_code(value) -> str | None:
    code = value.get("code") if isinstance(value, dict) else None
    return code if isinstance(code, str) and code.startswith("OP_GW_") else None
def classify_write(status, value) -> tuple[str, str | None]:
    """§6.5 写分类：ok / unknown（对账）/ gateway_rejected / idempotency_conflict。"""
    if status is None:
        return "unknown", "network"
    code, ok = _gw_code(value), isinstance(status, int) and 200 <= status < 300
    if code == "OP_GW_1037":
        return "idempotency_conflict", code
    if ok:
        return ("gateway_rejected", code) if code else ("ok", None)
    if code and isinstance(status, int) and 300 <= status < 500 and status != 429:
        return "gateway_rejected", code
    return "unknown", f"http_{status}"
def classify_read(status, value) -> str:
    """§6.5 读分类：ok / retry（网络/5xx/429 等退避）/ terminal（OP_GW_* 网关错）。"""
    if status is None or status == 429 or status >= 500:
        return "retry"
    return "terminal" if _gw_code(value) else ("ok" if 200 <= status < 300 else "retry")
def _approval_expired(bucket, job: dict, at: float) -> bool:
    aid = job.get("approval_id")
    if not aid:
        return False
    try:
        rec = json.loads((bucket / "approvals" / f"{aid}.json").read_text(encoding="utf-8"))
        return rec.get("status") != "approved" or datetime.fromisoformat(rec["expires_at"].replace("Z", "+00:00")).timestamp() <= at
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return True
def _verdict_target(bucket, job: dict, verdict: dict, at: float) -> tuple[str | None, str, dict | None]:
    """域适配器裁决 → 任务目标状态；None 表示继续等待。"""
    kind, state = verdict.get("verdict"), job["state"]
    if kind in ("done", "failed"):
        reason = verdict.get("reason") or f"reconcile.{kind}"
        return ("succeeded" if kind == "done" else "failed"), reason, {"reason": reason}
    if kind == "found":
        target = verdict.get("state") or ("running" if state == "unknown" else state)
        return (None if target == state else target), (verdict.get("reason") or "reconcile.found"), None
    if kind == "missing" and state == "unknown":
        target = "pending_approval" if _approval_expired(bucket, job, at) else "failed" if job.get("attempts", 0) >= 2 else "ready"
        return target, {"pending_approval": "reconcile.missing.reapproval", "failed": "retry_exhausted", "ready": "reconcile.missing"}[target], {"reason": "retry_exhausted"} if target == "failed" else None
    return None, "unclear", None
def _apply_locked(bucket, salt, job: dict, target: str, at: float, reason: str, final: dict | None = None) -> dict:
    try:
        new = transition(job, target, at=at, reason=reason, final=final)
    except IllegalTransition:  # 适配器给出非法目标态：清租约退避重试
        save(bucket, {**job, "lease": None, "polls": job.get("polls", 0) + 1, "updated_at": iso(at), "next_check_at": _backoff(at)})
        return {"job_id": job["job_id"], "from": job["state"], "to": job["state"], "reason": "illegal"}
    attention = target == "expired" and job["state"] == "unknown"
    def hook(head):
        save(bucket, new)
        head = _sync_head(head, new)
        if attention:
            old = [x for x in (head.get("attention") or []) if isinstance(x, dict)]
            head = {**head, "attention": (old + [{"job_id": job["job_id"], "reason": "job.unknown", "at": iso(at)}])[-20:]}
        return head
    _emit_locked(bucket, salt, {"type": "job_transition", "tool": job.get("kind"), "job_id": job["job_id"], "from": job["state"], "to": target, "reason": reason}, hook=hook)
    return {"job_id": job["job_id"], "from": job["state"], "to": target, "reason": reason}
def _poll(bucket, salt, job_id: str, adapter, at: float) -> dict:
    token = secrets.token_urlsafe(16)
    with records._locked(bucket / "LOCK"):
        job = load(bucket, job_id)
        if job is None or job.get("state") not in POLLABLE:
            return {"job_id": job_id, "to": (job or {}).get("state"), "reason": "skip"}
        if job.get("ttl_at") is not None and job["ttl_at"] <= at:
            return _apply_locked(bucket, salt, job, "expired", at, "ttl_expired")
        if (job.get("lease") or {}).get("until", 0) > at:
            return {"job_id": job_id, "to": job["state"], "reason": "leased"}
        interval = WAIT_INTERVAL if job["state"] in WAITING else poll_delay(int(job.get("polls", 0)))
        leased = {**job, "lease": {"owner": token, "until": lease_until(at, interval)}, "last_poll": iso(at)}
        save(bucket, leased)
    try:
        verdict = adapter.probe(leased) if adapter is not None else None
    except Exception as exc:
        verdict = {"verdict": "unclear", "reason": type(exc).__name__}
    verdict = verdict if isinstance(verdict, dict) else {}
    with records._locked(bucket / "LOCK"):
        cur = load(bucket, job_id)
        if cur is None or (cur.get("lease") or {}).get("owner") != token:
            return {"job_id": job_id, "to": (cur or {}).get("state"), "reason": "lease_lost"}
        target, reason, final = _verdict_target(bucket, cur, verdict, at)
        if target is not None:
            return _apply_locked(bucket, salt, cur, target, at, reason, final)
        polls, retry = cur.get("polls", 0) + 1, verdict.get("retry_after")
        nxt = at + WAIT_INTERVAL if cur["state"] in WAITING else at + float(retry) if isinstance(retry, (int, float)) and retry > 0 else _backoff(at, polls)
        save(bucket, {**cur, "polls": polls, "next_check_at": nxt, "lease": None, "updated_at": iso(at)})
        return {"job_id": job_id, "to": cur["state"], "reason": "wait", "next_check_at": nxt}
def _acct(bucket):
    """bucket 缺省时用已有账户桶（无记录不建目录：读 HEAD 等只读路径不能有副作用）。"""
    if bucket is not None:
        return bucket, records._account()[1]
    try:
        salt = records._salt(root := config.record_dir(), create=False)
        return records._account() if (root / records._bucket_name(salt)).is_dir() else (None, None)
    except OSError:
        return None, None
def tick(bucket=None, adapter=None, *, at: float | None = None, limit: int = MAX_POLLS_PER_TICK) -> list[dict]:
    """扫一遍到期任务（同时最多 limit 个）：先看 TTL 再问适配器；普通工具调用不做内联对账。"""
    bucket, salt = _acct(bucket)
    if bucket is None:
        return []
    at = now() if at is None else at
    due = [j for j in _all_jobs(bucket) if j.get("state") in POLLABLE and (
        (j.get("ttl_at") is not None and j["ttl_at"] <= at) or (j.get("next_check_at") or 0) <= at)]  # next_check_at 为空（如崩溃后未修复的 unknown）视为到期，否则要等到 TTL
    due.sort(key=lambda j: (j.get("next_check_at") or 0, j["job_id"]))
    out, polled = [], 0
    for job in due:
        res = _poll(bucket, salt, job["job_id"], adapter, at)
        out.append(res)
        polled += res.get("reason") not in ("leased", "skip")
        if polled >= limit:
            break
    return out
def repair_tail(bucket=None) -> list[dict]:
    """业务层尾部修复：最新分片末 256 KiB 内未配对 request_prepared → 任务置 unknown + journal_repaired。"""
    bucket, salt = _acct(bucket); out = []
    if bucket is None:
        return out
    with records._locked(bucket / "LOCK"):
        cursor = records._read_head(bucket).get("raw_cursor")
        records._repair(bucket, salt, cursor if isinstance(cursor, int) else 0)
        shards = records._shards(bucket / "journal")
        if not shards:
            return out
        shard = shards[-1]
        with open(shard, "rb") as handle:
            handle.seek(max(0, shard.stat().st_size - TAIL_WINDOW)); data = handle.read()
        rows = []
        for line in data.split(b"\n"):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and isinstance(row.get("seq"), int) and isinstance(row.get("type"), str):
                rows.append(row)
        prepared = {r["seq"]: r for r in rows if r["type"] == "request_prepared" and isinstance(r.get("job_id"), str)}
        done = {r.get("pair_seq") for r in rows if r["type"] in ("response_received", "request_failed", "journal_repaired")}
        for seq, row in sorted(prepared.items()):
            job = None if seq in done else load(bucket, row["job_id"])
            if job is None or job["state"] not in SENDABLE:
                continue
            at = now()
            new = {**transition(job, "unknown", at=at, reason="journal_repaired"), "next_check_at": _backoff(at), "ttl_at": job.get("ttl_at") or at + TTL_SECONDS["unknown"]}
            def hook(head, new=new):
                save(bucket, new)
                return _sync_head(head, new)
            _emit_locked(bucket, salt, {"type": "journal_repaired", "tool": job.get("kind"), "job_id": job["job_id"], "pair_seq": seq, "shard": shard.name, "state": job["state"]}, hook=hook)
            out.append({"job_id": job["job_id"], "pair_seq": seq, "from": job["state"], "to": "unknown"})
    return out
def recover(adapter=None) -> dict:
    """进程启动恢复：尾部业务修复 + 一次到期任务对账。"""
    return {"repaired": repair_tail(), "polled": tick(adapter=adapter)}
class Ticker:
    """后台对账/轮询线程（daemon）：每 interval 秒 tick 一次；stop() 置事件并 join，退出不留线程。"""
    def __init__(self, interval: float | None = None, adapter=None) -> None:
        self.interval, self.adapter = TICK_INTERVAL if interval is None else float(interval), adapter
        self._stop, self._thread = threading.Event(), None
    def start(self) -> "Ticker":
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="wop-job-ticker", daemon=True)
            self._thread.start()
        return self
    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                tick(adapter=self.adapter)
            except Exception:
                continue  # 后台线程不因单次对账异常退出
    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None
