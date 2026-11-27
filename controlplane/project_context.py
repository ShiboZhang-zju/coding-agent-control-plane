"""Durable, versioned, per-project knowledge store (M1).

Why this exists
---------------
A coding-agent session is disposable: it dies with the process, the machine, or
the next `codebuddy --serve` restart. What must *not* die is what the project
already knows — its background, its hard constraints, the conclusions previous
sessions paid for. This module is that memory, and it is deliberately **not** an
agent: there is no resident LLM per project, only rows in the same SQLite ledger
the control plane already uses.

Design rules
------------
1. **Project isolation.** Every read and write is keyed by ``project_id``. There
   is no API that returns entries across projects, so a builder bug cannot leak
   project A's constraints into project B's prompt.
2. **Optimistic concurrency.** Updates carry ``expected_version`` and are applied
   with a compare-and-swap; a stale writer gets ``None`` instead of silently
   overwriting a newer fact. Every successful update also writes a revision row
   holding the *previous* snapshot, so history is auditable.
3. **Provenance.** Each entry records ``source`` (who/what produced it),
   ``evidence_refs`` (paths under ``evidence/``) and timestamps.
4. **Verification state.** ``verified`` / ``candidate`` / ``unverified``. Only
   ``verified`` entries may be injected as hard constraints — see
   :func:`is_hard_constraint`. An agent's guess must never become policy.
5. **Security domain.** ``local`` (restricted to this machine/network) vs
   ``shareable`` (a summary safe to hand to another node). Nothing here syncs
   anything anywhere; the flag only lets a future M5 sync refuse to move
   restricted rows.

Progress is *not* stored here as authoritative task state: task status is derived
from the ledger by :mod:`controlplane.project_service`. ``progress`` entries hold
the human/agent narrative (blockers, next steps), never a second source of truth
for "did task X succeed".
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from controlplane.store import TaskStore
if str(Path(__file__).resolve().parent.parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import winproc  # noqa: E402  (hidden console children)

# --------------------------------------------------------------------------- #
# controlled vocabularies
# --------------------------------------------------------------------------- #
#: Knowledge kinds. Fixed set: a free-form kind would make the builder's budget
#: allocation and the "hard constraint" rule impossible to reason about.
KINDS = ("background", "architecture", "constraints", "progress",
         "knowledge", "decisions")

#: Verification states, weakest to strongest.
VERIFICATIONS = ("unverified", "candidate", "verified")

#: Candidate/entry lifecycle states (orthogonal to verification so the three-
#: state verification vocabulary and Markdown/Dashboard contracts stay stable).
LIFECYCLE_STATUSES = ("active", "stale", "superseded")

#: Security domains. ``local`` must not leave the machine; ``shareable`` is a
#: summary that a future distributed stage may replicate.
SECURITY_DOMAINS = ("local", "shareable")

#: Kinds whose entries are *always* injected when verified, because dropping a
#: hard constraint silently is worse than exceeding the prompt budget.
MANDATORY_KINDS = ("constraints",)

_EPHEMERAL_ID_RE = re.compile(
    r"\b(?:cp-[0-9a-f]{6,}|at-[0-9a-f]{6,}|ctx-[0-9a-f]{6,}|job-[A-Za-z0-9_-]+)\b",
    re.IGNORECASE,
)
_WHITESPACE_RE = re.compile(r"\s+")
_HEX_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$", re.IGNORECASE)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)


def normalize_scope_path(raw: str) -> str:
    """Normalize a repository-relative scope path into stable POSIX form.

    Returns an empty string for empty, absolute or parent-escaping inputs so
    scope tags remain safe, deterministic keys.
    """
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        return ""
    while text.startswith("./"):
        text = text[2:]
    text = text.rstrip("/")
    if not text or text.startswith("/") or (len(text) >= 2 and text[1] == ":"):
        return ""
    parts = PurePosixPath(text).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        return ""
    return "/".join(parts)


def extract_scope_paths(tags: Iterable[str]) -> tuple[str, ...]:
    """Extract sorted, unique normalized repo paths from ``scope:<path>`` tags."""
    found: set[str] = set()
    for tag in tags or ():
        raw = str(tag or "").strip()
        if raw.lower().startswith("scope:"):
            norm = normalize_scope_path(raw[6:])
            if norm:
                found.add(norm)
    return tuple(sorted(found))


def extract_source_commit(tags: Iterable[str]) -> str | None:
    """Extract the git commit SHA recorded in ``source-commit:<sha>`` tags."""
    for tag in tags or ():
        raw = str(tag or "").strip()
        if raw.lower().startswith("source-commit:"):
            sha = raw.split(":", 1)[1].strip()
            if _HEX_SHA_RE.match(sha):
                return sha
    return None


def extract_target_hashes(tags: Iterable[str]) -> list[tuple[str, str]]:
    """Extract ``(rel_path, sha256)`` pairs from ``target-sha256:<sha>:<path>`` tags."""
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for tag in tags or ():
        raw = str(tag or "").strip()
        if not raw.lower().startswith("target-sha256:"):
            continue
        parts = raw.split(":", 2)
        if len(parts) != 3:
            continue
        sha, rel = parts[1].strip().lower(), normalize_scope_path(parts[2])
        if _SHA256_RE.match(sha) and rel and (rel, sha) not in seen:
            seen.add((rel, sha))
            out.append((rel, sha))
    return out


def candidate_fingerprint(kind: str, body: str, *,
                          scopes: Iterable[str] = (),
                          tags: Iterable[str] = ()) -> str:
    """Deterministic semantic fingerprint for candidate deduplication.

    Strips ephemeral task/attempt/job identifiers and normalizes whitespace so
    two distinct tasks that yield the exact same observation map to the same
    fingerprint while distinct verdicts/targets remain separate.
    """
    norm_body = _EPHEMERAL_ID_RE.sub("<id>", str(body or ""))
    norm_body = _WHITESPACE_RE.sub(" ", norm_body).strip().lower()
    all_scopes = sorted(
        {p for p in (normalize_scope_path(s) for s in scopes) if p}
        | set(extract_scope_paths(tags))
    )
    payload = json.dumps(
        {"kind": str(kind or "").strip().lower(),
         "scopes": all_scopes,
         "body": norm_body},
        ensure_ascii=False, separators=(",", ":"), sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _file_sha256(path: Path) -> str | None:
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _git_run(root: Path, *args: str) -> tuple[int, str]:
    try:
        proc = winproc.run(
            ["git", "-C", str(root), *args],
            capture_output=True, text=True, timeout=20)
        return proc.returncode, (proc.stdout or proc.stderr or "").strip()
    except Exception as exc:  # noqa: BLE001
        return 1, f"{type(exc).__name__}: {exc}"


class ContextError(ValueError):
    """Invalid context operation (bad kind, cross-project access, ...)."""


class ContextVersionConflict(ContextError):
    """The caller's ``expected_version`` no longer matches the stored entry."""

    def __init__(self, entry_id: str, expected: int, actual: int):
        super().__init__(
            f"context entry {entry_id} is at version {actual}, not {expected}; "
            "re-read the entry and re-apply the change")
        self.entry_id = entry_id
        self.expected = expected
        self.actual = actual


