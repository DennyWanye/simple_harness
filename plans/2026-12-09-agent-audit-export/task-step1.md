# 施工任务书：第 1 步「请求信封、内容存储和新数据根」

你在工作树 `/Users/taiwan/PROJECTS/SimplaHarness/simple_harness/.claude/worktrees/audit-export`（分支 `sdk/audit-export`）。定稿计划是 `plans/2026-12-09-agent-audit-export/00-PLAN.md`，**先完整读它**，本次只做第五节表格里的 **单元 1**（第二节 2.1、第一节"`request_json` 切换清单"所列内容）。不要做后续单元的内容。

## 规则
- 先读仓库根 `CLAUDE.md` 的硬约束：开发期不做旧数据兼容（旧列直接删、旧根明确报错，不留双路径）；同一件事只留一条路径；注释中文写"为什么"，不写代号和修复历史；标识符英文；新能力默认开启。
- **测试先行**：先写 `tests/execution/test_audit_request_envelope.py` 的红测（计划里列的断言），确认失败，再实现。
- **只跑计划单元 1 列出的测试文件**，命令在 `sdk/simple-harness-sdk/` 下：
  `uv run --frozen --group dev --extra local-capacity python -m pytest -q <文件...>`
  禁止跑整个 tests 目录或全量回归。若列出的现有测试因本次契约变化而失败，改测试使其表达新契约（删除旧契约断言，不要保留兼容）。如果你认为还需要跑别的相关测试文件，可以跑，但要逐个点名并在报告里说明理由。
- 只改本工作树；不要动主检出 `/Users/taiwan/PROJECTS/SimplaHarness/simple_harness`（工作树外）；**不要 git commit**，改动留在工作区，由审查人提交。
- 遇到计划与代码事实冲突：按"符合计划目标且最简单"的方式处理，并在报告里列为"偏差"写清原因。不要为了绕过问题扩大范围。
- 用 ruff 检查改过的文件：`uv run --frozen --group dev ruff check <改过的文件>` 与 `ruff format --check`；仓库若有 mypy 配置，对改过的包运行 mypy（只针对改动文件）。

## 交付报告（最后一条消息，中文）
1. 改了哪些文件（每个一句话说改了什么）。
2. 新 schema / 新数据根版本是什么，旧根如何报错。
3. 请求信封的数据结构（表结构与关键字段），以及 fingerprint / 幂等如何保持。
4. 跑了哪些测试、结果（通过/失败数）；ruff/mypy 结果。
5. 偏差与未决问题。
