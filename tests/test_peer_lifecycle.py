"""Directional Pair lifecycle, explicit repair, and fail-closed boundaries."""

import json
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest.mock import patch

from expra_connect import __version__
from expra_connect.data.permissions import NodePermission
from expra_connect.discovery.models import DiscoveredNodeCandidate
from expra_connect.identity import NodeId, NodeIdentity, node_identity_fingerprint
from expra_connect.nodes.registry import TrustState
from expra_connect.pairing.manager import (
    IdentityConflict,
    PairingConflict,
    PeerGrant,
    RelationshipState,
    RepairNotRequired,
    RepairRequired,
)
from expra_connect.pairing.models import PairingTransaction
from expra_connect.remote.provider import AuthenticatedNodeProvider
from expra_connect.remote.wire_protocol import (
    PairingRequest,
    RemoteProtocolError,
    RemoteTransportError,
)
from expra_connect.runtime import ConnectConfig, ConnectRuntime


def _candidate(target: ConnectRuntime) -> DiscoveredNodeCandidate:
    identity = target.identity
    generations = target.transport_generations
    status = target.status
    assert identity is not None
    assert generations is not None
    assert status.bound_port is not None
    assert status.pairing_bound_port is not None
    assert status.tls_fingerprint is not None
    return DiscoveredNodeCandidate(
        stable_id=identity.node_id.value,
        hostname="127.0.0.1",
        addresses=("127.0.0.1",),
        port=status.bound_port,
        pairing_port=status.pairing_bound_port,
        service_name="_expra-peer._tcp.local.",
        app_version=__version__,
        protocol_version="1",
        platform="linux",
        connectable=True,
        compatible=True,
        last_seen=time.time(),
        identity_fingerprint=node_identity_fingerprint(identity.node_id),
        transport_fingerprint=status.tls_fingerprint,
        root_public_key=identity.root_public_key,
        transport_generation=generations.current.generation,
        transport_proof=generations.current.proof,
    )


class _Pair:
    def __init__(self, directory: str) -> None:
        self.count = 0

        def approve(request: object) -> bool:
            self.count += 1
            return True

        self.first = ConnectRuntime(
            ConnectConfig(
                profile_dir=Path(directory) / "first",
                discovery_enabled=False,
                preferred_port=0,
                on_pairing_request=lambda _request: True,
            )
        )
        self.second = ConnectRuntime(
            ConnectConfig(
                profile_dir=Path(directory) / "second",
                discovery_enabled=False,
                preferred_port=0,
                on_pairing_request=approve,
            )
        )
        self.first.start()
        self.second.start()
        assert self.first.identity is not None
        assert self.second.identity is not None
        self.first_id = self.first.identity.node_id
        self.peer = self.second.identity.node_id

    def observe(self) -> None:
        self.first._peers[self.peer.value] = _candidate(self.second)

    def close(self) -> None:
        self.first.shutdown()
        self.second.shutdown()


