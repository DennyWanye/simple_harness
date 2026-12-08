# simple_harness SDK「Agent 运行审计导出」实施计划

**建议把“一次用户请求”作为审计根，把“每一次实际出站调用”作为采集单位。** 宿主凭 `session_id + turn_id` 就能读取整棵调用树。SDK 在已经负责执行、记账和恢复的位置保存证据，公开一个进程内只读接口，分页读取与 JSONL 导出共用同一份快照。这样能同时解决两个实际问题：聊天 Agent 可以跨回合复用 `run_id`，一个模型 invocation 也可以先后调用主模型与备用模型。

本次只读核对了本地 `main@4db430c62`。两个 SDK 版本文件及桌面 Host 钉版均为 `0.13.0.dev20260925+opt.233`。Host 钉住的 **SDK 制品源码提交**是 `40ec206c6f897cca2bcfb5d9a43a9b58144ec7e8`，要和仓库当前 HEAD 分别记录。本次未改文件、未运行测试、未发版。AIPhone 接入现状采用任务书提供的信息，未核验另一台机器的代码。[Host 制品身份](/Users/taiwan/PROJECTS/SimplaHarness/simple_harness/backend/deskpet/sdk_adapters/sdk_candidate.py:27)

## 一、现状核实

下面 `A/` 表示 `sdk/simple-harness-sdk/src/agent_orchestrator/`，`H/` 表示 `sdk/simple-harness-sdk/src/simple_harness/`。行号均对应上述 HEAD。

