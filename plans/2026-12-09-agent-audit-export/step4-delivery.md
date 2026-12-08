# 单元 4 交付记录

2026-12-09，`sdk/audit-export`，基线 `f3a76376f`。本次修改位于指定工作树。独立聊天、Session、任务调度与执行库均通过原有业务入口写入关联。公开 reader、游标、分页、JSONL 和发布验收属于单元 5。

## 从父节点定位子节点

下表中的 `store_id` 是数据根内实际执行库的相对路径。每次查找均须同时限定所属库。同一数据根内的不同执行库可以拥有完全相同的 Agent、引擎回合和 invocation 编号。

| 父 → 子 | 所在库与关联 | 单元 5 的读法 |
|---|---|---|
| Session 用户回合 → 引擎回合、预留 | Session 账的 `chat_turn_bindings(session_id,session_turn_id,store_id,profile_id,agent_id,engine_input_id,engine_turn_id,subject_id)` | 按 `seq` 取所有绑定。审批或预算拦截可使引擎行缺席，根据同一 subject 的拒绝事实解释；已预登记且尚未提交可展示为待绑定。 |
| 独立聊天输入 → 引擎回合 | 任务库的同名绑定表保存独立聊天输入及对应预留。提醒采用另一引擎输入号，原回合、提醒和换代记录分别保存。 | 保留提交时的用户键、执行库、引擎键，对每个库独立查找。 |
| 引擎回合 → Agent → Run | 所属执行库 `base_agent_turns_v1.turn_id` 主键 → `agent_id` 外键 → `base_agent_bindings_v1.agent_id` 主键 → 非空且唯一的 `run_id` | 由该 binding 取得冻结配置。同一 Run 的后续用户回合分别展示。 |
| 引擎回合或独立 Run → 逻辑调用 | 执行库的 `provider_invocations.engine_turn_id` 有索引。独立 Run 的记录保存 `run_id` 且 `engine_turn_id IS NULL`。 | 独立 Run 以 Run 为根。 |
| 逻辑调用 → 物理尝试 → 工具、流及内容 | 执行库 `provider_attempts.invocation_id` → `attempt_id`；工具观察有 `invocation_id/physical_attempt_id/call_id/effect_id`；流分段有 `attempt_id,seq`。 | 按 owner、交接和尝试编号读取，保留实际 wire 或 SDK 边界的可见性。 |
| 工具调用 → 委派 → Mission | Session 账 `delegation_calls` 记录 turn、attempt、call、slot 和 `delegation_id`。跨会话路由保存 destination Session。目标 Session 的 `delegations` 保存 `origin_session_id/origin_turn_id/mission_id`。 | 创建已 claimed 且尚无 Mission 回绑时展示 `pending_binding`。同键重放沿原 slot 复用。 |
| Mission → task → attempt 或角色 → 执行 | 任务库 `tasks.mission_id`、`attempts.task_id/mission_id`；`dispatch_intents.mission_id/intent_id/subject_id/role` 定位角色，`store_id/profile_id/agent_id/expected_turn_id` 定位真实执行。 | 任务尚无执行者时保留任务和意图。任务级 Planner 和审阅角色直接挂到意图。按真实角色名展示，含 worker、critic、planner、root_reviewer 等。 |
| 父引擎回合 → 子 Agent、Run | 执行库 `base_agent_delegations_v1.parent_turn_id/child_agent_id/child_run_id` | 沿原生关系读取。 |
| 父 Session 调用 → 子 Session | Session 账 `command_routes.command_id` → `children.command_id/child_session_id`；`delegation_routes.destination_session_id` 指向接收委派的会话。 | 只解析当前主体可访问的目标会话。 |
| 回合 → 已消费结果 → 任务事件 | 消费方 Session 在应用通知的事务内写 `session_audit_edges` 的 `consumes`；源、目标各有 `session_id,id`。结果通知保存 `mission_id/source_event_seq`。 | 用通知的 `event_id` 和精确任务事件序号定位原结果，跨请求保留对原结果的引用。 |
| 审批后的续办输入 → 批准请求 | 保存 action followup 的根 Session 账追加 `authorized_by`，源为输入号，目标为批准请求号，两端带 Session 号。 | 按批准记录解释动作来源。 |
| 逻辑调用 → 选择 → 摘要、检索 | Journal 选择有 `turn_id/provider_request_id/summary_id/recall_ref`；ARP 用 `arp_context_requests.original_request_key/turn_id` → manifest 的 `retrieval_receipt_ref.id` → `arp_context_recalls.recall_key`。 | 根据摘要 ID 读实际文本；从召回结果读候选及排名，从 manifest 读选中块，再核对物理请求信封。 |
| invocation、意图或预留 → 决策与结算 | 准入行保存 Run、引擎回合、invocation、handoff ordinal 以及可得的 Mission、intent、subject；任务库拒绝和预留均按 `subject_id` 找。聊天导入用量保存 `store_id/invocation_id`。 | 独立 Run 在 claim 前被拒也可按 Run 定位。先区分准入、预扣和实际消耗，再按同一结算身份去重。 |
| 任务 → 产物 | 任务库 `artifacts.mission_id/task_id/attempt_id/artifact_id/version/content_hash` | 在所属任务中定位版本和不可变内容引用。 |

