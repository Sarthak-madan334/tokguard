"""Regression tests for TokGuard task locks and manager orders."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tg import manager
from tg.cli import main as cli_main


PROMPT = "Extend TokGuard with a task manager that locks the user's prompt and validates its work order."


def make_order() -> dict:
    return {
        "objective": "Extend TokGuard with a task manager that locks the user's prompt and validates its work order.",
        "acceptance_criteria": [
            "command passes: python -m pytest -q",
            "file exists: tg/manager.py",
        ],
        "in_scope": ["tg/", "tests/"],
        "out_of_scope": ["no dependency changes", "no unrelated refactors"],
        "steps": [
            {"id": "one", "text": "Validate the prompt lock and work order", "expected": "tg/manager.py"},
            {"id": "two", "text": "Measure scope drift", "expected": "tg/manager.py"},
            {"id": "three", "text": "Verify the task", "expected": "python -m pytest -q"},
        ],
        "risks": ["A vague objective could accept an unrelated plan"],
        "verify_command": "python -c \"print('verified')\"",
    }


def git_repo(root):
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "TokGuard Test"], cwd=root, check=True)
    (root / ".gitignore").write_text(".tokguard/\n", encoding="utf-8")
    (root / "README.md").write_text("baseline\n", encoding="utf-8")
    (root / "tg").mkdir()
    (root / "tg" / "core.py").write_text("VALUE = 1\n# baseline note\n", encoding="utf-8")
    (root / "docs").mkdir()
    (root / "docs" / "irrelevant.py").write_text("VALUE = 0\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore", "README.md", "tg/core.py", "docs/irrelevant.py"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "baseline"], cwd=root, check=True)


def prepared_repo(root, order=None):
    git_repo(root)
    manager.lock_prompt(PROMPT, root)
    manager.submit_order(json.dumps(order or make_order()), root)
    return root


def test_prompt_lock_is_verbatim_immutable_and_archivable(tmp_path):
    git_repo(tmp_path)
    lock = manager.lock_prompt(PROMPT, tmp_path)
    data = json.loads(lock.read_text(encoding="utf-8"))
    assert data["prompt"] == PROMPT
    assert data["sha256"]
    assert data["baseline_head"]
    assert data["baseline_dirty"] == []
    assert data["immutable"] is True
    assert manager.lock_prompt(PROMPT, tmp_path, announce=False) == lock
    assert not (tmp_path / ".tokguard" / "archive").exists()
    lock.chmod(0o666)
    changed = json.loads(lock.read_text(encoding="utf-8"))
    changed["prompt"] = "tampered"
    lock.write_text(json.dumps(changed), encoding="utf-8")
    with pytest.raises(ValueError, match="integrity"):
        manager.read_lock(tmp_path)
    manager.lock_prompt(PROMPT, tmp_path, new=True)
    assert list((tmp_path / ".tokguard" / "archive").glob("task.lock.*.json"))


def test_new_prompt_archives_and_resets_previous_work_order_state(tmp_path):
    git_repo(tmp_path)
    manager.lock_prompt(PROMPT, tmp_path, announce=False)
    manager.submit_order(json.dumps(make_order()), tmp_path, announce=False)
    state = tmp_path / ".tokguard"
    (state / "step.json").write_text(json.dumps({"done": ["one"]}), encoding="utf-8")
    (state / "scope.json").write_text(json.dumps([{"path": "src/", "reason": "approved"}]), encoding="utf-8")
    (state / "step-changes.json").write_text(json.dumps([{"step": "old step"}]), encoding="utf-8")
    (state / "drift.json").write_text(json.dumps([{"score": 35}]), encoding="utf-8")
    (state / "session.json").write_text(json.dumps({
        "cumulative_tokens": 1234,
        "history": ["old-task-action"],
        "checkpoint_notice": "STOP: previous task is off track",
        "last_run_drift_signature": "old-signature",
        "last_checkpoint_call": 8,
    }), encoding="utf-8")

    new_prompt = "Start a different task in the same conversation and prepare a fresh task scope."
    manager.lock_prompt(new_prompt, tmp_path, announce=False)

    assert not any((state / name).exists() for name in ("task.json", "task.md", "step.json", "scope.json", "step-changes.json", "drift.json"))
    assert manager.read_lock(tmp_path)["prompt"] == new_prompt
    session = json.loads((state / "session.json").read_text(encoding="utf-8"))
    assert session["cumulative_tokens"] == 1234
    assert session["history"] == ["old-task-action"]
    assert "checkpoint_notice" not in session
    assert "last_run_drift_signature" not in session
    assert "last_checkpoint_call" not in session
    archive = state / "archive"
    assert list(archive.glob("task.*.json"))
    assert list(archive.glob("step.*.json"))
    assert list(archive.glob("scope.*.json"))
    assert list(archive.glob("drift.*.json"))
    assert list(archive.glob("step-changes.*.json"))


def test_cli_accepts_new_prompt_when_previous_task_is_off_track(tmp_path, monkeypatch):
    prepared_repo(tmp_path)
    (tmp_path / "package.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / "outside.py").write_text("value = 1\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_extra.py").write_text("def test_extra(): pass\n", encoding="utf-8")
    (tmp_path / "README.md").unlink()
    assert manager.check_drift(tmp_path, history=False)["level"] == "OFF TRACK"

    monkeypatch.chdir(tmp_path)
    new_prompt = "Handle a separate request in this same chat with a new scope and verification plan."
    assert cli_main(["plan", "--prompt", new_prompt]) == 0
    assert manager.read_lock(tmp_path)["prompt"] == new_prompt
    assert not (tmp_path / ".tokguard" / "task.json").exists()
    new_order = make_order()
    new_order["objective"] = new_prompt
    manager.submit_order(json.dumps(new_order), tmp_path, announce=False)
    assert manager.check_drift(tmp_path, history=False)["level"] == "ON TRACK"


def test_new_work_order_ignores_prior_task_actions_for_stall_and_repeat_signals(tmp_path):
    git_repo(tmp_path)
    manager.lock_prompt(PROMPT, tmp_path, announce=False)
    state = tmp_path / ".tokguard"
    old_actions = ["mcp:step:done"] * 20
    (state / "session.json").write_text(json.dumps({"history": old_actions}), encoding="utf-8")
    manager.submit_order(json.dumps(make_order()), tmp_path, announce=False)

    step = json.loads((state / "step.json").read_text(encoding="utf-8"))
    result = manager.check_drift(tmp_path, history=False)

    assert step["history_index"] == len(old_actions)
    assert "stall" not in result["signals"]
    assert "repeated_action" not in result["signals"]


def test_submit_rejects_vague_or_uncheckable_orders(tmp_path):
    manager.lock_prompt(PROMPT, tmp_path)
    vague = make_order()
    vague["objective"] = "Make it better."
    with pytest.raises(ValueError, match="vague"):
        manager.submit_order(json.dumps(vague), tmp_path)
    vague = make_order()
    vague["acceptance_criteria"] = ["Looks good when finished.", "Seems more useful now."]
    with pytest.raises(ValueError, match="checkable"):
        manager.submit_order(json.dumps(vague), tmp_path)


@pytest.mark.parametrize("field,value,match", [
    ("acceptance_criteria", ["command passes: x"], "2-6"),
    ("in_scope", [], "in_scope"),
    ("out_of_scope", [], "out_of_scope"),
    ("steps", [], "3-8"),
    ("risks", ["a", "b", "c", "d"], "at most 3"),
    ("verify_command", "", "verify_command"),
])
def test_schema_validation_errors_are_specific(tmp_path, field, value, match):
    manager.lock_prompt(PROMPT, tmp_path)
    order = make_order()
    order[field] = value
    with pytest.raises(ValueError, match=match):
        manager.submit_order(json.dumps(order), tmp_path)


@pytest.mark.parametrize("name", ["README.md", "notes.txt"])
@pytest.mark.parametrize("baseline", [b"user draft\n", b"", b"\x00\xffuser bytes"])
def test_revert_preserves_preexisting_content(tmp_path, name, baseline):
    git_repo(tmp_path)
    target = tmp_path / name
    target.write_bytes(baseline)
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)
    target.write_bytes(b"agent replacement\n")

    assert name in manager.check_drift(tmp_path, history=False)["outside_scope"]
    assert manager.revert_plan(tmp_path, execute=True) == 0
    assert target.read_bytes() == baseline
    assert manager.check_drift(tmp_path, history=False)["outside_scope"] == []


def test_revert_preserves_preexisting_deletion(tmp_path):
    git_repo(tmp_path)
    target = tmp_path / "README.md"
    target.unlink()
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)
    assert manager.check_drift(tmp_path, history=False)["outside_scope"] == []
    target.write_text("agent recreated file\n", encoding="utf-8")

    assert manager.revert_plan(tmp_path, execute=True) == 0
    assert not target.exists()
    assert manager.check_drift(tmp_path, history=False)["outside_scope"] == []


@pytest.mark.parametrize("tracked", [False, True])
@pytest.mark.parametrize("name", ["draft notes-\u2603.txt", " leading name.txt", "draft 'quoted' [notes].txt"])
def test_revert_preserves_preexisting_quoted_paths(tmp_path, tracked, name):
    git_repo(tmp_path)
    target = tmp_path / name
    if tracked:
        target.write_bytes(b"committed\n")
        subprocess.run(["git", "add", name], cwd=tmp_path, check=True)
        subprocess.run(["git", "commit", "-qm", "add quoted path"], cwd=tmp_path, check=True)
    target.write_bytes(b"user draft\n")
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)
    assert manager.check_drift(tmp_path, history=False)["outside_scope"] == []
    target.write_bytes(b"agent replacement\n")

    assert name in manager.check_drift(tmp_path, history=False)["outside_scope"]
    assert manager.revert_plan(tmp_path, execute=True) == 0
    assert target.read_bytes() == b"user draft\n"
    assert manager.check_drift(tmp_path, history=False)["outside_scope"] == []


def test_current_untracked_snapshot_does_not_decode_backups(tmp_path, monkeypatch):
    git_repo(tmp_path)
    (tmp_path / "notes.txt").write_bytes(b"user draft\n")
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)

    def unexpected_decode(*args, **kwargs):
        pytest.fail("Unchanged files with stored hashes must not decode backup contents")

    monkeypatch.setattr(manager.base64, "b64decode", unexpected_decode)
    assert manager.check_drift(tmp_path, history=False)["outside_scope"] == []


def test_failed_restore_keeps_existing_file_and_cleans_temporary(tmp_path, monkeypatch):
    git_repo(tmp_path)
    target = tmp_path / "README.md"
    target.write_bytes(b"user draft\n")
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)
    target.write_bytes(b"agent replacement\n")

    def failed_replace(*args):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(manager.os, "replace", failed_replace)
    with pytest.raises(OSError, match="simulated replace failure"):
        manager.revert_plan(tmp_path, execute=True)
    assert target.read_bytes() == b"agent replacement\n"
    assert not list(tmp_path.glob(".tokguard-restore-*"))


def test_restore_replaces_symlink_without_overwriting_its_target(tmp_path):
    git_repo(tmp_path)
    target = tmp_path / "README.md"
    target.write_bytes(b"user draft\n")
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)
    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    outside.write_bytes(b"outside content\n")
    target.unlink()
    try:
        target.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"Symlinks unavailable: {exc}")

    assert manager.revert_plan(tmp_path, execute=True) == 0
    assert not target.is_symlink()
    assert target.read_bytes() == b"user draft\n"
    assert outside.read_bytes() == b"outside content\n"


def test_staged_untracked_file_is_hashed_once(tmp_path, monkeypatch):
    git_repo(tmp_path)
    target = tmp_path / "notes.txt"
    target.write_bytes(b"user draft\n")
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)
    subprocess.run(["git", "add", "notes.txt"], cwd=tmp_path, check=True)
    original_hash = manager._file_sha
    reads = []

    def recording_hash(path):
        if path == target:
            reads.append(path)
        return original_hash(path)

    monkeypatch.setattr(manager, "_file_sha", recording_hash)
    assert "notes.txt" in manager.check_drift(tmp_path, history=False)["outside_scope"]
    assert len(reads) == 1


@pytest.mark.parametrize("state", ["unstaged", "staged", "untracked"])
@pytest.mark.parametrize("index_only", [False, True])
def test_revert_restores_original_git_index(tmp_path, state, index_only):
    git_repo(tmp_path)
    name = "notes.txt" if state == "untracked" else "README.md"
    target = tmp_path / name
    target.write_bytes(b"user staged draft\n")
    if state == "staged":
        subprocess.run(["git", "add", name], cwd=tmp_path, check=True)
    target.write_bytes(b"user working draft\n")
    index_before = subprocess.check_output(["git", "ls-files", "--stage", "-z"], cwd=tmp_path)
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)
    target.write_bytes(b"agent replacement\n")
    subprocess.run(["git", "add", name], cwd=tmp_path, check=True)
    if index_only:
        target.write_bytes(b"user working draft\n")

    assert name in manager.check_drift(tmp_path, history=False)["outside_scope"]
    assert manager.revert_plan(tmp_path, execute=True) == 0
    assert target.read_bytes() == b"user working draft\n"
    assert subprocess.check_output(["git", "ls-files", "--stage", "-z"], cwd=tmp_path) == index_before
    assert manager.check_drift(tmp_path, history=False)["outside_scope"] == []


def test_status_handles_rename_and_following_untracked_path(tmp_path):
    git_repo(tmp_path)
    subprocess.run(["git", "mv", "README.md", "renamed notes.md"], cwd=tmp_path, check=True)
    (tmp_path / "another draft.txt").write_bytes(b"draft\n")
    rows = dict((name, code) for code, name in manager._status(tmp_path))
    assert rows["renamed notes.md"] == "R "
    assert rows["another draft.txt"] == "??"
    assert rows["README.md"] == " D"


def test_revert_preserves_preexisting_rename(tmp_path):
    git_repo(tmp_path)
    subprocess.run(["git", "mv", "README.md", "renamed notes.md"], cwd=tmp_path, check=True)
    destination = tmp_path / "renamed notes.md"
    original_content = destination.read_bytes()
    original_index = subprocess.check_output(["git", "ls-files", "--stage", "-z"], cwd=tmp_path)
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)
    destination.write_bytes(b"agent changed destination\n")
    (tmp_path / "README.md").write_bytes(b"agent recreated source\n")

    assert manager.revert_plan(tmp_path, execute=True) == 0
    assert destination.read_bytes() == original_content
    assert not (tmp_path / "README.md").exists()
    assert subprocess.check_output(["git", "ls-files", "--stage", "-z"], cwd=tmp_path) == original_index
    assert manager.check_drift(tmp_path, history=False)["outside_scope"] == []


def test_lock_reuses_hashes_of_backed_up_files(tmp_path, monkeypatch):
    git_repo(tmp_path)
    target = tmp_path / "README.md"
    target.write_bytes(b"user draft\n")
    original_hash = manager._file_sha

    def hash_without_rereading_backup(path):
        if path == target:
            pytest.fail("Dirty content is already in memory for its backup")
        return original_hash(path)

    monkeypatch.setattr(manager, "_file_sha", hash_without_rereading_backup)
    manager.lock_prompt(PROMPT, tmp_path)
    assert manager.read_lock(tmp_path)["baseline_snapshot"]["README.md"] == manager._sha(b"user draft\n")


@pytest.mark.parametrize("tracked", [False, True])
def test_snapshot_streams_large_files(tmp_path, monkeypatch, tracked):
    git_repo(tmp_path)
    target = tmp_path / "blob.bin"
    content = bytes(range(256)) * 1025
    target.write_bytes(content)
    if tracked:
        subprocess.run(["git", "add", "blob.bin"], cwd=tmp_path, check=True)

    def unexpected_read_bytes(*args):
        pytest.fail("Snapshot hashing must not load complete files into memory")

    monkeypatch.setattr(Path, "read_bytes", unexpected_read_bytes)
    snapshot = manager._tracked_snapshot(tmp_path) if tracked else manager._fallback_snapshot(tmp_path)
    assert snapshot["blob.bin"] == manager._sha(content)


@pytest.mark.parametrize("action", ["modify", "delete", "stage"])
def test_preexisting_untracked_changes_are_detected(tmp_path, action):
    git_repo(tmp_path)
    target = tmp_path / "notes.txt"
    target.write_text("user draft\n", encoding="utf-8")
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)
    assert manager.check_drift(tmp_path, history=False)["outside_scope"] == []

    if action == "delete":
        target.unlink()
    else:
        target.write_text("changed draft\n", encoding="utf-8")
        if action == "stage":
            subprocess.run(["git", "add", "notes.txt"], cwd=tmp_path, check=True)

    result = manager.check_drift(tmp_path, history=False)
    assert "notes.txt" in result["outside_scope"]
    assert result["diff_lines"] > 0


def test_untracked_hashes_are_recovered_from_existing_locks(tmp_path, monkeypatch):
    git_repo(tmp_path)
    target = tmp_path / "notes.txt"
    target.write_text("user draft\n", encoding="utf-8")
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)
    old_lock = manager.read_lock(tmp_path)
    old_lock["baseline_snapshot"].pop("notes.txt")
    monkeypatch.setattr(manager, "read_lock", lambda root: old_lock)
    assert manager.check_drift(tmp_path, history=False)["outside_scope"] == []
    target.write_text("changed draft\n", encoding="utf-8")

    assert "notes.txt" in manager.check_drift(tmp_path, history=False)["outside_scope"]


def test_empty_baseline_detects_new_out_of_scope_files(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "_git", lambda root, *args: "")
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)
    assert manager.read_lock(tmp_path)["baseline_snapshot"] == {}
    (tmp_path / "outside.txt").write_text("new content\n", encoding="utf-8")

    result = manager.check_drift(tmp_path, history=False)
    assert "outside.txt" in result["outside_scope"]


def test_dirty_git_baseline_is_recorded(tmp_path):
    git_repo(tmp_path)
    (tmp_path / "README.md").write_text("pre-existing edit\n", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("already untracked\n", encoding="utf-8")
    lock = manager.lock_prompt(PROMPT, tmp_path)
    data = json.loads(lock.read_text(encoding="utf-8"))
    assert "README.md" in data["baseline_dirty"]
    assert "notes.txt" in data["baseline_dirty"]
    assert "notes.txt" in data["baseline_untracked"]
    assert data["baseline_dirty_content"]["README.md"]


def test_non_git_baseline_hashes_repository_files(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("print('hi')\n", encoding="utf-8")
    monkeypatch.setattr(manager, "_git", lambda root, *args: "")
    lock = manager.lock_prompt(PROMPT, tmp_path)
    data = json.loads(lock.read_text(encoding="utf-8"))
    assert "src/main.py" in data["baseline_snapshot"]
    assert ".tokguard/task.lock.json" not in data["baseline_snapshot"]


def test_planning_fallback_snapshot_prunes_generated_directories(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("print('hi')\n", encoding="utf-8")
    generated = tmp_path / "node_modules" / "large-package" / "dist"
    generated.mkdir(parents=True)
    (generated / "bundle.js").write_text("generated\n", encoding="utf-8")

    visited = []
    original_walk = manager.os.walk

    def recording_walk(*args, **kwargs):
        for directory, dirs, files in original_walk(*args, **kwargs):
            visited.append(Path(directory).relative_to(tmp_path).as_posix())
            yield directory, dirs, files

    monkeypatch.setattr(manager.os, "walk", recording_walk)
    snapshot = manager._fallback_snapshot(tmp_path)

    assert "src/main.py" in snapshot
    assert not any(name.startswith("node_modules") for name in snapshot)
    assert not any(name.startswith("node_modules") for name in visited)


def test_ambiguous_prompt_requires_explicit_assumptions(tmp_path):
    manager.lock_prompt("Fix it.", tmp_path)
    order = make_order()
    order["objective"] = "Fix it."
    with pytest.raises(ValueError, match="assumptions"):
        manager.submit_order(json.dumps(order), tmp_path)
    order["assumptions"] = ["The request refers to the current repository's main package."]
    assert manager.submit_order(json.dumps(order), tmp_path).exists()


def test_out_of_scope_change_scores_major_signal_and_level(tmp_path):
    prepared_repo(tmp_path)
    (tmp_path / "outside.py").write_text("print('scope creep')\n", encoding="utf-8")
    result = manager.check_drift(tmp_path, history=False)
    assert result["outside_scope"] == ["outside.py"]
    assert result["signals"]["outside_scope"]["points"] >= 30
    assert result["level"] == "MINOR DRIFT"
    assert "outside.py" in result["reasons"][0]


def test_expected_step_file_is_in_scope_when_scope_text_is_not_a_glob(tmp_path):
    order = make_order()
    order["in_scope"] = ["the files explicitly named in the implementation steps"]
    order["steps"][1]["expected"] = "src/authorized.py updated"
    prepared_repo(tmp_path, order)
    target = tmp_path / "src" / "authorized.py"
    target.parent.mkdir()
    target.write_text("print('authorized')\n", encoding="utf-8")

    result = manager.check_drift(tmp_path, history=False)

    assert result["outside_scope"] == []
    assert "outside_scope" not in result["signals"]


def test_protected_paths_and_file_and_diff_limits_score(tmp_path):
    order = make_order()
    order["max_files_changed"] = 1
    order["max_diff_lines"] = 2
    prepared_repo(tmp_path, order)
    (tmp_path / "package.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / "another.py").write_text("\n".join("x = 1" for _ in range(8)), encoding="utf-8")
    result = manager.check_drift(tmp_path, history=False)
    assert result["signals"]["protected_paths"]["files"] == ["package.json"]
    assert "file_limit" in result["signals"]
    assert "diff_limit" in result["signals"]
    assert result["level"] == "OFF TRACK"


def test_test_edits_are_flagged_only_when_unrequested(tmp_path):
    prepared_repo(tmp_path)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_extra.py").write_text("def test_extra(): pass\n", encoding="utf-8")
    result = manager.check_drift(tmp_path, history=False)
    assert result["signals"]["test_edits"]["files"] == ["tests/test_extra.py"]
    order = json.loads((tmp_path / ".tokguard" / "task.json").read_text())
    order["steps"][0]["text"] = "Add tests for the request"
    (tmp_path / ".tokguard" / "task.json").write_text(json.dumps(order), encoding="utf-8")
    result = manager.check_drift(tmp_path, history=False)
    assert "test_edits" not in result["signals"]


def test_comment_only_hunks_and_deleted_files_are_detected(tmp_path):
    prepared_repo(tmp_path)
    (tmp_path / "tg" / "core.py").write_text("VALUE = 1\n# updated note\n", encoding="utf-8")
    result = manager.check_drift(tmp_path, history=False)
    assert result["formatting_only"] == ["tg/core.py"]
    (tmp_path / "tg" / "core.py").unlink()
    result = manager.check_drift(tmp_path, history=False)
    assert "tg/core.py" in result["deleted"]
    assert "deleted_files" in result["signals"]


def test_stall_repeat_step_order_and_scope_add_signals(tmp_path):
    prepared_repo(tmp_path)
    state = tmp_path / ".tokguard"
    (state / "session.json").write_text(json.dumps({"history": ["read:tg/core.py:1-20"] * 12}), encoding="utf-8")
    (state / "step.json").write_text(json.dumps({"done": ["two"], "history_index": 0}), encoding="utf-8")
    result = manager.check_drift(tmp_path, history=False)
    assert {"stall", "repeated_action", "step_order"} <= set(result["signals"])
    with pytest.raises(ValueError, match="reason"):
        manager.scope_add("extra/", "", tmp_path)
    manager.scope_add("extra/", "A required generated output belongs to this task.", tmp_path)
    result = manager.check_drift(tmp_path, history=False)
    assert "scope_additions" in result["signals"]
    assert "extra/" in json.loads((state / "task.json").read_text())["in_scope"]


def test_unrelated_recent_read_is_reported_without_file_drift(tmp_path):
    prepared_repo(tmp_path)
    (tmp_path / ".tokguard" / "session.json").write_text(
        json.dumps({"history": ["read:docs/irrelevant.py:1-20"]}), encoding="utf-8"
    )
    result = manager.check_drift(tmp_path, history=False)
    assert "unrelated_activity" in result["signals"]
    assert result["changed"] == []


def test_steps_complete_in_order_and_step_add_requires_reason(tmp_path):
    prepared_repo(tmp_path)
    with pytest.raises(ValueError, match="in order"):
        manager.step_done("two", tmp_path)
    manager.step_done("one", tmp_path, note="lock verified")
    with pytest.raises(ValueError, match="reason"):
        manager.add_step("Review generated docs", "", tmp_path)
    manager.add_step("Review generated docs", "The docs need a final explicit review.", tmp_path)
    order = json.loads((tmp_path / ".tokguard" / "task.json").read_text())
    assert order["steps"][-1]["id"] == "s4"
    assert "Review generated docs" in (tmp_path / ".tokguard" / "task.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("staged", [False, True])
def test_revert_removes_created_files_and_preserves_existing_untracked(tmp_path, staged):
    git_repo(tmp_path)
    existing = tmp_path / "user draft.txt"
    existing.write_bytes(b"pre-existing draft\n")
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)
    target = tmp_path / "new 'quoted' [notes].txt"
    target.write_bytes(b"created after baseline\n")
    if staged:
        subprocess.run(["git", "add", target.name], cwd=tmp_path, check=True)
    original_index = subprocess.check_output(["git", "ls-files", "--stage", "-z"], cwd=tmp_path)

    assert manager.revert_plan(tmp_path, execute=False) == 0
    assert target.exists()
    assert subprocess.check_output(["git", "ls-files", "--stage", "-z"], cwd=tmp_path) == original_index
    assert manager.revert_plan(tmp_path, execute=True) == 0
    assert not target.exists()
    assert existing.read_bytes() == b"pre-existing draft\n"
    assert subprocess.run(["git", "ls-files", "--error-unmatch", "--", target.name], cwd=tmp_path, capture_output=True).returncode != 0
    assert manager.check_drift(tmp_path, history=False)["outside_scope"] == []


def test_revert_removes_created_files_without_git(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "_git", lambda root, *args: "")
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)
    target = tmp_path / "new file.txt"
    target.write_bytes(b"created after baseline\n")

    assert manager.revert_plan(tmp_path, execute=True) == 0
    assert not target.exists()


def test_revert_removes_new_index_entry_with_missing_working_file(tmp_path):
    prepared_repo(tmp_path)
    target = tmp_path / "new [staged] file.txt"
    target.write_bytes(b"staged agent content\n")
    subprocess.run(["git", "--literal-pathspecs", "add", "--", target.name], cwd=tmp_path, check=True)
    target.unlink()

    assert target.name in manager.check_drift(tmp_path, history=False)["outside_scope"]
    assert manager.revert_plan(tmp_path, execute=True) == 0
    assert subprocess.run(["git", "--literal-pathspecs", "ls-files", "--error-unmatch", "--", target.name],
                          cwd=tmp_path, capture_output=True).returncode != 0
    assert manager.check_drift(tmp_path, history=False)["outside_scope"] == []

@pytest.mark.parametrize("staged", [False, True])
def test_revert_removes_created_files_and_preserves_existing_untracked(tmp_path, staged):
    git_repo(tmp_path)
    existing = tmp_path / "user draft.txt"
    existing.write_bytes(b"pre-existing draft\n")
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)
    target = tmp_path / "new 'quoted' [notes].txt"
    target.write_bytes(b"created after baseline\n")
    if staged:
        subprocess.run(["git", "add", target.name], cwd=tmp_path, check=True)
    original_index = subprocess.check_output(["git", "ls-files", "--stage", "-z"], cwd=tmp_path)

    assert manager.revert_plan(tmp_path, execute=False) == 0
    assert target.exists()
    assert subprocess.check_output(["git", "ls-files", "--stage", "-z"], cwd=tmp_path) == original_index
    assert manager.revert_plan(tmp_path, execute=True) == 0
    assert not target.exists()
    assert existing.read_bytes() == b"pre-existing draft\n"
    assert subprocess.run(["git", "ls-files", "--error-unmatch", "--", target.name], cwd=tmp_path, capture_output=True).returncode != 0
    assert manager.check_drift(tmp_path, history=False)["outside_scope"] == []


def test_revert_removes_created_files_without_git(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "_git", lambda root, *args: "")
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)
    target = tmp_path / "new file.txt"
    target.write_bytes(b"created after baseline\n")

    assert manager.revert_plan(tmp_path, execute=True) == 0
    assert not target.exists()


def test_revert_removes_new_index_entry_with_missing_working_file(tmp_path):
    prepared_repo(tmp_path)
    target = tmp_path / "new [staged] file.txt"
    target.write_bytes(b"staged agent content\n")
    subprocess.run(["git", "--literal-pathspecs", "add", "--", target.name], cwd=tmp_path, check=True)
    target.unlink()

    assert target.name in manager.check_drift(tmp_path, history=False)["outside_scope"]
    assert manager.revert_plan(tmp_path, execute=True) == 0
    assert subprocess.run(["git", "--literal-pathspecs", "ls-files", "--error-unmatch", "--", target.name],
                          cwd=tmp_path, capture_output=True).returncode != 0
    assert manager.check_drift(tmp_path, history=False)["outside_scope"] == []


def test_revert_does_not_build_detailed_diffs_and_loads_lock_once(tmp_path, monkeypatch):
    prepared_repo(tmp_path)
    original_content = (tmp_path / "README.md").read_bytes()
    (tmp_path / "README.md").write_bytes(b"agent change\n")
    original_read = manager.read_lock
    lock_reads = []

    def recording_read(root):
        lock_reads.append(root)
        return original_read(root)

    def unexpected_diff(*args, **kwargs):
        pytest.fail("Rollback only needs paths and hashes, not complete text diffs")

    monkeypatch.setattr(manager, "read_lock", recording_read)
    monkeypatch.setattr(manager, "_diff_summary", unexpected_diff)
    assert manager.revert_plan(tmp_path, execute=True) == 0
    assert (tmp_path / "README.md").read_bytes() == original_content
    assert len(lock_reads) == 1


@pytest.mark.parametrize("minor,level,code", [(10, "MINOR DRIFT", 1), (20, "ON TRACK", 0)])

@pytest.mark.parametrize("minor,level,code", [(10, "MINOR DRIFT", 1), (20, "ON TRACK", 0)])
def test_verify_honors_custom_drift_threshold(tmp_path, capsys, minor, level, code):
    order = make_order()
    order["verify_command"] = "git --version"
    order["acceptance_criteria"] = ["file exists: README.md", "file exists: tg/core.py"]
    order["max_diff_lines"] = 1
    prepared_repo(tmp_path, order)
    for step in order["steps"]:
        manager.step_done(step["id"], tmp_path)
    (tmp_path / ".tokguard" / "config.json").write_text(
        json.dumps({"drift_thresholds": {"minor": minor, "major": 46, "off": 71}}), encoding="utf-8")
    (tmp_path / "tg" / "core.py").write_text("VALUE = 10\nOTHER = 20\n", encoding="utf-8")
    drift = manager.check_drift(tmp_path, history=False)
    assert drift["score"] == 15
    assert drift["level"] == level

    assert manager.verify(tmp_path) == code
    assert f"{'PASS' if code == 0 else 'FAIL'} drift: 15 {level}" in capsys.readouterr().out

@pytest.mark.parametrize("minor,level,code", [(10, "MINOR DRIFT", 1), (20, "ON TRACK", 0)])
def test_verify_honors_custom_drift_threshold(tmp_path, capsys, minor, level, code):
    order = make_order()
    order["verify_command"] = "git --version"
    order["acceptance_criteria"] = ["file exists: README.md", "file exists: tg/core.py"]
    order["max_diff_lines"] = 1
    prepared_repo(tmp_path, order)
    for step in order["steps"]:
        manager.step_done(step["id"], tmp_path)
    (tmp_path / ".tokguard" / "config.json").write_text(
        json.dumps({"drift_thresholds": {"minor": minor, "major": 46, "off": 71}}), encoding="utf-8")
    (tmp_path / "tg" / "core.py").write_text("VALUE = 10\nOTHER = 20\n", encoding="utf-8")
    drift = manager.check_drift(tmp_path, history=False)
    assert drift["score"] == 15
    assert drift["level"] == level

    assert manager.verify(tmp_path) == code
    assert f"{'PASS' if code == 0 else 'FAIL'} drift: 15 {level}" in capsys.readouterr().out


def test_missing_skip_worktree_file_is_not_a_new_index_entry(tmp_path):
    git_repo(tmp_path)
    subprocess.run(["git", "update-index", "--skip-worktree", "README.md"], cwd=tmp_path, check=True)
    (tmp_path / "README.md").unlink()
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)

    assert manager.check_drift(tmp_path, history=False)["outside_scope"] == []
    assert manager.revert_plan(tmp_path, execute=True) == 0
    assert not (tmp_path / "README.md").exists()

@pytest.mark.parametrize("minor,level,code", [(10, "MINOR DRIFT", 1), (20, "ON TRACK", 0)])
def test_verify_honors_custom_drift_threshold(tmp_path, capsys, minor, level, code):
    order = make_order()
    order["verify_command"] = "git --version"
    order["acceptance_criteria"] = ["file exists: README.md", "file exists: tg/core.py"]
    order["max_diff_lines"] = 1
    prepared_repo(tmp_path, order)
    for step in order["steps"]:
        manager.step_done(step["id"], tmp_path)
    (tmp_path / ".tokguard" / "config.json").write_text(
        json.dumps({"drift_thresholds": {"minor": minor, "major": 46, "off": 71}}), encoding="utf-8")
    (tmp_path / "tg" / "core.py").write_text("VALUE = 10\nOTHER = 20\n", encoding="utf-8")
    drift = manager.check_drift(tmp_path, history=False)
    assert drift["score"] == 15
    assert drift["level"] == level

    assert manager.verify(tmp_path) == code
    assert f"{'PASS' if code == 0 else 'FAIL'} drift: 15 {level}" in capsys.readouterr().out


def test_missing_skip_worktree_file_is_not_a_new_index_entry(tmp_path):
    git_repo(tmp_path)
    subprocess.run(["git", "update-index", "--skip-worktree", "README.md"], cwd=tmp_path, check=True)
    (tmp_path / "README.md").unlink()
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)

    assert manager.check_drift(tmp_path, history=False)["outside_scope"] == []
    assert manager.revert_plan(tmp_path, execute=True) == 0
    assert not (tmp_path / "README.md").exists()


def test_removing_created_file_refuses_directory(tmp_path):
    directory = tmp_path / "new directory"
    directory.mkdir()
    nested = directory / "keep.txt"
    nested.write_bytes(b"must survive\n")

    with pytest.raises(ValueError, match="recursively"):
        manager._remove_created_file(tmp_path, directory.name, False)
    assert nested.read_bytes() == b"must survive\n"

@pytest.mark.parametrize("minor,level,code", [(10, "MINOR DRIFT", 1), (20, "ON TRACK", 0)])
def test_verify_honors_custom_drift_threshold(tmp_path, capsys, minor, level, code):
    order = make_order()
    order["verify_command"] = "git --version"
    order["acceptance_criteria"] = ["file exists: README.md", "file exists: tg/core.py"]
    order["max_diff_lines"] = 1
    prepared_repo(tmp_path, order)
    for step in order["steps"]:
        manager.step_done(step["id"], tmp_path)
    (tmp_path / ".tokguard" / "config.json").write_text(
        json.dumps({"drift_thresholds": {"minor": minor, "major": 46, "off": 71}}), encoding="utf-8")
    (tmp_path / "tg" / "core.py").write_text("VALUE = 10\nOTHER = 20\n", encoding="utf-8")
    drift = manager.check_drift(tmp_path, history=False)
    assert drift["score"] == 15
    assert drift["level"] == level

    assert manager.verify(tmp_path) == code
    assert f"{'PASS' if code == 0 else 'FAIL'} drift: 15 {level}" in capsys.readouterr().out


def test_missing_skip_worktree_file_is_not_a_new_index_entry(tmp_path):
    git_repo(tmp_path)
    subprocess.run(["git", "update-index", "--skip-worktree", "README.md"], cwd=tmp_path, check=True)
    (tmp_path / "README.md").unlink()
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)

    assert manager.check_drift(tmp_path, history=False)["outside_scope"] == []
    assert manager.revert_plan(tmp_path, execute=True) == 0
    assert not (tmp_path / "README.md").exists()


def test_removing_created_file_refuses_directory(tmp_path):
    directory = tmp_path / "new directory"
    directory.mkdir()
    nested = directory / "keep.txt"
    nested.write_bytes(b"must survive\n")

    with pytest.raises(ValueError, match="recursively"):
        manager._remove_created_file(tmp_path, directory.name, False)
    assert nested.read_bytes() == b"must survive\n"


def test_removing_created_file_refuses_outside_root(tmp_path):
    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    outside.write_bytes(b"must survive\n")

    with pytest.raises(ValueError, match="outside the repository"):
        manager._remove_created_file(tmp_path, f"../{outside.name}", False)
    assert outside.read_bytes() == b"must survive\n"

@pytest.mark.parametrize("minor,level,code", [(10, "MINOR DRIFT", 1), (20, "ON TRACK", 0)])
def test_verify_honors_custom_drift_threshold(tmp_path, capsys, minor, level, code):
    order = make_order()
    order["verify_command"] = "git --version"
    order["acceptance_criteria"] = ["file exists: README.md", "file exists: tg/core.py"]
    order["max_diff_lines"] = 1
    prepared_repo(tmp_path, order)
    for step in order["steps"]:
        manager.step_done(step["id"], tmp_path)
    (tmp_path / ".tokguard" / "config.json").write_text(
        json.dumps({"drift_thresholds": {"minor": minor, "major": 46, "off": 71}}), encoding="utf-8")
    (tmp_path / "tg" / "core.py").write_text("VALUE = 10\nOTHER = 20\n", encoding="utf-8")
    drift = manager.check_drift(tmp_path, history=False)
    assert drift["score"] == 15
    assert drift["level"] == level

    assert manager.verify(tmp_path) == code
    assert f"{'PASS' if code == 0 else 'FAIL'} drift: 15 {level}" in capsys.readouterr().out


def test_missing_skip_worktree_file_is_not_a_new_index_entry(tmp_path):
    git_repo(tmp_path)
    subprocess.run(["git", "update-index", "--skip-worktree", "README.md"], cwd=tmp_path, check=True)
    (tmp_path / "README.md").unlink()
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)

    assert manager.check_drift(tmp_path, history=False)["outside_scope"] == []
    assert manager.revert_plan(tmp_path, execute=True) == 0
    assert not (tmp_path / "README.md").exists()


def test_removing_created_file_refuses_directory(tmp_path):
    directory = tmp_path / "new directory"
    directory.mkdir()
    nested = directory / "keep.txt"
    nested.write_bytes(b"must survive\n")

    with pytest.raises(ValueError, match="recursively"):
        manager._remove_created_file(tmp_path, directory.name, False)
    assert nested.read_bytes() == b"must survive\n"


def test_removing_created_file_refuses_outside_root(tmp_path):
    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    outside.write_bytes(b"must survive\n")

    with pytest.raises(ValueError, match="outside the repository"):
        manager._remove_created_file(tmp_path, f"../{outside.name}", False)
    assert outside.read_bytes() == b"must survive\n"


def test_revert_checkout_treats_brackets_as_literal_filename(tmp_path):
    git_repo(tmp_path)
    literal = tmp_path / "draft [1].txt"
    matching = tmp_path / "draft 1.txt"
    literal.write_bytes(b"original literal\n")
    matching.write_bytes(b"original match\n")
    subprocess.run(["git", "add", "--all"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "add filename fixtures"], cwd=tmp_path, check=True)
    literal_before, matching_before = literal.read_bytes(), matching.read_bytes()
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)
    literal.write_bytes(b"agent change\n")

    assert manager.revert_plan(tmp_path, execute=True) == 0
    assert literal.read_bytes() == literal_before
    assert matching.read_bytes() == matching_before

@pytest.mark.parametrize("minor,level,code", [(10, "MINOR DRIFT", 1), (20, "ON TRACK", 0)])
def test_verify_honors_custom_drift_threshold(tmp_path, capsys, minor, level, code):
    order = make_order()
    order["verify_command"] = "git --version"
    order["acceptance_criteria"] = ["file exists: README.md", "file exists: tg/core.py"]
    order["max_diff_lines"] = 1
    prepared_repo(tmp_path, order)
    for step in order["steps"]:
        manager.step_done(step["id"], tmp_path)
    (tmp_path / ".tokguard" / "config.json").write_text(
        json.dumps({"drift_thresholds": {"minor": minor, "major": 46, "off": 71}}), encoding="utf-8")
    (tmp_path / "tg" / "core.py").write_text("VALUE = 10\nOTHER = 20\n", encoding="utf-8")
    drift = manager.check_drift(tmp_path, history=False)
    assert drift["score"] == 15
    assert drift["level"] == level

    assert manager.verify(tmp_path) == code
    assert f"{'PASS' if code == 0 else 'FAIL'} drift: 15 {level}" in capsys.readouterr().out


def test_missing_skip_worktree_file_is_not_a_new_index_entry(tmp_path):
    git_repo(tmp_path)
    subprocess.run(["git", "update-index", "--skip-worktree", "README.md"], cwd=tmp_path, check=True)
    (tmp_path / "README.md").unlink()
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)

    assert manager.check_drift(tmp_path, history=False)["outside_scope"] == []
    assert manager.revert_plan(tmp_path, execute=True) == 0
    assert not (tmp_path / "README.md").exists()


def test_removing_created_file_refuses_directory(tmp_path):
    directory = tmp_path / "new directory"
    directory.mkdir()
    nested = directory / "keep.txt"
    nested.write_bytes(b"must survive\n")

    with pytest.raises(ValueError, match="recursively"):
        manager._remove_created_file(tmp_path, directory.name, False)
    assert nested.read_bytes() == b"must survive\n"


def test_removing_created_file_refuses_outside_root(tmp_path):
    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    outside.write_bytes(b"must survive\n")

    with pytest.raises(ValueError, match="outside the repository"):
        manager._remove_created_file(tmp_path, f"../{outside.name}", False)
    assert outside.read_bytes() == b"must survive\n"


def test_revert_checkout_treats_brackets_as_literal_filename(tmp_path):
    git_repo(tmp_path)
    literal = tmp_path / "draft [1].txt"
    matching = tmp_path / "draft 1.txt"
    literal.write_bytes(b"original literal\n")
    matching.write_bytes(b"original match\n")
    subprocess.run(["git", "add", "--all"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "add filename fixtures"], cwd=tmp_path, check=True)
    literal_before, matching_before = literal.read_bytes(), matching.read_bytes()
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)
    literal.write_bytes(b"agent change\n")

    assert manager.revert_plan(tmp_path, execute=True) == 0
    assert literal.read_bytes() == literal_before
    assert matching.read_bytes() == matching_before


def test_revert_does_not_ignore_git_checkout_failure(tmp_path, monkeypatch):
    prepared_repo(tmp_path)
    target = tmp_path / "README.md"
    target.write_bytes(b"agent change\n")
    original_run = manager.subprocess.run

    def failed_checkout(args, **kwargs):
        if "checkout" in args:
            if kwargs.get("check"):
                raise subprocess.CalledProcessError(1, args)
            return subprocess.CompletedProcess(args, 1)
        return original_run(args, **kwargs)

    monkeypatch.setattr(manager.subprocess, "run", failed_checkout)
    with pytest.raises(subprocess.CalledProcessError):
        manager.revert_plan(tmp_path, execute=True)
    assert target.read_bytes() == b"agent change\n"

@pytest.mark.parametrize("minor,level,code", [(10, "MINOR DRIFT", 1), (20, "ON TRACK", 0)])
def test_verify_honors_custom_drift_threshold(tmp_path, capsys, minor, level, code):
    order = make_order()
    order["verify_command"] = "git --version"
    order["acceptance_criteria"] = ["file exists: README.md", "file exists: tg/core.py"]
    order["max_diff_lines"] = 1
    prepared_repo(tmp_path, order)
    for step in order["steps"]:
        manager.step_done(step["id"], tmp_path)
    (tmp_path / ".tokguard" / "config.json").write_text(
        json.dumps({"drift_thresholds": {"minor": minor, "major": 46, "off": 71}}), encoding="utf-8")
    (tmp_path / "tg" / "core.py").write_text("VALUE = 10\nOTHER = 20\n", encoding="utf-8")
    drift = manager.check_drift(tmp_path, history=False)
    assert drift["score"] == 15
    assert drift["level"] == level

    assert manager.verify(tmp_path) == code
    assert f"{'PASS' if code == 0 else 'FAIL'} drift: 15 {level}" in capsys.readouterr().out


def test_missing_skip_worktree_file_is_not_a_new_index_entry(tmp_path):
    git_repo(tmp_path)
    subprocess.run(["git", "update-index", "--skip-worktree", "README.md"], cwd=tmp_path, check=True)
    (tmp_path / "README.md").unlink()
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)

    assert manager.check_drift(tmp_path, history=False)["outside_scope"] == []
    assert manager.revert_plan(tmp_path, execute=True) == 0
    assert not (tmp_path / "README.md").exists()


def test_removing_created_file_refuses_directory(tmp_path):
    directory = tmp_path / "new directory"
    directory.mkdir()
    nested = directory / "keep.txt"
    nested.write_bytes(b"must survive\n")

    with pytest.raises(ValueError, match="recursively"):
        manager._remove_created_file(tmp_path, directory.name, False)
    assert nested.read_bytes() == b"must survive\n"


def test_removing_created_file_refuses_outside_root(tmp_path):
    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    outside.write_bytes(b"must survive\n")

    with pytest.raises(ValueError, match="outside the repository"):
        manager._remove_created_file(tmp_path, f"../{outside.name}", False)
    assert outside.read_bytes() == b"must survive\n"


def test_revert_checkout_treats_brackets_as_literal_filename(tmp_path):
    git_repo(tmp_path)
    literal = tmp_path / "draft [1].txt"
    matching = tmp_path / "draft 1.txt"
    literal.write_bytes(b"original literal\n")
    matching.write_bytes(b"original match\n")
    subprocess.run(["git", "add", "--all"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "add filename fixtures"], cwd=tmp_path, check=True)
    literal_before, matching_before = literal.read_bytes(), matching.read_bytes()
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)
    literal.write_bytes(b"agent change\n")

    assert manager.revert_plan(tmp_path, execute=True) == 0
    assert literal.read_bytes() == literal_before
    assert matching.read_bytes() == matching_before


def test_revert_does_not_ignore_git_checkout_failure(tmp_path, monkeypatch):
    prepared_repo(tmp_path)
    target = tmp_path / "README.md"
    target.write_bytes(b"agent change\n")
    original_run = manager.subprocess.run

    def failed_checkout(args, **kwargs):
        if "checkout" in args:
            if kwargs.get("check"):
                raise subprocess.CalledProcessError(1, args)
            return subprocess.CompletedProcess(args, 1)
        return original_run(args, **kwargs)

    monkeypatch.setattr(manager.subprocess, "run", failed_checkout)
    with pytest.raises(subprocess.CalledProcessError):
        manager.revert_plan(tmp_path, execute=True)
    assert target.read_bytes() == b"agent change\n"


def test_revert_reports_remaining_out_of_scope_files(tmp_path, monkeypatch, capsys):
    prepared_repo(tmp_path)
    (tmp_path / "README.md").write_bytes(b"agent change\n")
    original_run = manager.subprocess.run

    def checkout_without_restoring(args, **kwargs):
        if "checkout" in args:
            return subprocess.CompletedProcess(args, 0)
        return original_run(args, **kwargs)

    monkeypatch.setattr(manager.subprocess, "run", checkout_without_restoring)
    monkeypatch.setattr(manager, "_restore_bytes", lambda *args: None)

    assert manager.revert_plan(tmp_path, execute=True) != 0
    assert "FAIL" in capsys.readouterr().out


@pytest.mark.parametrize("original", [b"baseline\n", b"baseline\r\n"])
def test_revert_preserves_clean_file_line_endings(tmp_path, original):
    git_repo(tmp_path)
    target = tmp_path / "README.md"
    subprocess.run(["git", "config", "core.autocrlf", "false"], cwd=tmp_path, check=True)
    target.write_bytes(b"baseline\n")
    subprocess.run(["git", "add", "README.md"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "--allow-empty", "-qm", "canonical LF baseline"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "core.autocrlf", "true"], cwd=tmp_path, check=True)
    target.write_bytes(original)
    subprocess.run(["git", "add", "README.md"], cwd=tmp_path, check=True)
    manager.lock_prompt(PROMPT, tmp_path)
    manager.submit_order(json.dumps(make_order()), tmp_path)
    assert "README.md" not in manager.read_lock(tmp_path)["baseline_dirty"]
    target.write_bytes(b"agent change\n")

    assert manager.revert_plan(tmp_path, execute=True) == 0
    assert target.read_bytes() == original
    assert manager.check_drift(tmp_path, history=False)["outside_scope"] == []

def test_verify_runs_commands_and_checks_file_state(tmp_path, capsys):
    order = make_order()
    order["verify_command"] = "python --version"
    order["acceptance_criteria"] = [
        "command passes: python --version",
        "file exists: tg/core.py",
        "file contains: README.md: baseline",
        "line count <=: README.md: 1",
    ]
    prepared_repo(tmp_path, order)
    for step in order["steps"]:
        manager.step_done(step["id"], tmp_path)
    assert manager.verify(tmp_path) == 0
    output = capsys.readouterr().out
    assert output.count("PASS criterion:") == len(order["acceptance_criteria"])
    assert "PASS drift: 0 ON TRACK" in output


def test_checkpoint_runs_every_configured_call_and_appends_status(tmp_path):
    from tg.budget import get_status_line, record_action

    prepared_repo(tmp_path)
    state = tmp_path / ".tokguard"
    (state / "config.json").write_text(json.dumps({"check_every_n_calls": 2}), encoding="utf-8")
    record_action("read:tg/core.py:1-10", "small", root=tmp_path)
    assert not (state / "drift.json").exists()
    record_action("read:tg/core.py:1-10", "small", root=tmp_path)
    history = json.loads((state / "drift.json").read_text(encoding="utf-8"))
    assert len(history) == 1
    assert "drift 0 OK" in get_status_line(tmp_path)
    assert "step 0/3" in get_status_line(tmp_path)


def test_run_after_file_edit_triggers_immediate_checkpoint(tmp_path):
    from tg.budget import record_action

    prepared_repo(tmp_path)
    changed = tmp_path / "tg" / "core.py"
    changed.write_text("VALUE = 2\n# baseline note\n", encoding="utf-8")
    record_action("cmd:python --version", "Python 3", root=tmp_path)
    history = json.loads((tmp_path / ".tokguard" / "drift.json").read_text(encoding="utf-8"))
    assert len(history) == 1


def test_off_track_blocks_tools_but_allows_recovery_and_override(tmp_path):
    from tg.budget import check_guard

    order = make_order()
    order["max_files_changed"] = 1
    prepared_repo(tmp_path, order)
    for name in ("one.py", "two.py", "three.py"):
        (tmp_path / name).write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "package.json").write_text("{}\n", encoding="utf-8")
    blocked, message = check_guard("mcp:map", root=tmp_path)
    assert blocked is False
    assert "STOP." in message
    assert check_guard("mcp:check", root=tmp_path)[0] is True
    assert check_guard("mcp:revert-plan", root=tmp_path)[0] is True
    assert check_guard("mcp:map", override=True, root=tmp_path)[0] is True


def test_handoff_includes_locked_prompt_order_steps_drift_and_scope(tmp_path):
    from tg.budget import generate_handoff

    prepared_repo(tmp_path)
    manager.step_done("one", tmp_path, note="schema passed")
    state = tmp_path / ".tokguard"
    (state / "drift.json").write_text(json.dumps([{"score": 0}, {"score": 4}]), encoding="utf-8")
    manager.scope_add("generated/", "The requested output requires a generated directory.", tmp_path)
    handoff = generate_handoff("Resume manager feature", root=tmp_path)
    text = handoff.read_text(encoding="utf-8")
    assert PROMPT in text
    assert make_order()["objective"] in text
    assert "Steps: one/3 done" in text
    assert "Drift scores: 0, 4" in text
    assert "generated/" in text
