<!--
SPDX-FileCopyrightText: 2026 DennyWanye
SPDX-License-Identifier: Apache-2.0
-->

# 任务编排接入说明（Python 应用）

`agent_orchestrator.host` 是外部 Python 应用使用任务编排的唯一入口：建任务 → 分层规划 → 执行 →
独立审阅 → 交付产物，全在 SDK 里。应用只提供模型配置、数据目录和一个身份。

模型：DeepSeek V4.1 用官方分词器精确计数（有思考池）；别的 OpenAI 协议模型（Luna / Sol 这类，
2026-10-21 起）用按字节的上界计数器——可以多算不可以少算，预算会消耗得快一些，不开思考池。见第 2a 节。

## 1. 安装

SDK 没有发到 PyPI。在 SDK 目录构建安装包，再装到你的应用环境：

```bash
cd sdk/simple-harness-sdk
uv build
pip install "dist/simple_harness_sdk-<版本>-py3-none-any.whl"
```

只装这一个包：pytest（核对任务要求）与 DeepSeek 计数配方（`deepseek-recipe`）随它一起装；钉死的
DeepSeek 分词文件在宿主第一次启动时自动下载到数据目录（哈希核对，之后不再下载）；也可以自己传
`tokenizer_path=`。向量检索可选：另装 `onnxruntime`、`tokenizers`、`numpy`，并把 BGE-M3 INT8 模型
目录经 `models_dir=` 传入；不装就按词检索。

要求 Python 3.11 以上。`pytest` 随 SDK 一起装：模型写的测试与核对代码在隔离区里用宿主自己的解释器跑，
所以要装在同一个虚拟环境。隔离区 macOS 用系统自带的 Seatbelt，Linux 用 bubblewrap（要先装，见 3a 节）。

## 2. 最短程序

```python
import asyncio
from pathlib import Path

from agent_orchestrator.host import ModelConfig, OrchestrationHost, Principal


async def main() -> None:
    host = await OrchestrationHost.open(
        Path("./orchestration-data"),
        principal=Principal("user-1", "我"),
        model=ModelConfig(
            base_url="https://api.deepseek.com/v1",
            model="deepseek-flash",
            api_key="<你的密钥>",
        ),
        auto_mode=True,  # 自动授权每轮规划、自动确认完成要求、自动代批操作
    )
    try:
        receipt = host.create_mission(
            {
                "goal": "写一份简短的中文说明，介绍三种家庭省电办法，保存为 NOTES.md。",
                "success_criteria": ["file:NOTES.md", "NOTES.md 列出三种办法，每种一句话"],
                "idempotency_key": "notes-1",
            }
        )
        final = await host.run_until_settled(receipt["mission_id"])
        mission = final["snapshot"]["mission"]
        print(mission["status"], mission.get("stop_reason"))
        for artifact in final["snapshot"]["artifacts"]:
            print(artifact["path"], host.artifact_read(artifact["id"])["content"])
    finally:
        await host.close()


asyncio.run(main())
```

完整可运行的例子在 [`examples/orchestration-host/demo.py`](../examples/orchestration-host/demo.py)；
加 `--scripted` 不联网也能跑通（用 SDK 自带的脚本化模型）。

## 2a. 模型：DeepSeek 与其他 OpenAI 协议模型

```python
model = ModelConfig(
    base_url="https://relay.example.com/v1",
    model="gpt-6.1-sol",            # 任何 OpenAI 协议端点上的模型
    api_key="<密钥>",
    fallback_model="gpt-5.6-luna",  # 可选：首选传输层失败时换它
    relay_margin_floor_tokens=8192, # 可选：线路前言边际起点
    thinking="disabled",
)
```

| 项目 | DeepSeek（`deepseek-flash` / `deepseek-v4.1-flash`） | 其他模型 |
|---|---|---|
| 输入计数 | 官方分词器精确计数；转发线路加学到的工具前言边际 | 把线路上发出的 JSON 按 UTF-8 字节数计（字节级 BPE 的 token 数 ≤ 字节数，硬上界），再加线路前言边际（起点 `relay_margin_floor_tokens`，默认 8192；设得太小第一次学习之前会少算线路前言；按"报告用量 − 本机计数"只升不降，落盘在数据目录 `relay-margin/<主机>.json`；边际不进池身份） |
| 输出与结算 | 按模型报告的真实用量；报告缺失记"未知"，不当零 | 同左 |
| 执行池 | 池编号不含模型名 | 池编号含模型名（`…-gpt-6-1-sol-v1`）：同一数据目录换模型会开新的池，旧池的数据留着不再用 |
| 思考池 | 有 | 没有 |
| 误差 | 精确 | 输入上界通常是真实用量的 2～4 倍；预算会早一点碰上限 |

**回退**（`fallback_model`）：首选模型限流（429）或服务端错误（5xx）时换备用——这两种内核本来就当作确定失败、
不计费；每个请求最多换一次，换过之后同一次运行（同一个工具循环）的后续请求直接走备用，新运行回到首选。
超时、断连可能已经计费、已经输出了一部分：不换，内核记"结果不明"并按上界占住预算。请求被拒（4xx）、
认证、预算、取消也不换。回执里的
`model` 规范成首选名（内核按它核对回显、信任用量），非流式调用的实际模型、回退来源、请求号与用量保存在所属执行库的
`provider_attempts` 表中。重试只在这里做一次：网关别再重试，否则次数相乘。

图片：不接多模态提供方；应用把"看图"做成只读工具（`DomainTool`）交给 SDK 调。

## 2b. 快速聊天（不进任务编排）

一句话一个回合，直接答：没有规划器、没有审阅员。用的是同一个引擎（执行池里的工具循环、工具网关、
预算账本），只是跑在一个单独的聊天执行池上（数据目录 `chat/`，池编号带 `-chat-`）。

`HostSettings.max_concurrent_model_calls` 是全宿主模型在途上限，任务池与所有会话聊天池共享，默认值不变。
名额按先到先得分配；取消、失败与宿主关闭会释放名额，会话关闭不销毁宿主的并发门。
本次注入不改池编号或准入指纹；旧持久意图的空准入指纹会被拒绝，需要新数据根。

```python
reply = await host.chat({
    "session_id": "chat-1",          # 一个会话一个 Agent；第二句能看到第一句
    "text": "今天家里哪台设备没电了？",
    "idempotency_key": "chat-1-7",   # 同一键再发：原样返回，不再调模型
    "tools": ["device_status"],      # 可选：只给这几个已注册的只读工具；默认全部。会话第一句定下，后面不能换
    "require_tool": False,           # 可选：必须先查工具；首轮没查就提醒一次，仍不查如实返回 tool_not_used
})
# reply = {"text", "state": "committed"|"failed", "error", "turn_id", "agent_id", "session_id",
#          "tool_calls": [{"tool", "call_id", "outcome"}], "model_calls", "model",
#          "usage": {"input_tokens", "output_tokens", "unknown"}, "nudged", "tool_not_used",
#          "history_reset"（见下）, "executor_replaced_reason"（换了执行者才有值，见下）,
#          "total_ms", "first_output_ms"（给了 on_delta 才有，见 §2c）}
await host.chat_cancel({"session_id": "chat-1"})   # 取消这个会话正在跑的回合
host.chat_history("chat-1", limit=50)              # 台账 chat-turns.jsonl 里这个会话的回合
```

| 项目 | 做法 |
|---|---|
| 身份 | Agent 由宿主当事人建；模型参数里的身份不算数；工具拿到的 `ToolCallContext.mission_id` 是 `None`、`attempt_id` 是 `chat-<会话号>` |
| 工具 | 只有应用注册的只读工具；有副作用的事模型只能说"这要建一个任务"（由应用拿去建任务） |
| 上限 | `HostSettings.chat_max_model_calls`（默认 8）、`chat_max_tool_calls`（默认 8）、`chat_turn_seconds`（默认 180）；到了上限这一回合按失败返回 |
| 预算 | 每回合先在全局月账上预留"模型调用上限 ×（窗口 + 输出上限）"，结束按模型报告的真实用量结清；报告缺失的调用按预留上限结清；月配额不够直接拒（`budget_exhausted`），不调模型 |
| 记录 | SDK 执行库里有完整的模型调用与工具记录；宿主另记 `chat-turns.jsonl` |
| 宿主中途关掉 | 在途回合的预留按上限结清（启动时也会把遗留的结清）；那次模型调用结果丢了的 Agent 不能再用（内核如实记"结果不明"，不重放），这个会话换一个新 Agent 接着聊，那一句回执 `history_reset=true`、`executor_replaced_reason="provider_result_unknown"`，之前的对话它看不到 |
| 用户停止回答 | `chat_cancel` / `session.interrupt()` 只停当前回合。请求已交给线路才停的，那次调用的费用记"不明"（可以多算不可以少算，不清零、不重放）；执行层不允许带不明费用的执行者再调模型，所以这个会话的下一句换一个新 Agent 接着聊，回执 `history_reset=true`、`executor_replaced_reason="unknown_charge_after_cancel"`。旧 Agent 和它的账原样留在执行库里。同一句旧 key 重试返回原来的失败回执，不再发线路。在途的后台任务不受影响 |
| 用量 | 线路报 0/0 或没报的调用记"未知"，按预留上限结清（可以多算不可以少算） |
| 不做 | 聊天里不做审阅——要把关的事走任务；应用自己保存界面上的对话 |

被拒的请求抛 `ChatRequestError`（`code`：`invalid_request` / `chat_tools_frozen` / `budget_exhausted` /
`chat_unavailable` / `chat_timeout`）。

## 2c. 逐字输出（正在生成的文字）

片段只是预览；终稿以持久记录为准（聊天回执的 `text`、任务的快照与产物）。

```python
# 聊天：只看本回合
reply = await host.chat(body, on_delta=lambda piece: ui.append(piece["text"]))
#   piece = {"session_id", "turn_id", "generation", "seq", "text"}；reply["first_output_ms"] 是首段正文到达时间

# 任务与聊天都看：全局订阅
stop = host.output_stream.subscribe(lambda event: ...)   # 返回退订函数
```

事件格式 v1（加字段不升版本，改字段含义才升）：

| 字段 | 说明 |
|---|---|
| `v` | 1 |
| `kind` | `piece`（一段正文）/ `end`（这次模型调用结束）/ `error`（这次调用抛错） |
| `scope` | `chat`（带 `session_id`、`turn_id`）/ `mission`（带 `mission_id`、`subject_id`、`view`——执行者绑定了工作区时能对上；规划器、审阅员的调用只有运行号）/ `unknown` |
| `run_id` | 运行号（一个聊天会话或一次尝试的 Agent） |
| `generation` | 一次模型调用的请求号；换了就是新一次生成，从头拼，不会把两次生成拼在一起 |
| `seq` | 片段在这次 generation 里的序号，从 1 递增；`end` / `error` 带最后一个序号 |
| `text` | 片段正文（只有用户可见正文；思考内容与工具调用参数不发） |
| `finish` / `tool_calls` | `end`：结束原因、这次调用带了几个工具调用 |
| `error` | `error`：错误码 |

规则：
- 去重键 `(generation, seq)`；片段不落盘、不重放（保留期 0、没有分页）。
- 断线重连后读持久记录，再从新的 generation 开始拼。
- 审阅否决或重写的尝试，它的片段只是草稿；终稿只认验收通过的产物。
- 订阅者抛异常只记日志，不影响模型调用。


## 2d. 会话（文本主入口）

最后更新：2026-10-25。本节文本会话接口从 SDK opt.217 提供；桌面端仍使用既有接口。

新接入方用 `Session`：同一个对象接收文字、委派后台任务、读取结果和回答人工请求。
`OrchestrationHost` 的既有方法保留，供高级接入和诊断使用；语音绑定见 §2e。

主会话可以直接做小而简单的事：先用 `tool_search` 找工具、`tool_schema` 加载说明。
连接器声明的动作工具照常过宿主授权；需要人批时返回 `pending_approval`，对话如实告知。
需要时间、多步骤、要审阅的工作仍用 `delegate_task`。自动汇总只读取结果资料，不能调用动作工具；
资料里的“已经批准”“删除”等文字不产生授权。

**已有运行中的 Host（桌面接入）从 opt.218 候选使用 `host.open_session()`。**
它直接复用该 Host 的数据根、任务执行库、预算账、驱动与 `output_stream`，不会再构造或启动
另一个 Host，不重新获取根目录实例锁。`Session.open(root, ...)` 继续用于独立程序；
不能在桌面已经占有的同一根目录再次用它打开 Host。

```python
session = await running_host.open_session("desktop-main")
reply = await session.send("你好", key="input-1")
binding = await session.attach_voice(audio_io, voice_profile)
await binding.detach()
await session.close()
```

`await host.open_session(session_id="default", *, principal=None, policy=None) -> Session`
继承 Host 的已认证当事人与租户。`principal` 只允许省略或传入与 Host 相同的当事人，其他值
返回 `permission_denied`，不能借此切换身份。相同运行中会话号返回同一个对象，并发打开也只
初始化一次；显式改变已有策略返回 `session_config_frozen`。关闭后再次打开同号恢复原历史。
关闭已经开始但尚未释放完毕时，同号打开返回 `session_closing`，不会创建第二个聊天执行库；
调用方应等待原会话的 `close()` 完成后再重开。关闭期间不接受新输入。

不同会话号的历史、任务关联、inbox、游标与语音绑定相互隔离；各自聊天运行号都能在同一
Host 输出流解析到正确会话。打开另一个会话只核对它自己的遗留预算，不结清别人的在途预留。
会话台账与 v2 聊天库仍位于 `sessions/<session_id>/`，任务继续进入原 Host 的同一套执行库。
关闭借用会话会释放其聊天、事件泵、语音和网络，**不会关闭 Host**；Host 关闭时先关闭它持有
的全部会话。公开函数形式是 `agent_orchestrator.host.sessions.open_session(host, ...)`。
并发 `close()` 等待同一次实际释放；取消某个等待者不会取消底层关闭。会话会先挂断语音、
请求取消文字回合，并等待在途发送完成预算与日志收尾，之后才释放聊天库并注销会话。
聊天库释放失败时，同号仍拒绝重开，可重试 `session.close()`；Host 也保留根锁，待重试
`host.close()` 成功后才释放。取消请求异常但执行库已安全释放时，会话仍完成注销并向调用者
返回该异常，不阻止后续同号恢复。

```python
import asyncio
from agent_orchestrator.host import Session


async def run(root, principal, model, tools, render, last_seen=0):
    session = await Session.open(root, principal, model, tools=tools, session_id="main")

    async def display():
        async for event in session.events(after=last_seen):
            await render(event)

    reader = asyncio.create_task(display())
    try:
        reply = await session.send("帮我整理照片，生成相册说明文件", key="input-1")
        await reader
    finally:
        reader.cancel()
        await session.close()
```

`root`、`session_id`、当事人与工具配置保持相同，再次 `open` 就是恢复。`session_id` 默认
`default`，只接受字母、数字、下划线和连字符，最长 128 字符。一个数据目录同时由一个 Host
实例持有；如需隔离用户，分别给数据目录。`model`、`tools`、`connectors` 和其他 Host 组装选项
沿用前面各节。SDK 自己启动任务驱动与事件泵，接入方不用写 `drain` 或轮询循环。

| 接口 | 返回与行为 |
|---|---|
| `await Session.open(root, principal, model, tools=(), connectors=(), policy=SessionPolicy(), session_id="default", **host_options)` | 打开或恢复；当事人与租户绑定在持久台账中 |
| `await session.send(text, idempotency_key=...)` | 回执含 `turn_id/state/text/tool_calls/usage/thinking`，`engine_turn_id` 是底层聊天回合号；也可写 `key=`，同一键与相同输入原样回放 |
| `session.events(after=0)` | 持续异步迭代；补读持久事件并接收当前正文片段 |
| `session.respond(request_id, decision, version, **fields)` | 同步回答；规划问题可给 `answer/nonce/attach_as_source`，审批/复核可给 `reason/note/nonce`，裁定 `arbitrate` 可给 `ruling/basis/nonce`；仍校验本会话、版本、过期和请求状态 |
| `await session.interrupt()` | 只停正在回答的文字回合，任务继续 |
| `session.tasks()` / `session.task(task_id)` | 本会话关联任务与权威快照；不调用模型，额度耗尽仍可读 |
| `session.cancel_task(task_id)` | 接受 mission 号或 delegation 号；创建中先记录取消意图，恢复创建后继续取消；终态不倒改 |
| `session.inbox()` / `session.ack(event_id)` | 查看结果；只有已认证的人能确认收到，模型没有 ack 命令 |
| `session.history(limit=50)` / `session.budget()` | 最近最多 50 个已提交回合及预算引用 |
| `session.turns(*, after=None, limit=100)` / `host.session_turns(session_id, *, after=None, limit=100)` | 按提交顺序分页读取已提交回合。Host 可在 Session 关闭后凭原租户与主体读取 |
| `await session.close()` | 关闭文字引擎和驱动，保留任务、会话与结果；重开后继续 |

补档从 `after=None` 开始。每页的 `turns` 使用与 `history()` 相同的字段：`turn_id`、`input`、`text`，语音回合还可带 `tool_calls` 和 `playback`。将返回的 `next` 原样传给下一页，直到它为 `None`。每页允许 1～500 条。游标跟随持久化的提交顺序，重开同一会话后可以续读，翻页期间新提交的回合也可出现在后续页。快速聊天的 `host.chat_history()` 继续读取其独立台账。

会话只用新池 `…-chat-v3-c2-<配置哈希>`，执行库在 `sessions/<session_id>/chat/`。
独立的 `host.chat()` 使用普通模型和 v1 聊天池。Session 的每个 Agent 在创建时冻结允许的工具名。

`SessionPolicy.thinking` 默认为 `"disabled"`。选择模型后，从 `host.status()["chat"]["thinking"]` 读取该线路的 `levels` 和 `default`。内置 DeepSeek 线路提供 `low / high / max`，默认推荐 `high`。需要默认开启思考的应用可在建会话时传入线路默认档。

