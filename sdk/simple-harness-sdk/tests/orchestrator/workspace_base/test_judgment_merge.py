# SPDX-License-Identifier: Apache-2.0
"""用真实底仓库、产物校验和判定副本验证多步骤交付；只有验收索引和事件接收端是替身。"""

import asyncio
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent_orchestrator.artifacts.delivery import apply_change_set
from agent_orchestrator.artifacts.input_bindings import DeliveryBinding, InputManifest, TargetRules
from agent_orchestrator.artifacts.versioning import manifest_upstream_inputs
from agent_orchestrator.artifacts.workspace import WorkspaceManager
from agent_orchestrator.artifacts.workspace_base import (
    BaseError,
    BaseRepo,
    DirectoryBase,
    git_blob_id,
)
from agent_orchestrator.contracts import Artifact
from agent_orchestrator.host.host import OrchestrationHost
from agent_orchestrator.orchestrator.commit_service_domains.results import ResultCommitsMixin
from agent_orchestrator.orchestrator.orchestrator_domains import attempt_judgment
from agent_orchestrator.orchestrator.orchestrator_domains.attempt_judgment import (
    AttemptJudgmentMixin,
)
from tests.orchestrator.full_target import test_input_manifest_resolution as bindings

BASE = b"first\na\nb\nmid\nc\nd\nlast\n"
LEFT = BASE.replace(b"first", b"FIRST")
RIGHT = BASE.replace(b"last", b"LAST")
BOTH = LEFT.replace(b"last", b"LAST")
PATH = "README.md"


