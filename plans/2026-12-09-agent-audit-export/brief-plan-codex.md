# 任务书：为 Simple Harness SDK 设计"Agent 运行审计导出"实施计划（只读，只出计划）

你在 `/Users/taiwan/PROJECTS/SimplaHarness/simple_harness` 仓库（SDK 源码在 `sdk/simple-harness-sdk/src/`，当前 main = `4db430c62`，SDK 版本 `0.13.0.dev20260925+opt.233`）。**本次只读，不改任何文件，不跑全量测试。** 输出一份中文实施计划（Markdown 正文作为最后一条消息）。

## 背景：用户要什么

用户（产品负责人）要求：让 Agent 做一件事以后，能**根据日志 100% 审计 Agent 做了什么**。下游产品 AIPhone（Linux 手机上的 Agent，Python 编排层 `orchestration_runtime` 嵌入本 SDK 的 wheel opt.233）现在自己采了一份摘要轨迹，不完整，且和 SDK 重复存数据。

### 用户 2026-12-09 已拍板的决定（不要再讨论）
1. **由 SDK 新增一个公开、只读的"审计导出"接口**；宿主（AIPhone、桌面 Host）不读 SDK 内部表，也不另存完整副本。
2. **模型思考过程（reasoning）要保存**（现在是开发阶段），要处理各种情况：模型不返回思考、思考字段名不同（如 `reasoning_content` / `reasoning` / 分段 delta）、加密或签名的思考块（只能存不透明数据+标记）、流在思考或正文中途中断、思考特别大、思考里混入疑似凭据等。
3. **工具返回全文要保存**（包括结果变成 unknown 时已拿到的部分，以及大结果）。
4. 数据先全部存本地；容量满了以后再议迁移（本次不做清理/迁移，但设计上要让以后能按"运行"为单位整体搬走）。

### 已知现状（两名调研员 2026-12-09 的结论，请自行核实后再用）
SDK 持久化（`S/` = `sdk/simple-harness-sdk/src/`）：
- 任务库 `orchestrator.db`：`events`（只增，seq/trace_id/mission/task/attempt/actor/payload）+ missions/tasks/attempts/results/artifacts/approvals/actions/imported_usage/tool_calls（`S/agent_orchestrator/storage/schema.py`）。阶段 G 定性为"变更日志"，`observability/business_replay.py` 是一致性核对器。
- 执行库 `execution[-<profile>].db`：`runs`、`run_events`、`provider_invocations`（`request_json` 完整；回复只存公开部分+工具调用；疑似凭据的回复**拒绝写入**，`execution/provider_invocations.py:52-57,175-180`；推理默认丢弃 `:238-258`，只有 `REASONING_REPLAY` 私存 `:320-341`）、`execution_effects`（arguments_json/result_json 完整，但 unknown 时 result 置空 `sqlite/uow_domains/effects.py:358-361`）、`conversation_commands`（raw_payload 处理完被清空）、base_agent 的 journal/context_selections/summaries。
- 会话账 `sessions/<id>/session.sqlite3`：records + events（`host/session_ledger.py`），turns、chat_receipts。
- 错误只留稳定错误码（`host/session_ledger.py:48-51`），异常只记类型名；流式正文不落盘（`host/session.py:1182`）；任务事件流里工具参数只有键名、结果 >32KB 截断（`commit_service_domains/accounting.py`）。
- 公开读接口：`session.events()`、`host.events()`、`session.history()`、`recovery_report()`（恢复清单）、`read_run_operation_audit`（只含元数据/哈希）、`observability.traces/metrics/business_replay`、`output_stream.subscribe`、`ObservabilitySink`（属性默认拒绝，字符串≤256）。**没有面向人的完整轨迹导出。** `simple_harness.execution.sqlite` 子模块是内部的（`S/simple_harness/public_api.py:1-6`）。
- 没有任何清理/保留期代码。

AIPhone 侧（另一台机器，你看不到代码，仅供设计接口时参考）：
- 它需要按"一次用户请求"拿完整时间线：用户输入 → 会话回合 → 委派的子任务(mission/task/attempt) → 每次模型调用（完整请求、回复、思考、用量、时间、错误、重试/回退）→ 每次工具调用（参数、结果全文、耗时、状态）→ 审批 → 产物；有上下级关系（调用树），能分页、能导出 JSONL。
- 它自己只会保留手机独有的信息（首字延迟、设备侧操作、语音），并只存 SDK 的引用编号（run_id / invocation_id / call_id / turn_id / mission_id），用来关联。
- 它现在通过 `send()` 返回值拿 token、通过 `host.output_stream` 推算轮次、只读打开 SDK `sessions/<epoch>/chat/*.db` 读缓存 token——这些在新接口落地后都要改成走公开接口。

## 项目硬约束（必须遵守，计划里要体现）
- 判断交给 LLM，Harness 只管约束与秩序；同一件事只留一条路径；不加"程序先判一道"的旁路（见仓库 `CLAUDE.md`"架构核心思想"）。
- 开发期不做旧数据兼容：不留新旧双分支、不做迁移兼容层；schema 变了就换数据根/明确报错（见 `CLAUDE.md`）。
- 新能力默认开启（不灰度）。
- 注释中文、写"为什么"，不写代号和修复历史；标识符英文。
- 交付必须更新 `ARCHITECTURE/` 与 SDK 文档（`sdk/simple-harness-sdk/docs/orchestration-host.md` 等）。
- 测试：只跑改动对应的测试文件，**禁止全量回归**；发版走 `scripts/release_sdk_opt.sh`（请读它，计划里写清楚发版与 Host 钉版步骤）。
- 不要引入"凭据就拒绝写入整条记录"这种会造成审计缺口的做法——要改成脱敏后写入并标记，具体脱敏规则请沿用 SDK 已有的脱敏工具（找出它们）。

## 请你输出的计划内容
1. **现状核实**：逐条核对上面的"已知现状"，纠正错误，补充遗漏（带 file:line）。特别查清：思考内容在各 provider 适配/流解析里是怎么拿到、在哪里被丢掉的；流中断时已收到的正文/思考在哪里丢；unknown 效果结果在哪里置空；错误原文在哪里丢。
2. **设计**：
   - 存储：思考、流式中断片段、工具结果全文、错误原文分别存在哪张表/哪个库（尽量放进已有的执行库/会话账，避免新增第三套库）；大内容是否用内容寻址文件（给出阈值与理由）；思考各种情况的表示（无思考 / 明文 / 加密不透明 / 部分 / 被截断 / 脱敏过）。
   - 关联：如何把会话回合、任务库、执行库三处的编号串成一棵调用树（需要补哪些外键/字段）。
   - **公开接口**：函数/方法签名、所在模块、返回的数据结构（用 dataclass 或 TypedDict 写出字段），分页方式，JSONL 导出，权限边界（只读、在同一进程内由宿主调用）。说明 Host 和 AIPhone 各怎么调用。
   - 和现有 `read_run_operation_audit` / `observability.traces` / `session.events` 的关系：哪些合并、哪些删掉（同一件事只留一条路径）。
3. **分步实施**：拆成 3～6 个可独立提交的步骤，每步写清改哪些文件、新增哪些测试（文件名+要断言的事情，测试先行）、该步只跑哪些测试命令。
4. **发版与下游**：SDK 发新 opt 的步骤、Host（本仓库 `backend/`）需要的改动（如果有）、给 AIPhone 的接入说明要点。
5. **风险与未决问题**：列出需要用户再拍板的点（如果有），以及性能/容量风险。

计划要具体到可以直接照做，不要空话。篇幅不限，但不要重复粘贴大段源码。