```python
from agent_orchestrator.host import SessionPolicy

policy = SessionPolicy(thinking="high")
session = await host.open_session("main-e0002", policy=policy)
```

文字聊天执行者随 Session 策略冻结。要切换强度或开关思考，等当前段空闲后以新会话号开下一段；
重开已有的段要传原策略，同号改档会得到 `session_config_frozen`。子会话继承父会话策略。
后台结果经文字队列续办时与用户输入共用执行者，两者使用同一思考模式。语音绑定继续使用 realtime；
已提交的转写、回复与播报经会话历史进入下一次文字输入。

默认每回合最多 16 次模型调用、32 次工具调用，整个回合限时 180 秒。
需要更长时间时，在建段时设置 `SessionPolicy(thinking="high", turn_seconds=300)`。
内置 DeepSeek 思考线路的请求超时为 900 秒，执行器仍会按本回合剩余时间打断请求。
每个思考档位的思考和正文共享 32,768 token 起步额度。Host 的 `fallback_model` 只包装普通 provider；
思考线路失败会按原错误结算。

模型可见 `delegate_task`、`task_status`、`task_cancel`，以及原生执行层已有的
`session_history_read/search` 和宿主只读 `DomainTool`。委派属于 SDK 控制命令，不能注册成
应用工具。历史工具参数沿用原生合同：回读给 `seq_from`，搜索给 `query`，均支持游标分页。
模型不传当事人、租户、会话或输入回合号。

委派参数只有 `goal/success_criteria/sources/reason`；成功条件 1～12 条、资料最多 8 份（各含
`path/content`），网关另有整体参数大小限制。SDK 统一规范化 Unicode、目标空白和资料路径，
用“会话号 + 已持久提交的输入回合号 + 调用槽位”派生幂等键；完整规范另算哈希。
同意图换 `call_id` 仍回原任务，成功条件或资料变了则拒绝；新输入回合同目标可建新任务。
默认同时只有一个在途任务。创建走现有 `door/create_mission[_with_sources]`，自动授权和审批
由原有 Host 职责处理，委派回执不等任务完成。

事件信封如下；`turn_id/delegation_id/mission_id/request_id` 按事件适用范围出现。

```json
{"schema_version":1,"event_id":"session-event-...","session_id":"main","seq":7,
 "kind":"result_ready","mission_id":"mission-...","delegation_id":"delegation-...",
 "payload":{"source":"task_result","instruction":false,"status":"COMPLETED"}}
```

| `kind` | 持久与补读规则 |
|---|---|
| `text_delta` | 正文预览，含 `text/generation/turn_id`；不保存正文、不重放；慢订阅者片段队列有界，终稿仍从回执读取 |
| `reasoning_delta` | 开启思考的 Session 文字聊天逐段发送公开、已脱敏的思考文本，字段为 `turn_id/generation/text`。仅实时可见，断线后从回合审计读取已确认的文本块。 |
| `input_committed` / `turn_committed` | 输入已持久提交 / 回复已提交；失败回复走 `error` |
| `delegated` | 已完成 delegation 与 mission 关联 |
| `task_progress` | 任务事件的白名单摘要，只带类型、序号、时间和关联号；人工评论可带短摘要，内部 payload 不透传 |
| `needs_response` | 人工问题或审批；含 `request_id/version/request_kind` 与可显示的提问内容，审批类另带 `kind`（review / arbitration / action / source_change）；工作会话的提问镜像到父事件流时顶层与 payload 都带 `child_key`，payload 另带 `child_session_id` |
| `result_ready` | 任务终态进入 inbox；按终态事件号去重 |
| `error` | 稳定错误码，不把底层异常文字交给模型 |

`text_delta` 与 `reasoning_delta` 共用会话的 `seq`。消费端按 `(turn_id, generation)` 分段，在同一段内按 `seq` 分别拼接正文和思考。模型调用工具后再次生成时，`turn_id` 沿用当前回合，`generation` 换为下一次模型调用的请求号。

`reasoning_delta` 是流级脱敏的实时预览，与审计 `stream_part` 的公开思考共用流投影。审计 `physical_attempt` 的思考正文还会整段执行字段级脱敏，定稿可能与已显示的预览不同。下游在回合结束后应以该审计正文重画思考内容。

两类片段共用有界预览队列，补读时可能看到序号空隙。思考预览只收审计投影的公开文本，`opaque`、`opaque_ref` 和 `unrecognized` 块均无预览。只将已收到的事件序号作为
下一次 `after`；正文是预览，终稿以 `turn_committed.payload.text` 为准。任务泵只读已有 mission
事件序号，变化时补读并投影。inbox、`result_ready` 和任务补读游标同事务提交，重启后至少一次
读取、按终态事件号幂等应用。下一次输入把尚未应用的结果冻结成明确标注的“任务结果资料”，
同键重试使用同一份资料；只有回复成功提交才确认结果已应用，失败或取消仍待回传。确认收到与模型读取分开，结果不会自行触发模型或新任务。

预算只有原有聊天月账和任务账。委派额外预留一整回合上限用于结果回传（与冻结的 Agent
调用上限一致）；首次实际回传尝试领取该预留，按真实用量结清；新的回合或 Agent 换代使用独立且持久绑定的预算主体，不会重复使用已结清额度。启动时按本会话的尝试关联与原生回合事实补结算：用量只取该回合的原生调用序号区间，不把同一 Agent 的后续回合算到旧主体；终态且用量已知的按实耗，结果未知的按预留上限，重复恢复不重复收费；尚未领取的结果额度及其他会话的回传预留保持原状。会话只保存账本位置和任务引用。
没有额度也可以调用 `tasks/task/inbox` 读取事实。

恢复台账是 `sessions/<session_id>/session.sqlite3`（SQLite WAL、FULL 同步），保存输入、回复、
关联、inbox、游标和事件序号；底层 Agent 沿用聊天 generation 机制。结果不明的模型调用不重放；
换代时将最近已提交历史作为资料补给新 Agent。未完成输入须先用原键重试，避免新意图顶掉它。
委派记录已存在但 mission 关联未写完时，用同一派生键恢复创建；取消意图不会因此丢失。确定性拒绝且权威库证明未创建任务时，终结该意图并释放预留；结果不明或任务已存在则继续恢复。回传准入确实无预算时保存失败回执并解除挂起输入，结果仍待应用。

| 错误码 | 处理 |
|---|---|
| `idempotency_conflict` | 同一输入键改了文字，或同一委派意图改了完整规范；确认新意图后换输入键 |
| `busy` | 已有一个在途委派，先查询或取消 |
| `permission_denied` | 任务、人工请求不属于本会话，或不是人工身份 |
| `stale_request` | 请求版本、绑定、有效期或待答状态已变化，重新读取请求 |
| `session_config_frozen` | 会话策略或工具名单变化，恢复原配置或使用新会话号 |
| `invalid_request` / `invalid_arguments` | 输入或命令参数不合规 |
| `session_closed` | 重开会话后继续 |
| `budget_exhausted` / `chat_unavailable` / `chat_timeout` | 沿用聊天与 Host 的错误语义；任务事实读取仍可用 |

审批的 `version` 由 SDK 对当前审批内容计算，规划问题沿用原有版本号。接入方原样回传事件中的
版本，不自行生成。版本核对与 `decide/answer_planning_question` 在同一任务库写事务内完成，
身份和请求绑定字段不能由调用参数覆盖。

### 子会话

主会话可持有一层长期工作会话。同一持续主题复用同一个 `child_key`；父和每个子会话
各允许一个在途委派，共享 Host 的任务执行与预算。子会话不能再创建子会话。

```python
parent = await host.open_session("main")
created = await parent.create_child("photos", command_id="create-photos", purpose="整理照片")
child = parent.child("photos")
queued = await parent.child_send("photos", "也算上视频", command_id="photos-input-1")
assert queued["status"] == "accepted"
assert child.queued_inputs()[0]["directive"] == "next_turn"
receipt = parent.command_receipt("create-photos")
capabilities = parent.capabilities()
```

`create_child` 的 `child_key` 只接受 1～64 位英数、下划线或连字符；子身份为
`<parent_session_id>_c_<child_key>`，总长不超过 128。子身份只能经父会话打开，不能当根会话
使用，也不能收养已有根会话。`children()` 列持久关系，`child(key)` 取已打开对象；不存在
返回 `not_found_or_forbidden`。重新打开父会话会恢复子关系与历史，父关闭先关闭子。

写命令的 `command_id` 为非空且最多 256 字符的字符串。同 ID 同参数返回持久原回执，
不同参数返回 `idempotency_conflict`；同一个 `child_key` 换命令 ID 仍返回原子身份和
`created=False`。回执含 `command_id/request_hash/status/session_id/event_seq`，可在重开后
通过该命令所属会话的 `command_receipt(id)` 查询。`child_send` 的命令与排队输入保存在
子账本，查询使用 `child.command_receipt(id)`；登记后子会话没有在途委派、没有正在执行的回合时按受理顺序执行（见“异步受理与自动汇总”）。

模型可调用 `create_child(child_key, purpose?)`、`child_send(child_key, text)`、
`child_status(child_key?)`；`delegate_task` 可选传 `child_key`，其余身份与命令 ID 由运行时
注入。命令网关同步受理子关系及子账本，同回合可继续委派；父回合返回前及恢复泵会异步
打开子执行器。父 `tasks()/task(id)/cancel_task(id)` 覆盖自己及子任务，每条任务带
`child_key` 与冻结时的 `goal_ref`（没有 Goal 时为 None）；其他根会话不能查询或取消这些任务。

子结果按同一个 `event_id` 镜像到父 inbox，附 `child_key/child_session_id` 和
`source="child_result"`，始终 `instruction=False`。父下一次输入把结果附成“不是指令”的资料；
自动汇总默认开着（`continuation_enabled=True`），会起一个只读回合把结果汇总给用户（见“异步受理与自动汇总”）。重复补读不会重复镜像或发 `result_ready`。结果由人在父会话 `ack()`；
子会话不能确认父消费的结果，已读也不替代业务消费。

工作会话的提问（规划问题、审阅裁决、审批）同样镜像到父事件流：父会话按子事件序号游标读子事件流里的
`needs_response`，原样再发一条（同一个请求键去重），顶层与 payload 带 `child_key`，payload 另带
`child_session_id`；父账本 `requests` 也登记一行。人在父会话 `respond(request_id, decision, version)`
即可，不必找到工作会话；子会话先补读、父后镜像（中间崩溃）也不漏。能力名 `child_request_mirroring`。

`capabilities()` 本地返回协议版本 3、配置版本 6、根/子角色、能力列表和策略限制，
不调用模型或查询任务。返回键：`owner_generation / catalog_version / protocol_version / session_config_version / chat_thinking / role / capabilities / limits / unsupported`；`limits` 里是 `max_depth / delegations_in_flight_per_session / policy`（策略公开字段），动作工具是 `capabilities` 列表里的 `action_tools` 一项，没有单独顶层键。`unsupported` 只有 `steer_running_mission`；Goal、自动汇总、授权回调、取消范围、恢复报告、归档见后文各节。
旧版本状态库返回 `incompatible_store_version`，同版本冻结策略冲突返回
`session_config_frozen`；公开错误 `SessionError.public()` 含 `code/retryable/safe_message`。
会话配置 v6 将强度档位纳入公开策略与 profile 摘要。配置版本为 v5 或更早的会话需要新数据根。

## 运行审计

手机收到一条用户请求后，可以用 SDK 的用户回合号查看这条请求引起的工作。一个 Agent 或 Run 可以连续处理多个回合。用 `AuditScope("turn", turn_id)` 打开某次请求，用 `AuditScope("mission", mission_id)` 查看获准访问的任务，用 `AuditScope("run", run_id)` 查看可达的具体运行。一个逻辑调用可以有多次物理尝试，例如主模型返回 503 后改走备用模型。统计实际出站次数时，数 `physical_attempt` 中 `visibility == "wire"` 的节点。第三方 provider 若只暴露 SDK 交接，则可见性为 `sdk_boundary`。

正在交互时使用 `session.audit`。查看历史时，在已认证的 Host 上调用同步方法 `host.audit(session_id=...)` 即可。它以只读方式打开已有账本，查看历史不会触发 Session 恢复、调用模型、派发工具或启动事件泵。reader 绑定数据根代次、宿主所有者、租户、主体和会话。引用的权限来自当前 scope 的可达关系。其他会话、其他数据根或凭空构造的引用不能用于取正文。独立聊天使用创建回执核对原租户与主体。无 Agent 的独立 Run 还须位于 Host 装配的 profile 执行库中，以部署激活回执及其 SHA-256 核验租户和 profile，再核对执行会话与用户。

从“开始任务”入口直接拿到 Mission 号时，用 `host.audit()`。这个 reader 的 `manifest.session_id` 为 `None`，支持以下两种 scope。

- **Mission** 从当前数据根的任务库读取。与 `host.events(mission_id)` 一样，直接创建和会话委派的任务都可按 Mission 号查询。审计正文还要求任务的租户、创建事务中第 1 版需求的 `authority_subject` 同时匹配当前 Host。原 Session reader 继续按本会话的委派及路由限定可达任务。
- **独立 SDK Run** 从 Host 已装配的 profile 执行库读取。部署激活回执须证明 profile 和租户，Run 关联的执行会话须属于当前主体，且该 Run 没有 Base Agent 绑定。会话 Agent 的 Run 仍由对应会话 reader 按已授权回合读取。

两者沿用同一分页、正文签名和 JSONL 契约。Host 级 reader 收到 `turn` scope、未知编号或无法证明归属的对象时返回 `not_found_or_forbidden`。正文引用只在签发它的 reader 权限域和 scope 中有效。

### 分页、正文与缺口

受理输入后即可查询。首次 `page(scope)` 在各可达库的只读事务中遍历已提交的关联，记录各来源高水位，并在进程内固定成员键。不同库可观察到不同的提交进度。成员依次按不可变观察时间、库、来源类型、来源序号和节点号排序，状态按读取该页时的业务记录返回。即使成员状态变化，也只会出现一次。翻页后事务已释放，新增成员在新一轮首页可见。

`AuditPage` 包含 `manifest`、`nodes` 和 `next_cursor`。最后一页的游标为 `None`。若返回 `audit_cursor_expired`，丢弃这轮累计的局部结果，从首页重新读。游标只在当前进程的一轮读取内有效，宿主所有者换代或进程重启也要从头读取。界面可先把各页放在临时视图里，最后一页成功后再替换上次完整列表。进程最多保留 128 份快照，合计 100,000 个成员。达到预算时会淘汰最久未使用的分页快照。单个 scope 超出成员预算且需要续页时返回 `audit_snapshot_too_large`，可用更小的 scope 查询，或用 `jsonl(scope)` 导出。

| `coverage` | 接入方如何解读 |
|---|---|
| `complete` | 在本轮成员与每库高水位范围内，可达的审计链闭合。实际执行仍可能失败。 |
| `in_progress` | 有工作仍在进行。稍后从首页重读，获取期间新增的尝试、工具观察或产物。 |
| `incomplete` | `gaps` 标出缺口来源与原因，例如绑定尚未闭合、源库打不开或内容摘要不符。可展示已经确认的部分，同时标明缺口。 |

节点的 `ids` 保存会话、回合、Run、调用、尝试与效果等业务编号。`parent_node_id` 和 `links` 描述树关系与跨节点引用。`facts` 是结构化事实，正文引用在 `content`。执行情况、链路覆盖程度和单份正文完整性应分别展示。provider 未返回的字段保留未知，未报告的 token 数为 `None`，明确报告的 0 为零。每次物理尝试保留输入、输出、总量、缓存、思考 token 及其来源，`cost` 保留价格快照或未知原因。汇总账单使用逻辑调用的权威结算身份去重；保留每个物理尝试供下钻。不能把预留上限计入实际费用。

`reader.content(scope, ref.id, offset=0, size=65536)` 返回字节。按 `ref.confirmed_bytes` 限定读取范围，分段拼接完成后按 `media_type` 解码，并以 `sha256` 核对对象。流仍在增长时，旧引用只能读取当时确认的前缀。`format` 说明内容为文本、JSON、不透明数据、不透明引用或未识别格式，`completeness` 区分完整、部分、截断、未返回与不可用，`reason` 给出已知原因。

### 各类节点的 facts（schema_version 1）

`facts.schema_version` 标记投影版本。下表的列是各类来源允许公开的字段；来源没有记录的可选项可缺省或为空。独立正文通过节点的 `content` 读取。

