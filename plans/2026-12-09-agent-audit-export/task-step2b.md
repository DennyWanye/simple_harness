# 施工任务书：第 2b 步「流式、中断与批量提交」

工作树 `/Users/taiwan/PROJECTS/SimplaHarness/simple_harness/.claude/worktrees/audit-export`（分支 `sdk/audit-export`；已提交：第 1 步 `ecb57ec25`、第 2a 步 `c42b1b371`）。定稿计划 `plans/2026-12-09-agent-audit-export/00-PLAN.md`：本次只做第五节 **单元 2b**（第二节 2.2 末段的跨片段脱敏 4 KiB 上界、2.3 的"流式数据始终追加 SQLite"及思考在流式下的识别与表示）。工具（3）、遍历（4）、reader（5）不做。

## 关键要求
- 流式正文、思考、工具参数碎片、opaque 块、可辨认的错误尾部，按通道分段**只增**写入所属执行库的 `audit_stream_parts`（计划 2.3）；逻辑段 ≈64 KiB，**每 32 KiB 或 250 ms（先到者）提交一批**；短回复与流尾立即 flush；结束后不转存文件、不整段重写。
- **UI 预览发布不等写盘**；写盘器最多一个未确认批次，再多则对新输入施加背压（不堆积多批）。无新字节时计时器也能触发 flush。
- 中断语义：timeout、断连、取消、坏 JSON、错误 SSE 帧、缺 `[DONE]`、半行、UTF-8 半字符——已收到的部分尽力提交，物理尝试标 `partial` 并记最后确认偏移；进程被杀后由恢复流程把开放尝试标为中断，保留最后确认偏移。
- 采集点前移到增量解码边界，不能只在 `accumulator.payload()` 成功后采集。现有 4 MiB / 16 MiB 协议上限仍可让运行报错，但之前已写的分段继续可读。
- 跨片段脱敏：每个文本通道未决前缀暂存上限 4 KiB，超限保守掩码并记 `sensitive_prefix_overflow`；已确认安全的前缀可立即给 UI；opaque 与工具参数执行通道绕过文本脱敏（工具参数审计投影另行脱敏后写分段）。脱敏复用第 2a 步 `src/simple_harness/providers/redaction.py` 的共用底层，不新增第二套。
- 流式结束成功时，逻辑回复与物理尝试的公开正文/思考对象仍按第 2a 步方式各存一份；分段表是流式过程证据，**不要再把同一正文全文另存第三份**——如果分段已经覆盖全文，说明成功回复对象与分段的关系（例如成功时回复对象存全文、分段只保留，或反之），选更简单且不重复的方案并在报告说明存储份数。

## 简单优先（审查重点）
上一步因为过度复杂的去重机制被退回过一次。本步不要引入模板、逐字符还原、复杂状态机；能用"顺序号 + 偏移 + 只增行"表达的就不要更多。

## 规则
- 先读仓库根 `CLAUDE.md` 硬约束；测试先行：先写 `tests/providers/test_audit_stream_parts.py` 红测并确认失败（计划单元 2b 列出的断言：可控时钟、阻塞 writer、子进程终止、时间/字节触发、UI 先于 commit、最多一批未确认、最后确认偏移与 partial、跨块 secret、4 KiB 溢出、UTF-8 半字符、半行、缺 DONE、迟到 usage、超 4/16 MiB、opaque、无文件转存）。
- **每次修改后都要联跑累计回归**（命令在 `sdk/simple-harness-sdk/` 下，`uv run --frozen --group dev --extra local-capacity python -m pytest -q <文件...>`）：
  - 2b：`tests/providers/test_audit_stream_parts.py tests/providers/test_chat_stream_long_reasoning.py tests/providers/test_chat_stream_relay_placeholders.py tests/orchestrator/host/test_chat_streaming.py tests/conformance/test_secret_canary.py`
  - 2a：`tests/providers/test_audit_physical_attempt.py tests/providers/test_audit_redaction.py tests/providers/test_thinking_mode.py tests/orchestrator/host/test_model_fallback.py tests/orchestrator/host/test_generic_model_host.py tests/execution/test_provider_durable_continuation.py tests/integration/test_provider_dispatch_atomic.py tests/agents/arp/test_arp_thinking_replay.py tests/execution/test_audit_request_envelope.py`
  - 第 1 步：`tests/unit/execution/test_provider_invocations.py tests/integration/execution/test_provider_budget_cache.py tests/integration/runtime/test_context_use_durable.py tests/integration/runtime/test_h13_provider_recovery.py tests/agents/test_turn_resume_identity.py tests/agents/arp/test_arp_assurance_review_source.py tests/integration/runtime/test_workflow_cancel_kernel.py tests/integration/execution/test_workflow_launch_admission_h16.py tests/agents/arp/test_arp_schema_v11.py`
  全部 0 失败才算完成（`simple_harness_memory` 缺失导致的 14 项跳过可接受）。禁止整目录/全量。需跑额外文件时逐个点名并说明理由。现有测试因新契约失败时改为表达新契约。
- ruff / format / mypy 只针对改动文件；只改本工作树；**不要 commit**；同步更新架构文档（只写已验证事实）。
- 计划与代码冲突：取符合目标且最简单的做法，报告里列为偏差。

## 交付报告（最后一条消息，中文）
1. 改动文件清单（每个一句话）。
2. `audit_stream_parts` 表结构；批量提交与背压如何实现；UI 预览与写盘的先后关系如何保证。
3. 各中断情况的表示；存储份数说明（流式成功时正文/思考各存几份）。
4. 三组测试结果（具体数字）与静态检查结果。
5. 偏差与未决问题。
