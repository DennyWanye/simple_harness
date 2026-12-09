# 独立评审记录：第 6 步（opt.235）独立任务审计、回合分页、缓存上限

- 评审员：独立子代理（Claude，只读），2026-12-09；范围：`sdk/audit-standalone` 相对 main `0643af0ee` 的全部改动。
- 审查人复跑：16 个文件 344 通过、0 失败（第 6 步文件 + 审计核心文件）。

## 结论：无阻断问题
1. Host 级授权：Mission 核对租户与第 1 版需求的 `authority_subject`（创建事务内由 Host 主体写入，请求体不可指定），比 `host.events(mission_id)` 更严；猜 id、跨租户、跨数据根一律 `not_found_or_forbidden`。独立 Run 只查已装配 profile 执行库，核激活回执租户、执行会话用户、无 Agent 绑定。遍历不经过 `consumes/authorized_by`，不读会话账；私有续接与效果私有原值仍被投影字段清单排除；正文引用签名域含 `session_id=None`，与会话 reader 不通用。
2. 回合分页：只读连接，核对账内租户与主体，路径穿越被挡；游标无重无漏；字段与 `history()` 一致。
3. 只读与单一路径成立。
4. 缓存：超过 16 MiB 不入缓存，不会错键。

## 非阻断后续
1. 语音回合在输入落账时以空文本、pending 算已提交，回复事后改写；`history_turn` 不带 `response_status`，分页游标越过后下游可能存下空文本。应在文档写明或暴露是否定稿。
2. 保留用户名 `harness-system`：主体若取此名可在 Host 级读到本租户无绑定的系统 Run，应拒绝该保留名。
3. 超限对象每次 `content()` 整体重渲染；`_binding` 在 JSONL 导出时每节点做一次保证根诊断，可按快照缓存。

VERDICT: PASS
