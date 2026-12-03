"""Vendor-neutral Worker Adapter registry (Phase 1A + Phase 4A).

Decouples runtime/CLI entry points from hard-coding a single vendor Adapter
class while keeping ``adapters/base.py`` free of vendor names.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

AdapterFactory = Callable[..., Any]


class AdapterRegistryError(KeyError):
    """Raised when an adapter name is unknown or registered inconsistently."""


class AdapterRegistry:
    """In-memory mapping from adapter name to constructor factory."""

    def __init__(self) -> None:
        self._factories: dict[str, AdapterFactory] = {}

    def register(self, name: str, factory: AdapterFactory, *,
                 overwrite: bool = False) -> None:
        key = (name or "").strip().lower()
        if not key:
            raise ValueError("adapter name must be a non-empty string")
        if not callable(factory):
            raise TypeError("adapter factory must be callable")
        if key in self._factories and not overwrite:
            raise AdapterRegistryError(f"adapter already registered: {key}")
        self._factories[key] = factory

    def unregister(self, name: str) -> None:
        key = (name or "").strip().lower()
        self._factories.pop(key, None)

    def has(self, name: str) -> bool:
        return (name or "").strip().lower() in self._factories

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._factories))

    def get(self, name: str) -> AdapterFactory:
        key = (name or "").strip().lower()
        if key not in self._factories:
            known = ", ".join(self.names()) or "none"
            raise AdapterRegistryError(
                f"unknown adapter {name!r}; registered adapters: {known}")
        return self._factories[key]

    def create(self, name: str, **kwargs: Any) -> Any:
        factory = self.get(name)
        return factory(**kwargs)


def _create_codebuddy_adapter(*, base: str | None = None,
                              autologin: bool = True,
                              api: Any | None = None,
                              **extra: Any) -> Any:
    from adapters.codebuddy.adapter import CodeBuddyAdapter
    from adapters.codebuddy.client import Api

    if extra:
        unknown = ", ".join(sorted(extra))
        raise TypeError(f"unexpected arguments for codebuddy adapter: {unknown}")
    client = api if api is not None else (Api(base=base) if base else Api())
    return CodeBuddyAdapter(client, autologin=autologin)


def _create_mock_cli_adapter(**kwargs: Any) -> Any:
    from adapters.mock_cli import MockCLIAdapter

    kwargs.pop("base", None)
    kwargs.pop("autologin", None)
    return MockCLIAdapter(**kwargs)


def default_registry() -> AdapterRegistry:
    """Return the process-default registry with built-in adapters registered."""
    return _DEFAULT_REGISTRY


def register_adapter(name: str, factory: AdapterFactory, *,
                     overwrite: bool = False) -> None:
    _DEFAULT_REGISTRY.register(name, factory, overwrite=overwrite)


def list_adapters() -> tuple[str, ...]:
    return _DEFAULT_REGISTRY.names()


def has_adapter(name: str) -> bool:
    return _DEFAULT_REGISTRY.has(name)


def create_adapter(name: str = "codebuddy", **kwargs: Any) -> Any:
    return _DEFAULT_REGISTRY.create(name, **kwargs)


_DEFAULT_REGISTRY = AdapterRegistry()
_DEFAULT_REGISTRY.register("codebuddy", _create_codebuddy_adapter)
_DEFAULT_REGISTRY.register("mock-cli", _create_mock_cli_adapter)

__all__ = [
    "AdapterFactory",
    "AdapterRegistry",
    "AdapterRegistryError",
    "create_adapter",
    "default_registry",
    "has_adapter",
    "list_adapters",
    "register_adapter",
]