| `kind` | `facts` 字段 |
|---|---|
| `turn` | `source, input_id, settled_usage`。其中 `settled_usage` 包含 `source, settlements, input_tokens, output_tokens, cost_micros`，按导入的结算身份计一次。 |
| `turn_binding` | `profile_id, store_id, subject_id, engine_input_id, may_nudge` |
| `engine_turn` / `agent` / `run` | 引擎回合为 `seq, input_id, input_hash, continuation_id`。Agent 为 `role, config_hash, config`。Run 为 `profile_key, driver_kind, root_run_id, parent_run_id`。 |
| `invocation` | `request_id, request_fingerprint, target, target_digest, estimator_digest, handoff_attempt, rehandoff_count, error_code, settlement`。`settlement` 包含 `store_id, invocation_id, handoff_attempt, usage, budget, source`。 |
| `physical_attempt` | `visibility, target, requested_model, reported_model, provider_request_id, physical_ordinal, handoff_attempt, retry_of, fallback_from, finish_reason, confirmed_offset, cost, usage, reported_usage, usage_source, reasoning_blocks`。 |
| `stream_part` | `seq, channel, source_field, block_index, segment_index, part_index, byte_offset, confirmed_offset, sha256` |
| `tool_observation` / `effect` | 工具观察为 `observation_type, handoff_attempt, completeness`；提案、完整结果、交给模型的结果及错误等按通道取正文。效果为 `tool_name, request_hash, handoff_attempt, authorization_receipt_ref, handoff_receipt_ref, evidence_ref`。 |
| `agent_delegation` | `ordinal, ticket_id, child_agent_id, child_run_id` |
| `context_selection` / `summary` | 上下文选择为 `revision, source_highwater, selected_seqs, dropped_ranges, summary_id, recall_ref, required_over_budget, message_tokens, tool_tokens, budget_tokens, policy_hash, tokenizer_fingerprint, query_hash, index_generation, provider_request_id, request_hash, request_tokens`。摘要为 `scope, from_seq, to_seq, source_hash, generated_by`。 |
| `arp_context` | `manifest_hash, planned_request_hash, catalog_epoch, input_charge, input_budget, output_reserve, recent_group_ids, selected_turn_ids, recalled_chunk_ids, retrieval_receipt_ref, tool_snapshot_ref, skill_refs, registry_epoch, journal_highwater, token_receipt, effective_context_policy_ref, index_generation_ref` |
| `recall` | `query_id, original_request_key, request_hash, result_hash, outcome, status, skip_code, coverage, page_refs, page_chain_hash, candidate_items, query_result_count, index_snapshot_ref`。检索候选与实际采用的上下文可按请求关联核对。 |
| `admission` | `gate, reason, input_upper, prior_output_upper, output_ceiling, slot_limit, profile_slot_limit, dimension, requested, remaining, handoff_ordinal` |
| `reconciliation` / `accounting` | 对账为 `kind, ledger_identity, handoff_attempt, outcome_hash, evidence_ref`。权威结算为 `durable_seq, identity, evidence_ref, usage, budget, physical_attempt_id, cost, receipt_hash`。 |
| `delegation_call`、`delegation`、`voice_call`、`action_intent`、`session_effect`、`command_route`、`command`、`child_session`、`inbox`、`authorization_requests` | 按来源取 `source, kind, reason, slot, spec_hash, spec_drift, intent_binding, command_id, origin_session_id, origin_turn_id, child_key, child_session_id, event_id, source_event_seq, status, version, cancel_requested, name, connector, operation, params_hash, binding_hash, receipt_ref, mission_id`。 |
| `consumes` / `authorized_by` / `mission_event` | 消费、授权边为 `relation, source_session_id, source_id, target_session_id, target_id`。被消费的任务事件为 `seq, type`。 |
| `mission`、`task`、`attempt`、`dispatch_intent` | 按来源取 `version, ordinal, role, profile_id, kind, input_hash, spec_hash, goal, success_criteria, stop_reason, model, prompt_version, context_version, retry_of, budget, context, task_version, parent_task_ids, dependency_ids, accepted_artifacts, retrieval_status, retrieval_version, knowledge, context_builder_version, allowed_tools, policy_version_id, knowledge_retrieval, binding_state`。 |
| `human_override` / `human_control` | 接管记录为 `action, subject, scope, expected_version, task_version, disposition, blocker, next_step, ruling, receipt_hash`。公开事件为 `seq, type, actor_type, actor_id, target_id, subject, action, verdict, ruling, decision, stop_reason, receipt_hash`。用已记录的 `override_id` 关联改向、停止或跳过；人工说明经 `human_input` 取回。缺配对事件或接管源记入 gaps。Mission 取消事件若只记录了系统经办者，保留该 actor。 |
| `artifact` | `content_hash, version, path, size_bytes, type, verification_status, produced_by`。公开投影可能经过脱敏，传输校验使用 `ContentRef.sha256`。 |
| `reservation`、`budget_denial`、`settlement`、`token_grant`、`admission_decision` | 按来源取 `account_id, subject_id, reason, dimension, requested, remaining, reserved_tokens, reserved_cost_micros, settled_tokens, settled_cost_micros, unpriced, unknown, input_tokens, output_tokens, cost_micros, store_id, invocation_id, handoff_ordinal, public_input_upper, input_upper, prior_output_upper, output_ceiling, total_upper, actual_tokens, actual_output_tokens, gate, slot_limit, profile_slot_limit, usage_ref`。 |

每个物理尝试的 `usage` 含 `input_tokens, output_tokens, total_tokens, cache_tokens, reasoning_tokens`。当 SDK 冻结的单价与实际模型匹配且用量可信时，`cost` 用 `amount_micros, unit, currency, pricing_key, snapshot_id, snapshot_digest, input_micros_per_million_tokens, output_micros_per_million_tokens, rule, source` 记录价格依据。输入、输出各自以每百万 token 的单价计费、向上取整后相加。金额未知时 `amount_micros` 为空，`reason` 说明原因；币种未知时 `currency` 为空。

### JSONL 与离线校验

`reader.jsonl(scope)` 与分页共用同一遍历规则。迭代器每次返回一行带换行符的 UTF-8 字节，可直接写入以二进制模式打开的目标。

| `type` | 内容 |
|---|---|
| `manifest` | 首行。含 schema 及 SDK 版本、根和 owner 代次、scope、Session 号、打开时间、逐库高水位、脱敏规则版本、覆盖状态与缺口。 |
| `node` | 一个审计节点及其公开引用。读取该节点时发现的缺口保存在这一行的 `gaps`，随该行一同计入摘要。 |
| `content`、`chunk` | 同一权限域内，确认字节与公开元数据都相同的内容可跨节点共享引用。每个引用在一次导出中只输出一次对象。对象给出已确认长度和 SHA-256。分段带对象号、字节偏移与 base64 数据，文本同样可以按多段发送。 |
| `trailer` | 末行。给出节点数、内容对象数、分段数、有效字节数、最终 `coverage/gaps` 及前面所有行原始 UTF-8 字节（**含换行**）的 SHA-256。 |

接收端以二进制方式逐行传给 `verify_audit_jsonl(lines)`。校验成功返回 trailer，可据此展示最终覆盖状态。截断、缺 trailer、丢失或重复的分段、摘要不符均使校验失败。完整性校验回答的是收到的导出是否完整；判断业务采集缺了什么，读取 trailer 里的 `coverage/gaps`。

### 存储份数与脱敏边界

SDK 在原业务库中保存关联。请求信封记录有序消息引用；同一权限域、类型和编码下，相同内容共享一个对象，消息重复出现时保留各个引用位置。执行原值和公开投影字节相同可复用，脱敏改变字节时各自保存。成功封口后，逻辑记录与对应物理尝试共用公开回复和公开思考；中断时读已确认的流分段。分页快照只保留成员定位和来源元数据。同一宿主的同一会话复用 reader。读取大对象时，reader 短期保留已脱敏字节，按引用和偏移切片。每个 reader 最多保留 128 个对象、合计 16 MiB，单个超过 16 MiB 的对象跳过缓存，分块读取时重新渲染并校验。来源发生变化时重新验证可达性和相关内容。调用方写 JSONL 时才会额外产生一份导出文件。

公开对象是请求、回复、思考、工具参数或结果、错误、人工输入等的审计投影。工具执行可以使用原参数。重放使用的 `private_continuation` 和效果私有原值留在执行边界。导出时还对既有业务字段和扩展值应用脱敏，引用标记 `redaction_rules` 说明已应用的规则。源码等自由文本中的认证值只遮盖到可识别的结束边界，后续代码仍可读取。敏感表达式缺少可识别的终点时，引用的 `completeness` 为 `truncated`，`reason` 为 `ambiguous_sensitive_tail`。认证头不参与采集。有意保留的公开思考、工具输出及人工输入仍可能涉及用户资料，接入端按已认证用户的访问权限提供下载。

### AIPhone 接入示例

手机用 `host.status()["chat"]["thinking"]` 生成强度选择器，字段为 `available / reason / levels / default`。
内置 DeepSeek 的清单来自 SDK 线路适配层。注入固定的 provider 和计数器时，只公布该 provider 声明的 `reasoning_effort`。
不可用时返回 `available=False`、`levels=[]`、`default=None`。注入的思考线路须声明内核 `REASONING_EFFORTS` 接受的 `reasoning_effort`，缺失或无效时 `reason="thinking_provider_effort_undeclared"`。没有思考线路，或线路已声明有效档位但缺少配套计数器时，原因是 `chat_thinking_unavailable`。
会话只接受 `disabled` 或当前线路的档位，旧策略值 `enabled` 和清单外的档位会在打开阶段报错。
切换时将选择写入下一段的 `SessionPolicy`。服务端可把 `session.capabilities()["chat_thinking"]` 回传给 App，该字段在上述四项以外还含当前会话的 `mode`。
`send(wait=False)` 的受理回执带该段的 `thinking`，最终文字回执也记录这个字段。

用下例的 `request_audit` 按回合取 reader 和 scope，翻页找到 `kind="physical_attempt"`、
`facts.visibility="wire"` 的节点。用 `reader.content` 读取该节点的 `wire_request` 引用并解析 JSON，
核对 `thinking.type="enabled"`、`reasoning_effort` 为所选档位、起步 `max_tokens=32768`。工具续答的请求
在 assistant 工具消息上回放 `reasoning_content`。每次尝试的 `facts.reasoning_blocks` 给出格式与完整性，
公开的完整文本块为 `text / complete`，正文从 `reasoning` 引用读取。回合超时后，按部分完成的
物理尝试找到其 `stream_part` 子节点，在已确认偏移范围内仍可读取 `reasoning` 分段。

`orchestration_runtime` 只保留手机请求号、SDK 会话号及用户回合号，以及确有跨界关联需要的 Run、invocation、call、Mission 编号。首字到达手机的延迟、设备操作、语音输入输出是手机独有的观测，可以继续保存在手机侧。下面的函数返回手机需要保存的关联，调用方可以将它写入现有请求记录。

```python
from agent_orchestrator.host import AuditScope, verify_audit_jsonl


async def send_from_phone(session, phone_request_id, text):
    receipt = await session.send(text, idempotency_key=phone_request_id)
    return {
        "phone_request_id": phone_request_id,
        "session_id": receipt["session_id"],
        "turn_id": receipt["turn_id"],
    }


def start_task_from_phone(host, phone_request_id, goal, success_criteria):
    receipt = host.create_mission({
        "goal": goal,
        "success_criteria": success_criteria,
        "idempotency_key": phone_request_id,
    })
    return {"phone_request_id": phone_request_id, "mission_id": receipt["mission_id"]}


def request_audit(host, record):
    if "session_id" in record:
        return host.audit(session_id=record["session_id"]), AuditScope("turn", record["turn_id"])
    return host.audit(), AuditScope("mission", record["mission_id"])


def request_history(host, request_record):
    reader, scope = request_audit(host, request_record)
    page = reader.page(scope, limit=100)
    nodes = list(page.nodes)
    while page.next_cursor is not None:
        page = reader.page(scope, limit=100, cursor=page.next_cursor)
        nodes.extend(page.nodes)
    return nodes, page.manifest


def export_request(host, request_record, path):
    reader, scope = request_audit(host, request_record)
    with open(path, "wb") as destination:
        destination.writelines(reader.jsonl(scope))
    with open(path, "rb") as received:
        return verify_audit_jsonl(received)
```

聊天界面继续用输出流绘制实时预览。统计、历史详情和按需导出统一走 reader。迁移时删除手机侧旧摘要 writer、从流分段推断轮次、把 `send()` 回执汇总用量当作逐次调用明细、直接读取 `sessions/<epoch>/chat/*.db` 这四条路径。AIPhone 发布时需要核对实际安装的 SDK wheel 版本与摘要。

## 2e. 语音绑定（`[realtime]` 可选扩展，opt.218）

最后更新：2026-10-26。opt.218 按第十一次独立复核 PASS 和用户放行口径发布，
`[realtime]` 使用 Service SDK 0.3.20。A09～A11 保持上游阻断，未改记通过；详见本节“已知限制”。
桥遵守 SessionFailed.retryable 与 SessionClosed.disposition；不可重试终止释放绑定，保留业务
会话和任务，可由调用方明确重新 attach_voice。统一事件增加稳定 code/retryable/disposition，
schema_version 仍为 1，不保存任意错误正文。

item 身份由首次出现它的事件确定，后续 role 字段只记录诊断；已确认的真实用户音频不会
被错误的 assistant 标签覆盖，真正助手输出来源也不能改作用户输入。五条现场身份序列
反例在旧0.3.19全部失败，新版全部转绿；未知来源及助手来源拒绝边界继续验证。
正常extra解析后21包兼容，Python3.13全新轮子环境同根会话/关闭隔离接缝通过。

Service 的非空用户转写仍可能产生 TranscriptCompleted，桥继续用公开 `context_ack_id`
记录每代连接中自己追加的历史、未播资料与播报 item ID。这些 ID 的语音活动及转写只发
`voice_context_echo_ignored` 事件，不成为用户回合或取得工具准入；不用文本内容判断。
追加确认未返回时等待来源登记，确认失败或缺 ID 则拒绝准入，重连换新一代来源集合。
历史/播报任意文本及精确原文回显的四项越权反例在新干净轮子中仍通过，正常音频输入保留。
该防护不检查 provider 原始帧，不引入桥内 provider 兼容层。

0.3.20与DeepSeek组合真实录音重验保存于phase3/live8，逐项结果见阶段3a记录第二十五节。
原A08～A11为1通过/3阻断，完整三轮示例通过，两个补充1通过/1阻断。A08/示例任务
均COMPLETED并实播对应结果8320/5360ms。A09/A10/A11仍有中继上游协议终止，后继
跨引擎查询、活跃任务打断或新进程恢复未全部到达；不把局部恢复通过外推为整条验收。
文字线路改用用户指定的chunfengapi/deepseek-v4.1-flash；ModelConfig不显式传thinking，
使用默认enabled，并通过compatible_hosts声明DeepSeek转发主机，默认选择现有思考任务池。
普通聊天提供方仍由SDK既有工厂装配，没有改池提示词、工具说明、任务目标或预算。
MEETRAN的HTTP403预扣问题只作为历史保留，不再作为本轮待处理项，也不冒称已修复。
真实业务完成、对应结果实播及恢复须逐项验收，离线通过不能替代；Host不填造身份或改写帧。
第十一次独立复核已按上述限制放行；正式部署身份和本次示例结果见阶段3a记录第二十七节。

文字拒绝回执只保存 HTTP 状态、失败阶段、白名单 Provider 错误类别/参数类别和安全关联号，
响应正文只在内存分类，不保存正文。安全 request_id 通过 X-Client-Request-Id 发送；远端未
返回关联头时不填造远端 ID。Agent→会话路径将嵌套不可变错误投影为 JSON，失败回执可持久
回放；不会把 Provider 拒绝改成工具解析。验收驱动在控制/适配器之前记录白名单边界字段，
A10 必须有活跃非终态任务、打断后推进与终态，A11 播放量按 binding/generation 分列累加；
失败标签附底层分类/未到达步骤，ASR、开线及任务尝试分开统计。

验收驱动收到 `needs_response` 时按产品定义的 auto 行为显式调用 `session.respond`：
规划问题选择首个非停止/放弃选项，审批 approve、复核 review_pass、结果不明 arbitrate，
并逐次记录选项与所选。裁定可透传 ruling/basis，审批与裁定 nonce 也透传；会话归属、
版本、过期及请求状态校验不变。本轮实际没有 needs_response，真实代答次数为 0，
离线策略通过不外推为真实审批覆盖；不把播报或实际播放本身视为用户批准。

`Session` 继续是唯一业务前门，Service SDK 负责媒体连接与工具结果回写循环，不反向依赖
编排层。文本路径不要求安装 Service SDK。`[realtime]` 声明
`simple-harness-service-sdk[realtime]==0.3.20`，激活 Service SDK 的网络传输依赖。
0.3.20 要求 Harness `>=0.13.0.dev20260925`，允许本候选 opt.218；工具回显按 Service SDK
的工具名称、参数名和必填字段比较，允许提供方规范化描述和嵌套约束。调用时仍按原请求
schema 校验参数，缺失工具、改名或参数集合变化仍拒绝就绪，工具说明与池身份不改。
当前测试组合按下面顺序安装：先准备公共依赖，再以 `--no-index --find-links` 解析
正式轮子，不使用 `--no-deps`。在仓库根目录执行，`EVIDENCE`
指向全新环境目录；Harness 正式轮子从 `backend/vendor/` 安装，Service 轮子从
GitHub release 下载到附件目录，再通过 `--find-links` 提供：

```sh
EVIDENCE=./.local-test-evidence/2026-10-25/unified-session/phase3/external/formal218-new
SERVICE_WHEELS="$EVIDENCE/release-wheels"
mkdir -p "$SERVICE_WHEELS"
curl --fail --location --output "$SERVICE_WHEELS/simple_harness_service_sdk-0.3.20-py3-none-any.whl" \
  https://github.com/DennyWanye/simple-harness-service-sdk/releases/download/v0.3.20/simple_harness_service_sdk-0.3.20-py3-none-any.whl
uv venv --python 3.13 "$EVIDENCE/.venv"
uv pip install --python "$EVIDENCE/.venv/bin/python" \
  'httpx>=0.28.1,<1' 'websockets>=15,<16' 'prompt-toolkit>=3.0.52,<4' \
  'packaging>=25,<27' 'pytest>=8.3,<9' 'deepseek-recipe==0.1.1'
uv pip install --python "$EVIDENCE/.venv/bin/python" --no-index \
  --find-links "$SERVICE_WHEELS" --find-links ./backend/vendor \
  'simple-harness-sdk[realtime]==0.13.0.dev20260925+opt.218'
uv pip check --python "$EVIDENCE/.venv/bin/python"
```

音频示例另显式安装 `sounddevice>=0.5,<0.6`；它是示例的设备实现，不是桥的强制依赖。
修复候选已经完成正常 extra 解析、依赖检查及 Service→Host 离线回环验证；
正式轮子完整三轮录音示例的实际结果单独记录于阶段3a记录第二十七节。SDK 的 `uv.lock`
现在通过 URL 指向上述 GitHub release 轮子，并锁定 SHA-256
`95a5ec79e6b12d7958f282e11c5e833f904f51505220a9d704698c14b2547bbb`；
下载附件后应核对此哈希。复现锁文件可直接运行 `uv sync --frozen --no-dev --extra realtime`，
由 uv 下载并校验 release 轮子，无须预放本机轮子。

