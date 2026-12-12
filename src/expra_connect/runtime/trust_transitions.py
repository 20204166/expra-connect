"""Local synchronization and stale-operation fencing for pairing transitions."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager

from ..identity import NodeId


class TrustTransitionCoordinator:
    """Serialize local transition commits without owning trust state."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._revisions: dict[NodeId, int] = {}
        self._active_operations: dict[NodeId, int] = {}

    @contextmanager
    def local(self) -> Iterator[None]:
        """Hold the lock only while changing local state or its projections."""
        with self._lock:
            yield

    @contextmanager
    def operation(self, peer_id: NodeId) -> Iterator[int]:
        """Track one in-flight peer operation without holding the transition lock."""
        with self._lock:
            revision = self._revisions.get(peer_id, 0)
            self._active_operations[peer_id] = (
                self._active_operations.get(peer_id, 0) + 1
            )
        try:
            yield revision
        finally:
            with self._lock:
                active = self._active_operations[peer_id] - 1
                if active:
                    self._active_operations[peer_id] = active
                else:
                    del self._active_operations[peer_id]
                    self._revisions.pop(peer_id, None)

    def is_current(self, peer_id: NodeId, revision: int) -> bool:
        with self._lock:
            return self._revisions.get(peer_id, 0) == revision

    def invalidate(self, peer_id: NodeId) -> int:
        """Fence active work for a locally revoked peer."""
        with self._lock:
            if peer_id not in self._active_operations:
                raise RuntimeError("peer invalidation requires an active operation")
            revision = self._revisions.get(peer_id, 0) + 1
            self._revisions[peer_id] = revision
            return revision
