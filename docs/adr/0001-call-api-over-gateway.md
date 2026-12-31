# 0001 call_api 经网关调用：契约对齐决策

## Context

`wop_call_api` 让 MCP 客户端以应用 Token 调用 WOP 已发布 API。网关侧（gtsp-wop-gateway TOKEN 链）有以下固定契约：

- `GatewayServlet` 只接受 `POST`，其他 HTTP 方法直接 405，不进入过滤器链；下游转发也恒为 POST。
- `Authorization` 须为 `Bearer ` + `sk-wop-` + 43 位 base62（`^(?i:bearer) +(sk-wop-[0-9A-Za-z]{43})$`），不符返回 `OP_GW_1032`；无 `sk-wop-` 前缀的请求不会进入 TOKEN 链。
- 读写判定按 API 定义的 `queryFlag`，不看 HTTP 方法；写操作必须携带 `Idempotency-Key`（1–128 位，`A-Za-z0-9._:-`），缺失返回 `OP_GW_1034`，重复返回 `OP_GW_1037`（409）。
- spec R9 要求 MCP 参考实现每次写操作在客户端生成幂等键。
- 网关对 `OP_GW_10xx` 返回的业务错误同时带 HTTP 状态码与 JSON 信封；响应体不可信。

## Decision

1. **发往网关的 HTTP 方法恒为 `POST`**。`method` 参数只表示业务语义，用于判断是否携带 `Idempotency-Key`（`GET` 不强制，其余方法强制），请求始终以 POST 发出。
2. **Token 在本地校验后再发**：`WOP_TOKEN` 先剥离可选 `Bearer ` 前缀，再按 `^sk-wop-[0-9A-Za-z]{43}$` 校验；不合规直接返回说明文本，不发网络请求，错误文案不回显 Token 值。
3. **写操作缺省自动生成幂等键**：未显式传 `idempotency_key` 时用 `uuid.uuid4().hex` 生成；显式传入时按网关正则校验。自动生成的缺省幂等键值落盘到本地 Record System（journal 的 `request_prepared.idempotency_key`，HEAD 快照随同一提交同步推进 `raw_cursor`/`updated_at`），用于崩溃/重启后重试复用同一键；显式传入的键照旧落盘；`idempotency_key_source` 仍记 `auto`/`explicit`/`none`。
4. **HTTP 失败不携带底层异常原文**：`ValueError`（`http.client` 对非法 header 抛出的异常，消息含 header 原文）转成固定文案，不拼接 `str(exc)`，避免 Token 进入 MCP 对话。
5. **`call_api` 单次不重试、3xx 不跟随**：写操作由 `Idempotency-Key` 去重；重定向会跨源转发 `Authorization` 且 301/302 会把 POST 降级 GET。
6. **错误响应体最多读取 64 KiB、响应体最多 10 MiB、读取总时长受 `WOP_HTTP_TIMEOUT` 约束**，防止慢滴流与超大响应拖垮 MCP 进程。

## Consequences

- 网关契约变化（如允许其他 HTTP 方法、放宽 Token 格式、调整幂等键长度）时必须同步本仓与测试 `tests/test_call_api_contract.py`。
- 调用方拿到的 `method` 报错信息只反映业务语义，不代表实际 HTTP 动词。
- 自动生成的缺省幂等键值落盘（幂等键不是密钥，与显式键同等脱敏规则）：崩溃/重启后可从记录取回同一键重试；但工具本身超时/失败后重试仍会生成新 key，可能重复执行写操作，需要严格重试的调用方必须显式传 `idempotency_key` 或复用记录里的键。
- `ValueError` 固定文案会丢失「是 URL 非法还是 header 非法」的区分，排查时需看调用参数。