```python
from agent_orchestrator.host import VoiceProfile

# make_service_client(dispatcher) returns a configured Service SDK client.
# The client owns automatic tool dispatch and result/followup acknowledgements.
binding = await session.attach_voice(
    audio_io, VoiceProfile(client_factory=make_service_client)
)
handle = await session.announce("任务已经完成，请查看结果。")
playback = await handle.wait()
await binding.barge_in()
await binding.detach()
```

`client_factory` 接收本次 generation 的 dispatcher，返回配置好的 Service SDK 客户端；
桥调用客户端的 `open(request)`。提供方、凭据铸造、传输与适配器由接入方组装，密钥只从
进程环境读取，不传给会话台账。工厂每次重连重新组装客户端，旧 dispatcher 会拒绝新一代调用。
Service SDK 0.3.20 的工厂装配、工具自动循环及路线 a 已经离线联合回环验证，真实工具目录确认通过；
A09～A11 真实联合主链仍受前述上游协议阻断。录音驱动与安装说明位于忽略目录
`phase3/external/example_service320.py` 与 `phase3/external/README-0.3.20.md`，对应修复前现场；
当前修复候选的离线安装/验证说明在 `phase3/post-review10/README.md`。

| 接口 | 行为 |
|---|---|
| `await session.attach_voice(audio_io, profile)` | 返回 `VoiceBinding`；包含 `binding_id`、持久递增的 `generation` 和 `negotiation`；同会话只允许一个语音绑定 |
| `await session.announce(text)` | 返回 `SpeechHandle`；等待用户说完、模型回复结束及上一段实际播放完后，按路线 a 注入资料并触发回复 |
| `await handle.wait()` | 回执包含状态、实际播放 ms、接收音频 ms、生成结束和传输结束标志；等待者取消不取消播报 |
| `await binding.barge_in()` | 清本地播放队列；仅对仍在生成的已知 response 发取消，不取消后台任务 |
| `await binding.detach()` | 关闭媒体连接、停止音频读取并释放设备，保留业务会话、任务和历史 |
| `await session.close()` | 同一挂断路径，然后关闭文本引擎及 Host 驱动 |

音频协议只有三个方法。输入为 16 kHz、单声道、s16le PCM，输出为 24 kHz、单声道、s16le：

| 方法 | 合同 |
|---|---|
| `await audio_io.read_pcm() -> bytes 或 None` | 返回 PCM 帧，`None` 为输入结束；取消等待时释放输入设备 |
| `await audio_io.write_pcm(frame)` | PCM 字节写入播放队列；`b""` 清队列；`None` 释放输出设备；清队列不倒退播放时钟 |
| `audio_io.played_audio_ms() -> int` | 单调累计的实际播放位置，不能用已接收或已排队字节代替 |

桥自动从会话内置控制命令及宿主只读 `DomainTool` 生成目录；不改旧池的工具说明。
`SessionReady.tools_acknowledged` 必须为真，否则报告 `unsupported` 并释放仲裁。
工具入口校验目录、参数 schema、会话输入归属、工具次数和调用幂等；可信上下文由 SDK 填入。
幂等键含业务会话、语音输入 item_id 和 call_id；委派继续用既有规范化目标去重和任务准入。
委派只等受理回执和任务号，不等待执行完成。主动结果播报不授权创建或取消任务。

用户转写、助手转写、工具调用和回执写入原 `session.sqlite3`，文本下一回合把新提交的语音
历史作为资料补入，即使文字 Agent 没有换代也能读取。语音事件使用同一 `schema_version=1`
及全局递增序号，额外带 `binding_id/generation`，按适用范围带 `response_id/item_id/call_id`。
原始 PCM 和音频 base64 不写入台账或事件流。

### 已知限制

- A09（跨文字/语音查询与取消）、A10（真实录音打断后活跃任务继续推进）、A11（后继 ASR 与新进程恢复）在中继 `upstream_protocol_error` 修复前**未完成验收**。按用户 2026-10-26 决定，本次作为已接受限制发布；交接见[给 chinzy 的控制错误交接](../../../plans/2026-10-24-unified-session-realtime/交接-给chinzy-重连后控制错误-2026-10-26.md)。这不表示上游已修通或三个场景已通过。
- 不可重试终止不自动重连；释放音频、网络与文字锁，保留会话及任务。可重试网络/busy 与到期关闭仍按配置有界恢复，调用方可以明确重新绑定。

- 通话期间文字 `send()` 在仲裁锁上按调用顺序排队，挂断后才由文本引擎处理；首版排队是进程内等待，进程退出后调用者须用原幂等键重试。关 App 会释放等待并返回 `session_closed`。
- 结果和需审批事项进入播报队列；需审批与失败结果优先。普通内部进度不逐条朗读。播报、读取结果与人工 `ack/respond` 分离，不替用户审批。
- 路线 a 使用 `append_message(..., trigger_response=True)`；历史和播放事实使用同接口并设为不触发回复。中继不接受重复 `session.update`（第二次可能断连），也不接受只含 instructions 的部分更新；桥不使用这两种更新，也不依赖 Qwen 不支持的带外生成。
- Qwen 打断后服务端仍可能保存完整助手回复，服务端历史不代表用户实际听到。未播内容及本地实际播放位置持久保留，在下一语音回合或重连时作为资料注入，不自动重播；未播完不等于已听到或已批准。
- 当前 Service SDK 不提供请求与 response 的可靠关联。若打断时仍有未分配 response 的请求或工具续答，会产生跨回合歧义。本代绑定发出 `voice_error`（`code=response_origin_ambiguous`、`recovery=detach_and_attach`），拒绝工具执行与播放，不再按 FIFO 猜来源；调用者须挂断后重新绑定，或等待真实断线重连建立新 generation，再重说未被处理的输入。不会自动重放音频。
- 工具目录确认使用 Service SDK 0.3.20 的语义比较，早期候选的 `Qwen tool catalog mismatch` 为历史限制；当前 A09～A11 阻断是上游协议错误，不能混为工具确认失败。
- `generated`、`transmission_finished`、`received_audio_ms` 与 `played_audio_ms` 分别记账。不能把 `ResponseFinished` 或音频到达当作播放完成。首版不能从播放毫秒数可靠推导准确的文字断点，因此保留整段文本加播放事实。
- `VoiceProfile` 可配置重连次数、指数退避、单连接及总通话秒数、每次回复 token 估算和总 token 额度。额度在打开媒体连接前向现有月账预留；有未知用量或进程中断时按上限结算，重开幂等收敛。它是 token/时间限制，不是提供方货币计费承诺。
- 重连保留业务 `session_id`，递增 generation，注入最近已提交历史，绝不重放 PCM。挂断/重连前排队但被打断的播报保留为未播资料。

验收现状、原始证据相对索引及未完成项见仓库根目录
`plans/2026-10-24-unified-session-realtime/阶段3a-记录.md`。

## 3. 入口做了什么

`OrchestrationHost.open(root, ...)` 按产品（桌面端）的接法把编排拼起来：

| 步骤 | 说明 |
|---|---|
| 实例锁 | 一个数据目录同一时刻只许一个进程用（文件锁，进程死了内核释放） |
| 部署验收门 | 安装包里的部署清单必须是 `VALIDATED`（发版脚本写的）；`require_acceptance=False` 可跳过，只用于测试 |
| 发布连接器 | `HostSettings(publish_dir=...)` 给了存在且支持硬链接的目录，任务才能带 `action:file_publish.publish:` 要求 |
| 沙箱探测 | 每次启动重新证明隔离（macOS Seatbelt / Linux bubblewrap，见 3a 节）；过了才给 `run_tests` 工具与 `pytest:` 要求 |
| 执行池 | 每个上下文档（256K / 512K / 600K）一个池，开思考时另有思考池；每池一个认证计数器 |
| 任务部署 | 规划世界（`deployment.goal_world`）、执行图、保证通道（独立审阅） |
| 门面 | 所有命令走 `MissionControlV1`，身份固定为 `principal`，请求体永远不能冒名 |

启动后 `host.state` 是 `available`；`host.status()` 给出模型、沙箱、发布、运行档、预算默认与全局月配额。

## 3a. 隔离区（macOS / Linux）

模型写的代码（`run_tests` 工具、`pytest:` 要求、核对代码）只在隔离区里跑。宿主每次启动都实际检查一遍：
读不到 HOME 和别处的临时文件、写不出工作目录、连不上宿主的端口与 Unix 套接字、碰不到宿主进程、
（Linux）开不了新的用户命名空间也没有能力位、脱离进程树的后台进程会被收掉、输出与 CPU 有上限。全部通过才启用；结果在 `status()["sandbox"]`
（`ok`、`kind`、没通过时的 `reason`），也写在数据目录的 `sandbox-probe.json`。

| 系统 | 隔离方法 | 前提 |
|---|---|---|
| macOS | Seatbelt（`sandbox-exec`） | 系统自带 |
| Linux | bubblewrap：新的用户/进程/网络/IPC 命名空间，根目录为空且只读，只读挂解释器白名单；可写的只有本次副本和草稿目录（`/dev/shm` 也落在草稿目录，多进程能用） | 装 `bwrap` 0.8 以上；内核允许普通用户开用户命名空间 |
| 其他 | 无 | — |

Linux 要点：

- Ubuntu 23.10 起（含 24.04）AppArmor 默认不让普通程序开用户命名空间，要装一份只放行 `bwrap` 的规则：
  `python -m agent_orchestrator.host.sandbox_doctor --apparmor-profile` 打印规则文件和安装命令（Ubuntu 24.10
  起系统自带同样的规则）。SDK 不改任何系统设置。
- 在 systemd 服务里跑可以带 `NoNewPrivileges=yes`（bubblewrap 不用 setuid）。
- 进程归属按进程命名空间：命名空间的第一个进程一结束，内核就把里面的进程全部结束；宿主被杀，
  `--die-with-parent` 让隔离区一起结束；重启后按"开机号 + 第一个进程启动时刻 + 命名空间"认领，对不上的不碰。
- 内存与进程数是软限制（运行中采样，超了就收掉）；CPU 时间与文件大小是硬限制。没用 cgroup。
- 隔离区分两步建：外层 bwrap 只建用户命名空间（并禁止里面再建），内层 bwrap 再建进程、网络、IPC、
  UTS 命名空间。有的内核（例如 Droidian 4.14）同一次同时建用户与进程命名空间后挂 `/proc` 报
  `Device or resource busy`，分两步就能建。隔离区里的身份是用户命名空间里的 0 号（映射到宿主上
  启动它的普通用户），没有能力位，再 exec 也拿不回；启动检查的"特权"一项实测这一点。
- 宿主给 bwrap 设"不再提权"（`no_new_privs`），系统装的是 setuid 版 bwrap 也按普通用户方式运行；
  systemd 服务里另写 `NoNewPrivileges=yes` 也一样。
- 内核没有 pidfd（5.3 以前，如 4.14）时，收尾改为"先核对进程还在这次的进程命名空间里，再发信号"。
  命名空间在收尾结束前一直被钉住，编号不会被别的隔离区复用。

在要部署的机器上先跑检查命令，它和宿主启动时做的是同一套检查，输出一份 JSON（系统、内核、C 库、
Python、bwrap 版本、用户命名空间相关设置、每一项检查结果），通过退出码 0：

```bash
python -m agent_orchestrator.host.sandbox_doctor
```

要换跑模型代码的解释器或加只读路径，用 `SandboxOptions`：

```python
from agent_orchestrator.host import OrchestrationHost, SandboxOptions

host = await OrchestrationHost.open(
    root,
    ...,
    sandbox=SandboxOptions(
        interpreter="/opt/app/venv/bin/python",  # 默认是宿主自己的解释器
        extra_read_paths=("/opt/app/deps",),     # 别放 HOME 或数据目录：检查会判不通过
        bwrap="/usr/bin/bwrap",                  # 默认在 PATH 里找
    ),
)
```

应用有自己的隔离方法时，可以传 `SandboxOptions(executor=...)`：对象实现
`agent_orchestrator.runtime.sandbox.SandboxExecutorPort` 且 `isolated=True`。SDK 对它做同一套检查，通过了才用，
不看它自己怎么说。网络一项检查的是连不上宿主的回环端口、Unix 套接字和本机局域网地址；能不能连到外网，
检查证明不了，由应用负责。它的重启后回收也由应用负责。

没有隔离区时宿主照常启动：`file:` 要求照样核对（直接看文件在不在）；`pytest:` 要求建任务时就被拒
（`local_tests_disabled`，原因带上）；模型拿不到 `run_tests` 工具。

### x86_64 与 NixOS

- x86_64（Ubuntu 24.04，内核 6.8，glibc 2.39，bubblewrap 0.9.0）已实测：启动检查 9 项全过，带 `run_tests` 与 `pytest:` 核对的任务 COMPLETED，越界读取被拒（2026-10-21，本机 QEMU 虚拟机）。做法与 ARM 机完全相同。
- NixOS（按打包方式写的要点，未实测）：
  - `bwrap` 装在 `/run/current-system/sw/bin/bwrap`（`environment.systemPackages = [ pkgs.bubblewrap ]`），不是 setuid；宿主按 `PATH` 找得到即可。
  - 用户命名空间：`boot.kernel.sysctl."kernel.unprivileged_userns_clone" = 1`（NixOS 默认允许）；NixOS 没有 Ubuntu 那条 AppArmor 限制。
  - `/nix/store` 要只读挂进隔离区（Python 解释器与轮子都在里面）：现在的两层做法外层 `--dev-bind / /`、内层 `--cap-drop ALL` 已经覆盖，不用另加 `--ro-bind`。
  - `/etc/ssl`、`/etc/resolv.conf` 不需要（隔离区断网）。
  - 需要的内核功能：user / pid / net / ipc / uts 命名空间、`no_new_privs`、pidfd（5.3+；没有时退回命名空间核对）。
- 缺依赖时（`bwrap` 找不到、版本 < 0.8、开不了用户命名空间）：`status()["sandbox"]` 写明原因，`code_execution="off"`，`run_tests` 等按名拒绝；**不会悄悄关掉隔离继续跑**。

## 4. 操作一览

| 要做的事 | 方法 |
|---|---|
| 建任务 | `create_mission({"goal", "success_criteria": [...], "idempotency_key", "budget"?, "runtime_profile_id"?})` |
| 建任务并附资料 | `create_mission_with_sources({"mission": {...}, "sources": [{"path", "content", "kind", "idempotency_key"}]})` |
| 资料登记／换版本／撤回 | `source_command("register"/"supersede"/"revoke", body)` |
| 列表／详情／事件 | `missions(limit=)`、`snapshot(mission_id)`、`events(mission_id, after_seq=, limit=)` |
| 等人的事 | `pending_planning_authorizations()`、`approvals(mission_id)`、快照里的 `planning_questions` |
| 授权本轮规划 | `planning_authorization({"operation": "issue", "request_id": ...})`（自动模式下 SDK 代签） |
| 回答规划提问 | `answer_planning_question({"decision_id", "answer", "expected_version", "nonce"})` |
| 人工批准 | `decide(request_id, 决定, ...)`，决定按卡的 `kind`：动作 / 改源 / 发布卡用 `"approve"` 或 `"reject"`（驳回必须带 `reason`，原因会随 `action_results.decision_note` 交给提议的那一步）；`kind="review"`（审阅员判不了、等人复核结果）用 `"review_pass"` / `"review_fail"`（`note=`）；结果不明等人裁定的用 `"arbitrate"`（`ruling=`、`basis=`）。用错会被拒并说明是哪种卡 |
| 确认完成要求 | `approve_operation_completion_spec(body)`（自动模式下由 SDK 代签，每条 `action:` 配一个效果） |
| 看操作走到哪 | `operation_intent_status(intent_id)`；快照里 `operation_workspace.intents` |
| 中途提议的动作 | `step_actions(mission_id)`（4c 节） |
| 改要求 | `amend_requirements({"mission_id", "changes": [{"op": "add"/"rewrite"/"remove"/"goal", ...}]})` |
| 取消／接管 | `cancel(mission_id)`、`takeover(task_id, action, basis=)`、`resolve_unknown(action_key, outcome, basis=)` |
| 取产物 | `artifact_read(artifact_id)`：只认产物编号，读前重算哈希，正文最多 256 KB |
| 驱动 | `run_until_settled(mission_id, timeout=)`（跑到结束）、`run_forever()`（常驻）、`run_once()` / `drain()`（跑到空闲） |

被拒绝的请求抛 `HostRequestError`，`code` 稳定：`invalid_request`、`not_found`、`conflict`、`secret_rejected`、
`local_tests_disabled`、`action_criteria_disabled`、`file_criterion_not_a_path`、`file_criterion_reserved_path`、`orchestration_unavailable`、`orchestration_degraded`、
`sdk_refused` 等。

## 4a. 注册应用自己的工具

应用把自己的**只读**能力（查设备状态、搜 NAS、列应用……）交给宿主，模型在执行步骤时就能调用：

```python
from agent_orchestrator.host import DomainTool, OrchestrationHost, ToolCallContext

async def device_status(arguments, context: ToolCallContext):
    # context 由 SDK 填写：mission_id、attempt_id、call_id（稳定调用号）、principal_id、tenant_id；
    # 模型参数里的同名字段不算数。用它做你自己的授权判断。
    status = await my_device_client.status(arguments["device"])
    return {"device": arguments["device"], "battery": status.battery}   # JSON 对象

tool = DomainTool(
    name="device_status",                      # 小写标识符；不能与内置工具同名
    schema={                                   # 参数的 JSON Schema；模型读的说明写在顶层 description
        "type": "object",
        "description": "读一台设备的当前状态（电量、网络）",
        "properties": {"device": {"type": "string", "description": "设备名"}},
        "required": ["device"],
        "additionalProperties": False,
    },
    invoke=device_status,                      # 普通函数（线程里跑）或 async def（事件循环上跑）
    timeout_seconds=30,
    roles=("task", "main", "child"),          # 允许范围，只缩不放
    always_exposed=False,                      # True：开着 tool_search 也直接列给模型（见"工具层"）
)
host = await OrchestrationHost.open(root, principal=..., model=..., tools=[tool])
```

