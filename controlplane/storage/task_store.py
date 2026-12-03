"""Persistent SQLite TaskStore composed from domain repository mixins."""
from __future__ import annotations

from .base import _StoreLifecycleMixin
from .context_repo import _ContextMixin
from .projects_repo import _ProjectsWorkspacesMixin
from .sessions_repo import _SessionsMixin
from .work_items_repo import _WorkItemsMixin


class TaskStore(
    _StoreLifecycleMixin,
    _ProjectsWorkspacesMixin,
    _SessionsMixin,
    _WorkItemsMixin,
    _ContextMixin,
):
    """Persistent SQLite task ledger (composed from storage repositories)."""
