"""Project and workspace persistence methods for TaskStore."""
from __future__ import annotations

import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from .schema import _dump, _load, _synchronized


class _ProjectsWorkspacesMixin:
    # ------------------------------------------------------------------ #
    # projects
    # ------------------------------------------------------------------ #
    @_synchronized
    def register_project(self, name: str, root: str, default_adapter: str,
                         *, policy: dict | None = None,
                         concurrency_limit: int = 2, active: bool = True) -> dict:
        """Create a project, or update the same name/root registration.

        Conflicting reuse of either a name or root is rejected explicitly. Path
        and Git validation belong to ``ControlPlane``; the store only guarantees
        durable uniqueness and atomic updates.
        """
        self.assert_writable("register_project")
        if concurrency_limit <= 0:
            raise ValueError("project concurrency_limit must be positive")
        by_name = self._conn.execute(
            "SELECT * FROM projects WHERE name=?", (name,)).fetchone()
        by_root = self._conn.execute(
            "SELECT * FROM projects WHERE root=?", (root,)).fetchone()
        if by_name and by_name["root"] != root:
            raise ValueError(f"project name already registered for another root: {name}")
        if by_root and by_root["name"] != name:
            raise ValueError(f"project root already registered as {by_root['name']}: {root}")

        now = time.time()
        existing = by_name or by_root
        if existing:
            project_id = existing["id"]
            self._conn.execute(
                "UPDATE projects SET default_adapter=?, policy=?, "
                "concurrency_limit=?, active=?, updated_at=? WHERE id=?",
                (default_adapter, _dump(policy or {}), concurrency_limit,
                 int(active), now, project_id))
        else:
            project_id = self.new_project_id()
            self._conn.execute(
                "INSERT INTO projects "
                "(id, name, root, default_adapter, policy, concurrency_limit, "
                "active, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (project_id, name, root, default_adapter, _dump(policy or {}),
                 concurrency_limit, int(active), now, now))
        self._ensure_default_workspace_row(project_id, root, default_adapter)
        self._conn.commit()
        row = self._conn.execute(
            "SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        return self._row_to_project(row)

    @_synchronized
    def get_project(self, project_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        return self._row_to_project(row) if row else None

    @_synchronized
    def project_by_name(self, name: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM projects WHERE name=?", (name,)).fetchone()
        return self._row_to_project(row) if row else None

    @_synchronized
    def all_projects(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM projects ORDER BY name ASC").fetchall()
        return [self._row_to_project(row) for row in rows]

    @_synchronized
    def set_project_active(self, project_id: str, active: bool) -> dict:
        self.assert_writable("set_project_active")
        cur = self._conn.execute(
            "UPDATE projects SET active=?, updated_at=? WHERE id=?",
            (int(active), time.time(), project_id))
        if cur.rowcount != 1:
            self._conn.rollback()
            raise KeyError(f"no project {project_id}")
        self._conn.commit()
        row = self._conn.execute(
            "SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        return self._row_to_project(row)

    # ------------------------------------------------------------------ #
    # workspaces / session references
    # ------------------------------------------------------------------ #
    @_synchronized
    def ensure_default_workspace(self, project_id: str) -> dict:
        """Return (creating if needed) the project's default local workspace."""
        project = self.get_project(project_id)
        if not project:
            raise KeyError(f"no project {project_id}")
        row = self._ensure_default_workspace_row(
            project_id, project["root"], project.get("default_adapter"))
        self._conn.commit()
        return self._row_to_workspace(row)

    @_synchronized
    def register_workspace(self, project_id: str, local_root: str, *,
                           node_id: str = "local", adapter: str | None = None,
                           capabilities: dict | None = None,
                           is_default: bool = False,
                           active: bool = True) -> dict:
        """Register an additional workspace for a project.

        Only ``node_id='local'`` is executable today: the control plane has no
        remote dispatch path, so a non-local node is stored as a *declaration*
        with ``remote_dispatch: False`` and is refused by
        :meth:`ControlPlane.resolve_workspace` until M5 lands.
        """
        self.assert_writable("register_workspace")
        if not self.get_project(project_id):
            raise KeyError(f"no project {project_id}")
        caps = {"execution": "local" if node_id == "local" else "declared",
                "remote_dispatch": False, **(capabilities or {})}
        now = time.time()
        existing = self._conn.execute(
            "SELECT * FROM workspaces WHERE project_id=? AND node_id=? AND local_root=?",
            (project_id, node_id, local_root)).fetchone()
        if existing:
            self._conn.execute(
                "UPDATE workspaces SET adapter=?, capabilities=?, active=?, updated_at=?"
                " WHERE id=?",
                (adapter, _dump(caps), int(active), now, existing["id"]))
            workspace_id = existing["id"]
        else:
            workspace_id = "ws-" + uuid.uuid4().hex[:10]
            self._conn.execute(
                "INSERT INTO workspaces (id, project_id, node_id, local_root, adapter,"
                " capabilities, is_default, active, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (workspace_id, project_id, node_id, local_root, adapter, _dump(caps),
                 0, int(active), now, now))
        if is_default:
            self._conn.execute(
                "UPDATE workspaces SET is_default=0 WHERE project_id=?", (project_id,))
            self._conn.execute(
                "UPDATE workspaces SET is_default=1 WHERE id=?", (workspace_id,))
        self._conn.commit()
        row = self._conn.execute(
            "SELECT * FROM workspaces WHERE id=?", (workspace_id,)).fetchone()
        return self._row_to_workspace(row)

    @_synchronized
    def workspaces(self, project_id: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM workspaces WHERE project_id=? "
            "ORDER BY is_default DESC, created_at ASC", (project_id,)).fetchall()
        return [self._row_to_workspace(row) for row in rows]

    @_synchronized
    def default_workspace(self, project_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM workspaces WHERE project_id=? AND is_default=1 "
            "ORDER BY created_at ASC LIMIT 1", (project_id,)).fetchone()
        return self._row_to_workspace(row) if row else None

    @_synchronized
    def workspace_for_root(self, project_id: str, local_root: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM workspaces WHERE project_id=? AND local_root=? "
            "ORDER BY is_default DESC LIMIT 1", (project_id, local_root)).fetchone()
        return self._row_to_workspace(row) if row else None

    @_synchronized
    def get_workspace(self, workspace_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM workspaces WHERE id=?", (workspace_id,)).fetchone()
        return self._row_to_workspace(row) if row else None

    @staticmethod
    def _row_to_workspace(row: sqlite3.Row) -> dict:
        workspace = dict(row)
        workspace["capabilities"] = _load(workspace.get("capabilities"), {})
        workspace["is_default"] = bool(workspace.get("is_default"))
        workspace["active"] = bool(workspace.get("active"))
        return workspace
