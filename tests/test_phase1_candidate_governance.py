"""Phase 1 (P0-1) unit tests: Candidate lifecycle governance, scope gate,
cross-branch handoff staleness safety, and Markdown memory compatibility.
"""
from __future__ import annotations

import hashlib
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest

from adapters.base import ArtifactAssertion, DispatchPolicy, TaskState
from controlplane.context_builder import (
    ContextBuilder,
    DEFAULT_MAX_CANDIDATE_CHARS,
    DEFAULT_MAX_CANDIDATE_ENTRIES,
)
from controlplane.context_update import ContextCandidate, ProjectContextUpdateLoop
from controlplane.plane import ControlPlane
from controlplane.project_context import (
    ContextError,
    ProjectContextStore,
    candidate_fingerprint,
)
from controlplane.project_memory_md import (
    ProjectMemoryMarkdown,
    ProjectMemoryPolicyError,
)
from controlplane.project_service import ProjectService
from controlplane.store import TaskStore
from ld.goal_store import LDGoalStore
from ld.recall import ProjectRecall


class _NameOnlyAdapter:
    name = "stub"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, text=True, timeout=30)
    return proc.stdout.strip()


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "phase1@example.invalid")
    _git(repo, "config", "user.name", "Phase1 Test")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "seed.py").write_text("SEED = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "initial seed")
    return _git(repo, "rev-parse", "HEAD")


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _setup_env(tmp_path: Path):
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    ledger = tmp_path / "ledger.db"
    audit_root = tmp_path / "audit"
    audit_root.mkdir()
    store = TaskStore(ledger)
    loop = ProjectContextUpdateLoop(store, repo_root=audit_root, owner="p1-test")
    plane = ControlPlane(
        _NameOnlyAdapter(), store,
        policy=DispatchPolicy(mode="agent", isolation="worktree"),
        context_updates=loop,
    )
    project = plane.register_project(
        "p1-proj", str(repo), default_adapter="stub",
        policy=DispatchPolicy(mode="agent", isolation="worktree"),
    )
    service = ProjectService(plane)
    ctx = ProjectContextStore(store)
    return {
        "repo": repo, "head": head, "ledger": ledger, "audit_root": audit_root,
        "store": store, "loop": loop, "plane": plane, "project": project,
        "service": service, "ctx": ctx,
    }


def _create_terminal_task(env: dict, *, title: str, verdict: str,
                          assertions: list[dict], cwd: Path | None = None,
                          head_commit: str | None = None,
                          idem_key: str) -> dict:
    store: TaskStore = env["store"]
    project = env["project"]
    repo = cwd or env["repo"]
    task_id = store.new_task_id()
    store.create({
        "task_id": task_id,
        "project_id": project["id"],
        "workspace_id": store.default_workspace(project["id"])["id"],
        "title": title,
        "prompt": title,
        "cwd": str(repo),
        "head_commit": head_commit or _git(repo, "rev-parse", "HEAD"),
        "state": TaskState.SUCCEEDED.value,
        "verdict": verdict,
        "queue_status": "complete",
        "adapter": "stub",
        "idempotency_key": idem_key,
        "assertion_results": assertions,
    })
    attempt = store.add_attempt(
        task_id, worker_job_id=f"job-{idem_key}",
        reason="deterministic test", state="succeeded")
    store.update(task_id, current_attempt_id=attempt["id"])
    return store.get(task_id)


# --------------------------------------------------------------------------- #
# 1. Lifecycle state machine & hard safety invariants
# --------------------------------------------------------------------------- #
def test_candidate_lifecycle_state_machine_and_guards(tmp_path: Path):
    env = _setup_env(tmp_path)
    ctx: ProjectContextStore = env["ctx"]
    pid = env["project"]["id"]

    cand = ctx.add_context_entry(pid, {
        "kind": "knowledge", "title": "cand-1",
        "body": "Observation one.", "verification": "candidate",
        "source": "agent:s1",
    })
    assert cand["lifecycle_status"] == "active"
    assert cand["content_fingerprint"]

    # Active -> stale succeeds and disappears from default reads.
    stale = ctx.mark_stale(pid, cand["id"], cand["version"], reason="outdated")
    assert stale["lifecycle_status"] == "stale"
    assert all(e["id"] != cand["id"] for e in ctx.list_entries(pid))
    assert any(e["id"] == cand["id"]
               for e in ctx.list_entries(pid, include_inactive=True))

    # Double transition fails closed.
    with pytest.raises(ContextError, match="requires an active entry"):
        ctx.mark_stale(pid, stale["id"], stale["version"], reason="again")

    # Verified entries and constraints are protected from automatic invalidation.
    ev = env["audit_root"] / "evidence" / "proof.json"
    ev.parent.mkdir(parents=True, exist_ok=True)
    ev.write_text("{}\n", encoding="utf-8")
    ver = ctx.add_context_entry(pid, {
        "kind": "architecture", "title": "arch-1",
        "body": "Immutable verified arch.", "verification": "verified",
        "source": "human:owner", "evidence_refs": ["evidence/proof.json"],
    })
    with pytest.raises(ContextError, match="verified"):
        ctx.mark_stale(pid, ver["id"], ver["version"], reason="must refuse")

    con = ctx.add_context_entry(pid, {
        "kind": "constraints", "title": "rule-1",
        "body": "Candidate constraint.", "verification": "candidate",
        "source": "human:owner",
    })
    with pytest.raises(ContextError, match="constraints"):
        ctx.mark_stale(pid, con["id"], con["version"], reason="must refuse")

    # Active -> superseded records superseded_by & revision history.
    c_old = ctx.add_context_entry(pid, {
        "kind": "knowledge", "title": "old-k",
        "body": "Old fact.", "verification": "candidate",
    })
    c_new = ctx.add_context_entry(pid, {
        "kind": "knowledge", "title": "new-k",
        "body": "New fact.", "verification": "candidate",
    })
    sup = ctx.supersede_entry(
        pid, c_old["id"], c_old["version"], superseded_by=c_new["id"],
        reason="replaced by newer observation")
    assert sup["lifecycle_status"] == "superseded"
    assert sup["superseded_by"] == c_new["id"]
    assert len(ctx.revisions(pid, c_old["id"])) == 1
    env["store"].close()


# --------------------------------------------------------------------------- #
# 2. M2 semantic deduplication & same-scope supersede
# --------------------------------------------------------------------------- #
def test_m2_dedup_and_same_scope_supersede(tmp_path: Path):
    env = _setup_env(tmp_path)
    repo = env["repo"]
    pid = env["project"]["id"]
    (repo / "src" / "metrics.py").write_text("def score(): return 1\n", encoding="utf-8")

    t1 = _create_terminal_task(
        env, title="first verify metrics", verdict="verified",
        assertions=[{
            "kind": "file_exists", "target": "src/metrics.py",
            "passed": True, "owned": True, "observed": "changed since baseline",
        }],
        idem_key="dedup-1",
    )
    res1 = env["loop"].process_task(t1["task_id"])
    assert res1["status"] == "applied"
    active_after_1 = env["ctx"].list_entries(pid, include_inactive=False)
    assert len(active_after_1) == 2

    # Second distinct task with identical observation -> deduplicated via CAS merge.
    t2 = _create_terminal_task(
        env, title="second identical verify metrics", verdict="verified",
        assertions=[{
            "kind": "file_exists", "target": "src/metrics.py",
            "passed": True, "owned": True, "observed": "changed since baseline",
        }],
        idem_key="dedup-2",
    )
    res2 = env["loop"].process_task(t2["task_id"])
    assert res2["status"] == "applied"
    assert all(u.get("operation") == "deduplicated" for u in res2["updates"])
    active_after_2 = env["ctx"].list_entries(pid, include_inactive=False)
    assert len(active_after_2) == 2
    for entry in active_after_2:
        assert len(entry["evidence_refs"]) == 2

    # Third task on the same scope with a DIFFERENT verdict (rejected) inserts
    # a new entry and supersedes the older active m2-auto entries for that scope.
    t3 = _create_terminal_task(
        env, title="regression on metrics", verdict="rejected",
        assertions=[{
            "kind": "file_exists", "target": "src/metrics.py",
            "passed": False, "owned": False, "observed": "missing",
        }],
        idem_key="supersede-3",
    )
    res3 = env["loop"].process_task(t3["task_id"])
    assert res3["status"] == "applied"
    active_after_3 = env["ctx"].list_entries(pid, include_inactive=False)
    all_after_3 = env["ctx"].list_entries(pid, include_inactive=True)
    assert len(active_after_3) == 2
    superseded = [e for e in all_after_3 if e["lifecycle_status"] == "superseded"]
    assert len(superseded) == 2
    active_ids = {e["id"] for e in active_after_3}
    assert all(e["superseded_by"] in active_ids for e in superseded)
    env["store"].close()


# --------------------------------------------------------------------------- #
# 3. Refinement #1: M3 cross-branch handoff staleness protection & read-only build
# --------------------------------------------------------------------------- #
def test_staleness_reconciler_protects_unmerged_cross_branch_handoff(tmp_path: Path):
    env = _setup_env(tmp_path)
    repo = env["repo"]
    pid = env["project"]["id"]
    ctx: ProjectContextStore = env["ctx"]

    # Create a handoff branch with a new file that is NOT merged into main.
    _git(repo, "checkout", "-q", "-b", "feature/handoff-a")
    handoff_file = repo / "src" / "handoff_part.py"
    handoff_file.write_text("VALUE = 'from-branch-a'\n", encoding="utf-8")
    _git(repo, "add", "src/handoff_part.py")
    _git(repo, "commit", "-q", "-m", "branch a work")
    commit_a = _git(repo, "rev-parse", "HEAD")
    sha_a = _sha256_file(handoff_file)

    entry_branch_a = ctx.add_context_entry(pid, {
        "kind": "knowledge",
        "title": "Handoff A observation",
        "body": "handoff_part.py created on feature/handoff-a.",
        "verification": "candidate",
        "tags": [
            "m2-auto",
            "scope:src/handoff_part.py",
            f"source-commit:{commit_a}",
            f"target-sha256:{sha_a}:src/handoff_part.py",
        ],
    })
    entry_no_prov = ctx.add_context_entry(pid, {
        "kind": "knowledge",
        "title": "No commit provenance candidate",
        "body": "Manually added candidate referencing missing file.",
        "verification": "candidate",
        "tags": ["scope:src/nonexistent.py"],
    })

    # Switch workspace back to main: commit_a is NOT an ancestor of main,
    # and src/handoff_part.py does not exist on main!
    _git(repo, "checkout", "-q", "main")
    assert not handoff_file.exists()

    # 3a) ContextBuilder.build() MUST be strictly read-only (works on read_only store).
    ro_store = TaskStore(env["ledger"], read_only=True)
    try:
        ro_builder = ContextBuilder(ro_store)
        built = ro_builder.build(pid, "continue handoff work")
        assert not built.blocked
    finally:
        ro_store.close()
    assert ctx.get_entry(pid, entry_branch_a["id"])["lifecycle_status"] == "active"

    # 3b) Explicit reconcile on main MUST NOT mark unmerged cross-branch candidate stale!
    rec_main = ctx.reconcile_candidate_staleness(pid, repo)
    assert entry_branch_a["id"] in rec_main["skipped_cross_branch"]
    assert entry_no_prov["id"] in rec_main["skipped_no_provenance"]
    assert rec_main["marked_stale"] == []
    assert ctx.get_entry(pid, entry_branch_a["id"])["lifecycle_status"] == "active"

    # 3c) Merge feature/handoff-a into main: commit_a IS now an ancestor,
    # and file hash matches -> stays active (unchanged).
    _git(repo, "merge", "-q", "--no-ff", "feature/handoff-a", "-m", "merge handoff a")
    rec_merged = ctx.reconcile_candidate_staleness(pid, repo)
    assert rec_merged["marked_stale"] == []
    assert rec_merged["unchanged"] == 1
    assert ctx.get_entry(pid, entry_branch_a["id"])["lifecycle_status"] == "active"

    # 3d) Subsequent commit on main modifies src/handoff_part.py -> ancestry holds
    # AND hash drifted -> NOW legitimately marked stale!
    handoff_file.write_text("VALUE = 'overwritten-on-main'\n", encoding="utf-8")
    _git(repo, "add", "src/handoff_part.py")
    _git(repo, "commit", "-q", "-m", "modify handoff_part on main")
    rec_drifted = ctx.reconcile_candidate_staleness(pid, repo)
    assert [m["entry_id"] for m in rec_drifted["marked_stale"]] == [entry_branch_a["id"]]
    assert ctx.get_entry(pid, entry_branch_a["id"])["lifecycle_status"] == "stale"
    assert ctx.get_entry(pid, entry_no_prov["id"])["lifecycle_status"] == "active"
    env["store"].close()


# --------------------------------------------------------------------------- #
# 4. Refinement #2: Tier 1 / Tier 2 stratification & Scope-Relevance Gate
# --------------------------------------------------------------------------- #
def test_tier2_scope_gate_and_hard_caps(tmp_path: Path):
    env = _setup_env(tmp_path)
    ctx: ProjectContextStore = env["ctx"]
    service: ProjectService = env["service"]
    pid = env["project"]["id"]

    # Tier 1: verified constraint + verified architecture contract.
    ev = env["audit_root"] / "evidence" / "v.json"
    ev.parent.mkdir(parents=True, exist_ok=True)
    ev.write_text("{}\n", encoding="utf-8")
    hard = ctx.add_context_entry(pid, {
        "kind": "constraints", "title": "no-push-rule",
        "body": "HARD-CONTRACT: Never push to remote or edit main.",
        "verification": "verified", "source": "human:owner",
        "evidence_refs": ["evidence/v.json"],
    })
    arch = ctx.add_context_entry(pid, {
        "kind": "architecture", "title": "eval-contract",
        "body": "ARCH-CONTRACT: metrics.py reports ambiguity explicitly.",
        "verification": "verified", "source": "human:owner",
        "evidence_refs": ["evidence/v.json"],
    })

    # Tier 2: unrelated m2-auto candidates (parsing.py + unscoped noise) and
    # one in-scope candidate (metrics.py) + many extra metrics candidates to test cap.
    unrelated = ctx.add_context_entry(pid, {
        "kind": "knowledge", "title": "Parsing evidence",
        "body": "UNRELATED-PARSING-NOISE from earlier parsing.py task.",
        "verification": "candidate",
        "tags": ["m2-auto", "scope:src/evaluation/parsing.py"],
    })
    unscoped_noise = ctx.add_context_entry(pid, {
        "kind": "progress", "title": "Unscoped auto follow-up",
        "body": "UNSCOPED-AUTO-NOISE from generic task.",
        "verification": "candidate",
        "tags": ["m2-auto"],
    })
    in_scope_ids = []
    for idx in range(5):
        e = ctx.add_context_entry(pid, {
            "kind": "knowledge", "title": f"Metrics note {idx}",
            "body": f"IN-SCOPE-METRICS-{idx} " + ("detail " * 80),
            "verification": "candidate",
            "tags": ["m2-auto", "scope:src/evaluation/metrics.py"],
        })
        in_scope_ids.append(e["id"])

    # Submit task targeting src/evaluation/metrics.py via assertion target.
    task = service.submit_project_task(
        pid, "Update metrics ambiguity reporting",
        idempotency_key="scope-gate-task-1",
        assertions=[ArtifactAssertion("file_exists", "src/evaluation/metrics.py")],
    )
    prompt = task["effective_prompt"]
    refs = set(task["context_entry_refs"])

    # Tier 1 is 100% preserved.
    assert hard["id"] in refs and arch["id"] in refs
    assert "HARD-CONTRACT: Never push" in prompt
    assert "ARCH-CONTRACT: metrics.py" in prompt

    # Unrelated m2-auto candidates are excluded by scope gate!
    assert unrelated["id"] not in refs
    assert unscoped_noise["id"] not in refs
    assert "UNRELATED-PARSING-NOISE" not in prompt
    assert "UNSCOPED-AUTO-NOISE" not in prompt

    # Tier 2 count cap (default 3) & body truncation strictly enforced.
    selected_in_scope = [cid for cid in in_scope_ids if cid in refs]
    assert len(selected_in_scope) <= DEFAULT_MAX_CANDIDATE_ENTRIES
    assert "...[truncated]" in prompt

    # Warnings explicitly document scope filtering and tier cap.
    warnings = task["context"]["warnings"]
    assert any("candidate scope gate filtered 2 unrelated m2-auto" in w for w in warnings)
    assert any("candidate tier cap omitted" in w for w in warnings)

    # Without declared target scope, fallback still caps Tier 2 deterministically.
    unscoped_build = service.build_task_context(pid, "General repo review")
    assert unscoped_build.governance["tier2_count"] <= DEFAULT_MAX_CANDIDATE_ENTRIES
    assert unscoped_build.governance["tier2_chars"] <= DEFAULT_MAX_CANDIDATE_CHARS
    assert unscoped_build.governance["scope_filtered"] == 0
    env["store"].close()


# --------------------------------------------------------------------------- #
# 5. Refinement #3: ProjectMemoryMarkdown two-way sync compatibility (T58-T61)
# --------------------------------------------------------------------------- #
def test_markdown_memory_excludes_inactive_and_never_revives_on_apply(tmp_path: Path):
    env = _setup_env(tmp_path)
    ctx: ProjectContextStore = env["ctx"]
    service: ProjectService = env["service"]
    pid = env["project"]["id"]
    mem_root = tmp_path / "memory-root"
    md = ProjectMemoryMarkdown(service, base_dir=mem_root)

    active_entry = ctx.add_context_entry(pid, {
        "kind": "knowledge", "title": "Editable active note",
        "body": "Initial active body.", "verification": "candidate",
        "source": "agent:s1",
    })
    stale_entry = ctx.add_context_entry(pid, {
        "kind": "knowledge", "title": "Stale note",
        "body": "Old stale body.", "verification": "candidate",
        "source": "agent:s1",
    })
    sup_entry = ctx.add_context_entry(pid, {
        "kind": "knowledge", "title": "Superseded note",
        "body": "Old superseded body.", "verification": "candidate",
        "source": "agent:s1",
    })

    # Export before invalidation to obtain an on-disk copy of stale_entry too.
    pre_export = md.export(pid)
    stale_md_path = Path(pre_export["memory_dir"]) / "entries" / f"{stale_entry['id']}.md"
    assert stale_md_path.is_file()

    # Now mark stale and superseded in SQLite.
    ctx.mark_stale(pid, stale_entry["id"], stale_entry["version"], reason="drifted")
    ctx.supersede_entry(
        pid, sup_entry["id"], sup_entry["version"],
        superseded_by=active_entry["id"], reason="replaced")

    # Fresh export into a clean root only exports active entries.
    clean_md = ProjectMemoryMarkdown(service, base_dir=tmp_path / "memory-clean")
    exported = clean_md.export(pid)
    assert exported["entry_count"] == 1
    assert any(active_entry["id"] in p for p in exported["entry_files"])
    assert not any(stale_entry["id"] in p for p in exported["entry_files"])
    assert not any(sup_entry["id"] in p for p in exported["entry_files"])

    # Edit and apply the active entry -> stale & superseded remain untouched in SQLite.
    active_path = Path(exported["entry_files"][0])
    active_path.write_text(
        active_path.read_text(encoding="utf-8").replace(
            "Initial active body.", "Human reviewed active body."),
        encoding="utf-8",
    )
    preview = clean_md.preview(pid, active_path)
    assert preview["can_apply"] is True
    applied = clean_md.apply(pid, active_path, preview["preview_digest"])
    assert applied["applied"] is True
    assert applied["markdown_refreshed"] is True

    # Verify inactive rows were neither deleted nor revived, and re-export succeeds.
    assert ctx.get_entry(pid, stale_entry["id"])["lifecycle_status"] == "stale"
    assert ctx.get_entry(pid, sup_entry["id"])["lifecycle_status"] == "superseded"
    assert ctx.get_entry(pid, sup_entry["id"])["superseded_by"] == active_entry["id"]
    re_export = clean_md.export(pid)
    assert re_export["entry_count"] == 1

    # Attempting to preview/apply an old on-disk file for a now-stale entry fails closed!
    stale_md_path.write_text(
        stale_md_path.read_text(encoding="utf-8").replace(
            "Old stale body.", "Trying to revive stale body."),
        encoding="utf-8",
    )
    stale_preview = md.preview(pid, stale_md_path)
    assert stale_preview["can_apply"] is False
    assert any("lifecycle_status" in err for err in stale_preview["policy_errors"])
    with pytest.raises((ProjectMemoryPolicyError, Exception)):
        md.apply(pid, stale_md_path, "fake-digest")
    assert ctx.get_entry(pid, stale_entry["id"])["lifecycle_status"] == "stale"
    assert ctx.get_entry(pid, stale_entry["id"])["body"] == "Old stale body."
    env["store"].close()


# --------------------------------------------------------------------------- #
# 6. Legacy read-only ledger compatibility & Recall filtering
# --------------------------------------------------------------------------- #
def test_legacy_readonly_ledger_and_recall_filtering(tmp_path: Path):
    # Construct a pre-Phase-1 SQLite schema without the 3 new columns.
    legacy_db = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(legacy_db))
    now = time.time()
    conn.executescript("""
        CREATE TABLE projects (
            id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, root TEXT NOT NULL UNIQUE,
            default_adapter TEXT NOT NULL, policy TEXT,
            concurrency_limit INTEGER NOT NULL DEFAULT 2, active INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL, updated_at REAL NOT NULL
        );
        CREATE TABLE project_context_entries (
            id TEXT PRIMARY KEY, project_id TEXT NOT NULL, kind TEXT NOT NULL,
            title TEXT NOT NULL, body TEXT NOT NULL, tags TEXT,
            verification TEXT NOT NULL, security_domain TEXT NOT NULL,
            source TEXT, evidence_refs TEXT, version INTEGER NOT NULL,
            created_at REAL NOT NULL, updated_at REAL NOT NULL
        );
        CREATE TABLE project_context_state (
            project_id TEXT PRIMARY KEY, version INTEGER NOT NULL, updated_at REAL NOT NULL
        );
    """)
    conn.execute(
        "INSERT INTO projects VALUES ('prj-leg','leg',?,'stub',NULL,1,1,?,?)",
        (str(tmp_path), now, now))
    conn.execute(
        "INSERT INTO project_context_entries VALUES "
        "('ctx-leg1','prj-leg','knowledge','legacy title','legacy body','[]',"
        "'candidate','local','human','[]',1,?,?)", (now, now))
    conn.execute("INSERT INTO project_context_state VALUES ('prj-leg',1,?)", (now,))
    conn.commit()
    conn.close()

    ro = TaskStore(legacy_db, read_only=True)
    try:
        rows = ro.context_entries("prj-leg")
        assert len(rows) == 1
        assert rows[0]["lifecycle_status"] == "active"
        assert rows[0]["superseded_by"] is None
        assert rows[0]["content_fingerprint"] == ""
    finally:
        ro.close()

    # Recall Level 1 excludes stale/superseded; Level 2 detail still resolves by id.
    env = _setup_env(tmp_path / "recall-case")
    pid = env["project"]["id"]
    ctx: ProjectContextStore = env["ctx"]
    e_act = ctx.add_context_entry(pid, {
        "kind": "knowledge", "title": "active-rec",
        "body": "Active detail.", "verification": "candidate",
    })
    e_stale = ctx.add_context_entry(pid, {
        "kind": "knowledge", "title": "stale-rec",
        "body": "Stale detail.", "verification": "candidate",
    })
    ctx.mark_stale(pid, e_stale["id"], e_stale["version"], reason="old")

    goals = LDGoalStore(env["ledger"], read_only=False)
    recall = ProjectRecall(env["service"], goals)
    summary = recall.summary(pid)
    ref_ids = {r["object_id"] for r in summary["object"]["refs"]
               if r["object_type"] == "context_entry"}
    assert e_act["id"] in ref_ids
    assert e_stale["id"] not in ref_ids

    detail = recall.detail(pid, "context_entry", e_stale["id"])
    assert detail["detail"]["lifecycle_status"] == "stale"
    goals.close()
    env["store"].close()