| 核查项 | 当前生产事实与设计影响 |
|---|---|
| 任务库 | 默认 `orchestrator.db`。`events` 有库内自增 `seq`、独立 `event_id`、幂等键、`trace_id`、mission/task/attempt、actor、payload 和时间。missions/tasks/attempts、dispatch_intents、results、artifacts、imported_usage、tool_calls、actions、approvals/decisions 分表保存；其中 `tool_calls` 本身只含调用键、subject、mission、工具名、结果状态和时间。`RowsWritten` 对可变业务行保存变更，对不可变行业务事实点名和核哈希。`business_replay` 能核对业务状态一致性，无法据此还原每次 HTTP 响应。见 `A/runtime/assembly.py:225`、`A/storage/schema.py:53,94,111,133,170,214,315,330,342`、`A/storage/store_domains/events.py:20`、`A/observability/business_replay.py:4,121,203,384`。 |
| 执行库和会话账 | 默认池用 `execution.db`，其他 profile 用 `execution-<profile>.db`；Session 的聊天池另以 `sessions/<session_id>/chat/` 为根。`sessions/<session_id>/session.sqlite3` 只有通用 `records/events` 表，`turns`、`chat_receipts` 等是 namespace。执行库已有 `runs.root_run_id/parent_run_id`、按 Run 排序的 `run_events`、provider invocation、effect、Agent turn、journal、context selection 和 summary。进入新 schema 时必须覆盖聊天池、任务池和 native/ARP 建库路径。见 `A/runtime/assembly.py:227,333`、`A/host/session.py:83`、`A/host/session_chat.py:182,438`、`A/host/session_ledger.py:63`、`H/execution/sqlite/migrations/0005_fresh.sql:21,50,494,530`、`H/execution/sqlite/base_agent/schema.py:27,95,124,148`、`H/execution/sqlite/schema.py:12,74,81`。 |
| 请求与回复 | `provider_invocations.request_json` 列可空；正常 dispatch 会写 messages、tools、temperature、max output、metadata，并核对其 fingerprint。这是 SDK 请求对象。实际 HTTP body 还会加入 model、编译过的工具 schema、thinking、extra body、stream options 等。回复保存公开正文、工具调用及参数、usage、finish、模型、请求编号和 continuation。凭据模式命中**受检的公开文本字段**会抛错，dispatch 把 invocation 结算为 `provider_response_not_durable`；调用行可在，回复证据丢失。工具参数没有经过同一套 `_public_text` 逐值检查。见 `H/execution/provider_invocations.py:52,95,175,268,293,599`、`H/execution/dispatch.py:435,677,739`、`H/providers/openai_compatible.py:599,675,713`。 |
| 非流式思考 | Host 内置普通池、DeepSeek 思考池和备用模型均经 `OpenAICompatibleProvider`；Host 默认开启流式，适配器本身也支持非流式。非流解析要求 `message.content` 为字符串，只认单个字符串 `reasoning_content`，仅 `thinking=="enabled"` 才写入 `ProviderResponse`。`reasoning` 别名、分段对象、签名和加密块没有完整表示；对象还可能先触发解析失败。`ProviderResponse.reasoning_content` 上限为 **4 MiB**。见 `A/host/provider.py:59,86,112`、`H/providers/openai_compatible.py:412,851,865,889`、`H/providers/base.py:166,265,273`。 |
| 流式思考与中断 | `ChatStream` 在内存分别攒正文、`reasoning_content`、工具参数和 usage。只有正文会发预览回调。只含未知思考别名的 delta 可能被 `_placeholder` 当空包跳过。流要求合法 finish 和 `[DONE]`；事件及累计保留文本有 **16 MiB** 上限。超时直接抛出，协议或传输错误最多带回可确认的 usage；已攒正文、思考、未闭合工具参数和未完事件没有耐久出口。Session 预览的 `text_delta` 用 `durable=False`，虽然序号增长，历史表没有该条正文；订阅队列满也可能漏预览。见 `H/providers/chat_stream.py:20,35,66,82,112,153,184,211`、`H/providers/openai_compatible.py:599,637,642`、`A/host/session.py:1173,1191`、`A/host/session_ledger.py:122`。 |
| 思考落盘与回放 | 这里有三种行为。`reasoning_content` 仅在 `REASONING_REPLAY` 写入私有 continuation；结构化 hidden block 普通模式会拒绝，`OPAQUE_REFERENCE` 模式跳过 hidden block 并要求公开引用；ReAct checkpoint 还会再序列化回复。后续 wire 从成功 invocation 的私有 continuation 取回思考，供同 provider 协议回放。实施时要同时处理 dispatch、checkpoint、wire/context reader，避免审计内容进入普通会话历史或被重复写成大字段。见 `H/execution/provider_invocations.py:238,274,319,475`、`H/runtime/drivers/react_loop.py:847,861`、`H/agents/wire.py:53,77`、`H/agents/context/port.py:147`。 |
| 工具结果 | effect 有 `arguments_json/result_json`、原始调用号、归一化调用号、次序、handoff 和 settlement 时间。丢失有**两处 SQL 路径**：`settle_effect` 遇 UNKNOWN 主动令结果为 `None`；`mark_effect_unknown` 显式写 `result_json=NULL`。`EffectRecord` 也约束非确定终态不能带已结算结果。更早处，应用工具返回的合法 JSON 超 **1 MiB** 会被判无效；超时后后台 waiter 只解锁，迟到值未经保存；有些拒绝发生在 effect 创建前。任务事件的 32 KiB 是 external-tool **预览阈值**，不是所有工具的执行上限。见 `H/execution/sqlite/uow_domains/effects.py:294,313,343,359`、`H/execution/effects.py:331`、`H/tools/executor.py:448,496,539`、`A/runtime/domain_tool_runner.py:38,56,126,149`、`A/runtime/tool_gateway.py:1096,1114`、`A/orchestrator/commit_service_domains/accounting.py:40,196,231,253`。 |
| 错误原文 | `SessionError.public()` 确实仅公开稳定码、安全消息和 retryable；队列失败通常也只记码。HTTP 错误正文在适配器被归类，坏 JSON 被替换成统一原因；handoff 不确定诊断保留错误类型及部分状态。工具 registry 将 handler 异常改成通用失败，domain runner 多处只传类型。但**并非所有原文都丢弃**：Base Agent driver 错误保留 `str(error)[:500]`，还调用 `logger.exception`；chat receipt 可携带该错误对象。要同时修原文缺失和现有未统一脱敏的出口。见 `A/host/session_ledger.py:41`、`A/host/session.py:984,1147`、`H/providers/openai_compatible.py:426,450,480`、`H/execution/dispatch.py:256,708,835`、`H/tools/registry.py:147,160`、`A/runtime/domain_tool_runner.py:189`、`H/agents/execution.py:270,288`、`A/host/session_chat.py:433`。 |
| 回合、委派和回退 | Session receipt 已区分用户 `turn_id` 和 `engine_turn_id`。`run_inputs` 按 `run_id` 覆写当前输入，`turn_agents` 保存回合对应 Agent，聊天用量还用 invocation 的 rowid 切前后范围。委派已有稳定 slot、origin、`delegation_calls` 和 mission 回绑。任务 bridge 创建 Agent 实际返回 `agent_id, run_id`，dispatch 却把后者接成 `_run_id`，仅持久化 agent 和 expected turn。另有 `FallbackProvider` 在同一逻辑调用内调两个叶子，并可把成功模型名规范化回主模型；`model-calls.jsonl` 是回退摘要。见 `A/host/session.py:1085,1098`、`A/host/session_chat.py:379,444`、`A/host/delegation.py:144,197,261,416`、`A/runtime/agent_worker.py:76`、`A/orchestrator/orchestrator_domains/attempt_dispatch.py:140`、`A/runtime/model_fallback.py:33,116,137,152`。 |
| 用量、其他写入路径 | `send()` 回执有汇总 input/output/unknown；正常 provider usage 还可有 total、cache、reasoning，当前 OpenAI 解析从 `prompt_tokens_details.cached_tokens` 和 `completion_tokens_details.reasoning_tokens` 取值。`conversation_commands.raw_payload_json` 在 applied、rejected、cancelled 路径会清空。还有两条不能漏采的真实路径：Session connector 的 `execute/lookup` 走 Session EffectLedger，实时语音工具可以直接调用应用工具并写 `voice_calls`。见 `A/host/chat.py:357,378,627`、`H/providers/openai_compatible.py:939`、`H/execution/sqlite/uow_domains/commands.py:320`、`H/execution/command_ingress.py:372,537,562`、`A/host/authorization.py:563,584`、`A/host/realtime_bridge.py:647,728,751`。 |
| 现有读面与保留期 | `session.history/events`、`host.events`、`recovery_report`、Mission trace/attribution/failure timeline、metrics、output stream、遥测 sink 均有独立用途。`read_run_operation_audit` 除了哈希，还有 ID、父关系、时间、usage、状态和终态证据，也支持分页；它没有完整内容。遥测属性为白名单，字符串限 256。公开清单列了 `simple_harness.execution.sqlite` **包门面**，其子模块仍为内部实现。未找到面向本需求的整次请求全文导出或按该审计单元的 TTL；仓库确有 workspace retention、ARP purge 和 Session records 删除，不能笼统写“没有清理代码”。见 `A/host/session.py:1191,1742`、`A/host/host.py:1824`、`A/host/recovery_report.py:13`、`A/observability/trace.py:24`、`A/observability/traces.py:125,461`、`A/observability/metrics.py:53`、`A/runtime/delta_router.py:97`、`H/execution/audit.py:175,202,510`、`H/observability/redaction.py:53,80`、`H/public_api.py:1,36`、`A/orchestrator/orchestrator_domains/attempt_dispatch.py:520`、`H/agents/arp/session_lifecycle.py:16`。 |

