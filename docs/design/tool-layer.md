# wop-mcp 工具层「做、存、推」一期设计稿

> 状态：评审中（§10 全部问题 owner 已于 2026-12-30 裁决，本稿按裁决修订）· 基线：`main` = `60431aa`（0.2.0）· 范围：本稿只做设计，0 行代码
> 关联：[ADR 0001](../adr/0001-call-api-over-gateway.md)（网关契约）、[ADR 0002](../adr/0002-tool-layer-do-store-push.md)（本稿的非显而易见决策）
> owner 口径（2026-12-30 10:58）：把 wop-mcp 按「做、存、推」补回工具层——按任务意图封装动作，建 Record System，只在异常或状态翻转时推事件。

## 0. 结论先行

| 问题 | 取舍 | 详见 |
|---|---|---|
| 既有 5 工具怎么办 | 签名与返回一字节不改；文档三件套与密钥工具保留；`wop_call_api` 降级为底层逃生口，只留痕不拦截 | §1.1 |
| 新增多少工具 | 5 个核心：`wop_resume`、`wop_disburse`、`wop_start_signing`、`wop_onboard_submerchant`、`wop_job`；另有可选 `wop_batch` | §3.2 |
| 记录放哪 | `~/.wop-mcp/records/acct-<指纹>/`：用户级、0700/0600、按凭证分桶，不进业务仓 | §4.1 |
| 怎么防重复写 | 写请求先落盘再发送；网关幂等键确定性派生，重试复用同键同 `batchNo` | §4.4、§6.4 |
| 审批靠什么 | `ctx.elicit` 复述 + 审批单绑定请求 MAC + TTL；无 elicitation 时暂停等决定文件；资金类默认直接拒绝 | §5 |
| 长任务靠什么 | 磁盘状态机为准，进程内 ticker 与启动/调用时的懒对账为辅 | §6 |
| 事件怎么到模型 | 先落持久收件箱，再挂在**新工具**返回末尾；主动通道只算尽力 | §7 |
| 首批场景 | 灵工代发、灵工签约、子商户入驻；物流承运单放二期 | §3.3 |
| 分几期落地 | 5 个必做 MR + 1 个可选 MR，每期非测试行数目标 ≤800 | §9 |

一句话架构：意图工具 = 「任务意图入参 → 授权预检 → 审批拦截器 → 受控发送（先落盘）→ 托管状态机 → 就地提醒 + 事件携带」这条流水线上的薄适配层；既有 `wop_call_api` 不走审批、托管与事件，只把脱敏流水写进 Record System（只留痕不拦截，§4.4）。

## 1. 现状盘点

### 1.1 既有 5 工具逐个处置

| 工具 | 现状 | 处置 | 理由 |
|---|---|---|---|
| `wop_overview()` | 接入指南前言 + 实时 `llms.txt` 索引 | 保留，契约不变 | 首次接入与找接口的入口；意图工具不替代它 |
| `wop_api_detail(api)` | 按路径 / 中文名 / URL 取单接口 `.md` | 保留，契约不变 | 按需查细节的唯一入口，位置见 §3.8 |
| `wop_link_detail(url)` | 文档中心任意子页 / 外链 | 保留，契约不变 | 同上；返回体可能很大（`llms-full.txt` 约 181 KB），由调用方自担 |
| `wop_gen_key_pair(algorithm)` | 私钥只写 0600 文件，返回公钥与路径 | 保留，契约不变 | 已满足 S4/S5 |
| `wop_call_api(path, method, body, idempotency_key) -> str` | 网关 1:1 裸透传 | 降级为底层逃生口，签名与返回 `str` 契约不变 | 见下 |

`wop_call_api` 为什么不改返回类型、不加参数：

- 它返回的是网关响应正文本身，调用方直接 `json.loads`。改成 dict、结构化信封或在末尾追加事件文本，都会破坏所有既有调用方。
- `tests/test_call_api_contract.py` 把它的行为钉死为网关契约的镜像（ADR 0001 的 Consequences 要求契约变化时同步本仓与该测试）。
- 它只留痕不拦截：每次调用只写一条脱敏流水到本地 Record System，不审批、不托管、不发事件，返回网关原文字节不变（owner 12-30 已定，§4.4、§10 Q1、Q5）；自动幂等键值落盘（journal 可查回）。文档与工具描述把它标成「逃生口无保障」，长尾接口在装上意图壳之前只能走它。

### 1.2 ADR 0001 留下的缺口

1. 自动生成的 `Idempotency-Key` 值落盘（journal 可查回复用），但工具超时或失败后重试仍会换新 key，可能重复执行写操作。
2. 单次不重试、不跟随 3xx（这两条本身正确，保留）：重试与对账只能由模型编排，于是出现「隔几秒查一次」的轮询。
3. 发出去过什么、收到什么没有任何记录，换会话只能重新拉接口猜现状。

### 1.3 体量实测

口径说明：派单卡实测 3,729 字符 / 4,859 字节；本稿用 SDK 2.2.0 `list_tools()` 的 wire 别名（`by_alias`）紧凑序列化复测为 3,948 字符 / 5,068 字节。差异来自序列化口径，量级一致。

| 工具 | 描述字符 | 紧凑 JSON 字符 |
|---|---:|---:|
| `wop_overview` | 246 | 592 |
| `wop_api_detail` | 346 | 761 |
| `wop_link_detail` | 243 | 656 |
| `wop_gen_key_pair` | 322 | 788 |
| `wop_call_api` | 541 | 1,145 |
| 合计 | 1,698 | 3,948 |

其它事实：`llms.txt` 共 42 个接口（staffing 7、logistics 30、app 2、merchant 3）；`llms-full.txt` HEAD 实测 `content-length: 181,189`；单个接口 `.md` 约 1.0–4.2 K 字符（实测 `payment/apply` 2,802、`payment/calc` 2,128、`payment/query` 2,136、`sign/create` 1,512、`sign/query` 1,745、`sub-mch/apply` 1,795、`sub-mch/query` 1,329、`receipt/query` 1,264、`app/apis` 1,301、`app/capabilities` 969、物流 `order/create` 4,179）。

### 1.4 信任链边界与安全纪律落点

本仓走的是 **Bearer `sk-wop-` Token 链**（ADR 0001：`Authorization: Bearer sk-wop-<43 位 base62>`，HTTP 方法恒为 `POST`，读写看 API 的 `queryFlag`）。`wop-skills` CLI 走的是 **SM2 签名头链**（`x-wop-appkey` + 四段式 `x-wop-sign` + L2 数字信封）。两条链不混为一谈：

- 本仓不组装签名串、不做信封加解密；除 `wop_gen_key_pair` 把新生成的私钥写入 0600 文件外，不接触私钥。设计中的工具不读 `WOP_PRIVATE_KEY` / `WOP_PRIVATE_KEY_FILE`。
- I7 模糊码 `OP_GW_1022`（签名验证失败）、`OP_GW_2005`（解密失败）属于签名链。Bearer 链下若仍收到，按同一条纪律处理：禁止猜测根因，只给排查动作并带 `traceId` 找平台支持。
- 排错分流沿用 `wop-troubleshoot`：HTTP 4xx/5xx + `OP_GW_*` 是网关拒绝；HTTP 200 + 非 `OP_GW_` code 是下游业务错误（网关透传）。

| 条款 | 在本设计中的落点 |
|---|---|
| S1–S6 私钥边界 | 记录系统与返回值的模式级脱敏兜底覆盖 PEM 块与长 Base64 块（§4.6）；新工具不提供任何私钥入参 |
| S7 写操作复述确认 | 审批拦截器： elicitation 文案必含后端 API 全路径与关键业务参数（§5.2）；没有审批单不发送 |
| S8 纪律优先 | 审批不提供关闭开关；任何脚本或批量入口都不能绕过拦截器（§3.8、§5.6） |
| I7 模糊码 | 事件与提醒只给排查动作 + `traceId`（§3.7、§7.3） |
| Token 不外泄 | `WOP_TOKEN`、`Authorization`、Cookie 类绝不落盘；租户指纹只用 HMAC（§4.1、§4.6） |

## 2. 「五把尺子」对照

| 尺子 | 机制 | 章节 | 验证方式 |
|---|---|---|---|
| 全程留痕 | 每个动作先落 `request_prepared`（含幂等键）再发送，响应落 `response_received` / `request_failed`，逃生口 `wop_call_api` 同样留痕（只留痕不拦截）；落盘前字段级 + 模式级脱敏；按 `seq` 游标回放 | §4.4、§4.6、§4.7 | 金丝雀测试：mock 响应里塞假 PEM 与身份证号，断言落盘文件与返回值都不含原文，且 mock 端点确实被调用过 |
| 开局免探路 | `wop_resume` 读一份 HEAD 快照即得任务状态、已完成步骤与证据 `seq`、待审批、待人工动作、下一步建议 | §3.2、§4.3 | E2E：重启进程后只调 `wop_resume`，断言不产生任何网关读请求即还原现场 |
| 动作顺手安全 | 按任务意图命名与入参；长任务工具端托管；敏感写先暂停等审批；返回末尾带动态就地提醒 | §3.2、§5、§6、§3.7 | E2E：无 elicitation 客户端下 W1 写停在 `awaiting_approval`、`wop_disburse(submit=true)` 返回 `blocked`，mock 网关 0 次写 |
| 推送代替轮询 | 正常流水只写本地 journal 与 HEAD；翻转才入收件箱，挂下一次新工具调用返回末尾排空 | §7 | E2E：正常路径所有返回中不出现 `events` 键；注入失败明细后恰好 1 条事件 |
| 外部裸接口先装壳 | 5 个意图工具覆盖首批场景；`wop_call_api` 保留为逃生口 | §1.1、§3.2、§3.5 | 既有 5 工具测试全绿；源码只有 `wop_call_api` 增加留痕，T20 三条断言全绿 |

## 3. 做：任务意图工具层

### 3.1 原则

1. 工具按业务任务命名与入参，后端字段映射放在工具内部（例见 T12）。
2. 少而精：5 个核心工具覆盖首批三场景；回单、失败明细、原始流水下钻收进 `wop_job` 的 `view`。
3. 写操作默认安全：有试算能力的动作默认只试算；`submit=true` 只表示业务意图，审批照样强制。
4. 正常流水在工具内部消化，模型只拿到结论、HEAD 增量和提醒。
5. 提醒是执行后按 HEAD 状态用确定性规则拼出来的，不是静态说明书。

### 3.2 目标工具清单

所有新工具统一返回 `str`，信封见 §3.6；`ctx: Context` 仅审批拦截器使用。

**`wop_resume()`** — 开局或接手时第一个调用

- 入参：无。
- 内部步骤：读 HEAD → 对到期任务做一次有界对账（≤3 个任务，单个 ≤5s）→ 读取已出现的审批决定文件（只改审批单状态，不发送）→ 排空事件 → 生成下一步建议。
- 行为：不写网关；不自动重放任何写操作。
- 返回：`data.active_jobs`、`data.pending_approvals`、`data.pending_human_actions`、`data.attention`、`data.next_recommended_action`。
- 场景依据：无后端 API，读的是 §4.3 的 HEAD。

**`wop_disburse(entp_id, proj_no, batch_no, payees, submit=False)`** — 给灵工批量发放服务费

