"""Application-neutral composition root for the headless connection core."""

from __future__ import annotations

import hmac
import logging
import threading
from types import TracebackType
from typing import Any

from typing_extensions import Self

from ..cluster import (
    Cluster,
    ClusterStore,
    FailoverCoordinator,
    RoleState,
)
from ..cluster import ClusterRole as RegistryClusterRole
from ..connections.manager import ConnectionManager
from ..data.permissions import (
    READ_PERMISSIONS,
    NodeCapability,
    NodePermission,
)
from ..discovery.models import DiscoveredNodeCandidate
from ..discovery.network import (
    REAP_TICK_SECONDS,
    DiscoveryAdvertisement,
    NetworkDiscovery,
)
from ..identity import (
    NodeId,
    NodeIdentity,
    node_identity_fingerprint,
)
from ..identity.continuity import (
    ContinuityStatus,
    evaluate_identity_continuity,
)
from ..identity.device_identity import DeviceIdentityRuntimeMixin
from ..identity.profile_state import ProfileLock, load_profile_identity
from ..identity.transport_generation import (
    TransportGenerationManager,
    TransportStateError,
)
from ..nodes.registry import NodeRegistry, TrustState
from ..observability import ObservabilityWatcher, observation_scope
from ..pairing.flow import NetworkPairing
from ..pairing.manager import (
    PairingManager,
    PeerGrant,
    PendingPairing,
    RelationshipState,
    TrustedPeer,
)
from ..pairing.target import handle_pairing_request
from ..persistence import StateDataError, YamlStateStore
from ..remote.models import NodeStatus
from ..remote.role_operations import RuntimeClusterOperations
from ..remote.service import RemoteService
from ..remote.wire_protocol import (
    CapabilityElevationRequest,
    PairingControlRequest,
    PairingRequest,
    RemoteRequest,
)
from ..remote.wire_protocol import (
    PeerGrant as WirePeerGrant,
)
from ..sharing.capabilities import CapabilityShare
from ..surfaces.registry import SurfaceRegistry, SurfaceRuntimeMixin
from ..transport.server import (
    PairingSocketServer,
    RemoteSocketServer,
)
from ..transport.tls_material import (
    ensure_tls_material,
    ensure_tls_material_generation,
    server_context,
)
from .config import ConnectConfig as ConnectConfig  # noqa: PLC0414
from .config import RuntimeState as RuntimeState  # noqa: PLC0414
from .config import RuntimeStatus as RuntimeStatus  # noqa: PLC0414
from .diagnostics import build_diagnostics, build_peer_diagnostics
from .persistence import (
    cluster_state_from_runtime,
    peer_grant_from_json,
    pending_pairing_from_json,
    trust_state_document,
    trusted_peer_from_json,
)
from .trust_transitions import TrustTransitionCoordinator

LOGGER = logging.getLogger(__name__)


def _stop_component(component: Any, name: str) -> None:
    if component is None:
        return
    try:
        component.stop()
    except Exception:
        LOGGER.debug("%s shutdown failed", name, exc_info=True)


class PersistenceError(RuntimeError):
    """Raised when a trust transition cannot be durably committed."""