## 二、存储与采集

### 2.1 哪些事实写在哪里

所有正文沿用当前数据根。任务库、执行库、Session 账继续分别拥有各自的业务事实。新增的跨库索引只保存身份、版本、顺序、内容引用和完整性标记。

| 事实 | 建议的权威位置 | 写入时机 |
|---|---|---|
| 用户输入、受理、取消、回合回执、授权请求与决定、后续回合 | 所属 `session.sqlite3`。沿用 `turns`、Session events、授权及 connector receipts；给可覆盖记录增加不可变版本引用。命令原始输入在 ingress 接受时固化脱敏内容引用。 | 与受理、决定、提交或拒绝同事务。排队中取消也能按已分配的 turn 查到。 |
| 逻辑模型调用 | 所属执行库 `provider_invocations`。保留请求身份、预算与结算语义，增加 `engine_turn_id`、审计归属和内容引用。 | claim 时绑定；结算时引用成功、失败或 unknown 的物理尝试。 |
| 每次实际请求、回复、思考、流片段和 provider 错误 | 同一执行库新增 `provider_attempts` 和只增的 `audit_content_parts`。前者以 `(invocation_id, handoff_attempt, physical_ordinal)` 唯一，后者以 `(owner_id, channel, block_index, part_seq)` 唯一。请求存适配器最终发送的脱敏应用层 body；身份认证 header 不进入采集器。 | 每次叶子调用先提交 start，再发请求；在解析、规范化或限长前接收内容；成功、异常、取消、恢复分别封口。 |
| 工具参数、返回全文、部分结果、迟到结果、工具错误 | 同一执行库沿用 `execution_effects` 的执行状态，增加关联的不可变 `tool_observations`，正文引用 `audit_content_parts`。effect 建立前的合法调用提议或拒绝也有 `tool_call_id`。Session connector 和语音直接执行的工具沿用其 Session 账作为 owner，使用相同的内容与观察格式。 | 在调用前、返回值刚交给 SDK、对模型做大小裁剪前、unknown 结算、迟到及核对回执到达时分别记。 |
| 任务、审批、动作与产物 | `orchestrator.db` 保留 mission/task/attempt/intent/result/action/approval/artifact 的权威记录；任务事件中的工具卡仅引用调用与结果。产物记 ID、版本、大小、媒体类型、相对身份和内容摘要。对由 SDK 持有且会随 workspace 清理的交付字节，在交付时钉住不可变内容引用。 | 与业务事实提交同事务写索引或本库 outbox。同步更新 `business_replay_inventory.json` 对新增表和字段的归类。 |
| 运行级目录 | 有 Session 的请求以**根 Session 账**存 `audit_roots` 和只增的 `audit_index`。无 Session 的独立 Mission、独立 SDK Run 分别以任务库、执行库为根，使用同一索引格式。 | 源库在业务事务内写仅含引用的 outbox；根库按 `(source_store_id, source_seq)` 幂等登记，再确认投递。同库直接同事务登记。 |

**一个内容对象只保存一份。** 小内容按脱敏后编码大小 **≤64 KiB** 内联；更大内容写本机内容寻址文件，以脱敏后的字节计算 SHA-256。64 KiB 高于既有 32 KiB 卡片阈值，常见调用可一次读完，又能让 MiB 级结果离开 SQLite 热行和 WAL。它是存放位置的分界，全文没有这个上限。

文件放在 SDK 专有目录，例如 `audit-content/<tenant-scope>/<hash前缀>/<hash>`，不在可清理 workspace 下。先在同卷写脱敏临时文件、校验长度、`fsync`、原子改名并同步父目录，再提交引用；重复哈希验证后复用。崩溃最多留下未引用对象，读取已提交记录不能得到半文件。本期不做垃圾回收、清理或搬迁。**每个审计根能枚举自己全部不可变记录和 blob 摘要**，以后按一次请求整体复制和校验，不必搬整个多回合 Agent 数据库。

### 2.2 思考与流的表示

每个块独立记录三类信息，可组合使用：

