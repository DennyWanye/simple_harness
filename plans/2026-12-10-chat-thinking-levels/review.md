# 独立评审：会话思考强度档位与 `reasoning_delta`（opt.237）

评审对象：分支 `sdk/chat-thinking-levels` 相对 main `2ad538db4` 的全部改动。实现者：Codex（gpt-6.2-astra，三轮）。评审者：独立 Claude 子代理（未参与实现，只读；用真实 Session + MockTransport 流式探针与 5 个定向用例复核）。主持与复跑：Claude（主会话）。

## 第一轮评审结论（针对第二轮交付）

总体：隔离、档位、冻结与线上请求正确，无跨会话或 Mission 泄漏；两项阻断须先处理。

阻断：
1. `host/session_chat.py` 的"暂扣可能的凭据字段 + 收尾复核"逻辑达不到它声称的效果。探针输入 `The wifi key is hunter2value-xyz. ` / `I will send {"pass` / `word":"hunter2value-xyz"} now. ` / `Then "arguments": {"q": 1} done. `：审计 `physical_attempt` 会回头遮掉前文字面量，实时前缀已发出收不回（实时脱敏更少）；收尾整段补发又经 `store.public()` 的参数遮盖而丢字；同回合 `stream_part` 与正文 `text_delta` 本就只做流级脱敏（标准自相矛盾）；且一旦出现 `{"token": 5}` 之类片段，其余思考延到调用结束才发，序号排在全部正文之后。
2. 文档写了未验证或不成立的事实（"审计全文一致"；"并发 Session 各自只收到本回合思考"无对应用例）。

应修：内核思考回调无异常防护；注入的思考线路没有 `reasoning_effort` 时会话思考静默不可用；两道档位校验口径不一；若干小项与缺失用例（Mission 无预览、迟到片段丢弃、重建后缓存重置、转发线路非默认档）。

## 裁决（主会话）

- 阻断 1：删除暂扣与收尾复核。`reasoning_delta` 与 `text_delta`、`stream_part` 同一标准（流级脱敏）；字段级脱敏的定稿以审计 `physical_attempt` 为准，下游回合结束后以审计重画。写入文档。
- 注入线路：缺 `reasoning_effort` 或声明值无效 → 会话思考不可用是有意约束（档位名必须来自线路真实声明），原因码 `thinking_provider_effort_undeclared`。
- 内核改动授权范围：`simple_harness/providers/` 内一个可选思考预览回调（默认 None），仅 `reasoning` 频道、已脱敏文本；经模块级 `ContextVar` 按请求号匹配，Mission 请求没有回调。

## 第三轮处理结果（已逐项核对代码）

- `_reasoning_preview` 缩为 26 行：只做回合绑定（`run_inputs` 对上、`_current_input is active`）与原样转发；无私有符号导入。
- `stream_projection.py` 调用思考预览加 try/except，失败只记日志。
- `SessionPolicy` 只校验非空字符串；可用档位由 Session 构造时对宿主 `levels` 的校验决定，清单外档位在冻结配置前被拒、零出站。
- `chat_thinking_status` 返回 `available / reason / levels / default`；注入线路未声明强度给专门原因。
- 新增用例：同档双会话互不串流且宿主全局流无思考文本；活跃会话期间 Mission 无回调；超时/换回合后迟到片段丢弃；预览回调抛错不打断调用；`_rebuild` 前后转发线路 `max` 档请求与缓存重置；注入线路未声明强度。
- 文档按上述口径订正。

## 复跑

主会话在沙箱外复跑 22 个定向测试文件：第二轮 `487 passed`（与实现者报告一致）；第三轮见发版回执所附结果。ruff / format / mypy 由实现者在 18 个改动文件上运行，无诊断。

## 线路实测（2026-12-10，chunfengapi，deepseek-flash，同一题思考 tokens）

low：3011、3292；high：5020、10128、9760、3898、4468（均值 6655）；max：10993、8282、13538、7790、9864（均值 10093）。三档可区分。

## 非阻断遗留

- 旧引擎回合超时且未能取消时，其后续模型调用可能被归到新回合（`text_delta` 现状同样如此，未复现）。
- 真实线路上的分片粒度未测（仅 MockTransport）。

结论：PASS（阻断项已按裁决处理并经代码核对与复跑）。
