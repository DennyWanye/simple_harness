# 施工任务书：第 5 步「公开 reader、导出与文档」

工作树 `/Users/taiwan/PROJECTS/SimplaHarness/simple_harness/.claude/worktrees/audit-export`（分支 `sdk/audit-export`；已提交：1 `ecb57ec25`、2a `c42b1b371`、2b `6c847df50`、3 `f3a76376f`、4 `e2cbd3a16`）。定稿计划 `plans/2026-12-09-agent-audit-export/00-PLAN.md`：本次做第五节 **单元 5** 的实现、测试与文档部分（第三节"读事务与分页"、第四节"公开接口"全部）。**不要运行发版脚本 `scripts/release_sdk_opt.sh`、不要生成评审回执、不要改版本号**——发版由审查人在合并后执行。

## 关键要求
- 在 `agent_orchestrator.host.audit` 定义公开契约并由 `agent_orchestrator.host` 导出：`AuditScope`、`AuditManifest`、`ContentRef`、`AuditNode`、`AuditPage`、`AuditReader`（签名见计划第四节）。`session.audit` 与 `host.audit(session_id=...)` 返回同一种 reader；后者只读打开历史账，**不得**触发 `Session.open()` 的恢复、模型、工具、pump。
- 遍历只靠第 4 步存好的编号（`docs/` 与 `step4-delivery.md` 里有边的清单）：用户回合 → 引擎回合绑定 → 执行库 Run / 逻辑调用 → 物理尝试 → 流分段 / 工具观察 / 效果 → 委派 → Mission → 任务 / 意图 / attempt → 子 Agent / 子 Session → 消费与授权边 → 产物；配置、上下文选择、检索、准入决定、费用作为对应节点的 facts。禁止按时间窗、glob、字符串解析猜归属。scope 支持 `turn`、`mission`、`run`。
- 读事务：每个可达库 `mode=ro` + `query_only` 只读打开，记录各库高水位；首读形成**仅当前进程存活**的成员键集合（不复制正文）；分页之间释放读事务。成员键 `(不可变观察时间, store_id, source_kind, source_seq, node_id)` 排序、keyset 分页、不重不漏；节点状态取读取时当前值；首读后新增的节点属于下一次读取。游标过期、重启或 owner 换代报 `audit_cursor_expired`。跨库未闭合、库打不开、绑定悬空进 `gaps`，`coverage` 给 `complete / in_progress / incomplete`。**读操作零业务写入**（测试要断言各库文件与 WAL 不变或无写事务）。
- `content(scope, ref_id, offset, size)`：只返回当前 scope 可达的**审计投影**（公开正文、公开思考、脱敏后的工具参数/结果/错误/人工输入等）；私有执行对象（`private_continuation`、效果私有原值等）不可读；越权、跨 scope、跨数据根代次、猜引用一律拒绝。流分段按已确认偏移读取，不越过引用边界。
- `jsonl(scope)`：与 `page` 共用同一遍历；首行 manifest（含 `sdk_version`、`data_root_generation`、`redaction_version`、各库高水位），随后 node 与按引用去重的 content/chunk（二进制分段 base64，每对象带字节摘要），末行 trailer（节点数、内容对象数、分段数、有效字节数、coverage、gaps、trailer 之前全部 UTF-8 行含换行的 SHA-256）。提供一个校验函数（SDK 内部或公开的 `verify_audit_jsonl`）能离线核对。
- 导出边界再脱敏（来自既有业务表、历史引用、扩展字段），已处理文本用幂等标记避免重复脱敏。
- 费用、用量 facts：逐物理尝试给 input/output/total/cache/reasoning token 与来源；未报告为 null；费用结构按第 4 步 `cost_json`；汇总按权威结算身份去重。
- 文档：`sdk/simple-harness-sdk/docs/orchestration-host.md` 新增「运行审计」一节：概念、权限、coverage/gaps 含义、分页与游标过期处理、JSONL 格式与校验、存储份数与脱敏边界、**AIPhone 接入示例**（只保留手机请求号、SDK session/turn 等编号与手机独有观测；统计/历史/导出改走 reader；删除旧摘要 writer、流推断轮次、`send()` 汇总代替逐次 usage、直读 `sessions/<epoch>/chat/*.db`）。更新 SDK `ARCHITECTURE/ORCHESTRATOR.md` 与根 `ARCHITECTURE/` 相关文件（只写已验证事实）。

## 简单优先
reader 是一个确定性遍历器 + 序列化器。不要新建持久索引、缓存表、后台任务。

## 规则
- 先读仓库根 `CLAUDE.md`；测试先行：先写 `tests/orchestrator/host/test_audit_reader.py`、`test_audit_jsonl.py`、`test_audit_session_end_to_end.py` 红测并确认失败（计划单元 5 断言：小页遍历无重漏、翻页时状态变化、新成员下次读、过期游标、未绑定源、跨主体和跨根越权、损坏 blob、无 trailer、读操作零业务写入；端到端用真实 Session 入口 + 本地可观测 HTTP 模型端点与工具端点，一次请求覆盖：委派、工具调用、一次主模型失败备模型成功、流式思考；对照端点实际收到的请求数/模型/内容摘要与导出逐项一致；第二条请求复用同一 Agent，第一条导出不含第二条内容；再做一次思考中断导出 coverage 正确）。
- **每次修改后联跑累计回归**（`sdk/simple-harness-sdk/` 下 `uv run --frozen --group dev --extra local-capacity python -m pytest -q <文件...>`）：单元 5 新三文件 + `tests/integration/runtime/test_run_operation_audit_pages.py tests/test_public_api.py`，再加 `task-step4.md` 列出的五组以及第 4 步额外加入的 10 个 Host 文件（`step4-delivery.md` 有清单）。全部 0 失败（`simple_harness_memory` 缺失的跳过可接受；若遇 P35 时序不稳定，单独隔离复跑并在报告注明）。禁止整目录/全量。
- ruff / format / mypy 只针对改动文件，不得新增诊断；只改本工作树；**不要 commit**；不跑发版脚本。
- 计划与代码冲突：取符合目标且最简单的做法，报告里列为偏差。

## 交付报告（最后一条消息，中文）
1. 改动文件清单（每个一句话）。
2. 公开 API 最终签名与 `facts` 各 kind 的字段表。
3. 遍历覆盖的边（对照第 4 步清单逐项打勾，未覆盖的说明原因）。
4. 端到端对照结果（端点实际请求数 vs 导出节点数等具体数字）。
5. 测试结果（各组数字）与静态检查。
6. 偏差、未决问题、发版前需审查人确认的事项。