| 维度 | 值与语义 |
|---|---|
| 来源与格式 | `source_field` 保留实际字段或结构路径，`block_index`、`part_seq` 保序；`format` 为 `text / opaque / opaque_ref / unrecognized`。加密内容保留 provider 给的密文、算法或格式标记；签名与块关联。签名明文保留文本和签名两部分，只有引用时就保存引用。 |
| 完整性 | `complete / partial / truncated / not_returned / unavailable`。正常结束并确认没收到思考才标 `not_returned`；流在首个思考块前断掉是 `unavailable`。`partial` 表示已收前缀，`truncated` 要有截断来源和原因；模型 `finish_reason=length` 与本地采集失败分别记录。另存原始可知长度、已观察长度、已持久化长度，未知长度用 `null`。 |
| 脱敏与变化 | `redacted`、规则名、受影响字段或块、脱敏后长度和摘要。修改签名覆盖的明文时标 `signature_verifiable=false`；不声称改动后的内容仍可验签。不尝试解密 provider 的不透明块。 |

实施时在内置 OpenAI-compatible 适配器的**同一个解析入口**识别 `reasoning_content`、`reasoning`、分段 reasoning/thinking delta、带签名或加密的数据块。保留块顺序及来源；对于同时出现的别名保留各自来源，不能把同一份文本盲目拼两遍。未识别的结构保留脱敏后的结构及 `unrecognized` 标记。自定义 `Provider` 在 SDK 边界统一记录 `ProviderRequest/ProviderResponse`；当它自行发 HTTP、重试或消费流时，给它同一个已绑定的采集端口。它未报告的内部尝试、字段及流片段标 `unavailable`，导出显示采集层级。

流在 `aiter_lines()` 丢掉半行之前就要有输入边界。用增量解码、跨片段脱敏和有界暂存，同时处理已解析逻辑块与未闭合的尾部；半个工具参数只作为证据，不能提交执行。每个耐久批次记录有序序号和时间范围，向 UI 发布前先提交对应可见片段。捕获 timeout、断连、取消、坏 JSON、错误 SSE 和缺 `[DONE]`；进程被杀则由已有恢复流程把开放的 attempt 标为中断并保留最后一次确认的位置。现有 **4 MiB/16 MiB** 的执行协议或内存限制继续有明确语义；审计可边接收边落块，不能因为运行对象装不下就丢掉已经收到的部分。

### 2.3 工具、错误与脱敏

- **区分“看到了什么”和“外部效果是否确定”。** 保留 `EffectRecord` 现有确定性约束。`effect.state=unknown` 可以关联完整返回值、部分输出、超时后迟到的值，或者 `no_output_observed`。迟到观察追加到原 `effect_id + handoff_attempt`，不覆写原观察，不自动置成功或重新执行。已收到完整合法 JSON，即使超过应用工具 1 MiB 回传上限，也先记录全文，再单独记录实际交给模型的错误或裁剪投影。
- **让部分结果有可用的入口。** 给 SDK `ToolContext` 和编排 `ToolCallContext` 增加同一语义的 `report_output_part(...)`，绑定当前调用和尝试。SDK 自己控制的流式工具在消费时调用；现有一次性工具在 `invoke` 返回处自动记录，无须改造。工具在外部进程内计算、从未交给 SDK 的字节记为未观察。处理 `_abandon`、后台 waiter、registry、sidecar 解析前返回值，以及 connector 的 `execute/lookup` 两个观察点。
- **错误在降级前保存。** 私有审计内容记录 `source / phase / error_type / stable_code / message / cause / http_status / provider_request_id / response_body_ref` 和可确认的 usage；有正文就保存脱敏全文，缺失就写原因。Session 和模型面对的错误沿用稳定语义。把既有 `str(error)[:500]`、`logger.exception`、fallback 摘要、checkpoint 和 receipt 一并纳入泄漏测试。诊断不采认证头、cookie、栈帧 locals 或整个环境。
- **复用三个现有实现。** `H/providers/redaction.py:18` 的 `SecretRedactor` 支持已注入密钥的精确替换、递归 JSON 及异常；`A/observability/secrets.py:16,29,42` 的 `SECRET_PATTERNS/environment_secrets/redact_text` 支持模式与规则名；`H/execution/provider_invocations.py:52` 还有更短的 `sk-/Bearer` 命中阈值及 AKIA。把生产规则归到 SDK 共用底层，供两包调用，接入 `A/host/host.py:1249` 的部署密钥。已有 PEM 规则只匹配开头，需覆盖到结束标记或输入结尾；结构化认证字段按键脱敏，`cache_tokens` 等数值字段保留。`H/observability/redaction.py:80` 的遥测白名单和 `H/testing/runner.py:91` 的有损测试清洗都不适合承载全文。
- **替换“命中凭据则整条失败”。** 对命中片段写标记，保留其余字符串、字段、工具调用、usage 和结算。跨 delta、JSON 转义、UTF-8 边界和分块 PEM 必须覆盖；疑似敏感前缀在可判定前不写裸盘，不能只给每一块独立跑正则。临时文件、WAL、JSONL、应用日志、checkpoint 及后续 wire 快照都检查。凭据扫描属于存储约束，不能改成内容判官或额外 LLM 路由。
- **回放与审计共享内容引用，保留不同权限。** 正常 DeepSeek 同 provider 的精确 continuation 继续使用现有授权和指纹。业务所需的已配置凭据使用受控引用，在出站边界解析；审计只给标记。签名或精确回放字段如因脱敏失去原字节，显式记 `replay_unavailable_redacted`，不能把占位符冒充原值回发。同步改 `provider_request_from_json` 的指纹校验、ReAct checkpoint 和两个 reasoning reader；执行幂等身份与脱敏后内容摘要分字段存，避免重启时把合法请求误判为漂移。

