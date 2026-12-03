"""Control-plane digest, warning deduplication, and queue constants."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from adapters.base import DispatchPolicy

class ApprovalRequired(RuntimeError):
    """High-risk dispatch without a matching, unconsumed human approval."""


#: How long a dispatch claim (queue_status='dispatching' owned by another
#: runtime) is trusted before a recovering runtime may treat it as a crash
#: leftover (review P1: multi-runtime startup race).
DISPATCH_CLAIM_LEASE_S = 300.0

#: Queue statuses that are deliberately NOT eligible for dispatch.
#:
#: ``ready`` is the only status ``claim_next_ready`` ever claims, so anything
#: else is already ineligible.  These names exist so a caller can persist an
#: intent *safely*: a WorkItem that must still pass a precondition (e.g. a
#: handoff checkpoint that needs a protective Git ref) is enqueued in one of
#: these states, so no Runtime can claim it in the window between "row exists"
#: and "precondition proven".  Flipping to ``ready`` is then the single gate.
DEFERRED_QUEUE_STATUSES = frozenset({"checkpoint_unprotected"})

#: How many recent events are scanned when deciding whether a
#: ``project_context_updated`` success event has already been recorded for the
#: *same* outcome.  Bounded on purpose: the ledger's event stream is append-only
#: and a task can accumulate many unrelated events, so this is a "recent history"
#: check, not an unbounded scan.
CONTEXT_EVENT_SCAN_LIMIT = 200


def _context_update_signature(result: dict) -> str:
    """Deterministic fingerprint of one applied/replayed M2 update outcome.

    Two observations that produced the *same* receipts (same attempt, same
    idempotency keys, same committed statuses and entries) must map to the same
    signature, so a periodic re-observation is not logged as a new success.
    Anything genuinely different — another attempt, a status that moved from
    ``busy``/``failed`` to ``applied``, a different entry — changes the digest.
    """
    payload = {
        "attempt_id": result.get("attempt_id"),
        "status": result.get("status"),
        "evidence_ref": result.get("evidence_ref"),
        "updates": sorted(
            ({"idempotency_key": update.get("idempotency_key"),
              "status": update.get("status"),
              "entry_id": update.get("entry_id")}
             for update in result.get("updates") or []),
            key=lambda item: str(item.get("idempotency_key"))),
    }
    return "sha256:" + hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True,
                   default=str).encode("utf-8")).hexdigest()[:32]


def side_effect_warnings(violations: list[dict]) -> list[str]:
    """One stable warning string per distinct side-effect violation.

    The runtime re-observes a running WorkItem on every refresh, and
    ``side_effects()`` keeps reporting the same unchanged violation.  Blindly
    appending produced a warning list that grew without bound (the same
    ``SIDE_EFFECT:undeclared_local_change:<repo>`` hundreds of times).

    Deduplication must not merge *different* violations, though: two distinct
    sets of undeclared changes in the same repo are two findings.  So the
    warning carries a short fingerprint of the concrete entries, making
    "same finding again" identical while "another undeclared file appeared"
    different.
    """
    warnings: list[str] = []
    for violation in violations or []:
        warning = "SIDE_EFFECT:" + str(violation.get("type")) + ":" + str(
            violation.get("repo") or violation.get("cwd"))
        entries = sorted(str(item) for item in violation.get("entries") or [])
        if entries:
            digest = hashlib.sha256(
                json.dumps(entries, ensure_ascii=False).encode("utf-8")
            ).hexdigest()[:8]
            warning += f"#{digest}"
        if warning not in warnings:
            warnings.append(warning)
    return warnings


def merge_warnings(existing: list[str] | None,
                   incoming: list[str] | None) -> list[str]:
    """Append only warnings that are not already recorded (order preserved)."""
    merged = [str(item) for item in existing or []]
    for warning in incoming or []:
        if warning not in merged:
            merged.append(str(warning))
    return merged


def track_side_effects(previous: dict | None, live: list[str]) -> dict:
    """Split side-effect findings into "still true" and "was true earlier".

    Why this exists: ``warnings`` is append-only, while the Verifier re-derives
    its verdict from the *current* tree on every observation.  A violation that
    was observed once and then reverted therefore leaves a permanent
    ``SIDE_EFFECT:`` line in the Ledger next to ``verdict=verified`` — which
    reads like "verified although it touched another project", the opposite of
    what happened.  Keeping the two states apart in metadata lets a reader tell
    an already-reverted finding from one that still holds, **without** relaxing
    the Verifier: with ``live`` non-empty the verdict is still ``rejected``.

    ``resolved`` is monotonic: once a finding stops reproducing it stays
    recorded as history, even if the same entries show up again later (in which
    case ``live`` is non-empty and the verdict is rejected again).
    """
    prev = previous or {}
    resolved = [str(item) for item in prev.get("resolved") or []]
    live_now = list(dict.fromkeys(str(item) for item in live))
    for fingerprint in prev.get("live") or []:
        fingerprint = str(fingerprint)
        if fingerprint not in live_now and fingerprint not in resolved:
            resolved.append(fingerprint)
    return {"live": live_now, "resolved": resolved}


def task_digest(prompt: str, policy: DispatchPolicy,
                assertions: list[ArtifactAssertion], cwd: str,
                extra_scope: dict | None = None) -> str:
    """Content digest of *exactly* what will run.

    An approval binds to this digest, so editing the prompt/assertions/target after
    the human said "yes" invalidates the approval instead of silently reusing it.

    ``extra_scope`` lets a caller bind additional execution facts into the digest
    (M1 uses it for ``workspace_id`` and ``context_version``). It is omitted from
    the payload when empty, so digests of pre-existing tasks are unchanged.
    """
    payload: dict[str, Any] = {
        "prompt": prompt.strip(),
        "cwd": str(Path(cwd).resolve()),
        "policy": policy.to_dict(),
        "assertions": [a.to_dict() for a in assertions],
    }
    if extra_scope:
        payload["scope"] = extra_scope
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:32]
