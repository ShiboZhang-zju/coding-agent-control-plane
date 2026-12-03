"""Phase 0 regression tests for the five P0 architecture/correctness fixes.

Covers:
1. Handoff `git merge` commands included in CodeBuddy minimal permission profile;
2. Worktree-isolated tasks do not falsely fail on concurrent sibling repo edits,
   while still rejecting main-checkout worktree escapes and non-isolated sibling edits;
3. `git_branch` assertion kind unified across `ld.decision`, `ld.tools`, and `ld.model`;
4. CJK 2-gram tokenization fixes Chinese relevance scoring in `context_builder` and `ld.chat`;
5. Cross-platform three-state `_probe_pid_alive` / `CodeBuddyAdapter.pid_alive`.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from adapters.base import ArtifactAssertion, DispatchPolicy, TaskSnapshot, TaskState, Verdict  # noqa: E402
from adapters.codebuddy import permissions  # noqa: E402
from adapters.codebuddy.adapter import CodeBuddyAdapter, _pid_alive, _probe_pid_alive  # noqa: E402
from controlplane import context_builder  # noqa: E402
from controlplane.plane import ControlPlane  # noqa: E402
from controlplane.project_context import ProjectContextStore  # noqa: E402
from controlplane.store import TaskStore  # noqa: E402
from controlplane.verify import capture_baseline  # noqa: E402
from ld import chat as ld_chat  # noqa: E402
from ld.decision import LDDecision, _ASSERTION_KINDS as DECISION_ASSERTION_KINDS, decision_schema  # noqa: E402
from ld.model import _SYSTEM_PROMPT  # noqa: E402
from ld.tools import _ASSERTION_KINDS as TOOLS_ASSERTION_KINDS, _assertions as normalize_tool_assertions  # noqa: E402


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True, capture_output=True, text=True, timeout=60,
    )


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "p0@example.invalid")
    _git(path, "config", "user.name", "P0")
    (path / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "seed")
    return path


class _StubAdapter:
    name = "p0-stub"

    def collect_artifacts(self, _task_id):
        return []


# --------------------------------------------------------------------------- #
# P0-1: git merge in CodeBuddy minimal permission profile
# --------------------------------------------------------------------------- #
def test_p0_1_minimal_permissions_allow_git_merge_on_both_shells():
    allow = set(permissions.ALLOW_RULES)
    deny = set(permissions.DENY_RULES)
    assert "Bash(git merge:*)" in allow
    assert "PowerShell(git merge:*)" in allow
    assert "Bash(git merge:*)" not in deny
    assert "PowerShell(git merge:*)" not in deny


# --------------------------------------------------------------------------- #
# P0-2: concurrent sibling edits must not falsely reject worktree tasks
# --------------------------------------------------------------------------- #
def test_p0_2_worktree_task_ignores_concurrent_sibling_change_but_catches_escape(
        tmp_path: Path):
    parent = tmp_path / "repos"
    repo_a = _init_repo(parent / "repo-a")
    repo_b = _init_repo(parent / "repo-b")
    wt = repo_a / ".codebuddy" / "worktrees" / "wt-a"
    _git(repo_a, "worktree", "add", "-q", "-b", "wt-a", str(wt))

    store = TaskStore(tmp_path / "ledger.db")
    try:
        plane = ControlPlane(_StubAdapter(), store, policy=DispatchPolicy())
        assertions = [ArtifactAssertion("file_exists", "out.txt")]
        task = plane.enqueue("produce out.txt", str(repo_a), assertions=assertions)
        task_id = task["task_id"]
        store.update(task_id, baseline=capture_baseline(str(repo_a), assertions))

        # Task produces its declared file inside the isolated worktree.
        (wt / "out.txt").write_text("ok\n", encoding="utf-8")
        # Meanwhile, a concurrent task legitimately modifies sibling repo-b.
        (repo_b / "other.txt").write_text("concurrent work\n", encoding="utf-8")

        snap = TaskSnapshot(
            task_id=task_id, worker_job_id="job-1", state=TaskState.SUCCEEDED,
            cwd=str(repo_a), worktree=str(wt), detail="done",
        )
        patch = plane._snapshot_patch(task_id, snap)
        assert patch["verdict"] == Verdict.VERIFIED.value

        # However, escaping the worktree to mutate repo_a main checkout is still rejected.
        (repo_a / "escaped.txt").write_text("bad\n", encoding="utf-8")
        patch_escaped = plane._snapshot_patch(task_id, snap)
        assert patch_escaped["verdict"] == Verdict.REJECTED.value
        assert any("undeclared_local_change" in w for w in patch_escaped.get("warnings", []))
    finally:
        store.close()


def test_p0_2_unisolated_task_still_rejects_sibling_change(tmp_path: Path):
    parent = tmp_path / "repos"
    repo_a = _init_repo(parent / "repo-a")
    repo_b = _init_repo(parent / "repo-b")

    store = TaskStore(tmp_path / "ledger.db")
    try:
        plane = ControlPlane(
            _StubAdapter(), store,
            policy=DispatchPolicy(mode="agent", isolation="none"),
        )
        assertions = [ArtifactAssertion("file_exists", "out.txt")]
        task = plane.enqueue("produce out.txt", str(repo_a), assertions=assertions)
        task_id = task["task_id"]
        store.update(task_id, baseline=capture_baseline(str(repo_a), assertions))

        (repo_a / "out.txt").write_text("ok\n", encoding="utf-8")
        (repo_b / "stray.txt").write_text("cross-project write\n", encoding="utf-8")

        snap = TaskSnapshot(
            task_id=task_id, worker_job_id="job-2", state=TaskState.SUCCEEDED,
            cwd=str(repo_a), worktree=None, detail="done",
        )
        patch = plane._snapshot_patch(task_id, snap)
        assert patch["verdict"] == Verdict.REJECTED.value
        assert any("cross_project_change" in w for w in patch.get("warnings", []))
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# P0-3: git_branch unified across decision, tools, schema, and system prompt
# --------------------------------------------------------------------------- #
def test_p0_3_git_branch_assertion_accepted_consistently():
    assert "git_branch" in DECISION_ASSERTION_KINDS
    assert "git_branch" in TOOLS_ASSERTION_KINDS
    assert DECISION_ASSERTION_KINDS == TOOLS_ASSERTION_KINDS
    assert "git_branch" in decision_schema()["actions"]["submit_task"]["parameter_notes"]["assertions"]
    assert "git_branch" in _SYSTEM_PROMPT

    decision = LDDecision.from_mapping({
        "action": "submit_task",
        "project_id": "prj-1",
        "reason": "verify feature branch and artifact",
        "evidence_refs": [],
        "parameters": {
            "task": "add module on feature branch",
            "idempotency_key": "k-1",
            "assertions": [
                {"kind": "file_exists", "target": "mod.py"},
                {"kind": "git_branch", "target": "HEAD", "value": "feat/demo"},
            ],
        },
    })
    assert decision.parameters["assertions"][1] == {
        "kind": "git_branch", "target": "HEAD", "value": "feat/demo",
    }
    normalized = normalize_tool_assertions(decision.parameters["assertions"])
    assert normalized[1]["kind"] == "git_branch"


# --------------------------------------------------------------------------- #
# P0-4: CJK 2-gram tokenization fixes Chinese relevance scoring
# --------------------------------------------------------------------------- #
def test_p0_4_cjk_bigram_tokenization_and_context_ranking(tmp_path: Path):
    tokens = context_builder._tokens("修复解析器边界缺陷 parser_v2")
    assert "解析" in tokens and "析器" in tokens and "边界" in tokens and "缺陷" in tokens
    assert "parser_v2" in tokens
    assert ld_chat._tokens("修复解析器边界缺陷") == context_builder._tokens("修复解析器边界缺陷")

    repo = _init_repo(tmp_path / "proj")
    store = TaskStore(tmp_path / "ledger.db")
    try:
        plane = ControlPlane(_StubAdapter(), store)
        project = plane.register_project("zh-proj", str(repo))
        ctx = ProjectContextStore(store)
        ctx.add_context_entry(project["id"], {
            "kind": "knowledge",
            "title": "A_无关前端样式",
            "body": "记录了按钮颜色和边距调整规则",
            "verification": "candidate",
            "security_domain": "local",
            "source": "human",
        })
        ctx.add_context_entry(project["id"], {
            "kind": "knowledge",
            "title": "Z_解析器边界约定",
            "body": "输入为空字符串或非法编码时解析器必须抛出明确异常",
            "verification": "candidate",
            "security_domain": "local",
            "source": "human",
        })
        builder = context_builder.ContextBuilder(store)
        entries = ctx.get_project_context(project["id"])["by_kind"]["knowledge"]
        task_tokens = context_builder._tokens("修复解析器边界缺陷")
        scores = {e["title"]: builder._score(e, task_tokens, set()) for e in entries}
        assert scores["Z_解析器边界约定"] > scores["A_无关前端样式"]
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# P0-5: cross-platform PID liveness probe
# --------------------------------------------------------------------------- #
def test_p0_5_cross_platform_pid_alive(monkeypatch):
    # Current process must be detected as alive on POSIX/Windows.
    assert _probe_pid_alive(os.getpid()) is True
    assert _pid_alive(os.getpid()) is True

    # Invalid / missing PIDs must stay None (unknown), never coerced to False.
    assert _probe_pid_alive(None) is None
    assert _probe_pid_alive(0) is None
    assert _probe_pid_alive(-5) is None
    assert _probe_pid_alive(True) is None

    # On POSIX, verify dead / EPERM / unknown branches via os.kill.
    if os.name != "nt":
        def fake_dead(_pid, _sig):
            raise ProcessLookupError()

        monkeypatch.setattr(os, "kill", fake_dead)
        assert _probe_pid_alive(999999) is False
        assert _pid_alive(999999) is False

        def fake_eperm(_pid, _sig):
            raise PermissionError()

        monkeypatch.setattr(os, "kill", fake_eperm)
        assert _probe_pid_alive(999999) is True

        def fake_oserror(_pid, _sig):
            raise OSError("unexpected")

        monkeypatch.setattr(os, "kill", fake_oserror)
        assert _probe_pid_alive(999999) is None
        assert _pid_alive(999999) is True

        adapter = CodeBuddyAdapter.__new__(CodeBuddyAdapter)
        assert adapter.pid_alive(999999) is None
