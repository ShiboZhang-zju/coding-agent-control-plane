"""Compatibility facade for LDCoordinator.

Implementation lives in :mod:`ld.router`.
"""
from __future__ import annotations

from ld.router import (
    _HUMAN_ATTENTION_FLAGS,
    _SECURITY_DOMAINS,
    DecisionModel,
    LDCoordinator,
    _GoalBudget,
    _GoalLease,
    _resolve_goal_budget,
)

__all__ = [
    "DecisionModel",
    "LDCoordinator",
    "_GoalBudget",
    "_GoalLease",
    "_HUMAN_ATTENTION_FLAGS",
    "_SECURITY_DOMAINS",
    "_resolve_goal_budget",
]