def judge(
    tmp_path,
    monkeypatch,
    base,
    versions,
    *,
    inputs=(),
    purposes=(),
    linked=(),
    path=PATH,
    aliases=(),
    frozen=None,
    seed=None,
    sources=None,
    adopted=None,
    criteria=None,
    reasons=None,
    blocked=False,
    execution_updates=None,
    prior_write_path=None,
    missing_links=(),
    extra_artifacts=(),
):
    manager = WorkspaceManager(tmp_path / "workspaces")
    target_dir = tmp_path / "target"
    target_dir.mkdir()
    target = DirectoryBase(target_dir)
    for name, data in (base or {}).items():
        location = target_dir / name
        location.parent.mkdir(parents=True, exist_ok=True)
        location.write_bytes(data)
    original_bytes = {
        name: (target_dir / name).read_bytes() if (target_dir / name).is_file() else None
        for name in [path, *(entry[0] for entry in aliases)]
    }
    report = {"workspace_seed": seed or {}}
    if base is not None:
        report["workspace_base"] = {
            "commit": manager.bases.commit_files(base),
            "source": target.capture(()).source,
        }
    mission = SimpleNamespace(id="mission", final_report=report)
    tasks, artifacts, ports, acceptances = [], {}, [], []
    for n, (name, data) in enumerate([*((path, data) for data in versions), *aliases]):
        key, task, attempt = f"a{n}", f"t{n}", f"attempt{n}"
        filename = tmp_path / key
        filename.write_bytes(data)
        artifacts[key] = Artifact(
            key,
            mission.id,
            task,
            attempt,
            "file",
            name,
            n + 1,
            sha256(data).hexdigest(),
            len(data),
            task,
            storage_uri=str(filename),
        )
        tasks.append(
            SimpleNamespace(
                id=task,
                context={"output_purpose": purposes[n]} if n < len(purposes) else {},
                accepted_artifacts=[key],
                accepted_result_id=f"result-{task}",
                status="COMPLETED",
                dependency_ids=[],
            )
        )
        acceptances.append(SimpleNamespace(acceptance_id=key, task_id=task))
        ports.append(
            dict(acceptance_id=key, producer_task_ref=task, artifact_id=key, output_port="out")
        )
    mode = SimpleNamespace(
        root_contributions=lambda _: {
            "root": list(artifacts) if adopted is None else [f"a{i}" for i in adopted]
        },
        semantics=lambda: SimpleNamespace(
            list_acceptances=lambda _: acceptances, list_acceptance_outputs=lambda _: ports
        ),
    )
    views = dict(frozen or {})
    deliveries = {}
    for child, parent in inputs:
        artifact = artifacts[f"a{parent}"]
        delivered = DeliveryBinding(
            artifact.id,
            artifact.task_id,
            artifact.id,
            1,
            artifact.id,
            artifact.path,
            artifact.content_hash,
        )
        deliveries.setdefault(child, []).append(delivered)
    for child, mounted in deliveries.items():
        if len(mounted) == 1:
            manifest = InputManifest(f"t{child}", deliveries=tuple(mounted))
        else:
            consumer = bindings.consumer_binding(
                bindings.port(
                    "reports",
                    cardinality=bindings.PortCardinality.SET,
                    ordering=bindings.PortOrdering.BY_PRODUCER_ORDINAL,
                )
            )
            outputs = [
                replace(
                    bindings.output(
                        producer=item.artifact_id,
                        artifact=item.artifact_id,
                        path=item.path,
                        producer_ordinal=i + 1,
                    ),
                    producer_task_ref=item.producer_task_ref,
                    content_hash=item.content_hash,
                )
                for i, item in enumerate(mounted)
            ]
            manifest = bindings.resolve(
                consumer,
                [
                    bindings.requirement(
                        item.artifact_id, producer=item.artifact_id, input_port="reports"
                    )
                    for item in mounted
                ],
                bindings.index_of(*outputs),
            ).manifest
            assert manifest is not None
        views[f"attempt{child}"] = manifest, TargetRules("consumer")

    def intent(attempt):
        manifest, rules = views.get(attempt, (InputManifest(attempt), TargetRules("consumer")))
        mounted = manifest_upstream_inputs(manifest, rules)
        execution = {
            "task_id": attempt.replace("attempt", "t"),
            "base_commit": report.get("workspace_base", {}).get("commit"),
            "files": {
                item.path: {
                    "kind": "artifact",
                    "artifact_id": item.artifact_id,
                    "content_hash": item.content_hash,
                }
                for item in mounted
            },
            "retry_of": None,
            "source_roots": [],
            "source_versions": {},
        }
        execution.update((execution_updates or {}).get(attempt, {}))
        return SimpleNamespace(mission_id=mission.id, config={"attempt_execution": execution})

    def attempts(task_id):
        if task_id == "early":
            return [prior_attempt]
        missing = task_id in missing_links
        return [
            SimpleNamespace(
                id=f"attempt{task_id[1:]}",
                agent_id=None if missing else task_id,
                result_id=None if missing else f"result-{task_id}",
                runtime_profile_id="pool",
            )
        ]

    def stored_result(key):
        n = int(key.removeprefix("result-t"))
        artifact = artifacts[f"a{n}"]
        files = intent(artifact.attempt_id).config["attempt_execution"]["files"]
        changed = None
        if files is not None:
            initial = files.get(artifact.path, {}).get("content_hash")
            changed = (artifact.path,) if initial != artifact.content_hash else ()
        return SimpleNamespace(
            envelope=SimpleNamespace(id=key, task_id=artifact.task_id, summary=""),
            artifacts=(artifact.id,),
            snapshot_changed_paths=changed,
            snapshot_refused={},
        )

    # 早前尝试已写入工作区，但回合在提交结果前中断。
    effects = SimpleNamespace(
        read_agent_binding=lambda _: prior_attempt,
        list_effects_for_run=lambda agent: (
            [
                SimpleNamespace(
                    tool_name="workspace_write_file",
                    state="succeeded",
                    arguments={"path": prior_write_path},
                )
            ]
            if agent == "early"
            else []
        ),
    )
    prior_attempt = SimpleNamespace(
        id="early-attempt", agent_id="early", runtime_profile_id="pool", result_id=None
    )
    if prior_write_path:
        tasks.append(
            SimpleNamespace(
                id="early",
                context={"output_purpose": "deliver"},
                accepted_artifacts=[],
                accepted_result_id=None,
                status="FAILED",
                dependency_ids=[],
            )
        )
    commit = Mock()
    commit.record_artifact_merge_not_applicable = (
        ResultCommitsMixin.record_artifact_merge_not_applicable.__get__(commit)
    )
    loop = SimpleNamespace(
        assembled=SimpleNamespace(
            workspaces=manager,
            pools={"pool": SimpleNamespace(runtime=SimpleNamespace(uow=effects))},
        ),
        store=SimpleNamespace(
            get_artifact=artifacts.get,
            get_intent_for_subject=intent,
            get_result=stored_result,
            find_result_for_attempt=lambda attempt: (
                None
                if attempt == "early-attempt"
                else stored_result("result-t" + attempt.removeprefix("attempt"))
            ),
            list_mission_artifacts=lambda _: [
                *artifacts.values(),
                *(
                    replace(artifacts["a0"], id="detached", task_id="unknown", path=p)
                    for p in extra_artifacts
                ),
            ],
            list_attempts=attempts,
        ),
        commit=commit,
        _root_review=lambda *_: SimpleNamespace(
            carried_criteria=lambda _: [SimpleNamespace(task_id=tasks[n].id) for n in linked]
        ),
        _new_mode=lambda _: mode,
        _note=lambda _: None,
        _owner="owner",
        _register_copy=Mock(),
        _commit_fail_mission=Mock(),
        _reimport_unsettled=lambda _: None,
        _current_source_files=lambda _: sources or {},
        _assured_root_grades=lambda *_: {},
        _config=SimpleNamespace(
            deployment_policy=SimpleNamespace(
                denied_path_prefixes=[], local_code_execution=blocked
            ),
            test_timeout_seconds=1,
        ),
        _executor=None,
    )
    for name in ("_judgment_tree", "_hierarchical_judgment_inputs", "_delivery_file_purposes"):
        setattr(loop, name, getattr(AttemptJudgmentMixin, name).__get__(loop))
    statements = list(criteria) if criteria else [f"file:{path}"]
    monkeypatch.setattr(attempt_judgment, "current_statements", lambda *_: statements)
    run_test = AsyncMock(return_value=SimpleNamespace(passed=True, to_json=dict))
    monkeypatch.setattr(attempt_judgment, "run_pytest", run_test)
    result = asyncio.run(AttemptJudgmentMixin._evaluate_criteria(loop, mission, tasks))
    if blocked:
        assert result is None
        run_test.assert_not_awaited()
        loop._commit_fail_mission.assert_called_once()
        failure = loop._commit_fail_mission.call_args.kwargs
        assert failure["stop_reason"] == attempt_judgment.MissionStopReason.ARTIFACT_CONFLICT
        assert "base_path_spelling" in failure["detail"]["error"]
        assert all(name in failure["detail"]["error"] for name in base)
        loop._register_copy.assert_not_called()
        assert not (manager.root / "mission-judge-owner-verify").exists()
        return None
    judgments, _ = result
    if reasons:
        assert {row["criterion"]: row["reason"] for row in judgments} == reasons
    if criteria:
        assert {item["criterion"]: item["met"] for item in judgments} == criteria
    elif not aliases and not seed:
        assert judgments[0]["met"]
    tree = manager.root / "mission-judge-owner-verify"
    event = commit._emit.call_args.kwargs["payload"]
    change = AttemptJudgmentMixin._change_set(loop, mission, tasks)
    if base is None:
        assert change is None
        return tree, event, {}
    entries = {item["path"]: item for item in change["files"]}
    if not entries and event["superseded"]:
        [record] = event["superseded"]
        facts = [
            {
                "path": path,
                **{
                    key: record[key] for key in ("merge_conflict", "merge_skipped") if key in record
                },
                "overridden_steps": record["superseded_task_ids"],
            }
        ]
        assert change["unchanged_merge_facts"] == facts
        facade = SimpleNamespace(
            _change_set=lambda _: ({"status": "COMPLETED"}, change),
            _deliveries=lambda: SimpleNamespace(receipts=lambda _: []),
        )
        view = OrchestrationHost.delivery(facade, mission.id)
        assert view["unchanged_merge_facts"] == facts and not view["files"]
        assert manager.bases.read(change["commit"], path) == base[path]

    rows = apply_change_set(target, manager.bases, change)
    receipt = {r["path"]: r for r in rows}
    assert len(receipt) == len(rows) == len(entries)
    facade = SimpleNamespace(
        _change_set=lambda _: ({"status": "COMPLETED"}, change),
        _deliveries=lambda: SimpleNamespace(receipts=lambda _: []),
        _bases=lambda: manager.bases,
        DELIVERY_DIFF_MAX_CHARS=OrchestrationHost.DELIVERY_DIFF_MAX_CHARS,
    )
    public = {row["path"]: row for row in OrchestrationHost.delivery(facade, mission.id)["files"]}
    assert {p: row["verification_only"] for p, row in public.items()} == {
        p: row["verification_only"] for p, row in entries.items()
    }
    committed = manager.bases.files(change["commit"])
    for name, entry in entries.items():
        if entry["refused"] == "path_spelling":
            expected = {(a.task_id, a.id) for a in artifacts.values() if a.path == name}
            [fact] = [row for row in event["base_merges"] if row["path"] == name]
            for row in (entry, fact, public[name]):
                pairs = [(p["task_id"], p["artifact_id"]) for p in row["refused_proposals"]]
                assert len(pairs) == len(expected) and set(pairs) == expected
            assert (
                receipt[name]["status"] == "refused" and receipt[name]["reason"] == "path_spelling"
            )
            [selected] = apply_change_set(target, manager.bases, change, paths=[name])
            assert selected == receipt[name]
            assert committed.get(name) == base.get(name)
            assert entry["blob"] == entry["base_blob"]
            for root in (tree, target_dir):
                location = root / name
                actual = location.read_bytes() if location.is_file() else None
                assert actual == original_bytes[name]
            continue
        assert receipt[name]["status"] == "applied"
        data = committed[name]
        assert entry["blob"] == git_blob_id(data)
        assert entry["sha256"] == sha256(data).hexdigest()
        assert (tree / name).read_bytes() == (target_dir / name).read_bytes() == data
    if not criteria and path in entries and entries[path]["refused"] == "path_spelling":
        assert judgments[0]["met"] == (path in base)
    return tree, event, entries


