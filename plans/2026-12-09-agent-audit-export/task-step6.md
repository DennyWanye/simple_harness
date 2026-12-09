# 施工任务书：第 6 步（opt.235）「独立任务审计、回合分页枚举、缓存上限」

工作树 `/Users/taiwan/PROJECTS/SimplaHarness/simple_harness/.claude/worktrees/audit-export`（分支 `sdk/audit-standalone`，基于 main `0643af0ee`，SDK 源码版本 opt.234）。先读 `plans/2026-12-09-agent-audit-export/00-PLAN.md`（第三、四节）与 `review-independent.md`。本步来自下游 AIPhone 接入 opt.234 时发现的缺口。**不要改版本号、不要跑发版脚本、不要 commit。**

## 要做
### A. Host 直接创建的独立 Mission / Run 可审计（主要目的）
现状：`host.audit(*, session_id: str)` 的 reader 只授权"该会话或其委派路由可达"的 mission（`src/agent_orchestrator/host/_audit_graph.py`）；Host 直接创建、不属于任何会话的 mission 返回 `not_found_or_forbidden`。定稿计划第三节原本就要求"无 Session 的独立 Mission、独立 SDK Run 分别以任务库、执行库为根"。
要求：
- 公开入口：`host.audit()`（`session_id` 改为可选；不给时返回 Host 级 reader）。Host 级 reader 支持 `AuditScope("mission", id)` 与 `AuditScope("run", id)`；`AuditScope("turn", ...)` 在无会话 reader 上明确拒绝。
- 授权：只读当前 Host 的数据根；用任务库/执行库里已持久化的 tenant / principal（及 mission 的创建归属）与当前 Host 身份核对；**属于某个会话委派的 mission 仍只能经该会话 reader 读**还是也允许 Host 级读取——取"与现有公开读面 `host.events(mission_id)` / mission 查询的授权口径一致"的做法，并在文档写清。猜 id、跨租户、跨数据根一律拒绝。
- 遍历与会话路径共用同一套 `_audit_mission.py` / `_audit_execution.py`（同一件事只留一条路径），manifest 的 `session_id` 为 null，其余语义（只读事务、高水位、keyset 分页、游标过期、content 引用签名、JSONL 与校验、coverage/gaps）完全一致。
- 测试（先写红测）：`tests/orchestrator/host/test_audit_standalone.py`——Host 直接创建的 mission 跑完后，经 `host.audit()` 分页读到 mission/task/attempt/dispatch_intent、各角色的逻辑调用与物理尝试、工具观察、产物；`content()` 可读正文；JSONL 通过 `verify_audit_jsonl`；另一 principal / 另一数据根 / 猜 id 被拒；读取零业务写入；独立 run scope 同理（用现有能创建独立 Run 的最小路径）。

### B. 已提交会话回合的公开分页枚举
现状：`session.history()` 最多返回 50 条（核实代码上限），下游为了补档全部回合只能读私有 `session._store.rows("turns")`。
要求：给 `Session` 增加公开只读分页枚举已提交回合的接口（建议 `session.turns(*, after: str | None = None, limit: int = 100) -> {"turns": [...], "next": str | None}` 或与现有 `history()` 风格一致的签名——以代码现有风格为准），按提交顺序、稳定游标、包含文本与语音回合，字段与 `history()` 的单条一致（不暴露内部 payload）。`host` 上若已有按 session 读历史的入口则同步提供。不改变 `history()` 现有行为。
测试：新增或扩展 `tests/orchestrator/host/test_session.py` 相关用例（>120 条回合分页不重不漏、含语音回合、游标稳定、重开会话后一致）。

### C. reader 缓存上限
`_audit_reader.py`：单个对象渲染后超过缓存预算（16 MiB）时**不进入缓存**（现在会独占缓存直到被挤掉）；补测试断言超限对象读后缓存字节为 0 且仍能正确分块读取（允许每块重新渲染，或流式切片——取最简单且内存有界的做法）。

## 文档
更新 `sdk/simple-harness-sdk/docs/orchestration-host.md`「运行审计」一节（Host 级 reader、授权口径、AIPhone 接入示例补"开始任务入口"的读法）与会话历史一节（分页枚举）；更新 SDK `ARCHITECTURE/ORCHESTRATOR.md`、根 `ARCHITECTURE/` 相关条目（只写已验证事实）。

## 规则
- 仓库根 `CLAUDE.md` 硬约束；测试先行；简单优先，不建持久索引或后台任务。
- 每次修改后联跑：新测试文件 + `tests/orchestrator/host/test_audit_reader.py tests/orchestrator/host/test_audit_jsonl.py tests/orchestrator/host/test_audit_session_end_to_end.py tests/orchestrator/host/test_audit_turn_lineage.py tests/orchestrator/host/test_audit_decisions.py tests/orchestrator/host/test_session.py tests/orchestrator/host/test_session_replay.py tests/orchestrator/host/test_chat.py tests/integration/runtime/test_run_operation_audit_pages.py tests/test_public_api.py`（命令在 `sdk/simple-harness-sdk/` 下 `uv run --frozen --group dev --extra local-capacity python -m pytest -q <文件...>`）。全部 0 失败。禁止整目录/全量。
- ruff / format / mypy 只针对改动文件，不新增诊断；只改本工作树。

## 交付报告（最后一条消息，中文，≤1200 字）
改动文件；Host 级 reader 的签名与授权口径；回合分页接口签名；缓存行为；测试数字；偏差与未决问题。