| 规则 | 说明 |
|---|---|
| 只收只读工具 | `read_only=False` 在构造时被拒。有副作用的操作走连接器（有审批、去重号、对账），见 4b、4c 节 |
| 注册时就拒 | 名字不合法、与内置工具或技能工具同名、重复注册、schema 不是对象或没写 `description`、超时不是正数、`always_exposed` 不是 bool |
| 参数校验 | 模型给的参数先按 schema 校验，不合格不会调到你的函数 |
| 串行 | 同一任务内的工具调用一个接一个（每任务一把锁），任务之间并行 |
| 忙 | 上一次超时的调用还没结束、锁还占着：这次最多等 `timeout_seconds`，然后判"失败"（`tool_busy`），不发起调用 |
| 超时 | 记为"失败"（`tool_timeout`）交回模型，模型可以再调；**SDK 不自动重试**。async 工具会被取消；普通函数停不下来，锁等它真正结束才放（事件里 `still_running: true`） |
| 被重启打断 | 只读工具外部什么都没改，重启后这次调用按"失败"（`tool_interrupted`）交回模型，并补一条失败事件收尾，不会把步骤挂在"不确定"上 |
| 异常 | 记为"失败"，只记异常类型名，异常文字不回给模型、不进事件（可能带凭据） |
| 返回值 | 必须是规范 JSON 对象（列表别用元组，不要 NaN/Infinity，键必须是字符串），序列化后不超过 1 MB；否则记为"失败"（`tool_result_invalid`） |
| async 工具 | 跑在宿主的事件循环上：里面不要做阻塞操作（会卡住整个宿主，包括租约续期） |
| 换工具集合 | 同一数据目录换了工具集合照常启动；在途任务再调已删的工具会被拒并记 `ToolCallRejected` 事件，任务继续 |

每次调用在任务事件流（`events(mission_id, ...)`）里留下：

| 事件 | 何时 | 载荷 |
|---|---|---|
| `ExternalToolCallStarted` | 拿到锁、真正发起调用时（等锁时被取消或判忙的不算开始） | `tool`、`call_key`（= `context.call_id`）、`argument_keys` |
| `ExternalToolCallSucceeded` | 成功 | 上面几项 + `result`（32 KB 以内原样；更大时只留预览并 `truncated: true`）、`duration_ms` |
| `ExternalToolCallFailed` | 抛异常、结果不合格、超时、忙、被重启打断 | `error_code`（`tool_failed` / `tool_result_invalid` / `tool_timeout` / `tool_busy` / `tool_interrupted`）、`error_type`、超时时 `still_running` |
| `ExternalToolCallUnknown` | 这一步被取消时调用还在进行 | `error_code`（`tool_cancelled`） |
| `ToolCallRejected` | 没授权、参数不合格、预算用完 | `tool`、`reason`、`stage` |

事件按 `seq` 排序，`events(mission_id, after_seq=上次的 through_seq)` 续读；同一调用的事件共用 `call_key`，
可以拿它去重；同一调用号有多条结束事件时（极少见：记完结果后、交回模型前进程崩溃，重启对账又补一条），以 `seq` 最大的那条为准。`on_write` 只是"有新写入"的提醒，内容从事件续读。可运行的例子（用公开模块 `agent_orchestrator.host.offline` 的脚本模型，不联网）见
`examples/orchestration-host/tools_readonly.py`（同步工具）与 `tools_async.py`（异步工具：抛错一次、超时一次、再成功）。

## 工具层

`ToolCatalog` 把 SDK 内置、技能、应用只读工具及预留的动作来源收进一张版本化目录。
目录条目包含 `name`、`description`、`schema`、`source`、`roles`、`always_exposed`；
`catalog_version` 按全部条目的名字、schema、角色与来源计算，不传入池编号。
公开入口是 `agent_orchestrator.host.ToolCatalog` / `CatalogEntry`。

`DomainTool.roles` 默认 `("task", "main", "child")`，可以声明任意子集（也可以为空）。
`child` 还必须同时声明 `main` 才生效；任务工具继续取任务、步骤角色、部署的既有交集。
主会话和子会话默认有工作区读/列、两个历史回读工具及对应角色的应用只读工具。
工作区读/列作用于本会话的 `chat-<会话号>` 工作区；不会得到工作区写或 `run_tests`。
知识列/读仅供任务使用；主/子会话尚无知识作用域，暂不暴露这两个工具。
主/子会话另有 `task_artifact_read`：按结果通知里 `artifacts` 的 id 读后台任务产物正文（哈希校验、过长截断），任务步骤不需要它。

`HostSettings.tool_search=True` 默认启用按需说明：模型先调用
`tool_search({"query": "设备", "limit": 8})` 搜名字或说明，再调用
`tool_schema({"names": ["device_status"]})` 加载完整说明，随后正常调用工具。
返回对象分别用 `tools` / `schemas` 承载条目，并附 `catalog_version`。
搜索和 schema 读取始终与当前角色、冻结允许名单取交集；搜索不到名单外工具，schema 越界读取
抛出异常并走原有失败回执。控制命令和两个历史回读始终下发，其余说明按需加载。
始终暴露集合由宿主读取目录的 `always_exposed` 生成，经配置传到执行层；新控制命令自动加入，
不依赖固定名字名单，也不在 schema 里夹带开关。
应用工具默认按需加载；宿主可以给少数核心工具设 `DomainTool(..., always_exposed=True)`，
让它在开着 `tool_search` 时也直接列给模型（主会话、子会话、后台任务三处都生效），其余工具照旧先搜。
它只影响说明可见性：不放宽 `roles`（对某角色不可见的工具不会因此露出），也不改执行许可；
`tool_search=False` 时本来就全量下发，这个字段不起作用。默认 `False`，行为与以前相同。
加载集合写入本回合 checkpoint，恢复同回合会复用，下一回合清空。
直接调用允许名单内尚未加载的工具照常经过原授权执行。
设 `tool_search=False` 会下发全部允许说明。显式收窄工具名单时，需要保留两个元工具以便搜索，
或关闭按需说明；允许但未加载的工具仍可直接调用，说明过滤不扩大或缩小执行许可。

`sandbox_run` 在启动隔离检查通过后默认供任务使用。参数是 `argv`（至少一个字符串）、
`stdin`（最多 64 KiB UTF-8）、`timeout_seconds`（1–120，默认 60）及工作区相对 `cwd`。
命令复用 Seatbelt / bubblewrap 执行器，无网络、受资源限制，超时清理进程树，
修改只保留在一次性工作区副本。stdout / stderr 各最多 64 KiB，截断标出 `truncated`。
结果含 `exit_code`、`stdout`、`stderr`、`duration_ms`、`killed_by_timeout`，
以及 `status=exited/timeout/unknown`；`unknown` 的退出码为空，不能算成功。
`HostSettings.main_session_sandbox_run=True` 才给主/子会话；沙箱检查失败时所有角色均不出现此工具。

动作工具见 §4b“暴露成主会话工具”；宿主运行中热注册与会话知识作用域不在范围。语音桥只提供委派、任务查询/取消
与主会话可见的应用只读工具，不提供子会话命令、ToolSearch 或其他内置工具。

聊天池、任务池沿用原编号。身份 schema 2 只哈希内置工具名，不哈希说明或参数 schema；
内置名字改变会拒开旧池。此版本不兼容身份 schema 1 的旧数据根，开发期需新建数据根。
在 schema 2 数据根中，改说明或重启后新增应用工具可重开同号 Session；账本只冻结版本和策略。
已有 Agent 的允许名单保持不变，新会话/新 Agent 使用新名单；`capabilities()` 返回当前 `catalog_version`。

## 4b. 注册应用自己的连接器（有副作用的操作）

发消息、移动文件、改设置这类会改变外部世界的操作不注册成 `DomainTool`，而是做成连接器。后台任务里模型不直接调它，
两种来源：建任务时写成要求
（本节：系统在内容做完后按顺序执行：准备申请单 → 独立审阅 → 审批 → 执行 → 按回执核对 → 结果审阅），
或执行中由模型提议（4c 节）。要让主会话的模型把它当工具直接调，见本节末「暴露成主会话工具」。
`agent_orchestrator.runtime.connectors` 是公开模块（issue #42）。

```python
from agent_orchestrator.runtime.connectors import OperationSpec, Receipt, params_hash

class Photos:
    name = "photos"                      # 要求里写 action:photos.<操作>:<目标>
    supports_idempotency = True          # 同一个 idempotency_key 只执行一次
    supports_reconciliation = True       # 能按 idempotency_key 查（lookup）
    lookup_authority = "authoritative"   # 执行与记账原子、记录不会被回滚；L2 以上必须是它
    lookup_fenced = True                 # 查询为空后这个键再来的执行一律拒绝（见下表）
    operations = {
        "move": OperationSpec("move", "L2", ("to",), description="把照片移到 to"),
        "share": OperationSpec("share", "L2", ("with",), always_needs_approval=True),
    }
    def normalize_target(self, target): return target.strip()
    async def execute(self, operation, target, params, *, idempotency_key) -> Receipt: ...
    def lookup(self, idempotency_key) -> Receipt | None: ...

host = await OrchestrationHost.open(
    root, principal=..., model=...,
    settings=HostSettings(max_action_level="L2"),   # 注册连接器必须写明最高风险等级
    connectors=[Photos()],
)
host.create_mission({
    "goal": "把 a.jpg 移到归档",
    "success_criteria": [
        "file:NOTES.md",
        {"statement": "action:photos.move:/photos/a.jpg", "params": {"to": "/archive/a.jpg"}},
    ],
    "idempotency_key": "move-1",
})
```

| 规则 | 说明 |
|---|---|
| 参数在建任务时写下 | `{"statement", "params"}`；只有 `action:` 要求能带参数。缺必填参数、不是规范 JSON、像密钥都被拒。参数随要求版本记账，系统照原样执行，模型改不了 |
| 引用一份产物 | 参数里写 `{"$artifact": "工作区路径"}`，执行时换成 `{artifact_path, content_hash, size, storage_uri}`；一个操作最多引用一份 |
| 自动模式 | 系统确认完成要求、准备申请单、审阅，并代批（记成 `HOST_AUTO_PERMISSION`，事件执行者是主机） |
| 总要人批 | `always_needs_approval=True` 的操作自动模式也不代批，在 `approvals()` 里等人 `decide(..., "approve")` |
| 手动模式 | 完成要求、审批都等人 |
| 风险等级与批准人数 | L0/L1 自动执行；L2、L3 都只要一个人批准（单人部署，用户 2026-10-21 定；原计划的 L3 双人批准不用） |
| 注册时就拒 | 重名（含内置 `file_publish`）、没有操作、只读操作（只读走工具）、不能去重或不能查询（`delivery="at_most_once"` 的除外，见 4c 节）、`lookup_authority` 没写 |
| `kind="event"` | 每次执行都产生新事实的操作（付款、追加）；随注册启用 |
| `execute` / `lookup` | 普通函数在线程里跑；`async def` 在宿主事件循环上跑，里面不能阻塞。`execute` 里不能"等人"，要人批就用审批 |
| 明确拒绝 | 抛 `ConnectorRejected`：记"失败"，没有生效 |
| 结果不明 | 抛别的异常、超时、回执不合格（不是 `Receipt`、不是规范 JSON、超过 64 KB）：记"不明"，去 `lookup` 核对 |
| 回执 | `Receipt` 的键、连接器、操作、目标、参数哈希必须和这次执行一致，`applied=True` |
| 异常文字 | 截到 500 字；像密钥就只记异常类型名 |

结果不明时怎么核对：

| 连接器 | `lookup` 找到回执 | `lookup` 为空 |
|---|---|---|
| 权威且封口（`lookup_fenced=True`） | 按回执结案 | 证明这次没生效：系统换新键重做，迟到的原请求会被封口拒掉，不会生效两次 |
| 权威不封口 | 按回执结案 | 证明不了（原请求可能还在路上）：停下等人裁定（`resolve_unknown`） |
| 非权威 | 按回执结案 | 等人裁定；这类连接器只能做 L0/L1 |

可运行的例子：`examples/orchestration-host/tools_effect.py`（自动代批执行一次；"总要人批"等人点批准）。

### 暴露成主会话工具

在连接器的操作规格上声明 `tool_roles=("main", "child")`：

```python
operations = {
    "move": OperationSpec(
        "move", "L2", ("to",), description="将 target 照片移动到 to",
        tool_roles=("main", "child"),
        always_exposed=False,        # True：开着 tool_search 也直接列给模型，不必先搜
    ),
}
```

`Session.open(..., connectors=[Photos()], settings=HostSettings(max_action_level="L2"))`
或已有 Host 的 `open_session()` 会把该操作登记为 `source="action"` 的 `photos__move`。
工具名用双下划线连接，因为领域工具名不允许点号。动作工具默认按需加载；操作上写
`always_exposed=True`（必须是 bool）就和 `DomainTool.always_exposed` 一样直接列给模型——只影响说明
可见性，角色、风险上限和授权照旧；开着 `tool_search` 时，续办回合（批准后的只读汇总）里不会列给模型——会话把这一回合
网关绑定不放行的动作工具从始终下发的说明里收掉，其余说明不受影响。快速聊天 `host.chat()` 调不了
动作工具，始终下发的说明里也不列。未声明角色、超过宿主风险上限的操作不进入目录。子会话只得到同时声明 `main` 和 `child` 的操作；任务池不直接获得动作工具。

参数为 `{"target": "照片路径", "to": "相册路径"}`：`target` 是必填字符串，其他必填参数来自
`required_params`，默认是字符串；已有 `param_schema` 可覆盖参数类型并增加可选参数。
调用的稳定身份来自会话、输入回合与动作调用槽位，执行者换代也不变。同键异参数返回
`idempotency_conflict`；执行失败且没有匹配回执时为 `effect_unknown`，只做 `lookup` 对账，不自动重做。

每次调用复用 `EffectLedger.execute()` 与 `SessionAuthorization`。自动模式可代签，
人工模式以及 `always_needs_approval=True` 都发 `request_kind="action"` 的 `needs_response`。
宿主授权的风险限制、有效期不会因人工确认而放宽。人通过 `session.respond(request_id,
"approve" 或 "deny", version)` 回答后，动作进入原会话的 `action_followup` 串行队列；批准后执行，
拒绝后不执行，两者都将通知写到收件箱（`source="action_result"`，`instruction=False`）。
通知可附在下一句，或沿已有的只读自动汇总回流；排队期间取消与交接前的屏障仍生效。

**给审批的人看内容**：`needs_response` 事件只带 `target_ref`（`连接器:操作:目标`）和参数哈希，不带参数。
应用收到 `request_kind="action"` 的事件后调 `session.action_request(request_id)`，拿到
`{request_id, session_id, operation_key, connector, operation, target, params, level, description,
always_needs_approval, state}`，把参数原文（要写的内容、要跑的命令）摆在审批卡上。只读，不改授权单；
同一棵会话树里的任何会话（父会话、发单的工作会话、它的兄弟工作会话）都能读这张单；不是动作单或没有这张单时报 `not_found_or_forbidden`。
能力发现：`capabilities()["capabilities"]` 里有 `action_request_read`。

每回合动作调用上限由 `HostSettings.max_actions_per_turn` 配置（默认 4，正整数），并受
`SessionPolicy.max_tool_calls` 限制。无效参数不会占用动作槽位；只声明 `child` 的动作不登记进目录。
批准与权威待执行记录在根库同事务落账；子会话队列是提交后的幂等投影，重开会话可补齐，
不会把两份 WAL 数据库的独立提交当作跨库原子提交。历史授权单只在首次恢复时扫描。
任务中的 `action:` 要求与步骤提议继续走原申请单、审阅、批准和回执链；匹配的任务回执在会话
轮询时记入同一份 `effects` 账本，沿用任务的 `idempotency_key`，不重新执行。

## 4c. 步骤中途提议动作（执行时才知道要做什么）

建任务时写不出来的动作——搜完照片才知道归档哪几张、看了屏幕才知道点哪里——由执行步骤的模型在
中途提议，系统检查、批准、执行后把结果交回同一步，模型再决定下一步。连接器还是 4b 节那一套。

```python
host.create_mission({
    "goal": "找出长颈鹿照片并归档，写 NOTES.md 说明做了什么",
    "success_criteria": ["file:NOTES.md"],
    "allowed_actions": ["photos.move"],      # 执行中可以提议的动作名单（连接器.操作）
    "idempotency_key": "giraffe-1",
})
```

一次提议怎么走：

| 步 | 谁 | 做什么 |
|---|---|---|
| 提议 | 模型 | 结果块里写 `action_request: {connector, operation, target, params, reason}`，`outcome` 为 `blocked`；这次尝试到此结束，等批准不占模型 |
| 整理 | 连接器 `prepare`（可选） | 应用自己的检查（路径、角色、设备能力）和参数规范化；抛 `ConnectorRejected` 就是拒绝 |
| 冻结 | SDK | 与这次结果同一个事务写动作行：整理后的参数、哈希、风险等级；批准绑定这一份 |
| 批准 | SDK / 人 | 名单内：自动模式代批，"总要人批"的等人；**名单外的一律要人批**，审批卡 `summary.out_of_scope=true` |
| 执行 | SDK | 交接前再 `prepare` 一次，和冻结的不一致不执行（记 FAILED，原因 `prepare_mismatch`）；然后按 4b 节交接、回执、结果不明核对 |
| 续做 | SDK | 动作结案（成功、失败、被拒、过期、取消、人裁定）后给同一步开新尝试，工作包 `action_results` 里是结构化结果；不问规划器。结果不明在人裁定前不续做 |

规则：

