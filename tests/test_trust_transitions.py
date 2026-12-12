import unittest

from expra_connect.identity import NodeId
from expra_connect.runtime.trust_transitions import TrustTransitionCoordinator


class TrustTransitionCoordinatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.transitions = TrustTransitionCoordinator()

    def test_revoke_fences_only_active_operations_for_the_same_peer(self) -> None:
        first_peer = NodeId("first-peer")
        second_peer = NodeId("second-peer")

        with (
            self.transitions.operation(first_peer) as first_revision,
            self.transitions.operation(second_peer) as second_revision,
            self.transitions.local(),
        ):
            self.transitions.invalidate(first_peer)
            self.assertFalse(self.transitions.is_current(first_peer, first_revision))
            self.assertTrue(self.transitions.is_current(second_peer, second_revision))

    def test_revision_metadata_is_released_after_operations_finish(self) -> None:
        peer_id = NodeId("temporary-peer")

        with self.transitions.operation(peer_id) as revision:
            with self.transitions.local():
                self.transitions.invalidate(peer_id)
            self.assertFalse(self.transitions.is_current(peer_id, revision))

        with self.transitions.operation(peer_id) as next_revision:
            self.assertEqual(next_revision, 0)
            self.assertTrue(self.transitions.is_current(peer_id, next_revision))

    def test_local_transition_lock_is_reentrant(self) -> None:
        peer_id = NodeId("nested-peer")

        with (
            self.transitions.local(),
            self.transitions.local(),
            self.transitions.operation(peer_id) as revision,
        ):
            self.assertEqual(revision, 0)


if __name__ == "__main__":
    unittest.main()