## 三、把三个库连成一棵可验证的调用树

1. **固定请求根。** Session 在首次接受输入的事务内创建 `audit_id`，唯一键为 `(tenant_id, principal_id, session_id, turn_id)`；同幂等键复用。`send()` 和已有返回 `input_id/turn_id` 的受理回执都带这个引用。在业务回合完成前、纯文本无委派、排队取消等情况下均能查询。
2. **固定物理执行绑定。** Session 调用 `agent.submit` 之前，追加 `(audit_id, session_turn_id, agent_id, run_id, engine_turn_id, input_id, store_id, profile_id, generation)`。利用 `turn_id_for(input_id)` 预先登记，提交回执再核对。保留 nudge、Agent 换代、同键恢复的每一项。现有 `run_inputs` 只负责当前执行路由。任务 dispatch 的 `record_agent_created` 同事务写真实 `run_id`、profile/store、expected turn，再核对 submit receipt。Planner、Manager、Critic 等用 `intent_id + subject_id + role` 挂到 Mission，允许没有 worker `attempt_id`。
3. **固定调用与效果关系。** 标准父链为 `用户回合 → 引擎回合 → invocation → physical attempt`；模型工具提议挂到产生它的 physical attempt，下接 `tool_call → effect/审批/结果`；`delegate_task` 下接稳定 delegation slot、mission、task、attempt/服务 intent 和下一个引擎回合。保存 provider 的 `raw_call_id`、SDK 归一化 `call_id`、`effect_id` 与 ordinal。只复用已有 `runs.parent_run_id/root_run_id` 表达真实 Run 父子，不拿它代替用户回合。
4. **处理多个原因。** 每个节点一个主要父节点用于展示，另有带类型的 `links` 表达 `retry_of / fallback_from / authorized_by / reconciles / consumes / produced`。多个任务结果被后续一次用户输入消费时，用交叉引用；按原请求导出不会把另一用户回合的私有全文带进来。子 Session 也按登记的 origin 和父子授权遍历。
5. **保证跨库可恢复。** 同库使用 FK、唯一键和业务写入事务；SQLite 跨文件使用已登记的稳定 `store_id + source_key + version`、源 outbox 和幂等回执。源记录提交、根索引提交、确认投递之间任意崩溃都能续投。根索引分配单调 `seq` 用于分页，各节点另有源时间、源序号和因果边；并发回调不会因墙钟回拨而漏项。接收方先有父引用再发布子节点。禁止按时间窗、目录 glob、解析 `request_id` 字符串或“当前最新 run”猜归属。

## 四、公开只读接口

建议在 `agent_orchestrator.host.audit` 定义宿主契约，由 `agent_orchestrator.host` 导出。`Session.audit` 返回与当前身份绑定的 reader；已有 `OrchestrationHost` 通过 `host.audit(session_id=...)` 获得同一个 reader，内部只读打开历史账，不调用会启动恢复、驱动和 pump 的 `Session.open()`。独立 Mission/Run 使用同一 reader、相应根类型和授权绑定。以下是建议冻结的最小签名：

```python
@dataclass(frozen=True)
class AuditScope:
    kind: Literal["turn", "mission", "run"]
    id: str

@dataclass(frozen=True)
class ContentRef:
    id: str
    media_type: str
    format: Literal["text", "json", "opaque", "opaque_ref", "unrecognized"]
    completeness: Literal["complete", "partial", "truncated", "not_returned", "unavailable"]
    observed_bytes: int | None
    stored_bytes: int
    sha256: str | None
    redacted: bool
    redaction_rules: tuple[str, ...]
    reason: str | None

@dataclass(frozen=True)
class AuditIds:
    session_id: str | None
    turn_id: str | None
    engine_turn_id: str | None
    run_id: str | None
    mission_id: str | None
    task_id: str | None
    attempt_id: str | None
    intent_id: str | None
    invocation_id: str | None
    physical_attempt_id: str | None
    call_id: str | None
    raw_call_id: str | None
    effect_id: str | None

@dataclass(frozen=True)
class AuditEvent:
    seq: int
    event_id: str
    node_id: str
    parent_node_id: str | None
    links: tuple[tuple[str, str], ...]
    kind: str
    state: str
    at_utc: str
    duration_ms: int | None
    ids: AuditIds
    facts: Mapping[str, JsonValue]
    content: Mapping[str, tuple[ContentRef, ...]]

@dataclass(frozen=True)
class AuditPage:
    schema_version: int
    audit_id: str
    snapshot_id: str
    high_water_seq: int
    closed: bool
    coverage: Literal["complete", "in_progress", "incomplete"]
    gaps: tuple[Mapping[str, JsonValue], ...]
    events: tuple[AuditEvent, ...]
    next_cursor: str | None

class AuditReader(Protocol):
    def page(self, scope: AuditScope, *, limit: int = 100,
             cursor: str | None = None) -> AuditPage: ...
    def content(self, snapshot_id: str, ref_id: str, *,
                offset: int = 0, size: int = 65536) -> bytes: ...
    def jsonl(self, scope: AuditScope, *, snapshot_id: str | None = None
              ) -> Iterator[bytes]: ...
```