class PeerLifecycleTests(unittest.TestCase):
    def test_already_paired_pair_does_not_rotate_the_secret(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            nodes = _Pair(directory)
            try:
                nodes.observe()
                first_trusted = nodes.first.pair_peer(nodes.peer)
                assert nodes.first.pairing is not None
                assert nodes.second.pairing is not None
                old = nodes.first.pairing.trusted[nodes.peer].secret
                callback_count = nodes.count

                again = nodes.first.pair_peer(nodes.peer)

                self.assertEqual(again.secret, old)
                self.assertEqual(nodes.first.pairing.trusted[nodes.peer].secret, old)
                self.assertFalse(nodes.first.pairing.pending)
                self.assertEqual(nodes.count, callback_count)
                self.assertEqual(
                    nodes.second.pairing.grants[nodes.first_id].secret,
                    old,
                )
                self.assertEqual(first_trusted.secret, old)
            finally:
                nodes.close()

    def test_inbound_only_grant_does_not_block_outbound_pair(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            nodes = _Pair(directory)
            try:
                nodes.observe()
                nodes.first.pair_peer(nodes.peer)
                assert nodes.second.pairing is not None
                assert nodes.first.pairing is not None
                # Second has an inbound grant only; it may still pair outbound.
                self.assertIn(nodes.first_id, nodes.second.pairing.grants)
                self.assertNotIn(nodes.first_id, nodes.second.pairing.trusted)
                nodes.second._peers[nodes.first_id.value] = _candidate(nodes.first)

                nodes.second.pair_peer(nodes.first_id)

                self.assertIn(nodes.first_id, nodes.second.pairing.trusted)
                self.assertIn(nodes.peer, nodes.first.pairing.grants)
                self.assertIs(
                    nodes.second.peer_relationship(nodes.first_id),
                    RelationshipState.BIDIRECTIONAL,
                )
            finally:
                nodes.close()

    def test_repair_replaces_broken_credentials_for_the_same_root(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            nodes = _Pair(directory)
            try:
                nodes.observe()
                nodes.first.pair_peer(nodes.peer)
                assert nodes.first.pairing is not None
                assert nodes.second.pairing is not None
                old = nodes.first.pairing.trusted[nodes.peer].secret
                old_root = nodes.first.pairing.trusted[nodes.peer].root_public_key
                # Controlled fixture: the target lost the caller's grant and the
                # caller observed an authentication failure.
                nodes.second.pairing.revoke_grant(nodes.first_id)
                nodes.first.pairing.mark_auth_failure(nodes.peer)

                self.assertIs(
                    nodes.first.peer_relationship(nodes.peer),
                    RelationshipState.REPAIR_REQUIRED,
                )
                with self.assertRaises(RepairRequired):
                    nodes.first.pair_peer(nodes.peer)

                repaired = nodes.first.repair_peer(nodes.peer)

                self.assertNotEqual(repaired.secret, old)
                self.assertEqual(
                    nodes.first.pairing.trusted[nodes.peer].root_public_key, old_root
                )
                self.assertEqual(
                    nodes.second.pairing.grants[nodes.first_id].secret,
                    repaired.secret,
                )
                self.assertIs(
                    nodes.first.peer_relationship(nodes.peer),
                    RelationshipState.OUTBOUND_TRUSTED,
                )
                provider = nodes.first.connect_peer(nodes.peer)
                self.assertEqual(provider.hello()["node_id"], nodes.peer.value)
            finally:
                nodes.close()

    def test_repair_cancellation_preserves_the_old_trust(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            nodes = _Pair(directory)
            try:
                nodes.observe()
                nodes.first.pair_peer(nodes.peer)
                assert nodes.first.pairing is not None
                assert nodes.second.pairing is not None
                old = nodes.first.pairing.trusted[nodes.peer].secret
                nodes.second.pairing.revoke_grant(nodes.first_id)
                nodes.first.pairing.mark_auth_failure(nodes.peer)
                cancelled = threading.Event()
                cancelled.set()

                with self.assertRaises(RuntimeError):
                    nodes.first.repair_peer(nodes.peer, cancel_event=cancelled)

                self.assertEqual(nodes.first.pairing.trusted[nodes.peer].secret, old)
                self.assertFalse(nodes.first.pairing.pending)
            finally:
                nodes.close()

    def test_repair_is_rejected_when_not_required(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            nodes = _Pair(directory)
            try:
                nodes.observe()
                nodes.first.pair_peer(nodes.peer)
                with self.assertRaises(RepairNotRequired):
                    nodes.first.repair_peer(nodes.peer)
            finally:
                nodes.close()

    def test_repair_preserves_the_unrelated_reverse_direction(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            nodes = _Pair(directory)
            try:
                nodes.observe()
                nodes.first.pair_peer(nodes.peer)
                assert nodes.first.pairing is not None
                assert nodes.second.pairing is not None
                reverse_grant = PeerGrant(
                    nodes.peer, "b" * 64, frozenset({"read_state"})
                )
                nodes.first.pairing.grants[nodes.peer] = reverse_grant
                nodes.second.pairing.revoke_grant(nodes.first_id)
                nodes.first.pairing.mark_auth_failure(nodes.peer)

                nodes.first.repair_peer(nodes.peer)

                self.assertEqual(
                    nodes.first.pairing.grants[nodes.peer].secret, reverse_grant.secret
                )
            finally:
                nodes.close()

    def test_repair_persistence_failure_keeps_the_old_trust(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            nodes = _Pair(directory)
            try:
                nodes.observe()
                nodes.first.pair_peer(nodes.peer)
                assert nodes.first.pairing is not None
                assert nodes.second.pairing is not None
                old = nodes.first.pairing.trusted[nodes.peer].secret
                nodes.second.pairing.revoke_grant(nodes.first_id)
                nodes.first.pairing.mark_auth_failure(nodes.peer)
                assert nodes.first._network_pairing is not None

                with (
                    patch.object(
                        nodes.first._network_pairing, "_persist", return_value=False
                    ),
                    self.assertRaises(RuntimeError),
                ):
                    nodes.first.repair_peer(nodes.peer)

                self.assertEqual(nodes.first.pairing.trusted[nodes.peer].secret, old)
                self.assertNotIn(nodes.first_id, nodes.second.pairing.grants)
            finally:
                nodes.close()

    def test_identity_conflict_denies_pair_and_repair(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            nodes = _Pair(directory)
            try:
                nodes.observe()
                nodes.first.pair_peer(nodes.peer)
                assert nodes.first.pairing is not None
                assert nodes.second.identity is not None
                old = nodes.first.pairing.trusted[nodes.peer].secret
                impostor = NodeIdentity.create(nodes.peer)
                rogue = replace(
                    _candidate(nodes.second),
                    root_public_key=impostor.root_public_key,
                    transport_fingerprint="rogue-tls",
                    transport_generation=1,
                    transport_proof=impostor.sign_transport_proof(1, "rogue-tls"),
                )
                nodes.first._peers[nodes.peer.value] = rogue

                with self.assertRaises(IdentityConflict):
                    nodes.first.pair_peer(nodes.peer)
                with self.assertRaises(IdentityConflict):
                    nodes.first.repair_peer(nodes.peer)

                self.assertEqual(nodes.first.pairing.trusted[nodes.peer].secret, old)
                self.assertEqual(
                    nodes.first.pairing.trusted[nodes.peer].root_public_key,
                    nodes.second.identity.root_public_key,
                )
            finally:
                nodes.close()

    def test_revoke_then_fresh_pair_is_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            nodes = _Pair(directory)
            try:
                nodes.observe()
                nodes.first.pair_peer(nodes.peer)
                # Revoke the relationship on both nodes as the host would.
                nodes.first.revoke_peer(nodes.peer)
                nodes.second.revoke_peer(nodes.first_id)
                assert nodes.first.pairing is not None
                self.assertNotIn(nodes.peer, nodes.first.pairing.trusted)

                nodes.observe()
                nodes.first.pair_peer(nodes.peer)

                self.assertIn(nodes.peer, nodes.first.pairing.trusted)
                assert nodes.second.pairing is not None
                self.assertIn(nodes.first_id, nodes.second.pairing.grants)
            finally:
                nodes.close()

    def test_reconnect_never_pairs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            nodes = _Pair(directory)
            try:
                nodes.observe()
                nodes.first.pair_peer(nodes.peer)
                assert nodes.first.pairing is not None
                nodes.first.connect_peer(nodes.peer)
                callback_count = nodes.count
                nodes.first.disconnect_peer(nodes.peer)

                nodes.first.reconnect_peer(nodes.peer)

                self.assertEqual(nodes.count, callback_count)
                self.assertFalse(nodes.first.pairing.pending)
            finally:
                nodes.close()

    def test_fresh_pair_after_revoke_restores_registry_trust(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            nodes = _Pair(directory)
            try:
                nodes.observe()
                nodes.first.pair_peer(nodes.peer)
                nodes.first.connect_peer(nodes.peer)
                registry = nodes.first.registry
                assert registry is not None
                before = registry.record(nodes.peer)
                assert before is not None
                self.assertEqual(before.trust, TrustState.AUTHORIZED)

                nodes.first.revoke_peer(nodes.peer)
                nodes.second.revoke_peer(nodes.first_id)
                revoked = registry.record(nodes.peer)
                assert revoked is not None
                self.assertEqual(revoked.trust, TrustState.REVOKED)

                nodes.observe()
                nodes.first.pair_peer(nodes.peer)

                restored = registry.record(nodes.peer)
                assert restored is not None
                self.assertEqual(restored.trust, TrustState.AUTHORIZED)
                nodes.first.connect_peer(nodes.peer)
                after = registry.record(nodes.peer)
                assert after is not None
                self.assertEqual(after.trust, TrustState.AUTHORIZED)
            finally:
                nodes.close()

    def test_successful_repair_clears_a_revoked_registry_tombstone(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            nodes = _Pair(directory)
            try:
                nodes.observe()
                nodes.first.pair_peer(nodes.peer)
                assert nodes.first.pairing is not None
                assert nodes.second.pairing is not None
                nodes.second.pairing.revoke_grant(nodes.first_id)
                nodes.first.pairing.mark_auth_failure(nodes.peer)
                registry = nodes.first.registry
                assert registry is not None
                registry.observe(nodes.peer, frozenset())
                registry.revoke(nodes.peer)

                nodes.first.repair_peer(nodes.peer)

                record = registry.record(nodes.peer)
                assert record is not None
                self.assertIs(record.trust, TrustState.AUTHORIZED)
            finally:
                nodes.close()

    def test_incompatible_candidate_cannot_pair(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            nodes = _Pair(directory)
            try:
                nodes.observe()
                nodes.first._peers[nodes.peer.value] = replace(
                    _candidate(nodes.second), compatible=False
                )

                with self.assertRaises(ConnectionError):
                    nodes.first.pair_peer(nodes.peer)

                assert nodes.first.pairing is not None
                self.assertNotIn(nodes.peer, nodes.first.pairing.trusted)
                self.assertFalse(nodes.first.pairing.pending)
            finally:
                nodes.close()

    def test_lost_confirm_rolls_back_without_silent_success(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            nodes = _Pair(directory)
            try:
                nodes.observe()
                with (
                    patch.object(
                        AuthenticatedNodeProvider,
                        "confirm_pairing",
                        side_effect=RemoteTransportError("confirm response lost"),
                    ),
                    self.assertRaises(RemoteTransportError),
                ):
                    nodes.first.pair_peer(nodes.peer)

                assert nodes.first.pairing is not None
                assert nodes.second.pairing is not None
                self.assertNotIn(nodes.peer, nodes.first.pairing.trusted)
                self.assertFalse(nodes.first.pairing.pending)
                self.assertNotIn(nodes.first_id, nodes.second.pairing.grants)
                self.assertFalse(
                    any(
                        p.peer_id == nodes.first_id
                        for p in nodes.second.pairing.pending.values()
                    )
                )
            finally:
                nodes.close()

    def test_cancellation_after_local_persist_rolls_back(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            nodes = _Pair(directory)
            try:
                nodes.observe()
                assert nodes.first._network_pairing is not None
                real_persist = nodes.first._network_pairing._persist
                cancelled = threading.Event()

                def persist_then_cancel() -> bool:
                    result = real_persist()
                    cancelled.set()
                    return result

                with (
                    patch.object(
                        nodes.first._network_pairing,
                        "_persist",
                        side_effect=persist_then_cancel,
                    ),
                    self.assertRaises(RuntimeError),
                ):
                    nodes.first.pair_peer(nodes.peer, cancel_event=cancelled)

                assert nodes.first.pairing is not None
                assert nodes.second.pairing is not None
                self.assertNotIn(nodes.peer, nodes.first.pairing.trusted)
                self.assertFalse(nodes.first.pairing.pending)
                self.assertNotIn(nodes.first_id, nodes.second.pairing.grants)
                self.assertFalse(
                    any(
                        p.peer_id == nodes.first_id
                        for p in nodes.second.pairing.pending.values()
                    )
                )
            finally:
                nodes.close()

    def test_revoke_during_confirm_prevents_activation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            nodes = _Pair(directory)
            try:
                nodes.observe()
                real_confirm = AuthenticatedNodeProvider.confirm_pairing

                def revoke_then_confirm(
                    transaction: object, cancel_event: object = None
                ) -> bool:
                    nodes.second.revoke_peer(nodes.first_id)
                    return real_confirm(transaction, cancel_event=cancel_event)  # type: ignore[arg-type]

                with (
                    patch.object(
                        AuthenticatedNodeProvider,
                        "confirm_pairing",
                        new=revoke_then_confirm,
                    ),
                    self.assertRaises(PermissionError),
                ):
                    nodes.first.pair_peer(nodes.peer)

                assert nodes.first.pairing is not None
                assert nodes.second.pairing is not None
                self.assertNotIn(nodes.peer, nodes.first.pairing.trusted)
                self.assertFalse(nodes.first.pairing.pending)
                self.assertNotIn(nodes.first_id, nodes.second.pairing.grants)
                self.assertFalse(nodes.second.pairing.pending)
            finally:
                nodes.close()

    def test_local_revoke_during_confirm_does_not_restore_outbound_trust(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            nodes = _Pair(directory)
            try:
                nodes.observe()
                registry = nodes.first.registry
                assert registry is not None
                registry.observe(nodes.peer, frozenset())
                entered_confirm = threading.Event()
                release_confirm = threading.Event()
                revoke_done = threading.Event()
                pair_errors: list[Exception] = []
                revoke_errors: list[Exception] = []
                real_confirm = AuthenticatedNodeProvider.confirm_pairing

                def pair_peer() -> None:
                    try:
                        nodes.first.pair_peer(nodes.peer)
                    except Exception as error:  # noqa: BLE001 - report thread failures.
                        pair_errors.append(error)

                def revoke_peer() -> None:
                    try:
                        nodes.first.revoke_peer(nodes.peer)
                    except Exception as error:  # noqa: BLE001 - report thread failures.
                        revoke_errors.append(error)
                    finally:
                        revoke_done.set()

                def paused_confirm(
                    transaction: PairingTransaction,
                    cancel_event: threading.Event | None = None,
                ) -> bool:
                    entered_confirm.set()
                    if not release_confirm.wait(2.0):
                        raise TimeoutError("test did not release confirm")
                    return real_confirm(transaction, cancel_event=cancel_event)

                with patch.object(
                    AuthenticatedNodeProvider,
                    "confirm_pairing",
                    new=paused_confirm,
                ):
                    pair_thread = threading.Thread(target=pair_peer)
                    revoke_thread = threading.Thread(target=revoke_peer)
                    try:
                        pair_thread.start()
                        self.assertTrue(
                            entered_confirm.wait(1.0),
                            f"pair did not reach confirm: {pair_errors!r}",
                        )
                        revoke_thread.start()
                        self.assertTrue(
                            revoke_done.wait(1.0),
                            "local revoke blocked during pairing network I/O",
                        )
                    finally:
                        release_confirm.set()
                        if pair_thread.ident is not None:
                            pair_thread.join(2.0)
                        if revoke_thread.ident is not None:
                            revoke_thread.join(2.0)

                self.assertFalse(pair_thread.is_alive())
                self.assertFalse(revoke_thread.is_alive())
                self.assertEqual(revoke_errors, [])
                self.assertEqual(len(pair_errors), 1)
                self.assertIsInstance(pair_errors[0], PairingConflict)
                assert nodes.first.pairing is not None
                self.assertIsNone(nodes.first.pairing.get_trusted(nodes.peer))
                record = registry.record(nodes.peer)
                assert record is not None
                self.assertIs(record.trust, TrustState.REVOKED)
            finally:
                nodes.close()

    def test_local_revoke_during_failed_repair_does_not_restore_outbound_trust(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            nodes = _Pair(directory)
            try:
                nodes.observe()
                nodes.first.pair_peer(nodes.peer)
                assert nodes.first.pairing is not None
                assert nodes.second.pairing is not None
                nodes.second.pairing.revoke_grant(nodes.first_id)
                nodes.first.pairing.mark_auth_failure(nodes.peer)
                registry = nodes.first.registry
                assert registry is not None
                registry.observe(nodes.peer, frozenset())
                entered_confirm = threading.Event()
                release_confirm = threading.Event()
                revoke_done = threading.Event()
                repair_errors: list[Exception] = []
                revoke_errors: list[Exception] = []

                def repair_peer() -> None:
                    try:
                        nodes.first.repair_peer(nodes.peer)
                    except Exception as error:  # noqa: BLE001 - report thread failures.
                        repair_errors.append(error)

                def revoke_peer() -> None:
                    try:
                        nodes.first.revoke_peer(nodes.peer)
                    except Exception as error:  # noqa: BLE001 - report thread failures.
                        revoke_errors.append(error)
                    finally:
                        revoke_done.set()

                def paused_confirm(
                    _transaction: PairingTransaction,
                    cancel_event: threading.Event | None = None,
                ) -> bool:
                    _ = cancel_event
                    entered_confirm.set()
                    if not release_confirm.wait(2.0):
                        raise TimeoutError("test did not release failed confirm")
                    return False

                with patch.object(
                    AuthenticatedNodeProvider,
                    "confirm_pairing",
                    new=paused_confirm,
                ):
                    repair_thread = threading.Thread(target=repair_peer)
                    revoke_thread = threading.Thread(target=revoke_peer)
                    try:
                        repair_thread.start()
                        self.assertTrue(
                            entered_confirm.wait(1.0),
                            f"repair did not reach confirm: {repair_errors!r}",
                        )
                        revoke_thread.start()
                        self.assertTrue(
                            revoke_done.wait(1.0),
                            "local revoke blocked during repair network I/O",
                        )
                    finally:
                        release_confirm.set()
                        if repair_thread.ident is not None:
                            repair_thread.join(2.0)
                        if revoke_thread.ident is not None:
                            revoke_thread.join(2.0)

                self.assertFalse(repair_thread.is_alive())
                self.assertFalse(revoke_thread.is_alive())
                self.assertEqual(revoke_errors, [])
                self.assertEqual(len(repair_errors), 1)
                assert nodes.first.pairing is not None
                self.assertIsNone(nodes.first.pairing.get_trusted(nodes.peer))
                record = registry.record(nodes.peer)
                assert record is not None
                self.assertIs(record.trust, TrustState.REVOKED)
            finally:
                nodes.close()

    def test_pairing_diagnostics_are_secret_free_and_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            nodes = _Pair(directory)
            try:
                nodes.observe()
                self.assertEqual(
                    nodes.first.pairing_diagnostics(nodes.peer)["identity"][
                        "transport_continuity"
                    ],
                    "no_stored_trust",
                )
                nodes.first.pair_peer(nodes.peer)
                assert nodes.first.pairing is not None
                secret = nodes.first.pairing.trusted[nodes.peer].secret

                self.assertEqual(
                    nodes.first.pairing_diagnostics(nodes.peer)["identity"][
                        "transport_continuity"
                    ],
                    "same_generation",
                )
                assert nodes.second.identity is not None
                current = nodes.first._peers[nodes.peer.value]
                nodes.first._peers[nodes.peer.value] = replace(
                    current,
                    transport_fingerprint="next-tls",
                    transport_generation=2,
                    transport_proof=nodes.second.identity.sign_transport_proof(
                        2, "next-tls"
                    ),
                )
                self.assertEqual(
                    nodes.first.pairing_diagnostics(nodes.peer)["identity"][
                        "transport_continuity"
                    ],
                    "rotation_proven",
                )
                nodes.first._peers[nodes.peer.value] = replace(
                    nodes.first._peers[nodes.peer.value],
                    transport_fingerprint="unproven-tls",
                    transport_generation=3,
                    transport_proof="not-a-proof",
                )
                self.assertEqual(
                    nodes.first.pairing_diagnostics(nodes.peer)["identity"][
                        "transport_continuity"
                    ],
                    "unproven",
                )
                nodes.first._peers.pop(nodes.peer.value)
                self.assertEqual(
                    nodes.first.pairing_diagnostics(nodes.peer)["identity"][
                        "transport_continuity"
                    ],
                    "no_candidate",
                )

                first = nodes.first.pairing_diagnostics(nodes.peer)
                second = nodes.first.pairing_diagnostics(nodes.peer)

                self.assertEqual(first, second)
                serialized = json.dumps(first, sort_keys=True)
                self.assertNotIn(secret, serialized)
                self.assertEqual(first["relationship"], "outbound_trusted")
                self.assertTrue(first["outbound"]["trusted"])
                self.assertFalse(first["inbound"]["granted"])
                self.assertIsNotNone(first["identity"]["known_root_fingerprint"])
            finally:
                nodes.close()


class TargetPairRequestTests(unittest.TestCase):
    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.runtime = ConnectRuntime(
            ConnectConfig(
                profile_dir=Path(self._directory.name),
                discovery_enabled=False,
                preferred_port=0,
                on_pairing_request=lambda _request: True,
            )
        )
        self.runtime.start()
        self.caller = NodeIdentity.create(NodeId("caller-node"))
        assert self.runtime.pairing is not None
        self.runtime.pairing.grants[self.caller.node_id] = PeerGrant(
            self.caller.node_id,
            "a" * 64,
            frozenset({"read_state"}),
            root_public_key=self.caller.root_public_key,
            transport_fingerprint="caller-tls",
            transport_generation=1,
        )

    def tearDown(self) -> None:
        self.runtime.shutdown()
        self._directory.cleanup()

    def _request(
        self,
        intent: str,
        *,
        root: str | None = None,
        proof: str | None = None,
        secret: str = "b" * 64,
    ) -> PairingRequest:
        return PairingRequest(
            caller_node_id=self.caller.node_id,
            identity_fingerprint=node_identity_fingerprint(self.caller.node_id),
            transport_fingerprint="caller-tls",
            proposed_secret=secret,
            permissions=frozenset({NodePermission.READ_STATE}),
            root_public_key=root or self.caller.root_public_key,
            transport_generation=1,
            transport_proof=proof or self.caller.sign_transport_proof(1, "caller-tls"),
            intent=intent,
        )

    def test_existing_grant_returns_already_paired_for_plain_pair(self) -> None:
        response = self.runtime._handle_pairing_request(self._request("pair"))
        self.assertFalse(response["approved"])
        self.assertEqual(response["outcome"], "already_paired")

    def test_existing_grant_permits_explicit_repair(self) -> None:
        response = self.runtime._handle_pairing_request(self._request("repair"))
        self.assertTrue(response["approved"])
        assert self.runtime.pairing is not None
        pending = self.runtime.pairing.pending[response["transaction_id"]]
        self.assertEqual(pending.intent, "repair")
        self.assertEqual(pending.direction, "inbound")

    def test_conflicting_or_unproven_root_is_an_identity_conflict(self) -> None:
        impostor = NodeIdentity.create(self.caller.node_id)
        conflicting = self.runtime._handle_pairing_request(
            self._request(
                "repair",
                root=impostor.root_public_key,
                proof=impostor.sign_transport_proof(1, "caller-tls"),
            )
        )
        self.assertEqual(conflicting["outcome"], "identity_conflict")
        malformed = self.runtime._handle_pairing_request(
            self._request("repair", proof="not-a-proof")
        )
        self.assertEqual(malformed["outcome"], "identity_conflict")

    def test_duplicate_repair_is_an_exact_replay_or_already_pending(self) -> None:
        first = self.runtime._handle_pairing_request(self._request("repair"))
        replay = self.runtime._handle_pairing_request(
            self._request("repair", secret=first["secret"])
        )
        self.assertEqual(replay["transaction_id"], first["transaction_id"])
        competing = self.runtime._handle_pairing_request(
            self._request("repair", secret="c" * 64)
        )
        self.assertEqual(competing["outcome"], "already_pending")

    def test_unknown_intent_is_rejected_by_the_protocol(self) -> None:
        with self.assertRaises(RemoteProtocolError):
            self._request("upgrade")

    def test_approval_callback_exception_fails_closed_without_escaping(self) -> None:
        assert self.runtime.pairing is not None
        self.runtime.pairing.grants.clear()

        def explode(_request: PairingRequest) -> bool:
            raise RuntimeError("callback failed")

        self.runtime.config = replace(self.runtime.config, on_pairing_request=explode)
        response = self.runtime._handle_pairing_request(self._request("pair"))
        self.assertFalse(response["approved"])
        self.assertEqual(response["outcome"], "denied")

    def test_revoke_during_inbound_request_callback_does_not_create_pending_pairing(
        self,
    ) -> None:
        callback_entered = threading.Event()
        release_callback = threading.Event()

        def approve(_request: PairingRequest) -> bool:
            callback_entered.set()
            if not release_callback.wait(2.0):
                raise TimeoutError("test did not release pairing callback")
            return True

        self.runtime.config = replace(self.runtime.config, on_pairing_request=approve)
        assert self.runtime.pairing is not None
        self.runtime.pairing.grants.clear()
        request = self._request("pair", secret="c" * 64)
        responses: list[dict[str, object]] = []
        errors: list[Exception] = []

        def handle_request() -> None:
            try:
                responses.append(self.runtime._handle_pairing_request(request))
            except Exception as error:  # noqa: BLE001 - report thread failures.
                errors.append(error)

        thread = threading.Thread(target=handle_request)
        try:
            thread.start()
            self.assertTrue(callback_entered.wait(1.0))
            self.runtime.revoke_peer(self.caller.node_id)
        finally:
            release_callback.set()
            if thread.ident is not None:
                thread.join(2.0)

        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(responses), 1)
        self.assertFalse(responses[0]["approved"])
        assert self.runtime.pairing is not None
        self.assertIsNone(self.runtime.pairing.find_pending_for(self.caller.node_id))
        self.assertFalse(self.runtime._pending_permissions)
        assert self.runtime.pairing is not None
        self.assertFalse(self.runtime.pairing.pending)

    def test_approval_callback_must_return_true_not_merely_truthy(self) -> None:
        for value in (1, "yes", object()):
            with self.subTest(value=value):
                assert self.runtime.pairing is not None
                self.runtime.pairing.grants.clear()

                def callback(_request: PairingRequest, _value: object = value) -> bool:
                    return cast(bool, _value)

                self.runtime.config = replace(
                    self.runtime.config,
                    on_pairing_request=callback,
                )
                response = self.runtime._handle_pairing_request(self._request("pair"))
                self.assertFalse(response["approved"])
                self.assertEqual(response["outcome"], "denied")

    def test_self_targeted_pairing_request_is_refused(self) -> None:
        assert self.runtime.identity is not None
        local_id = self.runtime.identity.node_id
        local_identity = NodeIdentity.create(local_id)
        request = PairingRequest(
            caller_node_id=local_id,
            identity_fingerprint=node_identity_fingerprint(local_id),
            transport_fingerprint="caller-tls",
            proposed_secret="b" * 64,
            permissions=frozenset({NodePermission.READ_STATE}),
            root_public_key=local_identity.root_public_key,
            transport_generation=1,
            transport_proof=local_identity.sign_transport_proof(1, "caller-tls"),
            intent="pair",
        )
        response = self.runtime._handle_pairing_request(request)
        self.assertFalse(response["approved"])
        self.assertEqual(response["outcome"], "denied")
        assert self.runtime.pairing is not None
        self.assertFalse(self.runtime.pairing.pending)

    def test_replay_does_not_echo_unverified_request_material(self) -> None:
        assert self.runtime.pairing is not None
        self.runtime.pairing.grants.clear()
        first = self.runtime._handle_pairing_request(self._request("pair"))
        assert self.runtime.pairing is not None
        pending = self.runtime.pairing.pending[first["transaction_id"]]
        impostor = NodeIdentity.create(self.caller.node_id)
        replay = self.runtime._handle_pairing_request(
            self._request(
                "pair",
                secret=first["secret"],
                root=impostor.root_public_key,
                proof=impostor.sign_transport_proof(1, "caller-tls"),
            )
        )
        self.assertTrue(replay["approved"])
        self.assertEqual(replay["root_public_key"], pending.root_public_key)
        self.assertEqual(replay["transport_proof"], pending.transport_proof)

    def test_concurrent_requests_create_at_most_one_inbound_pending(self) -> None:
        assert self.runtime.pairing is not None
        self.runtime.pairing.grants.clear()
        barrier = threading.Barrier(8)
        responses = []

        def worker(index: int) -> None:
            barrier.wait()
            responses.append(
                self.runtime._handle_pairing_request(
                    self._request("pair", secret=f"{index:064x}")
                )
            )

        threads = [threading.Thread(target=worker, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert self.runtime.pairing is not None
        self.assertEqual(sum(1 for item in responses if item["approved"]), 1)
        self.assertEqual(len(self.runtime.pairing.pending), 1)
        self.assertEqual(len(self.runtime._pending_permissions), 1)

    def test_inbound_pairing_serializes_callback_and_pending_commit(self) -> None:
        assert self.runtime.pairing is not None
        self.runtime.pairing.grants.clear()
        first_callback_entered = threading.Event()
        release_first_callback = threading.Event()
        second_callback_entered = threading.Event()
        second_request_started = threading.Event()
        callback_lock = threading.Lock()
        callback_count = 0

        def approve(_request: PairingRequest) -> bool:
            nonlocal callback_count
            with callback_lock:
                callback_count += 1
                callback_number = callback_count
            if callback_number == 1:
                first_callback_entered.set()
                if not release_first_callback.wait(2.0):
                    return False
            else:
                second_callback_entered.set()
            return True

        self.runtime.config = replace(self.runtime.config, on_pairing_request=approve)
        responses = []
        errors = []

        def handle(secret: str) -> None:
            try:
                responses.append(
                    self.runtime._handle_pairing_request(
                        self._request("pair", secret=secret)
                    )
                )
            except BaseException as error:  # noqa: BLE001 - captured for assertion
                errors.append(error)

        def handle_second() -> None:
            second_request_started.set()
            handle("c" * 64)

        first = threading.Thread(target=handle, args=("b" * 64,))
        second = threading.Thread(target=handle_second)
        first.start()
        self.assertTrue(first_callback_entered.wait(1.0))
        second.start()
        try:
            self.assertTrue(second_request_started.wait(1.0))
            self.assertFalse(second_callback_entered.wait(0.1))
        finally:
            release_first_callback.set()
            first.join(2.0)
            second.join(2.0)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(callback_count, 1)
        self.assertEqual(sum(1 for response in responses if response["approved"]), 1)
        assert self.runtime.pairing is not None
        self.assertEqual(len(self.runtime.pairing.pending), 1)
        self.assertEqual(len(self.runtime._pending_permissions), 1)


class TransportRotationTests(unittest.TestCase):
    def test_rotation_never_requires_pair_or_repair(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            nodes = _Pair(directory)
            try:
                nodes.observe()
                nodes.first.pair_peer(nodes.peer)
                assert nodes.first.pairing is not None
                old = nodes.first.pairing.trusted[nodes.peer].secret

                nodes.second.rotate_transport()
                nodes.observe()

                self.assertIsNot(
                    nodes.first.peer_relationship(nodes.peer),
                    RelationshipState.REPAIR_REQUIRED,
                )
                # A subsequent pair reports already-paired without rotating.
                self.assertEqual(nodes.first.pair_peer(nodes.peer).secret, old)
                nodes.first.reconnect_peer(nodes.peer)
                self.assertEqual(nodes.first.pairing.trusted[nodes.peer].secret, old)
            finally:
                nodes.close()


if __name__ == "__main__":
    unittest.main()