def test_clean_merge(tmp_path, monkeypatch):
    middle = BASE.replace(b"mid", b"MID")
    tree, event, entries = judge(
        tmp_path, monkeypatch, {PATH: BASE}, [LEFT, middle, RIGHT], linked=[0, 2]
    )
    assert (tree / PATH).read_bytes() == BOTH.replace(b"mid", b"MID")
    entry = entries[PATH]
    assert entry["merged_steps"] == ["t0", "t1", "t2"]
    assert entry["artifact_id"] is None and entry["task_id"] is None
    assert entry["overridden_steps"] == [] and not event["superseded"]
    assert event["base_merges"] == [{"path": PATH, "merged_steps": entry["merged_steps"]}]
    assert (tree / ".harness/accepted-outputs/t0/out" / PATH).read_bytes() == LEFT
    assert (tree / ".harness/accepted-outputs/t2/out" / PATH).read_bytes() == RIGHT


def test_existing_file_changed_by_two_verifiers_is_delivered(tmp_path, monkeypatch):
    _, _, entries = judge(
        tmp_path, monkeypatch, {PATH: BASE}, [LEFT, RIGHT], purposes=("verify", "verify")
    )
    assert entries[PATH]["verification_only"] is False


def test_conflict_uses_original_priority(tmp_path, monkeypatch):
    conflicting = BASE.replace(b"last", b"other")
    tree, event, entries = judge(
        tmp_path,
        monkeypatch,
        {PATH: BASE},
        [LEFT, RIGHT, conflicting],
        linked=[0],
        purposes=("verify", "deliver", "deliver"),
    )
    assert (tree / PATH).read_bytes() == LEFT
    assert entries[PATH]["verification_only"] is False
    assert entries[PATH]["artifact_id"] == "a0"
    assert entries[PATH]["merge_conflict"] == ["t1", "t2"]
    assert set(entries[PATH]["overridden_steps"]) == {"t1", "t2"}
    assert event["superseded"][0]["merge_conflict"] == entries[PATH]["merge_conflict"]
    assert all(b"<<<<<<<" not in p.read_bytes() for p in tree.rglob("*") if p.is_file())