- `facts` 按 `kind` 定义并测试 schema。模型事件至少含配置模型、实际请求模型、响应模型、provider、重试/回退原因、handoff 次数、finish、错误码、开始/结束时间，以及 input/output/total/cache/reasoning token。原始 usage 同样可查；保留 `reported / estimated_upper_bound / unknown` 来源。provider 给 cache hit/miss 别名时在适配处归一化；缺字段用 `null`，不能把 unknown 或缺失写成 0。按物理尝试展示，金额和 token 汇总按权威结算身份去重。工具事件带工具名、参数、实际观察结果、给模型的结果、时长、状态和审批引用。`content` 的常用键为 `request / response / reasoning / tool_arguments / tool_result / error`。
- 首次分页冻结根索引高水位、各源已纳入的版本与完整性状态；后续按 `seq` 做 keyset 分页，建议 `1 ≤ limit ≤ 500`。游标绑定 schema、身份、scope、数据根代次、快照和末序号，并校验完整性。重启后原快照仍读同样的不可变版本。读取中有新事实，重新开快照即可看到。源 outbox 未追平、委派仍在跑或存在损坏引用时，分别返回 `in_progress` 或带原因的 `incomplete`。读操作不投递 outbox、不恢复任务、不修库。`closed` 需等请求及其归属工作收束，不能用 `send()` 已返回代替。
- `content()` 限定当前身份、快照可达引用和字节范围。JSONL 为 UTF-8，每行一个带版本的对象：首行 manifest，随后 event、去重后的 content/chunk，末行 trailer 含计数、摘要、覆盖状态与缺口。大对象分块，二进制或不透明块用有编号的 base64；结果可离线重组成脱敏后的全文、核对每个 SHA-256。分页和 JSONL 调同一遍历器。迭代器不接受服务器文件路径，也不要求宿主把整份导出留存。
- 权限来自已打开的本地 Host、tenant、principal 和 Session/任务归属；猜中其他主体的 `turn_id`、blob 哈希或 cursor 均不能读。私有内容不进入普通事件广播、遥测 sink、支持包或新一轮模型 Context。采集和本地受权读取默认开启。

**现有接口的取舍。** 保留 `session.events()/host.events()/output_stream` 供实时交互，`history()` 供展示，`recovery_report()` 供恢复，`traces/metrics/business_replay` 供归因、指标与一致性核对。保留 `read_run_operation_audit/open_run_operation_audit` 的低权限元数据和哈希契约，内部共用 operation 身份和读取映射；Host 的现有消费者依赖分页校验及终态证据，不应被升级成能读取思考全文的消费者。删除回退审计的平行写入 `model-calls.jsonl`，现有 `host.model_calls()` 若有调用者则改为同源窄投影。删除 AIPhone 自存 SDK 摘要轨迹、订阅推断回合和 SDK 私表读取。面向人的全文出口只有 `AuditReader`。[现有 Host 审计消费者](/Users/taiwan/PROJECTS/SimplaHarness/simple_harness/backend/deskpet/operation_audit/consumer.py:46) · [桌面 Session 桥](/Users/taiwan/PROJECTS/SimplaHarness/simple_harness/backend/deskpet/orchestration/session_bridge.py:129)

## 五、分步实施与定向测试

以下五步可独立提交。每步先写能复现缺口的红测，再实现并执行列出的文件。SDK 命令在 `sdk/simple-harness-sdk/` 下执行，`T` 代表 `uv run --frozen --group dev --extra local-capacity python -m pytest -q`。所有新增注释用中文说明原因，标识符用英文。实施验证通过的同次交付同步更新架构事实源。

