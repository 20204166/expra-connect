"""Pure evaluation of stored peer identity and transport continuity claims."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from . import NodeId, verify_transport_proof


class ContinuityStatus(str, Enum):
    """Identity-continuity outcomes independent of caller-owned actions."""

    UNANCHORED = "unanchored"
    RECOGNIZED = "recognized"
    VALID_ROTATION = "valid_rotation"
    REPAIR_REQUIRED = "repair_required"
    IDENTITY_CONFLICT = "identity_conflict"
    INVALID_PROOF = "invalid_proof"


@dataclass(frozen=True, slots=True)
class ContinuityDecision:
    """A secret-free continuity classification and stable reason code."""

    status: ContinuityStatus
    reason: str


def evaluate_identity_continuity(
    *,
    peer_id: NodeId,
    stored_root_public_key: str | None,
    stored_transport_fingerprint: str | None,
    stored_transport_generation: int | None,
    candidate_node_id: NodeId,
    candidate_root_public_key: str | None,
    candidate_transport_fingerprint: str | None,
    candidate_transport_generation: int | None,
    candidate_transport_proof: str | None,
) -> ContinuityDecision:
    """Classify a candidate against one stored peer anchor without side effects."""

    if candidate_node_id != peer_id:
        return ContinuityDecision(
            ContinuityStatus.IDENTITY_CONFLICT, "node_id_mismatch"
        )

    if (
        stored_root_public_key
        and candidate_root_public_key is not None
        and candidate_root_public_key != stored_root_public_key
    ):
        return ContinuityDecision(ContinuityStatus.IDENTITY_CONFLICT, "root_mismatch")

    if (
        stored_transport_fingerprint is not None
        and candidate_transport_fingerprint == stored_transport_fingerprint
    ):
        return ContinuityDecision(ContinuityStatus.RECOGNIZED, "pinned_transport")

    if not stored_root_public_key:
        return ContinuityDecision(ContinuityStatus.UNANCHORED, "root_anchor_missing")

    if not candidate_transport_fingerprint:
        return ContinuityDecision(ContinuityStatus.UNANCHORED, "transport_missing")

    if (
        candidate_transport_generation is None
        or not candidate_transport_proof
        or not verify_transport_proof(
            peer_id,
            stored_root_public_key,
            candidate_transport_generation,
            candidate_transport_fingerprint,
            candidate_transport_proof,
        )
    ):
        return ContinuityDecision(ContinuityStatus.INVALID_PROOF, "proof_invalid")

    if (
        stored_transport_generation is not None
        and candidate_transport_generation <= stored_transport_generation
    ):
        return ContinuityDecision(
            ContinuityStatus.REPAIR_REQUIRED, "generation_not_forward"
        )

    return ContinuityDecision(ContinuityStatus.VALID_ROTATION, "root_proven_forward")
