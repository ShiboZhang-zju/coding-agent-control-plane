"""Worker permission profile + permission-block evidence (deterministic layer).

The real CodeBuddy run is ``scripts/t68_worker_permissions.py``; these tests pin
the parts that must never regress silently:

* the profile is an allow-list, not ``bypassPermissions``, and it keeps the
  destructive commands denied;
* merging preserves the server's ``gateway`` block (a rewrite would break auth);
* a refused tool call is turned into an explicit ``PERMISSION_DENIED`` warning
  and a non-success state, instead of an ambiguous ``succeeded`` with no file;
* the Ledger keeps that warning and the project projection flags it, so the
  operator sees the refusal rather than a "missing artifact" mystery;
* the effective prompt tells the agent *not* to build its own worktree.

Why the assertions look like this: the failure being fixed (goal-b6ca68a03f0d /
cp-934341b3f942 / job 89303e1f) was reported as ``state=done`` with zero
delivered files. Every check below is written so that same shape fails here.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from adapters.base import (  # noqa: E402
    ArtifactAssertion, DispatchRequest, TaskState, Verdict)
from adapters.codebuddy import permissions  # noqa: E402
from adapters.codebuddy.adapter import CodeBuddyAdapter  # noqa: E402
from controlplane.plane import ControlPlane  # noqa: E402
from controlplane.policies import AGENT_WORKTREE  # noqa: E402
from controlplane.project_service import ProjectService, _task_attention_flags  # noqa: E402
from controlplane.store import TaskStore  # noqa: E402


# --------------------------------------------------------------------------- #
# profile shape
# --------------------------------------------------------------------------- #
def test_profile_is_allow_list_not_bypass():
    data = permissions.profile()
    assert data["allow"], "an empty allow list would deny everything"
    assert data["deny"], "high-risk commands must stay explicitly denied"
    joined = " ".join(data["allow"] + data["deny"])
    assert "bypassPermissions" not in joined
    # The blanket tool grants are exactly what this P0 forbids.
    assert "Bash" not in data["allow"]
    assert "PowerShell" not in data["allow"]


def test_profile_covers_the_commands_a_task_needs():
    allow = set(permissions.ALLOW_RULES)
    for rule in ("Bash(git rev-parse:*)", "Bash(git status:*)", "Bash(git commit:*)",
                 "Bash(pytest:*)", "Bash(python:*)"):
        assert rule in allow, f"unattended task cannot run {rule}"
    # PowerShell is a distinct tool name in this build; assuming Bash's rule
    # spelling carries over is exactly the mistake this list guards against.
    assert "PowerShell(git rev-parse:*)" in allow
    assert "PowerShell(git commit:*)" in allow


def test_deny_list_blocks_high_risk_commands():
    deny = set(permissions.DENY_RULES)
    for rule in ("Bash(git push:*)", "Bash(rm:*)", "Bash(git reset --hard:*)",
                 "PowerShell(Remove-Item:*)", "PowerShell(git push:*)",
                 "Bash(curl:*)", "Bash(pip install:*)"):
        assert rule in deny, f"high-risk command not denied: {rule}"


def test_every_power_shell_rule_has_a_bash_twin():
    """The shell tools are separate; a rule in one namespace proves nothing about the other."""
    allow_bash = {r for r in permissions.ALLOW_RULES if r.startswith("Bash(")}
    allow_ps = {r for r in permissions.ALLOW_RULES if r.startswith("PowerShell(")}
    mapped_allow = {r.replace("Bash(", "PowerShell(") for r in allow_bash}
    assert mapped_allow <= allow_ps
    assert allow_ps - mapped_allow <= {"PowerShell(Get-Location)"}
    deny_bash = {r for r in permissions.DENY_RULES if r.startswith("Bash(")}
    deny_ps = {r for r in permissions.DENY_RULES if r.startswith("PowerShell(")}
    # PowerShell has extra entries (Invoke-WebRequest ...); Bash must be a subset
    # of the mapped set so nothing is denied on one shell only by accident.
    assert {r.replace("Bash(", "PowerShell(") for r in deny_bash} <= deny_ps


def test_a_command_cannot_be_both_allowed_and_denied():
    assert not (set(permissions.ALLOW_RULES) & set(permissions.DENY_RULES))


# --------------------------------------------------------------------------- #
# settings merge
# --------------------------------------------------------------------------- #
def test_merge_preserves_gateway_credentials(tmp_path: Path):
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({
        "gateway": {"auth": "password", "password": "s3cret-value"},
        "enabledPlugins": {"pdf@official": True},
    }), encoding="utf-8")

    summary = permissions.merge_into_settings(settings)
    data = json.loads(settings.read_text(encoding="utf-8"))

    # Rewriting this file wholesale would break server login (T34: --home broke
    # auth exactly like this), so the credential block must survive untouched.
    assert data["gateway"]["password"] == "s3cret-value"
    assert data["enabledPlugins"] == {"pdf@official": True}
    assert set(permissions.ALLOW_RULES) <= set(data["permissions"]["allow"])
    assert set(permissions.DENY_RULES) <= set(data["permissions"]["deny"])
    assert summary["allow_count"] == len(data["permissions"]["allow"])
    assert "s3cret-value" not in json.dumps(summary)


def test_merge_never_widens_deny_and_drops_conflicting_allow(tmp_path: Path):
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({
        "permissions": {"allow": ["Bash(rm:*)", "Read"], "deny": ["Bash(git push:*)"]},
    }), encoding="utf-8")

    summary = permissions.merge_into_settings(settings)
    data = json.loads(settings.read_text(encoding="utf-8"))
    allow, deny = data["permissions"]["allow"], data["permissions"]["deny"]

    # A pre-existing `Bash(rm:*)` allow must not survive next to our deny rule.
    assert "Bash(rm:*)" not in allow
    assert "Bash(rm:*)" in deny
    assert len(allow) == len(set(allow)) and len(deny) == len(set(deny))
    # ... and the caller is told it happened, rather than the rule vanishing.
    assert "Bash(rm:*)" in summary["dropped_allow_rules"]


def test_merge_does_not_inherit_a_broad_pre_existing_allow(tmp_path: Path):
    """The operator's file may already grant everything; the profile must not keep it.

    Unioning the old ``allow`` would preserve ``Bash`` / ``Bash(*)`` and quietly
    restore exactly the blanket grant this profile exists to remove, so the
    reviewed list *replaces* it.
    """
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({
        "gateway": {"password": "keep-me"},
        "permissions": {"allow": ["Bash", "PowerShell", "Bash(*)", "mcp__jira__*"],
                        "deny": []},
    }), encoding="utf-8")

    summary = permissions.merge_into_settings(settings)
    data = json.loads(settings.read_text(encoding="utf-8"))
    allow = data["permissions"]["allow"]

    assert "Bash" not in allow
    assert "PowerShell" not in allow
    assert "Bash(*)" not in allow
    assert "mcp__jira__*" not in allow
    assert set(allow) == set(permissions.ALLOW_RULES)
    assert set(summary["dropped_allow_rules"]) >= {"Bash", "PowerShell", "Bash(*)"}
    # Deny is still additive: a caller may only ever add restrictions.
    assert data["permissions"]["deny"]
    # Other keys (here: the server credential) survive the rewrite.
    assert data["gateway"]["password"] == "keep-me"


def test_merge_fails_closed_on_an_unreadable_settings_file(tmp_path: Path):
    """A file we cannot parse must be left alone, not replaced by a fresh one.

    Rewriting it would drop the gateway credential *and* silently swap "unknown
    policy" for "policy is now what I wanted", which is the one direction an
    unattended Worker must never guess in.
    """
    settings = tmp_path / "settings.json"
    original = '{"gateway": {"password": "s3cret"}, "permissions": '
    settings.write_text(original, encoding="utf-8")

    with pytest.raises(permissions.WorkerConfigError):
        permissions.merge_into_settings(settings)

    assert settings.read_text(encoding="utf-8") == original
    assert sorted(p.name for p in tmp_path.iterdir()) == ["settings.json"]


def test_merge_rejects_a_non_object_settings_file(tmp_path: Path):
    settings = tmp_path / "settings.json"
    settings.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(permissions.WorkerConfigError):
        permissions.merge_into_settings(settings)
    assert settings.read_text(encoding="utf-8") == "[1, 2, 3]"


def test_merge_writes_atomically(tmp_path: Path):
    """No temp file may survive, and the target must never be partially written."""
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"gateway": {"password": "p"}}), encoding="utf-8")
    before = settings.read_bytes()

    permissions.merge_into_settings(settings)

    leftovers = [p.name for p in tmp_path.iterdir() if p.name != "settings.json"]
    assert leftovers == [], leftovers
    assert settings.read_bytes() != before  # the profile really was written
    assert json.loads(settings.read_text(encoding="utf-8"))["gateway"]["password"] == "p"


# --------------------------------------------------------------------------- #
# the config dir must not be the operator's own
# --------------------------------------------------------------------------- #
def test_worker_config_dir_must_not_be_the_operator_directory(tmp_path: Path,
                                                              monkeypatch):
    home = tmp_path / "home"
    operator = home / ".codebuddy"
    operator.mkdir(parents=True)
    monkeypatch.setattr(permissions.Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("CODEBUDDY_CONFIG_DIR", raising=False)

    with pytest.raises(permissions.WorkerConfigError):
        permissions.validate_worker_config_dir(operator)
    # A shadow directory *inside* the operator tree is the same hazard.
    with pytest.raises(permissions.WorkerConfigError):
        permissions.validate_worker_config_dir(operator / "worker")


def test_worker_config_dir_cannot_escape_via_dotdot(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    (home / ".codebuddy").mkdir(parents=True)
    monkeypatch.setattr(permissions.Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("CODEBUDDY_CONFIG_DIR", raising=False)

    escape = tmp_path / "home" / "worker" / ".." / ".codebuddy"
    with pytest.raises(permissions.WorkerConfigError):
        permissions.validate_worker_config_dir(escape)


def test_worker_config_dir_rejects_relative_and_empty():
    with pytest.raises(permissions.WorkerConfigError):
        permissions.validate_worker_config_dir("")
    with pytest.raises(permissions.WorkerConfigError):
        permissions.validate_worker_config_dir("relative/dir")


def test_worker_config_dir_accepts_an_isolated_directory(tmp_path: Path,
                                                         monkeypatch):
    home = tmp_path / "home"
    (home / ".codebuddy").mkdir(parents=True)
    monkeypatch.setattr(permissions.Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("CODEBUDDY_CONFIG_DIR", raising=False)
    isolated = tmp_path / "state" / "codebuddy-config"
    isolated.mkdir(parents=True)
    assert permissions.validate_worker_config_dir(isolated) == isolated.resolve()


def test_read_permissions_tolerates_a_missing_or_broken_file(tmp_path: Path):
    missing = tmp_path / "nope.json"
    assert permissions.read_permissions(missing) == {"allow": [], "deny": []}
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert permissions.read_permissions(broken) == {"allow": [], "deny": []}


# --------------------------------------------------------------------------- #
# denial detection
# --------------------------------------------------------------------------- #
REAL_DENIAL_TEXTS = [
    # Captured verbatim from job 89303e1f (the incident) and from the probes.
    "The Bash tool was denied (permission prompts unavailable in non-interactive "
    "mode), so I couldn't run `git rev-parse HEAD`.",
    "Bash tool access was denied (permission prompts aren't available in this "
    "non-interactive mode), so I couldn't run either command.",
    "Tool access was denied in this non-interactive session.",
    "Permission to run PowerShell was denied, so the command did not execute.",
    "The push was denied by a permission rule — the command did not run.",
]


@pytest.mark.parametrize("text", REAL_DENIAL_TEXTS)
def test_real_denial_texts_are_detected(text: str):
    denial = permissions.detect_permission_denial(text)
    assert denial is not None, text
    assert denial["marker"] in text.lower()
    assert denial["excerpt"]


@pytest.mark.parametrize("text", [
    "",
    None,
    "Everything ran fine; README.md updated and committed.",
    "I checked the permissions of the file with `ls -l`.",
    "The task is done.",
])
def test_non_denial_texts_are_not_flagged(text):
    assert permissions.detect_permission_denial(text) is None


@pytest.mark.parametrize("text", [
    "Authentication required. Please use /login command to sign in to your account",
    "Error: invalid api key",
    "Unauthorized: please log in first",
])
def test_auth_blockers_are_detected(text: str):
    assert permissions.detect_auth_block(text) is not None


@pytest.mark.parametrize("text", ["", None, "Signed in as someone; task done."])
def test_non_auth_texts_are_not_flagged(text):
    assert permissions.detect_auth_block(text) is None


# --------------------------------------------------------------------------- #
# adapter: a refused job is not a success
# --------------------------------------------------------------------------- #
INCIDENT_JOB = {
    "id": "89303e1f",
    "state": "done",
    "status": "idle",
    "tempo": "idle",
    "alive": True,
    "settled": True,
    "cwd": "C:/workspace",
    "detail": "result: 执行被阻断，无法继续。",
    "output": {"result": (
        "执行被阻断，无法继续。本次会话中 Bash 与 PowerShell 工具的调用被系统以"
        "\"permission prompts are not available in non-interactive mode\"拒绝。")},
    "startedAt": 1793762360000,
    "firstTerminalAt": 1793762434962,
}


def test_refused_job_is_not_reported_as_succeeded():
    adapter = CodeBuddyAdapter(autologin=False)
    snap = adapter._to_snapshot(INCIDENT_JOB, task_id="cp-934341b3f942")

    # The vendor says done; the work demonstrably did not happen.
    assert snap.state is TaskState.FAILED
    assert snap.state is not TaskState.SUCCEEDED
    assert any(w.startswith("PERMISSION_DENIED:") for w in snap.warnings)
    # The vendor's own words still travel, so the operator can read the cause.
    assert snap.metadata["codebuddy"]["state"] == "done"


def test_a_clean_job_keeps_its_success_state():
    adapter = CodeBuddyAdapter(autologin=False)
    job = dict(INCIDENT_JOB, output={"result": "60d1c0f"}, detail="result: 60d1c0f")
    snap = adapter._to_snapshot(job, task_id="cp-clean")
    assert snap.state is TaskState.SUCCEEDED
    assert not any(w.startswith("PERMISSION_DENIED:") for w in snap.warnings)
    assert not any(w.startswith("WORKER_NOT_AUTHENTICATED:") for w in snap.warnings)


def test_an_unauthenticated_job_is_not_reported_as_succeeded():
    """`serve_ctl --home` rewrites HOME, which orphans the CLI login (T34/M4-01).

    The job then ends ``state=done`` with a one-line output and an empty
    transcript.  That is the same false-success shape as a permission refusal and
    must be reported just as explicitly.
    """
    adapter = CodeBuddyAdapter(autologin=False)
    job = dict(INCIDENT_JOB,
               output={"result": "Authentication required. Please use /login "
                                  "command to sign in to your account"},
               detail="result: Authentication required. Please use /login command "
                      "to sign in to your account")
    snap = adapter._to_snapshot(job, task_id="cp-auth")
    assert snap.state is TaskState.FAILED
    assert any(w.startswith("WORKER_NOT_AUTHENTICATED:") for w in snap.warnings)
    assert not any(w.startswith("PERMISSION_DENIED:") for w in snap.warnings)


class _RefusedAdapter(CodeBuddyAdapter):
    """Reports a refused terminal job without touching HTTP (no server needed)."""

    name = "stub-refused"

    def __init__(self):  # noqa: D107 - deliberately skips Api/login
        self._jobs, self._meta, self._worktree_heads = {}, {}, {}

    def dispatch(self, request: DispatchRequest):
        from adapters.base import DispatchResult
        self._meta["j1"] = {"request": request, "raw": {}, "started_at": 0.0}
        return DispatchResult(task_id=request.task_id, worker_job_id="j1",
                              accepted=True)

    def get_task(self, task_id, timeout_s: float = 30.0):
        return self._to_snapshot(dict(INCIDENT_JOB, id="j1"), task_id=task_id)

    def collect_artifacts(self, task_id):
        return []


def test_ledger_records_permission_block_and_verifier_still_rejects(tmp_path: Path):
    """End to end through the plane: warning persisted, verdict rejected, flag raised."""
    store = TaskStore(str(tmp_path / "ledger.db"))
    plane = ControlPlane(_RefusedAdapter(), store=store, policy=AGENT_WORKTREE)
    task = plane.enqueue(
        "produce t67-artifacts/summary.md", str(tmp_path),
        assertions=[ArtifactAssertion("file_exists",
                                      "t67-artifacts/summary.md")],
        policy=AGENT_WORKTREE)
    task_id = task["task_id"]

    plane.dispatch_next("test-owner")
    plane.refresh_known_jobs()

    record = store.get(task_id)
    assert record["state"] == TaskState.FAILED.value
    warnings = [w for w in record["warnings"] if w.startswith("PERMISSION_DENIED:")]
    assert warnings, f"permission refusal not recorded: {record['warnings']}"
    # The verifier rule is untouched: no file, no verification.
    assert record["verdict"] == Verdict.REJECTED.value

    # The operator-facing reason is derivable from the ledger alone.
    flags = _task_attention_flags(record)
    assert "permission_blocked" in flags
    store.close()


def test_warning_is_recorded_once_per_observation(tmp_path: Path):
    store = TaskStore(str(tmp_path / "ledger.db"))
    plane = ControlPlane(_RefusedAdapter(), store=store, policy=AGENT_WORKTREE)
    task = plane.enqueue("x", str(tmp_path), policy=AGENT_WORKTREE,
                         assertions=[ArtifactAssertion("file_exists", "a.txt")])
    plane.dispatch_next("o")
    for _ in range(3):
        plane.refresh_known_jobs()
    warnings = [w for w in store.get(task["task_id"])["warnings"]
                if w.startswith("PERMISSION_DENIED:")]
    assert len(warnings) == 1, f"repeated observation duplicated the warning: {warnings}"
    store.close()


class _UnauthenticatedAdapter(_RefusedAdapter):
    """A Worker that settled without ever having a usable login."""

    name = "stub-unauthenticated"

    def get_task(self, task_id, timeout_s: float = 30.0):
        job = dict(INCIDENT_JOB, id="j1",
                   output={"result": "Authentication required. Please use /login "
                                     "command to sign in to your account"},
                   detail="result: Authentication required. Please use /login")
        return self._to_snapshot(job, task_id=task_id)


def test_unauthenticated_worker_gets_its_own_human_flag(tmp_path: Path):
    """A logged-out Worker needs a human, but not the "grant a permission" remedy."""
    store = TaskStore(str(tmp_path / "ledger.db"))
    plane = ControlPlane(_UnauthenticatedAdapter(), store=store, policy=AGENT_WORKTREE)
    task = plane.enqueue("do the thing", str(tmp_path), policy=AGENT_WORKTREE,
                         assertions=[ArtifactAssertion("file_exists", "a.txt")])
    plane.dispatch_next("o")
    plane.refresh_known_jobs()

    record = store.get(task["task_id"])
    assert record["state"] == TaskState.FAILED.value
    assert any(w.startswith("WORKER_NOT_AUTHENTICATED:") for w in record["warnings"])
    flags = _task_attention_flags(record)
    assert "worker_not_authenticated" in flags
    # Distinct from a permission refusal: granting a tool would not help here.
    assert "permission_blocked" not in flags
    # And LD hands it over instead of retrying a job that cannot authenticate.
    from ld.coordinator import _HUMAN_ATTENTION_FLAGS
    assert "worker_not_authenticated" in _HUMAN_ATTENTION_FLAGS
    # Verifier unchanged: nothing was produced, so nothing is accepted.
    assert record["verdict"] == Verdict.REJECTED.value
    store.close()


# --------------------------------------------------------------------------- #
# SIDE_EFFECT: a reverted finding is history, not a live contradiction
# --------------------------------------------------------------------------- #
def test_track_side_effects_separates_live_from_resolved():
    from controlplane.plane import track_side_effects

    first = track_side_effects(None, ["SIDE_EFFECT:undeclared_local_change:C:\\a#1111"])
    assert first["live"] == ["SIDE_EFFECT:undeclared_local_change:C:\\a#1111"]
    assert first["resolved"] == []

    # The same finding is still there: it stays live, nothing is "resolved".
    same = track_side_effects(first, ["SIDE_EFFECT:undeclared_local_change:C:\\a#1111"])
    assert same["live"] == first["live"] and same["resolved"] == []

    # It stopped reproducing (the agent reverted the file): move to history.
    cleared = track_side_effects(same, [])
    assert cleared["live"] == []
    assert cleared["resolved"] == ["SIDE_EFFECT:undeclared_local_change:C:\\a#1111"]

    # A *different* finding later is live again; the old one stays recorded.
    again = track_side_effects(cleared, ["SIDE_EFFECT:cross_project_change:C:\\b"])
    assert again["live"] == ["SIDE_EFFECT:cross_project_change:C:\\b"]
    assert again["resolved"] == ["SIDE_EFFECT:undeclared_local_change:C:\\a#1111"]


def test_a_live_side_effect_still_rejects_and_a_reverted_one_is_history(tmp_path: Path):
    """The append-only `warnings` list can outlive the violation it describes.

    ``verdict_for`` re-derives from the *current* tree, so a reverted violation
    leaves ``verified`` next to a ``SIDE_EFFECT:`` line. That combination is not
    a contradiction — but it is ambiguous unless the two states are recorded
    separately. The Verifier itself must not be relaxed: while the violation is
    live, the verdict is still ``rejected``.
    """
    from adapters.base import DispatchResult, TaskSnapshot

    cwd = tmp_path / "proj"
    cwd.mkdir()
    # side_effects() compares git status, so the fixture must be a real repo.
    _git_repo(cwd)

    class _Succeeding(_RefusedAdapter):
        name = "stub-succeeding"

        def dispatch(self, request: DispatchRequest):
            self._meta["j1"] = {"request": request, "raw": {}, "started_at": 0.0}
            return DispatchResult(task_id=request.task_id, worker_job_id="j1",
                                  accepted=True)

        def get_task(self, task_id, timeout_s: float = 30.0):
            return TaskSnapshot(task_id=task_id, worker_job_id="j1",
                                state=TaskState.SUCCEEDED, cwd=str(cwd),
                                detail="done")

    from adapters.base import TaskSnapshot
    from controlplane.verify import capture_baseline

    store = TaskStore(str(tmp_path / "ledger.db"))
    plane = ControlPlane(_Succeeding(), store=store, policy=AGENT_WORKTREE)
    assertions = [ArtifactAssertion("file_exists", "a.txt")]
    task = plane.enqueue("produce a.txt", str(cwd), assertions=assertions,
                         policy=AGENT_WORKTREE)
    task_id = task["task_id"]
    plane.dispatch_next("o")
    # A real dispatch captures this baseline; the adapter here is scripted, so do
    # it explicitly -- without a baseline there are no side effects to compare.
    store.update(task_id, baseline=capture_baseline(str(cwd), assertions))

    def observe() -> dict:
        # ``refresh_known_jobs`` stops polling a terminal task, so re-observation
        # goes through the same path the runtime and recovery use.
        return plane._save_snapshot(task_id, TaskSnapshot(
            task_id=task_id, worker_job_id="j1", state=TaskState.SUCCEEDED,
            cwd=str(cwd), detail="done"))

    # An undeclared file appears: a live side effect.
    (cwd / "stray.txt").write_text("oops\n", encoding="utf-8")
    record = observe()
    assert record["verdict"] == Verdict.REJECTED.value
    state = record["metadata"]["side_effect_state"]
    assert state["live"] and state["resolved"] == []
    asserted = [w for w in record["warnings"] if w.startswith("SIDE_EFFECT:")]
    assert asserted == state["live"]

    # The agent removes it again and produces the declared artifact. The verdict
    # may now pass, but the finding must remain visible as history.
    (cwd / "stray.txt").unlink()
    (cwd / "a.txt").write_text("produced\n", encoding="utf-8")
    record = observe()
    state = record["metadata"]["side_effect_state"]
    assert state["live"] == []
    assert state["resolved"] == asserted
    # The append-only warning list still holds the finding, which is exactly the
    # ambiguity this split resolves: `verified` + a historical SIDE_EFFECT line.
    assert asserted[0] in record["warnings"]
    assert record["verdict"] == Verdict.VERIFIED.value
    store.close()


# --------------------------------------------------------------------------- #
# execution contract in the effective prompt
# --------------------------------------------------------------------------- #
def _git_repo(path: Path) -> Path:
    """A registered project must be a real Git root, so make one."""
    import subprocess

    subprocess.run(["git", "init", "-q", str(path)], check=True,
                   capture_output=True, text=True, timeout=60)
    for key, value in (("user.email", "verifier@example.invalid"),
                       ("user.name", "Verifier")):
        subprocess.run(["git", "-C", str(path), "config", key, value],
                       check=True, capture_output=True, text=True, timeout=60)
    (path / "seed.txt").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True,
                   capture_output=True, text=True, timeout=60)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", "seed"],
                   check=True, capture_output=True, text=True, timeout=60)
    return path


def test_effective_prompt_forbids_a_second_worktree(tmp_path: Path):
    _git_repo(tmp_path)
    store = TaskStore(str(tmp_path / "ledger.db"))
    plane = ControlPlane(_RefusedAdapter(), store=store, policy=AGENT_WORKTREE)
    project = plane.register_project("p", str(tmp_path))
    service = ProjectService(plane)

    built = service.build_task_context(project["id"], "do the thing")
    prompt = built.effective_prompt

    assert "Do NOT create an additional git worktree" in prompt
    assert "already the isolated checkout" in prompt
    # And it must tell the agent what to do with a refusal, not how to bypass it.
    assert "no approval prompt can be answered" in prompt
    assert "bypass" not in prompt.lower()
    store.close()


def test_prompt_is_still_deterministic_after_the_contract_was_added(tmp_path: Path):
    _git_repo(tmp_path)
    store = TaskStore(str(tmp_path / "ledger.db"))
    plane = ControlPlane(_RefusedAdapter(), store=store, policy=AGENT_WORKTREE)
    project = plane.register_project("p", str(tmp_path))
    service = ProjectService(plane)
    first = service.build_task_context(project["id"], "task")
    second = service.build_task_context(project["id"], "task")
    assert first.effective_prompt == second.effective_prompt
    assert first.context_version == second.context_version
    store.close()


# --------------------------------------------------------------------------- #
# Phase 4C: read-only cwd probes & non-blocking permission-denial rescue
# --------------------------------------------------------------------------- #
def test_pwd_and_get_location_allowed_while_chained_destructive_commands_denied():
    allow = set(permissions.ALLOW_RULES)
    assert "Bash(pwd)" in allow
    assert "PowerShell(pwd)" in allow
    assert "PowerShell(Get-Location)" in allow

    assert permissions.is_shell_command_allowed("Bash", "pwd") is True
    assert permissions.is_shell_command_allowed("PowerShell", "pwd") is True
    assert permissions.is_shell_command_allowed("PowerShell", "Get-Location") is True

    # Chained, argument-bearing, or destructive commands stay strictly denied
    assert permissions.is_shell_command_allowed("Bash", "pwd && rm -rf /tmp/x") is False
    assert permissions.is_shell_command_allowed("Bash", "pwd; git clean -fdx") is False
    assert permissions.is_shell_command_allowed("Bash", "pwd | cat") is False
    assert permissions.is_shell_command_allowed("Bash", "pwd ..") is False
    assert permissions.is_shell_command_allowed(
        "PowerShell", "Get-Location && Remove-Item -Recurse -Force ."
    ) is False


def test_non_blocking_permission_denial_mention_preserves_verified_delivery(tmp_path: Path):
    """When owned=True and all Verifier assertions pass, a prose denial note is rescued."""
    import subprocess
    from adapters.base import DispatchPolicy, DispatchResult

    repo = _git_repo(tmp_path / "repo_ok")
    (repo / "test_app.py").write_text(
        "from pathlib import Path\n\n"
        "def test_delivered():\n"
        "    assert Path('delivered.txt').read_text(encoding='utf-8').strip() == 'ok-42'\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "add test"], check=True, capture_output=True)

    prose_with_denial_note = (
        "Implemented delivered.txt and committed change (1ad72d3). Tests: 1 passed.\n"
        "Note: an earlier exploratory `git tag` command was denied in unattended mode."
    )

    class _DeliveredWithNoteAdapter(_RefusedAdapter):
        name = "stub-delivered-note"

        def dispatch(self, request: DispatchRequest):
            self._meta["j-ok"] = {"request": request, "raw": {}, "started_at": 0.0}
            (Path(request.cwd) / "delivered.txt").write_text("ok-42\n", encoding="utf-8")
            subprocess.run(["git", "-C", request.cwd, "add", "delivered.txt"], check=True, capture_output=True)
            subprocess.run(["git", "-C", request.cwd, "commit", "-qm", "deliver"], check=True, capture_output=True)
            return DispatchResult(task_id=request.task_id, worker_job_id="j-ok", accepted=True)

        def get_task(self, task_id, timeout_s: float = 30.0):
            job = dict(
                INCIDENT_JOB,
                id="j-ok",
                cwd=str(repo),
                exitCode=0,
                detail="result: Implemented delivered.txt and committed change (1ad72d3).",
                output={"result": prose_with_denial_note},
            )
            return self._to_snapshot(job, task_id=task_id)

    adapter = _DeliveredWithNoteAdapter()
    # Adapter-level strictness is preserved untouched:
    raw_snap = adapter.get_task("probe")
    assert raw_snap.state is TaskState.FAILED
    assert any(w.startswith("PERMISSION_DENIED:") for w in raw_snap.warnings)

    store = TaskStore(str(tmp_path / "ledger.db"))
    try:
        policy = DispatchPolicy(mode="agent", isolation="none")
        plane = ControlPlane(adapter, store=store, policy=policy)
        assertion = ArtifactAssertion(
            kind="command_exit_zero",
            target="pytest-delivered",
            argv=[sys.executable, "-m", "pytest", "-q", "test_app.py"],
            immutable_paths=["test_app.py"],
        )
        task = plane.enqueue("deliver", str(repo), assertions=[assertion], policy=policy)
        plane.dispatch_next("owner")
        plane.refresh_known_jobs()

        rec = store.get(task["task_id"])
        assert rec["state"] == TaskState.SUCCEEDED.value
        assert rec["verdict"] == Verdict.VERIFIED.value
        assert rec["queue_status"] == "complete"
        assert any(
            w.startswith("PERMISSION_DENIED_NON_BLOCKING_WARNING:") for w in rec["warnings"]
        )
        assert not any(w.startswith("PERMISSION_DENIED:") for w in rec["warnings"])
        assert "permission_blocked" not in _task_attention_flags(rec)
    finally:
        store.close()


def test_permission_denial_stays_failed_rejected_on_unowned_or_failed_assertion_or_nonzero_exit(
    tmp_path: Path,
):
    """Fail-closed: unowned (empty-handed), failed assertion, or non-zero exit stays FAILED/REJECTED."""
    import subprocess
    from adapters.base import DispatchPolicy, DispatchResult

    # Subcase 1: owned=False (only negative git_clean assertion, zero changes delivered)
    repo_noop = _git_repo(tmp_path / "repo_noop")

    class _NoopDenialAdapter(_RefusedAdapter):
        name = "stub-noop-denial"

        def dispatch(self, request: DispatchRequest):
            self._meta["j-noop"] = {"request": request, "raw": {}, "started_at": 0.0}
            return DispatchResult(task_id=request.task_id, worker_job_id="j-noop", accepted=True)

        def get_task(self, task_id, timeout_s: float = 30.0):
            job = dict(
                INCIDENT_JOB,
                id="j-noop",
                cwd=str(repo_noop),
                exitCode=0,
                output={"result": "The command was denied."},
            )
            return self._to_snapshot(job, task_id=task_id)

    store1 = TaskStore(str(tmp_path / "ledger1.db"))
    try:
        pol = DispatchPolicy(mode="agent", isolation="none")
        plane1 = ControlPlane(_NoopDenialAdapter(), store=store1, policy=pol)
        t1 = plane1.enqueue(
            "noop", str(repo_noop), assertions=[ArtifactAssertion("git_clean", "")], policy=pol
        )
        plane1.dispatch_next("o")
        plane1.refresh_known_jobs()
        r1 = store1.get(t1["task_id"])
        assert r1["state"] == TaskState.FAILED.value
        assert r1["verdict"] == Verdict.REJECTED.value
        assert any(w.startswith("PERMISSION_DENIED:") for w in r1["warnings"])
    finally:
        store1.close()

    # Subcase 2: file changed (owned=True), but required assertion FAILS
    repo_fail = _git_repo(tmp_path / "repo_fail")

    class _WrongContentDenialAdapter(_RefusedAdapter):
        name = "stub-wrong-denial"

        def dispatch(self, request: DispatchRequest):
            self._meta["j-wrong"] = {"request": request, "raw": {}, "started_at": 0.0}
            (Path(request.cwd) / "out.txt").write_text("wrong-value\n", encoding="utf-8")
            return DispatchResult(task_id=request.task_id, worker_job_id="j-wrong", accepted=True)

        def get_task(self, task_id, timeout_s: float = 30.0):
            job = dict(
                INCIDENT_JOB,
                id="j-wrong",
                cwd=str(repo_fail),
                exitCode=0,
                output={"result": "The command was denied."},
            )
            return self._to_snapshot(job, task_id=task_id)

    store2 = TaskStore(str(tmp_path / "ledger2.db"))
    try:
        pol = DispatchPolicy(mode="agent", isolation="none")
        plane2 = ControlPlane(_WrongContentDenialAdapter(), store=store2, policy=pol)
        t2 = plane2.enqueue(
            "wrong",
            str(repo_fail),
            assertions=[ArtifactAssertion("file_contains", "out.txt", "expected-value")],
            policy=pol,
        )
        plane2.dispatch_next("o")
        plane2.refresh_known_jobs()
        r2 = store2.get(t2["task_id"])
        assert r2["state"] == TaskState.FAILED.value
        assert r2["verdict"] == Verdict.REJECTED.value
        assert any(w.startswith("PERMISSION_DENIED:") for w in r2["warnings"])
    finally:
        store2.close()

    # Subcase 3: file changed + assertion passes, BUT Worker process exitCode != 0
    repo_crash = _git_repo(tmp_path / "repo_crash")

    class _CrashExitAdapter(_RefusedAdapter):
        name = "stub-crash-denial"

        def dispatch(self, request: DispatchRequest):
            self._meta["j-crash"] = {"request": request, "raw": {}, "started_at": 0.0}
            (Path(request.cwd) / "ok.txt").write_text("expected-value\n", encoding="utf-8")
            subprocess.run(["git", "-C", request.cwd, "add", "ok.txt"], check=True, capture_output=True)
            subprocess.run(["git", "-C", request.cwd, "commit", "-qm", "ok"], check=True, capture_output=True)
            return DispatchResult(task_id=request.task_id, worker_job_id="j-crash", accepted=True)

        def get_task(self, task_id, timeout_s: float = 30.0):
            job = dict(
                INCIDENT_JOB,
                id="j-crash",
                cwd=str(repo_crash),
                exitCode=1,
                output={"result": "The command was denied."},
            )
            return self._to_snapshot(job, task_id=task_id)

    store3 = TaskStore(str(tmp_path / "ledger3.db"))
    try:
        pol = DispatchPolicy(mode="agent", isolation="none")
        plane3 = ControlPlane(_CrashExitAdapter(), store=store3, policy=pol)
        t3 = plane3.enqueue(
            "crash",
            str(repo_crash),
            assertions=[ArtifactAssertion("file_contains", "ok.txt", "expected-value")],
            policy=pol,
        )
        plane3.dispatch_next("o")
        plane3.refresh_known_jobs()
        r3 = store3.get(t3["task_id"])
        assert r3["state"] == TaskState.FAILED.value
        assert r3["verdict"] == Verdict.REJECTED.value
        assert any(w.startswith("PERMISSION_DENIED:") for w in r3["warnings"])
    finally:
        store3.close()

