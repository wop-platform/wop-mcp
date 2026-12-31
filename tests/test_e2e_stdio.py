"""E2E：stdio 拉起真实 MCP server 子进程，打到 127.0.0.1 自签 HTTPS mock 网关（不出网）。"""
from __future__ import annotations

import asyncio
import datetime
import hmac
import ipaddress
import json
import os
import ssl
import stat
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from wop_mcp import http_utils

TOKEN = "sk-wop-" + "c" * 43
SALT = bytes(range(32))
BODY = json.dumps({"batchNo": "B-E2E-1", "payee": {"accountName": "张三丰", "accountNo": "6222020200012345678"}, "userMobile": "13800005678"})
OK = '{"code":"OP_0000","traceId":"trace-e2e-1","data":{"uscc":"91440300MA5E2X8L","amount":100}}'
FAIL = '{"code":"OP_GW_1001","msg":"余额不足"}'
ACCOUNT = json.loads(BODY)["payee"]["accountNo"]
TOOL_NAMES = ["wop_overview", "wop_api_detail", "wop_link_detail", "wop_gen_key_pair", "wop_call_api"]


def fp(value: str) -> str:
    return hmac.new(SALT, value.encode(), "sha256").hexdigest()[:6]


@pytest.fixture
def gateway(tmp_path):
    """127.0.0.1 自签 HTTPS mock：/fail 返回 400，其余返回 OK；记下收到的 Authorization。"""
    cert_path = tmp_path / "identity.pem"
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "wop-mcp-e2e")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        + cert.public_bytes(serialization.Encoding.PEM)
    )
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            seen.append((self.path, self.headers.get("Authorization"), self.headers.get("Idempotency-Key")))
            status, payload = (400, FAIL) if self.path == "/fail" else (200, OK)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload.encode())))
            self.end_headers()
            self.wfile.write(payload.encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert_path))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"https://127.0.0.1:{server.server_address[1]}", cert_path, seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_stdio_server_records_calls_against_local_https_gateway(monkeypatch, tmp_path, gateway):
    base, cert_path, seen = gateway
    records_dir = tmp_path / "records"
    records_dir.mkdir(mode=0o700)
    (records_dir / ".salt").write_bytes(SALT)  # 固定盐，指纹与桶名才可预测
    os.chmod(records_dir / ".salt", 0o600)
    scope = f"{base}\n{TOKEN}".encode()
    bucket = records_dir / ("acct-" + hmac.new(SALT, scope, "sha256").hexdigest()[:12])
    errlog = open(tmp_path / "server.err", "w+")

    async def drive():
        env = {"WOP_GATEWAY_URL": base, "WOP_TOKEN": TOKEN, "WOP_RECORD_DIR": str(records_dir), "SSL_CERT_FILE": str(cert_path)}
        params = StdioServerParameters(command=sys.executable, args=["-m", "wop_mcp.main"], env=env)
        async with stdio_client(params, errlog=errlog) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                before = json.loads((await session.read_resource("wop://head")).contents[0].text)
                assert not bucket.exists()  # 读 HEAD 快照不产生任何副作用
                ok = await session.call_tool("wop_call_api", {"path": "/ok", "body": BODY})
                fail = await session.call_tool("wop_call_api", {"path": "/fail", "body": "{}"})
                after = json.loads((await session.read_resource("wop://head")).contents[0].text)
                return tools, before, ok, fail, after

    try:
        tools, before, ok, fail, after = asyncio.run(drive())
    finally:
        errlog.close()
    stderr = Path(errlog.name).read_text()

    # 同一网关直连一遍：工具返回必须与 http_utils.call_api 逐字节相同
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=str(cert_path))))
    monkeypatch.setattr(http_utils, "_OPENER", opener)
    direct_ok = http_utils.call_api("POST", base + "/ok", body=BODY, timeout=10)
    with pytest.raises(http_utils.ApiCallError) as raised:
        http_utils.call_api("POST", base + "/fail", body="{}", timeout=10)
    assert sorted(tool.name for tool in tools.tools) == sorted(TOOL_NAMES)  # stdio 链路上工具按名字序返回
    assert ok.content[0].text == direct_ok == OK
    assert fail.content[0].text == str(raised.value) and fail.content[0].text.startswith("HTTP 400 url=")
    assert (before["raw_cursor"], before["updated_at"], after["raw_cursor"]) == (0, None, 4)
    assert [(path, auth) for path, auth, _ in seen[:2]] == [("/ok", f"Bearer {TOKEN}"), ("/fail", f"Bearer {TOKEN}")]
    key_ok, key_fail = seen[0][2], seen[1][2]
    assert key_ok and key_fail and key_ok != key_fail

    rows = [json.loads(row) for row in (bucket / "journal" / "000001.jsonl").read_text().splitlines()]
    for row in rows:
        row["ts"] = "<ts>"
        if "elapsed_ms" in row:
            row["elapsed_ms"] = "<ms>"
    common = {"ts": "<ts>", "tool": "wop_call_api", "job_id": None, "step": None}
    assert rows == [
        {**common, "seq": 1, "type": "request_prepared", "trace_id": None, "api": "/ok", "idempotency_key": key_ok, "idempotency_key_source": "auto",
         "request": {"batchNo": "B-E2E-1", "payee": {"accountName": f"张*#fp:{fp('张三丰')}", "accountNo": f"****{ACCOUNT[-4:]}#fp:{fp(ACCOUNT)}"},
                     "userMobile": f"138****5678#fp:{fp('13800005678')}"},
         "blob": None, "request_bytes": len(BODY.encode())},
        {**common, "seq": 2, "type": "response_received", "trace_id": "trace-e2e-1", "pair_seq": 1, "elapsed_ms": "<ms>", "http_status": 200, "code": "OP_0000",
         "response": {"code": "OP_0000", "traceId": "trace-e2e-1", "data": {"uscc": "91440300MA5E2X8L", "amount": "<REDACTED>"}}, "blob": None, "bytes": len(OK.encode())},
        {**common, "seq": 3, "type": "request_prepared", "trace_id": None, "api": "/fail", "idempotency_key": key_fail, "idempotency_key_source": "auto",
         "request": {}, "blob": None, "request_bytes": 2},
        {**common, "seq": 4, "type": "response_received", "trace_id": None, "pair_seq": 3, "elapsed_ms": "<ms>", "http_status": 400, "code": "OP_GW_1001",
         "response": {"code": "OP_GW_1001", "msg": "<REDACTED>"}, "blob": None, "bytes": len(FAIL.encode())},
    ]

    paths = [path for path in records_dir.rglob("*")]
    raw = b"".join(path.read_bytes() for path in paths if path.is_file())
    assert TOKEN.encode() not in raw and "张三丰".encode() not in raw
    assert {stat.S_IMODE(path.stat().st_mode) for path in paths if path.is_dir()} == {0o700}
    assert {stat.S_IMODE(path.stat().st_mode) for path in paths if path.is_file()} == {0o600}
    assert "留痕失败" not in stderr and "Traceback" not in stderr