- 入参：`payees[{order_no, name, id_no, card_no, amount, note?}]`；`batch_no` 是业务幂等键，同批次重试必须复用，新一批必须换号。
- 内部 API 链：`POST /app/capabilities`（预检）→ `POST /staffing/open/v1/payment/calc`（必做，取实发与税费）→ [`submit=true`] 审批 → `POST /staffing/open/v1/payment/apply` → 托管轮询 `POST /staffing/open/v1/payment/query`。
- 字段映射：`totalCount`、`totalAmt` 由工具按 `payees` 求得，不让模型填；`accType` 固定 `00`（文档注明本期仅支持银行卡）；试算明细用 `seqNo/idName/idNo/amt`，提交明细用 `merchantOrderNo/accountName/idCard/accountNo/amt`。
- 审批：W3 资金类（§5.1）。长任务：受理后进入 `running`。
- 返回：试算返回人数、总额、实发、税费合计；提交返回 `job_id`、`batch_no`、受理状态。
- 场景依据：`payment/apply` 受理后异步代发，`batchNo` 在 companyId 维度唯一且是幂等键；`payment/query` 返回 `batchStatus`、`successCount`、`failCount` 与明细 `tradeStatus`（`00` 成功 / `01` 处理中 / `02` 失败 / `03` 已退回）。

**`wop_start_signing(entp_id, proj_no, worker, id_photo_front_url, id_photo_back_url, face_auth_redirect_url="")`** — 发起灵工签约

- 入参：`worker{name, id_no, mobile, login_mobile}`；身份证照片 URL 由调用方提供。
- 内部 API 链：预检 → 审批 → `POST /staffing/open/v1/sign/create` → 进入 `waiting_human` → 低频 `POST /staffing/open/v1/sign/query`。
- 行为：`signStatus`（`10` 待活体 / `20` 待签署 / `30` 签约成功 / `40` 已撤销）与 `nextAction`（`FACE_AUTH` / `SIGN` / `NONE`）决定下一步；活体与签署必须真人完成，服务端轮询等不出来，所以与 `running` 分开（§6.1）。
- 审批：W1（它是写接口，按 S7 仍需确认）。
- 场景依据：`sign/create` 响应 `model.userId`、`signStatus`、`nextAction`、`nextActionUrl`；`sign/query` 按 `entpId` + `projNo` +（`userId` 或 `userIdNo`）查询，并会再次返回当前步骤的 `nextActionUrl`。

**`wop_onboard_submerchant(uscc, sub_mch_name, contact_name, contact_mobile, capability_mode="", capability_codes=[], api_paths=[])`** — 提交子商户入驻申请

- 内部 API 链：预检 → 审批 → `POST /merchant/sub-mch/apply` → 进入 `waiting_review` → 低频 `POST /merchant/sub-mch/query`。
- 行为：跟踪 `auditStatus`（`20` 待审核 / `25` 审批中 / `30` 已驳回 / `40` 已通过）、`effective`、`pendingReason`。
- 审批：W1。撤回 `POST /merchant/sub-mch/withdraw` 是敏感写，一期不装壳，走逃生口（§10 Q4）。
- 场景依据：`sub-mch/apply` 响应 `model.subMchId`、`auditStatus`、`mchStatus`、`effective`、`pendingReason`。

**`wop_job(job_id, view="summary", proceed=False, cursor=0, limit=20)`** — 长任务统一入口

| `view` | 作用 | 调用的后端 API |
|---|---|---|
| `summary`（默认） | 立即对账一次并返回状态、已完成步骤与证据 `seq` | 该任务对应的 query 接口 |
| `details` | 失败明细（订单号、状态、掩码身份） | `payment/query` |
| `receipt` | 回单状态与回单链接 | `POST /staffing/open/v1/receipt/query`（入参仅 `batchNo`；`receiptStatus` `01` 生成中 / `02` 已生成） |
| `action_link` | 签约任务当前的活体或签署链接 | `sign/query`（实时重取，见 §4.6 的 URL 规则） |
| `raw` | 按 `cursor` 分页下钻原始流水，`limit` ≤50 且单次 ≤8 KiB | 无，读本地 journal |

- `proceed=true`：对处于 `ready` 的任务执行已批准的写请求（同一请求 MAC、同一幂等键、TTL 内）。这是重启或带外审批之后唯一的继续写入口。
- 场景依据：统一入口对应 owner 尺子「模型不查就不会烧 Token，一推就能直接处理」，只在需要下钻时调用。

**可选 `wop_batch(steps)`**（MR6，§10 Q3 已定：可选）：声明式只读编排，见 §3.8。

### 3.3 业务场景依据与优先级

| 场景 | 真实 API 路径 | 优先级与理由 |
|---|---|---|
| 灵工转账 | `/staffing/open/v1/payment/calc`、`/payment/apply`、`/payment/query`、`/receipt/query` | 首批。异步长任务 + 资金 + PII 三重属性齐全，是「做存推」最有代表性的闭环 |
| 灵工签约 | `/staffing/open/v1/sign/create`、`/sign/query` | 首批。「等人操作」与「等服务端状态」的分界线在这里 |
| 子商户入驻 | `/merchant/sub-mch/apply`、`/sub-mch/query` | 首批。平台异步审核，链路短，适合验证 `waiting_review` |
| 物流承运单 | `/logistics/lgi-trans-order/wop/order/create`、`/order/cancel` 等 30 个接口 | 二期。下单入参 25+ 个、地址与时间窗校验重，且与常用地址簿接口联动；30 个接口不能 1:1 搬成工具。一期走逃生口 |
| 应用权限自检 | `POST /app/apis`（入参 `pageNum`、`pageSize`）、`POST /app/capabilities`（无入参） | 作为意图工具内部的授权预检，不单独成工具 |

### 3.4 授权预检

意图工具在首次写之前调 `/app/capabilities`（进程内缓存 300s，与 `WOP_INDEX_CACHE_TTL` 同思路），目标 API 不在已授权列表时直接返回越权结论与提醒 R5，不再发写请求。预检是软闸：预检自身失败（网络、未授权调用该接口）时不拦截，交给网关裁决。选软闸的原因见 T21。

### 3.5 42 个接口的处置

| 域 | 接口 | 处置 |
|---|---|---|
| staffing（7） | `payment/calc`、`payment/apply`、`payment/query` | `wop_disburse` 内部链与托管轮询 |
| | `receipt/query` | `wop_job(view="receipt")` |
| | `sign/create`、`sign/query` | `wop_start_signing` 与托管轮询 |
| | `transaction/query` | 一期不装壳，走逃生口；是否进 `wop_job(view="statement")` 见 §10 Q8 |
| merchant（3） | `sub-mch/apply`、`sub-mch/query` | `wop_onboard_submerchant` 与托管轮询 |
| | `sub-mch/withdraw` | 走逃生口；二期装壳后进敏感清单 W2 |
| app（2） | `app/apis`、`app/capabilities` | 意图工具内部预检 |
| logistics（30） | 全部 | 一期走逃生口；二期候选 `order/create`、`order/cancel`、`open-plat/waybill/info-query` 与轨迹查询，其余按需求再定 |

### 3.6 统一返回信封

新工具返回紧凑 JSON 文本，键序固定，空段省略：

```
{"status":"…","job_id":"…","data":{…},"head_delta":["…"],"events":[…],"reminder":"…"}
```

- `status`：一行结论（`calculated` / `accepted` / `awaiting_approval` / `rejected` / `failed` / …）。
- `data`：极简业务结果，已脱敏。
- `head_delta`：本次调用造成的 HEAD 变化，≤3 行。
- `events`：收件箱排空的事件（§7.5），正常流水没有这个键。
- `reminder`：就地提醒，永远在最后。

选 JSON 文本而非 dict 或 markdown 的理由见 T17。

### 3.7 就地提醒

生成机制：工具处理函数执行完后，拿「本次结果 + 执行后的 HEAD 状态」过一张确定性规则表，命中则按模板渲染，最多 1 条，≤200 字符（约 150 token）。规则表是纯函数，同一状态必得同一提醒。

| 编号 | 触发条件 | 文案要点 |
|---|---|---|
| R1 | `disburse` 提交被受理 | 批次号、人数、金额、幂等键已落盘；勿用同 `batchNo` 重复提交；进度由工具托管，下次调用自动带出，不要轮询 |
| R2 | `sign/create` 返回 `signStatus=10`、`nextAction=FACE_AUTH` | 需灵工本人完成人脸活体；链接用 `wop_job(view="action_link")` 索取后只转发给本人；不要把链接当接口去 POST，不要写进日志 |
| R3 | `signStatus=20`、`nextAction=SIGN` | 活体已通过，待本人签署；转发签署链接，工具继续低频跟踪 |
| R4 | 进入 `awaiting_approval` | 审批单号与过期时间；本人确认后用 `wop_job(job_id, proceed=true)` 继续；改参数需重新审批 |
| R5 | `OP_GW_1003` / `OP_GW_1033` 或预检未授权 | 不要换参数硬试；先核对应用授权（`/app/capabilities`、`/app/apis`）与有效期，再去平台申请 |
| R6 | `OP_GW_1037` | 同幂等键的请求已被受理；不要换 key 重发，工具会先按 `batchNo` 对账 |
| R7 | `OP_GW_1022` / `OP_GW_2005` | 模糊码，不猜根因；带 `traceId` 找平台支持查 WARN 日志 |
| R8 | `wop_job` 的 `job_id` 不存在或已过保留期 | 任务不存在；先调 `wop_resume` 看 HEAD 的任务清单与证据游标，不要凭记忆重提 |

渲染后的例子，三类各两个（a 做完了，下一步；b 需要人；c 出错了，别乱试）：

> R1：批次 B20261230-01 已受理（5 人 / ¥12,500.00），幂等键已落盘。勿用同 batchNo 再次提交；进度由工具托管，下次调用自动带出，不要轮询。

> R3：灵工 L… 活体已通过，待本人签署（signStatus=20）。签署链接用 wop_job(job_id="job_9c02", view="action_link") 现取后只转发给本人；工具每 30 分钟跟踪一次，签署完成会自动带出结果。

> R2：签约单已创建，待灵工本人完成人脸活体（signStatus=10）。活体链接用 wop_job(job_id="job_9c02", view="action_link") 现取后只转发给本人；不要把它当接口去调用，也不要写进日志。

> R4：代发已暂停在审批：审批单 apr_9c1，批次 B20261230-02，共 30 人、¥30,000.00，5 分钟内有效。本人确认后用 wop_job(job_id="job_7f3a", proceed=true) 继续；改任何参数都要重新审批。

> R5：应用未授权 /staffing/open/v1/payment/apply（OP_GW_1033）。不要换参数硬试：先核对应用授权列表与有效期，再到平台申请该接口权限。

> R7：网关返回 OP_GW_1022，这是模糊码，原因未知。不要猜，也不要改参数重试；带上 traceId 找平台支持查 WARN 日志，或按 wop-troubleshoot 的分流表核对凭据。

去重：指纹为 `(规则编号, 实体键)`，记在 HEAD 的 `reminders_shown`；同一指纹 24 小时内或该实体状态再次变化前不重复出现。提醒描述的是本次调用自己的结果，事件描述的是异步翻转，两者不重复投递同一件事（§7.4）。

### 3.8 工具描述精简与 Code Mode