同一个编号可出现在不同主体或不同库。单元 5 还需绑定数据根代次、核验权限、标记悬挂引用或不可访问源，并固定分页成员和高水位。观察时间只参与展示排序。

## 用量与费用

普通聊天、Session 以及重启补结都调用 `effective_invocations_for_turns`。在同一执行库的只读事务内，以 `engine_turn_id IN (...)` 和 `handoff_attempt > 0` 选出逻辑调用主键，再通过 `read_effective_provider_invocation` 应用权威的迟到对账。主回合与提醒共用预留，同时拥有独立的引擎编号。未提交输入的预留可供原输入继续使用。回执已经落账的重放复用既有结算。

生产树已删除 `invocation_baselines`、调用集合前后差分、调用 rowid 高水位、下一回合 ordinal 上界和从 request ID 拆 ordinal 的分摊逻辑。已确认 token 以所属库与 invocation 为结算身份；物理尝试保留逐笔明细。对没有可信用量的调用，聊天预留仍按原账务规则结清，预留上界与实际货币费用分开保存。

`provider_attempts.cost_json` 在物理尝试封口时保存冻结单价、pricing key、快照和摘要、来源与计算规则。单价匹配实际请求和报告模型且用量可信时，`amount_micros = ceil(input × input_rate / 10⁶) + ceil(output × output_rate / 10⁶)`。当前价格合同给出计费单位的微单位；具体币种缺失时 `currency` 为空。无价、准入占位零价、缺用量或实际模型不符时记录未知及原因。迟到回执保存唯一可归属的物理尝试号。逻辑结算复用物理价格证据。

## 配置、检索与预算

- 执行库 binding 的 `config_json/config_hash` 是配置来源；单元 5 的公开投影仍需脱敏。Journal 在同一事务内持久化实际采用的摘要并保存其 ID；未检索时检索引用为空。
- ARP 已保存真实召回的跳过原因、候选、排名及入选块。实际出站由该物理尝试的 `visibility` 和 `wire_request_ref` 证明；自定义 provider 只可证明 SDK 交接。任务知识检索沿原生 `knowledge_retrieval` 读取。
- SDK 本地门、Agent 线路槽、部署共享容量及 SDK 硬限额在执行库写 `provider_admission_decisions`。任务预算与旧任务池槽位在任务库的同名表写状态。建立预留之前的预算不足在任务库写 `budget_reservation_denials`，保留申请量、余量和维度，外层回滚后可读。

## 文件清单

下列路径相对 `sdk/simple-harness-sdk/`。