def assert_original(tree, event, entries, data, winner, losers, reason="lineage"):
    assert (tree / PATH).read_bytes() == data
    row = entries[PATH]
    assert row["artifact_id"] == f"a{winner}" and row["task_id"] == f"t{winner}"
    assert "merged_steps" not in row
    [record] = event["superseded"]
    assert row["merge_skipped"] == record["merge_skipped"] == reason
    assert (
        set(row["overridden_steps"])
        == set(record["superseded_task_ids"])
        == {f"t{i}" for i in losers}
    )


@pytest.mark.parametrize(
    ("versions", "purposes", "adopted", "expected"),
    [
        ([LEFT], ("verify",), [0], True),
        ([LEFT, LEFT + b"QA checked\n"], ("deliver", "verify"), [1], False),
        ([LEFT, RIGHT], ("deliver", "verify"), [1], False),
        ([LEFT, LEFT], ("deliver", "verify"), [1], False),
        ([LEFT, RIGHT], ("verify", "verify"), [1], True),
        ([LEFT, RIGHT], ("verify", "deliver"), [1], False),
        ([LEFT, RIGHT], ("verify",), [0], None),
        ([LEFT, RIGHT], ("deliver",), [1], False),
        ([LEFT], (), [0], None),
    ],
)
def test_new_path_accounts_for_all_steps(
    tmp_path, monkeypatch, versions, purposes, adopted, expected
):
    _, _, entries = judge(tmp_path, monkeypatch, {}, versions, purposes=purposes, adopted=adopted)
    assert entries[PATH]["task_id"] == f"t{adopted[0]}"
    assert entries[PATH]["verification_only"] is expected


