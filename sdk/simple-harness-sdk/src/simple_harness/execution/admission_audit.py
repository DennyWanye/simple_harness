# SPDX-License-Identifier: Apache-2.0
"""记录原准入点实际经历的状态变化。"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from .provider_invocations import ProviderInvocationRecord


@dataclass
class AdmissionAudit:
    store: Any
    record: ProviderInvocationRecord
    gate: str
    output_ceiling: int | None
    engine_turn_id: str | None = None
    mission_id: str | None = None
    intent_id: str | None = None
    subject_id: str | None = None
    input_upper: int | None = None
    prior_output_upper: int | None = None
    slot_limit: int | None = None
    profile_slot_limit: int | None = None
    handoff_ordinal: int | None = None
    waiting: bool = False

    def wait(self, *, requested: int | None = None, dimension: str | None = None) -> None:
        if not self.waiting:
            self.write("wait_started", "slot_busy", requested=requested, dimension=dimension)
            self.waiting = True

    def write(
        self,
        state: str,
        reason: str,
        *,
        requested: int | None = None,
        remaining: int | None = None,
        dimension: str | None = None,
    ) -> None:
        with self.store.transaction() as db:
            db.execute(
                "INSERT INTO provider_admission_decisions(run_id,engine_turn_id,invocation_id,"
                "handoff_ordinal,gate,state,reason,mission_id,intent_id,subject_id,input_upper,"
                "prior_output_upper,output_ceiling,slot_limit,profile_slot_limit,dimension,"
                "requested,remaining,observed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    self.record.run_id.value,
                    self.record.engine_turn_id or self.engine_turn_id,
                    self.record.invocation_id,
                    self.handoff_ordinal or self.record.handoff_attempt + 1,
                    self.gate,
                    state,
                    reason,
                    self.mission_id,
                    self.intent_id,
                    self.subject_id,
                    self.input_upper,
                    self.prior_output_upper,
                    self.output_ceiling,
                    self.slot_limit,
                    self.profile_slot_limit,
                    dimension,
                    requested,
                    remaining,
                    time.time(),
                ),
            )
