# 施工任务书：会话文字聊天的思考强度档位 + 思考内容实时输出（将发 opt.237）

工作树 `/Users/taiwan/PROJECTS/SimplaHarness/simple_harness/.claude/worktrees/audit-export`，分支 `sdk/chat-thinking-levels`（基于 main `2ad538db4`，SDK 源码 opt.236）。**不要改版本号、不要跑发版脚本、不要 commit / push。**

先读：仓库根 `CLAUDE.md`、`plans/2026-12-09-chat-thinking/task-sdk.md` 与同目录 `review.md`（上一轮 opt.236 的设计与评审结论，本轮在它之上演进，方向不变：**思考是一个 Session 文字聊天执行者的固定属性，切换＝下游开新 Session**）。

## 背景（用户决定，2026-12-10）
下游 AIPhone 的界面改成"选模型 + 选思考强度"：思考默认开、默认强度 high，用户只选强度；不同模型的档位不同。DeepSeek 官方文档（api-docs.deepseek.com/guides/thinking_mode、changelog 2026-08-13）：`reasoning_effort` 实际档位 `low / high / max`，默认 `high`；`medium`、`xhigh` 只是 `high` 的别名，`minimal`→`low`，`ultra`→`max`。已在现用线路实测（同一题，思考 tokens）：low ≈ 3.0k、3.3k；high ≈ 3.9k–10.1k（5 次均值 6.7k）；max ≈ 7.8k–13.5k（5 次均值 10.1k）——线路认这三档。

现状：`SessionPolicy.thinking` 只有 `"enabled" / "disabled"`；思考 provider 只有一个，强度写死 `THINKING_EFFORT = "high"`（`host/settings.py`、`host/provider.py`）；会话输出事件流只有 `text_delta`（`host/session.py::_piece`），没有思考内容的实时片段。

## 要做（路径相对 `sdk/simple-harness-sdk/src/agent_orchestrator/`）

### A. 思考强度档位
1. `SessionPolicy.thinking` 的取值改为：`"disabled"` 或一个强度档位名。DeepSeek 模型的档位是 `("low", "high", "max")`。**`"enabled"` 不再接受**（开发期不做兼容：旧值直接报错，错误信息说明可用取值）。默认值保持 `"disabled"`（SDK 默认不变，是否默认开由下游决定）。
2. 档位清单属于模型/线路适配层：在现有 `THINKING_EFFORT` 所在的位置给出"该模型支持的思考强度清单 + 默认档"（DeepSeek：low/high/max，默认 high）。非 DeepSeek 且没有强度概念的思考线路：清单只有一个档（沿用它现在实际发出的强度），不要臆造档位。只留一张表，不要散落多处。
3. 聊天执行者按会话策略里的档位取"思考 provider + 计数器 + 起步输出额度"。每个档位的线上请求必须带对应的 `reasoning_effort`；`adapter_key`/profile 摘要要能区分档位（现在物理尝试的 adapter_key 形如 `…thinking-enabled-v1.effort-high`，延续这个形态）。Mission 用的思考池行为不变（仍是默认档）。实现方式你来定，但要小：优先复用同一个 HTTP client，按档位构造/缓存 provider；不要引入新的抽象层。计数器/tokenizer 是否随档位不同，核实后按最小改动处理并在报告说明。
4. 冻结与摘要：档位进入 `SessionPolicy.public()`，不同档位 `profile_id` 不同；用另一档位重开同一 session_id 报 `session_config_frozen`；子会话沿用父会话策略。
5. 能力与回显：
   - `host.status()["chat"]["thinking"]` → `{"available": bool, "reason": ..., "levels": ["low","high","max"], "default": "high"}`（不可用时 `levels` 为空列表）。
   - `Session.capabilities()["chat_thinking"]` → `{"mode": 当前会话取值, "available": ..., "reason": ..., "levels": [...], "default": ...}`。
   - 聊天回执（`send()` 返回与持久回执）的 `thinking` 字段带本回合所用取值（档位名或 `disabled`）。
   - 请求了清单里没有的档位：构造 Session 时明确报错（含可用清单），零出站请求。
