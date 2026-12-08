# 施工任务书：第 2a 步「非流式、物理尝试与回退」

工作树 `/Users/taiwan/PROJECTS/SimplaHarness/simple_harness/.claude/worktrees/audit-export`（分支 `sdk/audit-export`，第 1 步已提交为 `ecb57ec25`）。定稿计划 `plans/2026-12-09-agent-audit-export/00-PLAN.md`：本次只做第五节 **单元 2a**，涉及第二节 2.2（脱敏边界里"模型适配器出口"和"私有执行与续接"两行）、2.3 的"逻辑调用和实际出站分别计数"、非流式部分的思考识别与表示、"错误在信息缩减前采集"中属于 provider 层的部分。流式（2b）、工具（3）、调用树遍历（4）、公开 reader（5）都不做。

## 额外修正（第 1 步审查意见，非阻断）
`content_store.put_object` 遇到已存在对象时会整份读回大文件并重算摘要；历史里的大消息每轮都会被重读。改为：已存在时只核对 `kind`、`encoding_version`、`byte_length`（完整摘要校验留在读取路径）。补一条测试证明已存在的大对象再次写入不读文件（例如用 monkeypatch 让 `_read_blob` 抛错）。

## 重点要求（来自已裁决的设计）
- **正文和可读思考在适配器出口脱敏一次**，替换现在 `provider_invocations._public_text` 那种"命中凭据整次调用失败（`provider_response_not_durable`）"的行为；保留结构校验。**工具调用参数不在这里脱敏**，按原值交给工具。加密 / 不透明块不跑正则。
- `REASONING_REPLAY` 需要原样回传时，适配器出口分出仅供同 provider 回放的原始私有值；普通下游用脱敏后的思考。回放字节必须与 provider 原样一致。
- 思考识别：`reasoning_content`、`reasoning`、分段对象、签名块、加密块；保留块序、来源字段；别名共现不重复拼接；没有思考时区分 `not_returned` 与 `unavailable`（见计划 2.3 末段的表示）。**思考要持久保存**（用户已定），不再默认丢弃。
- `provider_attempts`：每次叶子出站**前**先提交起始行；主失败备成功记两次；粘性回退直接命中备用只记一次；准入被拒零次。记录实际请求模型、响应报告模型、provider 请求号、时间、usage（缺失用 null，不写 0）、finish、错误。wire 信封（适配器最终发出的应用层 body，含 thinking/extra body 等）用第 1 步的 `store_request_envelope(protocol="wire", projection="audit")` 保存，认证 header 不采集。
- 错误：HTTP 状态归类、坏 JSON 替换之前，保存脱敏后的错误原文 / 响应体、异常类型、状态码、请求号；对外错误契约不变。
- 删除 `model-calls.jsonl` writer、`read_model_calls()`、`host.model_calls()` 及文档旧入口（先 grep 确认无其他调用者；回执里表示数量的 `model_calls` 字段保留）。
- 脱敏规则复用并合并现有三处实现（计划 2.2 末段列出的 `providers/redaction.py`、`observability/secrets.py`、`provider_invocations.py` 的模式），合并到一个共用底层，不要新增第四套。

## 规则（同第 1 步）
- 先读仓库根 `CLAUDE.md` 硬约束；测试先行（先写 `tests/providers/test_audit_physical_attempt.py` 红测并确认失败）。
- 只跑计划单元 2a 列出的测试文件，外加 `tests/execution/test_audit_request_envelope.py`（第 1 步回归）和你新写的测试；命令在 `sdk/simple-harness-sdk/` 下：`uv run --frozen --group dev --extra local-capacity python -m pytest -q <文件...>`。禁止整目录/全量。若需跑别的相关文件，逐个点名并在报告说明理由。现有测试因新契约失败时，改成表达新契约，不保留旧契约。
- ruff check / ruff format --check / mypy 只针对改动文件。
- 只改本工作树；**不要 git commit**；同步更新计划要求的架构文档（SDK `ARCHITECTURE/ORCHESTRATOR.md` 等），只写已验证的事实。
- 计划与代码冲突：取符合目标且最简单的做法，报告里列为偏差。

## 交付报告（最后一条消息，中文）
1. 改动文件清单（每个一句话）。
2. `provider_attempts` 与思考存储的表结构/字段；思考各情况如何表示。
3. 脱敏共用底层在哪里、规则来源、适配器出口如何调用；REASONING_REPLAY 原始值如何保留。
4. 删除了哪些旧入口。
5. 测试与静态检查结果（具体数字）。
6. 偏差与未决问题。
