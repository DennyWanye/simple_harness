# 施工任务书：会话文字聊天可选思考模式（方案 B，将发 opt.236）

工作树 `/Users/taiwan/PROJECTS/SimplaHarness/simple_harness/.claude/worktrees/audit-export`，分支 `sdk/chat-thinking`（基于 main `bb7dddc86`，SDK 源码 opt.235）。**不要改版本号、不要跑发版脚本、不要 commit。**

## 已裁决的设计（不要改方向）
同目录的 `plan-A-per-turn-rejected.md`（按回合切换）已被否决：它要改 Mission 共用的 dispatch / ARP / wire 内核。采用方案 B：**思考模式是一个 Session 文字聊天执行者的固定属性**，由会话策略决定；下游用"换一个新 Session（新段）"来切换。不做按回合切换，不碰 `src/simple_harness/`。

## 要做（路径相对 `sdk/simple-harness-sdk/src/agent_orchestrator/`）
1. `host/session.py`：`SessionPolicy` 加 `thinking: str = "disabled"`（只接受 `"enabled"` / `"disabled"`，非法值构造时报错）；进入 `public()`（从而进入冻结比对与 profile 摘要），子会话沿用父会话策略（现状已是 `policy=self.policy`，核实）。
2. `host/host.py`（约 733 行）：保留思考计数器（如 `self._thinking_pool_counter`），与已有的思考 provider 成对可取；没有思考对时为 None。
3. `host/chat.py`：把选 provider / counter / 起步输出额度的三处（约 125、148、155 行）收成一个钩子（如 `_model_pair()`），默认返回现状，`ChatService` 行为逐字节不变。
4. `host/session_chat.py`：`SessionChatService` 覆盖钩子——策略为 `enabled` 时返回思考 provider + 思考 counter + 起步输出 `32768`（与 Mission 思考池一致，见 `deployment/native_pools.py` 约 536-544 行，核实后引用同一常量而不是再写一个数字）；没有思考对时**不得静默降级为不思考**：按现有 `chat_unavailable` 机制给出明确原因（如 `chat_thinking_unavailable`），零出站请求。
5. 能力与回显：`host.status()` 的 chat 段报告会话文字聊天的思考能力（`available: bool`、`reason`）；`Session.capabilities()` 带 `chat_thinking: {"mode": 当前会话模式, "available": bool, "reason": ...}`；聊天回执（`send()` 返回与持久回执）带本回合所用 `thinking` 模式。字段名与现有风格保持一致。
6. `host/session_tree.py`：`CONFIG_VERSION` 升 5（策略公开形状变了；旧会话明确报需要新数据根，不做兼容）。核实协议版本是否需要动，不需要就不动。
7. 文档：`sdk/simple-harness-sdk/docs/orchestration-host.md` 会话策略一节与「运行审计」的 AIPhone 接入说明补充：如何开启、切换＝开新 Session、180 秒回合时限与 `turn_seconds`、思考 provider 没有备用模型包装、审计里从物理尝试的 wire 请求与 reasoning 块核对。更新 SDK `ARCHITECTURE/ORCHESTRATOR.md` 与根 `ARCHITECTURE/` 相关条目（只写已验证事实）。

## 需要你核实并在报告里回答
- 语音（realtime）绑定同一个 Session 时，转写/播报进入文字 Agent 历史的路径是否因聊天执行者换成思考 provider 而受影响（只核实与必要的最小处理，不扩大范围）。
- 后台续办（continuation）回合与用户消息共用同一执行者，因此也会思考——确认并写进文档。
- 思考 provider 的线路超时 900 秒与回合时限的关系；回合超时后已收到的思考分段在审计里可读（已有 2b 的机制，补一条断言即可）。

## 测试先行（先写、确认红、再实现）
- `tests/orchestrator/host/test_session.py`：
  - `enabled` 会话带工具两轮：抓到的 HTTP 请求体含 `thinking` 为 enabled 的线上字段与 `max_tokens=32768`；第二个请求回放了第一轮的 `reasoning_content`；回执与 `capabilities()` 报 `enabled`；审计 reader 读到该回合物理尝试的思考块为 `text / complete`。
  - `disabled` 会话：请求体与改动前逐字节相同（用同一固定输入对照）。
  - 两种模式 `profile_id` 不同；用另一模式重开同一 session_id 报 `session_config_frozen`；没有思考对时 `enabled` 报不可用且零出站请求。
- `tests/orchestrator/host/test_session_tree.py`（或现有等价文件）：子会话策略的 `thinking` 等于父会话。
- `tests/orchestrator/host/test_session_replay.py`：`enabled` 会话在工具回合中途重启，恢复后仍用思考 provider 与同一续接能力，不重复出站。
- `tests/orchestrator/host/test_chat.py`：独立 `host.chat()` 行为不变。

## 回归（每次修改后联跑，全部 0 失败；禁止整目录/全量）
在 `sdk/simple-harness-sdk/` 下：`uv run --frozen --group dev --extra local-capacity python -m pytest -q tests/orchestrator/host/test_session.py tests/orchestrator/host/test_session_tree.py tests/orchestrator/host/test_session_replay.py tests/orchestrator/host/test_session_async.py tests/orchestrator/host/test_chat.py tests/orchestrator/host/test_chat_streaming.py tests/orchestrator/host/test_chat_cancel_recovery.py tests/orchestrator/host/test_model_fallback.py tests/orchestrator/host/test_generic_model_host.py tests/orchestrator/host/test_realtime_bridge.py tests/orchestrator/host/test_audit_session_end_to_end.py tests/orchestrator/host/test_audit_reader.py tests/orchestrator/host/test_audit_standalone.py tests/providers/test_audit_stream_parts.py tests/providers/test_audit_physical_attempt.py tests/agents/arp/test_arp_thinking_replay.py tests/providers/test_thinking_mode.py tests/test_public_api.py`（文件不存在就按实际存在的等价文件替换并说明）。改了 `CONFIG_VERSION` 后受影响的其他测试文件逐个点名加跑。ruff / format / mypy 只针对改动文件，不新增诊断。

## 规则
仓库根 `CLAUDE.md` 硬约束（同一件事只留一条路径、开发期不做旧数据兼容、注释中文写原因不写代号）；简单优先，不引入新抽象层；只改本工作树。

## 交付报告（最后一条消息，中文，≤1000 字）
改动文件（每个一句话）；公开接口与字段；三项核实的结论；测试数字与静态检查；偏差与未决问题。
