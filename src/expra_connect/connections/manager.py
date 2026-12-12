"""Outgoing connection lifecycle composed from trust, discovery, and transport owners."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, MutableMapping
from dataclasses import replace
from threading import RLock
from typing import TYPE_CHECKING, Any, cast

from ..discovery.candidates import endpoint_rank
from ..discovery.models import DiscoveredNodeCandidate, EndpointCandidate
from ..identity import NodeId
from ..identity.continuity import (
    ContinuityStatus,
    evaluate_identity_continuity,
)
from ..nodes.registry import NodeRegistry
from ..observability import ObservabilityWatcher, ObservationToken
from ..pairing.manager import PairingManager
from ..remote.provider import AuthenticatedNodeProvider
from ..remote.wire_protocol import (
    RemoteAuthError,
    RemoteExecutionError,
    RemoteProtocolError,
    RemoteTransportError,
    parse_hello_capabilities,
)
from ..transport.socket_transport import TLSRemoteTransport
from .state import ConnectionState, ConnectionStatus

LOGGER = logging.getLogger(__name__)

if TYPE_CHECKING:
    from ..runtime.trust_transitions import TrustTransitionCoordinator


class ConnectionManager:
    """Own outgoing providers and project connection state into ``NodeRegistry``."""

    def __init__(
        self,
        *,
        local_id: NodeId,
        pairing: PairingManager,
        registry: NodeRegistry,
        candidates: MutableMapping[str, DiscoveredNodeCandidate],
        provider_factory: Callable[..., Any] = AuthenticatedNodeProvider,
        persist: Callable[[], bool] | None = None,
        transitions: TrustTransitionCoordinator | None = None,
        on_route_attempt: Callable[[str, EndpointCandidate, str, str | None], None]
        | None = None,
        observer: ObservabilityWatcher | None = None,
    ) -> None:
        self._local_id = local_id
        self._pairing = pairing
        self._registry = registry
        self._candidates = candidates
        self._providers: dict[NodeId, AuthenticatedNodeProvider] = {}
        self._provider_factory = provider_factory
        self._persist = persist
        if transitions is None:
            from ..runtime.trust_transitions import TrustTransitionCoordinator

            transitions = TrustTransitionCoordinator()
        self._transitions = transitions
        self._on_route_attempt = on_route_attempt
        self._observer = observer
        self._generations: dict[NodeId, int] = {}
        self._resume_peers: set[NodeId] = set()
        self._lock = RLock()

    @property
    def providers(self) -> tuple[NodeId, ...]:
        with self._lock:
            return tuple(self._providers)

    def connection_generation(self, peer_id: NodeId) -> int:
        with self._lock:
            return self._generations.get(peer_id, 0)

    def is_current_generation(self, peer_id: NodeId, generation: int) -> bool:
        with self._lock:
            return (
                peer_id in self._generations
                and self._generations[peer_id] == generation
            )

    def reconnect(self, peer_id: NodeId) -> AuthenticatedNodeProvider:
        """Replace the physical route while retaining the logical peer."""

        with self._lock:
            self._providers.pop(peer_id, None)
            self._resume_peers.add(peer_id)
            self._set_state(
                peer_id,
                ConnectionState(ConnectionStatus.RESUMING, changed_at=time.time()),
            )
        return self.connect(peer_id)

    def connect(self, peer_id: NodeId) -> AuthenticatedNodeProvider:
        with self._transitions.operation(peer_id) as revision:
            return self._connect_with_revision(peer_id, revision)

    def _connect_with_revision(
        self, peer_id: NodeId, revision: int
    ) -> AuthenticatedNodeProvider:
        with self._lock:
            existing = self._providers.get(peer_id)
            trusted = self._pairing.get_trusted(peer_id)
            if trusted is None:
                raise PermissionError("peer must be discovered and trusted first")
            with self._transitions.local():
                if (
                    not self._transitions.is_current(peer_id, revision)
                    or self._pairing.get_trusted(peer_id) != trusted
                ):
                    raise PermissionError("peer trust changed during connection")
                if existing is not None:
                    return existing
            candidate = self._candidates.get(peer_id.value)
            if candidate is None or not candidate.compatible:
                raise PermissionError("peer must be discovered and trusted first")
            if not candidate.connectable:
                raise ConnectionError("peer is not connectable")
            if candidate.stable_id != peer_id.value:
                self._registry.observe(peer_id, frozenset())
                self._set_state(
                    peer_id,
                    ConnectionState(
                        ConnectionStatus.IDENTITY_CHANGED,
                        reason="discovered peer identity does not match route",
                        changed_at=time.time(),
                    ),
                )
                raise RemoteAuthError("discovered peer identity does not match route")
            endpoints = tuple(
                endpoint
                for endpoint in candidate.endpoint_candidates
                if endpoint.validation != "invalid"
            )
            if not endpoints:
                raise ConnectionError("peer has no connectable endpoint")
            route_decision = evaluate_identity_continuity(
                peer_id=peer_id,
                stored_root_public_key=trusted.root_public_key,
                stored_transport_fingerprint=trusted.transport_fingerprint,
                stored_transport_generation=trusted.transport_generation,
                candidate_node_id=peer_id,
                candidate_root_public_key=candidate.root_public_key,
                candidate_transport_fingerprint=candidate.transport_fingerprint,
                candidate_transport_generation=candidate.transport_generation,
                candidate_transport_proof=candidate.transport_proof,
            )
            if not (
                trusted.transport_fingerprint is None
                or candidate.transport_fingerprint == trusted.transport_fingerprint
                or route_decision.status is ContinuityStatus.VALID_ROTATION
            ):
                self._registry.observe(peer_id, frozenset())
                self._set_state(
                    peer_id,
                    ConnectionState(
                        ConnectionStatus.IDENTITY_CHANGED,
                        reason="peer transport fingerprint changed",
                        changed_at=time.time(),
                    ),
                )
                raise RemoteAuthError("peer transport fingerprint changed")
            if not candidate.transport_fingerprint:
                raise RemoteAuthError("peer has no transport fingerprint")
            generation = self._generations.get(peer_id, 0) + 1
            self._generations[peer_id] = generation
            status = (
                ConnectionStatus.RESUMING
                if peer_id in self._resume_peers
                else ConnectionStatus.CONNECTING
            )
            self._resume_peers.discard(peer_id)
            self._registry.observe(peer_id, frozenset())
            self._set_state(peer_id, ConnectionState(status, changed_at=time.time()))
            errors: list[BaseException] = []
            observer = self._observer
            for endpoint in sorted(endpoints, key=endpoint_rank):
                self._report_route_attempt("connection", endpoint, "started", None)
                observation = self._begin_observation(observer, peer_id)
                try:
                    transport = TLSRemoteTransport(
                        endpoint.address,
                        endpoint.port,
                        expected_fingerprint=candidate.transport_fingerprint,
                    )
                except (
                    OSError,
                    ConnectionError,
                    RemoteExecutionError,
                    RemoteTransportError,
                    TypeError,
                    ValueError,
                ) as error:
                    self._record_route_failure(
                        peer_id, endpoint, error, errors, observer, observation
                    )
                    continue
                try:
                    provider_kwargs: dict[str, Any] = {
                        "node_id": peer_id,
                        "caller_node_id": self._local_id,
                        "secret": trusted.secret,
                        "transport": transport,
                    }
                    if self._provider_factory is AuthenticatedNodeProvider:
                        provider_kwargs["observer"] = observer
                    provider = self._provider_factory(
                        **provider_kwargs,
                    )
                    hello = provider.hello()
                    self._validate_hello_generation(peer_id, trusted, candidate, hello)
                    capabilities = parse_hello_capabilities(hello)
                    active_trusted = self._record_generation(
                        peer_id, trusted, candidate, revision
                    )
                    with self._transitions.local():
                        if (
                            not self._transitions.is_current(peer_id, revision)
                            or self._pairing.get_trusted(peer_id) != active_trusted
                        ):
                            raise RemoteAuthError(
                                "peer trust changed during connection"
                            )
                        self._pairing.mark_auth_ok(peer_id)
                except RemoteProtocolError as error:
                    self._finish_observation(observer, observation, error)
                    if isinstance(error, RemoteAuthError):
                        with self._transitions.local():
                            if (
                                self._transitions.is_current(peer_id, revision)
                                and self._pairing.get_trusted(peer_id) == trusted
                            ):
                                self._pairing.mark_auth_failure(peer_id)
                    self._report_route_attempt(
                        "connection", endpoint, "failed", str(error)
                    )
                    self._set_state(
                        peer_id,
                        ConnectionState(
                            ConnectionStatus.AUTHENTICATION_FAILED,
                            reason=str(error),
                            changed_at=time.time(),
                        ),
                    )
                    raise
                except (
                    OSError,
                    ConnectionError,
                    RemoteExecutionError,
                    RemoteTransportError,
                ) as error:
                    self._record_route_failure(
                        peer_id, endpoint, error, errors, observer, observation
                    )
                    continue
                except Exception as error:
                    self._finish_observation(observer, observation, error)
                    raise
                self._finish_observation(observer, observation)
                with self._transitions.local():
                    if (
                        not self._transitions.is_current(peer_id, revision)
                        or self._pairing.get_trusted(peer_id) != active_trusted
                    ):
                        raise RemoteAuthError("peer trust changed during connection")
                    self._registry.observe(peer_id, capabilities)
                    self._registry.promote(peer_id, permissions=capabilities)
                    self._providers[peer_id] = provider
                    self._set_state(peer_id, ConnectionState.online(now=time.time()))
                    self._mark_success(peer_id, endpoint)
                    self._report_route_attempt(
                        "connection", endpoint, "succeeded", None
                    )
                    return cast(AuthenticatedNodeProvider, provider)
            reason = str(errors[-1]) if errors else "all endpoint routes failed"
            self._providers.pop(peer_id, None)
            self._set_state(
                peer_id,
                ConnectionState.offline(reason, now=time.time()),
            )
            if errors:
                raise errors[-1]
            raise ConnectionError(reason)

    def _report_route_attempt(
        self,
        phase: str,
        endpoint: EndpointCandidate,
        outcome: str,
        error: str | None,
    ) -> None:
        if self._on_route_attempt is None:
            return
        try:
            self._on_route_attempt(phase, endpoint, outcome, error)
        except Exception:
            LOGGER.debug("Connection route callback failed", exc_info=True)

    @staticmethod
    def _begin_observation(
        observer: ObservabilityWatcher | None, peer_id: NodeId
    ) -> ObservationToken | None:
        if observer is None:
            return None
        try:
            return observer.begin(f"connection:{peer_id.value}")
        except Exception:
            LOGGER.debug("Connection observer begin failed", exc_info=True)
            return None

    @staticmethod
    def _finish_observation(
        observer: ObservabilityWatcher | None,
        observation: ObservationToken | None,
        error: BaseException | None = None,
    ) -> None:
        if observer is None or observation is None:
            return
        try:
            if error is None:
                observer.finish(observation)
            else:
                observer.finish(
                    observation,
                    outcome="failure",
                    detail=type(error).__name__,
                )
        except Exception:
            LOGGER.debug("Connection observer finish failed", exc_info=True)

    def _record_route_failure(
        self,
        peer_id: NodeId,
        endpoint: EndpointCandidate,
        error: BaseException,
        errors: list[BaseException],
        observer: ObservabilityWatcher | None,
        observation: ObservationToken | None,
    ) -> None:
        errors.append(error)
        self._finish_observation(observer, observation, error)
        self._mark_failure(peer_id, endpoint)
        self._report_route_attempt("connection", endpoint, "failed", str(error))

    @staticmethod
    def _validate_hello_generation(
        peer_id: NodeId,
        trusted: Any,
        candidate: DiscoveredNodeCandidate,
        hello: dict[str, Any],
    ) -> None:
        continuity_fields = (
            "transport_fingerprint",
            "root_public_key",
            "transport_generation",
            "transport_proof",
        )
        if all(hello.get(field) is None for field in continuity_fields):
            if candidate.transport_fingerprint == trusted.transport_fingerprint:
                return
            raise RemoteAuthError("replacement transport has no continuity proof")
        for field in continuity_fields:
            expected = getattr(candidate, field)
            if expected is not None and hello.get(field) != expected:
                raise RemoteAuthError("hello transport continuity does not match route")

        decision = evaluate_identity_continuity(
            peer_id=peer_id,
            stored_root_public_key=trusted.root_public_key,
            stored_transport_fingerprint=trusted.transport_fingerprint,
            stored_transport_generation=trusted.transport_generation,
            candidate_node_id=peer_id,
            candidate_root_public_key=hello.get("root_public_key"),
            candidate_transport_fingerprint=hello.get("transport_fingerprint"),
            candidate_transport_generation=hello.get("transport_generation"),
            candidate_transport_proof=hello.get("transport_proof"),
        )
        if (
            trusted.transport_fingerprint is None
            or candidate.transport_fingerprint == trusted.transport_fingerprint
        ):
            return
        if decision.status is not ContinuityStatus.VALID_ROTATION:
            raise RemoteAuthError("transport continuity proof is invalid")

    def _record_generation(
        self,
        peer_id: NodeId,
        trusted: Any,
        candidate: DiscoveredNodeCandidate,
        revision: int,
    ) -> Any:
        if candidate.transport_fingerprint == trusted.transport_fingerprint:
            return trusted
        updated = replace(
            trusted,
            transport_fingerprint=candidate.transport_fingerprint,
            root_public_key=candidate.root_public_key,
            transport_generation=candidate.transport_generation,
            transport_proof=candidate.transport_proof,
        )
        with self._transitions.local():
            if (
                not self._transitions.is_current(peer_id, revision)
                or self._pairing.get_trusted(peer_id) != trusted
            ):
                raise RemoteAuthError("peer trust changed during connection")
            self._pairing.trusted[peer_id] = updated
            if self._persist is None:
                return updated
            try:
                persisted = self._persist()
            except Exception as error:
                self._pairing.trusted[peer_id] = trusted
                raise RemoteAuthError(
                    "transport generation was not durably persisted"
                ) from error
            if not persisted:
                self._pairing.trusted[peer_id] = trusted
                raise RemoteAuthError("transport generation was not durably persisted")
            return updated

    def disconnect(self, peer_id: NodeId, *, reason: str = "disconnected") -> None:
        with self._lock:
            self._generations[peer_id] = self._generations.get(peer_id, 0) + 1
            self._providers.pop(peer_id, None)
            self._set_state(peer_id, ConnectionState.offline(reason, now=time.time()))

    def disconnect_all(self) -> None:
        for peer_id in self.providers:
            self.disconnect(peer_id)

    def _set_state(self, peer_id: NodeId, state: ConnectionState) -> None:
        if self._registry.record(peer_id) is not None:
            self._registry.set_connection(peer_id, state)

    def _mark_success(self, peer_id: NodeId, endpoint: EndpointCandidate) -> None:
        candidate = self._candidates.get(peer_id.value)
        if candidate is None:
            return
        now = time.time()
        updated = tuple(
            replace(item, last_success=now) if item.key == endpoint.key else item
            for item in candidate.endpoint_candidates
        )
        self._candidates[peer_id.value] = replace(
            candidate, endpoint_candidates=updated
        )

    def _mark_failure(self, peer_id: NodeId, endpoint: EndpointCandidate) -> None:
        candidate = self._candidates.get(peer_id.value)
        if candidate is None:
            return
        now = time.time()
        updated = tuple(
            replace(item, last_failure=now) if item.key == endpoint.key else item
            for item in candidate.endpoint_candidates
        )
        self._candidates[peer_id.value] = replace(
            candidate, endpoint_candidates=updated
        )
