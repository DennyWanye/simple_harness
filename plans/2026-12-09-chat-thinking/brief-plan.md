# 任务书：会话聊天支持思考模式，且用户可调（本轮只读，只出计划）

工作树 `/Users/taiwan/PROJECTS/SimplaHarness/simple_harness/.claude/worktrees/audit-export`，分支 `sdk/chat-thinking`（基于 main `bb7dddc86`，SDK 源码版本 opt.235，在 `sdk/simple-harness-sdk/src/`）。**本轮只读，不改文件、不跑测试套件。** 输出一份中文实施计划（最后一条消息，Markdown）。

## 用户要求（2026-12-09 已拍板）
1. 手机主会话的**聊天回合要开启思考**（现在聊天不思考，审计里思考永远是 `not_returned`）。
2. **用户可以调节思考**（在手机 App 里调，随时生效）。
背景：用户的总目标是"100% 审计 Agent 做了什么"，模型思考过程要保存；SDK opt.234/235 已把思考分块持久化并经审计 reader 读出。真机实测（opt.235，线路 `https://chunfengapi.com/v1`，模型 `deepseek-flash`）：聊天回合实际出站请求带 `thinking: {"type": "disabled"}`、`max_tokens: 8192`；同线路不带或带 `thinking: enabled` 时会返回 `reasoning_content` 与 `completion_tokens_details.reasoning_tokens`。任务（Mission）走思考池，思考已正常保存。

## 已知线索（请核实）
- `ModelConfig.thinking`（`src/agent_orchestrator/host/settings.py`）只决定"新任务默认开不开思考"。`host/provider.py:96-121` 建两个 provider：plain（DeepSeek 时 `thinking="disabled"`）与 thinking（`thinking="enabled"`, `reasoning_effort=THINKING_EFFORT="high"`）。`host/host.py:617-640` 两个计数器。
- 聊天池是单独的"快速聊天池"：`deployment/native_pools.py` 的 `native_profile_id(..., chat=True)` / `is_chat_profile`；`host/session_chat.py:226` 的 profile 编号 `chat-v3-c2-<policy 摘要>`；聊天执行者可被替换（回执有 `executor_replaced_reason`、`history_reset`，见 `host/chat.py:461`）。
- provider 适配器：`src/simple_harness/providers/openai_compatible.py`（`thinking`、`reasoning_effort`、`REASONING_EFFORTS`、`_THINKING_FIELDS`）；思考回放 `REASONING_REPLAY`（DeepSeek 带工具调用的思考回合需要把 `reasoning_content` 原样回传）。
- 语音（realtime）通道不在本次范围，除非改动会影响它。

## 下游 AIPhone 的事实（另一台机器，你看不到代码）
- 主会话是"一个逻辑会话 + 自动换段（epoch）"：每段是一个 SDK Session（`main`、`main-e0002`…），工具目录变化或回合数到阈值时在空闲时换段，带最近 8 轮交接。所以"切换思考设置导致聊天执行者换代 / 上下文重置"对它是可以消化的，但最好不需要。
- AIPhone 通过 `OrchestrationHost.open(...)` + `Session.open(...)` + `session.send(text, idempotency_key=..., wait=False)` 使用 SDK；手机 App（Rust/GTK）经本机 IPC 调服务。首字延迟对手机体验重要：实时预览走输出流的正文增量。
- 手机数据根刚换成 opt.235 新根。开发期不保留旧数据，但**尽量不要再要求换数据根**；如果必须换，明确写出原因。

## 请输出
1. **现状核实**（file:line）：聊天回合现在如何选 provider / 池 / 计数器 / `max_tokens` / 上下文预算；思考开启后哪些地方受影响（计数器与预算、8192 输出上限是否够思考+正文、流式预览（思考增量是否会被当成正文或阻塞首字）、REASONING_REPLAY 与聊天工具调用多轮、持久化与审计、聊天池的冻结身份/配置版本、用量结算、fallback 模型）。
2. **设计**，回答：
   - "可调"的粒度：建议并论证——按回合（`send(..., thinking=...)`）、按会话设置、还是宿主级设置；调节项是开/关，还是开/关 + 强度（`reasoning_effort`，核实该线路/SDK 支持哪些档位、DeepSeek 兼容线路是否认 `reasoning_effort`；不确定的写明需要真机探测）。目标是用户在 App 里切换后**下一条消息就生效**，不丢上下文、不要求重开会话。
   - 默认值：聊天默认开启思考。
   - 公开接口签名（Session / Host / 设置读写 / 状态查询里如何报告当前档位与可选档位）；非 DeepSeek 模型（不支持思考开关）时的行为（如实报告不可调，不伪造）。
   - 思考开启后的首字体验：思考增量是否对宿主公开为单独的预览通道（让 App 显示"思考中…"或可展开的思考流），还是只在审计里可读；给出建议。
   - 符合仓库硬约束（根 `CLAUDE.md`）：判断交给 LLM、Harness 只管约束与秩序；同一件事只留一条路径；开发期不做旧数据兼容；默认开启；注释中文写原因。
3. **分步实施**（2～4 步，每步改哪些文件、先写哪些红测（文件名+断言）、只跑哪些测试命令；禁止全量回归；审计相关回归至少带上 `tests/providers/test_audit_stream_parts.py tests/providers/test_audit_physical_attempt.py tests/orchestrator/host/test_audit_session_end_to_end.py tests/orchestrator/host/test_chat.py tests/orchestrator/host/test_chat_streaming.py tests/orchestrator/host/test_session.py tests/agents/arp/test_arp_thinking_replay.py`）。
4. **是否需要新数据根 / 配置版本变化**，以及对桌面 Host（仍钉 opt.233，不升级）的影响（应为无）。
5. **AIPhone 接入要点**：服务端如何传设置、App 需要什么 IPC 字段来显示与切换、审计里如何体现本回合的思考档位。
6. **风险与需要用户拍板的点**（例如开思考后每回合变慢/变贵的量级估计方法）。
计划要具体到可以照做，不要空话，不要粘贴大段源码。
