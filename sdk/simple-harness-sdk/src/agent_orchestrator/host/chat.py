# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0
"""快速聊天：SDK 的轻量运行档（AgentOS 迁移第 4 块，2026-10-21）。

同一个引擎——执行池里的 ReAct 循环、工具网关、预算账本——不进任务编排：没有规划器、没有审阅员，
一句话一个回合。聊天池是一个单独的执行池（``owner_mode="STANDALONE_CHAT"``，自己的执行库与
工作区，放在数据目录 ``chat/`` 下）：任务池只建"由调度意图创建"的 Agent，每次模型调用都要对上
一张调度意图；聊天的 Agent 由宿主当事人直接创建，没有意图可对。

- 一个 ``session_id`` 一个 Agent：历史在 SDK 执行库里，第二句能看到第一句。
- 工具只有应用注册的只读工具（``DomainTool``）；名单在会话第一句定下。有副作用的事不在聊天里做。
- 每回合先在全局月账上预留（模型调用上限 × (窗口 + 输出上限)），回合结束按模型报告的真实用量结清；
  报告缺失的调用按预留上限结清（可以多算不可以少算）。
- ``require_tool``：模型首轮没调工具就提醒一次；仍不调如实返回 ``tool_not_used``。
- 台账 ``chat-turns.jsonl``（回合、用量、模型调用数、耗时）；同一幂等键原样返回，不再调模型。
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from collections.abc import Callable, Mapping
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

from simple_harness.agents import AgentConfig, AgentLimits
from simple_harness.agents.context.budget import ContextPolicy
from simple_harness.agents.contracts import AgentTurnState
from simple_harness.agents.runtime import agent_id_for
from simple_harness.contracts import thaw_json
from simple_harness.contracts.identity import RunId
from simple_harness.execution.sqlite import Database, SqliteExecutionUnitOfWork

from ..contracts import Budget
from ..deployment.native_pools import NATIVE_OUTPUT_TOKENS, calibrated, native_profile_id
from ..governance.budgets import BudgetExhausted, UsageFact
from ..orchestrator.budget_accounts import global_account_id
from ..runtime.assembly import (
    OWNER_SCOPE,
    assemble_orchestrator_runtime,
    resolve_profile_context_policy,
)
from ..runtime.model_router import RuntimeProfile
from ..runtime.provider_budget_guard import valid_usage
from ..runtime.tool_gateway import WorkspaceBinding

logger = logging.getLogger(__name__)

LEDGER_NAME = "chat-turns.jsonl"
CHAT_INSTRUCTIONS = (
    "[role:chat]\n"
    "你是应用里的对话助手，直接回答用户。\n"
    "能用工具查到的事实先查再答；查不到就说查不到，不编造。\n"
    "你只有只读工具。要改、删、发送、购买、移动文件、点击界面这类有副作用的事，你不能做："
    "告诉用户这需要建一个任务，并用一句话写清任务目标。\n"
    "用用户的语言回答，简短、具体。"
)
NUDGE_TEXT = "请先用工具查，再根据查到的结果回答。"
_POLL_SECONDS = 0.05
_POLL_MAX_SECONDS = 0.5
_CANCEL_GRACE_SECONDS = 30.0
_MAX_GENERATIONS = 1000  # 一个会话最多放弃多少个 Agent（中途关宿主、停止在途回答各会多一个）


class ChatRequestError(RuntimeError):
    """一个被拒绝的聊天请求；``code`` 稳定，供上层按码处理。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


def _text(body: Mapping[str, Any], name: str) -> str:
    value = body.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ChatRequestError("invalid_request", f"{name} 必须是非空字符串")
    return value


def _usage_of(record: Any) -> tuple[int, int] | None:
    """一次调用的可用用量；没报告、报 0（有的线路每次都回 0/0）、字段不合规都算"未知"，
    与任务池同一口径（可以多算不可以少算）。"""

    if str(record.state) not in {"succeeded", "failed"}:
        return None
    try:
        return valid_usage(record)
    except Exception:  # noqa: BLE001 - 字段不合规：不当零
        return None