先澄清：本仓工具 schema 只有约 2.0k token，不存在「117 万 token 工具定义」的问题。Code Mode 在这个仓库真正要砍的是 42 个接口细节、181 KB 的 `llms-full.txt`、大响应体和轮询，而这些首先靠意图工具解决；描述精简与编排执行是第二层。

**a) 描述精简。** 既有 5 工具描述合计 1,698 字符，按「几十字核心动作 + 约束，细节放提醒与按需文档」改写后 scratch 实测 355 字符，整组 schema 从 3,948 降到 2,376 字符（−40%）。对照示例：

| 工具 | 现描述 | 拟改描述 | 字符 |
|---|---|---|---:|
| `wop_call_api` | 541 字符，4 段说明 | 底层逃生口：经网关直调已发布 API（恒 POST、Bearer Token）。不审批、仅留痕，自动幂等键值落盘可查回——写操作优先用意图工具。 | 69 |
| `wop_api_detail` | 346 字符 | 获取单个 API 的完整定义。api 可填 API 路径（如 /staffing/open/v1/payment/apply）、接口中文名或 .md URL；匹配到多个时返回候选列表。 | 92 |

描述是对模型可见的对外文本，改它不改签名与返回类型，但属于可见变化，所以放在可选的 MR6 单独评审，默认不改（§10 Q2）。文档三件套在这一层的位置不变：`wop_overview` 负责找接口，`wop_api_detail` 负责查细节，`wop_link_detail` 负责兜底取页；意图工具把它们的「每次都要查」变成「出问题才查」。

**b) 编排执行（Code Mode 思路）。** 两个候选：

- 声明式批量 `wop_batch(steps)`：步骤限定在只读白名单（`check_access`、`calc`、`job_status`、`api_detail`），工具端顺序执行，中间结果只落 journal，返回汇总。写步骤不在批量内执行，每个写仍走自己的意图工具与审批拦截器。
- 受限脚本 `wop_run_script(code)`：让模型写 10 行代码调意图函数。

一期不做 Python 沙箱。进程内 `exec` 加 AST 白名单拦不住对象图穿越（`().__class__.__base__.__subclasses__()` 一类），真沙箱需要子进程加操作系统级隔离；这是一个持有 Bearer Token 的进程，风险与工作量都和收益不成比例。安全边界如果将来要做，必须同时满足：禁 `subprocess` 与任意 import、网络出栈只经意图函数、禁读私钥文件、超时与内存上限、脚本里触发敏感动作同样被审批拦截器拦截。列 §10 Q3。


## 4. 存：Record System

### 4.1 根目录、隔离与权限

- 根目录：`WOP_RECORD_DIR`，默认 `~/.wop-mcp/records`（命名风格同 `WOP_KEYS_DIR`）。放用户目录不放当前目录的理由：换 worktree、换会话后记录连续；天然不进业务 git 仓；与密钥文件纪律同构。取舍见 T1。
- 账户分桶：`acct-<hex12>`，`hex12 = HMAC-SHA256(key=.salt, msg=gateway_url + "\n" + WOP_TOKEN)` 的前 12 位。按凭证作用域分桶而不是按 `entpId` 或按项目：同一 Token 下的转账、签约、子商户跨主体，它们本该共享一份 HEAD；mock 网关与生产网关的 Token 相同时也不会串。未配置 `WOP_TOKEN` 时落到 `acct-local`，需要网关的动作一律拒绝，复用 ADR 0001 的本地 Token 正则预检，不发请求。取舍见 T2。
- `.salt`：32 字节随机数，首次使用时在根锁内生成，0600，所有账户共用；账户指纹、请求 MAC、PII 指纹都用它。丢了只影响相等性比对，不影响已脱敏内容。
- 权限：目录 0700、文件 0600。启动与首次写入时校验根目录权限，组或其他用户可读写则拒绝写入并在返回里给出 `chmod 700` 命令，不悄悄改用户的目录。
- 若用户把根目录覆盖到某个 git 工作区内，返回的提醒里提示把该路径加入 `.gitignore`。

```
${WOP_RECORD_DIR:-~/.wop-mcp/records}/        # 0700
├── .salt                                      # 0600，本地盐
└── acct-<hex12>/                              # 一个凭证作用域一个目录
    ├── LOCK                                   # flock 文件
    ├── HEAD.json                              # 顶层快照，原子替换
    ├── journal/<first_seq:06d>.jsonl          # raw 流水，append-only，8 MiB 轮转
    ├── blobs/<seq>-<sha256[:12]>.json         # 超过 64 KiB 的响应体旁文件（已脱敏）
    ├── jobs/<job_id>/job.json                 # 每个长任务的状态机，原子替换
    ├── approvals/<approval_id>.json           # 审批单
    ├── approvals/<approval_id>.decision       # 带外决定文件，由人写入（§5.4）
    └── inbox/events.jsonl                     # 待推事件收件箱，append-only
```

任务维度靠 `job_id` 字段与 `jobs/` 目录，trace 维度靠每条记录的 `trace_id`（网关响应里的 `traceId`）。

### 4.2 并发与原子写

- 每个账户目录一把 `LOCK`（`fcntl.flock` 独占）。所有「读—改—写」都在锁内完成，读方不加锁。
- 原子写：同目录临时文件 → 写入 → `fsync` → `os.replace`。读者永远看到完整的旧文件或完整的新文件。
- 一次提交（commit）的固定顺序，全部在同一临界区内：append journal 并 `fsync` → 写 `job.json` → 追加收件箱 → 替换 `HEAD.json`。先落 journal 再写快照，所以快照里的每个 `evidence_seq` 在磁盘上一定已经存在。
- 多个 MCP 进程共享同一账户目录时，轮询用租约去重：`job.json.lease = {owner, until}`，拿到租约的进程才排下一次轮询，租约随进程退出自然过期。锁与租约的取舍见 T24。
- 没有常驻守护进程；HEAD 只由执行动作的工具处理函数和进程内 ticker 更新。

### 4.3 `HEAD.json`

| 字段 | 内容 |
|---|---|
| `schema_version` | 1 |
| `updated_at` | 最近一次提交时间 |
| `raw_cursor` | journal 最新 `seq`，增量下钻的起点 |
| `active_jobs[]` | 未终态任务：`job_id`、`kind`、`state`、`since`、`business_keys`（`batchNo` / `userId` / `subMchId`）、`next_check_at`、`evidence_seq` |
| `recent_done[]` | 最近 20 个终态任务：`job_id`、`kind`、`final_state`、`finished_at`、`evidence_seq` |
| `pending_approvals[]` | `approval_id`、`job_id`、`level`、`opened_at`、`expires_at` |
| `pending_human_actions[]` | `job_id`、`action`（`FACE_AUTH` / `SIGN`）、`since`；不含链接 |
| `attention[]` | 未解决的异常：`job_id`、`reason`、`since` |
| `pending_event_count` | 收件箱待排空条数 |
| `next_recommended_action` | `{action, why}` |
| `reminders_shown{}` | 提醒去重指纹 → 时间 |

- 更新时机：由写它的工具顺手更新，即 §4.2 提交顺序的最后一步，不另起维护进程。ticker 的每次轮询走的是同一个提交函数。
- `next_recommended_action` 是一张确定性优先级表：有待审批且未过期 → 等人审批；`attention` 非空 → 处理最早那条异常；有待人工动作 → 用 `wop_job(view="action_link")` 取链接转给本人；有 `running` → 托管中，无需操作；否则 → 无在途任务。
- 体量上限：`active_jobs` 最多 50 条（其余仍在 `jobs/` 下，可按 `job_id` 查），HEAD 文件 ≤16 KiB，`wop_resume` 返回再截到 ≤8 KiB。
- 全局 HEAD 加每任务 `job.json` 的两层结构，取舍见 T3。`job.json` 记 `kind`、`state`、`business_keys`、脱敏后的 `request`、`idempotency_keys{step: key}`、`approval_id`、`steps[]`（已完成步骤与证据 `seq`）、`attempts`、`next_check_at`、`ttl_at`、`lease`、`last_poll` 摘要、`final` 摘要。

### 4.4 raw journal

- 一个账户一条逻辑流，`seq` 在锁内单调分配；物理上按 8 MiB 轮转，文件名取该分片的首个 `seq`，定位 `seq` 只需选「首 seq 不大于目标」的最新分片。取舍见 T4。
- 一行一条 JSON，公共字段 `seq`、`ts`（UTC，毫秒）、`type`、`tool`、`job_id`、`step`、`trace_id`。

| `type` | 何时写 | 关键字段 |
|---|---|---|
| `request_prepared` | 发送前，`fsync` 完成后才发请求 | `api`、`idempotency_key`（有键时记真实键值：缺省自动键与显式键同等落盘，无键为 `null`）、`idempotency_key_source`（`auto`/`explicit`/`none`）、`request_mac`、`attempt`、`request`（脱敏后）、`approval_id`、`decision_note` |
| `response_received` | 读完响应（含 3xx/4xx/5xx 错误响应） | `pair_seq`、`http_status`、`elapsed_ms`、`code`、`trace_id`、`response`（脱敏后）或 `blob`（旁文件指针：文件名、sha256、字节数） |
| `request_failed` | 超时、连接失败、读取失败等没有 HTTP 响应的失败 | `pair_seq`、`http_status`（恒为 `null`）、`error_class`、`elapsed_ms` |
| `approval_opened` / `approval_approved` / `approval_rejected` / `approval_expired` / `approval_consumed` | 审批单状态变化 | `approval_id`、`channel`、`level`、`request_mac` |
| `job_transition` | 状态机每次转移 | `from`、`to`、`reason`、`evidence_seq` |
| `event_raised` / `event_delivered` | 事件入箱 / 被某次工具返回带走 | `event_id`、`fingerprint`、`via` |
| `reminder_shown` | 提醒被渲染进返回 | `rule_id`、`fingerprint` |
| `journal_repaired` | 启动时发现上次崩溃留下的残行 | `shard`、`line` |

- 请求前落盘是硬规则：崩溃后最坏情况是「有一条 `request_prepared` 没有配对结果」，幂等键与参数都已保住（§6.4）。
- `wop_call_api` 是 Record System 的第一个真实写入消费者（MR1，owner 12-30 已定，Q5）：一次调用留的「一条脱敏流水」在 journal 里是一组配对——请求前 `request_prepared`，返回后结果摘要 `response_received` / `request_failed`。只留痕，不审批、不托管、不发事件；落盘失败只在 stderr 警告一行，照常发送，返回不变（T20）。
- 超过 64 KiB 的响应体落旁文件，journal 行里只留指针；响应体上限沿用 ADR 0001 的 10 MiB。
- 幂等键允许明文落盘，它不是秘密，对账要用。
- `http_status` 记网关响应的真实 HTTP 状态码：2xx 成功与 3xx/4xx/5xx 错误响应都写 `response_received`（3xx 不跟随，记 3xx）；没有 HTTP 响应的失败（连接失败、超时、DNS 等）写 `request_failed`，`http_status` 为 `null`。

### 4.5 幂等键的两层

| 层 | 值 | 落盘位置 | 重试时 |
|---|---|---|---|
| 业务幂等键 | `batchNo`（companyId 维度唯一，文档注明即幂等键） | `job.json.business_keys`、`request_prepared.request` | 必须复用 |
| 网关幂等键 | `Idempotency-Key: wopmcp.<job_id>.<step>`，确定性派生 | `job.json.idempotency_keys`、`request_prepared.idempotency_key` | 必须复用 |