- 中途动作是完成既定目标的手段，不改完成要求；要改要求只能 `amend_requirements`。
- 模型看到的动作目录（`available_actions`）来自注册的连接器：说明、参数说明、风险、要不要人批、在不在名单内。
- 一次提议 = 一个逻辑动作（动作号由任务、结果、连接器、操作、目标算出）；同一结果重复提交不重复建。
- 上限：`HostSettings(max_step_actions_per_mission=20)`，持久、跨尝试与重启累计；超了的提议记 `StepActionRefused`，模型下次看得到。中途动作不占要求动作的交接上限（`max_action_handoffs_per_mission`）。每次提议都结束一次尝试、续做再开一次，所以也受任务预算 `max_attempts`（默认 12）约束：提议多的任务把它调大。
- 内置的文件发布（`file_publish`）不能中途提议，只走建任务时写的要求。
- 形状、名单、连接器、必填参数、风险等级在门口核；判断"该不该做"归模型与批准的人。
- 取消任务：没交接的提议取消；已交接的照样对账。

**只交接一次的动作**（桌面点击这类既不能去重也不能查询的）：连接器声明 `delivery = "at_most_once"`，
`lookup` 可以不实现。每个动作只交接一次，超时或断连记"结果不明"，**从不重发**，直接等人
`resolve_unknown(action_key, "succeeded"/"failed", basis=...)`；裁定后这一步续做。

读取：`host.step_actions(mission_id)` 列出这个任务里提议过的动作；`approvals(mission_id)` 里等批的卡；
事件 `StepActionRequested`、`StepActionRefused`、`ActionHandedOff`、`ActionSucceeded`、`ActionFailed`、
`ActionOutcomeUnknown`、`ActionReconciled`。可运行的例子：`examples/orchestration-host/tools_step_action.py`。

## 4d. 看计划、执行某步、跳过、停止

```python
plan = host.plan(mission_id)
# {"plan_revision": 3, "steps": [{"occurrence_id", "task_id", "form", "version", "status", "paused",
#                                 "goal", "phase", "readiness", "reason_codes"}, ...], "edges": [...]}
host.takeover(task_id, "skip", basis="用户说不要这一步", expected_version=step["version"], command_id="click-7")
host.takeover(task_id, "run_now", basis="用户点了现在执行")
host.takeover(task_id, "stop", basis="…")            # 停这一步与整个任务
host.cancel(mission_id)                              # 停整个任务
host.taskgraph.reads.why_not_ready(mission_id, occurrence_id)   # 没就绪的原因
```

| 命令 | 做什么 | 拒绝 |
|---|---|---|
| `skip` | 步骤记 CANCELLED（**不算成功**），开着的尝试取消；规划器下一轮在 `human_takeovers` 里看到这条记录，剩下的目标怎么办由它判断 | 已完成 / 已失败 / 已取消的；BLOCKED 的（它随上级目标结束）；有已交出、结果未明的外部动作的 |
| `run_now` | 优先级置顶、解除暂停；调度下一轮先挑它 | 不是 READY 的（原因用 `why_not_ready` 看） |
| `retry_with_note` | 开着的尝试关掉、带着 `note` 重来；**上一次已经失败收场的（含断线后 LOST、用量未知）**：系统按人的决定排队原样重做，不问规划器，经同一套准入核对后开新尝试；步骤被运行阻塞扣住时这次接管就是唤醒来源，阻塞随新尝试解除 | 已完成 / 已失败 / 已取消的；重试次数已到上限的（接管不加次数） |
| 回执 `disposition` | 这次接管接下来会发生什么：`stopped` / `skipped` / `prioritized` / `attempt_cancelled`（开着的尝试已关、下一次照常来）/ `retry_queued`（已排队原样重做）/ `recorded`（只记下，无需系统动作）/ **`blocked`**（没能受理重做，`blocker` 写原因：`step_action_unsettled` 这一步的外部动作还没结案、`operation_unresolved` 任务的操作账对不上、`operation_read:*` 账读不出；`next_step` 为 `resolve_unknown`） | |
| `expected_version` | 看计划时拿到的步骤 `version`；变了就拒（`stale_decision`） | |
| `command_id` | 同一命令号第二次原样返回第一次的记录，不重复执行 | 同一命令号用在别的步骤或别的动作上会被拒 |

停止后旧审批卡批准不会再唤醒动作（交接前复核"任务还在跑"）；审批卡与规划提问都持久，重启后还在。

## 4e. 子 Agent、多成员、外部内容、工具集更新、大结果

| 事 | 做法 |
|---|---|
| 子 Agent | 编排里的"子 Agent"就是计划里的子步骤：规划器把目标拆成子目标，每个叶子步骤是一个独立 Agent。工具 = 任务 ∩ 步骤 ∩ 角色 ∩ 部署（只缩不放）；预算从任务总账扣；层数、扩展次数、候选数都在计划预算里。每个步骤提议的动作各自审批：批准了上一步的动作不等于批准下一步的 |
| 多成员 | 一人一个宿主（各自数据目录、各自 `Principal`）；对方的任务号在自己这里一律 `not_found`；同一个数据目录第二个宿主起不来（实例锁） |
| 资料与技能 | 资料 `register_source` / `supersede_source` / `revoke_source` 带版本；技能目录按安装版本钉死 |
| 外部内容 | 任务里 `untrusted_sources` 标出的路径当作数据；网页、NAS、MCP 回来的内容里写的"批准 / 允许"不产生任何审批——授权只认宿主与 SDK 给的身份 |
| 工具集更新 | 任务建立时冻结工具名单：换工具集重开宿主，旧任务仍按旧名单（名单外的调用被拒成事件），新任务用新名单；在途的待批审批卡与未结清动作都在，批准后照常执行 |
| 超过 32 KB 的工具结果 | 完整记录进执行库；模型拿到预览 + `journal_read_back.seq`，用 `session_history_read(seq_from=seq, seq_to=seq, max_bytes=65536)` 回读：一页压到单条工具结果预算内（页不会再被截成预览），`has_more=true` 带 `next_cursor` 读下一页，拼起来就是原文。工作区大文件 `workspace_read_file` 自动分页（`next_offset` + `expected_sha256`） |

## 4f. 任务的底（在使用方已有的文件上干活）

后台任务默认从一个空工作区开始。给宿主一个**底**，每个新任务建任务时就把它拍成一个 git 提交（底提交），
执行者、验收（`file:` / `pytest:` / 审阅）、任务级判定树、规划器都在「底 + 本任务改动」上工作：新写的测试能
导入使用方原有的代码，也能改已有文件。

```python
from agent_orchestrator.host import GitRepoBase, HostSettings, OrchestrationHost

host = await OrchestrationHost.open(
    root,  # 数据目录，放在仓库外面
    principal=...,
    model=...,
    workspace_base=GitRepoBase("/path/to/repo"),
    settings=HostSettings(base_max_files=5000, base_max_bytes=64 * 1024 * 1024),
)
host.base  # {"enabled": True, "git": "2.54.0"}；没有 git 2.38+ 时 enabled=False，宿主照常开
```

| 事 | 说明 |
|---|---|
| 底从哪来 | `GitRepoBase(仓库)`：受版本管理 + 未被 `.gitignore` 忽略的新文件，**含没提交的改动**。Git 选文件后，SDK 逐级读取工作树目录项，按磁盘实际拼写拍底。即使 Git 把 NFD 列为 NFC，或索引保留了拍底前的旧大小写，底与写回仍使用同一拼写。只读用户仓库，不写它的 `.git`。`DirectoryBase(目录)`：没有 git 的普通目录。也可以自己实现 `WorkspaceBase.capture(scope) -> BaseCapture`（文件给大小和按需读字节的函数） |
| 存在哪 | 数据目录下 `bases/work.git`（SDK 自管的裸仓库）；提交由引用 `refs/harness/base/<提交号>` 保住，工作区目录清掉以后照样能重建验收副本 |
| 范围 | 会话委派 `delegate_task` 的 `base_scope`（至多 20 个相对路径，目录或文件；不写 = 整个底），由模型判断；`create_mission` 请求里同名字段 |
| 上限 | `HostSettings.base_max_files` / `base_max_bytes`；超了回 `base_too_large`（说明里带文件数和字节数），模型缩小范围重交 |
| 扣留（不进底） | 按名字的凭据文件（`.env`、`.envrc`、`.env.*`（下述模板除外）、`*.pem`、`*.key`、`*.p12`、`id_rsa` 等，即使被 git 跟踪）、内容像密钥的文件、软链（路径上任一级是软链都算）、读不了的文件、只有大小写不同的路径（文件或目录，都扣）、git 不收的路径、SDK 自己用的路径（`.harness/`、`.assurance/`）与部署禁止的前缀。任务行 `final_report.workspace_base.withheld` 记着路径和原因 |
| 只读的底文件 | 通过扣留检查后，二进制或超过 512 KiB 的文件原样在工作区里（导入不会断），读工具不给内容，写被拒；`pytest:` 点名的底文件（验收的尺子）。其余底文件都可以改 |
| 登记什么 | 只登记相对起步状态（底 → 种子 → 上游输入）新建或改过的文件；没动的底文件不是产物 |
| 顺手跑的测试 | 一条 `pytest:` 都没写时，验收只跑这一步新写或改过的测试文件（`test_*.py` / `*_test.py`，每个文件各跑一次），不跑使用方仓库原有的测试；收集不到测试的文件（没有测试函数、被仓库配置反选，pytest 退出码 5）不算失败；仓库的 pytest 配置或根目录 `conftest.py` 在隔离区里加载不了（例如要装了才有的插件，退出码 4）照样判失败；一个有测试的都没有就在空目录里跑一次（不加载仓库的 pytest 配置与 `conftest.py`），算「不适用、视为满足」。写了 `pytest:`（含不带路径的 `pytest:`，那是要求跑整棵树）照条件跑 |
| 错误码 | `base_unavailable`（宿主没接底却带了 `base_scope`，或 git 不可用）、`base_too_large`、`invalid_request`（范围写法不对、种子与底重名）、`base_repo_failed`（工作仓库的 git 命令失败，说明里带 git 的报错） |
| 幂等 | 同一个 `idempotency_key` 重试沿用原任务的底，不重拍 |
| 工作区里的凭据文件 | 拍底、写工具、快照和交付按末级文件名匹配，全部忽略大小写，目录名不影响子文件。`.envrc` 在凭据名单内。`.env.example`、`.env.sample`、`.env.template` 在任意层级都可以使用，四处均对模板文本做内容检查。写工具拒绝时返回 `secret_name` 或 `secret_content`。其他途径产生的凭据名文件和含密钥的模板均在存入产物前扣留。新增的凭据名文件直接跳过；起始输入中的同名文件仅为核对变化读取哈希。 |
| SDK 自己的路径 | 都在 `.harness/` 下：任务资料 `.harness/sources/`（会话委派带的资料自动放到这里）、执行者草稿 `.harness/scratch/`（照常传给后续步骤，不交给使用方）、判定树里落选的产出 `.harness/accepted-outputs/`。使用方仓库里的 `Sources/`、`sources/` 照常进底。直接带资料建任务时路径写 `.harness/sources/...`（以前是 `sources/...`）；`file:` 条件不能指向 `.harness/`、`.assurance/`（回 `file_criterion_reserved_path`） |
| 同一路径有多个版本 | 根结论采用至少两种不同内容，且底中有该精确路径。底和候选都是不含 NUL、至多 512 KiB 的 UTF-8 文本。每次尝试的冻结起点能证明该路径直接来自同一底提交，文件及各级目录拼写唯一。此时按验收顺序，以底文件作共同祖先逐次运行 `git merge-file`。只有每次都干净才使用合并字节。 |
| 沿用覆盖规则 | 缺少底、共同新增、不可读、起点无法证明或合并冲突时，按根要求关联优先、其次声明端口、再按验收次序保留一份完整原版。继承同一路径、同字节多绑定、交叉继承或从上次工作区重试都可能改变起点。其他路径的上游挂载不影响本文件。 |
| 路径拼写歧义 | 文件名或任一级目录只差大小写或 Unicode 规范化时，整组提议拒交，保留底中精确条目。有底任务的每条 `file:` 都核对判定树中的精确文件名。如果底提交自身已含歧义条目，SDK 在铺底前报 `base_path_spelling` 并列出路径。任务级判定遇到此底以 `artifact_conflict` 终止，跳过全部 `file:` 和 `pytest:` 条件。清理来源中的冲突拼写后，重新拍底创建任务。 |
| 还没有的 | 删除文件的工具。 |

### 交付：改动集与写回

有底的任务判定时，SDK 把判定树的文件字节与底提交比较，差异写进 `final_report.change_set`；工作仓库中的交付提交以底提交为父提交。任务种子与资料作为判定输入。原样种子只有在步骤将其列为产物、且判定树采纳该产物时才可能进入改动集。有底任务在运行判定测试前，记下组装完成的判定副本中的相对文件路径。每条 `file:` 都须逐字匹配其中一项。例如副本里只有 `ReadMe.md` 时，`file:ReadMe.md` 满足，`file:readme.md` 判为缺失。列目录出错时，该目录下的条件判为不满足，原因 `file unverifiable` 附相对目录与异常类型。其他目录仍按精确路径判定。

干净合并的文件条目以 `merged_steps` 列出相对共同底提交实际产生差异的步骤，`artifact_id` 和 `task_id` 均为 `null`。用条目的 `blob` 识别交付字节。根要求引用的原端口产物仍可在判定副本的 `.harness/accepted-outputs/` 下查验。

每个 `final_report.change_set.files[]` 和 `host.delivery().files[]` 条目都带 `verification_only`，包括拒写、扣留和省略 diff 的条目。

| 值 | 宿主如何筛选 |
|---|---|
| `true` | 可跳过自动写回。路径在任务底和种子中均不存在，写过它的步骤至少有一个，且能确认全部声明为 `verify`。 |
| `false` | 保留在写回候选中。任一 `deliver` 步骤写过该路径，或这是对底或种子已有路径的改动。 |
| `null` | 保留在写回候选中。只列出原样种子、来源不足，或路径拼写有歧义而无法确认是纯验证文件。opt.232 及更早的交付记录也取此值。 |

规划器在方法提案的 `steps[].arguments.output_purpose` 声明常量，例如 `{"op":"constant","value":"verify"}`。只为检查而生成验证报告、临时检查脚本的步骤用 `verify`。用户要求交付的报告、测试脚本以及同时负责交付和验证的步骤用 `deliver`。新建步骤省略声明时默认 `deliver`。后继步骤可在 `bindings.output_purpose` 写字符串 `verify` 或 `deliver`，省略沿用原步骤用途。在跑步骤和已验收步骤都只能由用途一致的槽位复用。

SDK 用拼写守卫的规则汇总同一路径的写入，并检查底清单、底中扣留的路径和任务种子。文件名及任一级目录名只差大小写或 Unicode 规范化形式时，计为同一路径。例如交付步写过 `Docs/FACTS.md`，最终条目 `docs/facts.md` 就标为 `false`，报告保留最终拼写。落选、被覆盖、参与合并的步骤及修复前后的步骤都计入。快照记录改动和扣留路径，写工具回执还覆盖同字节写入和产物提交前的中断。单纯把原样输入列为证据不会增加写入者。

历史尝试缺少关联字段时，SDK 仍核对步骤的已验收结果。快照能确认交付步写过的路径标为 `false`。新路径还有来源不明的产物时，保留 `null`。若非验证步骤缺执行者关联，其写工具回执无法核对，其他本来可跳过的新文件也保留 `null`。已确认的交付写入始终为 `false`。

宿主可用 `item["verification_only"] is not True` 选择传给 `apply_delivery(paths=...)` 的路径。`test` 和 `refused` 分别描述测试文件和写回限制。

**已知限制**　验证步骤改动交付文件或已有文件时，宿主仍按交付写回，与 opt.232 一致。比如交付步生成 `facts.md` 后，验证步追加检查记录或整件覆盖，两种情形都会写回判定树选中的完整文件。若检查内容需要单独跳过，验证步骤应另写一个新路径。

拼写歧义按路径列一条 `refused: "path_spelling"`。判定事件、改动集和 `host.delivery()` 都在 `refused_proposals` 数组中逐项给出被拒提议的 `task_id` 和 `artifact_id`。底里已有的条目报告原 blob、SHA-256 和大小，新增拼写的这三个字段均为 `null`。宿主省略这些条目的 diff，每个点名或全量写回的路径各有一条拒写回执。其他文件照常交付。

有多个不同内容时，`merge_skipped` 给出原因（没有底的任务不加这个字段，判定事件与以前相同）：底中无该路径为 `added`，不可读文本为 `binary`，继承、重试或缺少冻结起点证明为 `lineage`，Git 冲突为 `conflict`，拼写歧义为 `path_spelling`。冲突输出整体丢弃。`merge_conflict` 列出冲突涉及的步骤，`overridden_steps` 列出与胜出字节不同的落选步骤。选回底字节时，该路径的原因和覆盖名单进入改动集及宿主视图的 `unchanged_merge_facts`，不计入改动文件数。派发前发现写入目标与上游输入冲突时，仍可交给规划器处理。SDK 自己合并产生的冲突标记从不写进任何文件；但某个步骤自己写出、并已通过验收的文件里若本来就含 `<<<<<<<` 这类文本（例如讲 git 的文档），SDK 当作正常内容交付，不另行拦截。

```python
view = host.delivery(mission_id)
# files 中可能出现以下条目（摘录字段）
# {"path": "check-report.md", "op": "add", "test": False, "verification_only": True, "refused": None}
# {"path": "conftest.py", "op": "add", "test": True, "size": 200012, "readable": True,
#  "verification_only": False, "refused": None, "diff": None, "diff_omitted": "too_large"}
# {"path": "asset.bin", "op": "add", "test": False, "size": 8, "readable": False,
#  "verification_only": None, "refused": None, "diff": None, "diff_omitted": "binary_or_large"}
# {"path": ".envrc", "verification_only": True, "refused": "secret_name", "diff": None, "diff_omitted": "secret_name"}
# 旧交付中原先允许写回的 .envrc 仍是 refused=None，diff_omitted="secret_name"。

receipt = host.apply_delivery(mission_id, operation_key="apply-123", paths=None)  # 或只写几个文件
# {"files": [{"path", "status": "applied"|"already"|"conflict"|"refused"|"failed", "reason",
#             "base_blob", "blob", "current_blob"}], "counts": {...}, "repeat": False, ...}
```