| 文件 | 改动 |
|---|---|
| `src/agent_orchestrator/governance/budgets.py` | 持久化预留拒绝边界，并将聊天导入用量绑定到原执行库和 invocation。 |
| `src/agent_orchestrator/governance/tail_budget.py` | 在建立尾部预算预留前记录尝试数超限。 |
| `src/agent_orchestrator/host/chat.py` | 预登记执行身份、校验提交回执，按实际引擎回合结算普通聊天、提醒和重启后的预留。 |
| `src/agent_orchestrator/host/continuation.py` | 在续办实际应用通知的事务内写入消费边。 |
| `src/agent_orchestrator/host/delegation.py` | 保存委派调用对应的 delegation ID 和跨 Session 的目标编号。 |
| `src/agent_orchestrator/host/inbox.py` | 保存发出任务结果的原始事件序号。 |
| `src/agent_orchestrator/host/session.py` | 关联子会话创建命令，并在成功消费 inbox 的事务内登记消费关系。 |
| `src/agent_orchestrator/host/session_chat.py` | 在本 Session 账本登记绑定，按预留与所属执行库恢复结算。 |
| `src/agent_orchestrator/host/session_ledger.py` | 建立 Session 的回合绑定与只增审计边，实现通知和消费关系同事务提交。 |
| `src/agent_orchestrator/observability/business_replay.py` | 按导入时保存的执行库与调用编号核对用量。 |
| `src/agent_orchestrator/observability/business_replay_inventory.json` | 登记任务库新表、新列和重放归属。 |
| `src/agent_orchestrator/orchestrator/commit_service_domains/attempt_lifecycle.py` | 为 Attempt 保存角色，在 Agent 创建回写事务内冻结并核对完整绑定。 |
| `src/agent_orchestrator/orchestrator/commit_service_domains/mission_lifecycle.py` | 在任务级调度意图创建时记录实际角色。 |
| `src/agent_orchestrator/orchestrator/orchestrator_domains/attempt_dispatch.py` | 从实际选中的 pool 获取执行库路径和 profile。 |
| `src/agent_orchestrator/orchestrator/taskgraph_deployment_manifest.json` | 按真实 wheel 清点当前源码并刷新 NOT_RUN 部署身份。 |
| `src/agent_orchestrator/runtime/action_tools.py` | 在创建获批续办输入的事务内写入 authorized_by。 |
| `src/agent_orchestrator/runtime/legacy_provider_slots.py` | 记录旧任务池槽位等待、放行及拒绝的状态转换。 |
| `src/agent_orchestrator/runtime/provider_budget_guard.py` | 在任务准入和交接复核点保存状态、原因和额度。 |
| `src/agent_orchestrator/storage/data_root.py` | 将标记版本升到 2，使不兼容的旧根在 writer 开启前得到明确拒绝。 |
| `src/agent_orchestrator/storage/schema.py` | 注册第 49、50 版任务库迁移及已绑定派发行的不可变约束。 |
| `src/agent_orchestrator/storage/budget_reservation_denials_v50.sql` | 定义拒绝、准入事实表及 imported_usage 的显式结算身份。 |
| `src/agent_orchestrator/storage/chat_turn_bindings.py` | 定义独立聊天和 Session 共用的绑定字段、唯一键、索引及改删守卫。 |
| `src/agent_orchestrator/storage/source_records.py` | 把尚无 Mission 的任务侧准入事实归到部署时间线。 |
| `src/agent_orchestrator/storage/store_domains/core.py` | 在预留事务回滚后保留原拒绝事实，并启用递归触发器保护已绑定记录。 |
| `src/agent_orchestrator/storage/store_domains/intents_results.py` | 在调度意图的 SQL 读写路径中保留实际角色和执行库绑定。 |
| `src/agent_orchestrator/storage/store_domains/records.py` | 在 DispatchIntent 类型及其序列化中携带新增字段。 |
| `src/simple_harness/agents/context/port.py` | 选择时传递真正采用的摘要，用请求的选择记录关联压缩事实。 |
| `src/simple_harness/agents/runtime.py` | 给 Agent 默认的零价准入占位值作显式标记。 |
| `src/simple_harness/agents/wire.py` | 在 Agent 原生线路槽位等待或被拒时记录所属交接。 |
| `src/simple_harness/execution/admission_audit.py` | 将准入点实际经历的状态、原因及额度写成有序行。 |
| `src/simple_harness/execution/base_agent.py` | 扩展上下文选择记录的摘要与检索引用。 |
| `src/simple_harness/execution/budget.py` | 按冻结价、实际模型和可信用量计算物理费用并区分未知原因。 |
| `src/simple_harness/execution/deployment_capacity.py` | 记录部署共享容量的等待、授予、拒绝和过期。 |
| `src/simple_harness/execution/dispatch.py` | 传递容量决定的调用身份，并据同一交接的物理证据结算逻辑调用。 |
| `src/simple_harness/execution/provider_accounting.py` | 将迟到结算回执关联到可唯一确定的物理尝试和匹配价格。 |
| `src/simple_harness/execution/provider_admission.py` | 记录 SDK 本地并发门的等待与交接决定。 |
| `src/simple_harness/execution/sqlite/base_agent/history.py` | 在同一事务写入采用的摘要及选择，区分同一来源的不同摘要内容。 |
| `src/simple_harness/execution/sqlite/base_agent/schema.py` | 为选择表增加摘要和检索引用，并允许不同摘要版本分别定位。 |
| `src/simple_harness/execution/sqlite/provider_accounting.py` | 实现按引擎回合列出 effective invocation 的共用查询，并定位迟到回执的物理证据。 |
| `src/simple_harness/execution/sqlite/schema.py` | 为执行库建立准入状态表，并为物理尝试增加费用投影。 |
| `src/simple_harness/execution/sqlite/uow_domains/provider_attempts.py` | 在封口事务内持久化价格证据，并提供所属交接的权威费用。 |
| `src/simple_harness/execution/sqlite/uow_domains/provider_invocations.py` | 在 SDK 预算准入拦下逻辑调用时保存 Run 与额度边界。 |
| `src/simple_harness/providers/attempts.py` | 向原生线路门提供当前调用作用域的交接记录。 |
| `src/simple_harness/runtime/consumer_adapter.py` | 将默认 consumer 零价标识为准入占位。 |
| `tests/integration/provider_ledger_fakes.py` | 为内存替身补齐与持久执行库相同的物理费用读取契约。 |
| `tests/orchestrator/full_target/scripted_plans.py` | 使既有任务夹具在创建执行者时提供完整的库与 profile。 |
| `tests/orchestrator/full_target/taskgraph_exec/test_manifest_binding_per_revision.py` | 保留原任务版本守卫并与第 50 版任务库对齐。 |
| `tests/orchestrator/full_target/test_business_replay_inventory.py` | 核对新增字段、决策表的不可变约束与无归属决定的时间线。 |
| `tests/orchestrator/full_target/test_htn_end_to_end.py` | 更新累加式任务库版本断言以涵盖新迁移。 |
| `tests/orchestrator/full_target/test_recovery_coordinator.py` | 更新恢复协议对当前任务 schema 的断言。 |
| `tests/orchestrator/host/conftest.py` | 向宿主用例提供可复用的本机进程身份夹具。 |
| `tests/orchestrator/host/recovery_fixture.py` | 在系统限制执行 ps 时用系统调用及 psutil 读取真实的进程身份。 |
| `tests/orchestrator/host/test_audit_decisions.py` | 覆盖配置、摘要、实际召回及入选、准入转换、物理价格和迟到费用。 |
| `tests/orchestrator/host/test_audit_turn_lineage.py` | 覆盖提交前中断、同 Run 多轮、重放与提醒、分库恢复、任务角色及后续关系。 |
| `tests/orchestrator/host/test_chat.py` | 验证无预留的月额度拒绝能从原聊天输入追到。 |
| `tests/orchestrator/host/test_chat_cancel_recovery.py` | 为跑到任务执行者的聊天取消用例接入真实进程身份夹具。 |
| `tests/orchestrator/host/test_chat_long_history.py` | 核验长期会话只解码当轮调用，且账本不再存基线。 |
| `tests/orchestrator/host/test_continuation.py` | 为续办和进程退出用例提供进程身份，并在合法数据根创建后放入测试文件。 |
| `tests/orchestrator/host/test_session_finish.py` | 使用持久绑定读取结算主体，补全恢复测试环境所需进程身份。 |
| `tests/orchestrator/host/test_session_replay.py` | 验证执行者换代后原用户回合保有两条绑定，并保留原五个进程退出边界。 |
| `tests/orchestrator/host/test_shared_admission.py` | 直接核对两库的调用编号，并分开测试清单与新数据根。 |

