"""Phase 1A architectural hygiene and AdapterRegistry verification tests.

Verifies:
1. All four compatibility facades re-export exact object identities from their
   new internal subpackages;
2. No newly split submodule reverse-imports any legacy facade module
   (`controlplane.store`, `controlplane.plane`, `ld.coordinator`, `ld.chat`);
3. `adapters/registry.py` supports registration, lookup, creation, overwrite
   guards, and built-in `codebuddy` factory without polluting `adapters/base.py`.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from adapters.registry import (  # noqa: E402
    AdapterRegistry,
    AdapterRegistryError,
    has_adapter,
    list_adapters,
)

LEGACY_FACADES = frozenset({
    "controlplane.store",
    "controlplane.plane",
    "ld.coordinator",
    "ld.chat",
})

NEW_SUBPACKAGES = (
    ROOT / "controlplane" / "storage",
    ROOT / "controlplane" / "execution",
    ROOT / "ld" / "router",
    ROOT / "ld" / "ingress",
)


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module)
            for alias in node.names:
                found.add(f"{node.module}.{alias.name}")
    return found


def test_phase1a_no_reverse_imports_to_legacy_facades():
    files: list[Path] = [ROOT / "adapters" / "registry.py"]
    for directory in NEW_SUBPACKAGES:
        files.extend(sorted(directory.glob("*.py")))
    assert len(files) >= 20

    violations: list[tuple[str, str]] = []
    for path in files:
        imports = _imported_modules(path)
        for forbidden in sorted(LEGACY_FACADES):
            if forbidden in imports:
                violations.append((str(path.relative_to(ROOT)), forbidden))
    assert violations == [], f"reverse imports into legacy facades found: {violations}"


def test_phase1a_facades_reexport_exact_implementations():
    import controlplane.execution as cp_exec
    import controlplane.plane as cp_plane
    import controlplane.storage as cp_storage
    import controlplane.store as cp_store
    import ld.chat as ld_chat
    import ld.coordinator as ld_coordinator
    import ld.ingress as ld_ingress
    import ld.router as ld_router

    assert cp_store.TaskStore is cp_storage.TaskStore
    assert cp_store.LedgerDegraded is cp_storage.LedgerDegraded
    assert cp_store.ROOT == ROOT

    assert cp_plane.ControlPlane is cp_exec.ControlPlane
    assert cp_plane.ApprovalRequired is cp_exec.ApprovalRequired
    assert cp_plane.task_digest is cp_exec.task_digest

    assert ld_coordinator.LDCoordinator is ld_router.LDCoordinator
    assert ld_coordinator._HUMAN_ATTENTION_FLAGS is ld_router._HUMAN_ATTENTION_FLAGS

    assert ld_chat.LDChat is ld_ingress.LDChat
    assert ld_chat.HeuristicIntentRouter is ld_ingress.HeuristicIntentRouter
    assert ld_chat.MAX_REPORTED_WORK_ITEMS == ld_ingress.MAX_REPORTED_WORK_ITEMS


def test_phase1a_adapter_registry_contract():
    assert has_adapter("codebuddy")
    assert "codebuddy" in list_adapters()

    reg = AdapterRegistry()
    assert reg.names() == ()
    reg.register("Stub", lambda label="default": {"name": "stub", "label": label})
    assert reg.has("stub")
    assert reg.create("STUB", label="x") == {"name": "stub", "label": "x"}

    with pytest.raises(AdapterRegistryError):
        reg.register("stub", lambda: None)

    reg.register("stub", lambda: {"replaced": True}, overwrite=True)
    assert reg.create("stub") == {"replaced": True}

    with pytest.raises(AdapterRegistryError):
        reg.create("does-not-exist")

    reg.unregister("stub")
    assert not reg.has("stub")

    # Vendor-neutrality boundary: adapters/base.py must not import vendor modules
    # or define vendor-specific identifiers outside its explanatory docstring.
    base_imports = _imported_modules(ROOT / "adapters" / "base.py")
    assert not any("codebuddy" in mod.lower() for mod in base_imports)
