# simple_harness SDK「Agent 运行审计导出」实施计划 v2

**交付目标**：在开发期默认开启审计。宿主凭 `session_id + turn_id`，通过一个进程内只读接口，读取一次用户请求引起的模型调用、工具执行、委派、上下文选择、预算决定、人工干预和产物，并可流式导出 JSONL。SDK 在生产写入点补齐关联编号，读取时遍历现有账本。宿主只保存自身观测与 SDK 编号。

**本次范围**为 SDK、SDK 接入文档、`ARCHITECTURE/`、新 opt 发版与 Host 钉版。桌面功能接入、桌面真实窗口验收和 AIPhone 产品改造延后。本次计划依据本地 `main@4db430c62`、SDK `0.13.0.dev20260925+opt.233` 编制，只读核实，未修改文件、未运行测试。

## 一、现状核实

下文 `A/` 代表 `sdk/simple-harness-sdk/src/agent_orchestrator/`，`H/` 代表 `sdk/simple-harness-sdk/src/simple_harness/`。文件行号对应上述提交。

| 领域 | 已核实的事实 |
|---|---|
| 三处账本 | 任务库 `orchestrator.db` 有 missions、tasks、attempts、dispatch_intents、results、artifacts、approvals、actions、budget_reservations、imported_usage、tool_calls，以及按 `seq` 只增的 events。`RowsWritten` 与 `business_replay` 可以核对业务事实。执行库按 profile 分为 `execution.db`、`execution-<profile>.db`；Session 的聊天池另以 `sessions/<id>/chat/` 为根。`session.sqlite3` 由 `records/events` 两表承载 `turns`、`chat_receipts` 等 namespace。见 `A/storage/schema.py:53,94,111,133,170,199,214,315,342`、`A/observability/business_replay.py:4`、`A/runtime/assembly.py:225,332`、`A/host/session.py:83`、`A/host/session_chat.py:182`、`A/host/session_ledger.py:63`。 |
| 回合与执行身份 | Session 回执已有用户 `turn_id` 和 `engine_turn_id`。一个聊天 Agent 会跨回合复用，`run_inputs` 会覆写；`turn_agents` 也不足以表达换代或 nudge 的全部执行。`base_agent_bindings_v1.agent_id` 是主键，`run_id` 有 `NOT NULL UNIQUE`；`base_agent_turns_v1` 另有 `UNIQUE(agent_id,input_id)`。任务派发拿到了 `run_id`，当前只持久化 agent 和 expected turn。**决定只补 `store_id/profile_id`，通过所属库的 binding 读取 `run_id`。** 见 `A/host/session.py:1085`、`A/host/session_chat.py:379`、`A/host/chat.py:345`、`H/execution/sqlite/base_agent/schema.py:12,27`、`A/orchestrator/orchestrator_domains/attempt_dispatch.py:140`。 |
| 用量归属 | 正常聊天按调用前后的 invocation 集合差分计算；Session 恢复用 `invocation_baselines`、下一回合最小 ordinal 和 `request_id` 字符串裁边。已报告的 cache/reasoning token 在 provider usage 中，`send()` 只给回合汇总。应一次替换正常结算与恢复两条读取路径。见 `A/host/chat.py:357,378,602,627`、`A/host/session_chat.py:221,241,444`、`H/providers/openai_compatible.py:939`。 |
| 请求与回复 | `provider_invocations.request_json` 保存规范化 SDK 请求。实际 wire 请求还经过重建、加入 model、工具 schema 转换、extra body 和 stream options。回复公开投影保存正文、工具调用、usage 等。受检的公开文本命中凭据模式会抛错，dispatch 把调用结算为 `provider_response_not_durable`。见 `H/execution/provider_invocations.py:52,95,175,238,268`、`H/execution/dispatch.py:414,607,677,739`、`H/providers/openai_compatible.py:599,675`。 |
| 思考、流与回退 | Host 内置普通、思考、回退池均走 OpenAI-compatible。非流解析主要识别字符串 `reasoning_content`，仅 thinking enabled 时给 `ProviderResponse`；普通 hidden block 可能拒绝，opaque continuation 只留引用，`REASONING_REPLAY` 私有字段会保存并供同 provider 回放。独立 reasoning 字符串限 4 MiB。SSE 在内存累积正文、思考、工具参数，只回调正文；仅有陌生思考字段的包可能被视为空包。累计保留文本限 16 MiB，断连、超时、缺 `[DONE]` 时至多保住部分 usage，正文和思考前缀没有耐久出口。Session 预览用 `durable=False`。一次逻辑调用可先后触发主备两次出站，回退会规范化响应模型名。见 `A/host/provider.py:59,86`、`H/providers/base.py:166,265`、`H/providers/chat_stream.py:35,66,93,153,211`、`H/providers/openai_compatible.py:637,642,865,889`、`H/execution/provider_invocations.py:319`、`H/agents/wire.py:53`、`A/host/session.py:1173`、`A/runtime/model_fallback.py:116,137`。 |
| 工具与错误 | effect 已存参数、部分确定终态的结果、归一化及原始调用号、时间。`settle_effect` 遇 UNKNOWN 置空；`mark_effect_unknown` 也执行 `result_json=NULL`。应用工具在 1 MiB 校验处会先丢掉超限返回值；后台 waiter 可能只解锁，不保存迟到结果。任务事件的 32 KiB 限制针对 external-tool 预览。registry、domain runner 和 provider 多处将错误转成类型、稳定码或有限诊断。另一方面，Base Agent 有 `str(error)[:500]` 和 `logger.exception`，现有日志也要纳入脱敏。见 `H/execution/sqlite/uow_domains/effects.py:313,359`、`A/runtime/domain_tool_runner.py:38,56,149`、`A/orchestrator/commit_service_domains/accounting.py:40,231`、`H/tools/registry.py:147`、`H/providers/openai_compatible.py:450,480`、`A/host/session_ledger.py:41`、`H/agents/execution.py:270,288`。 |
| 上下文、检索、预算与控制 | 已有 Agent `config_json/config_hash`、journal、context selections、summaries、vectors 和 control commands。selection 有选中序号、丢弃范围、预算、策略与 tokenizer 指纹；vector 行只证明索引存在。ARP 另有 recall result、候选、排名、分页链、降级或跳过原因。预算 reservation、token grant 和最终 usage 各有不同语义；实际等槽状态部分只在内存。任务账有人为 override；Session 明列 `steer_running_mission` 为 unsupported。见 `H/execution/sqlite/base_agent/schema.py:12,83,95,124,148,161`、`H/agents/context/port.py:243`、`H/agents/arp/context/recall.py:602,669,758`、`A/runtime/provider_budget_guard.py:443,740`、`A/orchestrator/human_commits.py:476,620`、`A/host/session.py:1579`。 |
| 读面与保留 | 现有 `read_run_operation_audit` 有状态、父子 ID、时间、usage、哈希及分页，已有 Host 消费者；`session.events/history`、`host.events`、`output_stream`、`recovery_report`、traces、metrics、business replay 各有使用者或独立职责。遥测使用白名单，字符串上限 256。仓库内未发现 `host.model_calls()` 的生产调用者，找到的是定义、fallback 文件读写、文档和测试，可整项删除。SDK 有 workspace retention 和 ARP purge，审计文件必须位于其清理范围之外。见 `H/execution/audit.py:175,202,510`、`H/observability/redaction.py:53,80`、`H/public_api.py:1`、`A/host/host.py:1558,1824`、`A/runtime/model_fallback.py:33,167`、`A/orchestrator/orchestrator_domains/attempt_dispatch.py:520`。 |