@pytest.mark.parametrize(("other_purpose", "expected"), [("deliver", False), (None, None)])
def test_accepted_writer_survives_missing_attempt_links(
    tmp_path, monkeypatch, other_purpose, expected
):
    _, _, entries = judge(
        tmp_path,
        monkeypatch,
        {},
        [LEFT, LEFT],
        adopted=[0],
        purposes=("verify", other_purpose),
        missing_links=("t1",),
    )
    assert entries[PATH]["verification_only"] is expected


@pytest.mark.parametrize(
    ("unattributed_path", "expected"), [(PATH, None), (PATH.lower(), None), ("other.md", True)]
)
def test_artifact_without_a_result_only_affects_its_path(
    tmp_path, monkeypatch, unattributed_path, expected
):
    _, _, entries = judge(
        tmp_path,
        monkeypatch,
        {},
        [LEFT],
        purposes=("verify",),
        extra_artifacts=(unattributed_path,),
    )
    assert entries[PATH]["verification_only"] is expected


def test_only_listing_a_verifiers_output_does_not_add_a_writer(tmp_path, monkeypatch):
    _, _, entries = judge(
        tmp_path,
        monkeypatch,
        {},
        [LEFT, LEFT],
        inputs=[(1, 0)],
        adopted=[1],
        purposes=("verify", "deliver"),
    )
    assert entries[PATH]["verification_only"] is True


def test_deliver_write_before_a_failed_turn_also_counts(tmp_path, monkeypatch):
    _, _, entries = judge(
        tmp_path, monkeypatch, {}, [RIGHT], purposes=("verify",), prior_write_path=PATH
    )
    assert entries[PATH]["verification_only"] is False


@pytest.mark.parametrize(
    ("path", "written", "missing_links", "expected"),
    [
        ("facts.md", "FACTS.md", ("t0",), False),
        ("facts.md", "FACTS.md", (), False),
        ("docs/a.md", "Docs/a.md", (), False),
        ("café.md", "cafe\u0301.md", (), False),
        ("docs/a.md", "Docs/b.md", (), True),
    ],
)
def test_deliver_receipt_counts_across_spellings(
    tmp_path, monkeypatch, path, written, missing_links, expected
):
    _, _, entries = judge(
        tmp_path,
        monkeypatch,
        {},
        [LEFT],
        path=path,
        purposes=("verify",),
        prior_write_path=written,
        missing_links=missing_links,
    )
    assert entries[path]["verification_only"] is expected


@pytest.mark.parametrize("existing_in", ["base", "seed"])
def test_verifier_writes_an_alias_of_an_existing_file(tmp_path, monkeypatch, existing_in):
    path, alias = "docs/a.md", "Docs/a.md"
    _, _, entries = judge(
        tmp_path,
        monkeypatch,
        {alias: BASE} if existing_in == "base" else {},
        [LEFT],
        path=path,
        purposes=("verify",),
        seed={alias: "original"} if existing_in == "seed" else {},
        criteria={f"file:{path}": False},
    )
    assert entries[path]["verification_only"] is False


def test_verifier_changes_existing_seed(tmp_path, monkeypatch):
    _, _, entries = judge(
        tmp_path, monkeypatch, {}, [RIGHT], purposes=("verify",), seed={PATH: "original"}
    )
    assert entries[PATH]["verification_only"] is False


def test_unchanged_seed_has_no_step_purpose(tmp_path, monkeypatch):
    _, _, entries = judge(
        tmp_path,
        monkeypatch,
        {},
        [b"SEED"],
        seed={PATH: "SEED"},
        purposes=("verify",),
        execution_updates={
            "attempt0": {
                "files": {PATH: {"kind": "seed", "content_hash": sha256(b"SEED").hexdigest()}}
            }
        },
    )
    assert entries[PATH]["verification_only"] is None


def test_successor_uses_original_priority(tmp_path, monkeypatch):
    result = judge(tmp_path, monkeypatch, {PATH: BASE}, [LEFT, RIGHT], inputs=[(1, 0)], linked=[0])
    assert_original(*result, LEFT, 0, [1])


