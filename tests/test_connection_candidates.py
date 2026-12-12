import unittest
from dataclasses import replace
from threading import Thread
from typing import Any, cast
from unittest.mock import patch

from expra_connect.connections.manager import ConnectionManager
from expra_connect.connections.state import ConnectionStatus
from expra_connect.discovery.candidates import (
    DiscoveryCandidate,
    DiscoveryRegistry,
    preferred_endpoint,
)
from expra_connect.discovery.models import (
    DiscoveredNodeCandidate,
    EndpointCandidate,
    EndpointSource,
)
from expra_connect.identity import NodeId, NodeIdentity
from expra_connect.nodes.registry import NodeRegistry
from expra_connect.observability import ObservabilityWatcher
from expra_connect.pairing.manager import PairingManager, TrustedPeer
from expra_connect.remote.provider import AuthenticatedNodeProvider
from expra_connect.remote.wire_protocol import (
    RemoteAuthError,
    RemoteProtocolError,
    RemoteTransportError,
)


def candidate(*endpoints: EndpointCandidate) -> DiscoveredNodeCandidate:
    return DiscoveredNodeCandidate(
        stable_id="peer-node",
        hostname="peer.local",
        addresses=tuple(endpoint.address for endpoint in endpoints),
        port=endpoints[0].port if endpoints else None,
        service_name="peer._expra-peer._tcp.local.",
        app_version="1",
        protocol_version="1",
        platform=None,
        connectable=True,
        compatible=True,
        last_seen=1.0,
        transport_fingerprint="fingerprint",
        endpoint_candidates=endpoints,
    )


class SuccessfulProvider:
    def __init__(self, identity: NodeIdentity) -> None:
        self._identity = identity

    def hello(self) -> dict[str, object]:
        return {
            "capabilities": [],
            "transport_fingerprint": "replacement-fingerprint",
            "root_public_key": self._identity.root_public_key,
            "transport_generation": 2,
            "transport_proof": self._identity.sign_transport_proof(
                2, "replacement-fingerprint"
            ),
        }


class CandidateTests(unittest.TestCase):
    def test_legacy_endpoint_fields_are_adapted(self) -> None:
        item = candidate(EndpointCandidate("192.168.1.2", 27321))
        self.assertEqual(item.endpoint_candidates[0].address, "192.168.1.2")
        self.assertEqual(item.addresses, ("192.168.1.2",))

    def test_route_ranking_is_deterministic_and_prefers_configured_endpoint(
        self,
    ) -> None:
        endpoints = (
            EndpointCandidate("10.0.0.2", 27321, source=EndpointSource.VPN),
            EndpointCandidate("2001:db8::2", 27321, source=EndpointSource.IPV6),
            EndpointCandidate("192.168.1.2", 27321, source=EndpointSource.IPV4),
            EndpointCandidate(
                "configured.example", 27321, source=EndpointSource.CONFIGURED
            ),
        )
        self.assertEqual(preferred_endpoint(endpoints).address, "configured.example")

    def test_legacy_discovery_registry_replaces_duplicate_observation(self) -> None:
        registry = DiscoveryRegistry(clock=lambda: 10.0)
        self.assertTrue(
            registry.add(DiscoveryCandidate("peer", ("192.168.1.2",), 27321))
        )
        self.assertTrue(
            registry.add(DiscoveryCandidate("peer", ("2001:db8::2",), 27321))
        )
        item = registry.candidates()[0]
        self.assertEqual(item.addresses, ("2001:db8::2",))


class ConnectionManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.peer = NodeId("peer-node")
        self.pairing = PairingManager(NodeId("local-node"))
        self.pairing.trusted[self.peer] = TrustedPeer(
            self.peer,
            "a" * 64,
            frozenset({"read_state"}),
            transport_fingerprint="fingerprint",
        )
        self.registry = NodeRegistry(NodeId("local-node"))
        self.candidates = {
            self.peer.value: candidate(
                EndpointCandidate("192.168.1.2", 27321, source=EndpointSource.IPV4),
                EndpointCandidate("10.8.0.2", 27321, source=EndpointSource.VPN),
            )
        }

    def test_default_provider_receives_shared_observer(self) -> None:
        observer = ObservabilityWatcher()
        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
            observer=observer,
        )

        with (
            patch(
                "expra_connect.connections.manager.TLSRemoteTransport",
                return_value=object(),
            ),
            patch.object(
                AuthenticatedNodeProvider, "__init__", return_value=None
            ) as init,
            patch.object(
                AuthenticatedNodeProvider,
                "hello",
                return_value={"capabilities": []},
            ),
        ):
            manager.connect(self.peer)

        self.assertIs(init.call_args.kwargs["observer"], observer)

    def test_route_failure_falls_back_without_changing_peer_identity(self) -> None:
        attempts: list[str] = []
        route_events: list[tuple[str, str, str, str | None]] = []
        observer = ObservabilityWatcher()

        class Provider:
            def __init__(self, address: str) -> None:
                self.address = address

            def hello(self) -> dict[str, object]:
                attempts.append(self.address)
                if self.address == "192.168.1.2":
                    raise RemoteTransportError("route failed")
                return {"capabilities": []}

        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
            provider_factory=lambda **kwargs: Provider(kwargs["transport"].address),
            on_route_attempt=lambda phase, endpoint, outcome, error: (
                route_events.append((phase, endpoint.address, outcome, error))
            ),
            observer=observer,
        )
        with patch(
            "expra_connect.connections.manager.TLSRemoteTransport",
            side_effect=lambda host, port, **_: type("T", (), {"address": host})(),
        ):
            manager.connect(self.peer)
        self.assertEqual(attempts, ["192.168.1.2", "10.8.0.2"])
        self.assertEqual(
            [(item[0], item[1], item[2]) for item in route_events],
            [
                ("connection", "192.168.1.2", "started"),
                ("connection", "192.168.1.2", "failed"),
                ("connection", "10.8.0.2", "started"),
                ("connection", "10.8.0.2", "succeeded"),
            ],
        )
        record = self.registry.record(self.peer)
        assert record is not None
        self.assertEqual(record.connection.status, ConnectionStatus.ONLINE)
        self.assertEqual(manager.connection_generation(self.peer), 1)
        metric = observer.snapshot().metrics[0]
        self.assertEqual(metric.target, "connection:peer-node")
        self.assertEqual(metric.count, 2)
        self.assertEqual(metric.successes, 1)
        self.assertEqual(metric.failures, 1)
        self.assertEqual(metric.last_error, "RemoteTransportError")

    def test_authentication_failure_does_not_try_another_route(self) -> None:
        attempts: list[str] = []

        class Provider:
            def hello(self) -> dict[str, object]:
                attempts.append("attempt")
                raise RemoteAuthError("fingerprint mismatch")

        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
            provider_factory=lambda **_: Provider(),
        )
        with (
            patch("expra_connect.connections.manager.TLSRemoteTransport"),
            self.assertRaises(RemoteAuthError),
        ):
            manager.connect(self.peer)
        self.assertEqual(attempts, ["attempt"])
        record = self.registry.record(self.peer)
        assert record is not None
        self.assertEqual(
            record.connection.status,
            ConnectionStatus.AUTHENTICATION_FAILED,
        )

    def test_stale_generation_cannot_commit_after_disconnect(self) -> None:
        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
        )
        generation = manager.connection_generation(self.peer)
        manager.disconnect(self.peer)
        self.assertFalse(manager.is_current_generation(self.peer, generation))

    def test_unknown_generation_is_not_current(self) -> None:
        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
        )

        self.assertFalse(manager.is_current_generation(NodeId("ghost"), 0))

    def test_non_connectable_candidate_is_rejected_before_transport(self) -> None:
        self.candidates[self.peer.value] = replace(
            self.candidates[self.peer.value], connectable=False
        )
        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
        )

        with self.assertRaises(ConnectionError):
            manager.connect(self.peer)
        self.assertEqual(manager.providers, ())

    def test_candidate_identity_mismatch_is_rejected(self) -> None:
        self.candidates[self.peer.value] = replace(
            self.candidates[self.peer.value], stable_id="different-peer"
        )
        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
        )

        with self.assertRaises(RemoteAuthError):
            manager.connect(self.peer)
        record = self.registry.record(self.peer)
        assert record is not None
        self.assertEqual(
            record.connection.status,
            ConnectionStatus.IDENTITY_CHANGED,
        )

    def test_repeated_connect_deduplicates_the_live_provider(self) -> None:
        class Provider:
            def hello(self) -> dict[str, object]:
                return {"capabilities": []}

        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
            provider_factory=lambda **_: Provider(),
        )
        with patch("expra_connect.connections.manager.TLSRemoteTransport"):
            first = manager.connect(self.peer)
            second = manager.connect(self.peer)
        self.assertIs(first, second)
        self.assertEqual(manager.connection_generation(self.peer), 1)

    def test_existing_provider_is_not_returned_after_canonical_trust_is_revoked(
        self,
    ) -> None:
        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
        )
        manager._providers[self.peer] = cast(AuthenticatedNodeProvider, object())
        self.pairing.revoke(self.peer)

        with self.assertRaises(PermissionError):
            manager.connect(self.peer)

    def test_reconnect_replaces_the_live_provider_and_advances_generation(self) -> None:
        providers: list[object] = []

        class Provider:
            def hello(self) -> dict[str, object]:
                return {"capabilities": []}

        def build_provider(**_: object) -> Provider:
            provider = Provider()
            providers.append(provider)
            return provider

        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
            provider_factory=build_provider,
        )
        with patch("expra_connect.connections.manager.TLSRemoteTransport"):
            first = manager.connect(self.peer)
            second = manager.reconnect(self.peer)
        self.assertIsNot(first, second)
        self.assertEqual(len(providers), 2)
        self.assertEqual(manager.connection_generation(self.peer), 2)

    def test_simultaneous_connects_are_deduplicated(self) -> None:
        attempts = 0

        class Provider:
            def hello(self) -> dict[str, object]:
                return {"capabilities": []}

        def build_provider(**_: object) -> Provider:
            nonlocal attempts
            attempts += 1
            return Provider()

        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
            provider_factory=build_provider,
        )
        results: list[object] = []
        with patch("expra_connect.connections.manager.TLSRemoteTransport"):
            threads = [
                Thread(target=lambda: results.append(manager.connect(self.peer)))
                for _ in range(4)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(attempts, 1)
        self.assertEqual(len(results), 4)

    def test_all_routes_failed_marks_peer_offline(self) -> None:
        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
        )
        with (
            patch(
                "expra_connect.connections.manager.TLSRemoteTransport",
                side_effect=RemoteTransportError("route failed"),
            ),
            self.assertRaises(RemoteTransportError),
        ):
            manager.connect(self.peer)
        record = self.registry.record(self.peer)
        assert record is not None
        self.assertEqual(
            record.connection.status,
            ConnectionStatus.OFFLINE,
        )

    def test_invalid_transport_endpoint_falls_back_to_another_route(self) -> None:
        attempts: list[str] = []

        class Provider:
            def __init__(self, address: str) -> None:
                self.address = address

            def hello(self) -> dict[str, object]:
                attempts.append(self.address)
                return {"capabilities": []}

        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
            provider_factory=lambda **kwargs: Provider(kwargs["transport"].address),
        )

        def build_transport(host: str, _port: int, **_: object) -> object:
            if host == "192.168.1.2":
                raise ValueError("invalid endpoint")
            return type("T", (), {"address": host})()

        with patch(
            "expra_connect.connections.manager.TLSRemoteTransport",
            side_effect=build_transport,
        ):
            manager.connect(self.peer)

        self.assertEqual(attempts, ["10.8.0.2"])

    def test_malformed_hello_marks_authentication_failed(self) -> None:
        class Provider:
            def hello(self) -> dict[str, object]:
                return {"capabilities": "not-a-list"}

        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
            provider_factory=lambda **_: Provider(),
        )
        with (
            patch("expra_connect.connections.manager.TLSRemoteTransport"),
            self.assertRaises(RemoteProtocolError),
        ):
            manager.connect(self.peer)
        record = self.registry.record(self.peer)
        assert record is not None
        self.assertEqual(
            record.connection.status,
            ConnectionStatus.AUTHENTICATION_FAILED,
        )

    def test_malformed_hello_reports_a_failed_route(self) -> None:
        events: list[tuple[str, str]] = []

        class Provider:
            def hello(self) -> dict[str, object]:
                return {"capabilities": None}

        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
            provider_factory=lambda **_: Provider(),
            on_route_attempt=lambda _phase, endpoint, outcome, _error: events.append(
                (endpoint.address, outcome)
            ),
        )
        with (
            patch("expra_connect.connections.manager.TLSRemoteTransport"),
            self.assertRaises(RemoteProtocolError),
        ):
            manager.connect(self.peer)
        self.assertEqual(
            events,
            [("192.168.1.2", "started"), ("192.168.1.2", "failed")],
        )

    def test_invalid_rotation_proof_is_rejected_before_route_or_promotion(self) -> None:
        identity, replacement = self._replacement_candidate()
        self.candidates[self.peer.value] = replace(
            replacement, transport_proof="not-a-proof"
        )
        provider_attempts: list[object] = []
        persist_attempts: list[bool] = []

        def build_provider(**kwargs: Any) -> object:
            provider_attempts.append(kwargs)
            return object()

        def persist() -> bool:
            persist_attempts.append(True)
            return True

        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
            provider_factory=build_provider,
            persist=persist,
        )

        with (
            patch("expra_connect.connections.manager.TLSRemoteTransport") as transport,
            self.assertRaises(RemoteAuthError),
        ):
            manager.connect(self.peer)

        transport.assert_not_called()
        self.assertEqual(provider_attempts, [])
        self.assertEqual(persist_attempts, [])
        self.assertEqual(manager.providers, ())
        self.assertEqual(
            self.pairing.trusted[self.peer].root_public_key, identity.root_public_key
        )
        record = self.registry.record(self.peer)
        assert record is not None
        self.assertEqual(record.capabilities, frozenset())

    def test_conflicting_root_claim_rejects_changed_pin_before_route(self) -> None:
        identity, replacement = self._replacement_candidate()
        conflicting_identity = NodeIdentity.create(self.peer)
        self.candidates[self.peer.value] = replace(
            replacement,
            root_public_key=conflicting_identity.root_public_key,
            transport_proof=identity.sign_transport_proof(2, "replacement-fingerprint"),
        )

        class ConflictingProvider:
            def hello(self) -> dict[str, object]:
                return {
                    "capabilities": [],
                    "transport_fingerprint": "replacement-fingerprint",
                    "root_public_key": conflicting_identity.root_public_key,
                    "transport_generation": 2,
                    "transport_proof": identity.sign_transport_proof(
                        2, "replacement-fingerprint"
                    ),
                }

        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
            provider_factory=lambda **_: ConflictingProvider(),
        )

        with (
            patch("expra_connect.connections.manager.TLSRemoteTransport") as transport,
            self.assertRaises(RemoteAuthError),
        ):
            manager.connect(self.peer)

        transport.assert_not_called()
        self.assertEqual(manager.providers, ())
        self.assertEqual(
            self.pairing.trusted[self.peer].root_public_key, identity.root_public_key
        )

    def test_hello_transport_claim_must_match_route_before_persisting(self) -> None:
        identity, _ = self._replacement_candidate()
        previous = self.pairing.trusted[self.peer]
        persist_attempts: list[bool] = []

        def persist() -> bool:
            persist_attempts.append(True)
            return True

        class MismatchedProvider:
            def hello(self) -> dict[str, object]:
                return {
                    "capabilities": ["test.capability"],
                    "transport_fingerprint": "different-route-fingerprint",
                    "root_public_key": identity.root_public_key,
                    "transport_generation": 2,
                    "transport_proof": identity.sign_transport_proof(
                        2, "replacement-fingerprint"
                    ),
                }

        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
            provider_factory=lambda **_: MismatchedProvider(),
            persist=persist,
        )
        with (
            patch("expra_connect.connections.manager.TLSRemoteTransport"),
            self.assertRaises(RemoteAuthError),
        ):
            manager.connect(self.peer)

        self.assertEqual(persist_attempts, [])
        self.assertIs(self.pairing.trusted[self.peer], previous)
        self.assertEqual(manager.providers, ())
        record = self.registry.record(self.peer)
        assert record is not None
        self.assertEqual(record.capabilities, frozenset())

    def test_hello_root_claim_is_checked_when_route_omits_root_metadata(self) -> None:
        identity, replacement = self._replacement_candidate()
        self.candidates[self.peer.value] = replace(
            replacement,
            root_public_key=None,
        )
        conflicting_identity = NodeIdentity.create(self.peer)
        persist_attempts: list[bool] = []

        def persist() -> bool:
            persist_attempts.append(True)
            return True

        class ConflictingProvider:
            def hello(self) -> dict[str, object]:
                return {
                    "capabilities": ["test.capability"],
                    "transport_fingerprint": "replacement-fingerprint",
                    "root_public_key": conflicting_identity.root_public_key,
                    "transport_generation": 2,
                    "transport_proof": identity.sign_transport_proof(
                        2, "replacement-fingerprint"
                    ),
                }

        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
            provider_factory=lambda **_: ConflictingProvider(),
            persist=persist,
        )
        with (
            patch("expra_connect.connections.manager.TLSRemoteTransport"),
            self.assertRaises(RemoteAuthError),
        ):
            manager.connect(self.peer)

        self.assertEqual(persist_attempts, [])
        self.assertEqual(manager.providers, ())
        self.assertEqual(
            self.pairing.trusted[self.peer].root_public_key, identity.root_public_key
        )

    def test_rotation_persists_only_after_authenticated_hello(self) -> None:
        identity, _ = self._replacement_candidate()
        events: list[str] = []

        def persist() -> bool:
            events.append("persist")
            return True

        class Provider:
            def hello(self) -> dict[str, object]:
                events.append("hello")
                return {
                    "capabilities": ["test.capability"],
                    "transport_fingerprint": "replacement-fingerprint",
                    "root_public_key": identity.root_public_key,
                    "transport_generation": 2,
                    "transport_proof": identity.sign_transport_proof(
                        2, "replacement-fingerprint"
                    ),
                }

        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
            provider_factory=lambda **_: Provider(),
            persist=persist,
        )
        with patch("expra_connect.connections.manager.TLSRemoteTransport"):
            manager.connect(self.peer)

        self.assertEqual(events, ["hello", "persist"])
        self.assertEqual(self.pairing.trusted[self.peer].transport_generation, 2)
        self.assertEqual(manager.providers, (self.peer,))

    def test_local_revoke_during_transport_rotation_does_not_restore_outbound_trust(
        self,
    ) -> None:
        identity, _ = self._replacement_candidate()
        pairing = self.pairing
        registry = self.registry
        peer_id = self.peer

        class RevokedDuringHelloProvider:
            def hello(self) -> dict[str, object]:
                pairing.revoke(peer_id)
                registry.revoke(peer_id)
                return {
                    "capabilities": ["test.capability"],
                    "transport_fingerprint": "replacement-fingerprint",
                    "root_public_key": identity.root_public_key,
                    "transport_generation": 2,
                    "transport_proof": identity.sign_transport_proof(
                        2, "replacement-fingerprint"
                    ),
                }

        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=pairing,
            registry=registry,
            candidates=self.candidates,
            provider_factory=lambda **_: RevokedDuringHelloProvider(),
            persist=lambda: True,
        )
        with (
            patch("expra_connect.connections.manager.TLSRemoteTransport"),
            self.assertRaises((RemoteAuthError, PermissionError)),
        ):
            manager.connect(peer_id)

        self.assertIsNone(pairing.get_trusted(peer_id))
        record = registry.record(peer_id)
        assert record is not None
        self.assertEqual(record.trust.value, "revoked")
        self.assertEqual(manager.providers, ())

    def test_same_pinned_connection_ignores_conflicting_optional_root(self) -> None:
        stored_identity = NodeIdentity.create(self.peer)
        claimed_identity = NodeIdentity.create(self.peer)
        self.pairing.trusted[self.peer] = replace(
            self.pairing.trusted[self.peer],
            root_public_key=stored_identity.root_public_key,
        )
        self.candidates[self.peer.value] = replace(
            self.candidates[self.peer.value],
            root_public_key=claimed_identity.root_public_key,
        )

        class Provider:
            def hello(self) -> dict[str, object]:
                return {"capabilities": []}

        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
            provider_factory=lambda **_: Provider(),
        )
        with patch("expra_connect.connections.manager.TLSRemoteTransport"):
            manager.connect(self.peer)

        self.assertEqual(manager.providers, (self.peer,))
        self.assertEqual(
            self.pairing.trusted[self.peer].root_public_key,
            stored_identity.root_public_key,
        )

    def test_unpinned_connection_preserves_legacy_hello_acceptance(self) -> None:
        self.pairing.trusted[self.peer] = replace(
            self.pairing.trusted[self.peer],
            root_public_key=None,
            transport_fingerprint=None,
            transport_generation=None,
            transport_proof=None,
        )

        class Provider:
            def hello(self) -> dict[str, object]:
                return {
                    "capabilities": [],
                    "transport_fingerprint": "fingerprint",
                }

        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
            provider_factory=lambda **_: Provider(),
        )
        with patch("expra_connect.connections.manager.TLSRemoteTransport"):
            manager.connect(self.peer)

        self.assertEqual(manager.providers, (self.peer,))
        self.assertEqual(
            self.pairing.trusted[self.peer].transport_fingerprint, "fingerprint"
        )

    def _replacement_candidate(self) -> tuple[NodeIdentity, DiscoveredNodeCandidate]:
        identity = NodeIdentity.create(self.peer)
        self.pairing.trusted[self.peer] = replace(
            self.pairing.trusted[self.peer],
            root_public_key=identity.root_public_key,
        )
        candidate = replace(
            self.candidates[self.peer.value],
            transport_fingerprint="replacement-fingerprint",
            root_public_key=identity.root_public_key,
            transport_generation=2,
            transport_proof=identity.sign_transport_proof(2, "replacement-fingerprint"),
        )
        self.candidates[self.peer.value] = candidate
        return identity, candidate

    def test_generation_persistence_failure_marks_authentication_failed(self) -> None:
        identity, _ = self._replacement_candidate()
        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
            provider_factory=lambda **_: SuccessfulProvider(identity),
            persist=lambda: False,
        )
        with (
            patch("expra_connect.connections.manager.TLSRemoteTransport"),
            self.assertRaises(RemoteAuthError),
        ):
            manager.connect(self.peer)
        record = self.registry.record(self.peer)
        assert record is not None
        self.assertEqual(
            record.connection.status,
            ConnectionStatus.AUTHENTICATION_FAILED,
        )

    def test_generation_persistence_failure_does_not_promote_capabilities(self) -> None:
        identity, _ = self._replacement_candidate()
        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
            provider_factory=lambda **_: SuccessfulProvider(identity),
            persist=lambda: False,
        )
        with (
            patch("expra_connect.connections.manager.TLSRemoteTransport"),
            self.assertRaises(RemoteAuthError),
        ):
            manager.connect(self.peer)
        record = self.registry.record(self.peer)
        assert record is not None
        self.assertEqual(record.capabilities, frozenset())

    def test_generation_persistence_failure_does_not_retain_provider(self) -> None:
        identity, _ = self._replacement_candidate()

        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
            provider_factory=lambda **_: SuccessfulProvider(identity),
            persist=lambda: False,
        )
        with (
            patch("expra_connect.connections.manager.TLSRemoteTransport"),
            self.assertRaises(RemoteAuthError),
        ):
            manager.connect(self.peer)
        self.assertEqual(manager.providers, ())

    def test_generation_persistence_failure_reports_a_failed_route(self) -> None:
        identity, _ = self._replacement_candidate()
        events: list[str] = []
        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
            provider_factory=lambda **_: SuccessfulProvider(identity),
            persist=lambda: False,
            on_route_attempt=lambda _phase, _endpoint, outcome, _error: events.append(
                outcome
            ),
        )
        with (
            patch("expra_connect.connections.manager.TLSRemoteTransport"),
            self.assertRaises(RemoteAuthError),
        ):
            manager.connect(self.peer)
        self.assertEqual(events, ["started", "failed"])

    def test_generation_persistence_exception_rolls_back_and_translates(self) -> None:
        identity, _ = self._replacement_candidate()
        previous = self.pairing.trusted[self.peer]

        def persist() -> bool:
            raise OSError("state store unavailable")

        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
            provider_factory=lambda **_: SuccessfulProvider(identity),
            persist=persist,
        )
        with (
            patch("expra_connect.connections.manager.TLSRemoteTransport"),
            self.assertRaises(RemoteAuthError),
        ):
            manager.connect(self.peer)

        self.assertEqual(self.pairing.trusted[self.peer], previous)

    def test_observer_finish_failure_does_not_block_route_fallback(self) -> None:
        attempts: list[str] = []

        class FailingObserver:
            def begin(self, _target: str) -> object:
                return object()

            def finish(self, *_args: object, **_kwargs: object) -> None:
                raise RuntimeError("observer unavailable")

        class Provider:
            def __init__(self, address: str) -> None:
                self.address = address

            def hello(self) -> dict[str, object]:
                attempts.append(self.address)
                if self.address == "192.168.1.2":
                    raise RemoteTransportError("route failed")
                return {"capabilities": []}

        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
            provider_factory=lambda **kwargs: Provider(kwargs["transport"].address),
            observer=FailingObserver(),  # type: ignore[arg-type]
        )
        with patch(
            "expra_connect.connections.manager.TLSRemoteTransport",
            side_effect=lambda host, _port, **_: type("T", (), {"address": host})(),
        ):
            manager.connect(self.peer)

        self.assertEqual(attempts, ["192.168.1.2", "10.8.0.2"])

    def test_observer_begin_failure_does_not_block_connection(self) -> None:
        class FailingObserver:
            def begin(self, _target: str) -> object:
                raise RuntimeError("observer unavailable")

        class Provider:
            def hello(self) -> dict[str, object]:
                return {"capabilities": []}

        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
            provider_factory=lambda **_: Provider(),
            observer=FailingObserver(),  # type: ignore[arg-type]
        )
        with patch("expra_connect.connections.manager.TLSRemoteTransport"):
            manager.connect(self.peer)

        self.assertEqual(manager.providers, (self.peer,))

    def test_disconnect_all_uses_a_stable_provider_snapshot(self) -> None:
        manager = ConnectionManager(
            local_id=NodeId("local-node"),
            pairing=self.pairing,
            registry=self.registry,
            candidates=self.candidates,
        )
        manager._providers[self.peer] = cast(AuthenticatedNodeProvider, object())
        disconnected: list[NodeId] = []

        def disconnect(peer_id: NodeId) -> None:
            disconnected.append(peer_id)
            manager._providers[NodeId("another-peer")] = cast(
                AuthenticatedNodeProvider, object()
            )

        cast(Any, manager).disconnect = disconnect
        manager.disconnect_all()
        self.assertEqual(disconnected, [self.peer])