### `request_json` 切换清单

这个改动涉及数据库列、Python 记录属性、checkpoint 三种不同契约。只删 SQL 列会破坏恢复和现有 Host。

| 现有读写点 | 实施处理 |
|---|---|
| `H/execution/provider_invocations.py:95,113,116,554,599,620`；`H/execution/dispatch.py:414,435,462`；`H/execution/sqlite/uow_domains/provider_invocations.py:114,147,353,365` | 重写 claim、插入、反序列化和完整性校验，持久化 `request_ref`。保留规范序列化函数及旧有**语义指纹算法**，供计量、授权、幂等和回放验证使用。 |
| `H/runtime/drivers/react_loop.py:383,785,1020`；`H/runtime/termination.py:169,423,510`；`H/execution/sqlite/context_use.py:126`；`H/agents/execution.py:1206`；`H/execution/sqlite/uow_domains/child_signals.py:374` | 新 checkpoint 保存 `provider_request_ref + provider_request_fingerprint`。准备时先持久化可解析的信封再提交 checkpoint；该阶段可能早于 invocation claim。恢复、继续和 context-use 守卫均解析并检验同一引用。更新所有初始化、清空与反序列化位置。 |
| `A/runtime/provider_budget_guard.py:223`、`native_plane.py:83`、`legacy_provider_slots.py:152`、`assurance_turn_sources.py:122,206`；`H/execution/context_use.py:288`、`H/agents/arp/meter.py:54,264` | 预算只需输出上限时直接读信封标量；普通与 native Assurance 需要完整请求时走唯一重建器。计量及 context-use 仍对同一份规范请求计算指纹。 |
| `backend/deskpet/sdk_adapters/composition.py:742`、`backend/deskpet/execution/current_tool_pages.py:307,322` | 两处生产代码读取的是 **SDK record 属性**。SDK 保留只读 `record.request_json` 计算投影，由新信封按需重建，返回原契约需要的 frozen JSON。数据库不保留旧列，也不建立旧数据读取分支。用 SDK 测试模拟这两个确切调用方式，本期无须改 Host 业务代码。 |

`decisions`、workflow start/resume/fork、ARP recall 中另有同名 `request_json`，各自承载其他业务请求，本次按表和类型精准修改。

## 二、存储、脱敏与采集

### 2.1 请求按消息去重

执行库新增 `request_envelopes`、`request_objects`。`provider_invocations.request_ref` 引用信封，删除原 `request_json` 列。一次物理尝试另有 `wire_request_ref`，用于保存适配器最终发出的**应用层请求**。两种信封使用同一套对象存储。