@pytest.mark.parametrize(
    ("base", "first", "second"),
    [
        ({PATH: b"\0" + BASE}, LEFT, RIGHT),
        ({PATH: b"\xff" + BASE}, LEFT, RIGHT),
        ({PATH: BASE}, b"\xff", RIGHT),
        ({}, LEFT, RIGHT),
    ],
)
def test_ineligible_inputs_keep_the_original_winner(tmp_path, monkeypatch, base, first, second):
    tree, _, entries = judge(tmp_path, monkeypatch, base, [first, second])
    assert (tree / PATH).read_bytes() == second
    assert entries[PATH]["artifact_id"] == "a1" and entries[PATH]["overridden_steps"] == ["t0"]
    assert {"merged_steps", "merge_conflict"}.isdisjoint(entries[PATH])
    assert entries[PATH]["merge_skipped"] == ("binary" if base else "added")


@pytest.mark.parametrize(
    ("path", "alias"),
    [
        ("Dir/é.md", "Dir/e\u0301.md"),
        ("Dir/é.md", "dir/other.md"),
        ("Dir/\u1fb3\u0323.md", "Dir/\u03b1\u0323\u0345.md"),
    ],
)
def test_ambiguous_spelling_is_reported(tmp_path, monkeypatch, path, alias):
    def unexpected_merge(*args):
        pytest.fail("路径拼写有歧义时不应尝试合并字节")

    monkeypatch.setattr(BaseRepo, "merge_file", unexpected_merge)
    _, event, entries = judge(
        tmp_path, monkeypatch, {path: BASE}, [LEFT, RIGHT], path=path, aliases=[(alias, b"other")]
    )
    assert {name: item["refused"] for name, item in entries.items()} == {
        path: "path_spelling",
        alias: "path_spelling",
    }
    assert entries[path]["blob"] == git_blob_id(BASE)
    assert entries[path]["merge_skipped"] == "path_spelling"
    assert not event["superseded"]
    assert {r["path"] for r in event["base_merges"] if r.get("refused") == "path_spelling"} == {
        path,
        alias,
    }


def test_no_base_keeps_the_event_exactly_as_before(tmp_path, monkeypatch):
    # 核验第三轮：没有底的任务，判定事件的形状与 main 逐字相同（不加 merge_skipped）
    tree, event, _ = judge(tmp_path, monkeypatch, None, [LEFT, RIGHT])
    assert (tree / PATH).read_bytes() == RIGHT
    assert set(event) == {
        "reason",
        "subject",
        "redirect",
        "contributions",
        "artifacts",
        "superseded",
        "detail",
    }
    [record] = event["superseded"]
    assert set(record) == {
        "path",
        "kept_task_id",
        "kept_artifact_id",
        "kept_content_hash",
        "kept_by",
        "superseded_task_ids",
        "superseded",
    }
    assert record["kept_by"] == "acceptance_order" and record["superseded_task_ids"] == ["t0"]


def test_conflict_visible_when_the_winner_matches_the_base(tmp_path, monkeypatch):
    tree, event, entries = judge(
        tmp_path,
        monkeypatch,
        {PATH: BASE},
        [RIGHT, BASE.replace(b"last", b"other"), BASE],
        linked=[2],
    )
    assert (tree / PATH).read_bytes() == BASE and not entries
    assert event["superseded"][0]["merge_conflict"] == ["t0", "t1"]


def test_upstream_rewrite_skips_even_independent_edits(tmp_path, monkeypatch):
    successor = LEFT.replace(b"FIRST", b"new")
    result = judge(tmp_path, monkeypatch, {PATH: BASE}, [LEFT, RIGHT, successor], inputs=[(2, 0)])
    assert_original(*result, successor, 2, [0, 1])


@pytest.mark.parametrize("adopted", [None, (1, 2, 3)])
def test_sibling_withdrawal_keeps_one_complete_version(tmp_path, monkeypatch, adopted):
    middle = BASE.replace(b"mid", b"MID")
    tail = b"end\ntail\n"
    independent = BASE + tail + b"extra\n"
    result = judge(
        tmp_path,
        monkeypatch,
        {PATH: BASE + tail},
        [LEFT + tail, middle + tail, independent, BOTH + tail],
        inputs=[(1, 0), (3, 0)],
        adopted=adopted,
    )
    assert_original(*result, BOTH + tail, 3, [0, 1, 2] if adopted is None else [1, 2])