- 确定性派生意味着不需要「记住」随机 key：只要 `job_id` 在，key 就能重算，且符合网关的 1–128 位 `A-Za-z0-9._:-` 约束。`wop_call_api` 的自动 key 只落值复用（ADR 0001），意图工具用确定性派生补上重试自动复用同一键的缺口。取舍见 T6。
- 读请求（各 query 接口）不带 `Idempotency-Key`：网关对读不强制，带了反而与写键空间混淆。取舍见 T7。

### 4.6 脱敏规则

原则：落盘前脱敏，而不是只在使用时脱敏。规则按顺序执行：字段名规则 → 字符串解析（`body` 是 JSON 文本就先解析再递归）→ 模式级兜底扫描 → 序列化后再扫一遍整行。

| 类别 | 规则 | 结果 |
|---|---|---|
| 绝不落盘、绝不回显 | `Authorization`、`Cookie`、`Set-Cookie`；值为 `sk-wop-<43 位 base62>` 的任何位置；字段名含 `token`、`secret`、`password`、`passwd`、`pwd`、`apikey`、`api_key`、`privatekey`、`private_key`、`accesskey` | 整值替换为 `<REDACTED>` |
| 绝不落盘 | `-----BEGIN … PRIVATE KEY-----` 到 `-----END … PRIVATE KEY-----` 的 PEM 块；名为 key / pem / privateKey 的字段里 ≥256 字符的无分隔 Base64 | `<REDACTED_PRIVATE_KEY>` |
| 身份证、银行卡 | `idCard`、`userIdNo`、`idNo`、`accountNo`、`userBankNo` | 末 4 位 + 本地盐 HMAC 指纹：`****1234#fp:9f2c1a` |
| 手机号 | `userMobile`、`loginMobile`、`contactUserMobile`、`sendPhoneNumber`、`receivePhoneNumber`，及名字含 `phone` / `mobile` 的字段 | `138****5678#fp:…` |
| 姓名 | `accountName`、`idName`、`userName`、`contactRealName`、`sendLinker`、`receiveLinker`、`operator.operatorName` | 姓加 `*` 加指纹：`张*#fp:…` |
| 链接 | `voucher`、`nextActionUrl`、`idNoFront`、`idNoBack`、`faceAuthRedirectUrl`、`deliverables[]` | 只留 `scheme://host/path`（剥 query 与 fragment）加整条 URL 的 HMAC 指纹 |
| 自由文本 | `remark`、`serviceContent`、`message`、`details[].message` 等 | 模式扫描：手机号、18 位身份证号、PEM 块、`sk-wop-`，命中按对应规则处理 |

说明：

- 指纹是带本地盐的 HMAC-SHA256 取前 6 位十六进制，同一账户内可比相等，不可逆，也不会让拿到记录目录的人离线验证猜测。
- 卡号只按字段名识别，不做「12–19 位连续数字」的通用规则，因为毫秒时间戳和各类 ID 会被误伤。
- 链接不落原文的依据：`sign/query` 会返回当前步骤的 `nextActionUrl`，`receipt/query` 会返回 `voucher`，需要时用 `wop_job(view="action_link")` 或 `view="receipt"` 现查现回。回单链接带通道临时签名，签署链接带一次性会话参数，把这类凭证写进长期保存的流水，风险大于收益。取舍见 T15。
- `uscc`（统一社会信用代码）、`batchNo`、`merchantOrderNo`、`subMchId` 等业务标识不脱敏，它们是对账句柄。

### 4.7 回放与下钻

- 回放是读，不是重发：记录系统不提供任何「按 seq 重放请求」的入口，避免回放工具变成重复写入口。
- 下钻入口 `wop_job(job_id, view="raw", cursor, limit)`：`cursor` 是上一次返回的最后一个 `seq`，返回该任务在 `journal` 中的后续行，`limit` ≤50 且单次 ≤8 KiB，末尾给 `next_cursor`。事件里的 `evidence` 直接给出 `seq` 区间，可作为 `cursor` 起点。
- 离线排障直接读 `journal/*.jsonl`：按 `job_id` 或 `trace_id` 过滤即可，内容已是脱敏后的完整结构。

### 4.8 保留与清理

`WOP_RECORD_RETENTION_DAYS` 默认 30。启动时的对账扫描顺手删除超过保留期的 journal 分片、旁文件、终态任务目录与已关闭审批单；`.salt` 永不删除。清理前检查 `active_jobs` 的证据 `seq` 不落在待删分片内，否则跳过该分片。默认值与是否自动清理见 §10 Q7。

### 4.9 「落盘即脱敏」与「可回放」的张力

落盘即脱敏意味着能回放的是脱敏后的完整结构流水：请求发往哪个 API、带哪个幂等键、什么时候、返回什么状态与业务码、状态怎么转移、谁在哪个通道批的。它足以排障与对账，但不能还原某个收款人的完整身份证号。这与 S3、S5 一致。

如果业务坚持要原文可回放，备选是本机对称密钥加密存储加 0600 密钥文件（或系统钥匙串）。一期不做，理由：密钥管理、轮换、丢失后的不可恢复都要另立设计；`WOP_TOKEN`、`Authorization`、私钥这几类无论如何不能落盘，加密并不能简化这条底线。一期不加密已由 owner 12-30 裁决确认（照默认，§10 Q6）。


## 5. 审批模型：敏感操作先暂停

审批要回答三个问题：哪些操作要批、凭什么算「本人批了」、批了之后还能不能改。结论先说：**不能靠 `confirm: true` 这类入参**。它只是模型填的一个布尔值，模型可以永远填 true。审批的凭据必须是模型不该随手拿到的两样东西之一：一次 elicitation 往返，或人在磁盘上写的决定文件；并且审批单必须落盘、与「确切的那个请求」绑定。

### 5.1 敏感清单与分级

| 级别 | 判据 | 接口 | 审批动作 |
|---|---|---|---|
| W0 免审批 | 只读或纯试算，不改变平台侧任何状态 | `payment/calc`、`payment/query`、`sign/query`、`receipt/query`、`sub-mch/query`、`app/apis`、`app/capabilities`、`transaction/query` | 无（S7 读类可豁免） |
| W1 普通写 | 产生一条可撤销、不动钱的业务单据 | `sign/create`、`sub-mch/apply` | 一次确认，TTL 10 分钟 |
| W2 不可逆 / 对外履约 | 触发线下履约或撤销，撤不回 | `/logistics/lgi-trans-order/wop/order/create`、`order/cancel`、`sub-mch/withdraw` | 一期不装壳，经逃生口（§1.1、T20）；二期装壳后同 W1 流程 |
| W3 资金 | 直接引起资金划出 | `payment/apply` | 确认 + 人数/金额/批次号复述 + MAC 绑定，TTL 5 分钟 |

- 归类表只有一处定义（代码里一张常量表），没有运行时开关。新接口没有归类时就高不就低，按 W2 处理。
- `wop_disburse(submit=False)` 只走 W0 的 `payment/calc`，不触发审批；`submit=True` 才进 W3。`submit` 是业务意图开关，不是审批豁免（T10）。
- `sign/create` 归 W1 而不是免审批：它提交身份证照片与认证回跳地址，是写操作，S7 要求写类调用前复述路径与关键参数（T37）。

### 5.2 主通道：elicitation（S7 复述）

1. 探测能力：`ctx.client_capabilities.elicitation.form` 为真才走主通道（SDK 2.2.0 的 `ElicitationCapability` 有 `form`、`url` 两个字段）。
2. 调 `await ctx.elicit(message, schema)`。`schema` 只含基础类型字段（`decision: Literal["APPROVE", "REJECT"]`），这是 MCP elicitation 的限制。
3. 文案固定五段：动作名 → **后端 API 全路径** → 关键业务参数 → 明细指纹与掩码样例 → 后果与有效期。≤300 字符。

代发示例：

```
即将提交代发（W3 资金）：POST /staffing/open/v1/payment/apply
  企业 entpId=E…，项目 projNo=P…，批次 batchNo=B…
  共 30 人，总金额 ¥30,000.00，实发 ¥29,700.00
  明细指纹 mac=9f2c…，与试算结果一致；样例：…1234 / …4567 / ¥1,000.00
  幂等键 wopmcp.job_7f3a.apply；5 分钟内有效；受理后不可撤回。
确认提交？
```

4. 结果映射（`ElicitResult.action`）：`accept` + `APPROVE` → `approved`；`accept` + `REJECT` 或 `decline` → `rejected`；`cancel` → 保持 `pending`，TTL 到期才 `expired`。用户只是关掉了对话框，不当作同意，也不当作拒绝（T13）。

### 5.3 审批单：落盘并与请求绑定

`approvals/<approval_id>.json`：

| 字段 | 说明 |
|---|---|
| `approval_id`、`job_id`、`tool`、`api_path`、`level` | 归属与分级 |
| `request_mac` | `HMAC-SHA256(k, canonical(api_path, method, idempotency_key, 真实 body))`；`k` 由账户 `.salt` 派生的子键；`canonical` 为 UTF-8 JSON，键排序、分隔符紧凑 |
| `summary` | 脱敏后的复述内容，即 5.2 的文案 |
| `channel` | `elicitation_form` 或 `decision_file` |
| `status` | `pending` / `approved` / `rejected` / `expired` / `consumed` |
| `opened_at`、`expires_at`、`decided_at`、`send_count` | 时效与发送计数 |

- **绑定的是请求，不是会话。** 发送前重算 MAC，与审批单不一致就不发。审批后改任何一个参数，MAC 就变，必须重新审批。
- **请求原文只在内存里**（§4.6 不允许落原文），磁盘上只有脱敏摘要和 `request_mac`（T41）。进程重启后原文不在了：模型用相同参数再调一次意图工具，工具算出同一个 `request_mac`，TTL 内直接认领原审批单，不必重批；参数不同就是一次新审批。
- **TTL 内允许重试**：同 MAC 的发送失败可以重试（`send_count++`），收到受理响应后置 `consumed`（T34）。超 TTL → `expired`，推事件 `approval.expired`。
- **发送按 MAC 内绑定的 `method`，当前仅允许 `POST`**：审批发送用 `p["method"]`；`ALLOWED_METHODS` 暂只含 `POST`，非 POST 在开审批单前即被拒（`ValueError("method 不合法")`）。网关当前仅支持 POST、非 POST 一律 405，等网关放开非 POST 再扩（见 ADR 0001）。
- **被拒允许重批，保留同幂等键（不限 TTL）**：`rejected` 不是终态（owner 01-02 确认），同一 `request_mac` 被拒后同参再调即重新开一张审批单（旧 `rejected` 审批单与 journal 行保留），通过后仍以原 `idempotency_key`、按 MAC 内绑定的 `method` 发送；含 W3 elicitation 出错落盘的 `rejected`（换可用客户端同参重批可发出，不降级决定文件）；「不限 TTL」指重批本身不限被拒后多久提出，新审批单仍有自己的 `expires_at`，`consumed` 也仍是阻断终态（同参再调不开单、不发送）。
- 全过程进 journal：`approval_opened` / `approval_approved` / `approval_rejected` / `approval_expired` / `approval_consumed`。

