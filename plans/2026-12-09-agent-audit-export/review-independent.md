# 独立评审记录：Agent 运行审计导出（分支 sdk/audit-export）

- 评审员：独立子代理（Claude Opus 5.5，只读），2026-12-09
- 范围：`git diff 4db430c62`（第 1～5 步全部改动，含第 5 步工作树）

## 第一轮：VERDICT FAIL（2 个阻断）
1. 审计脱敏在 `audit_text` 模式下把含引号文本送进错误体扫描器，认证类键后接非 JSON 值时从该键遮盖到文本末尾，且仍标 `complete`（`providers/redaction.py:273,370`、`host/_audit_reader.py:163`）。复现：工具读到 `CFG = {"api_key": os.environ["OPENAI_KEY"], ...}` 的源码，`def main` 之后全部丢失。
2. `content()` 每次重建快照、无提示时逐个重渲染成员，`session.audit` 每次新建 reader，分块读大对象 O(n²)（`_audit_reader.py:302,304,329`、`session.py:65`）。

## 修复
- 纯文本改走文本脱敏，认证值按引号/括号/分隔符定界后继续扫描；无法定界时标 `truncated` / `ambiguous_sensitive_tail`；读取侧纯文本不再走 error_body。
- Session/Host 同会话共用 reader；签名引用直接定位来源成员；reader 正文缓存 16 MiB；全局快照上限 128 份、合计 100,000 成员。1.1 MB 对象按 64 KiB 分 18 次读，建图/投影/渲染各 1 次。

## 第二轮复审：VERDICT PASS
- 写入侧与读取侧用原复现输入核对：尾部保留、凭据不可见；无法定界时标 truncated。
- 分块读不重建图、不重渲染；缓存命中仍核对权限、来源成员、文件戳、脱敏规则指纹与损坏。
- 修复 diff 无新阻断。

## 非阻断后续
1. 超过 16 MiB 的单个对象不应进入缓存（手机内存）。
2. 同一 Session 写入中 WAL 变化会让分块读缓存持续失效。
3. `unknown` 类工具观察的 completeness 被写成 `truncated`，审计中区分度下降（效果执行状态不受影响）。
4. `record_tool_proposal` 选叶子尝试的 CTE 三层兜底属启发式残留，应由出站直接携带 attempt_id。
5. `executor.py:282` 路径不传 `provider_request_id`，非 ReAct 驱动的提议缺 invocation 关联。
6. JSONL 每节点新开 SQLite 连接，手机上可批量共用短事务。

VERDICT: PASS