- 信封保存协议版本、model、参数、metadata、工具 schema 引用、系统提示引用，以及**有序消息引用列表**。列表项保存角色、原位置及完整消息对象引用，保留重复消息、多条 system、工具调用号、结构化块、空值与缺省值的差异。实际 wire 的 thinking、extra body、流选项和编译后的工具 schema 都在对应 wire 信封可见。认证 header 永不进入审计采集。
- 消息、系统提示、工具 schema 以带类型和编码版本的规范字节寻址。同一权限域内相同对象只存一次，同一消息出现三次仍在列表中引用三次。原样执行对象与脱敏审计对象字节相同时复用物理内容，字节不同时保存相应投影，原样对象不可经审计 API 读取。两者均不再保存整份拼接请求副本。
- `request_fingerprint` 仍等于对 `provider_request_json(request)` 规范字节计算的原 SHA-256。`request_ref` 标识存储信封，`wire_request_ref` 标识实际 wire 投影，三者分字段。以 `(run_id, request_id)` 判定已有逻辑调用，重放前重建并比对语义 fingerprint；同键不同内容继续报冲突。解码发现对象缺失或摘要不符即报完整性错误。
- 一次性内容建议脱敏后 **≤64 KiB** 内联，超过阈值进入本机 CAS。执行私有内容按原样字节使用相同阈值。文件在 SDK 数据根专有的 `content/<权限域>/<摘要前缀>/<摘要>` 下，同卷写临时文件、校验、同步、原子改名，再提交数据库引用。数据库只通过 SDK 生成的引用寻址。流式内容使用下节的 SQLite 表。

### 2.2 脱敏边界

| 边界 | 处理规则 |
|---|---|
| 模型适配器出口 | 正文和可读思考文本在进入 SDK 普通下游前脱敏一次。非流解析与流式增量复用同一规则；UI、普通下游上下文、响应账本和审计使用同一份已处理文本。保留普通上下文原有可见性，采到了思考不会自动把它加入聊天历史。替换 `_public_text` 中“命中凭据抛错”的行为，保留结构校验。 |
| 私有执行与续接 | 工具调用参数按原值交给工具；journal、执行请求、续接按执行器实际收到的值保存，不在持久层二次改写。对于协议明确要求原样回传的 `REASONING_REPLAY`，适配器在出口分出**仅供同 provider 回放的原始私有值**；普通下游使用上述脱敏思考。opaque/加密块及其签名字节按不透明数据处理，不跑正则、不尝试解密。带签名明文的展示文本可以脱敏，验签依赖的原始材料属于私有协议字段。 |
| 审计内容写入 | 工具参数、工具结果、请求体、错误原文、人工输入、配置和可能含自由文本的元数据做结构化脱敏，保留其余全文，记录规则名、字段或通道及覆盖状态。`report_output_part()` 产生的片段走相同路径。模型正文和普通思考复用适配器出口结果。 |
| 导出、广播与日志 | reader 只解析当前 scope 可达的审计投影，对来自现存业务表、历史引用和扩展字段再做导出边界脱敏。已处理文本使用幂等标记。普通事件广播、预览、遥测和异常日志只走各自受限投影。尤其覆盖工具卡、Session receipt、fallback 原因及 `logger.exception`。私有执行库保留原样数据属于设计的一部分。 |

复用 `H/providers/redaction.py:18` 的已注入 secret 精确替换、`A/observability/secrets.py:16,29,42` 的环境值、模式和规则名、`H/execution/provider_invocations.py:52` 的短 Bearer、`sk-`、AKIA 等已有匹配范围，接入 `A/host/host.py:1249` 的部署 secret。补齐结构化认证字段和整段 PEM 的覆盖。遥测的 256 字符白名单继续用于遥测。

每个文本通道的未决前缀暂存上限 **4 KiB**。增量解码跨 UTF-8、JSON 转义和 delta 边界处理；到上限仍无法判定时输出保守掩码，记录 `sensitive_prefix_overflow`，只保存有限状态，持续吞掉疑似值至结束边界。流终止时按同一规则处理未决尾部。已确认安全的前缀可立即给 UI。工具参数执行通道及明确标识的 opaque 字节绕过此文本处理器。

### 2.3 模型与工具采集

**逻辑调用和实际出站分别计数。** `provider_invocations` 增加 `engine_turn_id` 和索引。新增 `provider_attempts`，唯一键为 `(invocation_id, handoff_attempt, physical_ordinal)`；保存实际目标、实际请求模型、响应报告模型、provider 请求号、时间、重试或回退来源、usage、finish、错误和内容引用。每个叶子出站前先提交尝试起始行。粘性回退直接命中备用模型时只记一次真实出站；准入被拒记录零次出站。自定义 provider 自动记录 SDK 能看到的请求和返回，允许通过绑定当前尝试的端口报告内部调用或 delta；未提供的信息标 `visibility=sdk_boundary`、`unavailable`。

**流式数据始终追加 SQLite。** 在所属执行库增设 `audit_stream_parts`，唯一键含 owner、通道、块号及分段号。保存原字段路径、顺序、字节偏移、脱敏后内容、摘要和最后确认偏移。正文、思考、工具参数碎片、opaque 块和可辨认的错误尾部都能区分。Session 直接执行的流式工具可在其 Session 账使用同一分段格式。

