# 施工任务书：第 4 步「关联、用量、上下文与审计事实」

工作树 `/Users/taiwan/PROJECTS/SimplaHarness/simple_harness/.claude/worktrees/audit-export`（分支 `sdk/audit-export`；已提交：第 1 步 `ecb57ec25`、2a `c42b1b371`、2b `6c847df50`、3 `f3a76376f`）。定稿计划 `plans/2026-12-09-agent-audit-export/00-PLAN.md`：本次只做第五节 **单元 4**，即第三节"调用树与读取遍历"表格里**写入侧**需要补齐的关联字段与审计事实，以及用 `engine_turn_id` 取代用量切分启发式。公开 reader、分页、JSONL（单元 5）不做——但要保证单元 5 能**只靠已存编号确定性遍历**整棵树。

## 关键要求
- **用户回合 → 引擎回合**：Session 账在每次 submit 前写不可覆盖绑定 `(session_turn_id, store_id, profile_id, agent_id, engine_input_id, engine_turn_id)`，用 `agent.turn_id_for(engine_input_id)` 预登记、回执核对；同键重放复用绑定，nudge、执行者换代各追加一条。
- **引擎回合 → Run / 逻辑调用**：核实 `base_agent_turns_v1.turn_id → agent_id → base_agent_bindings_v1.run_id` 可唯一确定；`provider_invocations.engine_turn_id`（2a 已加）按回合列调用。非 Base Agent 的独立 Run 显式以 Run 为根。
- **用量**：普通聊天、Session 结算与重启恢复共用"按引擎回合读 effective usage"的一条查询；**删除** `invocation_baselines`、rowid 差分、下一回合 ordinal 推算、request ID 切串等启发式（`A/host/session_chat.py` 约 244-263 行一带，以实际代码为准）。逻辑调用与物理尝试的用量按权威结算身份去重，不重复相加。
- **委派 → Mission → 任务执行**：`record_agent_created` 同事务补 `store_id/profile_id`；Planner/Manager/Critic 按 `mission_id/intent_id/subject_id/role` 挂载；跨库创建中间态可识别为 `pending_binding`。
- **子 Agent / 子 Session / 后续回合**：沿用原生字段（`base_agent_delegations_v1`、`origin_session_id/origin_turn_id`）；inbox 消费、审批后续办记 `consumes/authorized_by` 边（只增行，存编号）。
- **配置、上下文、压缩、检索**：可从 binding 读 `config_json/config_hash` 审计投影；context selection 写入时显式保存所用 `summary_id` 与 recall 引用，能关联到 `provider_request_id`；ARP 原生路径的 recall/候选/排名可被关联；区分"检索命中"与"实际进入 wire"。只在真实检索路径记录命中，不虚构。
- **预算**：对内存中的等待或无 reservation 的拒绝，在原准入路径记 `wait_started/granted/denied/expired`、原因与用量边界，一次状态变化一行（只增）。费用：SDK 有冻结单价且匹配实际模型时按计划第四节公式算 `amount_micros` 并记 `pricing_key`/价格来源；否则如实 `unknown`，**不估算**。
- 任务库新增业务字段要同步 `A/observability/business_replay_inventory.json` 与对应表守护测试。

## 简单优先
关联只靠"写入时存对编号"，不要建跨库索引、outbox、投递泵（计划已明确删除）。新增结构尽量是只增行 + 外键/编号列。

## 规则
- 先读仓库根 `CLAUDE.md` 硬约束；测试先行：先写 `tests/orchestrator/host/test_audit_turn_lineage.py`、`tests/orchestrator/host/test_audit_decisions.py` 红测并确认失败（计划单元 4 断言：同一 Run 连续两轮、nudge、换代、同键重放、跨 profile 委派、无模型任务、重启结算均精确归属；库中无 invocation baseline；配置、压缩、实际检索命中/跳过、等待/拒绝、已知单价与未知费用均可从存储编号遍历得到——测试里可写一个最小的内部遍历辅助函数验证"能走到"，但不要实现公开 reader）。
- **每次修改后联跑累计回归**（命令在 `sdk/simple-harness-sdk/` 下，`uv run --frozen --group dev --extra local-capacity python -m pytest -q <文件...>`）：
  - 4：`tests/orchestrator/host/test_audit_turn_lineage.py tests/orchestrator/host/test_audit_decisions.py tests/orchestrator/host/test_session_replay.py tests/orchestrator/p35/test_first_request_budget.py tests/agents/arp/test_arp_index_recall.py tests/orchestrator/step04/test_retrieval_context.py tests/orchestrator/full_target/test_business_replay_inventory.py tests/unit/execution/test_budget.py`
  - 3：`tests/integration/execution/test_tool_audit_observations.py tests/integration/execution/test_effect_reconcile.py tests/orchestrator/host/test_domain_tool_runner.py tests/orchestrator/host/test_authorization_port.py tests/orchestrator/host/test_realtime_bridge.py tests/conformance/test_tool_secret_canary.py`
  - 2b：`tests/providers/test_audit_stream_parts.py tests/providers/test_chat_stream_long_reasoning.py tests/providers/test_chat_stream_relay_placeholders.py tests/orchestrator/host/test_chat_streaming.py tests/conformance/test_secret_canary.py`
  - 2a：`tests/providers/test_audit_physical_attempt.py tests/providers/test_audit_redaction.py tests/providers/test_thinking_mode.py tests/orchestrator/host/test_model_fallback.py tests/orchestrator/host/test_generic_model_host.py tests/execution/test_provider_durable_continuation.py tests/integration/test_provider_dispatch_atomic.py tests/agents/arp/test_arp_thinking_replay.py tests/execution/test_audit_request_envelope.py`
  - 第 1 步：`tests/unit/execution/test_provider_invocations.py tests/integration/execution/test_provider_budget_cache.py tests/integration/runtime/test_context_use_durable.py tests/integration/runtime/test_h13_provider_recovery.py tests/agents/test_turn_resume_identity.py tests/agents/arp/test_arp_assurance_review_source.py tests/integration/runtime/test_workflow_cancel_kernel.py tests/integration/execution/test_workflow_launch_admission_h16.py tests/agents/arp/test_arp_schema_v11.py`
  另外，删除用量启发式会影响 Session 聊天用量的现有测试：用 `grep -rl "invocation_baseline\|usage" tests/orchestrator/host` 找出直接相关的文件，逐个点名加入回归并在报告列出。全部 0 失败才算完成（`simple_harness_memory` 缺失导致的跳过可接受）。若计划列的文件不存在，按实际存在的相关文件替换并说明。禁止整目录/全量。
- ruff / format / mypy 只针对改动文件；只改本工作树；**不要 commit**；同步更新架构文档（只写已验证事实）。
- 计划与代码冲突：取符合目标且最简单的做法，报告里列为偏差。

## 交付报告（最后一条消息，中文）
1. 改动文件清单（每个一句话）。
2. 每条父→子边靠哪个库的哪个字段（表格），以及仍需单元 5 读时处理的地方。
3. 用量启发式删除情况与新的唯一查询。
4. 配置/上下文/检索/预算/费用各记在哪里。
5. 各组测试结果（具体数字）与静态检查结果；额外加入的回归文件清单。
6. 偏差与未决问题。