@dataclass
class ContextEntry:
    """One unit of project knowledge."""

    project_id: str
    kind: str
    title: str
    body: str
    tags: list[str] = field(default_factory=list)
    verification: str = "unverified"
    security_domain: str = "local"
    source: str = ""
    evidence_refs: list[str] = field(default_factory=list)
    id: str = ""
    version: int = 0
    created_at: float = 0.0
    updated_at: float = 0.0
    lifecycle_status: str = "active"
    superseded_by: str | None = None
    content_fingerprint: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id, "project_id": self.project_id, "kind": self.kind,
            "title": self.title, "body": self.body, "tags": list(self.tags),
            "verification": self.verification,
            "security_domain": self.security_domain, "source": self.source,
            "evidence_refs": list(self.evidence_refs), "version": self.version,
            "created_at": self.created_at, "updated_at": self.updated_at,
            "lifecycle_status": self.lifecycle_status,
            "superseded_by": self.superseded_by,
            "content_fingerprint": self.content_fingerprint,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "ContextEntry":
        return cls(
            project_id=raw["project_id"], kind=raw["kind"], title=raw["title"],
            body=raw["body"], tags=list(raw.get("tags") or []),
            verification=raw.get("verification") or "unverified",
            security_domain=raw.get("security_domain") or "local",
            source=raw.get("source") or "",
            evidence_refs=list(raw.get("evidence_refs") or []),
            id=raw.get("id") or "", version=int(raw.get("version") or 0),
            created_at=float(raw.get("created_at") or 0.0),
            updated_at=float(raw.get("updated_at") or 0.0),
            lifecycle_status=raw.get("lifecycle_status") or "active",
            superseded_by=raw.get("superseded_by") or None,
            content_fingerprint=raw.get("content_fingerprint") or "")

    def validate(self) -> None:
        if self.kind not in KINDS:
            raise ContextError(f"unknown context kind {self.kind!r}; expected one of {KINDS}")
        if self.verification not in VERIFICATIONS:
            raise ContextError(
                f"unknown verification {self.verification!r}; expected one of {VERIFICATIONS}")
        if self.lifecycle_status not in LIFECYCLE_STATUSES:
            raise ContextError(
                f"unknown lifecycle_status {self.lifecycle_status!r}; "
                f"expected one of {LIFECYCLE_STATUSES}")
        if self.security_domain not in SECURITY_DOMAINS:
            raise ContextError(
                f"unknown security_domain {self.security_domain!r}; "
                f"expected one of {SECURITY_DOMAINS}")
        if not self.title.strip():
            raise ContextError("context entry title must not be empty")
        if not self.body.strip():
            raise ContextError("context entry body must not be empty")


