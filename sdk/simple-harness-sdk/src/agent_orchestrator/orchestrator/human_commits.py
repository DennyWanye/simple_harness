# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0

"""The Commit Service's human half (plan D7-8' / D7-9'): a result suspended for a
person's review, a person's ruling when the independent judge and the step reviews
disagree on the Mission criteria, a takeover and a comment.  Like the action half it is a
mixin of ``CommitService``, so every row and event is written by the single writer inside
a Store transaction (ORCH §2).

Scope never widens (original §22, S7-07): a person's review answers one result, an
arbitration rules on one judgment, a takeover stops or re-runs one Task within its own
attempt limit — none of them can approve an action, add a tool or budget, or skip a
required verification layer."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from simple_harness.providers.redaction import SecretRedactor

from ..assurance.codec import fingerprint
from ..contracts import AttemptStatus, MissionStatus, MissionStopReason, TaskStatus
from ..governance.permissions import Principal, decision_receipt_hash
from ..observability.secrets import find_secrets
from ..runtime.planning_operations import (
    SourceUnavailable,
    StoreOperationReader,
    build_operation_snapshot,
)
from ..scheduling.allocator import OPEN_ATTEMPT_STATES
from ..storage import htn_store
from ..verification.human_review import arbitration_request_id, review_request_id
from .action_commits import ActionCommitError
from .completion_inputs import frozen_requirements_revision
from .planning_retry import retry_decision_required
from .state_machine import next_task
from .step_actions import pending_step_action

if TYPE_CHECKING:
    from ..contracts import Attempt, Event, Mission, Task
    from ..storage.store import Store, StoredResult

#: stop：停这一步与整个任务；retry_with_note：关掉开着的尝试、带话重试；skip：跳过没做完的步骤
#: （不算成功，规划器重新评估剩下的目标）；run_now：把就绪的步骤排到最前。
TAKEOVER_ACTIONS = ("stop", "retry_with_note", "skip", "run_now")
_ENDED_TASK = frozenset({TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED})


def _public_control(payload: dict[str, Any]) -> dict[str, Any]:
    # override 与 decision 保留业务原文，普通事件记录相同身份及脱敏后的人工输入。
    clean, rules = SecretRedactor().value_with_rules(payload, audit_text=True)
    if rules:
        clean["redaction_rules"] = rules
    return clean


class HumanCommitsMixin:
    if TYPE_CHECKING:
        _store: Store

        def _emit(
            self,
            event_type: str,
            mission_id: str,
            *,
            key: str,
            task_id: str | None = None,
            attempt_id: str | None = None,
            payload: Mapping[str, Any] | None = None,
            actor_type: str = ...,
            actor_id: str = ...,
        ) -> Event: ...

        def _require_result(self, result_id: str) -> StoredResult: ...

        def _require_attempt(self, attempt_id: str) -> Attempt: ...

        def _require_task(self, task_id: str) -> Task: ...

        def _require_mission(self, mission_id: str) -> Mission: ...

        def _require_lease(self, attempt: Attempt, owner: str | None) -> None: ...

        def _close_attempt(
            self, attempt: Attempt, target: AttemptStatus, *, reason: str
        ) -> Attempt: ...

        def stop_task(
            self, task_id: str, *, stop_reason: MissionStopReason, detail: Mapping[str, Any]
        ) -> Task: ...

    # ------------------------------------------------------------ helpers
    @staticmethod
    def _refuse_secrets(text: str) -> None:
        """A person's text becomes context for a Worker; one that looks like a secret is
        refused at the door rather than stopping the Task later (review P2-8)."""

        if find_secrets(text):
            raise ActionCommitError("the text looks like it contains a secret and is refused")

    def _require_active(self, mission_id: str) -> Mission:
        mission = self._require_mission(mission_id)
        if mission.status is not MissionStatus.ACTIVE:
            raise ActionCommitError(f"mission {mission_id} is {mission.status}; nothing to decide")
        return mission

    def _decision(
        self, request: Mapping[str, Any], principal: Principal, decision: str, nonce: str
    ) -> tuple[str, bool]:
        """The receipt of one human decision and whether it is new (a replay is not)."""

        if not isinstance(principal, Principal):
            raise ActionCommitError("a decision needs an authenticated Principal from the caller")
        if not nonce.strip():
            raise ActionCommitError("a decision needs a nonce")
        receipt = decision_receipt_hash(
            request_id=str(request["request_id"]),
            binding=request["binding"],
            principal_id=principal.principal_id,
            decision=decision,
            nonce=nonce,
        )
        known = {d["receipt_hash"] for d in self._store.list_decisions(str(request["request_id"]))}
        return receipt, receipt not in known

    def _book_decision(
        self,
        request: Mapping[str, Any],
        principal: Principal,
        decision: str,
        nonce: str,
        receipt: str,
        text: str,
    ) -> None:
        inserted = self._store.insert_decision(
            {
                "receipt_hash": receipt,
                "request_id": request["request_id"],
                "principal_id": principal.principal_id,
                "decision": decision,
                "nonce": nonce,
                "reason": text,
                "principal": principal.to_json(),
                "at": self._store.now,
            }
        )
        if not inserted:
            raise ActionCommitError(f"nonce {nonce!r} was already used on {request['request_id']}")

    def _cancel_review_request(self, result_id: str, *, reason: str) -> None:
        """Review P1-6 ③: a suspended result that is replaced or closed takes its open
        review request with it."""

        request = self._store.get_approval(review_request_id(result_id))
        if request is None or request["state"] != "PENDING":
            return
        request.update(
            state="CANCELLED",
            closed_at=self._store.now,
            version=int(request["version"]) + 1,
            reason_closed=reason,
        )
        self._store.put_approval(request)
        self._emit(
            "ApprovalCancelled",
            str(request["mission_id"]),
            key=str(request["request_id"]),
            task_id=request.get("task_id"),
            payload={"request_id": request["request_id"], "reason": reason},
        )

    # ------------------------------------------------------------ human review (D7-8')
    def suspend_verification(
        self,
        result_id: str,
        *,
        owner: str | None,
        reason: str,
        layers: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        """The sixth layer reached without a person's verdict: the result waits outside the
        verification pick-up (SUSPENDED), a review request is on the books, and neither the
        Attempt nor the Task moves — nothing is accepted or failed."""

        with self._store.transaction():
            stored = self._require_result(result_id)
            request_id = review_request_id(result_id)
            existing = self._store.get_approval(request_id)
            if stored.verification_state == "SUSPENDED" and existing is not None:
                return existing
            if stored.verification_state != "RUNNING":
                raise ActionCommitError(
                    f"result {result_id} is {stored.verification_state}; cannot suspend it"
                )
            attempt = self._require_attempt(stored.envelope.attempt_id)
            self._require_lease(attempt, owner)
            task = self._require_task(stored.envelope.task_id)
            self._store.set_result_verification(result_id, state="SUSPENDED", verdict=None)
            request: dict[str, Any] = {
                "request_id": request_id,
                "kind": "review",
                "mission_id": stored.envelope.mission_id,
                "task_id": task.id,
                "subject_key": result_id,
                "state": "PENDING",
                "version": 1,
                "binding": {
                    "mission_id": stored.envelope.mission_id,
                    "task_id": task.id,
                    "result_id": result_id,
                    "attempt_id": attempt.id,
                    "artifacts": sorted(stored.artifacts),
                },
                "reason": reason,
                "required_count": 1,
                "grant_count": 0,
                "granted_by": [],
                "expires_at": None,  # a review waits; the Mission's runtime does not count it
                "summary": {
                    "task_goal": task.goal,
                    "result_summary": stored.envelope.summary,
                    "result_summary_source": "model (untrusted)",
                    "layers": [dict(layer) for layer in layers],
                },
                "comments": [],
                "created_at": self._store.now,
            }
            self._store.put_approval(request)
            self._emit(
                "VerificationSuspended",
                stored.envelope.mission_id,
                key=result_id,
                task_id=task.id,
                attempt_id=attempt.id,
                payload={"result_id": result_id, "layer": "human_review", "reason": reason},
            )
            self._emit(
                "ApprovalRequested",
                stored.envelope.mission_id,
                key=request_id,
                task_id=task.id,
                payload={
                    "request_id": request_id,
                    "kind": "review",
                    "result_id": result_id,
                    "reason": reason,
                },
            )
            return request

    def review_result(
        self,
        request_id: str,
        *,
        principal: Principal,
        verdict: str,
        note: str,
        nonce: str,
    ) -> tuple[dict[str, Any], str]:
        """A person's verdict on a suspended result.  The result goes back to the
        verification pick-up; the recorded layers that passed are reused, the sixth layer
        takes this verdict, and a FAIL's note reaches the next Attempt as feedback."""

        if verdict not in {"pass", "fail"}:
            raise ActionCommitError(f"a review verdict is pass or fail, not {verdict!r}")
        self._refuse_secrets(note)
        decision = "grant" if verdict == "pass" else "reject"
        with self._store.transaction():
            request = self._store.get_approval(request_id)
            if request is None or request["kind"] != "review":
                raise ActionCommitError(f"{request_id} is not a review request")
            receipt, fresh = self._decision(request, principal, decision, nonce)
            if not fresh:
                return request, receipt
            if request["state"] != "PENDING":
                raise ActionCommitError(f"review {request_id} is {request['state']}")
            self._require_active(str(request["mission_id"]))
            result_id = str(request["subject_key"])
            if self._require_result(result_id).verification_state != "SUSPENDED":
                raise ActionCommitError(f"result {result_id} is not waiting for a review")
            self._book_decision(request, principal, decision, nonce, receipt, note)
            request.update(
                state="GRANTED" if verdict == "pass" else "REJECTED",
                version=int(request["version"]) + 1,
                decided_by=principal.principal_id,
                note=note,
                closed_at=self._store.now,
                grant_count=1 if verdict == "pass" else 0,
                granted_by=[principal.principal_id] if verdict == "pass" else [],
            )
            self._store.put_approval(request)
            self._store.set_result_verification(result_id, state="RUNNING", verdict=None)
            self._record_review_adjudication(
                request, result_id, verdict=verdict, note=note, principal=principal, receipt=receipt
            )
            self._emit(
                "ApprovalGranted" if verdict == "pass" else "ApprovalRejected",
                str(request["mission_id"]),
                key=f"{request_id}:{receipt[:16]}",
                task_id=request.get("task_id"),
                payload=_public_control(
                    {
                        "request_id": request_id,
                        "kind": "review",
                        "receipt_hash": receipt,
                        "verdict": verdict,
                        "note": note,
                    }
                ),
                actor_type="user",
                actor_id=principal.principal_id,
            )
            return request, receipt

    def _record_review_adjudication(
        self,
        request: Mapping[str, Any],
        result_id: str,
        *,
        verdict: str,
        note: str,
        principal: Principal,
        receipt: str,
    ) -> None:
        """Assurance 1.1 (2026-09-30): the person's ruling on an INCONCLUSIVE official review.

        The use certificate is re-decided from the official record's manifest; an
        INCONCLUSIVE record alone never licenses an acceptance. The ruling is written
        as an authenticated commit receipt the certificate preparation reads into its
        read set, so "reviewers could not decide, the person passed it" is a recorded,
        auditable ground — never an edit of the immutable record.
        """

        mission_id = str(request["mission_id"])
        stored = self._store.get_result(result_id)
        if stored is None:
            return

        rows = self._store.connection.execute(
            "SELECT package_id FROM assurance_review_bindings "
            "WHERE mission_id=? AND subject_hash=? "
            "AND requirements_revision=? "
            "AND json_extract(binding_json,'$.subject.purpose')='TASK_CONTENT'",
            (
                mission_id,
                fingerprint(stored.envelope.to_json()),
                frozen_requirements_revision(self._store, stored),
            ),
        ).fetchall()
        if len(rows) != 1:
            return
        record = htn_store.HtnStore(self._store).official_review_record(rows[0][0])
        if record is None:
            return
        self.adjudicate_review_record(
            mission_id,
            record,
            target_id=result_id,
            decision=verdict,
            note=note,
            principal_id=principal.principal_id,
            decision_receipt_hash=receipt,
            request_id=str(request["request_id"]),
            task_id=request.get("task_id"),
            extra={"result_id": result_id},
        )

    def adjudicate_review_record(
        self,
        mission_id: str,
        record: Any,
        *,
        target_id: str,
        decision: str,
        note: str,
        principal_id: str,
        decision_receipt_hash: str,
        request_id: str,
        task_id: str | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> str:
        """Write the person's ruling on one official review record (idempotent).

        ``target_id`` is what the record reviewed — the Result for a step's content
        review, the root Task for the final review — and is what the use certificate
        matches against its target. The same review can carry only one ruling.
        """

        body = {
            "mission_id": mission_id,
            "target_id": str(target_id),
            "record_id": str(record.record_id),
            "record_verdict": str(record.verdict),
            "request_id": request_id,
            "decision": decision,
            "note": note,
            "principal_id": principal_id,
            "decision_receipt_hash": decision_receipt_hash,
            **dict(extra or {}),
        }
        receipt_id = "assurance-review-adjudicated:" + str(record.record_id)
        old = self._store.get_receipt(receipt_id)
        if old is not None:
            if dict(old) != body:
                raise ActionCommitError("this review already has a different recorded ruling")
            return receipt_id
        self._store.insert_receipt(
            commit_id=receipt_id,
            kind="AssuranceReviewAdjudicated",
            subject_id=str(record.record_id),
            base_version=0,
            proposal_hash=fingerprint(body),
            receipt=body,
        )
        self._emit(
            "AssuranceReviewAdjudicated",
            mission_id,
            key=receipt_id,
            task_id=task_id,
            payload=body,
            actor_type="user",
            actor_id=principal_id,
        )
        return receipt_id

    # ------------------------------------------------------------ arbitration (D7-8')
    def request_arbitration(
        self,
        mission_id: str,
        *,
        subject: str,
        topic: str,
        options: Sequence[str],
        context: Mapping[str, Any],
        task_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """A judgment the independent judge and the step reviews disagree on goes to a
        person instead of ending the Mission.  Idempotent per subject: ``(request, created)``."""

        request_id = arbitration_request_id(subject)
        with self._store.transaction():
            existing = self._store.get_approval(request_id)
            if existing is not None:
                return existing, False
            self._require_active(mission_id)
            request: dict[str, Any] = {
                "request_id": request_id,
                "kind": "arbitration",
                "mission_id": mission_id,
                "task_id": task_id,
                "subject_key": subject,
                "topic": topic,
                "state": "PENDING",
                "version": 1,
                "binding": {"mission_id": mission_id, "subject": subject, "topic": topic},
                "options": list(options),
                "context": dict(context),
                "required_count": 1,
                "grant_count": 0,
                "granted_by": [],
                "expires_at": None,
                "comments": [],
                "created_at": self._store.now,
            }
            self._store.put_approval(request)
            self._emit(
                "ApprovalRequested",
                mission_id,
                key=request_id,
                task_id=task_id,
                payload={
                    "request_id": request_id,
                    "kind": "arbitration",
                    "topic": topic,
                    "options": list(options),
                },
            )
            return request, True

    def arbitrate(
        self,
        request_id: str,
        *,
        principal: Principal,
        ruling: str,
        basis: str,
        nonce: str,
    ) -> dict[str, Any]:
        """A person's ruling on a Verifier conflict: a HumanOverride with its basis.  A
        conflict ruling takes effect here (the chosen side, or unresolved = the Task stops);
        a judgment ruling is read by the next Mission judgment."""

        if not basis.strip():
            raise ActionCommitError("an arbitration needs a basis")
        self._refuse_secrets(basis)
        with self._store.transaction():
            request = self._store.get_approval(request_id)
            if request is None or request["kind"] != "arbitration":
                raise ActionCommitError(f"{request_id} is not an arbitration request")
            receipt, fresh = self._decision(request, principal, f"rule:{ruling}", nonce)
            if not fresh:
                return request
            if request["state"] != "PENDING":
                raise ActionCommitError(f"arbitration {request_id} is {request['state']}")
            if ruling not in request["options"]:
                raise ActionCommitError(f"ruling {ruling!r} is not one of {request['options']}")
            mission = self._require_active(str(request["mission_id"]))
            self._book_decision(request, principal, f"rule:{ruling}", nonce, receipt, basis)
            override_id = f"override:{request_id}"
            actor = {"actor_type": "user", "actor_id": principal.principal_id}
            record = {
                "override_id": override_id,
                "mission_id": mission.id,
                "principal": principal.to_json(),
                "action": "arbitrate",
                "subject": request["subject_key"],
                "topic": request["topic"],
                "ruling": ruling,
                "basis": basis,
                "receipt_hash": receipt,
                "scope": "this conflict only; no approval, tool or budget change",
                "at": self._store.now,
            }
            self._store.insert_override(record)
            self._emit(
                "HumanOverride",
                mission.id,
                key=override_id,
                task_id=request.get("task_id"),
                payload=_public_control(record),
                **actor,
            )
            request.update(
                state="GRANTED",
                version=int(request["version"]) + 1,
                ruling=ruling,
                basis=basis,
                override_id=override_id,
                decided_by=principal.principal_id,
                closed_at=self._store.now,
                grant_count=1,
                granted_by=[principal.principal_id],
            )
            self._store.put_approval(request)
            self._emit(
                "ApprovalGranted",
                mission.id,
                key=f"{request_id}:{receipt[:16]}",
                task_id=request.get("task_id"),
                payload={
                    "request_id": request_id,
                    "kind": "arbitration",
                    "ruling": ruling,
                    "receipt_hash": receipt,
                },
                **actor,
            )
            return request

    # ------------------------------------------------------------ takeover and comment (D7-9')
    def takeover(
        self,
        task_id: str,
        *,
        principal: Principal,
        action: str,
        basis: str,
        note: str = "",
        expected_version: int | None = None,
        command_id: str | None = None,
    ) -> dict[str, Any]:
        """A person takes over a stalled or disputed Task: ``stop`` ends it (and, as every
        Task stop, the Mission); ``retry_with_note`` closes its open Attempt and the next
        one — within the Task's own attempt limit — carries the note as feedback;
        ``skip`` 把没做完的步骤记 CANCELLED（不算成功），规划器下一轮重新评估剩下的目标；
        ``run_now`` 把就绪的步骤排到最前（优先级置顶、解除暂停）。

        ``expected_version``：人看计划时拿到的步骤版本，变了就拒（过期的决定不执行）。
        ``command_id``：重复点击——同一个命令号第二次原样返回第一次的记录，不重复执行。"""

        if not isinstance(principal, Principal):
            raise ActionCommitError("a takeover needs an authenticated Principal from the caller")
        if action not in TAKEOVER_ACTIONS:
            raise ActionCommitError(f"a takeover is one of {TAKEOVER_ACTIONS}, not {action!r}")
        if not basis.strip():
            raise ActionCommitError("a takeover needs a basis")
        if expected_version is not None and (
            isinstance(expected_version, bool) or type(expected_version) is not int
        ):
            raise ActionCommitError("expected_version must be an integer")
        if command_id is not None and (not isinstance(command_id, str) or not command_id.strip()):
            raise ActionCommitError("command_id must be a non-empty string")
        self._refuse_secrets(basis + "\n" + note)
        with self._store.transaction():
            task = self._require_task(task_id)
            if command_id is not None:
                # 首次 stop 已结束任务，重放检查必须先于任务状态检查。
                for existing in self._store.list_overrides(task.mission_id):
                    if existing.get("command_id") != command_id:
                        continue
                    if existing.get("subject") != task_id or existing.get("action") != (
                        f"takeover_{action}"
                    ):
                        raise ActionCommitError("command_id reused for a different takeover")
                    return existing  # 重复点击：原样返回，不再执行
            mission = self._require_active(task.mission_id)
            if expected_version is not None and int(task.version) != expected_version:
                raise ActionCommitError(
                    f"stale_decision: task {task_id} is at version {task.version}, "
                    f"the decision was made at version {expected_version}"
                )
            if task.status in _ENDED_TASK:  # §25 has no edge back: nothing is revived
                raise ActionCommitError(f"task {task_id} is {task.status}; it cannot be taken over")
            if action == "skip":
                if task.status is TaskStatus.BLOCKED:
                    raise ActionCommitError(
                        f"task {task_id} is BLOCKED; "
                        "a blocked step ends with its goal and cannot be skipped"
                    )
                if pending_step_action(self._store, task_id) is not None:
                    raise ActionCommitError(
                        f"task {task_id} has an unsettled external action; it cannot be skipped"
                    )
            if action == "run_now" and task.status is not TaskStatus.READY:
                raise ActionCommitError(
                    f"task {task_id} is {task.status}; "
                    "run_now needs a READY step (see why_not_ready)"
                )
            limit = task.budget.max_attempts
            if action == "retry_with_note" and limit is not None and task.attempt_count >= limit:
                raise ActionCommitError(
                    f"task {task_id} used {task.attempt_count}/{limit} attempts;"
                    " a takeover never adds one"
                )
            ordinal = len(self._store.list_overrides(mission.id)) + 1
            override_id = f"override:takeover:{task_id}:{ordinal}"
            actor = {"actor_type": "user", "actor_id": principal.principal_id}
            record = {
                "override_id": override_id,
                "mission_id": mission.id,
                "principal": principal.to_json(),
                "action": f"takeover_{action}",
                "subject": task_id,
                "basis": basis,
                "note": note,
                "scope": "this Task only; no approval, tool, budget or verification-layer change",
                "at": self._store.now,
                "command_id": command_id,
                "expected_version": expected_version,
                "task_version": task.version,
                # 回执不只说"记下了"：这次接管接下来会发生什么、被什么拦住、下一步做什么
                **self._takeover_disposition(task, action),
            }
            self._store.insert_override(record)
            self._emit(
                "HumanOverride",
                mission.id,
                key=override_id,
                task_id=task_id,
                payload=_public_control(record),
                **actor,
            )
            if action == "stop":
                self.stop_task(
                    task_id,
                    stop_reason=MissionStopReason.HUMAN_OVERRIDE,
                    detail={
                        "override_id": override_id,
                        "principal_id": principal.principal_id,
                        "basis": basis,
                    },
                )
                return record
            if action == "skip":
                return self._skip_task(task, override_id, basis, record)
            if action == "run_now":
                top = max(
                    (float(item.priority) for item in self._store.list_tasks(mission.id)),
                    default=1.0,
                )
                self._store.update_task(
                    next_task(task, priority=top + 1.0, paused=False, pause_reason=None),
                    expected_version=task.version,
                )
                return record
            for attempt in self._store.list_attempts(task_id):
                if attempt.status in OPEN_ATTEMPT_STATES:
                    self._close_attempt(
                        attempt, AttemptStatus.CANCELLED, reason="human_retry_with_note"
                    )
            task = self._require_task(task_id)
            if task.status is TaskStatus.VERIFYING:
                self._store.update_task(
                    next_task(task, TaskStatus.ACTIVE), expected_version=task.version
                )
            if note:
                self._comment(mission.id, task_id, principal, note, via=override_id)
            return record

    def _takeover_disposition(self, task: Task, action: str) -> dict[str, Any]:
        """接管回执的处置三字段：``disposition`` / ``blocker`` / ``next_step``。

        带话重试分三种：开着的尝试会被关掉重来（attempt_cancelled）；上一次已经失败收场的，
        系统按人的决定排队原样重做（retry_queued，不问规划器）；这一步的真实外部操作还没结案
        或任务的操作账对不上时先核对（blocked，下一步 resolve_unknown）。只记事实，不替规划器
        判断该不该换做法。
        """
        plain = {"blocker": None, "next_step": None}
        if action == "stop":
            return {"disposition": "stopped", **plain}
        if action == "skip":
            return {"disposition": "skipped", **plain}
        if action == "run_now":
            return {"disposition": "prioritized", **plain}
        if any(a.status in OPEN_ATTEMPT_STATES for a in self._store.list_attempts(task.id)):
            return {"disposition": "attempt_cancelled", **plain}
        if not retry_decision_required(self._store, task.mission_id, task.id):
            return {"disposition": "recorded", **plain}
        if pending_step_action(self._store, task.id) is not None:
            return {
                "disposition": "blocked",
                "blocker": "step_action_unsettled",
                "next_step": "resolve_unknown",
            }
        try:
            unresolved = build_operation_snapshot(
                task.mission_id, reader=StoreOperationReader(self._store)
            ).unresolved
        except SourceUnavailable as error:
            return {
                "disposition": "blocked",
                "blocker": f"operation_read:{error.reason}",
                "next_step": "resolve_unknown",
            }
        if unresolved:
            return {
                "disposition": "blocked",
                "blocker": "operation_unresolved",
                "next_step": "resolve_unknown",
            }
        return {"disposition": "retry_queued", **plain}

    def _skip_task(
        self, task: Task, override_id: str, basis: str, record: dict[str, Any]
    ) -> dict[str, Any]:
        """跳过：开着的尝试取消，步骤记 CANCELLED（不是成功）；终态事件照常进执行图，
        规划器下一轮看到这一步被人跳过，剩下的目标怎么办由它判断。"""

        for attempt in self._store.list_attempts(task.id):
            if attempt.status in OPEN_ATTEMPT_STATES:
                self._close_attempt(attempt, AttemptStatus.CANCELLED, reason="human_skip")
        task = self._require_task(task.id)
        if task.status is TaskStatus.VERIFYING:
            active = next_task(task, TaskStatus.ACTIVE)
            self._store.update_task(active, expected_version=task.version)
            self._emit(
                "TaskVerificationAbandoned",
                task.mission_id,
                key=task.id,
                task_id=task.id,
                payload={"override_id": override_id},
            )
            task = active
        self._store.update_task(
            next_task(task, TaskStatus.CANCELLED, failure_reason=f"skipped_by_human: {basis}"),
            expected_version=task.version,
        )
        self._emit(
            "TaskCancelled",
            task.mission_id,
            key=task.id,
            task_id=task.id,
            payload={"reason": "skipped_by_human", "override_id": override_id},
        )
        return record

    def add_comment(self, target_id: str, *, principal: Principal, text: str) -> Event:
        """``HumanCommentAdded`` (original §22): data, not an instruction.  On a Task it
        reaches that Task's next Attempt as a marked note; on a request it is kept there."""

        if not isinstance(principal, Principal):
            raise ActionCommitError("a comment needs an authenticated Principal from the caller")
        if not text.strip():
            raise ActionCommitError("an empty comment says nothing")
        self._refuse_secrets(text)
        with self._store.transaction():
            request = self._store.get_approval(target_id)
            if request is not None:
                mission_id = str(request["mission_id"])
                request["comments"] = [
                    *request.get("comments", []),
                    {"principal_id": principal.principal_id, "text": text, "at": self._store.now},
                ]
                self._store.put_approval(request)
            else:
                task = self._store.get_task(target_id)
                if task is not None:
                    mission_id = task.mission_id
                else:
                    mission_id = self._require_mission(target_id).id
            return self._comment(mission_id, target_id, principal, text)

    def _comment(
        self, mission_id: str, target_id: str, principal: Principal, text: str, *, via: str = ""
    ) -> Event:
        ordinal = sum(
            1 for e in self._store.list_events(mission_id) if e.type == "HumanCommentAdded"
        )
        return self._emit(
            "HumanCommentAdded",
            mission_id,
            key=f"{target_id}:{ordinal + 1}",
            task_id=target_id if self._store.get_task(target_id) is not None else None,
            payload=_public_control(
                {
                    "target_id": target_id,
                    "principal_id": principal.principal_id,
                    "text": text,
                    "via": via or None,
                }
            ),
            actor_type="user",
            actor_id=principal.principal_id,
        )


__all__ = ("TAKEOVER_ACTIONS", "HumanCommitsMixin")