@pytest.mark.parametrize("variant", ["both", "single", "other_target", "wrong_hash", "wrong_id"])
def test_frozen_bindings_at_the_target_preclude_merge(tmp_path, monkeypatch, variant):
    producers = ["a", "b"] if variant == "both" else ["a"]
    outputs = [
        replace(
            bindings.output(producer=p, artifact=f"a{i}", path=PATH, producer_ordinal=i + 1),
            producer_task_ref=bindings.TaskRef(f"t{i}"),
            content_hash=sha256(LEFT).hexdigest(),
        )
        for i, p in enumerate(producers)
    ]
    if variant == "wrong_hash":
        outputs[0] = replace(outputs[0], content_hash=sha256(RIGHT).hexdigest())
    if variant == "wrong_id":
        outputs[0] = replace(outputs[0], artifact_id="absent")
    consumer = bindings.consumer_binding(
        bindings.port(
            "reports",
            cardinality=bindings.PortCardinality.SET,
            ordering=bindings.PortOrdering.BY_PRODUCER_ORDINAL,
        )
    )
    manifest = bindings.resolve(
        consumer,
        [bindings.requirement(p, producer=p, input_port="reports") for p in producers],
        bindings.index_of(*outputs),
    ).manifest
    rules = TargetRules(
        "consumer", port_prefixes={"reports": "elsewhere"} if variant == "other_target" else {}
    )
    assert manifest is not None
    assert len(manifest_upstream_inputs(manifest, rules)) == 1
    child = BASE.replace(b"first", b"child")
    result = judge(
        tmp_path,
        monkeypatch,
        {PATH: BASE},
        [LEFT, LEFT, child],
        linked=[0],
        frozen={"attempt2": (manifest, rules)},
    )
    reason = "conflict" if variant == "other_target" else "lineage"
    assert_original(*result, LEFT, 0, [2], reason=reason)
    if variant == "other_target":
        assert result[2][PATH]["merge_conflict"] == ["t0", "t1", "t2"]


def test_all_conflicting_heads_are_named(tmp_path, monkeypatch):
    variants = [BASE.replace(b"first", value) for value in (b"one", b"two", b"three")]
    _, event, entries = judge(tmp_path, monkeypatch, {PATH: BASE}, [*variants, RIGHT])
    assert (
        entries[PATH]["merge_conflict"]
        == event["superseded"][0]["merge_conflict"]
        == ["t0", "t1", "t2"]
    )
    assert entries[PATH]["overridden_steps"] == ["t2", "t1", "t0"]


def test_unchanged_delivery_exposes_independent_loser(tmp_path, monkeypatch):
    _, event, entries = judge(
        tmp_path,
        monkeypatch,
        {PATH: BASE},
        [RIGHT, BASE.replace(b"last", b"other"), LEFT, BASE, BASE.replace(b"mid", b"MID")],
        inputs=[(3, 2)],
        linked=[3],
    )
    assert not entries
    [record] = event["superseded"]
    assert record["merge_skipped"] == "lineage" and "merge_conflict" not in record
    assert set(record["superseded_task_ids"]) == {"t0", "t1", "t2", "t4"}


@pytest.mark.parametrize(("name", "alias"), [("CONFIG", "config"), ("café", "cafe\u0301")])
def test_new_ambiguous_outputs_are_refused_together(tmp_path, monkeypatch, name, alias):
    tree, event, entries = judge(
        tmp_path, monkeypatch, {}, [LEFT], path=name, aliases=[(alias, RIGHT), ("safe.md", BASE)]
    )
    for spelling in (name, alias):
        assert entries[spelling]["refused"] == "path_spelling"
        assert not (tree / spelling).exists()
        assert any(
            row["path"] == spelling and row["refused"] == "path_spelling"
            for row in event["base_merges"]
        )
    assert (tree / "safe.md").read_bytes() == BASE


def test_ambiguous_seed_is_excluded_with_the_offered_path(tmp_path, monkeypatch):
    tree, _, entries = judge(tmp_path, monkeypatch, {}, [LEFT], seed={PATH.lower(): "seed"})
    assert entries[PATH]["refused"] == "path_spelling"
    assert not (tree / PATH.lower()).exists()


def test_file_criterion_for_refused_alias_cannot_pass_on_the_base_spelling(tmp_path, monkeypatch):
    tree, _, entries = judge(
        tmp_path, monkeypatch, {PATH.lower(): BASE}, [RIGHT], aliases=[("safe.md", LEFT)]
    )
    assert entries[PATH]["refused"] == "path_spelling"
    assert (tree / PATH.lower()).read_bytes() == BASE