def is_hard_constraint(entry: dict) -> bool:
    """Only a *verified* constraint may be injected as a hard rule.

    This is the guard behind "unverified knowledge must not become security
    policy": a ``candidate`` constraint is still shown to the agent, but labelled
    as unconfirmed, and the builder never counts it as a blocking prerequisite.
    """
    return (entry.get("kind") == "constraints"
            and entry.get("verification") == "verified")


# --------------------------------------------------------------------------- #
# store
# --------------------------------------------------------------------------- #
class ProjectContextStore:
    """Versioned project knowledge on top of the existing SQLite ledger."""

    def __init__(self, store: TaskStore):
        self.store = store

    # -- reads ---------------------------------------------------------- #
    def get_project_context(self, project_id: str, *,
                            include_shareable: bool = True,
                            include_inactive: bool = False) -> dict:
        """Full context of one project, grouped by kind.

        Returns ``{"project_id", "version", "entries", "by_kind"}``. ``version``
        is the project-wide monotonic counter that a dispatched task records, so
        "which knowledge did this prompt see" is answerable later.

        By default only ``lifecycle_status == 'active'`` entries are returned;
        pass ``include_inactive=True`` to inspect ``stale`` / ``superseded``
        history.
        """
        self._require_project(project_id)
        entries = self.store.context_entries(
            project_id, include_shared=include_shareable,
            include_inactive=include_inactive)
        by_kind: dict[str, list[dict]] = {kind: [] for kind in KINDS}
        for entry in entries:
            by_kind.setdefault(entry["kind"], []).append(entry)
        return {
            "project_id": project_id,
            "version": self.store.context_version(project_id),
            "entries": entries,
            "by_kind": by_kind,
        }

    def get_project_brief(self, project_id: str) -> dict:
        """Compact, deterministic summary — the thing an LD reads first.

        Deliberately *not* an LLM summary: it is a projection of stored rows, so
        two calls with unchanged data return identical text.
        """
        self._require_project(project_id)
        project = self.store.get_project(project_id) or {}
        ctx = self.get_project_context(project_id)
        by_kind = ctx["by_kind"]

        def titles(kind: str, limit: int = 5) -> list[str]:
            return [e["title"] for e in by_kind.get(kind, [])[:limit]]

        verified = sum(1 for e in ctx["entries"] if e["verification"] == "verified")
        return {
            "project_id": project_id,
            "name": project.get("name"),
            "root": project.get("root"),
            "active": project.get("active"),
            "context_version": ctx["version"],
            "entry_count": len(ctx["entries"]),
            "verified_count": verified,
            "background": titles("background", 3),
            "constraints": titles("constraints", 10),
            "progress": titles("progress", 5),
            "open_questions": [e["title"] for e in ctx["entries"]
                               if e["verification"] != "verified"][:5],
        }

    def list_entries(self, project_id: str, *, kind: str | None = None,
                     include_inactive: bool = False) -> list[dict]:
        self._require_project(project_id)
        if kind is not None and kind not in KINDS:
            raise ContextError(f"unknown context kind {kind!r}")
        return self.store.context_entries(
            project_id, kind=kind, include_inactive=include_inactive)

    def get_entry(self, project_id: str, entry_id: str) -> dict:
        entry = self.store.get_context_entry(entry_id)
        if not entry:
            raise KeyError(f"no context entry {entry_id}")
        if entry["project_id"] != project_id:
            # Cross-project read is a hard error, not an empty result: silently
            # returning nothing would hide a caller bug that could later become
            # a cross-project *write*.
            raise ContextError(
                f"context entry {entry_id} belongs to project "
                f"{entry['project_id']}, not {project_id}")
        return entry

    def revisions(self, project_id: str, entry_id: str) -> list[dict]:
        self.get_entry(project_id, entry_id)
        return self.store.context_revisions(entry_id)

    # -- writes --------------------------------------------------------- #
    def add_context_entry(self, project_id: str, entry: ContextEntry | dict) -> dict:
        """Insert a new entry. Same (kind, title) in one project is a conflict.

        Different projects may reuse a title freely — the uniqueness index is
        ``(project_id, kind, title)``.
        """
        self._require_project(project_id)
        item = entry if isinstance(entry, ContextEntry) else ContextEntry.from_dict(
            {**entry, "project_id": project_id})
        if item.project_id != project_id:
            raise ContextError(
                f"entry.project_id={item.project_id} does not match {project_id}")
        item.validate()
        if not item.content_fingerprint:
            item.content_fingerprint = candidate_fingerprint(
                item.kind, item.body, tags=item.tags)
        existing = self.store.context_entry_by_title(project_id, item.kind, item.title)
        if existing:
            raise ContextError(
                f"project {project_id} already has a {item.kind} entry titled "
                f"{item.title!r} (id={existing['id']}, version={existing['version']}); "
                "use update_context_entry to change it")
        return self.store.insert_context_entry(item.to_dict())

    def update_context_entry(self, project_id: str, entry_id: str,
                             expected_version: int, changes: dict, *,
                             changed_by: str = "", note: str = "") -> dict:
        """CAS update. Raises :class:`ContextVersionConflict` on a stale version."""
        current = self.get_entry(project_id, entry_id)
        payload = dict(changes)
        if "project_id" in payload:
            raise ContextError("project_id is immutable; move knowledge by re-adding it")
        if "kind" in payload and payload["kind"] not in KINDS:
            raise ContextError(f"unknown context kind {payload['kind']!r}")
        if "verification" in payload and payload["verification"] not in VERIFICATIONS:
            raise ContextError(f"unknown verification {payload['verification']!r}")
        if "lifecycle_status" in payload and \
                payload["lifecycle_status"] not in LIFECYCLE_STATUSES:
            raise ContextError(
                f"unknown lifecycle_status {payload['lifecycle_status']!r}; "
                f"expected one of {LIFECYCLE_STATUSES}")
        if "security_domain" in payload and \
                payload["security_domain"] not in SECURITY_DOMAINS:
            raise ContextError(
                f"unknown security_domain {payload['security_domain']!r}")
        if ("content_fingerprint" not in payload
                and any(k in payload for k in ("kind", "body", "tags"))):
            payload["content_fingerprint"] = candidate_fingerprint(
                payload.get("kind", current["kind"]),
                payload.get("body", current["body"]),
                tags=payload.get("tags", current.get("tags") or []),
            )
        updated = self.store.update_context_entry(
            entry_id, expected_version, payload,
            changed_by=changed_by, note=note)
        if updated is None:
            actual = self.store.get_context_entry(entry_id) or current
            raise ContextVersionConflict(entry_id, expected_version,
                                         int(actual.get("version") or 0))
        return updated

    def verify_entry(self, project_id: str, entry_id: str, expected_version: int,
                     *, evidence_refs: Iterable[str] = (), changed_by: str = "",
                     note: str = "") -> dict:
        """Promote an entry to ``verified`` — requires evidence.

        Verification without evidence is exactly the "agent said so" failure this
        store exists to prevent, so an empty ``evidence_refs`` is refused.
        """
        refs = [str(r) for r in evidence_refs if str(r).strip()]
        if not refs:
            raise ContextError(
                "verifying a context entry requires at least one evidence reference")
        return self.update_context_entry(
            project_id, entry_id, expected_version,
            {"verification": "verified", "evidence_refs": refs},
            changed_by=changed_by, note=note or "verified with evidence")

    # -- candidate lifecycle governance (Phase 1) ----------------------- #
    def mark_stale(self, project_id: str, entry_id: str, expected_version: int,
                   *, reason: str = "", changed_by: str = "") -> dict:
        """Explicitly transition an active non-verified, non-constraint entry to ``stale``."""
        current = self.get_entry(project_id, entry_id)
        self._require_governable_candidate(current, "mark_stale")
        return self.update_context_entry(
            project_id, entry_id, expected_version,
            {"lifecycle_status": "stale"},
            changed_by=changed_by or "candidate-governance",
            note=reason or "marked stale by deterministic governance",
        )

    def supersede_entry(self, project_id: str, entry_id: str,
                        expected_version: int, *, superseded_by: str,
                        reason: str = "", changed_by: str = "") -> dict:
        """Transition an active non-verified, non-constraint entry to ``superseded``."""
        current = self.get_entry(project_id, entry_id)
        self._require_governable_candidate(current, "supersede_entry")
        if not superseded_by or superseded_by == entry_id:
            raise ContextError(
                "superseded_by must reference a distinct context entry id")
        replacement = self.get_entry(project_id, superseded_by)
        if replacement.get("lifecycle_status") != "active":
            raise ContextError(
                f"replacement entry {superseded_by} is not active "
                f"(status={replacement.get('lifecycle_status')!r})")
        return self.update_context_entry(
            project_id, entry_id, expected_version,
            {"lifecycle_status": "superseded", "superseded_by": superseded_by},
            changed_by=changed_by or "candidate-governance",
            note=reason or f"superseded by {superseded_by}",
        )

    def reconcile_candidate_staleness(
        self, project_id: str, workspace_root: str | Path, *,
        changed_by: str = "staleness-reconciler",
    ) -> dict:
        """Explicitly check active candidates against a workspace checkout.

        Strictly opt-in (never called by :class:`ContextBuilder`).

        Cross-branch handoff safety (M3): before marking any candidate ``stale``
        due to a missing file or ``target-sha256`` drift, we MUST prove that the
        candidate's ``source-commit:<sha>`` is already an ancestor of the
        workspace's current ``HEAD`` (``git merge-base --is-ancestor``).
        Candidates from unmerged handoff branches, or candidates lacking commit
        provenance, are skipped instead of falsely invalidated.
        """
        self._require_project(project_id)
        root = Path(workspace_root).resolve()
        if not root.is_dir():
            return {
                "project_id": project_id, "workspace_root": str(root),
                "head": None, "checked": 0, "marked_stale": [],
                "skipped_cross_branch": [], "skipped_no_provenance": [],
                "conflicts": [], "unchanged": 0,
                "reason": "workspace_root_missing",
            }
        rc_head, head = _git_run(root, "rev-parse", "HEAD")
        if rc_head != 0 or not _HEX_SHA_RE.match(head):
            return {
                "project_id": project_id, "workspace_root": str(root),
                "head": None, "checked": 0, "marked_stale": [],
                "skipped_cross_branch": [], "skipped_no_provenance": [],
                "conflicts": [], "unchanged": 0,
                "reason": "not_a_git_repo",
            }

        entries = self.store.context_entries(project_id, include_inactive=False)
        checked = 0
        marked_stale: list[dict] = []
        skipped_cross_branch: list[str] = []
        skipped_no_provenance: list[str] = []
        conflicts: list[str] = []
        unchanged = 0
        ancestry_cache: dict[str, bool] = {}

        for entry in entries:
            if (entry.get("verification") != "candidate"
                    or entry.get("kind") == "constraints"):
                continue
            tags = entry.get("tags") or []
            target_hashes = extract_target_hashes(tags)
            scopes = extract_scope_paths(tags)
            if not target_hashes and not scopes:
                continue
            checked += 1

            source_commit = extract_source_commit(tags)
            if not source_commit:
                skipped_no_provenance.append(entry["id"])
                continue

            if source_commit not in ancestry_cache:
                rc_anc, _ = _git_run(
                    root, "merge-base", "--is-ancestor", source_commit, "HEAD")
                ancestry_cache[source_commit] = (rc_anc == 0)
            if not ancestry_cache[source_commit]:
                skipped_cross_branch.append(entry["id"])
                continue

            stale_reason = ""
            for rel_path, expected_sha in target_hashes:
                target = root / rel_path
                if not target.is_file():
                    stale_reason = (
                        f"target file missing after commit {source_commit[:12]}: "
                        f"{rel_path}")
                    break
                actual_sha = _file_sha256(target)
                if actual_sha != expected_sha:
                    stale_reason = (
                        f"target file hash drifted since commit "
                        f"{source_commit[:12]}: {rel_path}")
                    break
            if not stale_reason and not target_hashes:
                for rel_path in scopes:
                    if not (root / rel_path).exists():
                        stale_reason = (
                            f"scoped file missing after commit "
                            f"{source_commit[:12]}: {rel_path}")
                        break

            if not stale_reason:
                unchanged += 1
                continue

            try:
                updated = self.mark_stale(
                    project_id, entry["id"], int(entry["version"]),
                    reason=stale_reason, changed_by=changed_by)
                marked_stale.append({
                    "entry_id": updated["id"],
                    "version": updated["version"],
                    "reason": stale_reason,
                })
            except ContextVersionConflict:
                conflicts.append(entry["id"])

        return {
            "project_id": project_id,
            "workspace_root": str(root),
            "head": head,
            "checked": checked,
            "marked_stale": marked_stale,
            "skipped_cross_branch": skipped_cross_branch,
            "skipped_no_provenance": skipped_no_provenance,
            "conflicts": conflicts,
            "unchanged": unchanged,
        }

    @staticmethod
    def _require_governable_candidate(entry: dict, op: str) -> None:
        if entry.get("kind") == "constraints":
            raise ContextError(
                f"{op} refuses constraints entry {entry['id']}: "
                "constraints lifecycle must be managed explicitly by a human")
        if entry.get("verification") == "verified":
            raise ContextError(
                f"{op} refuses verified entry {entry['id']}: "
                "verified knowledge cannot be automatically invalidated")
        status = entry.get("lifecycle_status") or "active"
        if status != "active":
            raise ContextError(
                f"{op} requires an active entry, but {entry['id']} is {status!r}")

    # -- helpers -------------------------------------------------------- #
    def _require_project(self, project_id: str) -> dict:
        project = self.store.get_project(project_id)
        if not project:
            raise KeyError(f"no project {project_id}")
        return project


# --------------------------------------------------------------------------- #
# module-level convenience (thin, keeps call sites short)
# --------------------------------------------------------------------------- #
def get_project_context(store: TaskStore, project_id: str) -> dict:
    return ProjectContextStore(store).get_project_context(project_id)


def get_project_brief(store: TaskStore, project_id: str) -> dict:
    return ProjectContextStore(store).get_project_brief(project_id)


def add_context_entry(store: TaskStore, project_id: str,
                      entry: ContextEntry | dict) -> dict:
    return ProjectContextStore(store).add_context_entry(project_id, entry)


def update_context_entry(store: TaskStore, project_id: str, entry_id: str,
                         expected_version: int, changes: dict, **kwargs: Any) -> dict:
    return ProjectContextStore(store).update_context_entry(
        project_id, entry_id, expected_version, changes, **kwargs)


def now() -> float:
    return time.time()
