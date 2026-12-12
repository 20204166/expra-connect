import hashlib
import inspect
import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from expra_connect import __version__
from expra_connect.cluster import Cluster, ClusterRole
from expra_connect.cluster import ClusterRole as RegistryClusterRole
from expra_connect.data.permissions import NodeCapability, NodePermission
from expra_connect.discovery.models import DiscoveredNodeCandidate
from expra_connect.discovery.network import DiscoveryAdvertisement
from expra_connect.identity import NodeId, NodeIdentity, node_identity_fingerprint
from expra_connect.nodes.registry import TrustState
from expra_connect.observability import ObservabilityWatcher
from expra_connect.pairing.manager import PeerGrant, TrustedPeer
from expra_connect.pairing.models import PairingTransaction
from expra_connect.persistence import YamlStateStore
from expra_connect.remote.provider import AuthenticatedNodeProvider
from expra_connect.remote.wire_protocol import (
    CapabilityElevationRequest,
    PairingControlRequest,
    PairingRequest,
    RemoteRequest,
)
from expra_connect.runtime import (
    ConnectConfig,
    ConnectRuntime,
    RuntimeState,
    RuntimeStatus,
)
from expra_connect.surfaces.registry import SurfaceAccess
from expra_connect.transport.socket_transport import TLSRemoteTransport


class _UnavailableDiscoveryBackend:
    available = False

    def __init__(self, _listener: object) -> None:
        pass

    def start(self, _advertisement: DiscoveryAdvertisement) -> None:
        raise AssertionError("unavailable backend must not start")

    def stop(self) -> None:
        pass


class _RecordingDiscoveryBackend:
    available = True

    def __init__(self, _listener: object) -> None:
        self.advertisement: object | None = None

    def start(self, advertisement: DiscoveryAdvertisement) -> None:
        self.advertisement = advertisement

    def stop(self) -> None:
        pass


def _peer_candidate(second: ConnectRuntime) -> DiscoveredNodeCandidate:
    assert second.identity is not None
    assert second.status.bound_port is not None
    assert second.status.pairing_bound_port is not None
    assert second.status.tls_fingerprint is not None
    return DiscoveredNodeCandidate(
        stable_id=second.identity.node_id.value,
        hostname="127.0.0.1",
        addresses=("127.0.0.1",),
        port=second.status.bound_port,
        service_name="_expra-peer._tcp.local.",
        app_version=__version__,
        protocol_version="1",
        platform="linux",
        connectable=True,
        compatible=True,
        last_seen=time.time(),
        identity_fingerprint=node_identity_fingerprint(second.identity.node_id),
        transport_fingerprint=second.status.tls_fingerprint,
        pairing_port=second.status.pairing_bound_port,
    )