class ChatService:
    """宿主的聊天入口：自己的执行池 + 宿主的工具、预算与当事人。"""

    instructions = CHAT_INSTRUCTIONS
    reservation_prefix = "chat:"

    def __init__(self, host: Any) -> None:
        self._host = host
        self.root: Path = host.root / "chat"
        self.ledger_path: Path = host.root / LEDGER_NAME
        self.profile_id: str | None = None
        self.reason: str | None = "尚未启动"
        self._assembled: Any = None
        self._open_turns: dict[str, tuple[Any, str]] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._runs: dict[str, str] = {}  # 运行号 → 会话号（输出流标作用域用）
        self._replaced: dict[str, str] = {}  # 会话号 → 这一句为什么换了执行者（没换就没有）

    # ---- 生命周期 ----------------------------------------------------------------------------

    @property
    def available(self) -> bool:
        return self._assembled is not None

    def _model_pair(self) -> tuple[Any, Any, int] | None:
        host = self._host
        # 复用任务池的计数器；上界计数器只接受认证过的那个实例。
        if host._pool_counter is None or host.provider is None or host.native is None:
            self.reason = "没有认证计数器或模型提供方"
            return None
        return host.provider, host._pool_counter, 8192

    async def open(self) -> None:
        host = self._host
        pair = self._model_pair()
        if pair is None:
            return
        provider, counter, default_output = pair
        tokens = int(host.settings.context_input_tokens)
        profile_id = native_profile_id(
            tokens, model=getattr(counter, "profile_slug", None), chat=True
        )
        profile_id = self._profile_id(profile_id)
        config = self._configuration(replace(host.config, evidence_root=self.root))
        wanted = ContextPolicy(
            max_input_tokens=tokens,
            output_reserve=NATIVE_OUTPUT_TOKENS,
            max_tool_result_tokens=16384,
            render_slack_tokens=0,
        )
        policy = resolve_profile_context_policy(
            config, profile_id=profile_id, tokenizer=counter, fresh_policy=wanted
        )
        if policy != wanted:
            raise RuntimeError(f"上下文执行库配置不一致：{profile_id}")
        profile = RuntimeProfile(
            profile_id,
            calibrated(provider, counter),
            config.model,
            provider_kind=host._provider_kind or ("env" if host.model is not None else "fixtures"),
            context_policy=policy,
            tokenizer=counter,
            default_max_output_tokens=default_output,
            max_output_tokens_ceiling=NATIVE_OUTPUT_TOKENS,
            native_plane=self._native_plane(profile_id, tokens, counter),
        )
        assembled = assemble_orchestrator_runtime(
            config,
            profiles={profile_id: profile},
            default_profile=profile_id,
            provider_admission=host._provider_admission,
        )
        await assembled.__aenter__()
        self._assembled, self.profile_id, self.reason = assembled, profile_id, None
        # 上次宿主关掉时还在跑的回合：叫醒它跑完（结果进执行库；它的预留已按上限结清）
        try:
            await self._recover_pending_turns()
        except Exception as error:  # noqa: BLE001 - 恢复失败不挡新回合
            logger.error("chat pool recovery failed: %s", self._host.safe_error(error))
        self._reconcile_reservations()

    async def _recover_pending_turns(self) -> None:
        await self._pool().runtime.recover_pending_turns()

    def _profile_id(self, profile_id: str) -> str:
        return profile_id

    def _configuration(self, config: Any) -> Any:
        from ..runtime.control_commands import ControlCommand
        from ..runtime.sandbox_run import sandbox_run_tool
        from ..runtime.tool_catalog import META_SCHEMAS, catalog_for, exposure_policy, invoke_meta

        role = "child" if getattr(getattr(self, "session", None), "parent", None) else "main"
        self._tool_role = role
        tools = {
            name: tool
            for name, tool in self._host._runtime_tools.items()
            if name not in META_SCHEMAS and role in tool.roles and "main" in tool.roles
        }
        if "sandbox_run" in tools:
            tools["sandbox_run"] = replace(
                sandbox_run_tool(self._host.executor, config.workspaces_root),
                roles=tools["sandbox_run"].roles,
            )
        commands = dict(config.control_commands)

        def meta_command(name):
            def invoke(arguments, run_id, call_id):
                binding = self._assembled.gateway.binding_for(run_id)
                if binding is None:
                    raise ChatRequestError("not_found_or_forbidden", "no workspace binding")
                try:
                    return invoke_meta(
                        self._tool_catalog, role, binding.allowed_tools, name, arguments
                    )
                except ValueError as error:
                    raise ChatRequestError(
                        "not_found_or_forbidden", self._host.safe_error(error)
                    ) from error

            return invoke

        for name, schema in META_SCHEMAS.items():
            commands[name] = ControlCommand(schema, meta_command(name))
        self._tool_catalog = catalog_for(
            tools, commands={name: command.schema for name, command in commands.items()}
        )
        policy = exposure_policy(self._tool_catalog)
        # 快速聊天调不了动作工具（只在会话输入里执行）：标了 always_exposed 也不列给模型。
        # 会话聊天在 SessionChatService._configuration 里另建策略，不走这里。
        actions = {e.name for e in self._tool_catalog.entries if e.source == "action"}
        policy = replace(policy, always_exposed=policy.always_exposed - actions)
        return replace(
            config,
            domain_tools=tools,
            control_commands=commands,
            tool_exposure_policy=policy if self._host.settings.tool_search else None,
        )

    def _native_plane(self, profile_id: str, tokens: int, counter: Any) -> Any:
        from ..deployment.native_pools import DeploymentToolAuthorization

        native = self._host.native.assembly(
            profile_id, tokens=tokens, counter=counter, owner_mode="STANDALONE_CHAT"
        )
        return replace(native, authorization=DeploymentToolAuthorization(self._registered_tools()))

    def _registered_tools(self) -> tuple[str, ...]:
        role = getattr(self, "_tool_role", "main")
        return tuple(entry.name for entry in self._tool_catalog.visible(role))

    def _budget_subject(self, agent: Any, input_id: str) -> str:
        return f"{self.reservation_prefix}{self._store_id()}:{agent.agent_id}:{input_id}"

    def _binding_transaction(self):
        return self._ledger()[0].transaction()

    def _store_id(self) -> str:
        return self._pool().execution_db.resolve().relative_to(self._host.root.resolve()).as_posix()

    def _register_turn(
        self, session_id: str, parent: str, subject: str, agent: Any, input_id: str, may_nudge: bool
    ) -> str:
        engine_turn_id = agent.turn_id_for(input_id)
        values = (
            session_id,
            parent,
            self._store_id(),
            self.profile_id,
            agent.agent_id,
            input_id,
            engine_turn_id,
            subject,
            int(may_nudge),
        )
        with self._binding_transaction() as db:
            db.execute(
                "INSERT INTO chat_turn_bindings(session_id,session_turn_id,store_id,profile_id,"
                "agent_id,engine_input_id,engine_turn_id,subject_id,may_nudge,observed_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(store_id,engine_turn_id) DO NOTHING",
                (*values, time.time()),
            )
            row = db.execute(
                "SELECT session_id,session_turn_id,store_id,profile_id,agent_id,engine_input_id,"
                "engine_turn_id,subject_id,may_nudge FROM chat_turn_bindings "
                "WHERE store_id=? AND engine_turn_id=?",
                (values[2], engine_turn_id),
            ).fetchone()
            if tuple(row) != values:
                raise ChatRequestError("idempotency_conflict", "引擎回合已绑定其他输入或预留")
        return engine_turn_id

    async def close(self) -> None:
        assembled, self._assembled = self._assembled, None
        self._open_turns.clear()
        self.reason = "已关闭"
        if assembled is not None:
            try:
                await assembled.__aexit__(None, None, None)
            except Exception as error:  # noqa: BLE001
                logger.error("chat pool close failed: %s", self._host.safe_error(error))

    def scope_of(self, run_id: str) -> dict[str, Any] | None:
        """输出流问：这个运行是不是某个聊天会话。"""

        session_id = self._runs.get(run_id)
        if session_id is None:
            return None
        current = self._open_turns.get(session_id)
        return {
            "scope": "chat",
            "session_id": session_id,
            "turn_id": None if current is None else current[1],
        }

    def status(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "profile_id": self.profile_id,
            "reason": self.reason,
            "root": str(self.root),
            "open_turns": len(self._open_turns),
        }

    # ---- 一回合 --------------------------------------------------------------------------

    def _reconcile_reservations(self) -> None:
        try:
            store, _ = self._ledger()
        except ChatRequestError:
            return
        with store.read_view():
            subjects = store.connection.execute(
                "SELECT subject_id FROM budget_reservations "
                "WHERE subject_id LIKE ? AND state='RESERVED'",
                (self.reservation_prefix + "%",),
            ).fetchall()
        for (subject,) in subjects:
            self._reconcile_subject(subject)

    @contextmanager
    def _usage_store(self, store_id: str):
        if store_id == self._store_id():
            yield self._pool().runtime.uow
            return
        # 旧 profile 的预留仍属原库；以只读连接取其结算事实。
        root = self._host.root.resolve()
        path = (root / store_id).resolve()
        if not path.is_relative_to(root):
            raise ChatRequestError("incompatible_store_version", "执行库不属于当前数据根")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            yield SqliteExecutionUnitOfWork(Database(path, conn, content_root=root / "content"))

    def _reconcile_subject(self, subject: str) -> None:
        with self._binding_transaction() as db:
            rows = db.execute(
                "SELECT store_id,engine_turn_id,session_id,session_turn_id,may_nudge "
                "FROM chat_turn_bindings WHERE subject_id=? ORDER BY seq",
                (subject,),
            ).fetchall()
        if not rows:
            # 受理或预留后、提交前中断。保留给原输入重试。
            return
        store_id, _, session_id, parent, may_nudge = rows[0]
        if len(rows) == 1 and may_nudge and self._find_turn(session_id, parent) is None:
            # 首回合落账后仍可能提交工具提醒，这笔联合预留要等原输入重放再结。
            return
        if any(row[0] != store_id for row in rows):
            raise ChatRequestError("idempotency_conflict", "同一预留引用了多个执行库")
        turns = [row[1] for row in rows]
        with self._usage_store(store_id) as uow:
            states = [uow.read_agent_turn(turn) for turn in turns]
            if any(state is None for state in states):
                # 已预登记，而 submit 尚未受理。原请求仍可继续使用预留。
                return
            terminal = all(
                state is not None and state.phase in ("committed", "failed") for state in states
            )
            facts, _, unknown = self._usage(uow, store_id, turns)
        self._settle(subject, facts, unknown or not terminal, 0)

    def _pool(self) -> Any:
        if self._assembled is None or self.profile_id is None:
            raise ChatRequestError("chat_unavailable", self.reason or "聊天不可用")
        return self._assembled.pool(self.profile_id)

    async def turn(
        self,
        body: Mapping[str, Any],
        *,
        on_delta: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        session_id = _text(body, "session_id")
        text = _text(body, "text")
        input_id = _text(body, "idempotency_key")
        replay = self._find_turn(session_id, input_id)
        if replay is not None:
            return replay
        lock = self._session_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            replay = self._find_turn(session_id, input_id)
            if replay is not None:
                return replay
            return await self._turn(session_id, text, input_id, body, on_delta)

    async def _turn(
        self,
        session_id: str,
        text: str,
        input_id: str,
        body: Mapping[str, Any],
        on_delta: Callable[[Mapping[str, Any]], None] | None,
    ) -> dict[str, Any]:
        pool = self._pool()
        require_tool = bool(body.get("require_tool", False))
        agent, allowed, history_reset = await self._agent(session_id, body.get("tools"))
        self._bind(pool, agent, session_id, allowed)
        subject = self._budget_subject(agent, input_id)
        gateway = self._assembled.gateway
        calls_before = len(gateway.calls)
        # 预留也可能被拒绝；提前留下 subject，可从原输入读到拒绝边界。
        # 保留既有提醒编号。用户键占到提醒后缀或转义前缀时，编码到互斥的输入域。
        engine_input = input_id
        if input_id.endswith(":nudge") or input_id.startswith(":user:"):
            engine_input = f":user:{input_id}:"
        engine_turns = [
            self._register_turn(session_id, input_id, subject, agent, engine_input, require_tool)
        ]
        # 提醒是第二个回合，再有一整份调用额度：预留按两回合算
        self._reserve(
            subject, int(self._host.settings.chat_max_model_calls) * (2 if require_tool else 1)
        )
        started = time.perf_counter()
        nudged = tool_not_used = False
        first_output: list[float] = []
        result: Any = None
        unsubscribe = self._subscribe(agent, session_id, on_delta, started, first_output)
        try:
            result = await self._complete(session_id, agent, text, engine_input)
            if (
                require_tool
                and result.state is AgentTurnState.COMMITTED
                and not self._tool_calls(gateway, agent.run_id, calls_before)
            ):
                nudged = True
                nudge_id = f"{input_id}:nudge"
                engine_turns.append(
                    self._register_turn(session_id, input_id, subject, agent, nudge_id, False)
                )
                result = None
                result = await self._complete(session_id, agent, NUDGE_TEXT, nudge_id)
                tool_not_used = not self._tool_calls(gateway, agent.run_id, calls_before)
        finally:
            unsubscribe()
            tool_calls = self._tool_calls(gateway, agent.run_id, calls_before)
            facts, model_calls, unknown = self._close_books(
                subject, pool, engine_turns, result, len(tool_calls)
            )
        output = result.public_output
        row = {
            "at": time.time(),
            "session_id": session_id,
            "input_id": input_id,
            "turn_id": result.turn_id,
            "agent_id": agent.agent_id,
            "state": str(result.state),
            # 这一句换了新 Agent：之前的对话它看不到了；原因给宿主诊断用
            "history_reset": history_reset,
            "executor_replaced_reason": self._replaced.get(session_id) if history_reset else None,
            "text": output.content
            if output is not None and isinstance(output.content, str)
            else "",
            "error": None if result.error is None else dict(result.error),
            "tool_calls": tool_calls,
            "model_calls": model_calls,
            "usage": {
                "input_tokens": sum(f.input_tokens for f in facts),
                "output_tokens": sum(f.output_tokens for f in facts),
                "unknown": unknown,
            },
            "model": pool.profile.model,
            "nudged": nudged,
            "tool_not_used": tool_not_used,
            "first_output_ms": None if not first_output else int(first_output[0] * 1000),
            "total_ms": int((time.perf_counter() - started) * 1000),
        }
        self._append(row)
        return row

    def _subscribe(
        self,
        agent: Any,
        session_id: str,
        on_delta: Callable[[Mapping[str, Any]], None] | None,
        started: float,
        first_output: list[float],
    ) -> Callable[[], None]:
        """把这一回合挂到输出流上：每段正文转给 ``on_delta``，第一段的时间记下来。"""

        stream = getattr(self._host, "output_stream", None)
        if on_delta is None or stream is None:
            return lambda: None

        def forward(event: Mapping[str, Any]) -> None:
            if event.get("kind") != "piece":
                return
            if not first_output:
                first_output.append(time.perf_counter() - started)
            current = self._open_turns.get(session_id)
            on_delta(
                {
                    "session_id": session_id,
                    "turn_id": None if current is None else current[1],
                    "generation": event.get("generation"),
                    "seq": event.get("seq"),
                    "text": event.get("text"),
                }
            )

        return stream.subscribe(forward, run_id=agent.run_id)

    async def _agent(self, session_id: str, tools: Any) -> tuple[Any, tuple[str, ...], bool]:
        """会话的 Agent：第一句建、以后打开。工具名单在第一句定下。
        返回 ``(agent, 工具名单, 是否换了新 Agent)``。"""

        host = self._host
        registered = self._registered_tools()
        if tools is None:
            wanted: tuple[str, ...] | None = None
        else:
            if not isinstance(tools, list) or any(not isinstance(t, str) for t in tools):
                raise ChatRequestError("invalid_request", "tools 必须是工具名列表")
            unknown = [t for t in tools if t not in registered]
            if unknown:
                raise ChatRequestError("invalid_request", f"未注册的工具：{unknown}")
            wanted = tuple(dict.fromkeys(tools))
        runtime = self._pool().runtime
        generation, binding = self._session_generation(runtime, session_id)
        reset = False
        self._replaced.pop(session_id, None)
        reason = None if binding is None else await self._given_up(runtime, binding)
        if reason is not None:
            # 这个执行者不能再接着用（关了、卡在结果不明的调用上、或账上留着一笔不明费用）。
            # 和任务池一样放弃它，会话换一个新 Agent 接着聊；旧 Agent 和它的账原样留在执行库里，
            # 不清零、不重放。之前的对话历史随旧 Agent 留下，新 Agent 看不到（回执 history_reset）。
            generation += 1
            binding = None
            reset = True
            self._replaced[session_id] = reason
            logger.warning(
                "chat session %s: agent given up (%s), generation %d",
                session_id,
                reason,
                generation,
            )
        creation_key = self._creation_key(session_id, generation)
        agent_id = agent_id_for(OWNER_SCOPE, creation_key)
        if binding is not None:
            frozen = AgentConfig.from_json(thaw_json(binding.config_json))
            if wanted is not None and tuple(frozen.tool_names) != wanted:
                raise ChatRequestError(
                    "chat_tools_frozen", "这个会话的工具名单在第一句时已定下，不能换；换个会话号"
                )
            self._runs[agent_id] = session_id
            return await runtime.open(agent_id), tuple(frozen.tool_names), False
        allowed = registered if wanted is None else wanted
        if reset:  # 新一代沿用上一代的工具名单（名单在会话第一句定下，换代也不能换）
            previous = runtime.binding(
                agent_id_for(OWNER_SCOPE, self._creation_key(session_id, generation - 1))
            )
            if previous is not None:
                inherited = tuple(AgentConfig.from_json(thaw_json(previous.config_json)).tool_names)
                if wanted is not None and wanted != inherited:
                    raise ChatRequestError(
                        "chat_tools_frozen",
                        "这个会话的工具名单在第一句时已定下，不能换；换个会话号",
                    )
                allowed = inherited
        settings = host.settings
        config = AgentConfig(
            name=f"chat {session_id}"[:128],
            instructions=self.instructions,
            model_profile_ref=str(self.profile_id),
            tool_names=allowed,
            limits=AgentLimits(
                max_model_calls_per_turn=int(settings.chat_max_model_calls),
                max_tool_calls_per_turn=int(settings.chat_max_tool_calls),
                turn_deadline_seconds=float(settings.chat_turn_seconds),
            ),
        )
        caller = host.native.control_caller({"command_id": f"chat-create:{creation_key}"})
        agent = await runtime.create(config, creation_key=creation_key, caller=caller)
        self._runs[agent.run_id] = session_id
        return agent, allowed, reset

    @staticmethod
    def _creation_key(session_id: str, generation: int) -> str:
        return f"chat:{session_id}" if generation == 1 else f"chat:{session_id}:g{generation}"

    def _session_generation(self, runtime: Any, session_id: str) -> tuple[int, Any]:
        """这个会话现在用到第几代 Agent（放弃过几次）与它的绑定；没建过就是 (1, None)。"""

        generation, binding = 1, None
        for candidate in range(1, _MAX_GENERATIONS + 1):
            found = runtime.binding(
                agent_id_for(OWNER_SCOPE, self._creation_key(session_id, candidate))
            )
            if found is None:
                break
            generation, binding = candidate, found
        return generation, binding

    @staticmethod
    async def _given_up(runtime: Any, binding: Any) -> str | None:
        """这个 Agent 为什么不能再接着用；还能用就返回 None。

        三种情况：已关闭；开着的回合卡在结果不明的模型调用上；账上有一笔不明费用。
        第三种来自用户在请求已交给线路时点"停止回答"：那次调用按"可以多算不可以少算"记成不明，
        而执行层只要预算里有不明费用，下一次输入在调模型前就按超预算终止。继续复用它，
        这个会话就永远不能再聊（2026-10-30 真机缺陷）。所以换代，旧账留在旧执行者上。"""

        if binding.lifecycle != "open":
            return "executor_closed"
        turn = runtime.uow.read_open_agent_turn(binding.run_id)
        if turn is not None:
            agent = await runtime.open(binding.agent_id)
            snapshot = agent.turn_snapshot(turn.turn_id)
            if bool(snapshot.blocked) and (snapshot.blocker or {}).get("kind") == "provider":
                return "provider_result_unknown"
        if runtime.uow.read_provider_budget(RunId(binding.run_id)).has_unknown_charge:
            # 开着的回合也一样：宿主中途关掉后那次在途调用被结成"不明"，回合停在原地再也走不动，
            # 执行层也不会再让它调模型。
            return (
                "unknown_charge_in_open_turn" if turn is not None else "unknown_charge_after_cancel"
            )
        return None

    def _bind(self, pool: Any, agent: Any, session_id: str, allowed: tuple[str, ...]) -> None:
        workspace_id = f"chat-{session_id}"
        self._assembled.workspaces.create(workspace_id, seed={})
        self._assembled.gateway.bind(
            agent.run_id,
            WorkspaceBinding(
                attempt_id=workspace_id,
                view="chat",
                writable=True,
                allowed_tools=allowed,
                context_policy=pool.profile.context_policy,
                tokenizer=pool.profile.tokenizer,
                mission_id=None,
            ),
        )

    async def _complete(self, session_id: str, agent: Any, text: str, input_id: str) -> Any:
        receipt = await agent.submit(text, input_id=input_id)
        if receipt.turn_id != agent.turn_id_for(input_id):
            raise ChatRequestError("idempotency_conflict", "提交回执与预登记的引擎回合不符")
        self._open_turns[session_id] = (agent, receipt.turn_id)
        try:
            deadline = time.monotonic() + float(self._host.settings.chat_turn_seconds) + 30.0
            result = await self._wait(agent, receipt.turn_id, deadline)
            if result is None:
                await agent.cancel_turn(
                    receipt.turn_id, command_id=f"chat-timeout:{receipt.turn_id}"
                )
                result = await self._wait(
                    agent, receipt.turn_id, time.monotonic() + _CANCEL_GRACE_SECONDS
                )
            if result is None:
                raise ChatRequestError("chat_timeout", "这一回合超时，且没能取消；稍后再试")
            return result
        finally:
            self._open_turns.pop(session_id, None)

    @staticmethod
    async def _wait(agent: Any, turn_id: str, deadline: float) -> Any:
        pause = _POLL_SECONDS
        while True:
            result = agent.get_result(turn_id)
            if result is not None:
                return result
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(pause)
            pause = min(_POLL_MAX_SECONDS, pause * 1.5)

    @staticmethod
    def _tool_calls(gateway: Any, run_id: str, since: int) -> list[dict[str, Any]]:
        return [
            {
                "tool": str(record.get("tool")),
                "call_id": str(record.get("call_id")),
                "outcome": str(record.get("outcome") or "unknown"),
            }
            for record in gateway.calls[since:]
            if record.get("run_id") == run_id
        ]

    # ---- 用量与预算 ----------------------------------------------------------------------

    def _usage(
        self, uow: Any, store_id: str, engine_turn_ids: list[str]
    ) -> tuple[list[UsageFact], int, bool]:
        # 逻辑调用的 effective 记录包含事后对账；物理尝试是审计明细，不再叠加。
        facts: list[UsageFact] = []
        unknown = False
        for record in uow.effective_invocations_for_turns(engine_turn_ids):
            usage_ref = f"chat-provider:{store_id}:{record.invocation_id}"
            usage = _usage_of(record)
            unknown |= usage is None
            input_tokens, output_tokens = usage or (0, 0)
            facts.append(
                UsageFact(
                    usage_ref,
                    input_tokens,
                    output_tokens,
                    unknown=usage is None,
                    store_id=store_id,
                    invocation_id=record.invocation_id,
                )
            )
        return facts, len(facts), unknown

    def _close_books(
        self,
        subject: str,
        pool: Any,
        engine_turn_ids: list[str],
        result: Any,
        tool_calls: int,
    ) -> tuple[list[UsageFact], int, bool]:
        """回合结束结清预留。回合没到终态（超时、宿主在关）或读不到用量、账本打不开：
        都按上限结清；这里不抛，原来的异常照样往外走。"""

        facts: list[UsageFact] = []
        model_calls, unknown = 0, True
        settled = False
        try:
            if result is None and (
                not engine_turn_ids or pool.runtime.uow.read_agent_turn(engine_turn_ids[-1]) is None
            ):
                return facts, model_calls, unknown
            facts, model_calls, unknown = self._usage(
                pool.runtime.uow, self._store_id(), engine_turn_ids
            )
            terminal = result is not None and result.state in (
                AgentTurnState.COMMITTED,
                AgentTurnState.FAILED,
            )
            self._settle(subject, facts, unknown or not terminal, tool_calls)
            settled = True
        except Exception as error:  # noqa: BLE001
            logger.error(
                "chat turn settlement failed; settling at the upper bound: %s",
                self._host.safe_error(error),
            )
        if not settled:
            try:
                store, ledger = self._ledger()
                with store.transaction():
                    ledger.settle_at_upper_bound(subject_id=subject)
            except Exception as error:  # noqa: BLE001 - 账本也打不开：下次启动 _reconcile_reservations 补
                logger.error(
                    "chat upper-bound settlement failed; reconciled at next open: %s",
                    self._host.safe_error(error),
                )
        return facts, model_calls, unknown

    def _ledger(self) -> tuple[Any, Any]:
        orchestrator = self._host.orchestrator
        if orchestrator is None:
            raise ChatRequestError("chat_unavailable", "编排服务不可用，预算账本打不开")
        return orchestrator.store, orchestrator.commit.ledger

    def _reserve(self, subject: str, model_calls: int) -> None:
        host = self._host
        store, ledger = self._ledger()
        tokens = model_calls * (int(host.settings.context_input_tokens) + NATIVE_OUTPUT_TOKENS)
        with store.transaction():
            account = global_account_id(store.now)
            ledger.open_account(
                account_id=account,
                scope="global",
                parent_id=None,
                mission_id="global",
                limits=Budget(max_tokens=host.settings.global_monthly_max_tokens),
            )
            try:
                ledger.reserve(
                    account_id=account,
                    subject_id=subject,
                    tokens=tokens,
                    counts_attempt=False,
                    mission_id="chat",
                )
            except BudgetExhausted as error:
                raise ChatRequestError(
                    "budget_exhausted",
                    f"本月 token 配额不够这一回合（需要预留 {error.requested}，"
                    f"剩 {error.remaining}）",
                ) from error

    def _settle(self, subject: str, facts: list[UsageFact], unknown: bool, tool_calls: int) -> None:
        store, ledger = self._ledger()
        with store.transaction():
            ledger.import_usage(subject_id=subject, mission_id="chat", facts=facts)
            if unknown:
                ledger.settle_at_upper_bound(subject_id=subject)
            else:
                ledger.settle(subject_id=subject, tool_calls=tool_calls)

    # ---- 取消与台账 ----------------------------------------------------------------------

    async def cancel(self, body: Mapping[str, Any]) -> dict[str, Any]:
        session_id = _text(body, "session_id")
        entry = self._open_turns.get(session_id)
        if entry is None:
            return {"session_id": session_id, "cancelled": False, "reason": "no_open_turn"}
        agent, turn_id = entry
        receipt = await agent.cancel_turn(turn_id, command_id=f"chat-cancel:{session_id}:{turn_id}")
        state = str(receipt.state)
        return {
            "session_id": session_id,
            "turn_id": turn_id,
            "cancelled": state in {"cancelled", "pending"},
            "state": state,
        }

    def _append(self, row: Mapping[str, Any]) -> None:
        try:
            self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
            with self.ledger_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            logger.warning("chat ledger write failed", exc_info=True)

    def _rows(self) -> list[dict[str, Any]]:
        try:
            lines = self.ledger_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out: list[dict[str, Any]] = []
        for line in lines:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    def _find_turn(self, session_id: str, input_id: str) -> dict[str, Any] | None:
        for row in reversed(self._rows()):
            if row.get("session_id") == session_id and row.get("input_id") == input_id:
                return row
        return None

    def history(self, session_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        rows = [row for row in self._rows() if row.get("session_id") == session_id]
        return rows[-max(1, int(limit)) :]


__all__ = ("CHAT_INSTRUCTIONS", "LEDGER_NAME", "NUDGE_TEXT", "ChatRequestError", "ChatService")
