# 实施计划｜手机主会话默认开启思考，下一条消息可切换

**建议采用“App 按逻辑会话记住偏好，SDK 按回合冻结执行参数”。** AIPhone 的主会话默认开启思考。用户切换后，下一条新接受的文字消息使用新设置。已接受、排队、正在调用工具或崩溃后恢复的消息沿用原设置。日常切换复用同一个 Session、Agent 和执行库，无须换 epoch，也不会仅因切换而丢失历史。

首版给手机提供 **开／关**。`chunfengapi.com/v1` 已有用户提供的开关实测，但还没有足以区分强度档的证据。建议只显示已验证的选项。**不需要更换 opt.235 数据根**，需要为可调聊天引入新的执行 profile 身份，并在首次升级时做一次空闲交接。

本轮已核对工作树 `sdk/chat-thinking`，HEAD 为 `bb7dddc86`，SDK 源码为 opt.235。未修改文件、未运行测试、未向中转线路发起模型调用。下文的手机行为来自任务书，测试与真机验收均为待执行项。

## 一、现状核实

以下源码位置相对于 `sdk/simple-harness-sdk/src/`，`host/`、`deployment/`、`runtime/` 分别指 `agent_orchestrator` 下的对应目录。桌面 Host 钉版位置相对于仓库根。