文档路径相对仓库根。

| 文件 | 改动 |
|---|---|
| `ARCHITECTURE/index.md` | 增加本单元的架构与证据入口。 |
| `ARCHITECTURE/AGENT_ORCHESTRATION.md` | 更新回合归属、任务关联与当前数据根格式。 |
| `ARCHITECTURE/SDK_EXTRACTION.md` | 更新 SDK 源码与宿主钉版之间的边界。 |
| `ARCHITECTURE/PROJECT_STATUS.md` | 登记源码验收、分支和发布状态。 |
| `sdk/simple-harness-sdk/ARCHITECTURE/ORCHESTRATOR.md` | 记录两类账本、恢复与结算事实。 |
| `plans/2026-12-09-agent-audit-export/step4-delivery.md` | 记录逐文件变更、字段关系、实跑结果和未决项。 |

施工开始前已有未跟踪的 `task-step4.md`，保留原样。

## 红测、累计回归与静态检查

先行测试复现了 Session 保留两个基线值 `[0, 2]`、Journal 缺少 `summary_id`、物理尝试缺少 `cost_json`、后续边缺表等现象。ARP 的真实召回编号在改动前已可遍历。后续还复现并覆盖了普通用户键占用提醒编号，以及准入拒绝无法从原输入追到的问题。