- 以约 **64 KiB** 为逻辑段上限，每批达到 **32 KiB 或 250 ms** 即提交，先到者触发。一个逻辑段可以有多个只增子片；短回复与流尾立即 flush。body、finish、usage 与封口状态通过顺序号核对。结束后直接按段读 SQLite，不做转存文件或整段重写。
- 写盘器只允许一个未确认批次，上一批未确认就对新的输入施加背压；**已解码的安全预览无需等待该批写盘**。计时器在流无新字节时仍能触发 flush。正常异常或取消尽力提交已收到的尾部；进程被杀后保留最后确认偏移，开放尝试标为 `partial`。250 ms 为提交触发值，慢盘下可延长提交耗时；不允许靠堆积多个未确认批来维持表面吞吐。
- 扩展现有解析器以识别 `reasoning_content`、`reasoning`、分段 thinking/reasoning、签名及加密块；保留块序、来源与别名，别名共现时不重复拼接。覆盖非流 JSON、完整 SSE、末行未完、错误帧、断连、超时、取消、缺 `[DONE]` 和超大块。采集点前移到增量解码边界，不能只在 `accumulator.payload()` 成功后采集。已有运行协议的限制仍可触发运行错误，之前的审计分段继续可读。
- 思考用独立字段表示 `format=text/opaque/opaque_ref/unrecognized`、`completeness=complete/partial/truncated/not_returned/unavailable`、`redaction_rules`、`source_field`、`confirmed_offset`、`reason`。正常结束且确知未返回用 `not_returned`；首个思考块前断流用 `unavailable`。provider 声明长度截断、本地协议超限、磁盘失败分别给原因。工具参数半截仅作证据。

**工具观察独立于效果结算。** `tool_observations` 保存 `invocation_id`、实际尝试 ID、`call_id/raw_call_id`、可空 `effect_id`、handoff 次数、时间、观察类型、内容引用和完整性。模型工具提议在校验与授权前即可定位，故拒绝、未派发也可见。SDK 工具和应用工具 context 共用 `report_output_part()` 语义；一次性返回在 registry、domain runner 的 **1 MiB 校验前**保存审计全文，再记录实际给模型的投影。UNKNOWN、迟到值、connector `execute/lookup`、核对结果各自追加；已有确定性 effect 约束保持有效。Session connector 与 realtime 直接工具在自己的账本采集，用真实来源编号，未经过模型 invocation 的调用允许该字段为空。见 `H/tools/executor.py:448,539`、`A/host/authorization.py:563,584`、`A/host/realtime_bridge.py:728,751`。

**错误在信息缩减前采集。** 在 HTTP 状态归类、坏 JSON 替换、工具异常映射、Session 错误码投影之前保存脱敏后的原文、可得响应体、异常类型和 cause、来源阶段、稳定码、状态码、请求号及已确认用量。执行对外继续使用现有稳定错误契约。错误内容不进认证头、环境全集或栈帧 locals。

## 三、调用树与读取遍历

导出根为 `(data_root_generation, tenant, principal, session_id, turn_id)`。Session 接受输入时已有稳定 turn ID，正在排队、已取消、无模型调用都可以查询。一个物理 Run 可服务多个用户请求，因此归属从用户回合向下遍历。

| 父 → 子 | 所在库与确定性关联 |
|---|---|
| 用户回合 → 一个或多个引擎回合 | Session 账在每次 submit 前保存不可覆盖的绑定 `(session_turn_id, store_id, profile_id, agent_id, engine_input_id, engine_turn_id)`，以 `agent.turn_id_for(engine_input_id)` 预登记，回执核对。同键重放复用绑定，nudge、执行者换代追加各自绑定。 |
| 引擎回合 → Agent、Run、逻辑调用 | 在指定执行库按 `base_agent_turns_v1.turn_id → agent_id → base_agent_bindings_v1.run_id` 读取；按 `provider_invocations.engine_turn_id` 列出本回合调用。非 Base Agent 的独立 Run 若没有引擎回合，显式以 Run 为根。普通聊天、Session 结算与重启恢复共用按引擎回合读取 effective usage 的查询；删除 `invocation_baselines`、rowid 差分、下一回合 ordinal 推算及 request ID 切串。 |
| 逻辑调用 → 物理尝试 → 工具与内容 | `provider_attempts.invocation_id`；工具观察的 `invocation_id/physical_attempt_id/call_id`；effect 按 `effect_id`；流片段、错误、内容引用按 owner 和 ordinal。`retry_of/fallback_from/reconciles` 用显式交叉边。计费汇总保留权威结算身份，防止把逻辑行和物理行累加两遍。 |
| 工具委派 → Mission → 任务执行 | Session 的 `delegation_calls`、稳定 slot、origin session/turn 和 mission 回绑定位任务库。mission → task → attempt/dispatch intent 使用原生字段。在 `record_agent_created` 同事务补入 `store_id/profile_id`，连同现有 `agent_id/expected_turn_id` 定位执行库。Planner、Manager、Critic 按 `mission_id/intent_id/subject_id/role` 挂载，不虚构 worker attempt。跨库创建过程中间态显示 `pending_binding`，恢复仍走现有业务幂等键。 |
| 子 Agent、子 Session 与后续回合 | 原生 Agent 用 `base_agent_delegations_v1.parent_turn_id/child_agent_id/child_run_id`。子 Session 用注册关系和 `origin_session_id/origin_turn_id`。inbox 消费、审批后续办、跨请求复用结果记录 `consumes/authorized_by` 边；另一独立请求只展示授权可见引用。 |
| 配置、上下文、压缩与检索 → 实际请求 | 从 binding 读取 `config_json/config_hash` 的审计投影，关联当次系统提示、工具目录代次、工具 schema 摘要与可得版本。按 selection 的 `turn_id/provider_request_id` 关联选中 journal seq、丢弃范围、预算、token 数、策略及 tokenizer 指纹；写 selection 时显式保存所用 `summary_id` 和 recall 引用。ARP 原生路径直接读 `arp_context_requests`、recall result、page refs、候选及排名，区分“检索命中”和“实际进入 wire”。任务知识检索沿冻结的 `knowledge_retrieval` 读。普通向量索引只用 `vector_id/record_seq/source_hash` 核来源；仅在真实检索路径产生时记录命中、排名和可得分数。见 `A/context/context_builder.py:96`、`H/agents/arp/context/recall.py:617,669`。 |
| 预算、人工控制、审批与产物 | `subject_id/intent_id/invocation_id` 关联 reservation、grant、imported usage。对当前只存在内存的等待或尚无 reservation 的拒绝，在原准入路径记 `wait_started/granted/denied/expired`、原因和用量边界；一次状态变化写一条。Session 命令和 `conversation_commands` 在 raw payload 清空前留脱敏审计投影；记录 actor、目标、输入、决定及 receipt。任务接管、改向、取消连到原 override 或 command；对 SDK 明确不支持的命令只记录实际拒绝。产物按 `artifact_id/version/content_hash` 关联所属任务，SDK 拥有且可能随 workspace 删除的交付内容在交付时固定不可变引用。 |