### 5.4 降级：无 elicitation 时用带外决定文件

客户端不支持 form elicitation 时（探测为假，或调用抛异常），W1 / W2 按下降级（owner 12-30 已定，照默认）；W3 不降级，直接拒绝（5.5、Q9）：

1. 任务进入 `pending_approval`，返回 `status=awaiting_approval`，带 `approval_id`、脱敏摘要、`expires_at` 和决定方法（示例见附录 B）。
2. 由本人在磁盘上写 `approvals/<approval_id>.decision`，内容是 `APPROVE` 或 `REJECT`。文件 mtime 必须晚于 `opened_at`，提前放好的文件不算数。
3. ticker 每 2 秒看一眼，不调网关：`APPROVE` → 审批单 `approved`、任务 `ready`；`REJECT` → `rejected`。
4. 模型调 `wop_job(job_id, proceed=true)` 才发出写请求，发送前校验审批单为 `approved`、未过期、MAC 一致。

为什么用文件而不是让模型转述「用户说同意」：模型转述不是证据。文件需要本机写权限，模型有 shell 时同样能写，所以它只是抬高门槛，不是安全边界（5.6）。

### 5.5 策略矩阵

| 级别 | 客户端支持 form elicitation | 不支持 |
|---|---|---|
| W0 | 直接执行 | 直接执行 |
| W1 / W2 | 一次 elicitation → 发送 | 暂停 + 决定文件 → `proceed=true` 发送 |
| W3 | elicitation + MAC 绑定 + 5 分钟 TTL | **拒绝**（owner 12-30 已定）：`status=blocked`，提示改用支持 elicitation 的客户端，或由人走平台控制台 |

W3 在无 elicitation 客户端上是否放开到决定文件，owner 已于 12-30 裁决：拒绝，不放开到决定文件（Q9）。理由是代发一旦受理不可撤回（T38）。

### 5.6 诚实边界、加固选项与不可绕过

**设计能保证的**（实现期写成不变量测试）：

1. 没有一张落盘、状态为 `approved`、未过期、且 `request_mac` 与待发请求一致的审批单，就不发任何 W1–W3 写请求。
2. 审批的每次状态变化都在 journal 里，可按 `job_id` 下钻。
3. 审批后参数不可变。
4. 分级表集中一处；没有 `skip_approval`、`yes` 之类入参，没有环境变量开关。将来若有 `wop_batch` 或脚本入口，走同一个发送函数，因此是同一个拦截器（S8）。

**不能保证的**（残留风险，如实列出）：

- elicitation 不一定是人点的。SDK 2.2.0 的 docstring 写明：If the client is an agent, it might decide how to handle the elicitation -- either by asking the user or automatically generating a response。客户端把弹窗交给模型自答时，主通道退化成「模型问模型」。
- 决定文件需要本机写权限；与 MCP 服务同用户运行、且有文件写权限的模型可以自己写。
- `wop_call_api` 是底层逃生口，不经过这套拦截器（契约冻结，§1.1）：不拦截，返回网关原文字节不变；但会写一条脱敏流水到本地 Record System（只留痕，owner 12-30 已定）。留痕不等于拦住，这仍是已知缺口，见 Q1、Q5。

**加固选项**（都能做，都有代价，列为备选而非默认）：

| 选项 | 挡住什么 | 挡不住什么 / 代价 |
|---|---|---|
| 审批口令：本人在 0600 文件里放一段口令，elicitation 要求原样输入 | 模型自答 elicitation | 有文件读权限的模型；每次操作多一步 |
| `ctx.elicit_url`：SDK 原生带外通道，指向本机一次性回环页面 | 同上，且体验最接近本人操作 | 需客户端支持 `ElicitationCapability.url`；要起本地 HTTP |
| 客户端侧工具权限钩子（如 PreToolUse） | 不依赖服务端实现 | 配置在客户端，服务端无法验证 |
| W3 双因子：elicitation 与决定文件都要 | 单一通道被绕过 | 每笔代发两步 |

## 6. 长任务托管：扛得住进程退出

托管的对象是「已受理但还没结束」的任务：代发批次在渠道侧处理、个人在做活体或签署、平台在审核子商户。模型不该为这些事轮询（尺子 4），而 stdio 进程随时可能被客户端关掉，所以状态只能放磁盘，进程内只留一个随时可以重建的调度器。

### 6.1 状态机（含「等人」三态）

```
pending_approval ──approved──▶ ready ──落 request_prepared──▶ unknown ──┬── 受理/进行中 ──▶ running
       │                                                                 ├── 等个人操作 ──▶ waiting_human
       │                                                                 └── 等平台审核 ──▶ waiting_review
       └── rejected / expired
running ──▶ succeeded / partial_failed / failed
waiting_human ──▶ running / cancelled / expired
waiting_review ──▶ succeeded / failed / expired
unknown ──对账──▶ running / ready（确认未受理）/ expired
```

| 状态 | 含义 | 典型时长 | 是否轮询 |
|---|---|---|---|
| `pending_approval` | 等本机用户审批（5.4） | 分钟级 | 否，只看决定文件 |
| `ready` | 已批准、未发送，等 `proceed=true` | — | 否 |
| `unknown` | 请求可能已发出，结果未知 | 秒级 | 下次 tick 对账 |
| `running` | 平台已受理，处理中 | 分钟级 | 是，退避轮询 |
| `waiting_human` | 等个人完成活体或签署 | 小时到天 | 是，30 分钟一次 |
| `waiting_review` | 等平台审核 | 天级 | 是，30 分钟一次 |
| `succeeded` / `partial_failed` / `failed` | 终态：成功 / 部分成功 / 失败 | — | 否 |
| `rejected` / `cancelled` / `expired` | 终态：被拒 / 被撤销 / 超时放弃 | — | 否 |

「等人」拆成三种状态而不是一个 `waiting`（T31）：三者等的对象不同（本机用户、C 端个人、平台审核员），轮询频率、超时和提醒文案都不同。合成一个就得靠额外字段区分，不如让状态本身说话。

### 6.2 提交协议：先落盘，再发送

一次写请求的固定顺序：

1. 持锁：向 journal 追加 `request_prepared`（`api_path`、`idempotency_key`、`request_mac`、脱敏后的请求）并 `fsync`。
2. 写 `job.json` 为 `unknown`，`fsync`。
3. 放锁，发 HTTP。
4. 写 `response_received` 或 `request_failed`，按结果推进状态。

第 2 步置为 `unknown` 而不是 `sending`：崩溃可能发生在发送前，也可能发生在发送后、记账前，恢复时无法区分，所以一律按「可能已发出」处理，交给对账判定（T5）。顺序与 §4.2 的提交顺序是同一个函数。

### 6.3 各域推进规则

| 域 | 受理 | 轮询与判定 | 终态与超时 |
|---|---|---|---|
| 代发 `payment/apply` | HTTP 200 且 `acceptStatus=01` → `running` | `payment/query`：没有 `01` 且 `failCount=0` → `succeeded`；没有 `01` 且 `failCount>0` → 有成功明细则 `partial_failed`，否则 `failed`；`03`（已退回）计入提醒 | `running` 最长 6 小时 → `expired` 并推事件 |
| 签约 `sign/create` | 拿到 `userId` → `waiting_human` | `sign/query`：`signStatus` `10→20`、`→30`、`→40` | `30` → `succeeded`；`40` → `cancelled`；7 天 → `expired` |
| 子商户 `sub-mch/apply` | 拿到 `subMchId` → `waiting_review` | `sub-mch/query`：`auditStatus=30` → `failed`（带 `pendingReason`）；`=40` 且 `effective=true` → `succeeded`；`=40` 但未生效继续等 | 14 天 → `expired` |

未受理的三类去向：网关拒绝（4xx + `OP_GW_*`）→ `failed(gateway_rejected)`；HTTP 200 但业务失败（如 `payment/apply` 返回 `details[].field/message`）→ `failed(business_rejected)`，原样带字段级错误；超时、5xx、`OP_GW_1037` → `unknown`，走 6.4。成功码字面量与 `batchStatus` 取值在实现期从公开文档逐字核对（Q11）。

### 6.4 结果未知与对账

`unknown` 的处理只有一条路径：查，不要猜，更不要换新幂等键重发。

| 对账结果 | 处置 |
|---|---|
| 查到了（如 `payment/query` 返回该 `batchNo`） | 采纳为 `running` |
| 明确查无此批次 | 视为未受理：用**同一幂等键、同一 `batchNo`** 重试，至多 1 次；超出审批 TTL 则先重批 |
| 得不出结论（查询超时、模糊码） | 按退避重查，直到任务 TTL → `expired`，推事件 `job.unknown`，`attention` 记一条 |

- `OP_GW_1037`（幂等冲突）：同一键重发会返回首次结果，属可自愈；重试后仍在 → 事件 `idempotency.conflict`。
- **恢复触发点**（T25）：进程启动时一次；ticker 每 2 秒扫 HEAD，同时最多 3 个任务在轮询；显式 `wop_resume`（至多 3 个任务、每个至多 5 秒）；`wop_job(view="summary")`。普通工具调用不做内联对账，一次试算不该去等别人的轮询。
- **启动时的尾部修复**：扫最新 journal 分片末尾 256 KiB，找没有配对结果的写 `request_prepared`，把对应任务置为 `unknown` 并记 `journal_repaired`。
- `ready` 状态的任务重启后不会被自动发送，只等 `proceed=true`（T33）。
- 不依赖 MCP tasks：已核对 SDK 2.2.0 的 `mcp` 与 `mcp_types` 包内没有 `tasks/*` 处理器。进程退出即停，靠磁盘状态加懒恢复。

### 6.5 退避、超时与并发

| 参数 | 取值（起点，实现期校准，T23） |
|---|---|
| `running` 轮询间隔 | 5 秒起，每次 ×2，封顶 300 秒；抖动在 `[delay/2, delay]` 内均匀取 |
| `waiting_human` / `waiting_review` 轮询间隔 | 30 分钟（T14） |
| 读请求超时 | 5 秒；写请求沿用 `WOP_HTTP_TIMEOUT`（默认 15 秒） |
| 任务 TTL | `running` 6 小时；`waiting_human` 7 天；`waiting_review` 14 天 |
| 审批 TTL | W1/W2 10 分钟；W3 5 分钟 |
| 轮询租约 | `lease.until = now + max(60 秒, 间隔 × 2)`；过期可被另一进程接管（§4.2、T24） |

重试分类：

| 情形 | 读请求 | 写请求 |
|---|---|---|
| 网络错误、5xx、429 | 退避重试，遵循 `Retry-After` | → `unknown`（6.4） |
| 4xx + `OP_GW_*` | 终态，提醒 R5 / R7 | 终态 `failed(gateway_rejected)` |
| HTTP 200 + 非 `OP_GW_` 业务码 | 按域规则 | `failed(business_rejected)` 或按域规则 |

### 6.6 查询入口汇总

`job_id` 是唯一的查询键，五种视图都在 `wop_job`（§3.2）：`summary`（状态与下一步）、`details`（逐笔明细，脱敏）、`receipt`（回单，取自 `receipt/query`）、`action_link`（现取活体或签署链接，不落盘）、`raw`（按 `cursor`、`limit` 读 journal 原始行，≤50 行、≤8 KiB，§4.7）。回放是只读的，没有任何视图会重发请求（T36）。