6. `host/session_tree.py`：`CONFIG_VERSION` 升 6（策略公开形状变了；旧会话明确报需要新数据根）。

### B. 思考内容实时输出
7. 会话输出事件流在现有 `text_delta` 之外增加思考内容的实时片段事件 `reasoning_delta`：与 `text_delta` 同一序号空间、同样 `durable=False`、带 `turn_id`、`text`、`generation`。来源必须是 provider 流里已经在解析的思考分段（opt.234 起审计已持久化 `delta.reasoning_content`，找到那条路径，从同一处分发），不要另起一套解析。只对会话文字聊天执行者生效；Mission 不变。
8. 核实并在报告回答：`generation` 在"同一回合多次模型调用"（思考→调工具→再思考）之间如何变化；下游如何据此把两段思考分开（文档里写清楚）。不可见/不透明的思考块（opaque、加密）不得以文本形式外发。

### C. 文档
9. `sdk/simple-harness-sdk/docs/orchestration-host.md` 会话策略与输出事件两节、SDK `ARCHITECTURE/ORCHESTRATOR.md`、根 `ARCHITECTURE/` 相关条目：只写已验证事实（取值、清单从哪来、切换＝开新 Session、`reasoning_delta` 语义）。

## 需要你核实并在报告里回答
- 三个档位的起步输出额度是否都用 `THINKING_DEFAULT_OUTPUT_TOKENS`（32768）；`max` 档思考量约为 `high` 的 1.5 倍，是否需要更高额度或更长回合时限——只给结论和依据，默认不改时限。
- `disabled` 会话的线上请求与改动前逐字节相同。
- 独立 `host.chat()`、Mission 思考池、桌面 Host 用到的公开接口有没有因 `"enabled"` 取值下线而受影响（列出仓库内所有还在传 `"enabled"` 给 `SessionPolicy` 的调用点并处理；`HostSettings.thinking`（Mission 用）不在本轮范围，保持原样并在报告说明两者的区别）。

## 测试先行（先写、确认红、再实现）
- `tests/orchestrator/host/test_session.py`：
  - 三个档位各一轮：抓到的 HTTP 请求体 `thinking` 为 enabled、`reasoning_effort` 等于档位、`max_tokens` 符合预期；回执与 `capabilities()` 报该档位；三个档位 `profile_id` 互不相同且与 `disabled` 不同。
  - `"enabled"`、清单外的档位：构造即报错，零出站。
  - 另一档位重开同一 session_id 报 `session_config_frozen`。
  - `disabled`：请求体与改动前逐字节相同（沿用现有对照用例）。
  - `reasoning_delta`：带思考分段的流式回合，订阅事件流能按序收到 `reasoning_delta`（文本拼起来等于审计 reader 读到的思考全文）与 `text_delta`；两次模型调用的思考可区分；不开思考的会话不产生 `reasoning_delta`。
- `tests/orchestrator/host/test_session_tree.py`：子会话 `thinking` 等于父会话档位。
- `tests/orchestrator/host/test_session_replay.py`：档位会话在工具回合中途重启，恢复后仍用同一档位，不重复出站。
- `tests/orchestrator/host/test_chat.py`：独立 `host.chat()` 行为不变。

## 回归（每次修改后联跑，全部 0 失败；禁止整目录 / 全量）
在 `sdk/simple-harness-sdk/` 下，用上一轮任务书里那条定向 pytest 命令（同样的文件清单，`plans/2026-12-09-chat-thinking/task-sdk.md` 的「回归」一节），外加你新动到的测试文件。ruff / 类型检查沿用仓库现有命令。

## 规则
仓库根 `CLAUDE.md` 硬约束：同一件事只留一条路径、开发期不做旧数据兼容、LLM 负责判断而 Harness 只做约束、注释用中文写原因不写代号；简单优先，不引入新抽象层；只改本工作树；不碰 `src/simple_harness/` 内核（确有必要先停下，在报告里说明原因，不要自行扩大范围）。

## 交付报告（最后一条消息，中文，≤1200 字）
改动文件（每个一句话）；公开接口与字段的最终形状；上面各项核实的结论；测试命令与完整结果行；静态检查；偏差与未决问题。不要写"PASS"之类的结论性判语。