**读事务与分页。** Store 由 SDK 已知装配关系及上述绑定定位；核验数据根代次、store 身份和 principal，再 `mode=ro/query_only` 开只读事务。首读在各可达库记录源表高水位，用这些事务遍历已提交关联，形成**仅在当前进程存活的节点键集合**。已有原生序号的表直接用序号；缺少可靠追加序号的来源在业务表增加不可变创建序号。可变关系按首读事务中实际可见的边固定成员。跨库提交未闭合、源库打不开或绑定悬空，均在 `gaps` 给源和原因。各库高水位不宣称是全局同一时刻。

成员键按 `(不可变观察时间, store_id, source_kind, source_seq, node_id)` 排序，后续用最后一个键做 keyset 分页。时间只参与展示排序。每页以短只读事务读取节点**当前状态**；状态变化不改变成员键。首次遍历后新增的节点属于下一次读取。进程内只保留键、高水位与必要关联，不复制正文；分页间释放 SQLite 读事务，避免手机 WAL 被慢消费者长期钉住。游标过期、重启或 owner 换代返回 `audit_cursor_expired`，调用者从首页重读。整个设计不用跨库索引、审计 outbox、投递泵或持久化快照。

## 四、公开接口

在 `agent_orchestrator.host.audit` 定义公开契约，由 `agent_orchestrator.host` 导出。`session.audit` 和 `host.audit(session_id=...)` 使用同一个 reader。后者使用已有 Host 的身份，只读查看历史，不能因读取启动恢复、模型或工具。字段草案如下，具体 `facts` 按 `kind` 定义带版本的 schema。

```python
@dataclass(frozen=True)
class AuditScope:
    kind: Literal["turn", "mission", "run"]
    id: str

@dataclass(frozen=True)
class AuditManifest:
    schema_version: int
    sdk_version: str
    data_root_generation: str
    owner_generation: int
    scope: AuditScope
    session_id: str | None
    opened_at_utc: str
    source_highwaters: Mapping[str, Mapping[str, int]]
    redaction_version: str
    coverage: Literal["complete", "in_progress", "incomplete"]
    gaps: tuple[Mapping[str, JsonValue], ...]

@dataclass(frozen=True)
class ContentRef:
    id: str
    channel: str
    media_type: str
    format: Literal["text", "json", "opaque", "opaque_ref", "unrecognized"]
    completeness: Literal["complete", "partial", "truncated",
                          "not_returned", "unavailable"]
    confirmed_bytes: int
    observed_bytes: int | None
    sha256: str | None
    redaction_rules: tuple[str, ...]
    reason: str | None

@dataclass(frozen=True)
class AuditNode:
    node_id: str
    parent_node_id: str | None
    links: tuple[tuple[str, str], ...]
    kind: str
    state: str
    observed_at_utc: str
    duration_ms: int | None
    ids: Mapping[str, str]
    facts: Mapping[str, JsonValue]
    content: tuple[ContentRef, ...]

@dataclass(frozen=True)
class AuditPage:
    manifest: AuditManifest
    nodes: tuple[AuditNode, ...]
    next_cursor: str | None

class AuditReader(Protocol):
    def page(self, scope: AuditScope, *, limit: int = 100,
             cursor: str | None = None) -> AuditPage: ...
    def content(self, scope: AuditScope, ref_id: str, *,
                offset: int = 0, size: int = 65536) -> bytes: ...
    def jsonl(self, scope: AuditScope) -> Iterator[bytes]: ...
```