## 7. 事件模型：推送代替轮询

### 7.1 通道的边界与三层设计

stdio 传输下服务端不能强塞一条消息给模型：工具结果只能作为某次调用的返回出现，通知类消息（logging、`resources/updated`）是否转给模型由客户端决定。所以「推」只能是：**正常流水 0 token，异常时借下一次工具返回带出去**。

| 层 | 机制 | token 成本 | 可靠性 | 定位 |
|---|---|---|---|---|
| a | 正常流水由工具内部消化，返回里没有 `events` 键 | 0 | — | 主路径 |
| b | 事件先写 `inbox/events.jsonl`，下一次新意图工具返回时在末尾带出（piggyback） | 异常时每条 ≈150 token | 落盘，不丢 | 主通道 |
| c | 主动通道：MCP logging（`ctx.log`）、`notifications/resources/updated`（`wop://head`、`wop://events/pending`）、`subscriptions/listen` | 取决于客户端 | 不保证 | 尽力而为，可选 |

- b 只挂新意图工具，不挂既有 5 工具（T9）：`wop_call_api` 返回网关原始 JSON 字符串，文档类工具返回 markdown 原文，在末尾拼接会破坏调用方的解析。逃生口的留痕流水不产生事件，被网关拒绝时同样不推（只留痕，不发事件，§4.4）。
- c 不可依赖的依据：SDK 2.2.0 `mcp/server/subscriptions.py` 的说明是 Delivery is fire-and-forget with no replay: a dropped stream is not resumable - clients re-listen and refetch。所以 c 只负责提示「有更新」，数据仍以收件箱为准。是否实现见 Q15。

### 7.2 事件格式：因果自包含

每条事件固定九个字段，模型不看上下文也能决定下一步：

```json
{"event_id":"evt_job_7f3a.1","occurred_at":"2026-12-30T08:12:00Z","severity":"warn","kind":"job.settled","what":"代发批次 B… 结束：30 笔中 29 笔成功、1 笔失败（merchantOrderNo M…07，tradeStatus 02）。","why":"渠道返回失败，字段级原因未知；trace_id 见 evidence。","evidence":{"journal":"journal/000421.jsonl","seq_range":[431,433],"line_range":[11,13],"trace_id":"…"},"suggested_next_action":"wop_job(job_id=\"job_7f3a\", view=\"details\") 查看失败明细后重提。","related_job_or_task_id":"job_7f3a"}
```

| 字段 | 规则 |
|---|---|
| `event_id` | 确定性：`evt_<job_id>.<序号>`，用于去重 |
| `occurred_at` | ISO 8601 UTC |
| `severity` | `info` / `warn` / `error` |
| `kind` | `job.settled`、`job.failed`、`job.state_flipped`、`human.action_required`、`approval.expired`、`gateway.rejected`、`idempotency.conflict`、`job.unknown`、`poll.exhausted` |
| `what` | 一句话说清谁、从什么变成什么，含实体键与前后值 |
| `why` | 可核实的原因；查不到就写「原因未知」并给 `trace_id`，不猜 |
| `evidence` | `{journal, seq_range, line_range, trace_id}`，指向原始流水，不含敏感原文 |
| `suggested_next_action` | 可直接执行的工具调用，带参数 |
| `related_job_or_task_id` | 所属 `job_id` |

每条 ≤300 字符（约 150 token）。`evidence` 的意义是让模型和用户能从一句结论下钻到原始流水，而不是去信一句总结。

### 7.3 触发条件：翻转白名单

只在状态翻转和异常时产生事件，白名单之外一律不产生：

| 域 | 推 | 不推 |
|---|---|---|
| 代发 | 批次首次出现非 `01` 的明细；`failCount` 从 0 变为大于 0；批次到达终态；成功后出现 `03`（已退回） | 仍是 `01`；`successCount` 逐步增加 |
| 签约 | `signStatus` `10→20`、`→30`、`→40` | 链接内容变化 |
| 子商户 | `auditStatus` `20`/`25` → `30`、→ `40`；`effective` `false→true` | `20→25` |
| 审批与系统 | 审批过期；`OP_GW_1037` 未自愈；TTL 或重试耗尽；`job.unknown` | 审批创建（已在本次返回里内联为 `reminder`）；自愈的 `OP_GW_1037` |

「首次出现非 `01` 的明细」与「`failCount` 0→>0」若在同一轮询里同时发生，合并为一条。

**I7 模糊码的处理**：`OP_GW_1022`、`OP_GW_2005` 属于 SM2 签名链（§1.4），本仓走 Bearer Token 链，正常不会收到。若收到，按 `wop-skills` 的纪律办：事件里不猜根因，`what` 只陈述「网关返回了哪个码」，`why` 写「I7 模糊码，需平台侧按 traceId 查 WARN 日志」，`suggested_next_action` 只给排查动作（带 `traceId` 联系平台，按 `wop-troubleshoot` 的分流表核对凭据与权限）。提醒 R7 同理。

### 7.4 去重、交付确认，以及提醒与事件的分工

- **去重指纹** = `(kind, job_id, 目标状态)`。未送达的同指纹事件合并（`count++`、刷新 `last_occurred_at`）；已送达的同指纹 1 小时内不再推，除非 `severity` 升级。
- **交付语义**（T8）：deliver-once。事件被放进某次工具返回就写 `event_delivered`，视为已送达。进程若恰好崩溃在「返回已发出、`event_delivered` 未落盘」之间，可能重投一次，模型按 `event_id` 去重。不做显式 ACK 工具。
- 没有工具调用就没有交付。所以 `wop_resume` 是会话开局入口（T18）；服务端静态 `instructions` 里写一句「开始工作前先调 `wop_resume`」作为补充（T39）。
- **提醒与事件各管一段**：`reminder`（§3.7）针对「当前这次操作该注意什么」，由规则触发，按 `(规则, 实体键)` 去重、24 小时；事件针对「你不在场时发生的翻转」，按指纹去重、交付即确认。同一事实两边都命中时，本次返回以 `reminder` 为准，并从收件箱丢弃对应事件，不让同一句话出现两遍（T42）。

### 7.5 piggyback 排空

- 每次返回至多 5 条（T35）：先按 `severity` 降序，再按时间升序。
- 超出部分留在收件箱，返回里给 `pending_event_count` 和一句提示：调 `wop_resume` 取余下的。
- 位置固定：先业务结果，`events` 在其后，`reminder` 永远最后（§3.6），模型可以在同一位置找到事件。
- 收件箱上限 1,000 条，溢出时丢最旧的 `info` 并计数；`warn`、`error` 不丢。

### 7.6 备选通道对比

| 方案 | 能否保证到达模型 | 成本 | 结论 |
|---|---|---|---|
| 每次工具返回都带全量在途状态 | 能 | 每次多 0.3–1k token，等于常态噪声 | 不用：违背尺子 4 |
| piggyback（本方案） | 有工具调用就能 | 仅异常时付费 | 主通道 |
| 独立的 `wop_events` 工具 | 需模型主动轮询 | 把轮询还给模型 | 不用 |
| MCP logging、`resources/updated` | 取决于客户端 | 低 | 仅作提示，可选 |
| MCP tasks（服务端主动回报进度） | — | — | SDK 2.2.0 没有这项能力（Q12） |


## 8. token 预算对比

口径：schema 体量是实测值，取 `list_tools` 响应里每个工具 `inputSchema` 与 `description` 的紧凑 JSON 字符数，脚本可复跑；token 按中英混排约 0.5 token/字符折算，区间 0.4–0.6（T40）。任务级数字是估算，假设列在表后，实现期用 mock 网关 E2E 的实际往返回填。

### 8.1 schema 常态开销（每轮请求都要带）

| 方案 | 工具数 | 字符（实测） | ≈token |
|---|---|---|---|
| 现状：既有 5 工具 | 5 | 3,948 | 2.0k |
| 全量：既有 5 原样 + 新增 5 | 10 | 8,433 | 4.2k |
| 精简后：既有 5 精简描述 + 新增 5 | 10 | 6,861 | 3.4k |

新增 5 工具合计 4,485 字符，其中描述只占 395 字符（`wop_resume` 65、`wop_disburse` 95、`wop_start_signing` 72、`wop_onboard_submerchant` 60、`wop_job` 103），大头是入参 schema。既有 5 工具精简描述后从 3,948 降到 2,376 字符。如果仍嫌大，实测可以裁到 7 个工具（新增 5 加两个文档工具，5,381 或 5,330 字符，约 2.7k token），代价是去掉逃生口或密钥工具，这一点留给 MR6 评审时定。

### 8.2 任务级：一次代发（试算 → 提交 → 结算 → 回单）

| 路径 | 构成（估算） | 合计 | 轮询次数 |
|---|---|---|---|
| ① 裸 `wop_call_api` 自编排 | 探路：`wop_overview` 约 1.3k + 4 次 `wop_api_detail` 约 4.2k；编排：两份请求体约 1.2k；响应约 1.1k；轮询 10–40 次，每次约 1.0k；回单约 1k | 约 19k–52k | 10–40 |
| ② 装壳后正常路径 | `wop_resume` 约 0.8k + 试算约 0.7k + 审批与提交约 0.5k + 结算事件约 0.3k + 回单约 0.4k | 约 2.7k | 0 |
| ②′ 装壳后异常路径 | 在 ② 之上，每次事故多 1 条自包含事件和 1 次处置调用 | 约 +1.3k | 0 |

假设：30 人明细；结算用时 5–20 分钟，轮询间隔 30 秒；只计工具往返的增量，不含系统提示与 schema 常态开销。① 里 4 次 `wop_api_detail` 指单个接口文档 1.3–2.8k 字符实测值的合计；如果模型改去拉 `llms-full.txt`（约 181 KB）探路，另加约 90k token。

结论：常态开销每轮多约 1.4k–2.2k token，换每次任务省约 16k–49k。一个会话里至少跑一次写任务才划算；只读不写的会话是净增。

## 9. 分期 MR 计划

原则：每期只做一层，可独立验收、可独立回滚。非测试代码目标 ≤800 行、硬上限 1000 行，预估值再加 20% 余量后仍须 ≤1000。测试代码预计是非测试代码的 1.5–2.5 倍，单独计，不占这个额度。顺序是硬依赖。

| 期 | draft PR 标题 | 目标与交付物 | 非测试行数（估 / +20%） | E2E 演示 |
|---|---|---|---|---|
| MR1 | `feat(mcp): add record system foundation` | 记录根与账户分桶、原子写与提交顺序、journal 与分片、HEAD、脱敏表、保留清理、只读资源 `wop://head`、`wop_call_api` 留痕（只留痕不拦截，T20） | 约 450 / 540 | ④ 与 T20 断言（函数级） |
| MR2 | `feat(mcp): add approval subsystem` | 分级表、审批单与 `request_mac`、elicitation 主通道、决定文件降级、TTL、统一发送函数与拦截器 | 约 360 / 432 | ③（函数级，用测试专用写工具） |
| MR3 | `feat(mcp): add job engine and event inbox` | 状态机、提交协议、ticker 与租约、对账与尾部修复、退避、收件箱与 piggyback、`wop_resume`、`wop_job`、提醒框架 | 约 680 / 816 | ①②④（引擎级） |
| MR4 | `feat(mcp): add disburse and sub-merchant tools` | `wop_disburse`、`wop_onboard_submerchant`、授权预检、代发与子商户推进规则、提醒 R1/R4–R8 | 约 620 / 744 | ①②③④ 全链路 |
| MR5 | `feat(mcp): add signing tool` | `wop_start_signing`、`waiting_human` 低频跟踪、提醒 R2/R3、`action_link` 视图 | 约 420 / 504 | ③ 全链路复验 |
| MR6（可选） | `feat(mcp): slim tool descriptions and add batch` | 既有 5 工具描述精简（签名与返回不变）、`wop_batch` | 约 320 / 384 | schema 体量脚本比对 |

