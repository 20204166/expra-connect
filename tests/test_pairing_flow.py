import unittest
from unittest.mock import patch

from expra_connect.discovery.models import (
    DiscoveredNodeCandidate,
    EndpointCandidate,
    EndpointSource,
)
from expra_connect.identity import NodeId, NodeIdentity
from expra_connect.pairing.flow import NetworkPairing
from expra_connect.pairing.manager import IdentityConflict, PairingManager


class NetworkPairingTests(unittest.TestCase):
    def test_pairing_rejects_advertised_node_id_mismatch_before_route(self) -> None:
        identity = NodeIdentity.create(NodeId("local-node"))
        peer_id = NodeId("peer-node")
        candidate = DiscoveredNodeCandidate(
            stable_id="different-peer",
            hostname="peer.local",
            addresses=("192.168.1.20",),
            port=27321,
            service_name="peer._expra-peer._tcp.local.",
            app_version="0.6.0.0",
            protocol_version="1",
            platform="linux",
            connectable=True,
            compatible=True,
            last_seen=1.0,
            transport_fingerprint="peer-tls",
        )
        pairing = PairingManager(identity.node_id)
        network_pairing = NetworkPairing(
            identity=identity,
            transport_fingerprint="local-tls",
            pairing=pairing,
            candidates={peer_id.value: candidate},
            persist=lambda: True,
        )

        with (
            patch("expra_connect.pairing.flow.TLSRemoteTransport") as transport,
            patch(
                "expra_connect.pairing.flow.AuthenticatedNodeProvider.request_pairing"
            ) as request_pairing,
            self.assertRaises(IdentityConflict),
        ):
            network_pairing.pair(peer_id, permissions=frozenset({"read_state"}))

        transport.assert_not_called()
        request_pairing.assert_not_called()
        self.assertFalse(pairing.pending)

    def test_pairing_rejects_malformed_advertised_node_id_before_route(self) -> None:
        identity = NodeIdentity.create(NodeId("local-node"))
        peer_id = NodeId("peer-node")
        candidate = DiscoveredNodeCandidate(
            stable_id="local",
            hostname="peer.local",
            addresses=("192.168.1.20",),
            port=27321,
            service_name="peer._expra-peer._tcp.local.",
            app_version="0.6.0.0",
            protocol_version="1",
            platform="linux",
            connectable=True,
            compatible=True,
            last_seen=1.0,
            transport_fingerprint="peer-tls",
        )
        pairing = PairingManager(identity.node_id)
        network_pairing = NetworkPairing(
            identity=identity,
            transport_fingerprint="local-tls",
            pairing=pairing,
            candidates={peer_id.value: candidate},
            persist=lambda: True,
        )

        with (
            patch("expra_connect.pairing.flow.TLSRemoteTransport") as transport,
            patch(
                "expra_connect.pairing.flow.AuthenticatedNodeProvider.request_pairing"
            ) as request_pairing,
            self.assertRaises(IdentityConflict),
        ):
            network_pairing.pair(peer_id, permissions=frozenset({"read_state"}))

        transport.assert_not_called()
        request_pairing.assert_not_called()
        self.assertFalse(pairing.pending)

    def test_transport_failure_falls_back_to_another_discovered_endpoint(self) -> None:
        identity = NodeIdentity.create(NodeId("local-node"))
        peer_id = NodeId("peer-node")
        endpoints = (
            EndpointCandidate("192.168.1.20", 27321, source=EndpointSource.IPV4),
            EndpointCandidate("10.0.0.20", 27321, source=EndpointSource.VPN),
        )
        candidate = DiscoveredNodeCandidate(
            stable_id=peer_id.value,
            hostname="peer.local",
            addresses=tuple(endpoint.address for endpoint in endpoints),
            port=27321,
            service_name="peer._expra-peer._tcp.local.",
            app_version="0.6.0.0",
            protocol_version="1",
            platform="linux",
            connectable=True,
            compatible=True,
            last_seen=1.0,
            transport_fingerprint="peer-tls",
            endpoint_candidates=endpoints,
            pairing_port=27322,
        )
        pairing = PairingManager(identity.node_id)
        network_pairing = NetworkPairing(
            identity=identity,
            transport_fingerprint="local-tls",
            root_public_key=identity.root_public_key,
            pairing=pairing,
            candidates={peer_id.value: candidate},
            persist=lambda: True,
            on_route_attempt=lambda phase, endpoint, outcome, _error: (
                route_events.append((phase, endpoint.address, outcome))
            ),
        )
        attempts: list[str] = []
        ports: list[int] = []
        route_events: list[tuple[str, str, str]] = []

        def build_transport(address: str, _port: int, **_: object) -> object:
            attempts.append(address)
            ports.append(_port)
            if address == "192.168.1.20":
                raise TimeoutError("route timed out")
            return object()

        response = {
            "transaction_id": "remote-transaction",
            "caller_node_id": identity.node_id.value,
            "identity_fingerprint": "local-identity",
            "transport_fingerprint": "peer-tls",
            "root_public_key": identity.root_public_key,
            "transport_generation": 1,
            "transport_proof": "proof",
            "secret": "shared-secret",
            "permissions": ["read_state"],
            "expires_at": 9999999999.0,
        }

        with (
            patch(
                "expra_connect.pairing.flow.TLSRemoteTransport",
                side_effect=build_transport,
            ),
            patch(
                "expra_connect.pairing.flow.AuthenticatedNodeProvider.request_pairing",
                return_value=response,
            ),
            patch(
                "expra_connect.pairing.flow.AuthenticatedNodeProvider.confirm_pairing",
                return_value=True,
            ),
        ):
            network_pairing.pair(peer_id, permissions=frozenset({"read_state"}))

        self.assertEqual(attempts, ["192.168.1.20", "10.0.0.20"])
        self.assertEqual(ports, [27322, 27322])
        self.assertEqual(
            route_events,
            [
                ("pairing", "192.168.1.20", "started"),
                ("pairing", "192.168.1.20", "failed"),
                ("pairing", "10.0.0.20", "started"),
                ("pairing", "10.0.0.20", "succeeded"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
