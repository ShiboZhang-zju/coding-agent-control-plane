"""Unified architecture hygiene and AdapterRegistry verification tests.

Verifies:
1. No newly split submodule reverse-imports its parent facade module
   (`controlplane.store`, `controlplane.verify`, `ld.chat`);
2. `adapters/registry.py` supports registration, case-insensitive lookup,
   creation, overwrite guards, and built-in `codebuddy` + `mock-cli` factories
   without polluting `adapters/base.py`.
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
    create_adapter,
    has_adapter,
    list_adapters,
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


def test_no_reverse_imports_from_split_submodules_to_facades():
    checks: list[tuple[Path, set[str]]] = []
    for p in sorted((ROOT / "controlplane" / "repos").glob("*.py")):
        checks.append((p, {"controlplane.store", "controlplane.plane"}))
    checks.append((ROOT / "controlplane" / "db.py", {"controlplane.store", "controlplane.plane"}))
    checks.append((ROOT / "controlplane" / "command_sandbox.py", {"controlplane.verify", "controlplane.plane"}))
    for name in ("chat_routing.py", "chat_confirmation.py", "chat_render.py", "portfolio.py"):
        checks.append((ROOT / "ld" / name, {"ld.chat"}))

    violations: list[tuple[str, str]] = []
    for path, forbidden_set in checks:
        imports = _imported_modules(path)
        for forbidden in sorted(forbidden_set):
            if forbidden in imports:
                violations.append((path.relative_to(ROOT).as_posix(), forbidden))
    assert violations == [], f"reverse imports into facades found: {violations}"


def test_adapter_registry_contract_and_builtin_adapters():
    assert has_adapter("codebuddy")
    assert has_adapter("mock-cli")
    assert {"codebuddy", "mock-cli"} <= set(list_adapters())

    mock_inst = create_adapter("mock-cli", auto_settle=False)
    assert mock_inst.name == "mock-cli"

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

    base_imports = _imported_modules(ROOT / "adapters" / "base.py")
    assert not any("codebuddy" in mod.lower() for mod in base_imports)