依赖顺序：MR1 → MR2 → MR3 → MR4 → MR5 → MR6。MR4 与 MR5 都只依赖 MR3，可以并行开发、串行合入。每期是否先合入 main 再开下一期见 Q17。

### 9.1 每期共同的测试策略

- **先行失败清单**（写代码前落盘），必须覆盖四类：
  - 输入边界：空明细、超长字符串、非法枚举、明细条数上限。
  - 信任边界：Token 不合规、记录目录权限过宽、提前放好的决定文件、审批后参数被改。
  - 并发：两个进程抢同一个任务、同 `batchNo` 提交两次。
  - 数据丢失路径：提交协议每一步之后杀进程再重启，断言不重复写、已受理的任务不丢。
- **转绿逐条**：一条失败用例对应一个实现切片，不批量实现后统验。
- **安全类用例带金丝雀**：mock 网关返回含假私钥、假身份证号的响应；先断言 mock 端点确实被命中、响应里确有这些值，再断言磁盘上的 journal、HEAD 和返回文本里都没有原值。只断言后者，分不清「真挡住」和「根本没走到」。
- **mock 网关**：进程内起的本地 HTTP 服务，按路径返回固定 JSON，可编排「第 N 次查询返回失败明细」这类剧本，并记录每个端点的命中次数。
- **E2E 从真实入口驱动**：经 stdio 启动真实的 `MCPServer`，用 SDK 的 stdio 客户端会话调用工具；时间、随机数、`job_id` 全部注入；输出与 golden file 字节比对，另给确定性退出码。
- **覆盖率**：沿用 pre-push 门禁 `uv run pytest --cov=wop_mcp --cov-fail-under=95 -q`，按全包计。

### 9.2 四个 mock 网关 E2E 演示的验收断言

| 演示 | 剧本 | 断言 |
|---|---|---|
| ① 正常流水 0 额外事件 | 代发受理，随后查询全部 `00` | 受理返回与之后两次 `wop_job` 返回里都没有 `events` 键；`inbox/events.jsonl` 为 0 行；mock 写端点命中 1 次 |
| ② 异常推送 1 条自包含事件 | 查询第 2 次返回 1 笔 `02` | 下一次返回的 `events` 恰好 1 条、九个字段齐全；按 `evidence.seq_range` 读出的 journal 行与事件一致，且不含身份证、手机号原值；同一翻转再查不重复推 |
| ③ 敏感操作停在审批 | 客户端不支持 elicitation，调 W1 写 `wop_onboard_submerchant`，再调 W3 写 `wop_disburse(submit=True)` | W1：mock 写端点命中 0 次；journal 有 `approval_opened`（金丝雀，证明请求走到了拦截点）；返回 `status=awaiting_approval`；写入 `APPROVE` 决定文件后 `wop_job(proceed=True)` 使写端点命中 1 次；审批后改参数再 `proceed` 被拒。W3（owner 12-30 已定，Q9）：返回 `status=blocked`，不开审批单，写端点仍为 0 次 |
| ④ HEAD 快照可下钻原始流水 | 跑完 ①② 之后 | `HEAD.json` 里 `recent_done` 的 `evidence_seq` 在磁盘上都存在；`wop_job(view="raw", cursor=…)` 返回的 `seq` 连续，行号与 journal 文件一致 |

### 9.3 每期的验收 Proof

| 项 | 要求 |
|---|---|
| 修前红 / 修后绿 | 该期的先行失败清单在实现前全红、实现后全绿，PR 描述贴清单和两次运行输出 |
| 既有 5 工具 | 基线 `133 passed` 保持全绿；这 5 个函数的签名、返回类型在 diff 中零改动；函数体只有 `wop_call_api` 在 MR1 增加留痕（Q5），其余零改动（MR6 只动 docstring） |
| 执行数 | PR 描述贴 `N passed` 与覆盖率：基线 `133 passed` / `97.09%`，只增不减 |
| 范围 | `git diff --stat` 只含该期清单内的文件 |
| 演示 | 该期对应的 E2E 演示命令可重跑，golden 比对通过 |

基线实测口径：分支 `feat/item233-tool-layer-design` 在未改动任何 `.py` 的情况下跑 pre-push 同一条命令的结果（见本设计稿所在 PR 的描述）。

## 10. 问题清单与 owner 裁决

「默认做法」列是设计时给出的默认。owner 已于 2026-12-30 裁决全部 17 项，见末列：Q5 改判为接入留痕——`wop_call_api` 只写一条脱敏流水到本地 Record System，不审批、不托管、不发事件，返回网关原文字节不变；Q9 维持拒绝；其余 15 项照默认，标注「实现期」的两项按默认在实现期核对。

| 编号 | 问题 | 默认做法 | 裁决（owner 12-30） |
|---|---|---|---|
| Q1 | 是否允许在 `wop_call_api` 内部接入审批拦截（行为变化，签名与返回类型不变） | 不改；把「资金类写可经逃生口绕过审批」写进工具描述与 README | 不拦截，照默认 |
| Q2 | 既有 5 工具的描述精简是否启用 | 不改；MR6 评审通过后再启用 | 照默认 |
| Q3 | `wop_run_script`（受限脚本）是否立项；`wop_batch` 是否做 | 都不做为必做项；`wop_batch` 留在可选 MR6，`wop_run_script` 不做 | 照默认 |
| Q4 | 长尾敏感写（`sub-mch/withdraw`、物流下单与撤销等）是否装壳 | 一期走逃生口并标注；二期按场景依据逐个装壳 | 照默认 |
| Q5 | 既有 `wop_call_api` 是否接入留痕（内部记一条脱敏流水，返回不变） | 不接入；返回保持网关原文 | **改判**：接入留痕——只写一条脱敏流水到本地 Record System，不审批、不托管、不发事件，返回网关原文字节不变（§4.4、T20） |
| Q6 | 记录原文是否加密存储 | 不加密：0700/0600 加脱敏；需要时另立设计 | 照默认（不加密） |
| Q7 | 记录保留期的默认值；是否自动清理 | 默认 30 天，启动对账时自动清理；`.salt` 不删 | 照默认 |
| Q8 | `transaction/query` 是否进 `wop_job(view="statement")` | 一期不做 | 照默认 |
| Q9 | W3 资金类在无 elicitation 客户端上，拒绝还是降级到决定文件 | 拒绝 | **拒绝**，照默认 |
| Q10 | 物流二期的范围与优先子场景 | 不排期，等场景依据 | 照默认 |
| Q11 | 各域成功码字面量、`batchStatus` 取值、代发典型结算时长（用于校准退避与 TTL） | 实现期从公开文档逐字核对，用 mock 网关校准（实现期） | 照默认（实现期核对） |
| Q12 | 是否跟进 MCP tasks；是否提供 Streamable HTTP 常驻传输 | 不依赖 tasks；一期只做 stdio | 照默认 |
| Q13 | `action_link` 与回单 `voucher` 的回显策略：显式索取还是默认返回 | 显式索取（`wop_job(view="action_link")`、`view="receipt"`） | 照默认 |
| Q14 | 大批量明细的入参方式：逐条传还是文件 | 一期逐条传；超过多少条需要文件方式实现期再定（实现期） | 照默认（实现期再定） |
| Q15 | 主动通道（logging、`resources/updated`）是否实现 | 不实现，只保留 piggyback | 照默认 |
| Q16 | 多账户是否共享记录根；`acct` 派生方式是否合适 | 共享根、按凭证分桶 | 照默认 |
| Q17 | 每期是否先合入 main 再开下一期 | 串行合入 | 照默认 |

## 附录 A. taste & design decisions 清单（含考虑过的备选）

以下是设计过程中遇到、owner 指令里没有写到的取舍。每条给出决定、理由，以及考虑过的其他方案和放弃原因。编号在前文被引用。