| 核实项 | opt.235 的实际行为及其对设计的影响 |
|---|---|
| 手机聊天入口 | `Session.send` 有同步直达与接受后排队两条入口，后台最终从持久 turn 取 `model_input` 调 `self._chat.turn(...)`。`SessionChatService` 继承 `ChatService.open()`，后者固定取 `host._pool_counter` 与 `calibrated(host.provider, counter)`。真正要改的是这条 Session 链路，只改 `OrchestrationHost.chat()` 不会修好手机。见 `host/session.py:777、821、1139`，`host/session_chat.py:158、177`，`host/chat.py:121`。 |
| 任务与聊天选池 | `ModelConfig.thinking` 默认 `enabled`，用于选择**新 Mission** 的默认 profile。Host 建普通、思考两对 provider/counter，但只把普通 counter 留在 `_pool_counter` 给聊天用。聊天独立装配为 `STANDALONE_CHAT`，不进任务技能目录。`native_profile_id(..., chat=True)` 中 `chat` 优先，同时传 `thinking=True` 也不会得到不同的聊天池。见 `host/settings.py:47`，`host/host.py:617、733、1470`，`deployment/native_pools.py:58、77、295`。 |
| 参数与线路能力 | 普通 provider 对已认证 DeepSeek 或名字含 `deepseek` 的模型显式发 `disabled`。思考 provider 只在模型名和官方／声明的兼容主机均匹配时建立，发 `enabled + high`，线路超时 900 秒。适配器禁止 `extra_body` 覆盖这两个字段。仅凭模型名含 `deepseek` 不能向 App 宣告可调。见 `host/provider.py:41、50、93、111`，`host/settings.py:20`，`simple_harness/providers/openai_compatible.py:103、326、347`。 |
| 输出与上下文 | 聊天的 `8192` 是**每次请求的起步输出上限**，通过 `request.max_output_tokens` 发为 `max_tokens`。profile ceiling 是 `131072`。思考和正文共用输出额度，8192 可能耗尽在思考上。默认最多两次符合条件的重试，确认 `length` 的空回复或特定工具解析失败才会翻倍；从 8192 连翻两次也只到 32768。不能指望每个截断都自动重试到 ceiling。见 `host/chat.py:129`，`deployment/native_pools.py:46`，`runtime/assembly.py:91、563`，`simple_harness/agents/execution.py:449、528`，`simple_harness/providers/openai_compatible.py:911`。 |
| 计数与预算 | 窗口默认 `614400`，聊天配置 `output_reserve=131072`、单工具结果上限 `16384`。实际 ARP 选上下文时，按**本次**输出额度、安全余量、工具余量及模型输入／总长限制取最小值。官方 DeepSeek 用精确计数，兼容线路用认证上界并学习工具前言余量。计数器指纹和请求渲染都含 `thinking`、`reasoning_effort`。回放进本次 wire 的思考也占输入；`WIRE_ONLY` 不另扣历史输出。见 `host/settings.py:102`，`host/chat.py:135`，`runtime/deepseek_tokens.py:81、111`，`runtime/deepseek_meter.py:166、263`，`simple_harness/agents/arp/rules.py:80`、`arp/context/composer.py:252、452`。 |
| 冻结身份与工具回放 | Session 的 profile 后缀是 `chat-v3-c2-<policy摘要>`。执行库按 profile 分文件，重开时会核对 tokenizer 指纹和冻结配置。更深一层，runtime 会把 provider 的 continuation 能力绑定进 Run 和 driver 指纹，ARP 在首次生成、恢复重放时都据此组装请求。已选中的历史 assistant 消息按调用序号恢复私有原文和工具调用；确无旧思考时已有空串规则。物理目标过滤还检查 endpoint、model、adapter key，而 adapter key 包含思考模式和强度。**在 HTTP 层临时改字段，会绕开上述契约。** 见 `host/session_chat.py:224`，`runtime/assembly.py:334、378、395`，`simple_harness/agents/runtime.py:193`、`agents/wire.py:55、91`、`agents/arp/context/composer.py:715`、`providers/reasoning.py:132`、`providers/openai_compatible.py:433、858`。 |
| 首字与审计 | 流投影只有 `body` 触发正文预览；reasoning、opaque 等进入独立审计块。聊天订阅只转发 `piece`，Session 再发 `text_delta`。因此思考不会混入正文，正文抵达后也不需要等思考审计封口；模型先生成思考的时间仍会推迟用户看到的首字。`first_output_ms` 由首个正文 `piece` 计时。审计 reader 已能读实际 wire、物理尝试、用量、脱敏思考块及分段确认偏移，未返回思考时有 `not_returned`。见 `simple_harness/providers/stream_projection.py:68、269`、`providers/reasoning.py:400`，`runtime/delta_router.py:5`，`host/chat.py:476、496`，`host/session.py:1255`，`host/_audit_execution_projection.py:82、105、124、222`。 |
| 结算、时限与 fallback | 聊天按允许的模型调用数 ×（配置窗口 + `131072`）预留，按引擎回合关联的 invocation 去重结算，未知费用按上界处理。`completion_tokens_details.reasoning_tokens` 是 `output_tokens` 的明细，不能再加一次。手机 Session 默认 **16 次模型调用、32 次工具调用、180 秒/回合**，覆盖普通快聊的 8/8；900 秒线路超时不会延长这 180 秒。现有 fallback 只包普通 provider，对限流／服务端失败切一次，可按 Run 黏住备用，逻辑模型名会归一化，实际模型要看物理 attempt。见 `host/chat.py:418、693、767、795`，`host/session.py:50`，`host/session_chat.py:163、408`，`simple_harness/providers/openai_compatible.py:1132`，`host/provider.py:96`，`runtime/model_fallback.py:56、64、70`。 |

## 二、接口与执行设计

### 1. App 存偏好，SDK 冻结回合

| 边界 | 建议接口与语义 |
|---|---|
| SDK 发送 | `await session.send(text, idempotency_key=None, *, key=None, wait=True, thinking: ChatThinking \| None = None)`。`ChatThinking` 含 `mode: "enabled" \| "disabled"`、`effort: str \| None`。`None` 表示采用 SDK 对该线路的默认值，有能力时默认开启。保留原来的 key 和 wait 调用方式。 |
| SDK 能力查询 | `host.chat_thinking_capabilities()` 返回 Session 文字聊天的线路能力。`session.capabilities()["chat_thinking"]` 复用同一结果，含 `adjustable`、`default`、`available_modes`、`available_efforts`、`reason`。Host 状态明确标注作用域为 `session_text`，避免与独立 `host.chat()` 的 profile 混淆。 |
| 设置读写 | AIPhone 服务提供 `get_chat_thinking(logical_session_id)` 和 `set_chat_thinking(logical_session_id, value, expected_revision)`，返回 `selected`、`revision` 和 SDK 能力。偏好只存一份，键是逻辑主会话，不是 `main-e0002`。SDK 无须再存一份会话偏好，也无须给 Host 加全局热切换 setter。 |
| 回合状态 | `wait=False` 接受回执和最终回执均返回 `turn_id`、`thinking_requested`、`thinking_resolved`。前者是调用方选择，后者是接受时解析出的执行参数。设置页显示 `selected`；已发送消息显示自己的 `thinking_resolved`。实际发了什么、返回了什么，从物理审计取。 |
| 不可调线路 | 没有匹配的 provider、counter 和回放能力时，返回 `adjustable=false`、空选项和具体原因。未显式指定时沿用该模型原生行为，报告 `provider_default` 或已知的固定模式。显式请求不支持的模式／强度就在接受前返回结构化错误，不发请求、不预留费用。自带 provider 的宿主也必须提供匹配能力和计数器。 |

