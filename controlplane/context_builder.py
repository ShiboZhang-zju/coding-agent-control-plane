"""Turn a project task into the exact prompt a coding agent will receive (M1).

The problem this solves
-----------------------
`ControlPlane.enqueue()` takes a prompt string. A fresh coding-agent session has
no idea what the project already knows, so it re-explores settled facts, or worse,
violates a constraint nobody told it about. This module builds the prompt *before*
the task enters the queue, from the project's durable context, and freezes it.

Contract
--------
* **Bounded.** A fixed section layout with a character budget. We never dump the
  whole project knowledge base into a prompt.
* **Deterministic.** Same context version + same task => byte-identical prompt.
  That is what makes the recorded ``effective_prompt`` auditable.
* **Fail-closed on prerequisites.** If a declared prerequisite (a required tag, a
  verified constraint, an existing workspace) is missing, the build returns
  ``blocked=True`` with explicit gaps. It never invents the missing fact.
* **Traceable.** The result carries ``context_version`` and the exact entry ids
  used, both of which are persisted on the work item.
* **Frozen.** The prompt is built once, at submit time. Later context edits do
  not rewrite queued work — see :func:`controlplane.project_service.submit_project_task`.

This module knows nothing about CodeBuddy or any other worker: it produces text
and metadata, and the control plane dispatches it.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from controlplane.project_context import (
    ProjectContextStore,
    is_hard_constraint,
)
from controlplane.store import TaskStore

#: Default character budget for the injected context (not counting the task
#: itself). ~6k chars is roughly 1.5k tokens: enough for background + constraints
#: + a handful of knowledge entries, small enough to stay cheap per dispatch.
DEFAULT_CONTEXT_BUDGET = 6000

#: Per-kind share of the budget. Constraints are exempt (always complete).
KIND_BUDGET_SHARE = {
    "background": 0.20,
    "architecture": 0.15,
    "constraints": 0.25,
    "progress": 0.15,
    "knowledge": 0.20,
    "decisions": 0.05,
}

#: Order sections appear in the prompt. Stable on purpose.
SECTION_ORDER = ("background", "constraints", "architecture", "knowledge",
                 "progress", "decisions")
RENDER_ORDER = ("background", "constraints", "unverified_constraints",
                "architecture", "knowledge", "progress", "decisions")

_WORD_RE = re.compile(r"[A-Za-z0-9_\-]{3,}|[\u4e00-\u9fff]{2,}")

#: Execution contract appended to every effective prompt.  Two failures made it
#: necessary:
#:
#: * tasks whose text asked the agent to "create a new independent git worktree"
#:   while the Worker *already* runs the job inside an isolated worktree — the
#:   agent then either nested a second worktree or refused to act at all;
#: * unattended sessions have no approval prompt, so a tool that needs one is
#:   denied.  Saying "a refused tool is a hard stop, report it" keeps a half
#:   executed task from being reported as complete.
#:
#: It is plain text like the rest of the prompt, so it stays byte-identical for
#: the same context version (auditability) and knows nothing about a vendor.
#:
#: The *first* paragraph must match the DispatchPolicy that will actually be
#: used: claiming "your directory is already isolated" when the task runs with
#: ``isolation="none"`` is simply false, and an agent that believes it is in a
#: disposable worktree will happily modify the real checkout.  Only
#: ``isolation="worktree"`` may assert isolation; every other value (including
#: unknown ones) must state the opposite.
_ISOLATED_DIRECTORY = (
    "- Workspace isolation is provided by the control plane / Worker: your working "
    "directory is already the isolated checkout for this task. Do NOT create an "
    "additional git worktree, clone the repository again, or switch the main "
    "checkout's branch; work in place inside the current working directory.",)
_UNISOLATED_DIRECTORY = (
    "- Do NOT assume isolation: this task was dispatched with isolation=none, so "
    "your working directory is the project checkout itself, not a disposable "
    "worktree. Nothing outside your declared artifacts will be rolled back. Do "
    "not create a git worktree or clone the repository; work in place inside the "
    "current working directory and touch nothing else.",)

_WORKSPACE_CONTRACT_REST = (
    "- Commit your own work inside that working directory. Never push, and never "
    "modify a checkout outside it.",
    "- Your session is unattended: no approval prompt can be answered. If a tool "
    "call is refused for permissions, stop and report the refusal verbatim "
    "instead of working around it — a partially executed task must not be "
    "reported as finished.",
    # Measured: `git add -A && git commit -m x` is refused while the same two
    # commands run as separate calls are allowed, because the permission rule is
    # matched against a single command. Chaining therefore looks like a
    # permission failure to the agent and to the operator.
    "- Run one simple command per shell call. Do not chain commands with `&&`, "
    "`;` or `|`; issue separate calls instead — a chained command cannot be "
    "matched by the permission rules and will be refused.",
)


def workspace_contract(isolation: str | None) -> tuple[str, ...]:
    """The contract lines for a dispatch with this ``isolation`` value.

    Only an explicit ``worktree`` policy may tell the agent its directory is
    already isolated. A missing/unknown value is treated as *not* isolated: the
    cost of a wrong "you are sandboxed" claim (silent edits to the real
    checkout) is much higher than the cost of a wrong "you are not".
    """
    head = (_ISOLATED_DIRECTORY if (isolation or "").strip().lower() == "worktree"
            else _UNISOLATED_DIRECTORY)
    return head + _WORKSPACE_CONTRACT_REST


#: Backwards-compatible name for the isolated form. Callers that have a policy
#: must use :func:`workspace_contract` instead of hard-coding this.
WORKSPACE_CONTRACT = workspace_contract("worktree")


class ContextBuildBlocked(RuntimeError):
    """The task cannot be dispatched: required project knowledge is missing."""

    def __init__(self, gaps: list[str], built: "BuiltContext | None" = None):
        super().__init__("context build blocked: " + "; ".join(gaps))
        self.gaps = gaps
        self.built = built


@dataclass
class BuiltContext:
    """Result of a context build — everything the ledger needs to stay honest."""

    project_id: str
    original_task: str
    effective_prompt: str
    context_version: int
    entry_refs: list[str] = field(default_factory=list)
    sections: dict[str, list[str]] = field(default_factory=dict)
    gaps: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    blocked: bool = False
    workspace_id: str | None = None
    workspace_root: str | None = None

    def to_dict(self) -> dict:
        return {
            "project_id": self.project_id,
            "original_task": self.original_task,
            "effective_prompt": self.effective_prompt,
            "context_version": self.context_version,
            "context_entry_refs": list(self.entry_refs),
            "sections": {k: list(v) for k, v in self.sections.items()},
            "gaps": list(self.gaps),
            "warnings": list(self.warnings),
            "blocked": self.blocked,
            "workspace_id": self.workspace_id,
            "workspace_root": self.workspace_root,
        }


def _tokens(text: str) -> set[str]:
    out: set[str] = set()
    for match in _WORD_RE.finditer(text or ""):
        token = match.group(0).lower()
        if "\u4e00" <= token[0] <= "\u9fff":
            for index in range(len(token) - 1):
                out.add(token[index:index + 2])
        else:
            out.add(token)
    return out


def _entry_text(entry: dict) -> str:
    return f"{entry.get('title', '')} {entry.get('body', '')} " \
           f"{' '.join(entry.get('tags') or [])}"


class ContextBuilder:
    """Builds the effective prompt for one project task."""

    def __init__(self, store: TaskStore, *,
                 budget_chars: int = DEFAULT_CONTEXT_BUDGET):
        self.store = store
        self.context = ProjectContextStore(store)
        self.budget_chars = budget_chars

    # ------------------------------------------------------------------ #
    # relevance
    # ------------------------------------------------------------------ #
    def _score(self, entry: dict, task_tokens: set[str],
               wanted_tags: set[str]) -> float:
        """Cheap, explainable relevance: tags first, then keyword overlap.

        No embeddings, no vector store. A wrong ranking costs a slightly less
        useful prompt, never a wrong decision, because hard constraints bypass
        ranking entirely.
        """
        score = 0.0
        tags = {t.lower() for t in (entry.get("tags") or [])}
        if wanted_tags:
            score += 3.0 * len(tags & wanted_tags)
        overlap = _tokens(_entry_text(entry)) & task_tokens
        score += min(len(overlap), 8) * 0.5
        if entry.get("verification") == "verified":
            score += 1.0
        return score

    def _select(self, entries: list[dict], task_tokens: set[str],
                wanted_tags: set[str], budget: int) -> tuple[list[dict], list[str]]:
        """Pick entries for one kind within ``budget`` characters."""
        warnings: list[str] = []
        if not entries:
            return [], warnings
        ranked = sorted(
            entries,
            key=lambda e: (-self._score(e, task_tokens, wanted_tags),
                           e.get("title") or ""))
        chosen: list[dict] = []
        used = 0
        for entry in ranked:
            cost = len(entry.get("title") or "") + len(entry.get("body") or "") + 8
            if used + cost > budget and chosen:
                warnings.append(
                    f"context budget reached for kind={entry['kind']}: "
                    f"{len(ranked) - len(chosen)} entry(ies) omitted")
                break
            chosen.append(entry)
            used += cost
        return chosen, warnings

    # ------------------------------------------------------------------ #
    # build
    # ------------------------------------------------------------------ #
    def build(self, project_id: str, task: str, *,
              tags: Iterable[str] = (),
              prerequisites: Iterable[str] = (),
              require_verified_constraints: bool = False,
              workspace_id: str | None = None,
              extra_references: Iterable[str] = (),
              budget_chars: int | None = None,
              isolation: str | None = None) -> BuiltContext:
        """Build the effective prompt, or report why it cannot be built.

        ``prerequisites`` are tags that must exist as *verified* entries. A
        missing one is a gap, not something to paper over.

        ``isolation`` is the dispatch policy's isolation mode (``"worktree"`` /
        ``"none"``).  It only decides which execution contract is rendered; it
        does not change selection, so a preview and a submission with the same
        policy produce the same bytes.
        """
        project = self.store.get_project(project_id)
        if not project:
            raise KeyError(f"no project {project_id}")
        if not project.get("active"):
            raise ValueError(f"project is disabled: {project.get('name')}")

        budget = int(budget_chars or self.budget_chars)
        wanted_tags = {t.lower() for t in tags if str(t).strip()}
        task_tokens = _tokens(task)
        ctx = self.context.get_project_context(project_id)
        by_kind = ctx["by_kind"]

        gaps: list[str] = []
        warnings: list[str] = []

        # -- workspace prerequisite (real, checkable) -------------------- #
        workspace = self._resolve_workspace(project, workspace_id)
        root = Path(workspace["local_root"])
        if not root.is_dir():
            gaps.append(f"workspace root does not exist: {root}")
        if workspace.get("node_id") != "local":
            gaps.append(
                f"workspace {workspace['id']} is on node {workspace.get('node_id')!r}; "
                "remote execution is not implemented (M5)")

        # -- declared prerequisites ------------------------------------- #
        verified_entries = [e for e in ctx["entries"] if e["verification"] == "verified"]
        verified_tags = {t.lower() for e in verified_entries for t in (e.get("tags") or [])}
        for tag in prerequisites:
            if str(tag).lower() not in verified_tags:
                gaps.append(
                    f"prerequisite {tag!r} has no verified project context entry")

        hard = [e for e in ctx["entries"] if is_hard_constraint(e)]
        if require_verified_constraints and not hard:
            gaps.append(
                "task declares require_verified_constraints but the project has no "
                "verified constraint entry")

        # -- selection --------------------------------------------------- #
        sections: dict[str, list[dict]] = {}
        for kind in SECTION_ORDER:
            entries = by_kind.get(kind, [])
            if kind == "constraints":
                # Only verified constraints are policy.  They are injected in
                # full even when that exceeds the ordinary relevance budget;
                # silently dropping one would change the project's rules.
                sections[kind] = [
                    entry for entry in entries if is_hard_constraint(entry)]
                notes, kind_warnings = self._select(
                    [entry for entry in entries
                     if not is_hard_constraint(entry)],
                    task_tokens, wanted_tags,
                    max(200, int(budget * KIND_BUDGET_SHARE["constraints"])))
                sections["unverified_constraints"] = notes
                warnings.extend(kind_warnings)
                continue
            share = KIND_BUDGET_SHARE.get(kind, 0.1)
            chosen, kind_warnings = self._select(
                entries, task_tokens, wanted_tags, max(200, int(budget * share)))
            sections[kind] = chosen
            warnings.extend(kind_warnings)

        used_refs: list[str] = []
        for kind, entries in sections.items():
            for entry in entries:
                if entry["id"] not in used_refs:
                    used_refs.append(entry["id"])

        prompt = self._render(task, sections, extra_references, gaps, warnings,
                              isolation=isolation)
        built = BuiltContext(
            project_id=project_id,
            original_task=task,
            effective_prompt=prompt,
            context_version=ctx["version"],
            entry_refs=used_refs,
            sections={k: [e["id"] for e in v] for k, v in sections.items()},
            gaps=gaps,
            warnings=warnings,
            blocked=bool(gaps),
            workspace_id=workspace["id"],
            workspace_root=str(root),
        )
        return built

    def _resolve_workspace(self, project: dict, workspace_id: str | None) -> dict:
        if workspace_id:
            for ws in self.store.workspaces(project["id"]):
                if ws["id"] == workspace_id:
                    return ws
            raise KeyError(f"no workspace {workspace_id} for project {project['id']}")
        ws = self.store.default_workspace(project["id"])
        if ws:
            return ws
        # A ledger written before the workspace table existed: derive it now.
        return self.store.ensure_default_workspace(project["id"])

    # ------------------------------------------------------------------ #
    # rendering
    # ------------------------------------------------------------------ #
    def _render(self, task: str, sections: dict[str, list[dict]],
                extra_references: Iterable[str], gaps: list[str],
                warnings: list[str], *, isolation: str | None = None) -> str:
        """Fixed layout. Section headers are ASCII so the prompt is stable."""
        out: list[str] = []
        out.append("# TASK")
        out.append(task.strip())
        out.append("")

        titles = {
            "background": "PROJECT BACKGROUND",
            "constraints": "VERIFIED HARD CONSTRAINTS (must be obeyed)",
            "unverified_constraints": (
                "UNVERIFIED CONSTRAINTS / NOTES (not mandatory)"),
            "architecture": "ARCHITECTURE",
            "knowledge": "PROJECT KNOWLEDGE (verification-labelled)",
            "progress": "PROJECT PROGRESS / PRECONDITIONS",
            "decisions": "DECISIONS AND RATIONALE",
        }
        for kind in RENDER_ORDER:
            entries = sections.get(kind) or []
            if not entries:
                continue
            out.append(f"# {titles[kind]}")
            for entry in entries:
                label = entry.get("verification")
                marker = "" if label == "verified" else f" [{label.upper()}]"
                out.append(f"- {entry['title']}{marker}: {entry['body'].strip()}")
            out.append("")

        refs = [str(r) for r in extra_references if str(r).strip()]
        if refs:
            out.append("# REFERENCES")
            out.extend(f"- {r}" for r in refs)
            out.append("")

        if gaps:
            out.append("# BLOCKING GAPS (do not guess these)")
            out.extend(f"- {g}" for g in gaps)
            out.append("")

        if warnings:
            out.append("# CONTEXT NOTES")
            out.extend(f"- {w}" for w in warnings)
            out.append("")

        out.append("# RULES")
        out.append("- Obey every VERIFIED HARD CONSTRAINT above; if one conflicts "
                   "with the task, stop and report the conflict instead of working "
                   "around it.")
        out.append("- UNVERIFIED CONSTRAINTS / NOTES are not mandatory rules and "
                   "must not satisfy a verified prerequisite.")
        out.append("- Entries marked [CANDIDATE] or [UNVERIFIED] are unconfirmed: "
                   "verify them before relying on them.")
        out.append("- Do not invent project facts that are not stated above.")
        out.extend(workspace_contract(isolation))
        return "\n".join(out).rstrip() + "\n"


def build_context(store: TaskStore, project_id: str, task: str, **kwargs) -> BuiltContext:
    """Module-level convenience wrapper."""
    return ContextBuilder(store).build(project_id, task, **kwargs)
