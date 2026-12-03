"""Project registration and cwd boundary resolution for ControlPlane."""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from adapters.base import DispatchPolicy


class _ProjectsMixin:
    # ------------------------------------------------------------------ #
    # projects / path boundary
    # ------------------------------------------------------------------ #
    def register_project(self, name: str, root: str, *,
                         default_adapter: str | None = None,
                         policy: DispatchPolicy | dict | None = None,
                         concurrency_limit: int = 2,
                         active: bool = True) -> dict:
        """Register one canonical Git root as an allowed project boundary."""
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("project name must not be empty")
        adapter = (default_adapter or self.adapter.name).strip()
        if not adapter:
            raise ValueError("project default_adapter must not be empty")
        canonical = self._canonical_git_root(root)
        if isinstance(policy, DispatchPolicy):
            policy.validate()
            policy_data = policy.to_dict()
        else:
            policy_data = dict(policy or {})
            if policy_data:
                checked = DispatchPolicy(**policy_data)
                checked.validate()
                policy_data = checked.to_dict()
        return self.store.register_project(
            clean_name, str(canonical), adapter, policy=policy_data,
            concurrency_limit=concurrency_limit, active=active)

    def project(self, project_id_or_name: str) -> dict:
        project = (self.store.get_project(project_id_or_name)
                   or self.store.project_by_name(project_id_or_name))
        if not project:
            raise KeyError(f"no project {project_id_or_name}")
        return project

    def resolve_project_for_cwd(self, cwd: str, project_id: str | None = None,
                                *, require_registered: bool | None = None
                                ) -> tuple[str, dict | None]:
        """Resolve symlinks/``..`` and bind a task to its registered root.

        An explicit project never falls through to another matching project. This
        is the boundary check that stops ``project-a/../project-b`` from being
        executed under project A's policy or concurrency budget.
        """
        path = Path(cwd).expanduser().resolve()
        required = (self.require_registered_projects if require_registered is None
                    else require_registered)
        project = self.project(project_id) if project_id else None
        if project is None:
            matches = [candidate for candidate in self.store.all_projects()
                       if self._contains(Path(candidate["root"]), path)]
            if matches:
                project = max(matches, key=lambda item: len(Path(item["root"]).parts))
        if project is None:
            if required:
                if not path.is_dir():
                    raise ValueError(f"cwd is not a directory: {path}")
                raise ValueError(f"cwd is not inside a registered project: {path}")
            return str(path), None
        if not path.is_dir():
            raise ValueError(f"cwd is not a directory: {path}")
        if not project.get("active"):
            raise ValueError(f"project is disabled: {project['name']}")
        # ``root`` was canonicalized when registered. Do not resolve it again:
        # if that directory is later replaced by a symlink, a fresh resolution
        # could silently move the trusted boundary to the symlink target.
        root = Path(project["root"])
        if not self._contains(root, path):
            raise ValueError(
                f"cwd escapes project {project['name']} boundary: {path} not under {root}")
        return str(path), project

    @staticmethod
    def _contains(root: Path, path: Path) -> bool:
        try:
            path.relative_to(root)
            return True
        except ValueError:
            return False

    @staticmethod
    def _canonical_git_root(root: str) -> Path:
        path = Path(root).expanduser().resolve()
        if not path.is_dir():
            raise ValueError(f"project root is not a directory: {path}")
        try:
            result = subprocess.run(
                ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
                check=False, capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError(f"cannot inspect Git project root {path}: {exc}") from exc
        if result.returncode != 0 or not result.stdout.strip():
            detail = result.stderr.strip() or "not a Git working tree"
            raise ValueError(f"project root must be a Git working tree: {path} ({detail})")
        git_root = Path(result.stdout.strip()).resolve()
        if git_root != path:
            raise ValueError(
                f"project root must be the Git top-level directory: {path}; use {git_root}")
        return git_root
