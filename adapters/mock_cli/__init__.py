"""Minimal deterministic second WorkerAdapter (stdlib-only, zero external deps)."""
from .adapter import MockCLIAdapter, MockJobOutcome

__all__ = ["MockCLIAdapter", "MockJobOutcome"]
