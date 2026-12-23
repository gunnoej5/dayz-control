"""Synchronized registry + runtime map with atomic refresh (V3 M3).

reload() builds the next registry/runtime map aside and swaps it in one step.
InstanceRuntime objects (locks, caches, service adapters) are reused for ids
whose configuration is unchanged, so in-flight requests and background samplers
keep working. Requests resolve a runtime once and hold that reference.
"""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from instances import InstanceRegistry, InstanceRuntime, load_registry
from jobs import RegistryConflict, registry_revision


@dataclass(frozen=True)
class Snapshot:
    registry: InstanceRegistry
    runtimes: dict[str, InstanceRuntime]
    default_runtime: InstanceRuntime
    revision: str


class RegistryManager:
    def __init__(self, project_root: Path, path: Path | None = None, environ: dict[str, str] | None = None,
                 loader: Callable[..., InstanceRegistry] = load_registry,
                 on_swap: Callable[[Snapshot], None] | None = None):
        self.project_root = Path(project_root)
        self.environ = os.environ if environ is None else environ
        selected = path
        if selected is None:
            override = self.environ.get("DAYZ_INSTANCES_FILE")
            selected = Path(override).expanduser() if override else self.project_root / "config" / "instances.json"
        self.path = Path(selected).resolve(strict=False)
        self._loader = loader
        self._on_swap = on_swap
        self._lock = threading.RLock()
        self._snapshot: Snapshot | None = None

    @property
    def snapshot(self) -> Snapshot:
        snap = self._snapshot
        if snap is None:
            raise RuntimeError("Registry has not been loaded")
        return snap

    def _build(self, previous: Snapshot | None) -> Snapshot:
        before = registry_revision(self.path)
        registry = self._loader(self.project_root, self.path, self.environ)
        if registry_revision(self.path) != before:
            raise RegistryConflict("Registry changed on disk while it was being loaded; retry the refresh")
        old = previous.runtimes if previous else {}
        runtimes: dict[str, InstanceRuntime] = {}
        for config in registry.instances:
            existing = old.get(config.id)
            runtimes[config.id] = existing if existing is not None and existing.config == config \
                else InstanceRuntime(config)
        return Snapshot(registry, runtimes, runtimes[registry.default_instance_id], before)

    def _swap(self, snap: Snapshot) -> Snapshot:
        self._snapshot = snap
        if self._on_swap:
            self._on_swap(snap)
        return snap

    def load(self) -> Snapshot:
        with self._lock:
            return self._swap(self._build(None))

    def reload(self, expected_revision: str | None = None) -> Snapshot:
        """Atomic refresh. A failure (invalid/changed registry) leaves the current state untouched."""
        with self._lock:
            if expected_revision is not None and registry_revision(self.path) != expected_revision:
                raise RegistryConflict("Registry changed on disk since the expected revision; reconcile first")
            return self._swap(self._build(self._snapshot))

    def get(self, instance_id: str) -> InstanceRuntime | None:
        return self.snapshot.runtimes.get(instance_id)

    def fleet(self) -> tuple[str, tuple[InstanceRuntime, ...]]:
        snap = self.snapshot
        return snap.registry.default_instance_id, tuple(snap.runtimes.values())