class ConnectRuntime(
    DeviceIdentityRuntimeMixin, SurfaceRuntimeMixin, RuntimeClusterOperations
):
    """Compose the mature peer components without doing work in construction."""

    def __init__(
        self, config: ConnectConfig, *, observer: ObservabilityWatcher | None = None
    ) -> None:
        self.config = config
        self._observer = observer if observer is not None else ObservabilityWatcher()
        self._identity: NodeIdentity | None = None
        self._pairing: PairingManager | None = None
        self._registry: NodeRegistry | None = None
        self._cluster: Cluster | None = None
        self._cluster_store: ClusterStore | None = None
        self._cluster_capability_grants: tuple[Any, ...] = ()
        self._failover_coordinator: FailoverCoordinator | None = None
        self._sharing = CapabilityShare()
        self._surface_registry = SurfaceRegistry()
        self._server: RemoteSocketServer | None = None
        self._pairing_server: PairingSocketServer | None = None
        self._service: RemoteService | None = None
        self._discovery: NetworkDiscovery | None = None
        self._expiry_stop: threading.Event | None = None
        self._expiry_thread: threading.Thread | None = None
        self._peers: dict[str, DiscoveredNodeCandidate] = {}
        self._connection_manager: ConnectionManager | None = None
        self._transport_generations: TransportGenerationManager | None = None
        self._network_pairing: NetworkPairing | None = None
        self._persistence_ready = False
        self._pending_permissions: dict[str, frozenset[str]] = {}
        self._profile_lock: ProfileLock | None = None
        self._lifecycle_lock = threading.RLock()
        self._trust_transitions = TrustTransitionCoordinator()
        self._inbound_pairing_lock = threading.Lock()
        self._generation, self._status = 0, RuntimeStatus(RuntimeState.STOPPED)

    @property
    def status(self) -> RuntimeStatus:
        return self._status

    @property
    def started(self) -> bool:
        return self._status.state is RuntimeState.STARTED

    @property
    def identity(self) -> NodeIdentity | None:
        return self._identity

    @property
    def registry(self) -> NodeRegistry | None:
        return self._registry

    @property
    def pairing(self) -> PairingManager | None:
        return self._pairing

    @property
    def sharing(self) -> CapabilityShare:
        return self._sharing

    @property
    def cluster(self) -> Cluster | None:
        return self._cluster

    @property
    def peers(self) -> tuple[DiscoveredNodeCandidate, ...]:
        return tuple(self._peers.values())

    @property
    def connections(self) -> tuple[NodeId, ...]:
        return self._connection_manager.providers if self._connection_manager else ()

    @property
    def transport_generations(self) -> TransportGenerationManager | None:
        return self._transport_generations

    def reconnect_peer(self, peer_id: NodeId) -> Any:
        """Reconnect a logical peer without changing trust or membership."""

        manager = self._connection_manager
        if manager is None:
            raise RuntimeError("runtime has not started")
        reconnect = getattr(manager, "reconnect", None)
        if callable(reconnect):
            return reconnect(peer_id)
        manager.disconnect(peer_id, reason="reconnect")
        return manager.connect(peer_id)

    def rotate_transport(self) -> RuntimeStatus:
        """Activate a root-authorized TLS generation and restart the listener."""
        if (
            not self.started
            or self._identity is None
            or self._transport_generations is None
        ):
            raise RuntimeError("runtime must be started before transport rotation")
        next_generation = self._transport_generations.current.generation + 1
        material = ensure_tls_material_generation(
            self.config.profile_dir, self._identity.node_id.value, next_generation
        )
        self._transport_generations.prepare(material.fingerprint)
        self._transport_generations.activate(next_generation)
        self.shutdown()
        status = self.start()
        if status.state is not RuntimeState.STARTED:
            self._transport_generations.rollback_active()
            self.start()
            raise TransportStateError("transport rotation could not restart listener")
        return status

    def diagnostics(self) -> dict[str, Any]:
        """Return operational state without credentials or invitation material."""
        return build_diagnostics(self)

    def connect_peer(self, peer_id: NodeId) -> Any:
        manager = self._connection_manager
        if manager is None:
            raise RuntimeError("runtime has not started")
        return manager.connect(peer_id)

    def disconnect_peer(self, peer_id: NodeId, *, reason: str = "disconnected") -> None:
        """Forget one outgoing provider while retaining trust and membership."""

        if self._connection_manager is not None:
            self._connection_manager.disconnect(peer_id, reason=reason)

    def pair_peer(
        self,
        peer_id: NodeId,
        *,
        permissions: frozenset[str] = frozenset({NodePermission.READ_STATE.value}),
        cancel_event: threading.Event | None = None,
    ) -> TrustedPeer:
        """Complete an explicit network pairing with a discovered candidate."""

        pairing = self._network_pairing
        if pairing is None:
            raise RuntimeError("runtime must be started before pairing")
        return pairing.pair(peer_id, permissions=permissions, cancel_event=cancel_event)

    def repair_peer(
        self,
        peer_id: NodeId,
        *,
        permissions: frozenset[str] = frozenset({NodePermission.READ_STATE.value}),
        cancel_event: threading.Event | None = None,
    ) -> TrustedPeer:
        """Replace broken directional credentials for the same proven identity.

        Repair is explicit and directional: it replaces only the outbound
        ``TrustedPeer`` and the target's matching inbound ``PeerGrant``. It never
        establishes a relationship (use :meth:`pair_peer`), never restores
        connectivity (use :meth:`reconnect_peer`), and never removes an
        unrelated reverse-direction relationship.
        """

        pairing = self._network_pairing
        if pairing is None:
            raise RuntimeError("runtime must be started before repair")
        return pairing.repair(
            peer_id, permissions=permissions, cancel_event=cancel_event
        )

    def _project_registry_trust(self, peer_id: NodeId) -> None:
        """Clear a stale revocation tombstone once canonical trust is restored."""

        registry = self._registry
        if registry is None or registry.record(peer_id) is None:
            return
        registry.hydrate_trust(peer_id)

    def peer_relationship(self, peer_id: NodeId) -> RelationshipState:
        """Return the canonical directional relationship with one peer."""
        return self._require_pairing().relationship(peer_id)

    def pairing_diagnostics(self, peer_id: NodeId) -> dict[str, Any]:
        """Return deterministic, secret-free directional pairing evidence."""
        return build_peer_diagnostics(self, peer_id)

    def begin_pairing(self, peer_id: NodeId, **kwargs: Any) -> PendingPairing:
        pairing = self._require_pairing()
        with self._trust_transitions.local():
            return pairing.begin(peer_id, **kwargs)

    def approve_pairing(
        self, transaction_id: str, permissions: frozenset[str]
    ) -> PeerGrant:
        allowed = frozenset(permission.value for permission in READ_PERMISSIONS)
        if not permissions <= allowed:
            raise ValueError("pairing approval permissions must be read-only")
        pairing = self._require_pairing()
        with self._trust_transitions.local():
            snap = pairing.snapshot()
            grant = pairing.approve(transaction_id, permissions)
            if not self._save_trust_state():
                pairing.restore_snapshot(snap)
                raise PersistenceError("pairing approval was not durably persisted")
            self._project_registry_trust(grant.caller_id)
            self._refresh_live_grants()
            return grant

    def revoke_peer(self, peer_id: NodeId, *, _refresh: bool = True) -> None:
        pairing = self._require_pairing()
        with self._trust_transitions.operation(peer_id):
            with self._trust_transitions.local():
                snap = pairing.snapshot()
                pending_sidecar = {
                    transaction_id: self._pending_permissions[transaction_id]
                    for transaction_id, pending in snap.pending.items()
                    if pending.peer_id == peer_id
                    and transaction_id in self._pending_permissions
                }
                self._trust_transitions.invalidate(peer_id)
                pairing.revoke(peer_id)
                for transaction_id in pending_sidecar:
                    self._pending_permissions.pop(transaction_id, None)
                self._surface_registry.revoke_source(peer_id)
                self._sharing.revoke_peer(peer_id)
                if not self._save_trust_state():
                    pairing.restore_snapshot(snap)
                    self._pending_permissions.update(pending_sidecar)
                    raise PersistenceError("peer revocation was not durably persisted")
                if (
                    self._registry is not None
                    and self._registry.record(peer_id) is not None
                ):
                    self._registry.revoke(peer_id)
                self._peers.pop(peer_id.value, None)
                if _refresh:
                    self._refresh_live_grants()
            if self._connection_manager is not None:
                self._connection_manager.disconnect(peer_id, reason="revoked")

    def _revoke_self(self, peer_id: NodeId) -> dict[str, Any]:
        self.revoke_peer(peer_id, _refresh=False)
        return {"revoked": True, "node_id": peer_id.value}

    def _require_pairing(self) -> PairingManager:
        if self._pairing is None:
            raise RuntimeError("runtime has not started")
        return self._pairing

    def start(self) -> RuntimeStatus:
        with self._lifecycle_lock:
            return self._start_locked()

    def _start_locked(self) -> RuntimeStatus:
        if self._status.state is RuntimeState.STARTED:
            return self._status
        self._generation += 1
        generation = self._generation
        self._status = RuntimeStatus(RuntimeState.STARTING)
        try:
            profile_lock = ProfileLock(self.config.profile_dir)
            with observation_scope(self._observer, "profile:lock_acquire"):
                profile_lock.acquire()
            self._profile_lock = profile_lock
            self._load_identity()
            self._load_persisted_state()
            return self._start_components(generation)
        except (KeyError, OSError, TypeError, ValueError, StateDataError) as error:
            self._status = RuntimeStatus(
                RuntimeState.PERSISTENCE_FAILED, reason=str(error)
            )
            self._clear_components()
            self._release_profile_lock()
            return self._status
        except BaseException:
            self._status = RuntimeStatus(RuntimeState.STOPPED)
            try:
                self._clear_components()
            finally:
                self._release_profile_lock()
            raise

    def shutdown(self) -> None:
        with self._lifecycle_lock:
            try:
                self._shutdown_locked()
            finally:
                self._release_profile_lock()

    def _release_profile_lock(self) -> None:
        profile_lock = self._profile_lock
        self._profile_lock = None
        if profile_lock is not None:
            with observation_scope(self._observer, "profile:lock_release"):
                profile_lock.release()

    def _shutdown_locked(self) -> None:
        self._generation += 1
        if self._connection_manager is not None:
            self._connection_manager.disconnect_all()
        self._save_persisted_state()
        self._surface_registry.clear_grants()
        self._sharing.clear_grants()
        self._stop_expiry_worker()
        discovery, server = self._discovery, self._server
        pairing_server = self._pairing_server
        self._discovery = None
        self._server = None
        self._pairing_server = None
        self._service = None
        self._connection_manager = None
        self._network_pairing = None
        self._peers.clear()
        for component, name in (
            (discovery, "discovery"),
            (pairing_server, "pairing listener"),
            (server, "service listener"),
        ):
            _stop_component(component, name)
        self._status = RuntimeStatus(RuntimeState.STOPPED)

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(
        self,
        _type: type[BaseException] | None,
        _value: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        self.shutdown()

    def _load_identity(self) -> None:
        self._identity, self._device_identity = load_profile_identity(
            self.config.profile_dir,
            self.config.device_hardware_provider,
            self._observer,
        )

    def _load_persisted_state(self) -> None:
        if self._identity is None:
            raise RuntimeError("identity must be loaded first")
        self._persistence_ready = False
        self._pairing = PairingManager(self._identity.node_id)
        self._registry = NodeRegistry(
            self._identity.node_id, cluster_enabled=self.config.cluster_enabled
        )
        if self.config.cluster_enabled:
            cluster_store = ClusterStore(self.config.profile_dir / "cluster.yaml")
            self._cluster_store = cluster_store
            if cluster_store.exists():
                persisted = cluster_store.load()
                self._cluster = Cluster.from_state(self._identity.node_id, persisted)
                self._cluster_capability_grants = tuple(persisted.capability_grants)
            else:
                self._cluster = Cluster(self._identity.node_id)
            self._failover_coordinator = FailoverCoordinator(
                RoleState(
                    tuple(self._cluster.assignments.values()),
                    self._cluster.epoch,
                    self._cluster.promotion_epochs,
                    self._cluster.capability_grants,
                ),
                persist=self._persist_failover_state,
            )
        state = YamlStateStore(self.config.profile_dir / "trust.yaml", kind="trust")
        if state.exists():
            document = state.load()
            for raw in document.get("grants", []):
                grant = peer_grant_from_json(raw)
                self._pairing.grants[grant.caller_id] = grant
            for raw in document.get("trusted", []):
                trusted = trusted_peer_from_json(raw)
                self._pairing.trusted[trusted.peer_id] = trusted
            for raw in document.get("pending", []):
                pending, permissions = pending_pairing_from_json(raw)
                self._pairing.pending[pending.transaction_id] = pending
                self._pending_permissions[pending.transaction_id] = permissions
            self._wire_grants()
        self._hydrate_registry_membership()
        self._connection_manager = ConnectionManager(
            local_id=self._identity.node_id,
            pairing=self._pairing,
            registry=self._registry,
            candidates=self._peers,
            persist=self._save_trust_state,
            transitions=self._trust_transitions,
            on_route_attempt=self.config.on_route_attempt,
            observer=self._observer,
        )
        self._transport_generations = TransportGenerationManager(
            self._identity,
            store=YamlStateStore(self.config.profile_dir / "transport.yaml"),
        )
        self._persistence_ready = True

    def _start_components(self, generation: int) -> RuntimeStatus:
        if self._identity is None or self._pairing is None:
            raise RuntimeError("runtime state is incomplete")
        profile = self.config.profile_dir
        self._transport_generations = (
            self._transport_generations
            or TransportGenerationManager(
                self._identity,
                store=YamlStateStore(profile / "transport.yaml"),
            )
        )
        if self._transport_generations.current_generation is None:
            material = ensure_tls_material(profile, self._identity.node_id.value)
            self._transport_generations.initialize(material.fingerprint)
        else:
            generation = self._transport_generations.current.generation
            legacy = ensure_tls_material(profile, self._identity.node_id.value)
            material = (
                legacy
                if generation == 1
                else ensure_tls_material_generation(
                    profile, self._identity.node_id.value, generation
                )
            )
        if self._transport_generations.current.fingerprint != material.fingerprint:
            raise TransportStateError("TLS material does not match trusted generation")
        service = RemoteService(
            node_id=self._identity.node_id,
            display_name=self.config.display_name,
            hostname=self.config.resolved_hostname,
            platform=self.config.resolved_platform,
            status=NodeStatus.ONLINE,
            capabilities=(
                self.config.capabilities | {NodeCapability.REMOTE_MANAGEMENT}
                if self._cluster is not None
                else self.config.capabilities
            ),
            provider=(
                self.config.provider if self.config.provider is not None else object()
            ),
            secret=self._identity.secret,
            app_version=self.config.app_version,
            grants=self._wire_grants(),
            cluster_capability_grants=self._cluster_capability_grants,
            identity_fingerprint=node_identity_fingerprint(self._identity.node_id),
            transport_fingerprint=material.fingerprint,
            root_public_key=self._identity.root_public_key,
            transport_generation=self._transport_generations.current.generation,
            transport_proof=self._transport_generations.current.proof,
            capability_share=self._sharing,
            surface_registry=self._surface_registry,
            idempotency_store=YamlStateStore(
                self.config.profile_dir / "idempotency.yaml"
            ),
            cluster_id=self._cluster.cluster_id if self._cluster is not None else None,
            coordinator_epoch=(self._cluster.epoch.epoch if self._cluster else None),
            fencing_token=(
                self._cluster.epoch.fencing_token if self._cluster else None
            ),
            role_handler=self._handle_role_request
            if self._cluster is not None
            else None,
            trust_revoke_handler=self._revoke_self,
            trust_revoke_commit=self._refresh_live_grants,
            observer=self._observer,
        )
        server = RemoteSocketServer(
            service,
            host=self.config.bind_host,
            preferred_port=self.config.preferred_port,
            ssl_context=server_context(material),
            allow_pairing=False,
        )
        pairing_server = PairingSocketServer(
            host=self.config.bind_host,
            port=self.config.pairing_port,
            ssl_context=server_context(material),
            pairing_handler=self._handle_pairing_request,
            pair_confirm_handler=self._handle_pairing_control,
            pair_abort_handler=self._handle_pairing_control,
            elevation_handler=self._handle_elevation_request,
        )
        try:
            server.start()
            pairing_server.start()
        except BaseException as error:
            try:
                pairing_server.stop()
            finally:
                server.stop()
            self._clear_components()
            if isinstance(error, OSError):
                self._status = RuntimeStatus(
                    RuntimeState.LISTENER_UNAVAILABLE, reason=str(error)
                )
                return self._status
            raise
        self._server = server
        self._pairing_server = pairing_server
        self._service = service
        self._network_pairing = NetworkPairing(
            identity=self._identity,
            transport_fingerprint=material.fingerprint,
            root_public_key=self._identity.root_public_key,
            transport_generation=self._transport_generations.current.generation,
            transport_proof=self._transport_generations.current.proof,
            pairing=self._pairing,
            candidates=self._peers,
            persist=self._save_trust_state,
            transitions=self._trust_transitions,
            on_commit=self._project_registry_trust,
            on_route_attempt=self.config.on_route_attempt,
        )
        bound_port = server.bound_port
        pairing_bound_port = pairing_server.bound_port
        advertisement = DiscoveryAdvertisement(
            stable_id=self._identity.node_id.value,
            display_name=self.config.display_name,
            hostname=self.config.resolved_hostname,
            app_version=self.config.app_version,
            platform=self.config.resolved_platform,
            connectable=bound_port is not None,
            port=bound_port,
            pairing_port=pairing_bound_port,
            identity_fingerprint=node_identity_fingerprint(self._identity.node_id),
            transport_fingerprint=material.fingerprint,
            root_public_key=self._identity.root_public_key,
            transport_generation=self._transport_generations.current.generation,
            transport_proof=self._transport_generations.current.proof,
            advertised_addresses=self.config.advertised_addresses,
        )
        if not self.config.discovery_enabled:
            return self._started_status(
                server, pairing_server, material.fingerprint, False, True, None
            )
        try:
            discovery = NetworkDiscovery(
                self._identity.node_id,
                advertisement=advertisement,
                backend_factory=self.config.discovery_backend_factory,
                service_type=self.config.service_type,
                on_event=lambda kind, payload: self._on_discovery(
                    generation, kind, payload
                ),
            )
        except Exception as error:  # noqa: BLE001 - discovery is optional.
            return self._started_status(
                server,
                pairing_server,
                material.fingerprint,
                False,
                False,
                f"Discovery setup failed: {error}",
            )
        if discovery.start():
            self._discovery = discovery
            self._start_expiry_worker(generation, discovery)
            return self._started_status(
                server, pairing_server, material.fingerprint, True, False, None
            )
        self._discovery = discovery
        return self._started_status(
            server,
            pairing_server,
            material.fingerprint,
            False,
            False,
            discovery.unavailable_reason,
        )

    def _started_status(
        self,
        server: RemoteSocketServer,
        pairing_server: PairingSocketServer,
        fingerprint: str,
        discovery_started: bool,
        discovery_disabled: bool,
        discovery_reason: str | None,
    ) -> RuntimeStatus:
        self._status = RuntimeStatus(
            RuntimeState.STARTED,
            listener_started=True,
            discovery_started=discovery_started,
            discovery_disabled=discovery_disabled,
            discovery_reason=discovery_reason,
            bound_host=self.config.bind_host,
            bound_port=server.bound_port,
            pairing_bound_port=pairing_server.bound_port,
            preferred_port_honored=server.preferred_port_honored,
            tls_fingerprint=fingerprint,
        )
        return self._status

    def _on_discovery(self, generation: int, kind: str, payload: Any) -> None:
        with self._lifecycle_lock:
            if generation != self._generation or not self.started:
                return
            if kind == "candidate" and isinstance(payload, DiscoveredNodeCandidate):
                if not self._trusted_candidate_is_valid(payload):
                    return
                self._peers[payload.stable_id] = payload
                if self._registry is not None:
                    self._registry.observe(NodeId(payload.stable_id), frozenset())
            elif kind == "lost":
                peer_id = str(payload)
                self._peers.pop(peer_id, None)
                if self._registry is not None:
                    try:
                        self.disconnect_peer(NodeId(peer_id), reason="peer disappeared")
                    except ValueError:
                        pass
            if self.config.on_discovery is not None:
                self.config.on_discovery(kind, payload)

    def _trusted_candidate_is_valid(self, candidate: DiscoveredNodeCandidate) -> bool:
        if self._pairing is None:
            return False
        try:
            peer_id = NodeId(candidate.stable_id)
        except ValueError:
            return False
        peer = self._pairing.get_trusted(peer_id) or self._pairing.get_grant(peer_id)
        if peer is None:
            return True
        if (
            peer.identity_fingerprint
            and candidate.identity_fingerprint != peer.identity_fingerprint
        ):
            return False
        if (
            peer.transport_fingerprint is None
            or candidate.transport_fingerprint == peer.transport_fingerprint
        ):
            return True
        decision = evaluate_identity_continuity(
            peer_id=peer_id,
            stored_root_public_key=peer.root_public_key,
            stored_transport_fingerprint=peer.transport_fingerprint,
            stored_transport_generation=peer.transport_generation,
            candidate_node_id=peer_id,
            candidate_root_public_key=candidate.root_public_key,
            candidate_transport_fingerprint=candidate.transport_fingerprint,
            candidate_transport_generation=candidate.transport_generation,
            candidate_transport_proof=candidate.transport_proof,
        )
        return decision.status is ContinuityStatus.VALID_ROTATION

    def _handle_pairing_request(self, request: PairingRequest) -> dict[str, Any]:
        return handle_pairing_request(self, request)

    def _handle_pairing_control(self, request: PairingControlRequest) -> bool:
        with self._trust_transitions.local():
            return self._handle_pairing_control_locked(request)

    def _handle_pairing_control_locked(self, request: PairingControlRequest) -> bool:
        pairing = self._require_pairing()
        pending = pairing.pending.get(request.transaction_id)
        expected_permissions = self._pending_permissions.get(request.transaction_id)
        if (
            pending is None
            or expected_permissions is None
            or expected_permissions
            != frozenset(permission.value for permission in request.permissions)
        ):
            return False
        if (
            pending.peer_id != request.caller_node_id
            or pending.identity_fingerprint != request.identity_fingerprint
            or pending.transport_fingerprint != request.transport_fingerprint
            or pending.secret != request.secret
            or pending.expires_at != request.expires_at
        ):
            return False
        if request.operation == "pair_abort":
            snap = pairing.snapshot()
            previous_permissions = self._pending_permissions.get(request.transaction_id)
            pairing.abort(request.transaction_id)
            self._pending_permissions.pop(request.transaction_id, None)
            if self._save_trust_state():
                return True
            pairing.restore_snapshot(snap)
            if previous_permissions is not None:
                self._pending_permissions[request.transaction_id] = previous_permissions
            return False
        if request.operation != "pair_confirm":
            return False
        snap = pairing.snapshot()
        try:
            grant = pairing.approve(request.transaction_id, expected_permissions)
        except ValueError:
            return False
        pairing.pending.pop(request.transaction_id, None)
        self._pending_permissions.pop(request.transaction_id, None)
        if not self._save_trust_state():
            pairing.restore_snapshot(snap)
            self._pending_permissions[request.transaction_id] = expected_permissions
            return False
        self._project_registry_trust(grant.caller_id)
        self._refresh_live_grants()
        return True

    def _handle_elevation_request(self, request: CapabilityElevationRequest) -> bool:
        callback = self.config.on_elevation_request
        pairing = self._require_pairing()
        peer_id = request.caller_node_id
        with self._trust_transitions.operation(peer_id) as revision:
            with self._trust_transitions.local():
                grant = pairing.get_grant(peer_id)
                if (
                    callback is None
                    or grant is None
                    or not hmac.compare_digest(grant.secret, request.current_secret)
                    or grant.identity_fingerprint != request.identity_fingerprint
                    or grant.transport_fingerprint != request.transport_fingerprint
                ):
                    return False
            if not callback(request):
                return False
            with self._trust_transitions.local():
                if (
                    not self._trust_transitions.is_current(peer_id, revision)
                    or pairing.get_grant(peer_id) != grant
                ):
                    return False
                updated = PeerGrant(
                    caller_id=grant.caller_id,
                    secret=grant.secret,
                    permissions=frozenset(
                        permission.value for permission in request.permissions
                    ),
                    identity_fingerprint=grant.identity_fingerprint,
                    transport_fingerprint=grant.transport_fingerprint,
                    root_public_key=grant.root_public_key,
                    transport_generation=grant.transport_generation,
                    transport_proof=grant.transport_proof,
                )
                pairing.grants[peer_id] = updated
                if not self._save_trust_state():
                    pairing.grants[peer_id] = grant
                    return False
                if self._service is not None:
                    self._service.update_grants(self._wire_grants())
                return True

    def _handle_role_request(self, request: RemoteRequest) -> dict[str, Any]:
        from ..remote.role_operations import dispatch_role_request

        return dispatch_role_request(self, request)

    def _start_expiry_worker(
        self, generation: int, discovery: NetworkDiscovery
    ) -> None:
        stop = threading.Event()
        self._expiry_stop = stop
        self._expiry_thread = threading.Thread(
            target=self._expiry_loop,
            args=(generation, discovery, stop),
            name="expra-connect-discovery-reaper",
            daemon=True,
        )
        self._expiry_thread.start()

    def _expiry_loop(
        self,
        generation: int,
        discovery: NetworkDiscovery,
        stop: threading.Event,
    ) -> None:
        while not stop.wait(REAP_TICK_SECONDS):
            if generation != self._generation or not self.started:
                return
            discovery.expire_stale()
            with self._trust_transitions.local():
                pairing = self._pairing
                if pairing is not None and pairing.prune_expired():
                    expired = set(self._pending_permissions) - set(pairing.pending)
                    for transaction_id in expired:
                        self._pending_permissions.pop(transaction_id, None)
                    self._save_trust_state()

    def _stop_expiry_worker(self) -> None:
        stop, thread = self._expiry_stop, self._expiry_thread
        self._expiry_stop = None
        self._expiry_thread = None
        if stop is not None:
            stop.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)

    def _clear_components(self) -> None:
        self._stop_expiry_worker()
        self._sharing.clear_grants()
        if self._connection_manager is not None:
            self._connection_manager.disconnect_all()
        discovery, pairing_server, server = (
            self._discovery,
            self._pairing_server,
            self._server,
        )
        self._discovery = None
        self._server = None
        self._pairing_server = None
        self._service = None
        self._connection_manager = None
        self._network_pairing = None
        for component, name in (
            (discovery, "discovery"),
            (pairing_server, "pairing listener"),
            (server, "service listener"),
        ):
            _stop_component(component, name)

    def _save_trust_state(self) -> bool:
        if self._pairing is None or not self._persistence_ready:
            return False
        try:
            YamlStateStore(self.config.profile_dir / "trust.yaml").save(
                trust_state_document(self._pairing, self._pending_permissions)
            )
        except (OSError, TypeError, ValueError) as error:
            LOGGER.warning("Could not persist connection trust state: %s", error)
            return False
        return True

    def _save_cluster_state(self) -> bool:
        if self._cluster is None:
            return True
        try:
            store = self._cluster_store or ClusterStore(
                self.config.profile_dir / "cluster.yaml"
            )
            store.save(
                cluster_state_from_runtime(
                    self._cluster, self._cluster_capability_grants
                )
            )
        except (OSError, TypeError, ValueError) as error:
            LOGGER.warning("Could not persist cluster state: %s", error)
            return False
        return True

    def _save_persisted_state(self) -> bool:
        """Persist aggregate state for callers that own cluster mutations."""
        if self._pairing is None or not self._persistence_ready:
            return False
        with self._trust_transitions.local():
            trust_saved = self._save_trust_state()
            cluster_saved = self._save_cluster_state()
            return trust_saved and cluster_saved

    def _hydrate_registry_membership(self) -> None:
        if self._registry is None or self._cluster is None:
            return
        for node_id, assignment in self._cluster.assignments.items():
            if self._registry.record(node_id) is None:
                self._registry.observe(node_id, frozenset())
            if self._pairing is not None and self._pairing.can_join_cluster(node_id):
                record = self._registry.record(node_id)
                if record is not None and record.trust is not TrustState.AUTHORIZED:
                    self._registry.promote(node_id, permissions=frozenset())
            self._registry.hydrate_membership(
                node_id,
                role=RegistryClusterRole(
                    "coordinator"
                    if any(role.value == "coordinator" for role in assignment.roles)
                    else "subcoordinator"
                    if any(role.value == "subcoordinator" for role in assignment.roles)
                    else "worker"
                ),
                coordinator_id=self._cluster.coordinator_id,
            )

    def _wire_grants(self) -> dict[NodeId, WirePeerGrant]:
        if self._pairing is None:
            return {}
        return {
            peer_id: WirePeerGrant(
                caller_node_id=grant.caller_id,
                secret=grant.secret,
                permissions=frozenset(
                    NodePermission(item) for item in grant.permissions
                ),
            )
            for peer_id, grant in self._pairing.grants.items()
        }

    def _refresh_live_grants(self) -> None:
        if self._service is not None:
            self._service.update_grants(self._wire_grants())
            self._service.update_cluster_capability_grants(
                self._cluster_capability_grants
            )
