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
    extract_scope_paths,
    is_hard_constraint,
    normalize_scope_path,
)
from controlplane.store import TaskStore

#: Default character budget for the injected context (not counting the task
#: itself). ~6k chars is roughly 1.5k tokens: enough for background + constraints
#: + a handful of knowledge entries, small enough to stay cheap per dispatch.
DEFAULT_CONTEXT_BUDGET = 6000

#: Deterministic Tier 2 (candidate / unverified) injection hard caps.
#: Tier 1 (verified architecture contracts, constraints & verified knowledge)
#: is selected first and is never crowded out by historical candidates.
DEFAULT_MAX_CANDIDATE_ENTRIES = 3
DEFAULT_MAX_CANDIDATE_CHARS = 1200
DEFAULT_MAX_CANDIDATE_BODY_CHARS = 400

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
    governance: dict = field(default_factory=dict)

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
            "governance": dict(self.governance),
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
    """Builds the effective prompt for one project task (strictly read-only)."""

    def __init__(self, store: TaskStore, *,
                 budget_chars: int = DEFAULT_CONTEXT_BUDGET,
                 max_candidate_entries: int = DEFAULT_MAX_CANDIDATE_ENTRIES,
                 max_candidate_chars: int = DEFAULT_MAX_CANDIDATE_CHARS,
                 max_candidate_body_chars: int = DEFAULT_MAX_CANDIDATE_BODY_CHARS):
        self.store = store
        self.context = ProjectContextStore(store)
        self.budget_chars = budget_chars
        self.max_candidate_entries = max_candidate_entries
        self.max_candidate_chars = max_candidate_chars
        self.max_candidate_body_chars = max_candidate_body_chars

    # ------------------------------------------------------------------ #
    # relevance
    # ------------------------------------------------------------------ #
    def _score(self, entry: dict, task_tokens: set[str],
               wanted_tags: set[str],
               declared_scopes: set[str] | None = None) -> float:
        """Cheap, explainable relevance: scope & tags first, then keyword overlap.

        No embeddings, no vector store. A wrong ranking costs a slightly less
        useful prompt, never a wrong decision, because hard constraints bypass
        ranking entirely.
        """
        score = 0.0
        tags = {t.lower() for t in (entry.get("tags") or [])}
        if declared_scopes:
            entry_scopes = set(extract_scope_paths(entry.get("tags") or []))
            overlap_scopes = entry_scopes & declared_scopes
            if overlap_scopes:
                score += 6.0 * len(overlap_scopes)
        if wanted_tags:
            score += 3.0 * len(tags & wanted_tags)
        overlap = _tokens(_entry_text(entry)) & task_tokens
        score += min(len(overlap), 8) * 0.5
        if entry.get("verification") == "verified":
            score += 1.0
        return score

    @staticmethod
    def _truncate_candidate_body(body: str, limit: int) -> str:
        text = str(body or "").strip()
        if len(text) <= limit:
            return text
        suffix = "...[truncated]"
        cut = max(1, limit - len(suffix))
        return text[:cut].rstrip() + suffix

    def _select(self, entries: list[dict], task_tokens: set[str],
                wanted_tags: set[str], budget: int, *,
                declared_scopes: set[str] | None = None) -> tuple[list[dict], list[str]]:
        """Pick entries for one kind within ``budget`` characters."""
        warnings: list[str] = []
        if not entries:
            return [], warnings
        ranked = sorted(
            entries,
            key=lambda e: (-self._score(e, task_tokens, wanted_tags, declared_scopes),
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
    # build (strictly read-only on Project Context)
    # ------------------------------------------------------------------ #
    def build(self, project_id: str, task: str, *,
              tags: Iterable[str] = (),
              prerequisites: Iterable[str] = (),
              require_verified_constraints: bool = False,
              workspace_id: str | None = None,
              extra_references: Iterable[str] = (),
              budget_chars: int | None = None,
              isolation: str | None = None,
              target_paths: Iterable[str] = (),
              max_candidate_entries: int | None = None,
              max_candidate_chars: int | None = None,
              max_candidate_body_chars: int | None = None) -> BuiltContext:
        """Build the effective prompt, or report why it cannot be built.

        Strictly read-only with respect to Project Context: never mutates
        lifecycle status in SQLite during prompt construction.

        Stratified injection:
        * **Tier 1** (``verified`` constraints + ``verified`` architecture /
          background / decisions / knowledge / progress) is selected first and
          cannot be crowded out by candidates.
        * **Tier 2** (``candidate`` / ``unverified`` entries) is filtered to
          ``lifecycle_status == 'active'``, gated by declared target scope when
          target paths/scopes are provided (excluding unrelated ``m2-auto``
          candidates), and bounded by deterministic entry-count and character
          hard caps.
        """
        project = self.store.get_project(project_id)
        if not project:
            raise KeyError(f"no project {project_id}")
        if not project.get("active"):
            raise ValueError(f"project is disabled: {project.get('name')}")

        budget = int(budget_chars or self.budget_chars)
        wanted_tags = {t.lower() for t in tags if str(t).strip()}
        declared_scopes = {
            p for p in (normalize_scope_path(p) for p in target_paths) if p
        } | set(extract_scope_paths(tags))
        task_tokens = _tokens(task)
        ctx = self.context.get_project_context(project_id, include_inactive=False)
        active_entries = [
            e for e in ctx["entries"]
            if (e.get("lifecycle_status") or "active") == "active"
        ]
        by_kind: dict[str, list[dict]] = {}
        for entry in active_entries:
            by_kind.setdefault(entry["kind"], []).append(entry)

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
        verified_entries = [e for e in active_entries if e["verification"] == "verified"]
        verified_tags = {t.lower() for e in verified_entries for t in (e.get("tags") or [])}
        for tag in prerequisites:
            if str(tag).lower() not in verified_tags:
                gaps.append(
                    f"prerequisite {tag!r} has no verified project context entry")

        hard = [e for e in active_entries if is_hard_constraint(e)]
        if require_verified_constraints and not hard:
            gaps.append(
                "task declares require_verified_constraints but the project has no "
                "verified constraint entry")

        # -- Tier 1 selection (verified contracts & verified knowledge) -- #
        sections: dict[str, list[dict]] = {kind: [] for kind in RENDER_ORDER}
        tier2_pool: list[tuple[str, dict]] = []
        for kind in SECTION_ORDER:
            entries = by_kind.get(kind, [])
            if kind == "constraints":
                # Only verified constraints are policy. They are injected in
                # full even when that exceeds the ordinary relevance budget;
                # silently dropping one would change the project's rules.
                sections["constraints"] = [
                    entry for entry in entries if is_hard_constraint(entry)]
                for entry in entries:
                    if not is_hard_constraint(entry):
                        tier2_pool.append(("unverified_constraints", entry))
                continue
            tier1 = [e for e in entries if e.get("verification") == "verified"]
            tier2 = [e for e in entries if e.get("verification") != "verified"]
            share = KIND_BUDGET_SHARE.get(kind, 0.1)
            chosen_t1, kind_warnings = self._select(
                tier1, task_tokens, wanted_tags, max(200, int(budget * share)),
                declared_scopes=declared_scopes)
            sections[kind] = chosen_t1
            warnings.extend(kind_warnings)
            for entry in tier2:
                tier2_pool.append((kind, entry))

        # -- Tier 2 selection (scope gate + deterministic hard caps) ----- #
        cand_entry_limit = max(
            0, int(self.max_candidate_entries if max_candidate_entries is None
                   else max_candidate_entries))
        cand_char_limit = max(
            0, int(self.max_candidate_chars if max_candidate_chars is None
                   else max_candidate_chars))
        cand_body_limit = max(
            40, int(self.max_candidate_body_chars if max_candidate_body_chars is None
                    else max_candidate_body_chars))
        effective_cand_chars = (
            min(cand_char_limit, max(200, budget)) if cand_char_limit > 0 else 0
        )

        scope_filtered = 0
        eligible_tier2: list[tuple[int, float, float, str, str, str, dict]] = []
        for section_name, entry in tier2_pool:
            entry_tags = entry.get("tags") or []
            is_auto = "m2-auto" in entry_tags
            entry_scopes = set(extract_scope_paths(entry_tags))
            overlap_count = (
                len(entry_scopes & declared_scopes) if declared_scopes else 0
            )
            if declared_scopes and is_auto and overlap_count == 0:
                scope_filtered += 1
                continue
            rel_score = self._score(
                entry, task_tokens, wanted_tags, declared_scopes)
            updated_at = float(entry.get("updated_at") or 0.0)
            eligible_tier2.append((
                overlap_count,
                rel_score,
                updated_at,
                str(entry.get("title") or ""),
                str(entry.get("id") or ""),
                section_name,
                entry,
            ))

        # Higher scope overlap first, then relevance score, then recency,
        # then deterministic tie-breakers (title, id).
        eligible_tier2.sort(
            key=lambda row: (-row[0], -row[1], -row[2], row[3], row[4]))

        tier2_chosen = 0
        tier2_chars = 0
        cap_omitted = 0
        for _, _, _, _, _, section_name, entry in eligible_tier2:
            if tier2_chosen >= cand_entry_limit:
                cap_omitted += 1
                continue
            rendered_body = self._truncate_candidate_body(
                str(entry.get("body") or ""), cand_body_limit)
            cost = len(str(entry.get("title") or "")) + len(rendered_body) + 8
            if effective_cand_chars <= 0 or tier2_chars + cost > effective_cand_chars:
                cap_omitted += 1
                continue
            copy_entry = dict(entry)
            copy_entry["body"] = rendered_body
            sections[section_name].append(copy_entry)
            tier2_chosen += 1
            tier2_chars += cost

        if scope_filtered:
            warnings.append(
                f"candidate scope gate filtered {scope_filtered} unrelated "
                f"m2-auto entry(ies) (declared scopes: "
                + ", ".join(sorted(declared_scopes)) + ")")
        if cap_omitted:
            warnings.append(
                f"candidate tier cap omitted {cap_omitted} entry(ies) "
                f"(limit={cand_entry_limit} entries, {effective_cand_chars} chars)")

        tier1_count = sum(
            1 for entries in sections.values() for e in entries
            if e.get("verification") == "verified"
        )
        used_refs: list[str] = []
        for kind in RENDER_ORDER:
            for entry in sections.get(kind) or []:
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
            governance={
                "tier1_count": tier1_count,
                "tier2_count": tier2_chosen,
                "tier2_chars": tier2_chars,
                "scope_filtered": scope_filtered,
                "cap_omitted": cap_omitted,
                "declared_scopes": sorted(declared_scopes),
                "max_candidate_entries": cand_entry_limit,
                "max_candidate_chars": effective_cand_chars,
            },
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