最终在 SDK 目录以 `uv run --frozen --group dev --extra local-capacity python -m pytest -q` 联跑 47 个点名文件，以下按同一份 JUnit 记录分组。全部任务书路径均存在。

| 组 | 文件 | 通过 | 失败 | 跳过 |
|---|---:|---:|---:|---:|
| 单元 4 | 8 | 93 | 0 | 0 |
| 单元 3 | 6 | 172 | 0 | 0 |
| 单元 2b | 5 | 52 | 0 | 0 |
| 单元 2a | 9 | 88 | 0 | 0 |
| 第 1 步 | 9 | 315 | 0 | 14 |
| 追加 Host | 10 | 182 | 0 | 0 |
| 合计 | 47 | **902** | **0** | **14** |

14 项均因缺少可选的 `simple_harness_memory` 跳过。追加文件均位于 `tests/orchestrator/host/`。

| 文件 | 通过 |
|---|---:|
| `test_cancel_scope.py` | 26 |
| `test_chat.py` | 22 |
| `test_chat_cancel_recovery.py` | 5 |
| `test_chat_long_history.py` | 1 |
| `test_continuation.py` | 47 |
| `test_openai_upper_bound_meter.py` | 6 |
| `test_realtime_service_loopback.py` | 27 |
| `test_session.py` | 79 |
| `test_session_finish.py` | 17 |
| `test_shared_admission.py` | 13 |

用量关键字命中的 `test_chat_streaming.py`、`test_realtime_bridge.py`、`test_model_fallback.py` 已分别包含在既定组内。`test_shared_admission.py` 还直接使用了已删除的 rowid 差分辅助函数，因此一并纳入。

58 个改动 Python 文件全部符合 Ruff 格式。`ruff check` 有 130 项诊断，按相同文件和诊断内容对照原 HEAD 的 134 项，没有新增。mypy 使用 `--follow-imports=silent` 点名检查改动文件；测试替身单独调用，以免同一文件因两种测试导入路径被重复加载。结果为 4 个文件有 14 项错误，与原 HEAD 相同。错误集中在 `host/continuation.py`、`host/delegation.py`、`full_target/scripted_plans.py`、`full_target/test_htn_end_to_end.py`。本单元未重排冻结的旧 SQL 或修改无关类型来消除存量诊断。`git diff --check` 通过。