def test_later_head_conflicts_only_with_the_discarded_head(tmp_path, monkeypatch):
    second = LEFT.replace(b"last", b"second")
    third = BASE.replace(b"first", b"third")
    _, event, entries = judge(tmp_path, monkeypatch, {PATH: BASE}, [RIGHT, second, third])
    assert entries[PATH]["merge_conflict"] == ["t0", "t1", "t2"]
    assert event["superseded"][0]["merge_conflict"] == entries[PATH]["merge_conflict"]


@pytest.mark.parametrize(
    "name,alias,third",
    [
        ("ReadMe.md", "README.md", "readme.md"),
        ("Dir/café.md", "dir/other.md", "DIR/cafe\u0301.md"),
    ],
)
def test_third_spelling_needs_exact_entry(tmp_path, monkeypatch, name, alias, third):
    judge(
        tmp_path,
        monkeypatch,
        {name: BASE},
        [RIGHT],
        path=alias,
        criteria={
            f"file:{name}": True,
            f"file:{alias}": False,
            f"file:{third}": False,
        },
    )


@pytest.mark.parametrize("names", [("café.md", "cafe\u0301.md"), ("Dir/a", "dir/b")])
def test_ambiguous_existing_base_blocks_judgment(tmp_path, monkeypatch, names):
    judge(
        tmp_path,
        monkeypatch,
        dict(zip(names, (LEFT, RIGHT), strict=True)),
        [],
        criteria={f"file:{names[0]}": True, "pytest:": True},
        blocked=True,
    )


@pytest.mark.parametrize(
    "updates",
    [
        {"retry_of": "earlier"},
        {"base_commit": "other"},
        {"files": None},
        {"source_roots": ["README.md"]},
        {"files": {PATH.lower(): {"kind": "artifact"}}},
        {"files": {PATH: {"kind": "artifact", "content_hash": sha256(BASE).hexdigest()}}},
    ],
)
def test_unproven_start_keeps_original(tmp_path, monkeypatch, updates):
    result = judge(
        tmp_path, monkeypatch, {PATH: BASE}, [LEFT, RIGHT], execution_updates={"attempt0": updates}
    )
    assert_original(*result, RIGHT, 1, [0])


def test_multiple_common_ancestors_keep_last_version(tmp_path, monkeypatch):
    versions = [LEFT, RIGHT, BOTH, BOTH, BOTH, BOTH, RIGHT, LEFT]
    edges = [(2, 0), (3, 1), (4, 0), (5, 1), (6, 2), (6, 3), (7, 4), (7, 5)]
    result = judge(tmp_path, monkeypatch, {PATH: BASE}, versions, inputs=edges)
    assert_original(*result, LEFT, 7, [1, 2, 3, 4, 5, 6])


def test_intersecting_branches_keep_last_version(tmp_path, monkeypatch):
    other = BASE.replace(b"first", b"other")
    common = LEFT.replace(b"mid", b"resolved")
    versions = [LEFT, other, common, common, common.replace(b"last", b"joined"), other, LEFT]
    edges = [(2, 0), (3, 1), (4, 2), (4, 3), (5, 0), (6, 1)]
    result = judge(tmp_path, monkeypatch, {PATH: BASE}, versions, inputs=edges)
    assert_original(*result, LEFT, 6, [1, 2, 3, 4, 5])


def test_ambiguous_base_materialises_no_files(tmp_path):
    repo = BaseRepo(tmp_path / "work.git")
    commit = repo.commit_files({"a": b"safe", "café": LEFT, "cafe\u0301": RIGHT})
    dest = tmp_path / "copy"
    dest.mkdir()
    with pytest.raises(BaseError, match="base_path_spelling"):
        repo.materialise(commit, dest)
    assert not list(dest.iterdir())


def test_identical_versions_select_original_without_a_merge(tmp_path, monkeypatch):
    tree, event, entries = judge(tmp_path, monkeypatch, {PATH: BASE}, [LEFT, LEFT])
    assert (tree / PATH).read_bytes() == LEFT
    assert entries[PATH]["artifact_id"] == "a1"
    assert "merged_steps" not in entries[PATH] and not event["superseded"]


def test_inherited_duplicate_cannot_be_hidden_by_content_deduplication(tmp_path, monkeypatch):
    result = judge(tmp_path, monkeypatch, {PATH: BASE}, [LEFT, LEFT, RIGHT], inputs=[(1, 0)])
    assert_original(*result, RIGHT, 2, [0, 1])