采用这个粒度有两个直接收益：同一 Session 的 A 消息可以开、B 消息可以关，即使 B 在 A 的工具续轮期间就已排队；手机正常换 epoch 后也保留用户偏好。把设置放进 `SessionPolicy` 会改变冻结配置和 profile 摘要。改 Host 全局状态则会让并发 Session、重试和恢复读到别的回合的选择。

AIPhone 服务应将发送键、文本和当时选项一起存入已有的待发送记录，再调用 `session.send(..., thinking=选项, wait=False)`。IPC 超时重送使用原记录。SDK 在**首次接受**的事务里解析并冻结，两个 `wait` 入口共用同一逻辑。相同 key、相同输入返回原结果；省略选项的重送复用原冻结值；显式改档或改文本返回 `idempotency_conflict`。工具续轮、输出重试、提醒回合和重启恢复继承这份快照。

### 2. 一套可调聊天 profile，保留完整上下文

- 给**可调的 Session 文字聊天**建立一种新的 profile 合同。profile 身份包含模型、线路和计数／序列化合同，以及策略摘要，不含用户本回合的开关。独立快聊、Mission 和 realtime 保持各自入口。`is_chat_profile` 和任务池枚举都要覆盖身份隔离，不能让聊天 profile 被任务路由选到。
- 将模式从 Session 接受记录传进引擎 turn 的持久 `input_json` 和幂等摘要。组装物理请求前，以已绑定的引擎 turn／冻结 request 为索引，取得同一份 provider、counter、continuation 模式、输出起步值和线路超时。可复用现有两对不可变实例；不原地改共享 provider，也不以 `_current_input` 或进程内变量作为恢复事实源。
- Run 级冻结的是“此聊天执行器支持哪些按回合行为”的合同。具体请求及响应仍按**该次调用**的 continuation 能力编码和校验。把这个区分贯通 ARP 首次渲染、manifest 重放、最终计量、dispatch 的响应持久化及恢复。计数与 HTTP 序列化必须看到同一目标过滤后的消息；relay 校准也使用本次选中的 counter。原静态 Mission 合同继续走现有路径。
- `开 → 关 → 开` 时，关闭回合不给线路发送之前的私有回放字段；再次开启时，对本次入选且目标匹配的历史 assistant 原样恢复思考，对原本没有思考的旧消息按既有空值契约处理。工具调用 ID、参数、结果和普通对话历史连续。**不可为打通回放而放宽跨模型／跨端点的目标检查。** 未来加独立强度档前，还要解决不同 effort 的 adapter key 对回放所有权的影响。日常切换的验收要求是 Agent ID 相同、`history_reset=false`，且第三轮确实能使用第一轮的对话和工具结果。
- 默认只在支持能力的用户文字聊天上启用。由同一用户输入触发的工具续轮继续用原档；独立发起的后台续办、子会话控制和语音不得从手机开关意外继承设置。模型自行判断如何回答、是否调用工具。Harness 只负责接受用户选项、预算、回放和审计，不加按关键词判断“该不该思考”的分支。

### 3. 开关、强度、输出上限和首字体验