## 偏差、边界与证据

实际部署允许在数据根内设置独立的 evidence_root；任务绑定存所选执行库相对数据根的路径。测试覆盖任务级角色分到两个物理库。Manager 等名称只在有相应真实意图时展示；本次真实 Mission 中验证到了 Planner、Worker、Critic 和 Root Reviewer。跨库创建窗口按已提交状态与空绑定识别，公开的 `pending_binding` 展示属于单元 5。

根标记升为 2 是为了在打开 writer 之前拒绝单元 1–3 的旧格式。已用具有合法代次的版本 1 标记验证拒绝前后文件字节相同。临时 wheel 按官方生成脚本及原有上游证据离线构建，源码清单 875 项，发布门保留 `NOT_RUN`。宿主恢复测试遇到限制执行 `/bin/ps` 时用已锁定的 psutil 读取真实 PID、启动时间、会话及进程组，重新跑了进程退出边界。部署清单测试和文件哨兵均放在合法的数据根生命周期内。

另对 `tests/orchestrator/p35/test_provider_accounting_loop.py` 与 `test_provider_accounting_restart.py` 做整文件补充验证。与其他套件并行时，当前树和原 HEAD 各出现过 9 通过、2 失败；当前树包含断连回合先收到取消和重启用例的超时。原 HEAD 同样可复现断连取消。单跑当前树的重启用例通过；待其他套件结束，原样串行联跑这两份文件 **11 通过、0 失败**。这些测试使用秒级停滞判定，保留并行负荷下的时序不稳定记录。业务重放整文件另有 **16 通过**。以上数字不重复计入指定 47 文件。

原始证据目录为 `.local-test-evidence/2026-12-09/unit4/`。

| 证据 | SHA-256 |
|---|---|
| `files` | `cd3afba2c6a0a4ed722746022a7114c27c57bbe0b04b6f8360a5219b89880c40` |
| `delivery.log` | `d3c2000cf074b1e2629bf5d7e9a1ee40d121e451ba064cb5890a7e2afa7770b9` |
| `delivery.xml` | `ad8dfd44a866fd0abda2d566064b058f26d17c3d1b83316a96e9ddd9413c55d6` |
| `format-final.log` | `c3c36fcff1e28b14cae0ee73be45b9f119bbadb20f7d5eb8ab829feeabf5769d` |
| `ruff-final.json` | `a30cbfdfbb587027c1e5ed2198d0ecb3312fa720d7f044b2ff54ad7a4c84eb2c` |
| `mypy-after.log` | `4c0021c6a1fea29ef1bfb83f7baabc6577ef031f6512417b136fedab0d9597c8` |
| `mypy-fake.log` | `5d4b6d285b77932e3d08212c3b4974d0a803f98ec60408ac6ccf6a063fa6c19e` |
| `mypy-before.log` | `59a8302bc0ff02e23cfd9c80f1ab065303bd1510a64f11b0fcbea7185aa1e3e5` |
| `static-delta.json` | `c2002ce2f42b555e76e8f68e44fe582a9f4376f5f9aeae8d89983f2f7e58a7b6` |
| `source-build.json` | `e14579a1c81a468a078a214af71826744414bb108353ef439c913235f5d231a0` |
| `extra-p35.log` | `651f2e5f614b73d958cb9c47549ff8b3f99ec09108b50adeff133dfa9a353b44` |
| `extra-p35-isolated.log` | `8d99a6bc2f52ca77244ba3c50ce0c93df40f0eadb4f1710f76786eca71a55d99` |
| `extra-restart-only.log` | `7f9ad44b6ea291e3526f6783d831d61bcb0478497b8a16c5597c6049311790a6` |
| `verify-business-replay-final.log` | `b2a917f5b5ffa4789fc0597e17dee86f986d88f8adedc610e8a4f80cb80025dc` |