| 提交 | 生产文件与动作 | 先写的断言与该步测试命令 |
|---|---|---|
| 1. 内容存储、脱敏与新数据根 | 在 `H/execution/` 增加共用内容描述和存储实现；更新 `H/execution/sqlite/schema.py`、native/ARP 建库和校验入口、`A/host/session_ledger.py`、`A/host/session.py` 的配置版本、`A/storage/schema.py`。统一 `providers/redaction.py`、`observability/secrets.py` 和 durable credential 模式的生产实现。部署根先校验版本再启动任何 writer。 | 新增 `tests/execution/test_audit_content.py`、`test_audit_fresh_root.py`：64 KiB 边界、超大 Unicode、并发同内容、文件/事务崩溃点、损坏摘要；跨块密钥、PEM 正文及异常、无明文落临时文件；默认池/聊天池/native 新根可开，旧根明确报 `incompatible_store_version` 且原文件未改。`T tests/execution/test_audit_content.py tests/execution/test_audit_fresh_root.py tests/conformance/test_secret_canary.py`。 |
| 2. 模型物理尝试与流捕获 | 改 `H/providers/{base,chat_stream,openai_compatible}.py`、`H/execution/{dispatch,provider_invocations}.py`、provider UoW、`H/runtime/drivers/react_loop.py`、`H/agents/{wire,context/port}.py`、`A/runtime/model_fallback.py` 和 `A/host/{provider,host}.py`。最终 body 在适配器一次构造，发出与采集使用同一对象；回退在叶子处绑定物理编号；删除平行文件 writer。 | 新增 `tests/providers/test_provider_audit_capture.py`：非流/SSE 的缺失、空、别名、多段、opaque、签名、超 4/16 MiB、半行、断连、取消、错误响应、已收到 usage、跨块凭据；自定义 provider 的可见边界。扩 `test_model_fallback.py` 验一个逻辑调用对应两次出站、粘性回退只记实际调用、模型名和值正确；改原“命中凭据抛错”契约为“其余内容保留且已脱敏”，继续验证公开历史无私有思考及同 provider 回放。`T tests/providers/test_provider_audit_capture.py tests/providers/test_chat_stream_long_reasoning.py tests/execution/test_provider_durable_continuation.py tests/integration/test_provider_dispatch_atomic.py tests/orchestrator/host/test_model_fallback.py tests/agents/arp/test_arp_thinking_replay.py`。 |
| 3. 工具观察、错误与直接调用 | 改 `H/tools/{contracts,registry,executor}.py`、`H/execution/{effects,sqlite/uow_domains/effects}.py`、`A/runtime/{domain_tools,domain_tool_runner,tool_gateway}.py`、`A/host/{authorization,realtime_bridge}.py`、`A/orchestrator/commit_service_domains/accounting.py`。处理 ingress 清空、Session/driver/工具异常转换。成功、部分、拒绝、超时、迟到、核对追加观察；普通事件只带引用和原有展示信息。 | 新增 `tests/integration/execution/test_tool_audit_observations.py`：32 KiB、1 MiB 以上、主动上报片段后超时、无片段超时、UNKNOWN 后迟到/对账、拒绝未派发、handler 异常链及脱敏；每例断言实际调用次数。覆盖 connector lookup 出错和语音直接工具。`T tests/integration/execution/test_tool_audit_observations.py tests/integration/execution/test_effect_reconcile.py tests/orchestrator/host/test_domain_tool_runner.py tests/orchestrator/host/test_authorization_port.py tests/orchestrator/host/test_realtime_bridge.py`。 |
| 4. 请求树、跨库收敛与公开 reader | 改 `A/host/{session,session_chat,delegation,session_ledger,host}.py`、`A/orchestrator/orchestrator_domains/attempt_dispatch.py`、intent 的 commit/store、`A/observability/business_replay_inventory.json`；实现 `A/host/audit.py`、根索引/outbox 和只读内容访问，导出公开类型。更新 SDK 架构及 `docs/orchestration-host.md`。 | 新增 `tests/orchestrator/host/test_request_audit_tree.py`、`test_request_audit_export.py`：同 run 两回合严格隔离，nudge/换代/同键 replay、子 Session、两 profile、独立 Mission、无模型请求、审批后续办、并行工具、源提交后杀进程重开；并发追加时固定快照逐页无重漏，脱机重组 JSONL 哈希一致，缺源/缺 blob 可见，跨主体/跨快照读取被拒，读取不产生业务写入。`T tests/orchestrator/host/test_request_audit_tree.py tests/orchestrator/host/test_request_audit_export.py tests/orchestrator/host/test_session_replay.py tests/orchestrator/full_target/test_business_replay_inventory.py tests/integration/runtime/test_run_operation_audit_pages.py tests/test_public_api.py`。 |
| 5. 桌面消费、文档与接入验收 | `backend/deskpet/orchestration/session_bridge.py` 保留回执的 `turn_id/audit_id`，桌面受权后端通过已有 Host/Session 调 reader；缩小普通 UI 投影，按需读内容，不建全文库。更新 `ARCHITECTURE/AGENT_ORCHESTRATION.md`、`SDK_EXTRACTION.md`、`PROJECT_STATUS.md`、索引和 `sdk/simple-harness-sdk/ARCHITECTURE/ORCHESTRATOR.md` 的日期与验证状态，SDK 文档写出 schema、权限、缺口、快照、JSONL 和 AIPhone 示例。 | 新增 `backend/tests/orchestration/test_session_audit_bridge.py`：实际 wheel 的 reader 被调用、引用穿过 bridge、普通 WS 和支持包不含思考/工具全文、权限继承。Host 目录执行 `uv run --frozen python -m pytest -q tests/orchestration/test_session_audit_bridge.py tests/orchestration/test_desktop_session_contract.py tests/orchestration/test_session_bridge.py tests/orchestration/test_support_export_taskgraph_history.py`。钉新 wheel 后再跑新增接缝。 |

**验收以源端对照为准。** 准备一个能记录实际收到请求和发出分段的本地 provider，以及一个能按序输出并延迟返回的工具。通过真实 SDK Session 入口发一条会委派、调用工具并触发一次回退的请求，把端点观测到的调用数、实际 model、输入、返回内容、usage、父子 ID 和摘要逐项与导出比对。第二条请求复用同一聊天 Agent，验证第一条导出没有第二条内容。再做一次思考中断、一次正文中断、一次工具中断重启。桌面按仓库纪律走真实窗口点击，记录截图和日志；AIPhone 用安装后的 wheel 经 `orchestration_runtime` 复验。原始证据在 `.local-test-evidence/<日期>/<scenario>/` 本地脱敏保存，Git 只收文字结论、相对索引和哈希。SDK、桌面、AIPhone 分别记录验收状态。

## 六、发版、Host 钉版与 AIPhone 切换