class RuntimeConfigurationTests(unittest.TestCase):
    def test_runtime_owns_and_advertises_a_distinct_pairing_listener(self) -> None:
        self.assertIn("pairing_port", inspect.signature(ConnectConfig).parameters)
        with tempfile.TemporaryDirectory() as directory:
            backend: _RecordingDiscoveryBackend | None = None

            def make_backend(listener: object) -> _RecordingDiscoveryBackend:
                nonlocal backend
                backend = _RecordingDiscoveryBackend(listener)
                return backend

            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_backend_factory=make_backend,
                    preferred_port=0,
                    pairing_port=0,
                )
            )
            try:
                status = runtime.start()
                self.assertEqual(status.state, RuntimeState.STARTED)
                pairing_port = getattr(status, "pairing_bound_port", None)
                self.assertIsNotNone(pairing_port)
                self.assertNotEqual(status.bound_port, pairing_port)
                assert backend is not None
                advertisement = backend.advertisement
                self.assertIsNotNone(advertisement)
                self.assertEqual(
                    getattr(advertisement, "pairing_port", None), pairing_port
                )
                assert status.bound_port is not None
                assert pairing_port is not None
                with socket.create_connection(("127.0.0.1", status.bound_port)) as peer:
                    peer.settimeout(1.0)
                    payload = b'{"op":"pair_request"}'
                    peer.sendall(len(payload).to_bytes(4, "big") + payload)
                    with self.assertRaises(
                        (ConnectionResetError, TimeoutError, OSError)
                    ):
                        peer.recv(1)
                with socket.create_connection(("127.0.0.1", pairing_port)) as peer:
                    peer.settimeout(1.0)
                    payload = b'{"op":"hello"}'
                    peer.sendall(len(payload).to_bytes(4, "big") + payload)
                    with self.assertRaises(
                        (ConnectionResetError, TimeoutError, OSError)
                    ):
                        peer.recv(1)
            finally:
                runtime.shutdown()

    def test_pairing_listener_bind_failure_rolls_back_service_listener(self) -> None:
        self.assertIn("pairing_port", inspect.signature(ConnectConfig).parameters)
        with tempfile.TemporaryDirectory() as directory, socket.socket() as blocker:
            blocker.bind(("127.0.0.1", 0))
            pairing_port = blocker.getsockname()[1]
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                service_port = probe.getsockname()[1]
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    bind_host="127.0.0.1",
                    preferred_port=service_port,
                    pairing_port=pairing_port,
                    discovery_enabled=False,
                )
            )
            try:
                status = runtime.start()
                self.assertEqual(status.state, RuntimeState.LISTENER_UNAVAILABLE)
                self.assertIsNone(runtime._server)
                self.assertIsNone(getattr(runtime, "_pairing_server", None))
                with socket.socket() as probe:
                    probe.bind(("127.0.0.1", service_port))
            finally:
                runtime.shutdown()

    def test_pairing_stop_failure_does_not_strand_service_listener(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    bind_host="127.0.0.1",
                    preferred_port=0,
                    pairing_port=0,
                    discovery_enabled=False,
                )
            )
            status = runtime.start()
            service_port = status.bound_port
            pairing_server = runtime._pairing_server
            assert service_port is not None
            assert pairing_server is not None
            try:
                with patch.object(
                    pairing_server, "stop", side_effect=RuntimeError("stop failed")
                ):
                    runtime._clear_components()
                self.assertIsNone(runtime._server)
                self.assertIsNone(runtime._pairing_server)
                with socket.socket() as probe:
                    probe.bind(("127.0.0.1", service_port))
            finally:
                pairing_server.stop()
                runtime.shutdown()

    def test_profile_rejects_second_runtime_until_first_releases_ownership(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory)
            first = ConnectRuntime(
                ConnectConfig(
                    profile_dir=profile,
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )
            second = ConnectRuntime(
                ConnectConfig(
                    profile_dir=profile,
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )
            first_status = first.start()
            self.assertEqual(first_status.state, RuntimeState.STARTED)
            assert first.identity is not None
            persisted_before = (profile / "identity.yaml").read_bytes()
            self.assertEqual(
                (profile / ".expra-connect.lock").stat().st_mode & 0o777, 0o600
            )

            second_status = second.start()

            self.assertEqual(second_status.state, RuntimeState.PERSISTENCE_FAILED)
            self.assertIsNone(second.identity)
            self.assertEqual((profile / "identity.yaml").read_bytes(), persisted_before)
            first.shutdown()

            restarted_status = second.start()

            self.assertEqual(restarted_status.state, RuntimeState.STARTED)
            assert second.identity is not None
            self.assertEqual(second.identity.node_id, first.identity.node_id)
            second.shutdown()

    def test_failed_start_releases_profile_ownership(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory)
            (profile / "identity.yaml").write_text("not yaml", encoding="utf-8")
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=profile,
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )

            self.assertEqual(runtime.start().state, RuntimeState.PERSISTENCE_FAILED)
            NodeIdentity.create(NodeId("repaired-profile")).save(
                profile / "identity.yaml"
            )

            self.assertEqual(runtime.start().state, RuntimeState.STARTED)
            runtime.shutdown()

    def test_unexpected_start_exception_releases_profile_ownership(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory)
            first = ConnectRuntime(
                ConnectConfig(
                    profile_dir=profile,
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )
            second = ConnectRuntime(
                ConnectConfig(
                    profile_dir=profile,
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )
            try:
                with (
                    patch.object(
                        first, "_start_components", side_effect=RuntimeError("boom")
                    ),
                    self.assertRaisesRegex(RuntimeError, "boom"),
                ):
                    first.start()

                self.assertEqual(second.start().state, RuntimeState.STARTED)
            finally:
                first.shutdown()
                second.shutdown()

    def test_construction_has_no_network_effects_and_uses_mature_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = ConnectConfig(profile_dir=Path(directory))
            runtime = ConnectRuntime(config)

            self.assertTrue(config.discovery_enabled)
            self.assertEqual(config.bind_host, "0.0.0.0")
            self.assertEqual(config.preferred_port, 27321)
            self.assertFalse(runtime.started)
            self.assertFalse((Path(directory) / "identity.yaml").exists())
            self.assertEqual(config.app_version, __version__)

    def test_config_port_ranges_are_validated(self) -> None:
        invalid_ports = (
            ("preferred_port", -1),
            ("preferred_port", 65536),
            ("pairing_port", -1),
            ("pairing_port", 65536),
            ("pairing_port", True),
            ("pairing_port", 1.5),
        )
        with tempfile.TemporaryDirectory() as directory:
            for field, value in invalid_ports:
                with (
                    self.subTest(field=field, value=value),
                    self.assertRaisesRegex(
                        ValueError, f"{field} must be between 0 and 65535"
                    ),
                ):
                    if field == "preferred_port":
                        ConnectConfig(
                            profile_dir=Path(directory),
                            preferred_port=cast(Any, value),
                        )
                    else:
                        ConnectConfig(
                            profile_dir=Path(directory),
                            pairing_port=cast(Any, value),
                        )

    def test_explicit_advertised_addresses_are_normalized(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = ConnectConfig(
                profile_dir=Path(directory),
                advertised_addresses=("192.168.1.20", "10.0.0.20"),
            )
            self.assertEqual(config.advertised_addresses, ("192.168.1.20", "10.0.0.20"))

    def test_empty_advertised_address_policy_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(ValueError):
            ConnectConfig(
                profile_dir=Path(directory),
                advertised_addresses=(),
            )

    def test_runtime_shares_observer_with_connection_manager_and_diagnostics(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            observer = ObservabilityWatcher()
            runtime = ConnectRuntime(
                ConnectConfig(profile_dir=Path(directory)), observer=observer
            )

            runtime._load_identity()
            runtime._load_persisted_state()

            self.assertIs(runtime._observer, observer)
            assert runtime._connection_manager is not None
            self.assertIs(runtime._connection_manager._observer, observer)
            observer.record("test:operation", 0.1)
            self.assertIn("observability", runtime.diagnostics())

    def test_runtime_surface_registration_grant_revoke_and_stop(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(ConnectConfig(profile_dir=Path(directory)))
            peer_id = NodeId("surface-peer")
            runtime.register_surface("dashboard/main", read=lambda _peer, _params: "ok")
            runtime.grant_surface_access(
                peer_id, "dashboard/main", access=SurfaceAccess.READ
            )

            self.assertEqual(
                runtime._surface_registry.dispatch(
                    peer_id, "dashboard/main", access=SurfaceAccess.READ
                ),
                "ok",
            )
            runtime.revoke_surface_access(peer_id, "dashboard/main")
            with self.assertRaises(PermissionError):
                runtime._surface_registry.dispatch(
                    peer_id, "dashboard/main", access=SurfaceAccess.READ
                )
            runtime.grant_surface_access(peer_id, "dashboard/main", access="read")
            runtime.stop_surface_share(peer_id, "dashboard/main")
            with self.assertRaises(PermissionError):
                runtime._surface_registry.dispatch(
                    peer_id, "dashboard/main", access=SurfaceAccess.READ
                )

    def test_shutdown_clears_surface_grants_but_keeps_definitions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(ConnectConfig(profile_dir=Path(directory)))
            peer_id = NodeId("surface-peer")
            runtime.register_surface("dashboard/main", read=lambda _peer, _params: "ok")
            runtime.grant_surface_access(peer_id, "dashboard/main", access="read")

            runtime.shutdown()

            with self.assertRaises(PermissionError):
                runtime._surface_registry.dispatch(
                    peer_id, "dashboard/main", access=SurfaceAccess.READ
                )
            runtime.grant_surface_access(peer_id, "dashboard/main", access="read")

    def test_self_revocation_invalidates_direct_and_cluster_surface_access(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(ConnectConfig(profile_dir=Path(directory)))
            runtime._load_identity()
            runtime._load_persisted_state()
            peer_id = NodeId("surface-peer")
            runtime.register_surface("dashboard/main", read=lambda _peer, _params: "ok")
            runtime.grant_surface_access(peer_id, "dashboard/main", access="read")
            runtime._surface_registry.grant_cluster(
                peer_id, "dashboard/main", access="read"
            )

            runtime._revoke_self(peer_id)

            with self.assertRaises(PermissionError):
                runtime._surface_registry.dispatch(
                    peer_id,
                    "dashboard/main",
                    access=SurfaceAccess.READ,
                    cluster_sources=(peer_id,),
                )


class RuntimeClusterOperationTests(unittest.TestCase):
    def _runtime_with_cluster(self) -> ConnectRuntime:
        runtime = ConnectRuntime(
            ConnectConfig(profile_dir=Path(tempfile.mkdtemp()), cluster_enabled=True)
        )
        runtime._cluster = Cluster(NodeId("coord"), clock=lambda: 100.0)
        runtime._persistence_ready = True
        return runtime

    def _request(
        self, operation: str, caller: str, params: dict[str, Any]
    ) -> RemoteRequest:
        return RemoteRequest(
            node_id=NodeId("coord"),
            caller_node_id=NodeId(caller),
            op=operation,
            params=params,
            request_id="request",
            nonce="nonce",
            timestamp=0.0,
        )

    def test_public_role_operations_persist_cluster_membership(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = ConnectConfig(
                profile_dir=Path(directory),
                bind_host="127.0.0.1",
                preferred_port=0,
                pairing_port=0,
                discovery_enabled=False,
                cluster_enabled=True,
            )
            runtime = ConnectRuntime(config)
            self.assertEqual(runtime.start().state, RuntimeState.STARTED)
            try:
                assignment = runtime.assign_role(NodeId("worker"), ClusterRole.WORKER)
                self.assertEqual(assignment.node_id, NodeId("worker"))
                runtime.revoke_member(NodeId("worker"))
            finally:
                runtime.shutdown()

            restarted = ConnectRuntime(config)
            self.assertEqual(restarted.start().state, RuntimeState.STARTED)
            try:
                cluster = restarted.cluster
                self.assertIsNotNone(cluster)
                assert cluster is not None
                revoked_assignment = cluster.assignments.get(NodeId("worker"))
                self.assertIsNotNone(revoked_assignment)
                assert revoked_assignment is not None
                self.assertTrue(revoked_assignment.revoked)
            finally:
                restarted.shutdown()

    def test_role_handler_consumes_invite_and_returns_current_fence(self) -> None:
        runtime = self._runtime_with_cluster()
        cluster = runtime.cluster
        assert cluster is not None
        invite = cluster.create_invite(NodeId("worker"), now=100.0)

        with patch.object(runtime, "_save_persisted_state", return_value=True):
            result = runtime._handle_role_request(
                self._request(
                    "consume_invite",
                    "worker",
                    {
                        "token": invite.token,
                        "cluster_id": cluster.cluster_id,
                        "epoch": cluster.epoch.epoch,
                        "fencing_token": cluster.epoch.fencing_token,
                    },
                )
            )

        self.assertEqual(result["target_node_id"], "worker")
        self.assertTrue(cluster.is_member(NodeId("worker")))

    def test_role_handler_rejects_non_coordinator_membership_mutation(self) -> None:
        runtime = self._runtime_with_cluster()
        cluster = runtime.cluster
        assert cluster is not None
        cluster.assign(NodeId("worker"), ClusterRole.WORKER)
        params = {
            "target_node_id": "worker",
            "roles": [ClusterRole.WORKER.value],
            "cluster_id": cluster.cluster_id,
            "epoch": cluster.epoch.epoch,
            "fencing_token": cluster.epoch.fencing_token,
        }

        with self.assertRaises(PermissionError):
            runtime._handle_role_request(self._request("assign_role", "worker", params))

    def test_role_handler_renews_only_for_current_coordinator(self) -> None:
        runtime = self._runtime_with_cluster()
        cluster = runtime.cluster
        assert cluster is not None
        params = {
            "cluster_id": cluster.cluster_id,
            "epoch": cluster.epoch.epoch,
            "fencing_token": cluster.epoch.fencing_token,
        }

        result = runtime._handle_role_request(
            self._request("renew_coordinator_lease", "coord", params)
        )
        self.assertTrue(result["ok"])
        with self.assertRaises(PermissionError):
            runtime._handle_role_request(
                self._request("renew_coordinator_lease", "worker", params)
            )

    def test_capability_grant_uses_cluster_clock(self) -> None:
        runtime = self._runtime_with_cluster()
        cluster = runtime.cluster
        assert cluster is not None
        cluster.assign(NodeId("sub"), ClusterRole.SUBCOORDINATOR)
        cluster.assign(NodeId("worker"), ClusterRole.WORKER)
        params = {
            "subject_node_id": "sub",
            "target_node_id": "worker",
            "permissions": [NodePermission.READ_STATE.value],
            "expires_at": 150.0,
            "cluster_id": cluster.cluster_id,
            "epoch": cluster.epoch.epoch,
            "fencing_token": cluster.epoch.fencing_token,
        }

        with (
            patch.object(runtime, "_save_persisted_state", return_value=True),
            patch.object(cluster, "_clock", wraps=cluster._clock) as clock,
        ):
            runtime._handle_role_request(
                self._request("grant_capabilities", "coord", params)
            )

        self.assertEqual(len(runtime._cluster_capability_grants), 1)
        self.assertEqual(runtime._cluster_capability_grants[0].issued_at, 100.0)
        clock.assert_called_once_with()

    def test_role_handler_rolls_back_membership_when_cluster_save_fails(self) -> None:
        runtime = self._runtime_with_cluster()
        cluster = runtime.cluster
        assert cluster is not None
        params = {
            "target_node_id": "worker",
            "roles": [ClusterRole.WORKER.value],
            "cluster_id": cluster.cluster_id,
            "epoch": cluster.epoch.epoch,
            "fencing_token": cluster.epoch.fencing_token,
        }

        with (
            patch.object(runtime, "_save_persisted_state", return_value=False),
            self.assertRaises(RuntimeError),
        ):
            runtime._handle_role_request(self._request("assign_role", "coord", params))

        self.assertFalse(cluster.is_member(NodeId("worker")))

    def _role_request_params(
        self, cluster: Any, target: str, role: str
    ) -> dict[str, Any]:
        return {
            "target_node_id": target,
            "roles": [role],
            "cluster_id": cluster.cluster_id,
            "epoch": cluster.epoch.epoch,
            "fencing_token": cluster.epoch.fencing_token,
        }

    def test_role_handler_prunes_grants_when_subcoordinator_is_demoted(self) -> None:
        from expra_connect.cluster import CapabilityGrant

        runtime = self._runtime_with_cluster()
        cluster = runtime.cluster
        assert cluster is not None
        cluster.assign(NodeId("sub"), ClusterRole.SUBCOORDINATOR)
        cluster.assign(NodeId("worker"), ClusterRole.WORKER)
        grant = CapabilityGrant(
            NodeId("sub"),
            NodeId("worker"),
            frozenset({NodePermission.READ_STATE}),
            1.0,
            100.0,
        )
        runtime._cluster_capability_grants = (grant,)
        cluster.capability_grants = (grant,)

        with patch.object(runtime, "_save_persisted_state", return_value=True):
            runtime._handle_role_request(
                self._request(
                    "assign_role",
                    "coord",
                    self._role_request_params(cluster, "sub", ClusterRole.WORKER.value),
                )
            )

        self.assertEqual(runtime._cluster_capability_grants, ())
        self.assertEqual(cluster.capability_grants, ())

    def test_role_handler_rolls_back_grants_when_cluster_save_fails(self) -> None:
        from expra_connect.cluster import CapabilityGrant

        runtime = self._runtime_with_cluster()
        cluster = runtime.cluster
        assert cluster is not None
        cluster.assign(NodeId("sub"), ClusterRole.SUBCOORDINATOR)
        cluster.assign(NodeId("worker"), ClusterRole.WORKER)
        grant = CapabilityGrant(
            NodeId("sub"),
            NodeId("worker"),
            frozenset({NodePermission.READ_STATE}),
            1.0,
            100.0,
        )
        runtime._cluster_capability_grants = (grant,)
        cluster.capability_grants = (grant,)

        with (
            patch.object(runtime, "_save_persisted_state", return_value=False),
            self.assertRaises(RuntimeError),
        ):
            runtime._handle_role_request(
                self._request(
                    "assign_role",
                    "coord",
                    self._role_request_params(cluster, "sub", ClusterRole.WORKER.value),
                )
            )

        self.assertEqual(runtime._cluster_capability_grants, (grant,))
        self.assertEqual(cluster.capability_grants, (grant,))

    def test_join_rejects_malformed_response_without_local_mutation(self) -> None:
        runtime = self._runtime_with_cluster()
        runtime._identity = NodeIdentity.create(NodeId("worker"))

        class Pairing:
            def can_join_cluster(self, peer_id: NodeId) -> bool:
                return peer_id == NodeId("coord")

        class Provider:
            _caller_node_id = NodeId("coord")

            def consume_invite(self, _token: str, **_kwargs: Any) -> dict[str, Any]:
                return {"cluster_id": "attacker"}

        runtime._pairing = Pairing()  # type: ignore[assignment]
        cluster = runtime.cluster
        assert cluster is not None
        before = (cluster.cluster_id, cluster.epoch, dict(cluster.assignments))
        invite = type(
            "Invite",
            (),
            {
                "token": "token",
                "cluster_id": cluster.cluster_id,
                "coordinator_id": cluster.coordinator_id.value,
                "epoch": cluster.epoch.epoch,
                "fencing_token": cluster.epoch.fencing_token,
                "expires_at": 300.0,
            },
        )()
        with self.assertRaises(ValueError):
            runtime.join_cluster(Provider(), cast(Any, invite))
        self.assertEqual(
            (cluster.cluster_id, cluster.epoch, cluster.assignments), before
        )

    def test_join_rolls_back_when_local_persistence_fails(self) -> None:
        runtime = self._runtime_with_cluster()
        runtime._identity = NodeIdentity.create(NodeId("worker"))

        class Pairing:
            def can_join_cluster(self, _peer_id: NodeId) -> bool:
                return True

        class Provider:
            _caller_node_id = NodeId("coord")

            def consume_invite(self, _token: str, **_kwargs: Any) -> dict[str, Any]:
                return {
                    "target_node_id": "worker",
                    "expires_at": 300.0,
                    "cluster_id": "cluster",
                    "coordinator_id": "coord",
                    "epoch": 1,
                    "fencing_token": "fence",
                }

        runtime._pairing = Pairing()  # type: ignore[assignment]
        cluster = runtime.cluster
        assert cluster is not None
        cluster.cluster_id = "cluster"
        cluster.epoch = type(cluster.epoch)(1, NodeId("coord"), "fence", 0.0, 300.0)
        before = (cluster.cluster_id, cluster.epoch, dict(cluster.assignments))
        invite = type(
            "Invite",
            (),
            {
                "token": "token",
                "cluster_id": "cluster",
                "coordinator_id": "coord",
                "epoch": 1,
                "fencing_token": "fence",
                "expires_at": 300.0,
            },
        )()
        with (
            patch.object(runtime, "_save_persisted_state", return_value=False),
            self.assertRaises(RuntimeError),
        ):
            runtime.join_cluster(Provider(), cast(Any, invite))
        self.assertEqual(
            (cluster.cluster_id, cluster.epoch, cluster.assignments), before
        )

    def test_identity_fingerprint_matches_mature_namespaced_format(self) -> None:
        digest = hashlib.sha256(b"system-analyzer-node:peer").hexdigest()
        expected = ":".join(digest[index : index + 4] for index in range(0, 64, 4))

        self.assertEqual(node_identity_fingerprint("peer"), expected)

    def test_start_persists_identity_before_listener_and_can_disable_discovery(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )

            status = runtime.start()

            self.assertTrue(runtime.started)
            self.assertTrue(status.listener_started)
            self.assertFalse(status.discovery_started)
            self.assertTrue(status.discovery_disabled)
            self.assertGreater(status.bound_port or 0, 0)
            self.assertTrue((Path(directory) / "identity.yaml").exists())
            self.assertEqual(status.tls_fingerprint and len(status.tls_fingerprint), 79)
            registry = runtime.registry
            identity = runtime.identity
            assert registry is not None
            assert identity is not None
            record = registry.record(identity.node_id)
            assert record is not None
            self.assertEqual(record.membership.value, "not_joined")
            runtime.shutdown()

    def test_start_and_shutdown_are_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )

            first = runtime.start()
            second = runtime.start()
            runtime.shutdown()
            runtime.shutdown()

            self.assertIs(first, second)
            self.assertFalse(runtime.started)

    def test_restart_reuses_identity_tls_and_persisted_grants(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = ConnectConfig(
                profile_dir=Path(directory),
                discovery_enabled=False,
                preferred_port=0,
            )
            first_runtime = ConnectRuntime(config)
            first_runtime.start()
            assert first_runtime.identity is not None
            assert first_runtime.pairing is not None
            peer_id = NodeId("trusted-peer")
            first_runtime.pairing.grants[peer_id] = PeerGrant(
                caller_id=peer_id,
                secret="a" * 64,
                permissions=frozenset({"read_state"}),
                transport_fingerprint="transport-a",
            )
            first_identity = first_runtime.identity.node_id
            first_tls = first_runtime.status.tls_fingerprint
            first_runtime.shutdown()

            second_runtime = ConnectRuntime(config)
            second_runtime.start()

            assert second_runtime.identity is not None
            assert second_runtime.pairing is not None
            self.assertEqual(second_runtime.identity.node_id, first_identity)
            self.assertEqual(second_runtime.status.tls_fingerprint, first_tls)
            self.assertIn(peer_id, second_runtime.pairing.grants)
            second_runtime.shutdown()

    def test_old_generation_discovery_callback_is_ignored_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            events: list[tuple[str, object]] = []
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                    on_discovery=lambda kind, payload: events.append((kind, payload)),
                )
            )
            runtime.start()
            runtime.shutdown()
            runtime.start()

            runtime._on_discovery(1, "candidate", object())

            self.assertEqual(events, [])
            runtime.shutdown()

    def test_callback_in_progress_cannot_commit_after_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            events: list[tuple[str, object]] = []
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                    on_discovery=lambda kind, payload: events.append((kind, payload)),
                )
            )
            runtime.start()
            candidate = DiscoveredNodeCandidate(
                stable_id="blocked-peer",
                hostname="peer.local",
                addresses=("192.168.1.9",),
                port=27321,
                service_name="blocked-peer._expra-peer._tcp.local.",
                app_version="1.0",
                protocol_version="1",
                platform=None,
                connectable=True,
                compatible=True,
                last_seen=1.0,
            )
            entered = threading.Event()
            release = threading.Event()

            def blocked(_candidate: DiscoveredNodeCandidate) -> bool:
                entered.set()
                release.wait(1.0)
                return True

            with patch.object(runtime, "_trusted_candidate_is_valid", blocked):
                callback_thread = threading.Thread(
                    target=lambda: runtime._on_discovery(1, "candidate", candidate)
                )
                callback_thread.start()
                self.assertTrue(entered.wait(1.0))
                shutdown_thread = threading.Thread(target=runtime.shutdown)
                shutdown_thread.start()
                time.sleep(0.05)
                release.set()
                callback_thread.join(2.0)
                shutdown_thread.join(2.0)

            self.assertEqual(runtime.peers, ())
            self.assertEqual(runtime.status.state.value, "stopped")

    def test_identity_persistence_failure_prevents_listener_start(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(profile_dir=Path(directory), preferred_port=0)
            )
            with patch(
                "expra_connect.runtime.core.NodeIdentity.save",
                side_effect=OSError("profile is read-only"),
            ):
                status = runtime.start()

            self.assertEqual(status.state.value, "persistence_failed")
            self.assertFalse(status.listener_started)
            self.assertFalse(runtime.started)

    def test_failed_start_clears_generic_sharing_grants(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )
            peer_id = NodeId("failed-start-peer")
            runtime.sharing.register("test.read_state", lambda _peer, _params: "ok")
            runtime.sharing.allow(peer_id, "test.read_state")

            with patch(
                "expra_connect.runtime.core.RemoteSocketServer.start",
                side_effect=OSError("listener unavailable"),
            ):
                status = runtime.start()

            self.assertEqual(status.state, RuntimeState.LISTENER_UNAVAILABLE)
            with self.assertRaises(PermissionError):
                runtime.sharing.request(peer_id, "test.read_state")
            runtime.sharing.allow(peer_id, "test.read_state")
            self.assertEqual(runtime.sharing.request(peer_id, "test.read_state"), "ok")

    def test_trusted_rediscovery_rejects_a_wrong_transport_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            events: list[tuple[str, object]] = []
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                    on_discovery=lambda kind, payload: events.append((kind, payload)),
                )
            )
            runtime.start()
            assert runtime.pairing is not None
            peer_id = NodeId("trusted-peer")
            runtime.pairing.trusted[peer_id] = TrustedPeer(
                peer_id=peer_id,
                secret="a" * 64,
                permissions=frozenset({"read_state"}),
                transport_fingerprint="expected-fingerprint",
            )
            candidate = DiscoveredNodeCandidate(
                stable_id=peer_id.value,
                hostname="peer.local",
                addresses=("192.168.1.8",),
                port=27321,
                service_name="trusted-peer._expra-peer._tcp.local.",
                app_version="1.0",
                protocol_version="1",
                platform=None,
                connectable=True,
                compatible=True,
                last_seen=1.0,
                transport_fingerprint="wrong-fingerprint",
            )

            runtime._on_discovery(1, "candidate", candidate)

            self.assertEqual(events, [])
            self.assertEqual(runtime.peers, ())
            runtime.shutdown()

    def test_discovery_keeps_same_pinned_route_with_conflicting_root_non_authoritative(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            events: list[tuple[str, object]] = []
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                    on_discovery=lambda kind, payload: events.append((kind, payload)),
                )
            )
            runtime.start()
            assert runtime.pairing is not None
            peer_id = NodeId("trusted-peer")
            peer_identity = NodeIdentity.create(peer_id)
            trusted = TrustedPeer(
                peer_id=peer_id,
                secret="a" * 64,
                permissions=frozenset({"read_state"}),
                identity_fingerprint=node_identity_fingerprint(peer_id),
                transport_fingerprint="expected-fingerprint",
                root_public_key=peer_identity.root_public_key,
                transport_generation=1,
            )
            runtime.pairing.trusted[peer_id] = trusted
            before = runtime.pairing.snapshot()
            conflicting_identity = NodeIdentity.create(peer_id)
            candidate = DiscoveredNodeCandidate(
                stable_id=peer_id.value,
                hostname="peer.local",
                addresses=("192.168.1.8",),
                port=27321,
                service_name="trusted-peer._expra-peer._tcp.local.",
                app_version="1.0",
                protocol_version="1",
                platform=None,
                connectable=True,
                compatible=True,
                last_seen=1.0,
                identity_fingerprint=node_identity_fingerprint(peer_id),
                transport_fingerprint="expected-fingerprint",
                root_public_key=conflicting_identity.root_public_key,
            )

            runtime._on_discovery(1, "candidate", candidate)

            self.assertEqual(events, [("candidate", candidate)])
            self.assertEqual(runtime.peers, (candidate,))
            self.assertEqual(runtime.pairing.snapshot(), before)
            self.assertIs(runtime.pairing.trusted[peer_id], trusted)
            runtime.shutdown()

    def test_trusted_rediscovery_accepts_a_signed_new_transport_generation(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )
            runtime.start()
            assert runtime.pairing is not None
            peer_id = NodeId("rotating-peer")
            peer_identity = NodeIdentity.create(peer_id)
            runtime.pairing.trusted[peer_id] = TrustedPeer(
                peer_id=peer_id,
                secret="a" * 64,
                permissions=frozenset({"read_state"}),
                transport_fingerprint="transport-one",
                root_public_key=peer_identity.root_public_key,
                transport_generation=1,
            )
            before = runtime.pairing.snapshot()
            fingerprint = "transport-two"
            candidate = DiscoveredNodeCandidate(
                stable_id=peer_id.value,
                hostname="peer.local",
                addresses=("192.168.1.8",),
                port=27321,
                service_name="rotating-peer._expra-peer._tcp.local.",
                app_version="1.0",
                protocol_version="1",
                platform=None,
                connectable=True,
                compatible=True,
                last_seen=1.0,
                transport_fingerprint=fingerprint,
                root_public_key=peer_identity.root_public_key,
                transport_generation=2,
                transport_proof=peer_identity.sign_transport_proof(2, fingerprint),
            )

            runtime._on_discovery(1, "candidate", candidate)

            self.assertEqual(runtime.peers, (candidate,))
            self.assertEqual(runtime.pairing.snapshot(), before)
            self.assertEqual(runtime.pairing.trusted[peer_id].transport_generation, 1)
            runtime.shutdown()

    def test_discovery_loss_does_not_erase_trust_or_membership(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )
            runtime.start()
            assert runtime.pairing is not None
            assert runtime.registry is not None
            assert runtime.identity is not None
            peer_id = NodeId("trusted-peer")
            runtime.pairing.trusted[peer_id] = TrustedPeer(
                peer_id=peer_id,
                secret="a" * 64,
                permissions=frozenset({"read_state"}),
            )
            runtime.registry.observe(peer_id, frozenset())
            runtime.registry.promote(peer_id, permissions=frozenset())
            runtime.registry.join(
                peer_id,
                role=RegistryClusterRole.WORKER,
                coordinator_id=runtime.identity.node_id,
            )
            runtime._peers[peer_id.value] = DiscoveredNodeCandidate(
                stable_id=peer_id.value,
                hostname="peer.local",
                addresses=("192.168.1.8",),
                port=27321,
                service_name="trusted-peer._expra-peer._tcp.local.",
                app_version="1.0",
                protocol_version="1",
                platform=None,
                connectable=True,
                compatible=True,
                last_seen=1.0,
            )

            runtime._on_discovery(1, "lost", peer_id.value)

            self.assertIn(peer_id, runtime.pairing.trusted)
            record = runtime.registry.record(peer_id)
            assert record is not None
            self.assertEqual(record.membership.value, "worker")
            runtime.shutdown()

    def test_discovery_backend_failure_keeps_listener_and_reports_reason(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    preferred_port=0,
                    discovery_backend_factory=cast(
                        Any,
                        lambda listener: _UnavailableDiscoveryBackend(listener),
                    ),
                )
            )

            status = runtime.start()

            self.assertTrue(status.listener_started)
            self.assertFalse(status.discovery_started)
            self.assertFalse(status.discovery_disabled)
            self.assertEqual(
                status.discovery_reason, "python-zeroconf is not installed"
            )
            runtime.shutdown()

    def test_discovery_backend_constructor_failure_is_terminal_and_clean(self) -> None:
        with tempfile.TemporaryDirectory() as directory:

            def factory(_listener: object) -> object:
                raise RuntimeError("backend constructor failed")

            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    preferred_port=0,
                    discovery_backend_factory=cast(Any, factory),
                )
            )

            status = runtime.start()

            self.assertEqual(status.state.value, "started")
            self.assertTrue(status.listener_started)
            self.assertFalse(status.discovery_started)
            self.assertIn("backend constructor failed", status.discovery_reason or "")
            runtime.shutdown()

    def test_pairing_and_revocation_delegate_to_pairing_owner(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )
            runtime.start()
            peer_id = NodeId("pairing-peer")
            transaction = runtime.begin_pairing(peer_id)
            grant = runtime.approve_pairing(
                transaction.transaction_id, frozenset({"read_state"})
            )

            self.assertEqual(grant.caller_id, peer_id)
            assert runtime.pairing is not None
            self.assertIn(peer_id, runtime.pairing.grants)
            runtime.revoke_peer(peer_id)
            self.assertNotIn(peer_id, runtime.pairing.grants)
            runtime.shutdown()

    def test_trust_commit_is_independent_of_later_cluster_save_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                    cluster_enabled=True,
                )
            )
            self.addCleanup(runtime.shutdown)
            runtime.start()
            peer_id = NodeId("trust-cluster-peer")
            transaction = runtime.begin_pairing(peer_id)
            cluster_store = runtime._cluster_store
            assert cluster_store is not None

            with patch.object(
                cluster_store,
                "save",
                side_effect=OSError("cluster store unavailable"),
            ) as save_cluster:
                grant = runtime.approve_pairing(
                    transaction.transaction_id, frozenset({"read_state"})
                )
                save_cluster.assert_not_called()

            self.assertEqual(grant.caller_id, peer_id)
            assert runtime.pairing is not None
            self.assertEqual(runtime.pairing.get_grant(peer_id), grant)

            with (
                patch.object(
                    cluster_store,
                    "save",
                    side_effect=OSError("cluster store unavailable"),
                ),
                self.assertRaises(RuntimeError),
            ):
                runtime.assign_role(NodeId("worker"), ClusterRole.WORKER)

            self.assertEqual(runtime.pairing.get_grant(peer_id), grant)
            persisted = YamlStateStore(
                Path(directory) / "trust.yaml", kind="trust"
            ).load()
            self.assertIn(
                peer_id.value, {item["caller_id"] for item in persisted["grants"]}
            )

    def test_inbound_pairing_approval_clears_a_revoked_registry_tombstone(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )
            runtime.start()
            peer_id = NodeId("repair-peer")
            registry = runtime.registry
            assert registry is not None
            registry.observe(peer_id, frozenset())
            registry.revoke(peer_id)
            revoked = registry.record(peer_id)
            assert revoked is not None
            self.assertEqual(revoked.trust, TrustState.REVOKED)

            transaction = runtime.begin_pairing(peer_id)
            runtime.approve_pairing(
                transaction.transaction_id, frozenset({"read_state"})
            )

            restored = registry.record(peer_id)
            assert restored is not None
            self.assertEqual(restored.trust, TrustState.AUTHORIZED)
            runtime.shutdown()

    def test_pairing_changes_update_live_listener_grants(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )
            runtime.start()
            peer_id = NodeId("live-peer")
            transaction = runtime.begin_pairing(peer_id)
            runtime.approve_pairing(
                transaction.transaction_id, frozenset({"read_state"})
            )
            assert runtime._server is not None
            service = runtime._server._service

            self.assertIn(peer_id, service._grants)
            runtime.revoke_peer(peer_id)
            self.assertNotIn(peer_id, service._grants)
            runtime.shutdown()

    def test_network_pairing_composes_handlers_and_default_read_capability(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                    on_pairing_request=lambda _request: True,
                )
            )
            runtime.start()
            assert runtime.identity is not None
            assert runtime._service is not None
            self.assertIn(NodeCapability.READ_STATE, runtime._service._capabilities)
            peer_id = NodeId("network-peer")
            request = PairingRequest(
                caller_node_id=peer_id,
                identity_fingerprint="peer-identity",
                transport_fingerprint="peer-transport",
                proposed_secret="b" * 64,
                permissions=frozenset({NodePermission.READ_STATE}),
            )

            response = runtime._handle_pairing_request(request)
            control = PairingControlRequest(
                operation="pair_confirm",
                transaction_id=response["transaction_id"],
                caller_node_id=peer_id,
                identity_fingerprint="peer-identity",
                transport_fingerprint="peer-transport",
                secret="b" * 64,
                permissions=frozenset({NodePermission.READ_STATE}),
                expires_at=response["expires_at"],
            )

            self.assertTrue(runtime._handle_pairing_control(control))
            self.assertIn(peer_id, runtime._service._grants)
            runtime.shutdown()

    def test_pair_confirm_final_persist_failure_does_not_publish_grant(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                    on_pairing_request=lambda _request: True,
                )
            )
            self.addCleanup(runtime.shutdown)
            runtime.start()
            peer_id = NodeId("uncommitted-peer")
            registry = runtime.registry
            service = runtime._service
            pairing = runtime.pairing
            assert registry is not None
            assert service is not None
            assert pairing is not None
            registry.observe(peer_id, frozenset())
            registry.revoke(peer_id)

            request = PairingRequest(
                caller_node_id=peer_id,
                identity_fingerprint="peer-identity",
                transport_fingerprint="peer-transport",
                proposed_secret="d" * 64,
                permissions=frozenset({NodePermission.READ_STATE}),
            )
            response = runtime._handle_pairing_request(request)
            self.assertTrue(response["approved"])
            control = PairingControlRequest(
                operation="pair_confirm",
                transaction_id=response["transaction_id"],
                caller_node_id=peer_id,
                identity_fingerprint="peer-identity",
                transport_fingerprint="peer-transport",
                secret="d" * 64,
                permissions=frozenset({NodePermission.READ_STATE}),
                expires_at=response["expires_at"],
            )

            with patch.object(
                runtime,
                "_save_trust_state",
                return_value=False,
            ):
                self.assertFalse(runtime._handle_pairing_control(control))

            self.assertNotIn(peer_id, service._grants)
            record = registry.record(peer_id)
            assert record is not None
            self.assertEqual(record.trust, TrustState.REVOKED)
            self.assertNotIn(peer_id, pairing.grants)
            self.assertIn(control.transaction_id, pairing.pending)
            self.assertIn(control.transaction_id, runtime._pending_permissions)

    def test_two_runtime_tls_pairing_and_authenticated_hello(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            first = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory) / "first",
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )
            second = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory) / "second",
                    discovery_enabled=False,
                    preferred_port=0,
                    on_pairing_request=lambda _request: True,
                )
            )
            first_status = first.start()
            second_status = second.start()
            assert first.identity is not None
            assert second.identity is not None
            assert second_status.bound_port is not None
            assert second_status.pairing_bound_port is not None
            assert second_status.tls_fingerprint is not None
            transport = TLSRemoteTransport(
                "127.0.0.1",
                second_status.pairing_bound_port,
                expected_fingerprint=second_status.tls_fingerprint,
            )
            secret = "c" * 64
            response = AuthenticatedNodeProvider.request_pairing(
                transport=transport,
                caller_node_id=first.identity.node_id,
                identity_fingerprint=node_identity_fingerprint(first.identity.node_id),
                transport_fingerprint=first_status.tls_fingerprint or "",
                proposed_secret=secret,
                permissions=frozenset({NodePermission.READ_STATE}),
            )
            assert isinstance(response, dict)
            transaction = PairingTransaction(
                transaction_id=response["transaction_id"],
                caller_node_id=response["caller_node_id"],
                identity_fingerprint=response["identity_fingerprint"],
                transport_fingerprint=response["transport_fingerprint"],
                secret=response["secret"],
                permissions=frozenset({NodePermission.READ_STATE}),
                expires_at=response["expires_at"],
                transport=transport,
            )

            self.assertTrue(AuthenticatedNodeProvider.confirm_pairing(transaction))
            service_transport = TLSRemoteTransport(
                "127.0.0.1",
                second_status.bound_port,
                expected_fingerprint=second_status.tls_fingerprint,
            )
            provider = AuthenticatedNodeProvider(
                node_id=second.identity.node_id,
                caller_node_id=first.identity.node_id,
                secret=secret,
                transport=service_transport,
            )
            self.assertEqual(provider.hello()["node_id"], second.identity.node_id.value)
            first.shutdown()
            second.shutdown()

    def test_runtime_pair_peer_and_connect_peer_compose_real_tls_flow(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            first = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory) / "first",
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )
            second = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory) / "second",
                    discovery_enabled=False,
                    preferred_port=0,
                    on_pairing_request=lambda _request: True,
                )
            )
            first.start()
            second.start()
            assert first.identity is not None
            assert second.identity is not None
            first._peers[second.identity.node_id.value] = _peer_candidate(second)

            trusted = first.pair_peer(second.identity.node_id)
            provider = first.connect_peer(second.identity.node_id)

            self.assertEqual(trusted.peer_id, second.identity.node_id)
            self.assertEqual(provider.hello()["node_id"], second.identity.node_id.value)
            assert second.pairing is not None
            self.assertFalse(second.pairing.pending)
            assert second._service is not None
            self.assertEqual(
                second._service._grants[first.identity.node_id].permissions,
                frozenset({NodePermission.READ_STATE}),
            )
            self.assertEqual(
                provider.revoke_self(),
                {"revoked": True, "node_id": first.identity.node_id.value},
            )
            self.assertNotIn(first.identity.node_id, second.pairing.grants)
            first.shutdown()
            second.shutdown()

    def test_pair_peer_aborts_target_grant_when_local_commit_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            first = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory) / "first",
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )
            second = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory) / "second",
                    discovery_enabled=False,
                    preferred_port=0,
                    on_pairing_request=lambda _request: True,
                )
            )
            first.start()
            second.start()
            assert first.identity is not None
            assert second.identity is not None
            first._peers[second.identity.node_id.value] = _peer_candidate(second)

            assert first._network_pairing is not None
            with (
                patch.object(first._network_pairing, "_persist", return_value=False),
                self.assertRaises(RuntimeError),
            ):
                first.pair_peer(second.identity.node_id)

            assert first.pairing is not None
            assert second.pairing is not None
            assert first.identity is not None
            self.assertNotIn(first.identity.node_id, second.pairing.grants)
            self.assertNotIn(second.identity.node_id, first.pairing.trusted)
            first.shutdown()
            second.shutdown()

    def test_pair_peer_cancellation_leaves_no_pending_trust(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            first = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory) / "first",
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )
            second = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory) / "second",
                    discovery_enabled=False,
                    preferred_port=0,
                    on_pairing_request=lambda _request: True,
                )
            )
            first.start()
            second.start()
            assert first.identity is not None
            assert second.identity is not None
            first._peers[second.identity.node_id.value] = _peer_candidate(second)
            cancel_event = threading.Event()
            cancel_event.set()

            with self.assertRaises(RuntimeError):
                first.pair_peer(second.identity.node_id, cancel_event=cancel_event)

            assert first.pairing is not None
            assert second.pairing is not None
            self.assertFalse(first.pairing.pending)
            self.assertFalse(first.pairing.trusted)
            self.assertFalse(second.pairing.pending)
            self.assertFalse(second.pairing.grants)
            first.shutdown()
            second.shutdown()

    def test_elevation_uses_host_approval_and_refreshes_live_grant(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                    on_elevation_request=lambda _request: True,
                )
            )
            runtime.start()
            assert runtime.identity is not None
            assert runtime.pairing is not None
            peer_id = NodeId("elevation-peer")
            grant = PeerGrant(
                caller_id=peer_id,
                secret="d" * 64,
                permissions=frozenset({NodePermission.READ_STATE.value}),
                identity_fingerprint="identity",
                transport_fingerprint="transport",
            )
            runtime.pairing.grants[peer_id] = grant
            request = CapabilityElevationRequest(
                caller_node_id=peer_id,
                identity_fingerprint="identity",
                transport_fingerprint="transport",
                current_secret=grant.secret,
                proposed_secret="e" * 64,
                permissions=frozenset({NodePermission.REMOTE_MANAGEMENT}),
            )

            self.assertTrue(runtime._handle_elevation_request(request))
            self.assertEqual(
                runtime.pairing.grants[peer_id].permissions,
                frozenset({NodePermission.REMOTE_MANAGEMENT.value}),
            )
            runtime.shutdown()

    def test_local_revoke_during_elevation_callback_does_not_restore_inbound_grant(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            callback_entered = threading.Event()
            release_callback = threading.Event()

            def approve_elevation(_request: object) -> bool:
                callback_entered.set()
                if not release_callback.wait(2.0):
                    raise TimeoutError("test did not release elevation callback")
                return True

            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                    on_elevation_request=approve_elevation,
                )
            )
            self.addCleanup(runtime.shutdown)
            runtime.start()
            pairing = runtime.pairing
            service = runtime._service
            assert pairing is not None
            assert service is not None
            peer_id = NodeId("racing-elevation-peer")
            grant = PeerGrant(
                caller_id=peer_id,
                secret="f" * 64,
                permissions=frozenset({NodePermission.READ_STATE.value}),
                identity_fingerprint="identity",
                transport_fingerprint="transport",
            )
            pairing.grants[peer_id] = grant
            runtime._refresh_live_grants()
            request = CapabilityElevationRequest(
                caller_node_id=peer_id,
                identity_fingerprint="identity",
                transport_fingerprint="transport",
                current_secret=grant.secret,
                proposed_secret="e" * 64,
                permissions=frozenset({NodePermission.REMOTE_MANAGEMENT}),
            )
            results: list[bool] = []
            errors: list[Exception] = []

            def elevate() -> None:
                try:
                    results.append(runtime._handle_elevation_request(request))
                except Exception as error:  # noqa: BLE001 - report thread failures.
                    errors.append(error)

            thread = threading.Thread(target=elevate)
            try:
                thread.start()
                self.assertTrue(callback_entered.wait(1.0))
                runtime.revoke_peer(peer_id)
            finally:
                release_callback.set()
                if thread.ident is not None:
                    thread.join(2.0)

            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(results, [False])
            self.assertNotIn(peer_id, pairing.grants)
            self.assertNotIn(peer_id, service._grants)

    def test_malformed_trust_state_is_structured_and_not_overwritten_on_shutdown(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory)
            original = json.dumps({"grants": {"unexpected": "shape"}})
            (profile / "trust.yaml").write_text(original, encoding="utf-8")
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=profile,
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )

            status = runtime.start()
            runtime.shutdown()

            self.assertEqual(status.state.value, "persistence_failed")
            self.assertEqual((profile / "trust.yaml").read_text(), original)

    def test_invalid_persisted_permission_is_not_rewritten_after_start_failure(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory)
            NodeIdentity.create().save(profile / "identity.yaml")
            original = json.dumps(
                {
                    "grants": [
                        {
                            "caller_id": "peer",
                            "secret": "a" * 64,
                            "permissions": ["not-a-permission"],
                        }
                    ]
                }
            )
            (profile / "trust.yaml").write_text(original, encoding="utf-8")
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=profile,
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )

            status = runtime.start()
            runtime.shutdown()

            self.assertEqual(status.state.value, "persistence_failed")
            self.assertEqual((profile / "trust.yaml").read_text(), original)

    def test_invalid_approval_does_not_mutate_pairing_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )
            runtime.start()
            peer_id = NodeId("invalid-permission-peer")
            transaction = runtime.begin_pairing(peer_id)

            with self.assertRaises(ValueError):
                runtime.approve_pairing(
                    transaction.transaction_id, frozenset({"process_termination"})
                )

            assert runtime.pairing is not None
            self.assertNotIn(peer_id, runtime.pairing.grants)
            self.assertIn(transaction.transaction_id, runtime.pairing.pending)
            runtime.shutdown()

    def test_approval_persistence_failure_is_reported_and_rolled_back(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )
            runtime.start()
            peer_id = NodeId("disk-full-peer")
            transaction = runtime.begin_pairing(peer_id)

            with (
                patch(
                    "expra_connect.runtime.core.YamlStateStore.save",
                    side_effect=OSError("disk full"),
                ),
                self.assertRaises(RuntimeError),
            ):
                runtime.approve_pairing(
                    transaction.transaction_id, frozenset({"read_state"})
                )

            assert runtime.pairing is not None
            self.assertNotIn(peer_id, runtime.pairing.grants)
            runtime.shutdown()

    def test_concurrent_start_returns_one_listener(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )
            entered_save = threading.Event()
            original_save = NodeIdentity.save

            def slow_save(identity: NodeIdentity, path: Path) -> None:
                entered_save.set()
                time.sleep(0.1)
                original_save(identity, path)

            results: list[RuntimeStatus] = []

            with patch.object(NodeIdentity, "save", slow_save):
                threads = [
                    threading.Thread(target=lambda: results.append(runtime.start()))
                    for _ in range(2)
                ]
                for thread in threads:
                    thread.start()
                self.assertTrue(entered_save.wait(1.0))
                for thread in threads:
                    thread.join(2.0)

            self.assertEqual(len(results), 2)
            self.assertEqual(
                {item.bound_port for item in results}, {results[0].bound_port}
            )
            runtime.shutdown()

    def test_revoke_peer_revokes_registry_authorization(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )
            runtime.start()
            assert runtime.registry is not None
            peer_id = NodeId("authorized-peer")
            runtime.registry.observe(peer_id, frozenset({NodeCapability.READ_STATE}))
            runtime.registry.promote(
                peer_id, permissions=frozenset({NodeCapability.READ_STATE})
            )

            runtime.revoke_peer(peer_id)

            record = runtime.registry.record(peer_id)
            assert record is not None
            self.assertEqual(record.trust.value, "revoked")
            runtime.shutdown()

    def test_revoke_peer_clears_generic_capability_grants(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )
            peer_id = NodeId("authorized-peer")
            runtime.sharing.register("demo.read_state", lambda _peer, _params: "ok")
            runtime.start()
            runtime.sharing.allow(peer_id, "demo.read_state")
            self.assertEqual(runtime.sharing.request(peer_id, "demo.read_state"), "ok")

            runtime.revoke_peer(peer_id)

            with self.assertRaises(PermissionError):
                runtime.sharing.request(peer_id, "demo.read_state")
            runtime.sharing.allow(peer_id, "demo.read_state")
            self.assertEqual(runtime.sharing.request(peer_id, "demo.read_state"), "ok")
            runtime.shutdown()

    def test_shutdown_clears_generic_grants_but_keeps_handlers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )
            peer_id = NodeId("peer")
            runtime.sharing.register("demo.read_state", lambda _peer, _params: "ok")
            runtime.start()
            runtime.sharing.allow(peer_id, "demo.read_state")
            runtime.shutdown()
            runtime.shutdown()

            runtime.start()
            with self.assertRaises(PermissionError):
                runtime.sharing.request(peer_id, "demo.read_state")
            runtime.sharing.allow(peer_id, "demo.read_state")
            self.assertEqual(runtime.sharing.request(peer_id, "demo.read_state"), "ok")
            runtime.shutdown()

    def test_failed_pair_revocation_does_not_restore_generic_grant(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )
            peer_id = NodeId("peer")
            runtime.sharing.register("demo.read_state", lambda _peer, _params: "ok")
            runtime.start()
            runtime.sharing.allow(peer_id, "demo.read_state")
            transaction = runtime.begin_pairing(peer_id)
            pending_permissions = frozenset({NodePermission.READ_STATE.value})
            runtime._pending_permissions[transaction.transaction_id] = (
                pending_permissions
            )

            with (
                patch.object(runtime, "_save_trust_state", return_value=False),
                self.assertRaises(RuntimeError),
            ):
                runtime.revoke_peer(peer_id)

            with self.assertRaises(PermissionError):
                runtime.sharing.request(peer_id, "demo.read_state")
            assert runtime.pairing is not None
            self.assertIn(transaction.transaction_id, runtime.pairing.pending)
            self.assertEqual(
                runtime._pending_permissions[transaction.transaction_id],
                pending_permissions,
            )
            runtime.shutdown()

    def test_revoke_clears_pending_permission_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )
            runtime.start()
            self.addCleanup(runtime.shutdown)
            peer_id = NodeId("pending-sidecar-peer")
            transaction = runtime.begin_pairing(peer_id)
            runtime._pending_permissions[transaction.transaction_id] = frozenset(
                {NodePermission.READ_STATE.value}
            )

            runtime.revoke_peer(peer_id)

            assert runtime.pairing is not None
            self.assertNotIn(transaction.transaction_id, runtime.pairing.pending)
            self.assertNotIn(transaction.transaction_id, runtime._pending_permissions)

    def test_advertisement_uses_actual_listener_endpoint_and_tls_fingerprint(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            backends: list[_RecordingDiscoveryBackend] = []

            def factory(listener: object) -> _RecordingDiscoveryBackend:
                backend = _RecordingDiscoveryBackend(listener)
                backends.append(backend)
                return backend

            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    preferred_port=0,
                    discovery_backend_factory=factory,
                )
            )

            status = runtime.start()
            advertisement = backends[0].advertisement
            assert isinstance(advertisement, DiscoveryAdvertisement)

            self.assertTrue(status.discovery_started)
            self.assertEqual(advertisement.port, status.bound_port)
            assert runtime.identity is not None
            self.assertEqual(
                advertisement.identity_fingerprint,
                node_identity_fingerprint(runtime.identity.node_id),
            )
            self.assertEqual(
                advertisement.transport_fingerprint, status.tls_fingerprint
            )
            runtime.shutdown()

    def test_diagnostics_include_operational_metadata_but_no_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )
            runtime.start()
            diagnostics = runtime.diagnostics()
            serialized = json.dumps(diagnostics, default=str)
            self.assertEqual(diagnostics["transport"]["current_generation"], 1)
            self.assertIn("root_fingerprint", diagnostics["identity"])
            self.assertNotIn(
                runtime.identity.secret if runtime.identity else "", serialized
            )
            runtime.shutdown()

    def test_transport_rotation_restarts_listener_with_new_generation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = ConnectRuntime(
                ConnectConfig(
                    profile_dir=Path(directory),
                    discovery_enabled=False,
                    preferred_port=0,
                )
            )
            runtime.start()
            old_fingerprint = runtime.status.tls_fingerprint
            status = runtime.rotate_transport()
            self.assertEqual(status.state, RuntimeState.STARTED)
            assert runtime.transport_generations is not None
            self.assertEqual(runtime.transport_generations.current_generation, 2)
            self.assertNotEqual(status.tls_fingerprint, old_fingerprint)
            runtime.shutdown()


if __name__ == "__main__":
    unittest.main()
