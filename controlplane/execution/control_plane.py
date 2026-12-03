"""Vendor-neutral ControlPlane composed from focused execution mixins."""
from __future__ import annotations

from adapters.base import DispatchPolicy
from controlplane.context_update import ProjectContextUpdateLoop
from controlplane.storage.task_store import TaskStore

from .approval_mixin import _ApprovalMixin
from .dispatch_mixin import _DispatchMixin
from .projects_mixin import _ProjectsMixin
from .reconcile_mixin import _ReconcileMixin


class ControlPlane(
    _ProjectsMixin,
    _DispatchMixin,
    _ApprovalMixin,
    _ReconcileMixin,
):
    def __init__(self, adapter, store: TaskStore | None = None,
                 policy: DispatchPolicy | None = None, *,
                 require_registered_projects: bool = False,
                 context_updates: ProjectContextUpdateLoop | None = None,
                 node_id: str = "local",
                 worker_instance_id: str | None = None):
        if node_id != "local":
            raise ValueError(
                f"execution node {node_id!r} is not supported; remote dispatch is M5")
        self.adapter = adapter
        self.store = store or TaskStore()
        self.policy = policy or DispatchPolicy()
        self.require_registered_projects = require_registered_projects
        self.context_updates = context_updates or ProjectContextUpdateLoop(self.store)
        self.node_id = node_id
        # M3 has one local Worker instance per Adapter unless deployment config
        # supplies a stronger stable identity.  Never use a random process UUID:
        # the registry must remain meaningful after restart.
        self.worker_instance_id = (worker_instance_id
                                   or f"{node_id}-{adapter.name}-default")
