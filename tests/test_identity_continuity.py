import unittest

from expra_connect.identity import NodeId, NodeIdentity
from expra_connect.identity.continuity import (
    ContinuityDecision,
    ContinuityStatus,
    evaluate_identity_continuity,
)


class IdentityContinuityTests(unittest.TestCase):
    def test_decision_matrix_for_identity_and_transport_claims(self) -> None:
        identity = NodeIdentity.create(NodeId("peer-b"))
        other_identity = NodeIdentity.create(NodeId("peer-c"))

        def evaluate(
            *,
            stored_root_public_key: str | None = identity.root_public_key,
            stored_transport_fingerprint: str | None = "tls-old",
            stored_transport_generation: int | None = 1,
            candidate_node_id: NodeId | None = None,
            candidate_root_public_key: str | None = identity.root_public_key,
            candidate_transport_fingerprint: str | None = "tls-old",
            candidate_transport_generation: int | None = None,
            candidate_transport_proof: str | None = None,
        ) -> ContinuityDecision:
            return evaluate_identity_continuity(
                peer_id=identity.node_id,
                stored_root_public_key=stored_root_public_key,
                stored_transport_fingerprint=stored_transport_fingerprint,
                stored_transport_generation=stored_transport_generation,
                candidate_node_id=(
                    identity.node_id if candidate_node_id is None else candidate_node_id
                ),
                candidate_root_public_key=candidate_root_public_key,
                candidate_transport_fingerprint=candidate_transport_fingerprint,
                candidate_transport_generation=candidate_transport_generation,
                candidate_transport_proof=candidate_transport_proof,
            )

        cases = (
            (
                "same pinned transport",
                evaluate(),
                ContinuityStatus.RECOGNIZED,
            ),
            (
                "same pinned transport without stored root",
                evaluate(
                    stored_root_public_key=None,
                    candidate_root_public_key=None,
                ),
                ContinuityStatus.RECOGNIZED,
            ),
            (
                "valid forward rotation",
                evaluate(
                    candidate_transport_fingerprint="tls-new",
                    candidate_transport_generation=2,
                    candidate_transport_proof=identity.sign_transport_proof(
                        2, "tls-new"
                    ),
                ),
                ContinuityStatus.VALID_ROTATION,
            ),
            (
                "valid proof with stale generation",
                evaluate(
                    candidate_transport_fingerprint="tls-stale",
                    candidate_transport_generation=1,
                    candidate_transport_proof=identity.sign_transport_proof(
                        1, "tls-stale"
                    ),
                ),
                ContinuityStatus.REPAIR_REQUIRED,
            ),
            (
                "forged proof",
                evaluate(
                    candidate_transport_fingerprint="tls-forged",
                    candidate_transport_generation=2,
                    candidate_transport_proof="forged",
                ),
                ContinuityStatus.INVALID_PROOF,
            ),
            (
                "missing proof",
                evaluate(candidate_transport_fingerprint="tls-unproven"),
                ContinuityStatus.INVALID_PROOF,
            ),
            (
                "boolean generation",
                evaluate(
                    candidate_transport_fingerprint="tls-bool",
                    candidate_transport_generation=True,
                    candidate_transport_proof=identity.sign_transport_proof(
                        2, "tls-bool"
                    ),
                ),
                ContinuityStatus.INVALID_PROOF,
            ),
            (
                "different candidate NodeId",
                evaluate(candidate_node_id=other_identity.node_id),
                ContinuityStatus.IDENTITY_CONFLICT,
            ),
            (
                "different claimed root",
                evaluate(candidate_root_public_key=other_identity.root_public_key),
                ContinuityStatus.IDENTITY_CONFLICT,
            ),
            (
                "no stored root or transport anchor",
                evaluate(
                    stored_root_public_key=None,
                    stored_transport_fingerprint=None,
                    candidate_root_public_key=None,
                ),
                ContinuityStatus.UNANCHORED,
            ),
            (
                "first signed transport binding without old pin",
                evaluate(
                    stored_transport_fingerprint=None,
                    stored_transport_generation=None,
                    candidate_transport_fingerprint="tls-initial",
                    candidate_transport_generation=1,
                    candidate_transport_proof=identity.sign_transport_proof(
                        1, "tls-initial"
                    ),
                ),
                ContinuityStatus.VALID_ROTATION,
            ),
        )

        for case, decision, expected_status in cases:
            with self.subTest(case=case):
                self.assertIs(decision.status, expected_status)


if __name__ == "__main__":
    unittest.main()