- `ids` 的固定词表包括 session、用户 turn、engine turn、agent、run、mission、task、attempt、intent、invocation、physical attempt、call、raw call、effect、command、artifact。`facts` 明确给出模型、重试/回退、工具、预算、人工决定、上下文和检索各自字段。权限由 reader 绑定；按 scope 重新核验内容引用可达性。内容引用绑定已确认的字节前缀，分页读取增长中的流也不会越过该引用的边界。
- 每次物理调用给出 input/output/total/cache/reasoning token、原 usage 字段和来源。未报告为 `null`，显式报告零保留为零。费用结构给出 `amount_micros`、单位或币种、`pricing_key`、价格快照 ID/摘要、输入输出单价、计算规则和来源。已冻结且匹配实际模型的 SDK 价格表使用 `ceil(input × input_rate / 10⁶) + ceil(output × output_rate / 10⁶)`；有其他权威结算就标其来源。无价格、无可信 usage、回退价格不匹配或币种不可知时如实标明。预扣上限单列，实际费用为 `unknown` 时不估算。见 `H/execution/budget.py:199,203,224`。
- JSONL 复用同一成员遍历与内容 reader，首行 manifest，随后 node 和按引用去重的 content/chunk，末行 trailer。trailer 包含节点、内容对象、分段、有效字节数、最终覆盖状态、缺口及 **trailer 之前全部 UTF-8 行（含换行）的 SHA-256**。二进制按分段 base64；每个对象另有字节摘要。缺 trailer、遗漏或重复分段、摘要不符均不能通过验证。完整 trailer 可验证导出传输完整；业务采集是否完整由 `coverage/gaps` 单独回答。
- `read_run_operation_audit` 继续为现有低权限消费者提供元数据和终态证明；`events/output_stream/history` 继续服务交互，`traces/metrics/business_replay/recovery_report` 保留其专门读面。全文分页和 JSONL 只有上述一个来源。删除 `model-calls.jsonl` writer、`read_model_calls()`、`host.model_calls()` 及文档旧入口。回执中表示数量的 `model_calls` 字段继续使用。

## 五、分步实施

建议按以下六个提交单元推进。**预计 24–34 人日**，含独立审阅、故障注入和一次候选返工余量；单人顺序执行约 **5–7 周**。各步先提交或保留可复现的红测，再修实现。下表命令在 `sdk/simple-harness-sdk/` 下执行，`T` 代表 `uv run --frozen --group dev --extra local-capacity python -m pytest -q`。只运行列出的相关文件。

