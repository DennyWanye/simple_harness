# 施工任务书：第 3 步「工具全文、错误和人工控制」

工作树 `/Users/taiwan/PROJECTS/SimplaHarness/simple_harness/.claude/worktrees/audit-export`（分支 `sdk/audit-export`；已提交：第 1 步 `ecb57ec25`、2a `c42b1b371`、2b `6c847df50`）。定稿计划 `plans/2026-12-09-agent-audit-export/00-PLAN.md`：本次只做第五节 **单元 3**（第二节 2.2 "审计内容写入"一行中的工具参数/工具结果/人工输入/错误原文、2.3 "工具观察独立于效果结算"与"错误在信息缩减前采集"中工具与 Session 层部分、第三节表格"预算、人工控制、审批与产物"中的人工命令采集）。调用树遍历（4）和公开 reader（5）不做。

## 关键要求
- `tool_observations`：`invocation_id`、实际物理尝试 ID、`call_id/raw_call_id`、可空 `effect_id`、handoff 次数、时间、观察类型、内容引用、完整性。**只增**：UNKNOWN、迟到值、connector `execute/lookup`、对账结果各自追加，不覆写原观察，不改变已有 effect 确定性约束（不因观察到值就把 unknown 判成功，不重发）。
- **工具返回全文保存**（用户已定）：registry、domain runner 的 **1 MiB 校验之前**先存审计全文，再记录实际交给模型的投影（被裁剪/报错的版本）。超时后后台 waiter 拿到的迟到值也要追加观察。effect 建立前就被拒绝/未派发的模型工具提议也要可见。
- 工具参数：执行用原值（不变）；审计观察里存脱敏投影。工具结果、请求体、错误原文、人工输入进入审计时结构化脱敏并标规则名，复用 `src/simple_harness/providers/redaction.py` 共用底层，不新增第二套。
- 大内容沿用第 1 步内容存储（≤64 KiB 内联、更大进 `content/`）；**同一内容只存一份**——如果效果表 `execution_effects.result_json` 已存了同样的原值，说明审计观察与它的关系，避免同字节双存（原值与脱敏投影字节不同则各一份可接受，并在报告说明份数）。
- `report_output_part()`：SDK `ToolContext` 与编排 `ToolCallContext` 同语义，绑定当前调用和尝试；一次性工具在返回处自动记录，无须改造现有工具。
- 错误：handler 异常、工具 registry 异常映射、domain runner 只传类型的地方、Session 错误码投影之前，保存脱敏后的原文、异常类型与 cause、阶段、稳定码；对外错误契约不变。顺带纳入已有 `str(error)[:500]` / `logger.exception` / receipt 中未统一脱敏的出口（计划第二节"导出、广播与日志"行）。
- 人工命令：`conversation_commands.raw_payload_json` 清空前留脱敏审计投影（actor、目标、输入、决定、receipt）；Session connector 与 realtime 直接执行的工具在 Session 账本采集，格式与 `tool_observations` 一致，未经过模型 invocation 的允许 `invocation_id` 为空。

## 简单优先
不要引入模板、复杂状态机或多套表示。能用"只增行 + 引用"表达就不要更多。

## 规则
- 先读仓库根 `CLAUDE.md` 硬约束；测试先行：先写 `tests/integration/execution/test_tool_audit_observations.py` 红测并确认失败（计划单元 3 列出的断言：32 KiB、超 1 MiB、部分输出后异常、无输出超时、迟到值、UNKNOWN 对账、拒绝前未派发、connector 和语音直达、人工命令清空前采集；带 key 的合法工具参数——工具收到原值，导出/广播/遥测/日志均无原值；每例断言实际调用次数）。
- **每次修改后联跑累计回归**（命令在 `sdk/simple-harness-sdk/` 下，`uv run --frozen --group dev --extra local-capacity python -m pytest -q <文件...>`）：
  - 3：`tests/integration/execution/test_tool_audit_observations.py tests/integration/execution/test_effect_reconcile.py tests/orchestrator/host/test_domain_tool_runner.py tests/orchestrator/host/test_authorization_port.py tests/orchestrator/host/test_realtime_bridge.py tests/conformance/test_tool_secret_canary.py`
  - 2b：`tests/providers/test_audit_stream_parts.py tests/providers/test_chat_stream_long_reasoning.py tests/providers/test_chat_stream_relay_placeholders.py tests/orchestrator/host/test_chat_streaming.py tests/conformance/test_secret_canary.py`
  - 2a：`tests/providers/test_audit_physical_attempt.py tests/providers/test_audit_redaction.py tests/providers/test_thinking_mode.py tests/orchestrator/host/test_model_fallback.py tests/orchestrator/host/test_generic_model_host.py tests/execution/test_provider_durable_continuation.py tests/integration/test_provider_dispatch_atomic.py tests/agents/arp/test_arp_thinking_replay.py tests/execution/test_audit_request_envelope.py`
  - 第 1 步：`tests/unit/execution/test_provider_invocations.py tests/integration/execution/test_provider_budget_cache.py tests/integration/runtime/test_context_use_durable.py tests/integration/runtime/test_h13_provider_recovery.py tests/agents/test_turn_resume_identity.py tests/agents/arp/test_arp_assurance_review_source.py tests/integration/runtime/test_workflow_cancel_kernel.py tests/integration/execution/test_workflow_launch_admission_h16.py tests/agents/arp/test_arp_schema_v11.py`
  全部 0 失败才算完成（`simple_harness_memory` 缺失导致的 14 项跳过可接受）。若 `test_tool_secret_canary.py` 等文件不存在，按实际存在的相关文件替换并在报告说明。禁止整目录/全量。
- ruff / format / mypy 只针对改动文件；只改本工作树；**不要 commit**；同步更新架构文档（只写已验证事实）。
- 计划与代码冲突：取符合目标且最简单的做法，报告里列为偏差。

## 交付报告（最后一条消息，中文）
1. 改动文件清单（每个一句话）。
2. `tool_observations` 表结构；观察类型清单；与 `execution_effects` 的关系与存储份数。
3. 1 MiB 前全文保存、迟到值、UNKNOWN、拒绝未派发各如何记录。
4. 错误原文与人工命令采集点。
5. 四组测试结果（具体数字）与静态检查结果。
6. 偏差与未决问题。