**首版推荐开／关，开启时优先沿用已成对配置的 `enabled + high`。** SDK 校验器接受 `low / high / xhigh / max`，且 effort 只能与 `enabled` 共用。DeepSeek 官方 Chat Completions 文档列出的实际档为 `low / high / max`，`xhigh` 映射为 `high`。仓库注释记载过一条转发线路显式 `high` 更稳定；用户此次实测则证明春风线路显式开启、或省略开关，都可以返回思考。这两份证据均不足以证明春风会区分每个 effort。见 `simple_harness/providers/base.py:169`、`providers/openai_compatible.py:347`、`host/settings.py:26`。[DeepSeek 官方思考模式说明](https://api-docs.deepseek.com/guides/thinking_mode/)

上线前在同一端点、同一模型别名上对照 `disabled`、`enabled` 不带 effort、`enabled + high`。若只有不带 effort 的形式可靠，聊天开启档的 provider **和 counter 都应使用 `effort=None`**，UI 显示“开启”，审计记录实际发出的字段。后续要开放低／高／最大，需分别验证转发、带工具多轮、切档回放和实际档位证据。HTTP 200 或一次答案变长不足以证明线路采纳了强度。

**建议首测开启从 `16384` 起步，关闭维持 `8192`，ceiling 维持 `131072`。** 这是待真机验证的参数，不是线路容量结论。提高起步值可能减少“思考耗尽、无正文、重新付费生成”，代价是总窗口受限时当次最多再少 8192 个输入 token。首版保留 180 秒回合时限，继续支持取消。开启回合沿用当前思考 provider 的无备用行为；失败明确报告。关闭回合保留现有 fallback，审计记录主备实际请求。这样不会在用户选了思考后静默切到关闭思考的备用模型。

**手机实时显示状态，思考文本留在审计。** 接受后显示“已排队”，真正开始调用后显示“正在生成”；如需准确显示“思考中…”，从首个可识别的 reasoning 增量发一次无文本的 `thinking_started`，携带 `turn_id` 和 `generation`，正文仍只走 `text_delta`。首个正文、取消、错误、结束时清除状态。没有收到思考事件时不伪报，断线按持久回执和审计恢复。首版无须建立可展开的实时思考文本流，也不用在 GTK 中复刻审计脱敏逻辑。

## 三、四步实施与定向验收

下面的命令仅供实施轮使用。在 `sdk/simple-harness-sdk/` 中定义命令简写：

```sh
pt() { uv run --frozen --group dev --extra local-capacity python -m pytest -q "$@"; }
```

每步先写所列新断言，用 `pt 文件::新增用例` 确认预期红因，再改实现，最后执行该步列出的文件。四步合计覆盖任务书指定的全部审计回归。

### 第一步：冻结用户选择，打通接受、排队和重放

改 `host/settings.py`、`host/provider.py`、`host/host.py`、`host/session.py`、`host/session_ledger.py` 和公开类型导出。增加能力查询与 `send` 参数，用同一个解析函数服务直达和排队；在接受／授权事实、排队行、turn、回执间传递快照。用户选项不进入 `SessionPolicy.public()`。

先写红测：

- `test_session.py`、`test_session_async.py`：默认开启；同 Session 连发开、关两条，第一条尚未结束时第二条已冻结；`wait=True/False` 语义一致。同键重发复用，显式改档冲突。
- `test_session_replay.py`：分别在已接受未执行、已提交引擎、回执已落账三个边界重启，原设置和原费用归属不变。
- `test_generic_model_host.py`、`test_provider.py`：认证线路、自带成对 provider/counter、缺 thinking counter、普通模型均准确报告能力；不支持的显式选项产生零物理请求。

```sh
pt tests/orchestrator/host/test_session.py tests/orchestrator/host/test_session_async.py \
   tests/orchestrator/host/test_session_replay.py tests/orchestrator/host/test_generic_model_host.py \
   tests/orchestrator/host/test_provider.py
```

### 第二步：同一执行者按回合渲染、计量和回放

改 `host/chat.py`、`host/session_chat.py`、`deployment/native_pools.py`、`runtime/assembly.py`、`runtime/deepseek_meter.py`、`runtime/deepseek_tokens.py`。沿引擎入口改 `simple_harness/agents/base.py`、`agents/runtime.py`、`agents/execution.py`、`agents/arp/runtime.py`、`agents/arp/context/composer.py`、`agents/wire.py`，以及 `execution/dispatch.py` 中按绑定读写响应的位置。复用现有 provider serializer、认证计数及私有续接对象。

先写红测：

- `test_chat.py`、`test_arp_thinking_replay.py`：一次 Session 内跑 `开＋工具 → 关 → 开＋工具`。抓真实适配器发给测试 HTTP transport 的 JSON，核对每次开关、effort、输出额度、工具 ID、私有原文字节；关闭请求中无私有字段。Agent、执行库、历史及授权范围连续。
- `test_arp_thinking_replay.py`：重启后从冻结 manifest 重建同一请求哈希；长思考确实增加后续 wire 的计数，共享上界计数器不会漏掉 relay 余量。输入超限在出站前处理。两个并发 Session 取相反档位无串档。
- `test_model_fallback.py`、`test_chat_cancel_recovery.py`：关闭档按现有条件回退；开启档故障没有隐式普通调用；取消不触发重试。已计费的 `length` 尝试保留，后续扩大额度仅在既有条件与回合时限内发生。

```sh
pt tests/orchestrator/host/test_chat.py tests/agents/arp/test_arp_thinking_replay.py \
   tests/orchestrator/host/test_model_fallback.py tests/orchestrator/host/test_chat_cancel_recovery.py \
   tests/providers/test_thinking_mode.py
```

### 第三步：把“请求了什么、返回了什么、花了多少”接到现有审计

改 `simple_harness/providers/chat_stream.py`、`providers/stream_projection.py`、`runtime/delta_router.py`、`host/chat.py`、`host/session.py`、`host/_audit_graph.py` 和 `host/_audit_execution_projection.py`。turn 节点显示冻结意图；物理 attempt 从已有脱敏 wire envelope 投影实际开关、effort、`max_tokens`、请求／回显模型及 fallback 来源。没有实际出站就显示“未出站”；上游没有报告思考或 token 明细就保留原缺失状态。思考正文继续通过现有 `audit.page/content/jsonl` 读取。

先写红测：

- `test_chat_streaming.py`、`test_audit_stream_parts.py`：喂入“仅思考数帧 → 正文 → 结束”，只发一次无文本状态，正文预览逐字节等于安全正文，`first_output_ms` 由正文触发；中断只读到确认偏移。
- `test_audit_physical_attempt.py`、`test_audit_session_end_to_end.py`：从 Session turn 能追到每个物理请求，包括失败、回退和重试。断言 `requested`、线上字段、`reasoning_blocks`、`reasoning_tokens` 可分别核对；开启但上游没回块仍为 `not_returned`。已知费用按 input/output 结一次，未知按原上界，私有 replay 不出现在公开审计。
- 保留 `test_chat.py` 和 `test_session.py` 的公共回执断言，验证新增字段不会改变取消、工具回执和正文的含义。

```sh
pt tests/providers/test_audit_stream_parts.py tests/providers/test_audit_physical_attempt.py \
   tests/orchestrator/host/test_audit_session_end_to_end.py tests/orchestrator/host/test_chat.py \
   tests/orchestrator/host/test_chat_streaming.py tests/orchestrator/host/test_session.py \
   tests/agents/arp/test_arp_thinking_replay.py
```

### 第四步：验证同根升级和手机接入

SDK 侧改 `docs/orchestration-host.md`，增加同根切换测试。验收通过后同次更新 SDK `ARCHITECTURE/ORCHESTRATOR.md`、根 `ARCHITECTURE/AGENT_ORCHESTRATION.md`、`ARCHITECTURE/index.md` 和 `ARCHITECTURE/PROJECT_STATUS.md` 的日期、生产边界和证据。新增或改到的代码注释用中文解释冻结、回放和结算的原因。手机代码在另一台机器，按服务、IPC、GTK 三个实际入口实施，文件名以该仓库为准。

先写红测：

- `test_session.py`、`test_audit_session_end_to_end.py`：用 **opt.235 实际生成并已结清** 的同根样本，升级后旧 turn 和旧物理审计仍可读；新 epoch 在同根创建新 profile 并成功对话。存在未决输入、工具请求或费用时不得假装交接完成。
- `test_chat_long_history.py`：新 profile 上反复切档，持续复用一个执行者；不因切档反复回灌聊天摘要或全量扫描历史。

```sh
pt tests/orchestrator/host/test_session.py tests/orchestrator/host/test_audit_session_end_to_end.py \
   tests/orchestrator/host/test_chat_long_history.py
```

手机发布验收用真实 App 点击，走 `GTK → 本机 IPC → 服务 → Session.send(wait=False) → 春风线路`。固定同一个 epoch，依次测默认开启、关闭、再次开启；其中一次在前一条工具回合执行中切换并立即发送。逐条核对屏幕状态、首个正文、服务回执、物理 wire、工具后续请求、思考块与结算，再重启服务验证偏好和队列恢复。另做一次正常 epoch 交接。截图和脱敏原始证据留在 `.local-test-evidence/`，提交中只放文字结论、场景 ID、索引与 SHA-256。

## 四、数据根、版本与桌面影响

**保留数据根 v2、Session 配置 v4。** 现有根版本见 `storage/data_root.py:13`；Session 配置 v4、协议 v3 见 `host/session_tree.py:20`。`host/session.py:115` 会逐项比较冻结 policy。新偏好保存在 AIPhone 的逻辑会话记录，新增执行参数进入新 turn 的 JSON；能力、状态与回执使用增量字段。无需修改根标记、重写旧 turn 或给历史补造档位。

**只升级可调聊天执行 profile 的合同。** 建议把支持该能力的 Session profile 后缀从 `chat-v3-c2-…` 升为 `chat-v4-c2-…`，同根产生新的 `execution-<profile>.db`。旧 profile 的 tokenizer、driver 指纹和私有回放能力均已冻结，不能在旧文件上冒用新身份。部署前让 opt.235 在当前 epoch 排空待处理输入、工具请求和预留，记录最后回执，然后利用 AIPhone 现有空闲换段机制交接最近 8 轮。**只有升级这一次**使用既有交接窗口；旧段的完整审计继续按原 `store_id/profile_id` 读取。切换开关本身不换段。若同根样本验收失败，应定位具体冲突的冻结身份，不把“删根重试”写成部署步骤。

**桌面 Host 无运行时影响。** 当前桌面在 `backend/deskpet/sdk_adapters/sdk_candidate.py:27` 明确钉 `opt.233`。本功能只向 AIPhone 交付新的 SDK 候选，不改桌面 pin、vendor wheel、安装清单或桌面设置。Mission 和 realtime 的默认行为也不随手机偏好变化。

## 五、AIPhone 交付与待定参数

IPC 最小字段为 `logical_session_id`、`selected`、`revision`、`adjustable`、`available_modes`、`available_efforts`、`reason`。发送响应另带 `epoch_session_id`、`input_id`、`turn_id`、`thinking_requested`、`thinking_resolved`。GTK 以服务确认的设置刷新控件；切换与发送共用服务端顺序，防止用户已经看到“关闭”，下一条却仍按开启发出。在历史页按 `turn_id` 打开审计，显示“用户选择／实际出站／上游返回”三项。**实际发送 `enabled` 证明请求开启，收到的块和 token 明细才证明线路返回了什么。**

默认开启和下一条生效已经拍板。建议只保留两个产品决定：

1. **是否发布强度档和实时思考全文。** 首版建议只发开／关、无文本“思考中…”状态和可展开的审计详情。这已满足用户调节与事后核验。待春风提供可区分的强度证据后，再开放对应选项。
2. **开启档采用 8192 还是 16384 起步。** 用同一手机、模型、工具目录和相近历史长度，对短问答、长回答、至少两次工具调用三组任务做配对测量，对照关闭 8192、开启 8192、开启 16384。分别报告接受到首个思考事件、首个正文、完成的 P50/P95，以及空正文、截断重试、180 秒超时、input/output/reasoning/cache token 和每个成功回合的实际费用。费用含失败及重试，reasoning 不重复计价；若中转没有可靠单价或账单，只报告 token 与耗时差。用这组数据决定起步额度，无须预先猜测“会慢几倍、贵几倍”。