| 单元 | 改动和先行红测 | 定向命令 |
|---|---|---|
| **1．请求信封、内容存储和新根，4–5 人日** | 新增 `H/execution/request_envelope.py` 和内容存储模块；改第一节列出的 SQL、record、dispatch、checkpoint、context-use、Assurance、预算读取者及新根版本校验。新增 `tests/execution/test_audit_request_envelope.py`：多 system、重复消息、工具参数、私有 replay 原值往返；跨回合共用消息只存一份；旧列及 checkpoint 全文已删除；Host record 投影形状正确；旧根拒绝、引用损坏、同键漂移、checkpoint 先于 claim 崩溃恢复。同步调整用旧字段构造 checkpoint 的定向夹具。 | `T tests/execution/test_audit_request_envelope.py tests/unit/execution/test_provider_invocations.py tests/integration/execution/test_provider_budget_cache.py tests/integration/runtime/test_context_use_durable.py tests/integration/runtime/test_h13_provider_recovery.py tests/agents/test_turn_resume_identity.py tests/agents/arp/test_arp_assurance_review_source.py tests/integration/runtime/test_workflow_cancel_kernel.py tests/integration/execution/test_workflow_launch_admission_h16.py` |
| **2a．非流式、物理尝试与回退，3–4 人日** | 改 `H/providers/{base,openai_compatible,redaction}.py`、`H/execution/{dispatch,provider_invocations}.py` 及 UoW、`A/observability/secrets.py`、`A/runtime/model_fallback.py`、`A/host/{provider,host}.py`。新增 `tests/providers/test_audit_physical_attempt.py`：真实 HTTP 测试端点收到的 body 对应 wire 信封；主失败备成功为两次，粘性回退一次；错误体、无思考、别名、多块和 opaque 可查；普通思考脱敏、私有 replay 字节一致、调用参数原样。改旧 fallback 和通用 Host 测试，验证删除的文件和 API。 | `T tests/providers/test_audit_physical_attempt.py tests/orchestrator/host/test_model_fallback.py tests/orchestrator/host/test_generic_model_host.py tests/execution/test_provider_durable_continuation.py tests/integration/test_provider_dispatch_atomic.py tests/agents/arp/test_arp_thinking_replay.py` |
| **2b．流式、中断与批量提交，4–6 人日** | 改 `H/providers/{chat_stream,openai_compatible}.py`、SQLite 分段 writer、`A/runtime/delta_router.py`、Session 预览出口。新增 `tests/providers/test_audit_stream_parts.py`：用可控时钟、阻塞 writer 和子进程终止验证时间/字节触发、UI 先于 commit、最多一批未确认、最后确认偏移及 partial；覆盖跨块 secret、4 KiB 溢出、UTF-8 半字符、半行、缺 DONE、迟到 usage、超 4/16 MiB、opaque、无文件转存。 | `T tests/providers/test_audit_stream_parts.py tests/providers/test_chat_stream_long_reasoning.py tests/providers/test_chat_stream_relay_placeholders.py tests/orchestrator/host/test_chat_streaming.py tests/conformance/test_secret_canary.py` |
| **3．工具全文、错误和人工控制，3–5 人日** | 改 `H/tools/{contracts,registry,executor}.py`、effect UoW、command ingress、`A/runtime/{domain_tools,domain_tool_runner,tool_gateway}.py`、`A/host/{authorization,realtime_bridge,session}.py`、`A/orchestrator/human_commits.py`。新增 `tests/integration/execution/test_tool_audit_observations.py`：32 KiB、超 1 MiB、部分输出后异常、无输出超时、迟到值、UNKNOWN 对账、拒绝前未派发、connector 和语音直达、人工命令清空前采集。用带 key 的合法工具参数验证工具收到原值，导出、广播、遥测、日志均无原值。 | `T tests/integration/execution/test_tool_audit_observations.py tests/integration/execution/test_effect_reconcile.py tests/orchestrator/host/test_domain_tool_runner.py tests/orchestrator/host/test_authorization_port.py tests/orchestrator/host/test_realtime_bridge.py tests/conformance/test_tool_secret_canary.py` |
| **4．关联、用量、上下文与审计事实，4–6 人日** | 改 `A/host/{session,session_chat,chat,delegation}.py`、任务 intent 写方和 schema、`A/runtime/{provider_budget_guard,legacy_provider_slots,native_plane}.py`、`H/agents/context/port.py`、ARP composer/recall 接缝、`A/observability/business_replay_inventory.json`。新增 `tests/orchestrator/host/test_audit_turn_lineage.py`、`test_audit_decisions.py`：同一 Run 连续两轮、nudge、换代、同键重放、跨 profile 委派、无模型任务、重启结算均精确归属；库中无 invocation baseline；配置、压缩、实际检索命中/跳过、等待/拒绝、已知单价和未知费用均可遍历。 | `T tests/orchestrator/host/test_audit_turn_lineage.py tests/orchestrator/host/test_audit_decisions.py tests/orchestrator/host/test_session_replay.py tests/orchestrator/p35/test_first_request_budget.py tests/agents/arp/test_arp_index_recall.py tests/orchestrator/step04/test_retrieval_context.py tests/orchestrator/full_target/test_business_replay_inventory.py tests/unit/execution/test_budget.py` |
| **5．公开 reader、导出、文档与发布验证，6–8 人日** | 新增 `A/host/audit.py` 及 SDK 内部只读遍历器、类型和公开导出。新增 `tests/orchestrator/host/test_audit_reader.py`、`test_audit_jsonl.py`、`test_audit_session_end_to_end.py`。红测覆盖小页遍历无重漏、翻页时状态变化、新成员下次读、过期游标、未绑定源、跨主体和跨根越权、损坏 blob、无 trailer、读操作零业务写入。端到端用真实 Session 入口及本地可观测 HTTP/工具端点，对照主备实际出站、委派、工具返回和字节摘要。更新 SDK 文档与架构，完成独立评审和第六节发布门。 | `T tests/orchestrator/host/test_audit_reader.py tests/orchestrator/host/test_audit_jsonl.py tests/orchestrator/host/test_audit_session_end_to_end.py tests/integration/runtime/test_run_operation_audit_pages.py tests/test_public_api.py` |

**单元 1 与 2a 联合回归（2026-12-09 审查补充）**。本计划后续每次修改后，用同一次 `T` 运行以下两组共 18 个文件，分别统计通过、失败和跳过。

- 2a 组为上表单元 2a 的 6 个文件，加 `tests/execution/test_audit_request_envelope.py`、`tests/providers/test_audit_redaction.py`、`tests/providers/test_thinking_mode.py`。
- 第 1 步组为上表单元 1 中从 `tests/unit/execution/test_provider_invocations.py` 到 `tests/integration/execution/test_workflow_launch_admission_h16.py` 的 8 个文件，加 `tests/agents/arp/test_arp_schema_v11.py`。

开发注释用中文说明约束与原因，标识符用英文。凡任务库新增业务字段，同步更新 replay inventory 和对应表守护。默认能力随新建库启用，不设灰度开关。各步的真实验证状态写入 `sdk/simple-harness-sdk/ARCHITECTURE/ORCHESTRATOR.md`、根 `ARCHITECTURE/AGENT_ORCHESTRATION.md`、`SDK_EXTRACTION.md`、`PROJECT_STATUS.md` 与索引，更新日期；真实证据未取得的项目标待验。

## 六、发版与 AIPhone 接入要点

