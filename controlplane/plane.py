"""Compatibility facade for ControlPlane.

Implementation lives in :mod:`controlplane.execution`.
"""
from __future__ import annotations

from controlplane.execution import (
    CONTEXT_EVENT_SCAN_LIMIT,
    DEFERRED_QUEUE_STATUSES,
    DISPATCH_CLAIM_LEASE_S,
    ApprovalRequired,
    ControlPlane,
    _context_update_signature,
    merge_warnings,
    side_effect_warnings,
    task_digest,
    track_side_effects,
)

__all__ = [
    "ApprovalRequired",
    "CONTEXT_EVENT_SCAN_LIMIT",
    "ControlPlane",
    "DEFERRED_QUEUE_STATUSES",
    "DISPATCH_CLAIM_LEASE_S",
    "_context_update_signature",
    "merge_warnings",
    "side_effect_warnings",
    "task_digest",
    "track_side_effects",
]