1. **发布准备。** 若届时 main 仍钉 `233`，发 `234`；如已有后续 opt，从届时实际版号顺延。先完成上述定向测试，核对 main 工作区、候选源码和脚本会暂存的文件。`scripts/release_sdk_opt.sh:45` 硬编码暂存 `sdk/simple-harness-sdk`、`ARCHITECTURE`、`plans/2026-09-27-desktop-next`，不会自动收本任务目录或 Host 的接入代码。相应改动按本任务准确暂存、提交，避免发版混入无关文件。
2. **独立回执。** 在 SDK 目录按最终源码运行 `uv run --frozen python scripts/build/taskgraph_manifest.py generate --upstream ../../.local-test-evidence/2026-10-05/f2-upstream/evidence.json`。独立评估员完成审阅后运行 `uv run --frozen python scripts/acceptance/write_review_receipt.py --report <实际报告> --verdict PASS --reviewer <实际评估员>`。回执绑定源码清单摘要及报告哈希；评审后改业务源码须重新生成和评审。`review_source_sha256` 排除两个版本文件，脚本随后翻 opt 不需要伪造回执。见 `sdk/simple-harness-sdk/scripts/build/taskgraph_manifest.py:152`、`scripts/acceptance/write_review_receipt.py:31`（后者相对 SDK 目录）。
3. **正式执行。** 在主检出、无真机局运行且已获发布和推送授权的窗口，从仓库根运行 `scripts/release_sdk_opt.sh 233 234 "SDK opt.234：Agent 运行审计导出" <独立回执.json>`。脚本会改两个版本文件、重生成清单、跑固定 TaskGraph 发布门并验证、跑 `final-writer/four-consumer/recovery` 三个接缝、提交 SDK、构建 candidate wheel/manifest。开发阶段只跑上表定向文件；正式发布执行脚本自带的指定门，**不另跑仓库全量回归**。[发布脚本](/Users/taiwan/PROJECTS/SimplaHarness/simple_harness/scripts/release_sdk_opt.sh:25)
4. **桌面钉版。** 同一脚本计算 wheel/manifest SHA-256，更新 `backend/deskpet/sdk_adapters/sdk_candidate.py` 的版本、两项摘要和 SDK 源提交，替换 `backend/vendor` 的旧制品，改 `backend/pyproject.toml`，执行离线 `uv lock`、`uv sync --inexact` 和显式列举的 Host 钉版测试，提交 Host、扫描密钥，并于末尾 **`push origin main`**。发布单记录实际 SDK/Host 两个提交、两项 SHA、`VALIDATED` 和实际通过数。用正式安装的 wheel 和新数据根跑第 5 步新接缝及桌面验收。本次计划没有执行这些操作。[Host 钉版与推送](/Users/taiwan/PROJECTS/SimplaHarness/simple_harness/scripts/release_sdk_opt.sh:52)
5. **AIPhone 一次切换。** 交付同一个 wheel、candidate manifest、版本和校验值；更新 `orchestration_runtime` 依赖锁，启用新 SDK 数据根，启动后核对安装版本。一次请求按下例读取；手机只留自己的请求编号、首字延迟、设备操作、语音观测及关联的 SDK ID。流订阅继续服务实时画面；轮次、模型调用、缓存 token、工具全文和历史错误统一读审计。上线提交同时删除旧摘要 writer 和 `sessions/<epoch>/chat/*.db` 私读，不做双写、回填或旧根迁移。

```python
receipt = await session.send(text, idempotency_key=phone_request_id)
scope = AuditScope("turn", receipt["turn_id"])
page = session.audit.page(scope)

# 用户主动导出时可直接转发，平时只保留编号。
for line in session.audit.jsonl(scope, snapshot_id=page.snapshot_id):
    destination.write(line)
```

## 七、风险、默认决定与完成标准

- **“100%”的可验收口径**是每个 SDK 受理的动作都有身份、父因、阶段、结果或不确定状态；每份已确认接收的内容都有主体、顺序、全文或明确的部分、脱敏、不可用标记。provider 未返回的思考、第三方适配器没暴露的内部调用、进程死亡前尚未耐久提交的字节，均不能靠日志补出。`coverage` 与业务 `state` 独立：外部效果为 unknown 的一次调用，其审计经过仍可以完整；存在无法说明的丢段则必须报 `incomplete`。
- **磁盘满与崩溃。** 建议默认采用“审计起始记录无法持久化就停止新的外部 handoff”。已经发出的调用若后续写盘失败，保留已提交前缀，由开放 attempt 和恢复记录给出 `audit_storage_full` 或 `capture_interrupted`，不自动重发外部效果。遇到完全无法写盘时通过调用错误即时报告，不能承诺连错误行都一定能落盘。用 ENOSPC、崩溃点和篡改 blob 的定向用例验证。
- **手机性能与容量。** 长思考、大工具结果、长上下文重复发送是主要容量来源。采用流式哈希、内容去重、有界批写、索引页与正文分读；在 Linux 手机上测 1/16/64 MiB、并行两次模型调用和慢磁盘下的峰值 RSS、首字延迟增量、WAL/磁盘增长、首屏分页及导出耗时。64 KiB 是本计划选定的初值，可由专项实测调整。不得为满足性能目标静默截断。
- **目前无须产品重新拍板。** 本计划采用默认开启、本地保存、疑似凭据脱敏后记账、同进程授权读取、新数据根和本期零清理。交付完成以真实出站对照、故障恢复、分页与 JSONL 可重组、Host 钉版和各端实际验收记录为准；AIPhone 尚未实测时，项目状态明确写“SDK/桌面已验证，AIPhone 真机待验”。