1. **冻结源码并取得独立回执。** 在 SDK 目录运行 `uv run --frozen python scripts/build/taskgraph_manifest.py generate --upstream ../../.local-test-evidence/2026-10-05/f2-upstream/evidence.json`。评估员完成审阅后执行 `uv run --frozen python scripts/acceptance/write_review_receipt.py --report <实际报告> --verdict PASS --reviewer <实际评估员>`。源码改变后重新核验。新 schema 使用新数据根；旧根需在任何 writer 启动前明确报错。
2. **准确暂存任务文档。** 正式脚本只暂存 `sdk/simple-harness-sdk`、`ARCHITECTURE` 和固定的 `plans/2026-09-27-desktop-next`。实施阶段应将 `plans/2026-12-09-agent-audit-export/` 内本任务要交付的文字文件按名**单独提交**，并检查固定目录没有夹带无关改动。截图、原始日志、receipt、压力测试输出留在 `.local-test-evidence/<日期>/<场景>/`，Git 只收结论、索引与摘要。
3. **走正式发布脚本。** 若发布时仍为 opt.233，在已授权发版和推送的主检出运行 `scripts/release_sdk_opt.sh 233 234 "SDK opt.234：Agent 运行审计导出" <独立回执.json>`；若 main 已前进，按实际旧号顺延。脚本修改两个 version 文件、生成并验证部署清单、执行固定发布门与三条 assurance 接缝、提交 SDK、构建 wheel 和 candidate manifest，然后替换 `backend/vendor` 旧制品，更新 `sdk_candidate.py`、`pyproject.toml`、`uv.lock`，离线同步，跑脚本列举的 Host 钉版测试，提交 Host、扫描密钥并推送 `origin main`。**Host 本期只跑该脚本自带测试。** 交付记录写 SDK/Host 两个提交、wheel/manifest 两个 SHA-256、实际门结果和新数据根要求。[正式发布脚本](/Users/taiwan/PROJECTS/SimplaHarness/simple_harness/scripts/release_sdk_opt.sh:18)
4. **在 `sdk/simple-harness-sdk/docs/orchestration-host.md` 给出可照抄的 AIPhone 接入示例。** AIPhone 钉同一 wheel 和摘要，`orchestration_runtime` 只保留手机请求号、SDK `session_id/turn_id`、需要关联的 run/invocation/call/mission 编号，以及首字延迟、设备操作、语音等手机观测。正常交互仍可用 output stream 画预览。统计、历史和导出改走 reader，删除旧摘要 writer、从流猜轮次、从 `send()` 汇总代替逐次 usage，以及直接读取 `sessions/<epoch>/chat/*.db` 的代码。

```python
receipt = await session.send(text, idempotency_key=phone_request_id)
scope = AuditScope(kind="turn", id=receipt["turn_id"])

page = session.audit.page(scope, limit=100)
while True:
    consume_nodes(page.nodes)
    if page.next_cursor is None:
        break
    page = session.audit.page(scope, limit=100, cursor=page.next_cursor)

# 仅在用户要求导出时转发字节，接收端校验 trailer。
for line in session.audit.jsonl(scope):
    destination.write(line)
```

文档同时说明受理后、完成前即可查询；`audit_cursor_expired` 需清掉本轮局部结果并从首页重读。SDK 发版记录与 AIPhone 真机接入记录分开。桌面和 AIPhone 的产品实装不作为本期已交付项。

## 七、风险与完成标准

| 风险 | 验收标准 |
|---|---|
| “100%”掩盖真实未知 | 对照 Session 入口、provider 测试端点收到的实际请求及工具端点的实际调用数逐项核对。每个受理动作、拒绝、等待、真实出站和已确认收到的内容均可归属；provider 未返回的思考、第三方未上报的内部调用、崩溃前最后未确认批次分别有明确状态和原因。外部效果 UNKNOWN 可以有完整的审计经过。 |
| 执行语义被脱敏改坏 | 同一测试同时断言工具收到原参数、私有 REASONING_REPLAY 重建后字节一致、语义 fingerprint 不漂移、公开正文和审计内容有规则标记。分别扫描 JSONL、普通事件广播、遥测、日志，不把私有执行库误用作公开边界验收对象。 |
| 写盘失败或跨库提交中断 | 模型、工具、connector 外部 handoff 前必须有成功的耐久起始记录。注入 ENOSPC 后禁止发起新的外部 handoff；已发出的动作保留最后确认位置及原有 unknown 恢复语义，不自动重发。磁盘完全不可写时即时返回存储故障，重开后根据开放记录显示未封口。缺源或缺 blob 的 JSONL 给缺口，不能报告完整覆盖。 |
| 多库读取串单或漏页 | 同一 Agent 两个用户回合、并行子任务、时钟回拨、profile 切换、主备回退、分页中状态更新、子库晚提交均有定向用例。首读成员键在该次分页恰好出现一次；后来追加的身份重新开读可见。读取和导出都不能触发业务恢复或写入。 |
| 手机容量与首字延迟 | 用同一 Linux 手机或同配置设备、新数据根和同一可重复端点，对比 opt.233 与候选版。覆盖 1/16/64 MiB 输出、长历史重复请求、并发两路、慢盘和断流；记录首段安全文本到 UI 回调的 p50/p95、端到端首字延迟、峰值 RSS、SQLite/WAL/CAS 增量、请求去重前后字节数、每批提交耗时、首页耗时和 JSONL 吞吐。人为阻塞 commit 时首个安全预览仍应发出；进程被杀最多缺最后一个未确认批。真机不可用时，区分已测的 SDK 基准和待测的手机指标。 |
| 以后按运行搬迁 | 从一个 scope 遍历即可枚举节点、消息、工具 schema、提示、流片段、产物与 CAS 对象。用临时目录离线重组 JSONL，逐项核对引用、长度和 SHA-256；共享对象按引用去重。本期只验证可枚举、可重组，容量满后的迁移和清理另行决定。 |

完成标志为 **SDK 定向用例及真实出站对照通过、导出可独立校验、源码与架构文档同步、正式 wheel 和 Host 钉版身份一致**。本计划没有需要产品重新拍板的前置决定。