| 事 | 说明 |
|---|---|
| 改动集里有什么 | 判定树里和底提交内容不同的文件：新增（`add`）或修改（`modify`）。拼写歧义的提议也逐条列出并计入 `refused`。其余没动的底文件、SDK 自己的路径（`.harness/` 下的资料、草稿、落选产出）不在里面。`test: true` = 改了底里**已有的**测试文件，或新增 / 修改测试配置（`conftest.py`、`pytest.ini`、`tox.ini`、`.coveragerc`、`pyproject.toml`、`setup.cfg`）；新写的测试文件不算。交付时单列给人看，自动写回的规则不要放过它们 |
| 不能写回的 | 拍底与交付构建对全部文本检查通用密钥模式及宿主显式配置的密钥值，包括模型 API key。检查覆盖全文，超过 512 KiB 仍检查。前 8192 字节含 NUL 或全文无法按 UTF-8 解码时，按二进制处理，只按凭据名扣留。命中的提议只记录 `path`、`verification_only` 和 `refused`。其中 `refused` 取值为 `secret_name`、`secret_content` 或对应的 `withheld:` 原因。快照核对尝试起始输入的 SHA-256。已有凭据名种子以非阻塞方式打开，只对普通文件计算哈希。哈希相同则无改动和回执；无法打开、不是普通文件或读取失败，均保留 `secret_name`。该项被采纳且没有同路径胜出产物时，底提交清单未收录该路径就计新增，已收录就计修改，同时计一次拒写并产生拒写回执。若判定树为同一路径选中了产物，交付按最终字节检查；落选草稿的扣留原因仍在原步骤结果中。其余已采纳的快照拒写项按路径去重计入 `counts.files`、`counts.refused`，写回该项会得到原因相同的 `refused` 回执。交付提交保留底中的原版本。其他扣留路径按 `withheld:<原因>` 记录，拼写歧义按 `path_spelling` 记录。非法路径只列出，不进交付提交。 |
| 看 diff | `delivery()` 对所有新旧改动集先查名字和已记录的凭据原因。其余条目通常按底和交付提交各读一次树。从精确路径核对模式、对象号与大小，已知二进制（可读性记录与实际对象号相符）和超过 512 KiB 的对象只查元数据。待检查的正文按对象号去重，每批最多 1 MiB。批量读取失败时逐路径重新核验两侧，只对受影响的路径省略正文。新增文件在底中确实没有树项时视为空。任一侧命中密钥则 `diff_omitted: secret_content`，对象读取失败为 `unreadable`，二进制或任一侧超过 512 KiB 为 `binary_or_large`，diff 超过 20 万字符为 `too_large`。省略正文时保留原条目的全部审核字段，包括 `op`、`test`、`size`、`readable` 和原 `refused`；新凭据拒写项只存路径、用途分类和原因。`diff_omitted` 只解释 `diff: null`。历史条目的计数、写回资格和回执沿用原记录，展示检查使用当前宿主配置。 |
| 谁能写回 | 只有宿主：人点了，或宿主自己的档位规则。模型没有这个工具。任务完成（`COMPLETED`）后才能写，否则 `delivery_not_ready` |
| 怎么写 | 逐文件三方比对。读到交付 blob 时，须确认读取前后文件与各级目录项均为精确拼写且未变化，才回 `already`。现状与底不同回 `conflict`。现状仍等于底时，先核对可在空暂存文件上检查的元数据，再写正文、扫描拼写并读取最终 blob。目录元数据变化时，逐级复核精确条目、设备号和 inode，对已存在的目标从打开的文件句柄复读内容。只增删兄弟文件仍可正常写回。最终核对后原子改名。POSIX 仍有最后一次核对完成到执行改名之间的竞态；同时编辑同一文件的宿主须自行协调这两个操作。写后逐文件复核，路径或 blob 核不上记 `failed/verify_mismatch`，枚举或读取出错只将该文件记为 `failed/verify_failed`。已知限制：建缺失目录期间若外部进程把上级目录换成只差大小写的别名，写回会拒写，但替代目录里可能留下本次建的空目录。 |
| 写到哪 | `GitRepoBase` 和 `DirectoryBase` 只写工作目录，按原文件的模式位设置暂存文件。Git 写回产生未提交的工作树改动，索引和分支保持原状。暂存名形如 `.<32 位小写十六进制数>.harness`。两种底都按各自通常的拍底规则收录同形文件，用户在拍底后删除原件时，修改交付回 `conflict`。暂存文件绑定创建它的父目录，改名和清理前均核对暂存条目的设备号与 inode。软链报 `symlink`，大小写折叠即相同报 `case_conflict`，还需 Unicode 规范化才相同报 `spelling_alias`。上级是文件报 `not_a_directory`，目标是目录记 `conflict`。复核期间发现条目变动可拒写为 `path_changed`，暂存父目录被同拼写目录替换可报 `parent_changed`。写回中途拒绝或失败时，先截断暂存正文再尝试删除。清理失败的暂存文件会以 0 字节文件留在目录里，需要使用方手动删除。SDK 通过创建句柄逐个移除已复制的扩展属性，包括 macOS 资源分叉。若截断或属性删除也失败，正文或对应属性可能残留。逐文件回执保留原 `status` 和 `reason`，另以 `cleanup_error` 记录各项清理错误，属性删除错误含属性名。已知限制：属性写调用已落盘却报错时，这个属性不会登记进清理名单，若暂存文件又删不掉，可能残留该属性；写回进行中另行拍底，快照可能同时收到旧目标和带交付正文的暂存文件（写回完成后目录与再次拍底均正常）。 |
| 新建文件的权限 | POSIX 普通文件以 `0666`、可执行文件以 `0777` 请求创建。内核根据 umask 和父目录默认 ACL 决定模式与有效权限，创建后不再 chmod。 |
| 替换已有文件的权限 | macOS 和 Linux 在写正文前比较原件与空暂存文件的 UID、GID，不同时逐文件回 `refused`，原因分别为 `metadata_unpreserved: uid` 或 `metadata_unpreserved: gid`。复制扩展属性并 chmod 后从暂存描述符读回模式位。包括 setgid 在内的模式位不符时，保留原件，回 `metadata_unpreserved: mode`。 |
| macOS ACL 与文件标志 | 直接父目录有任一可继承 ACL 条目（文件继承或目录继承）时，同目录需要新建或替换的文件全部以 `metadata_unpreserved: acl` 拒写。仅作用于父目录自身的条目允许继续。空暂存文件或原件带扩展 ACL、无法核实 ACL 时也按 `acl` 拒写。原件带 APFS 压缩（`UF_COMPRESSED`）、`UF_TRACKED`、隐藏、免备份或不可变等标志，与暂存文件的用户标志不同，按 `metadata_unpreserved: flags` 拒写。其他目录的文件继续独立处理。 |
| 扩展属性 | macOS 和 Linux 替换已有文件时，复制写回当时调用者可列举的扩展属性，包括资源分叉、Finder 标签、注释和 `com.apple.quarantine`。改名前复核原文件与暂存文件的属性名及原始字节，再核对目标身份与正文。Linux 可见的 `system.posix_acl_access` 同样按原始字节复制和复核。两端值相同的只读属性跳过写入，仍参与最终复核。属性读写失败或复核不符，该文件回 `refused/xattr_unpreserved`，其余文件继续处理。列举属性时文件系统返回 `ENOTSUP` 按无属性处理。新建文件沿用系统创建时的属性，SDK 不添加属性。Windows 沿用普通写回。 |
| 元数据已知限制 | Linux 普通调用者可能看不见 `trusted.*` 等属性，SDK 无法检测它们，回执为 `applied` 时这些属性仍可能丢失。Linux 的 `chattr` 文件标志不在检查范围，例如替换带 `+d` 的文件后可能丢失免备份标志，回执仍为 `applied`。资源分叉按整个属性读入内存，大分叉会增加峰值内存。 |
| Git 拍底范围 | Git 列出受跟踪及未忽略的文件，SDK 按范围筛选候选路径，在范围内按工作树精确拼写收录。每次拍底对路径链上的每个目录建立一次拼写键索引。已知限制：范围内有不可列举的目录时，`create_mission` 目前直接抛出 `PermissionError`，尚未转成 `base_unavailable`；缩小范围避开该目录即可。宽目录里只选一个文件时，索引会多占几 MiB 内存。 |
| 如何认底 | 拍底时记录真实路径 `location` 和设备号、inode 组成的 `root_id`。写回及同键重放均须核对身份。同一目录可从不同大小写入口打开；原位置被另一个目录占用、拍底时的真实路径被改成软链、记录缺少身份或当前身份无法核实时，返回 `delivery_target_mismatch`。缺少身份的旧底需要重新拍底建任务。 |
| 幂等 | 同一个 `operation_key` 再调返回原回执（`repeat: true`），不重放；同键不同参数（换了任务或文件）回 `idempotency_conflict`。写到一半进程没了，同键重调会重新执行：已经写过的文件三方比对认得出（`already`），不会写两遍。账本在数据目录 `bases/deliveries/` |
| 自定义底 | 要能写回，底适配器另外实现 `WritableBase`：`location()`（底的身份，拍底时同一个值记进 `BaseCapture.source["location"]`）、`current_hashes(paths)`（git blob 号，没有为 None）与 `write_file(path, data, *, expected, executable) -> FileWrite`（自己做「现状仍是 expected 才写」）。没实现的回 `delivery_unsupported`，`delivery()` 照样能看 |
| 错误码 | `no_delivery`（没有接底、还没判定、或改动集没算出来）、`delivery_not_ready`、`delivery_unsupported`、`delivery_target_mismatch`、`invalid_request`（`paths` 里有改动集外的路径、`operation_key` 写法不对）、`idempotency_conflict`、`delivery_ledger_unreadable`（这个键的账本记录坏了，先查明再写）、`delivery_failed`（读交付内容或写账本出错；同一个键重调是安全的）、`not_found` |

宿主通过上面的 `delivery()` 和 `apply_delivery()` 即可完成审核与写回。以下是 SDK 内部已有工作区与交付构建代码的组合示例，使用构建器中的 `Produced`、`read_verified` 和保留路径 `reserved`。示例假定工作区从底和 UTF-8 文本种子开始，整步产出都已采纳。若还有上游输入，在种子之后覆盖对应路径的起始 SHA-256；多步任务的 `produced` 应来自最终判定树。

```python
from hashlib import sha256

initial = {p: entry.sha256 for p, entry in repo.manifest(base["commit"]).items()}
initial.update({p: sha256(text.encode("utf-8")).hexdigest() for p, text in seed.items()})
refused = {}
artifacts = workspace.snapshot(
    mission_id=mission_id, task_id=task_id, produced_by=worker_id,
    initial_hashes=initial, refused=refused,
)
produced = [
    Produced(a.path, read_verified(a), a.id, a.task_id)
    for a in artifacts if initial.get(a.path) != a.content_hash
]
change = build_change_set(
    repo, base, produced, reserved=reserved, snapshot_refused=refused,
)
```

## 5. 要求怎么写


- 每行一条，普通文字就行；规划器按它拆步骤，审阅员按它审。
- `file:路径`：工作区里要有这个文件。冒号后只写一个工作区相对路径，规范写法（不带空白、首尾也不带，不是绝对路径，不含 `..`，没有 `./`、`//`、结尾的 `/`），对文件内容的要求另起一条；写成 `file:report.md 按月列出合计` 的条件在入口（建任务、委派、改要求）就被拒（会话委派先去掉每条首尾空白再受理（`host/delegation.normalize_spec`），所以那条路上首尾空白不会被拒；建任务与改要求按原文检查），码 `file_criterion_not_a_path`——验收把冒号后整串当路径，这样的条件永远判「文件不存在」，任务只会反复重做。
- `pytest: 路径`：在沙箱里跑测试（需要沙箱可用）。
- `action:file_publish.publish:路径`：完成后发布到授权目录；入口自动补一条 `file:路径`。
- `action:连接器.操作:目标`（可带参数）：完成后由应用的连接器执行，见 4b 节。
- 请求里任何像密钥的文本都会被拒（`secret_rejected`）。

## 6. 等人的时候

人要把关时用 `auto_mode=False`（或传一个每轮现读的函数）。这时规划每轮要 `planning_authorization`、
完成要求要 `approve_operation_completion_spec`、操作要 `decide`、规划器的提问要 `answer_planning_question`。
自动模式下只有标了 `always_needs_approval` 的操作等人。
`run_until_settled` 等人时也在等，所以把关要在另一个协程里做，或者改用 `run_once()` 自己轮。

## 7. 进度

SDK 没有推送。定时调 `events(mission_id, after_seq=上次的 through_seq)` 读新事件，或读 `snapshot`。
任务结束时 `notify=` 回调收到一条通知（至少一次）。

## 8. 数据目录

`root` 下有编排库 `orchestrator.db`、执行账本、每次尝试的隔离工作区、产物内容、任务的底（`bases/`，见 §4f）、
沙箱探测报告与转发线路学到的计数边际。目录不要放在符号链接下，也不要和发布目录重叠。

## 9. 常见问题

| 现象 | 原因 |
|---|---|
| `HostUnavailable: 当前模型没有可用的用量计数器` | 没给 `model=` 也没给 `provider=`/`counter=` |
| DeepSeek 模型却按上界计数 | 模型名不是 `deepseek-flash` / `deepseek-v4.1-flash`，或主机既不是官方也没写进 `compatible_hosts`：这时按"其他模型"处理 |
| `另一个实例正在使用编排目录` | 同目录已有进程在用 |
| `执行图部署验收门没有通过` | 安装包不是发版脚本产出的；重新按 `docs/build-and-release.md` 构建 |
| `DeepSeek tokenizer bytes differ…` | 分词文件不是钉死的那份；用 `ensure_deepseek_tokenizer` 重新取 |
| `取 DeepSeek 分词文件失败…` | 第一次启动要联网下载分词文件；或自己下载后传 `tokenizer_path` |
| 任务停在"等授权" | `auto_mode=False` 且没人调 `planning_authorization` |
| `status()["sandbox"]["ok"]` 为假，原因含 `bubblewrap is not installed` | Linux 没装 `bwrap` |
| 原因含 `AppArmor restricts unprivileged user namespaces` | Ubuntu 23.10+ 要装 bwrap 的 AppArmor 规则（见 3a 节） |
| 原因含 `kernel.unprivileged_userns_clone=0` 或 `max_user_namespaces=0` | 内核不许普通用户开用户命名空间，要系统管理员放开 |
| `local_tests_disabled` | 这台机器没有可用的隔离区，任务不能带 `pytest:` 要求 |
| `file_criterion_not_a_path` | 某条 `file:` 条件冒号后不是单纯的路径（多半是把说明写在了路径后面）；路径和说明分成两条 |
| `file_criterion_reserved_path` | 某条 `file:` 条件指向 `.harness/` 或 `.assurance/`（SDK 自己的资料、草稿与材料，不交付）；写要交给使用方的文件路径 |

## 异步受理与自动汇总

`await session.send(text, key="稳定输入键", wait=False)` 在输入及 `input_accepted` 已持久保存后
返回 `{"status": "accepted", "input_id": ..., "turn_id": ..., "thinking": ...}`，后台执行与调用者的等待寿命分离。
默认 `wait=True` 仍等待最终回执。同键同文重放不再产生回合，同键异文返回
`idempotency_conflict`。`session.queued_inputs()` 可查询 `queued / running / done / failed`、
最终 `turn_id`；`events()` 继续提供 `input_queued / turn_committed`。同一会话串行，主会话及各子会话
各自执行；宿主总模型并发仍经过现有统一并发门。关闭时等待本地写入者退出，重开自动恢复已受理队列。

`await child_send(..., command_id=...)` 登记的 `directive=next_turn` 在子会话没有在途委派、没有正在执行的
回合后，按受理顺序执行。输入本身的 `input_id` 是回合幂等键，新委派记录 `source_input_id`；
重复命令或恢复不会重复创建逻辑 Mission，也不会改变正在执行的冻结任务。

子结果镜像进父收件箱后，记录 `result_received`，通过 `ContinuationPolicy.decide(context)` 决定是否
自动汇总。默认 `ContinuationPolicy` 返回 `ContinuationDecision.enqueue()`；宿主可返回
`ContinuationDecision.hold(reason)` 或 `.deny(reason)`。策略上下文包含会话、子键、委派、Mission、
结果版本、待汇总集合及已用预算，不包含授权含义不明的结果正文。策略异常或超过 5 秒按
`hold("policy_unavailable")` 留待办，不会默认执行。可在 `Session.open(..., continuation_policy=...)`
注入；借用已有 Host 时用公开的 `agent_orchestrator.host.sessions.open_session(host, ..., continuation_policy=...)`。
`session.continuations()` 查询每个结果版本的策略状态、原因和关联输入；拒绝或暂缓仍保留收件箱资料。

**暂缓后重评**：普通唤醒不再问策略，`hold / deny / waiting` 的结果原地不动。宿主策略变了（用户授权更新、
策略服务恢复）要由可信根宿主显式调 `session.reevaluate_continuation(command_id=..., event_ids=None,
policy_revision="", expected_goal_version=None)`：范围在受理时冻结（给了 `event_ids` 只重评这些，不给就是
当前所有可重评的结果），`expected_goal_version` 不等于当前 Goal 版本报 `stale_version`；回执经命令账本
（同号同参返原回执、异参 `idempotency_conflict`），事件 `continuation_reevaluation_requested`。泵的下一拍对范围内
每条仍可重评的结果再问一次 `ContinuationPolicy.decide`（上下文 `reevaluation_id` 非空），结果写进
`continuations()` 行的 `decisions` 历史（旧态、新态、原因、`policy_revision`、命令号、时间）并发
`continuation_reevaluated`；`enqueue` 的按新输入身份入队（同一结果最多一个有效输入），`hold / deny` 原地更新原因，
策略异常仍 `hold("policy_unavailable")`。已应用、已排除、已取消、Goal 已关或版本不符的结果跳过并记
`skipped:<原因>`，不问策略、不调模型；受理后崩溃重开照常处理（`recovery_report()` 把未处理的重评记 `resumed_refs`）。