| 编号 | 决定 | 理由 | 考虑过的备选与放弃原因 |
|---|---|---|---|
| T1 | 记录根放 `~/.wop-mcp/records` | 任务跨项目目录、与启动位置无关，不污染仓库 | 当前目录（与 `./keys` 一致）：每个项目各一份，HEAD 失去全局视野，还容易被提交进仓库；系统临时目录：会被清理 |
| T2 | 账户分桶按「网关地址 + Token」的 HMAC | Token 是本仓唯一的凭据身份；盐放记录根，目录名不泄露 Token | 按 `entpId`：调用前不一定知道，且一个 Token 可对应多个企业；Token 的无盐哈希：可被离线比对；不分桶：多账户共用一份 HEAD，会串 |
| T3 | 全局 HEAD 加每任务 `job.json` 两层 | 开局要一份小而全的快照，下钻要单个任务的完整状态；两层各自原子替换 | 只有 HEAD：任务一多文件膨胀，每次轮询都要重写；只有 `job.json`：`wop_resume` 得读几十个文件才能汇总 |
| T4 | journal 用递增 `seq`，8 MiB 分片轮转 | `seq` 是稳定的证据坐标，追加写最便宜 | SQLite：查询更强，但多一层依赖，「直接 `grep` 原始流水」的透明度没了；单文件不轮转：无限增长 |
| T5 | 发送前先把任务置为 `unknown` | 崩溃点无法区分「发送前」与「发送后」，按可能已发出处理最安全 | 先发送后落盘（ADR 0001 现状）：崩溃后没有任何记录；置为 `sending`：恢复时还得猜 |
| T6 | 网关幂等键确定性派生 `wopmcp.<job_id>.<step>` | 重试必然得到同一个键，不依赖进程内存 | 沿用 `uuid4().hex`：只落值不派生，重试换新键，可能重复写；直接用 `batchNo`：不是每个写接口都有业务幂等键，长度与字符集也不受控 |
| T7 | 读请求不带 `Idempotency-Key` | 网关只对写要求，带上没有收益 | 读写都带：多此一举，且与 `wop_call_api` 现状不一致 |
| T8 | 事件交付取 deliver-once 加指纹合并，不做显式 ACK | stdio 下返回即送达；崩溃重投窗口极窄，`event_id` 足以去重 | at-least-once 加 `wop_ack`：更严格，但每条事件多一轮调用；只存不推：回到轮询 |
| T9 | piggyback 只挂新意图工具 | 既有返回是对外契约 | 在 `wop_call_api` 返回里追加：破坏调用方的 `json.loads`；只在 `wop_resume` 里排空：排空机会太少 |
| T10 | `wop_disburse` 一个工具加 `submit` 开关，默认 False | 两步入参完全相同，拆开模型要把明细发两遍，还容易两边不一致 | 拆成试算与提交两个工具：多一个工具、多一份入参；只做一步提交：失去「先看实发金额再决定」 |
| T11 | `totalCount`、`totalAmt` 由工具按明细计算 | 它们是明细的派生值，模型手算会错 | 让模型同时传、不一致就报错：多两个必填参数，只增加出错面 |
| T12 | 字段映射在工具内部完成 | 同一批人在两个接口里字段名不同，是后端历史，不该让模型知道 | 入参直接用某一侧的名字：另一侧仍要映射，两套名字并存更乱 |
| T13 | elicitation 返回 `cancel` 时保持 `pending` | 关掉对话框不等于拒绝 | 当作拒绝：一次误关就得全部重来；当作同意：不可接受 |
| T14 | `waiting_human` 用 30 分钟低频轮询 | 活体与签署以分钟到小时计 | 不轮询：模型会自己去轮询；1–5 分钟高频：绝大多数用不上，白耗请求 |
| T15 | 活体、签署与回单链接不落盘，用的时候现取 | 链接是带签名的凭证，落盘多一处泄露面；`sign/query` 可重新获取 | 落盘并脱敏 query：丢了签名就没法直接用；加密落盘：见 Q6，一期不做 |
| T16 | 姓名脱敏取「姓加 `*` 加指纹」 | 人能对上号，模型读不走整份名单 | 完全替换为哈希：用户看不懂；保留全名：姓名加证件号后四位已足够定位一个人 |
| T17 | 新工具返回紧凑 JSON 文本 | 解析稳定、键序固定、省 token，与 `wop_call_api` 风格一致 | dict 返回：键序与紧凑度不受控；markdown：解析靠正则 |
| T18 | 开局入口做成工具 `wop_resume` | 工具调用是模型最可靠的触发点，还能顺手排空事件 | 只读资源 `wop://head`：模型不一定主动读；靠 `instructions`：静态文本，带不出当前状态 |
| T19 | 物流放二期 | 30 个接口、下单入参 25 个以上，还与地址簿接口联动，缺少高频场景依据 | 一期给 `order/create` 做一个壳：场景依据不足，等于凭猜测造工具 |
| T20 | 长尾敏感写一期走逃生口；逃生口只留痕不拦截（owner 12-30 已定，Q1、Q5） | 契约冻结，签名与返回不能改；装壳要等场景依据。验收：`wop_call_api` 返回逐字节不变、不弹审批，且一次调用恰好落一组配对的脱敏流水（请求前 `request_prepared` + 返回后 `response_received` / `request_failed`），不含 Token | 在 `wop_call_api` 内部加审批拦截：改了行为，owner 已否决（Q1）；完全不接入记录：出了事查不到发过什么（Q5 的原默认，已改判） |
| T21 | 授权预检做成软门禁 | `/app/capabilities` 反映的是应用授权，粒度未必到单个接口，硬拦可能误拦 | 不预检：等到 `OP_GW_1003` 才发现，白走一轮审批；硬门禁：误拦的代价高 |
| T22 | 不做 Python 沙箱，先做声明式 `wop_batch` | 执行模型写的代码等于开一个任意写入口；只读白名单的声明式编排够用 | `wop_run_script(code)`：见 Q3 |
| T23 | 退避 5 秒起、每次 ×2、封顶 300 秒 | 代发通常分钟级出结果，封顶 300 秒不至于耗尽 6 小时窗口 | 每次 ×1.5、封顶 60 秒：重试次数更多，对网关压力大；封顶 10 分钟：出结果后要等很久才被发现 |
| T24 | 账户级 flock 加轮询租约，不做常驻守护进程 | MCP 进程的生命周期由客户端控制，多进程共享目录时只需要互斥与去重 | 独立 daemon：多一个要安装、要看护的进程；每任务一把锁：文件句柄随任务数增长 |
| T25 | 对账只在启动、ticker、显式 `wop_resume` 与 `wop_job` 时做 | 普通调用不该为别人的任务等待 | 每次工具调用前都对账：一次试算也要等 5 秒超时 |
| T26 | 新增 5 个工具，回单、链接、原始流水收进 `wop_job` 的视图 | 查询键只有 `job_id`，入口越少越不容易选错，schema 常态开销也更小 | 每个视图一个工具：工具数翻倍 |
| T27 | 分 5 个必做 MR 加 1 个可选 MR | 每期非测试行数 ≤1000 且能独立验收；记录、审批、引擎、意图工具是线性依赖 | 按「存」「做推」切 2 期：引擎那期超 1000 行；按工具切 9 期：前几期无法独立演示 |
| T28 | 目录 0700、文件 0600，权限过宽时拒绝工作 | 记录里有业务标识，宽松权限常见于从别处拷来的目录 | 只警告不拒绝：警告会被忽略；自动 chmod：悄悄改了用户的目录设置 |
| T29 | 提醒按 `(规则, 实体键)` 去重，24 小时 | 同一条提醒反复出现就成了噪声，模型会学会忽略 | 不去重：每次查询都提醒；永久去重：隔天换个会话就该再提醒一次 |
| T30 | 入参用 snake_case，保留后端的词根（`entp_id`、`proj_no`、`batch_no`） | Python 侧风格一致，词根不变，模型看文档就能对上 | 照搬驼峰：与 Python 工具惯例冲突；换成业务化名字：与文档和报错信息对不上 |
| T31 | 「等人」拆成 `pending_approval`、`waiting_human`、`waiting_review` | 等的对象、频率、超时、文案都不同 | 一个 `waiting` 加 `reason` 字段：每个使用处都要再判断一次 |
| T32 | 审批绑定用带密钥的 HMAC | 盐本来就在，成本为零；对低熵请求（只有企业信用代码加联系人那种）不能离线枚举 | 请求体的普通 SHA-256：也足以防参数漂移，但对低熵请求可被离线构造；明文存请求：违反 §4.6 |
| T33 | 续跑必须显式 `proceed=true`，重启后不自动重放写 | 自动重放等于在没人看着的时候发写请求 | 恢复时自动续发 `ready` 任务：审批时的语境可能已经变了 |
| T34 | 审批在 TTL 内允许同 MAC 重试，受理后才关闭 | 网络抖动导致的失败重试不该再打扰用户一次 | 发送即作废：一次超时就要重批；不设 TTL：审批可以隔天被用 |
| T35 | piggyback 每次返回至多 5 条 | 异常堆积时不能让一次返回被事件淹没 | 不设上限：违背「异常才推」的初衷；上限 1 条：多个任务同时翻转时要多次往返 |
| T36 | 回放只读 | 「可回放」的价值是核对，不是重执行 | 提供 `replay=True`：等于一个不审批的写入口 |
| T37 | `sign/create` 归 W1 | 它提交身份证照片与认证回跳地址，是写操作（S7） | 免审批：违反 S7 |
| T38 | W3 在无 elicitation 客户端上拒绝（owner 12-30 已定，Q9） | 代发受理后不可撤回 | 降级到决定文件：owner 已否决 |
| T39 | 服务端 `instructions` 写一句静态提示 | 零成本补充，但它带不出当前状态，不能代替 `wop_resume` | 不写：新会话可能永远不调 `wop_resume` |
| T40 | 体量与 token 的测量口径：紧凑 JSON 字符数乘 0.5 | 可脚本复跑，不依赖具体分词器 | 用 tokenizer 实数：不同模型的 tokenizer 不同，数字不可迁移 |
| T41 | 请求原文只在内存，磁盘只留脱敏摘要与 `request_mac` | §4.6 不允许落原文；重启后用相同参数重调即可按 MAC 认领审批单 | 落盘原文：违反 §4.6；加密落盘：见 Q6 |
| T42 | 同一事实提醒与事件都命中时，以提醒为准并丢弃事件 | 不让同一句话在一次返回里出现两遍 | 以事件为准：提醒是针对当前操作的，信息更贴切；都保留：重复 |

## 附录 B. 示例

`journal/000421.jsonl` 节选（每条一行；金额与标识均为虚构，`details` 共 30 条，此处只列 1 条）：

```json
{"seq":421,"ts":"2026-12-30T08:00:00Z","type":"approval_opened","tool":"wop_disburse","job_id":"job_7f3a","step":"apply","trace_id":null,"approval_id":"apr_9c1","level":"W3","request_mac":"9f2c1a…"}
{"seq":423,"ts":"2026-12-30T08:00:04Z","type":"request_prepared","tool":"wop_disburse","job_id":"job_7f3a","step":"apply","trace_id":null,"api_path":"/staffing/open/v1/payment/apply","idempotency_key":"wopmcp.job_7f3a.apply","request_mac":"9f2c1a…","request":{"entpId":"E…","projNo":"P…","batchNo":"B…","totalCount":30,"totalAmt":30000.0,"details":[{"merchantOrderNo":"M…01","accountName":"张*#fp:3b91ad","idCard":"****1234#fp:3b91ad","accountNo":"****4567#fp:77aa0c","amt":1000.0}]}}
{"seq":425,"ts":"2026-12-30T08:00:05Z","type":"job_transition","tool":"wop_disburse","job_id":"job_7f3a","step":"apply","trace_id":"…","from":"unknown","to":"running"}
```

`wop_start_signing` 在不支持 elicitation 的客户端上的返回（W1 降级到决定文件，5.4）：

```json
{"status":"awaiting_approval","job_id":"job_9c02","data":{"approval_id":"apr_4e8b","level":"W1","summary":"POST /staffing/open/v1/sign/create，灵工 张*#fp:3b91ad，项目 P…","expires_at":"2026-12-30T08:10:00Z","how_to_decide":"由本人在记录目录的 approvals/apr_4e8b.decision 写入 APPROVE 或 REJECT"},"reminder":"审批单 10 分钟内有效；本人确认后用 wop_job(job_id=\"job_9c02\", proceed=true) 继续；改参数需重新审批。"}
```

同一客户端上调 `wop_disburse(submit=True)` 走不到审批这一步：W3 直接拒绝，返回 `status=blocked` 和换用支持 elicitation 的客户端的提示（5.5，owner 12-30 已定，Q9）。

## 附录 C. 设计自检对照

| 要求 | 落在哪一节 | 怎么验证 |
|---|---|---|
| 现状 5 工具逐个处置 | §1.1 | 逐个写明留、装壳、降级逃生口 |
| 目标工具清单与业务场景依据 | §3.2、§3.3、§3.5 | 每个工具对应真实 API 路径 |
| Record System | §4.1–§4.6 | 目录树、journal 类型表、HEAD 字段表与更新时机、脱敏规则表 |
| 事件模型 | §7 | 三层通道表、九字段表、翻转白名单 |
| 审批模型 | §5、§6.1 | 敏感清单与分级表、策略矩阵、暂停与恢复路径 |
| 长任务托管 | §6 | 状态机、提交协议、对账表、退避参数表 |
| 就地提醒 | §3.7 | 规则 R1–R8 |
| token 预算对比 | §8 | 实测 schema 体量表加任务级估算与假设 |
| 分期 MR 计划 | §9 | 六期表，含行数、依赖、测试策略、验收断言 |
| 问题清单与 owner 裁决 | §10 | Q1–Q17，各带默认做法与 owner 12-30 裁决 |
| taste & design decisions 及备选 | 附录 A | T1–T42，每条带备选与放弃原因 |
| 五把尺子 | §2 | 每把尺子对应章节与验证方式 |
