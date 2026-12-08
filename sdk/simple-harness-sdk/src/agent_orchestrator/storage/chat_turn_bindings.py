# SPDX-License-Identifier: Apache-2.0
"""聊天提交和结算共用的不可覆盖回合绑定，编号在所属执行库内唯一。"""

DDL = """
CREATE TABLE IF NOT EXISTS chat_turn_bindings (
    seq INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL,
    session_turn_id TEXT NOT NULL,
    store_id TEXT NOT NULL,
    profile_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    engine_input_id TEXT NOT NULL,
    engine_turn_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    may_nudge INTEGER NOT NULL CHECK(may_nudge IN (0,1)),
    observed_at REAL NOT NULL,
    UNIQUE(store_id, engine_turn_id),
    UNIQUE(store_id, agent_id, engine_input_id)
) STRICT;
CREATE INDEX IF NOT EXISTS chat_turn_parent_idx ON chat_turn_bindings(session_id, session_turn_id);
CREATE INDEX IF NOT EXISTS chat_turn_subject_idx ON chat_turn_bindings(subject_id);
CREATE TRIGGER IF NOT EXISTS chat_turn_no_update BEFORE UPDATE ON chat_turn_bindings
BEGIN SELECT RAISE(ABORT, 'immutable chat turn binding'); END;
CREATE TRIGGER IF NOT EXISTS chat_turn_no_delete BEFORE DELETE ON chat_turn_bindings
BEGIN SELECT RAISE(ABORT, 'immutable chat turn binding'); END;
"""