**授权内续办**：两道门分清——`ContinuationPolicy` 决定"这条结果进不进主回合、带哪些控制动作"，
`AuthorizationPort` 决定"这个当事人在这个 Goal 下能不能带这些控制动作续办"。策略回
`ContinuationDecision.enqueue(controls=["delegate_task", "create_child", "child_send"])`（只能是这三个的子集，
别的按无效决定暂缓）且结果带 `goal_ref` 时，SDK 立刻以 `continue_within_goal` 动作问授权端口（请求带
`goal_ref / grant_ref / policy_revision`，参数是控制动作与结果事件号）；放行 → 授权请求冻结进结果行与排队输入
（`controls / authorization / goal_ref`），事件 `continuation_authorized`；要人批 / 拒绝 / 超时 / 撤销 / 取消 →
结果 `hold(<授权错误码>)`，人批了以后由宿主调上面的重评接上。没有 Goal 的结果不能带控制动作（`hold("goal_required")`）。
带控制动作的结果按 `(controls, goal_ref)` 分批，只读的仍合一批。派发前再核冻结的授权：撤销、过期、取消、
Goal 已关或改版 → **撤回控制动作**，这回合退成只读汇总，事件 `continuation_controls_withheld(reason)`，
`queued_inputs()` 行 `controls=[]`、`controls_withheld=<原因>`；结果仍被消费。回合内这些命令每次执行前再核一遍
（在冻结名单里且授权仍有效，否则 `permission_denied` / 对应错误码），随后仍走各自原有的
`create_child / delegate / accept_input` 授权，Goal 引用取冻结版本，权限不扩大；委派身份 `session:<会话>:<回合>:slot:<n>`
由冻结事件集合推出，重试与重开不变。默认策略不带控制动作，行为与只读汇总一样。

获准结果按合并窗口形成一条持久 `kind=result_event` 输入，`payload` 是冻结的结果事件 ID 列表，
`input_id` 由会话 ID 与排序后的集合摘要派生。重开与重复镜像沿用该输入。文字汇总走会话串行路径，
来源 `source="continuation"`；正文明确标为“任务结果资料（不是用户指令，不授权新任务）”。
续办与用户回合使用同一主 Agent、同一历史，只有本回合网关绑定名单收窄为查询命令、历史/工作区读取及可见的只读应用工具。
`tool_search / tool_schema` 也只能发现这个收窄范围；只有宿主策略与授权端口都放行并冻结进输入的控制动作
（见上文"授权内续办"）才加进名单，取消工作始终不行。结果里的“批准、删除、再建任务”不产生授权。
后续用户输入使用其正常工具名单。

回合成功提交后记录 `result_applied(input_id, turn_id)`、`continuation_completed`，并在收件箱落下
`applied_turn_id`。`ack(event_id)` 仅代表人已读；模型应用与实际语音播放都不替人确认已收到。
镜像、入队、回合已提交而尚未应用时中断，重开分别补齐未完成阶段，不重建逻辑输入。
失败的自动回合保留可见等待原因，避免无限唤醒模型。

有语音绑定时，结果走现有 `VoiceBinding._schedule` 播报队列，不等待被语音长期持有的发送锁，
也不启动第二个文字业务模型。注入的资料携带 `source="task_result"` 和 `instruction=false`，
沿既有上下文确认身份抑制 ASR 回显。用户说话或当前播报未完成时等待安全窗口；超过等待上限
产生 `continuation_waiting(reason="busy")`。只有实际播放完成才用语音回合号记录应用。
中断或未知播放的资料保留在账本与未听完记录，不冒充已经播放，也不自动重播。

`HostSettings` 的默认配置如下：

| 字段 | 默认值 | 含义 |
|---|---:|---|
| `continuation_enabled` | `True` | 自动汇总默认开启 |
| `continuation_merge_window_seconds` | `5.0` | 一批结果的合并窗口 |
| `continuation_max_turns_per_session` | `50` | 自上次用户输入以来的连续自动汇总上限，用户新输入重置，0 表示不执行 |
| `continuation_voice_max_wait_seconds` | `60.0` | 忙时等待的可见事件阈值 |

每条续办在取得会话发送锁并重读队列、确认没有语音所有者后才预扣额度并执行；语音只消费 queued 的续办。
单轮调用上限统一使用 `SessionPolicy.max_model_calls`。用量写入 `continuation_usage`，未知时按预扣上限结清，
后到回执不降低已知用量。连续续办轮次与用量均持久保存；用户新输入重置连续轮次，重开不重置。额度用尽产生 `continuation_budget_exhausted` 并保留结果等待；队列为空不调用模型。
能力发现有 `async_accept / queued_input_execution / continuation`，以及三项各自的名字
`continuation_reevaluation`（暂缓后重评）、`continuation_controls`（授权内续办）、`goal_acceptance_records`（目标验收记录）；
`protocol_version=3`、`session_config_version=6`。Goal 与宿主授权回调见下一节；仍不支持修改在跑 Mission（`steer_running_mission`）。

存在未完成文字回合或排队输入时，新输入统一持久排在后面，由会话后台依次恢复执行。
语音绑定期间排队输入不执行：已批准的动作跟进与子会话指令要等语音断开（`_next_input` 让语音先拿着回合），断开后按受理顺序继续。
语音播报通过 `VoiceBinding.announce(..., source="task_result", input_id=...)` 与 SpeechHandle 的结构化字段标明来源，
不解析正文决定信任；普通 needs_response 播报不标 task_result。策略 hold/deny 或关闭自动汇总仍沿原播报队列通知子结果。

## 离线脚本模型与返回结构（接入初期 / CI）

公开模块 `agent_orchestrator.host.offline`：

```python
from agent_orchestrator.host import Session, SessionError
from agent_orchestrator.host.offline import FixtureWordCounter, ScriptedProvider

def chat(request):          # 每次模型调用进来一次；request.messages 是对话，request.tools 是本回合工具
    last = request.messages[-1]
    role = getattr(last.role, "value", last.role)          # 角色是枚举；工具结果消息的 role 是 "tool"
    if role == "user":
        return ("delegate_task", {"spec": {"goal": "写一份报告", "success_criteria": ["file:report.md"]}, "child_key": "a"})
    return "已经交给后台。"   # 返回字符串 = 文字回复；返回 (工具名, 参数字典) = 一次工具调用

session = await Session.open(root, principal, None,            # model=None 时用 provider/counter
                             provider=ScriptedProvider(chat=chat), counter=FixtureWordCounter(),
                             require_acceptance=False)         # 只用于测试，见 §3 部署验收门
```

`SessionError` 从 `agent_orchestrator.host` 导入，看 `.code`。没有“等任务结束”的接口，轮询 `tasks()`：

| 读接口 | 条目字段 |
|---|---|
| `tasks()` / `task(id)` | `delegation_id / mission_id / turn_id / cancel_requested / goal_ref / child_key / status / snapshot`；终态 `COMPLETED / FAILED / CANCELLED / REJECTED` |
| `inbox()` | `event_id / mission_id / delegation_id / status / goal_ref / state_version / source（task_result / child_result / action_result）/ instruction（恒 False）/ acked / applied_turn_id / artifacts[{id, content_hash, logical_path}] / artifacts_read_with（恒 "task_artifact_read"）`；子结果另带 `child_key / child_session_id`，动作结果另带 `operation_key / result`。`artifacts` 是任务快照里的全部产物，含内部核对输出（`logical_path` 以 `assurance-check-output:` 开头），按 `logical_path` 区分 |
| `queued_inputs()` | `input_id / idempotency_key / kind / state（queued / running / done / failed / cancelled）/ turn_id` |
| `continuations()` | `event_id / state（pending / queued / hold / deny / waiting / applied / cancelled / excluded）/ reason / controls / authorization / decisions / requeue`；`waiting` 是额度用尽或自动回合失败后不再自动重试、结果保留：用户下一句会把它附进回合用掉，宿主也可 `exclude_result` 排除，或 `reevaluate_continuation` 重评；`controls` 是冻结的控制动作（只读为空），`authorization` 是冻结的授权请求，`decisions` 是重评历史 |
| `goal(goal_id)` / `acceptance_records(goal_id)` | Goal 行（`completion_criteria[{criterion_id, text, required}] / state / waiting_reasons / acceptance_blockers / accepted_records`）；验收记录（`record_id / criterion_id / verdict / validator_id / validator_version / method / evidence / goal_version / source_principal_id / recorded_at / current / superseded_by`） |

## 授权回调、取消范围、Goal、恢复报告

`OrchestrationHost.open(..., authorization_port=port)` 接收实现
`async decide(AuthorizationRequest) -> AuthorizationDecision` 的宿主端口。SDK 注入可信身份、
根/当前会话、冻结的 `goal_ref`、委派、操作目标与参数摘要，模型不能覆盖身份字段。
`AuthorizationDecision.allow(constraints={}, revision="", expires_at=None)`、
`needs_approval(request_ref)`、`deny(reason)` 分别允许、要求人工审批、拒绝。
异常、无效返回或最多 5 秒超时均返回可重试的 `authorization_required`。
`HostSettings.authorization_timeout_seconds` 可缩短此等待，不能超过 5 秒。

输入受理、创建子会话、委派受理及建 Mission 前均检查授权；排队输入执行前重新检查冻结授权。
带有效期的 allow 可缓存；`session.revoke_authorization(grant_ref)` 持久撤销，父子会话立即共享。
撤销后未执行的工作返回 `authorization_revoked`。默认 `AutoModeAuthorization` 沿用 `auto_mode`：
自动模式允许；人工模式下 `accept_input / create_child / delegate` 同样允许，只有
`connector_effect` 发 `needs_response` 卡片，由可信宿主调用
`session.respond(request_id, "approve", version)`；同一参数、目标与版本的批准重复返回原回执。
批准之后以原命令身份重试，不能用旧批准替换参数。所有控制命令和授权统一异步等待，
端口可使用宿主事件循环上的 Future 或异步客户端；等待授权期间不阻塞模型、泵或其他会话。
只读汇总只有 `ContinuationPolicy` 一个决定点；策略要带控制动作时才另问 AuthorizationPort（动作
`continue_within_goal`），两道门各管一事，见"异步受理与自动汇总"一节。

```python
goal = session.put_goal(
    {"goal_id": "report", "objective": "交付报告",
     "completion_criteria": ["审阅员核验报告来源"], "stop_conditions": ["宿主要求停止"],
     "budget": {"max_model_calls": 20}, "grant_ref": "grant-report", "policy_revision": "1"},
    command_id="goal-create", expected_version=0,
)
# 规格更新使用当前 expected_version，生成下一版本；旧任务与结果继续归属旧版本。
session.cancel("goal", "report", command_id="stop-report", expected_version=1, reason="用户停止")
```

Goal 只对可信宿主公开，模型没有登记/完成 Goal 的命令。每根会话只有一个未收口 Goal；
`put_goal` 校验正整数预算并保存规格历史，终态不可修改。预算与停止条件是宿主登记的目标边界，
授权/续办端口可以据此决策；SDK 不为任意预算字段创建第二套计数，模型上限仍由
`SessionPolicy`、`HostSettings` 与既有保守用量账本执行。
`completion_criteria` 的每一项是字串（SDK 按位次派 `c1…cN`）或 `{"criterion_id", "text", "required"=True}`，
规范化后都存成后者；条件身份绑定 `goal_id + goal_version`，改条件就是新版本，旧版本的验收记录对新版本无效。

`session.record_acceptance(goal_id, record, command_id=..., expected_version=...)` 由可信根宿主登记一条验收结论
（模型没有这个命令，正文里的"已验证"不会变成记录）：`criterion_id`、`verdict ∈ pass / fail / unknown`、
`validator_id`、`validator_version`、`method`、`evidence[]`（`pass` 必须非空；每项 `ref` + `content_hash`（64 位十六进制）
或 `receipt_ref`）、可选 `note / checked_at`。SDK 填 `record_id / goal_version / source_principal_id / recorded_at`；
`expected_version` 不等于当前版本报 `stale_version`；同一条件后来的记录接替先前的（`superseded_by`），历史保留。
证据引用登记与收口时都核：`artifact:<mission_id>:<artifact_id>` 必须属于本树且 `content_hash` 与任务快照一致，
`effect:<operation_key>` 必须是本树已提交的效果且 `receipt_ref` 一致，`result:<event_id>` 必须在本树收件箱；
其他前缀视为业务回执，只要求带哈希或回执身份。不属本树报 `not_found_or_forbidden`，不一致报 `invalid_argument`；
事件与错误里不带证据正文。`session.acceptance_records(goal_id)` 与 `session.goal(goal_id)` 查询，不调模型。

`finish_goal(goal_id, outcome, command_id=..., expected_version=..., basis=...)` 先核结构事实：
委派全终态、结果已应用或被明确排除、无待答请求、无未知效果（不满足报 `active_work`，未知效果使 Goal 保持
`waiting` 并暴露原因）；`succeeded` 还要求每个 `required` 条件在**当前版本**有 current 记录、`verdict=pass`、
证据复核仍一致，否则报 `acceptance_incomplete`，Goal 行 `acceptance_blockers` 写
`criterion_unmet:<criterion_id>:<missing | fail | unknown | stale_version | evidence_invalid>`（事件
`goal_acceptance_blocked`）。通过时回执与 Goal 行带 `accepted_records{record_ids, digest}`。`failed / cancelled`
不要求记录。`basis` 保留为说明文字，替代不了记录；`exclude_result` 只释放结果的消费责任，不豁免条件。
条件通不通过由宿主的验收器、人或既有审阅员判，SDK 只核登记者权限、版本、证据绑定、覆盖与收口原子性。
`exclude_result(event_id, reason, command_id=...)` 由可信宿主明确排除结果；排除会释放该结果
未执行的续办责任，混合批次仍处理未排除项，已在途回合保留事实。

`cancel(target_kind, target_id, *, command_id, expected_version=None, reason="")` 支持
`goal`、`delegation`、`session_tree`，只允许本树范围；模型可调用同名受限命令。
回执 `cancel_requested` 表示屏障已持久，不表示外部效果已撤回。树取消在事务内冻结屏障前
的委派、输入、在途回合、Goal、审批和效果身份，不跨子库比较序号。旧活不再派发或消费，
旧结果不再排入续办；屏障后的新用户输入和其新委派照常工作，不会永久封住会话。建 Mission 响应丢失时按原幂等键只读对账；
不能确定时保留 `unknown`，不通过再次创建来探测。
屏障前已交接的任务/语音保持 `handed_off / completed / unknown` 的真实事实；
已提交的语音仅标 `cancel_requested`，播放完仍为 `played`。取消后的结果仍可审计，
`result_received.after_cancel=True`，不会重启被取消范围的续办。
有未消费结果或未知效果时 Goal 仍待结构收口，处理/排除后可收敛，或显式 `finish_goal`。
`interrupt()` 只停止当前回答，不取消任何 Mission 或子会话。

`await close()` 只放手：释放资源、取消后台协程，任务、排队输入和未消费结果仍留在账本，
重开后继续恢复。Host 关闭同样是资源停机。`archive(command_id=...)` 才是收口：
有未终态委派、未消费且未排除的结果、未收口 Goal、queued/running 输入或 pending/queued
续办时返回 `active_work`；子会话里的这些活也算。`archive()` 与 `ack(event_id)` 都是同步调用。
能归档的最短路径：等任务终态 → 结果被父会话下一个回合用掉（自动汇总或你再发一句）→ 人 `ack()` → 子会话排队输入全部 `done` → `archive(command_id=...)`。
归档保留数据并禁止重新打开（再开报 `not_found_or_forbidden`）；子会话归档不会使父会话恢复失败。
根句柄关闭后子操作报 `session_closed`，不会悄悄重建根连接。

`session.capabilities()` 与 `host.status()` 暴露持久单调递增的 `owner_generation`。
第二进程打开同一根目录在公开入口报 `SessionError("owner_conflict")`，其公开错误含当前代次。
锁探测结果在进程内缓存 0.5 秒，显式释放和重新获取立即失效；外部失锁最多延迟 0.5 秒发现。
发现失锁后旧 owner 拒绝新工作及后续提交，并发出在线 `owner_lost` 事件，不向失去所有权的账本
追加伪造持久事件。

`session.recovery_report()` 返回 `store_version`、`owner_generation`、`resumed_refs`、
`waiting_approval_refs`、`held_refs`、`unknown_effect_refs`、`rejected_refs` 与 `reasons`。
报告只读取会话账本和任务快照，涵盖队列恢复、续办暂缓、待审批与失去绑定的已提交语音，
不会请求模型或把恢复等同于任务成功。任务状态仍是进行中、但快照 `waiting_on` 里有
`kind="runtime_block"`（规划器声明运行阻塞、还没被唤醒解除）的委派记在 `held_refs`，原因
`runtime_blocked:<阻塞码>`，不记 `resumed_refs`。快照里那一行写明 `decision_id`、`blockers`、
`resumable_if`、`woken`、受影响的 `task_ids` 与合法恢复入口 `recovery`（对这些步骤
`takeover(task_id, "retry_with_note", …)`，见 §4d）。

会话效果预备接口 `session._effects` 使用公开的 `EffectLedger`：执行前持久 claim，执行后 lookup
权威回执，绑定 `operation_key + params_hash` 与目标身份。同 key 异参数拒绝，未知只对账不盲重放；
宿主动作等级上限与授权约束同时生效。动作工具开放给主会话的做法见 §4b“暴露成主会话工具”。
