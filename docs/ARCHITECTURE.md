# Architecture

The package keeps these mechanisms distinct:

```text
Identity -> Discovery -> Pairing -> Authentication -> Authorization
         -> Connection/RPC -> Sharing
         -> Cluster membership (optional and separate)
```

Discovery finds candidates. Pairing establishes a directional relationship.
TLS and HMAC authenticate a peer. Authorization controls each request.
Connection state is Online/Offline and does not alter trust or membership.
Sharing is an explicit capability grant. Cluster role assignments are durable
topology state, not a transport state.

## Ownership Table

| Responsibility | Canonical owner | Runtime role |
| --- | --- | --- |
| Stable logical identifier | `identity/` | `identity/__init__.py` owns `NodeId` and proof mechanisms; `NodeId` is public and non-secret |
| Canonical device cryptographic root | `identity/device_identity.py` | Bridges metadata in `device_identity.yaml` to private material in `device_identity.msgpack` |
| Candidate identity continuity policy | `identity/continuity.py` | Pure typed evaluation of NodeId, stored root, and transport-generation claims; consumers retain their own actions |
| Best-effort hardware anomaly evidence | `identity/device_hardware.py` | Normalizes local identifiers and persists only a domain-separated digest and source presence |
| Network compatibility identity | `identity/` | Bridges metadata in `identity.yaml` to HMAC/root private material in `identity.msgpack` |
| TLS generation lifecycle | `identity/transport_generation.py`, `transport/tls_material.py` | Manages generation continuity without changing `NodeId`; identity owns proof signing and verification |
| Candidate discovery and expiry | `discovery/` | `models.py` owns candidate/endpoint values; `candidates.py` owns ranking/TTL, `network.py` owns lifecycle, and `backend.py` adapts Zeroconf |
| Pairing, grants, trust, and revocation | `pairing/` | `manager.py` owns directional trust; `flow.py` and `target.py` own outbound and inbound pairing flows |
| Trust-transition ordering and stale-work fencing | `runtime/trust_transitions.py` | Coordinates local commits and process-local per-peer revisions; it owns no trust or permission state |
| Runtime trust/cluster state snapshots | `runtime/persistence.py` | Maps canonical runtime-owned state to versioned persistence models; `runtime/core.py` owns save timing and commit decisions |
| TLS/HMAC request security | `transport/tls_material.py`, `remote/wire_protocol.py`, `remote/service.py` | Composes the authenticated server boundary |
| Authenticated remote client operations | `remote/provider.py`, `remote/requests.py` | Exposes client operations while reusing shared request, surface, role, and transport mechanisms |
| One-endpoint socket exchange | `transport/socket_transport.py` | Connects, pins TLS before sending, frames one request/response, and closes the socket |
| Outgoing connection state and providers | `connections/` | `manager.py` connects discovered trusted peers; `state.py` owns connection/retry state |
| Node trust/membership/connection projection | `nodes/registry.py` | Projects axes without becoming pairing or cluster authority |
| Logical sessions and request safety | `remote/session.py`, `remote/requests.py`, `remote/wire_protocol.py` | Authenticates resume, fences old sockets, and bounds idempotent results |
| Target-owned capability policy | `sharing/capabilities.py` | Keeps explicit, ephemeral per-peer read-only grants and injects the allowlist into `RemoteService` |
| Optional cluster membership, roles, invites, leases, and fencing | `cluster/` | Enabled only by `ConnectConfig.cluster_enabled`; focused modules remain colocated under the cluster owner |
| Structured application surfaces | `surfaces/` | `registry.py` owns registration/grants/dispatch, `protocol.py` validates operation contracts, and `provider.py` adapts RPC |
| Host UI/event-loop delivery | Host application | Queues callbacks onto its own UI/runtime thread |

## Production Package Layout

```text
expra_connect/
  __init__.py, _version.py, cli.py
  models.py, observability.py, persistence.py
  cluster/       discovery/       identity/       pairing/
  connections/   nodes/           remote/         runtime/
  sharing/       surfaces/        transport/
```

The root contains only the public facade, executable entry point, version
metadata, and cross-feature contracts/mechanisms. Feature-owned implementation
is grouped under the package named for its responsibility. `nodes/registry.py`
projects trust, membership, and connection axes but does not replace the
pairing or cluster authorities. Generic capability sharing (`sharing/`) and
structured surfaces (`surfaces/`) remain separate authorization domains.

`runtime/core.py` is intentionally a composition root and lifecycle owner; the
`runtime` package facade exports its supported runtime API. It does
not implement a second discovery, transport, pairing, or capability system.
`runtime/trust_transitions.py` synchronizes runtime-owned trust mutations and
fences stale per-peer work. Approval callbacks and network I/O run outside its
local commit lock; `PairingManager` remains the canonical directional trust
owner, while registry, service ACL, and sharing state remain projections or
independent owners.
`identity/profile_state.py` owns exclusive runtime use of a profile and the paired
NodeIdentity/DeviceIdentity load-or-create lifecycle. A nonblocking OS lock is
held until runtime shutdown; a second process using the same profile fails
closed without creating a replacement identity.
`CapabilityShare` is generic target-owned sharing: registration is host-local,
grants are explicit per-peer process state, and Pair authorization remains the
outer prerequisite for every authenticated request. Pair revocation and runtime
shutdown clear generic grants while retaining host-registered handlers, so a
restart or re-pair never restores capability access without a new explicit
allow. Structured read/review/action sharing belongs to `SurfaceRegistry`.
Cluster Join is explicit and Pair-gated. Discovery and Pairing never create
membership, and connection loss never removes it.

`SocketRemoteTransport` owns one endpoint and one framed request/response
exchange. Its configured timeout is one absolute budget shared by connect, TLS
handshake, pin validation, send, and receive. Cancellation is cooperative: it
is checked at phase boundaries and polled during receive, but it does not claim
to interrupt an arbitrary DNS, OS connect, TLS, or send syscall immediately.
Route selection, fallback, reconnect, logical sessions, and transport
generation acceptance remain owned by their higher-level modules.

## Stable Identity and Transport Rotation

`NodeId` is the stable logical identifier and is not a credential.
`DeviceIdentity` is the canonical local meaning of the durable Ed25519 device
root, represented by public metadata in `device_identity.yaml` and private key
material in `device_identity.msgpack`; its fingerprint is derived from the raw
public key as `ed25519:<sha256>`. `NodeIdentity` remains the
compatibility/protocol identity for the HMAC secret, persisted `NodeId`, and
existing `root_public_key` and `sign_transport_proof(...)` callers. Its
non-secret metadata is in `identity.yaml`, while the HMAC secret and root private
key are in `identity.msgpack`. Those compatibility APIs use the same persisted
root; they do not define a second device key. Transport generation lifecycle
remains owned by `TransportGenerationManager`.

`ConnectRuntime.device_identity` exposes the secret-free `DeviceIdentityView`
for applications; `ConnectRuntime.identity` retains its existing
`NodeIdentity` compatibility and protocol role. The shared continuity evaluator
does not create trust or mutate state: pairing retains its strict stored-root
match and repair policy, discovery treats accepted candidates as untrusted
routes, and connection management owns authenticated outcomes and persisted
transport-generation acceptance. `node_identity_fingerprint()` is derived from
the `NodeId`; it is not the Ed25519 root fingerprint. Local hardware hints
remain non-authoritative anomaly evidence.

Existing device files are migrated to the authoritative root without rewriting
trust, transport, or cluster state. A successfully adopted profile records
`device_identity_expected` in `identity.yaml`; later loss of
either device identity file fails closed instead of generating another root. A
legacy profile without that marker may migrate once. Legacy JSON profile files
are read and converted to YAML; identity migrations first write the private
MessagePack bundle, then replace the legacy file with sanitized metadata so a
secret-bearing JSON mirror is not retained. Generic persisted state migration
copies JSON state to YAML but leaves its JSON source intact.

The split profile schema is an intentional version boundary. Older JSON-only
releases cannot read migrated profiles and must not be used to downgrade those
profiles; the migration retains no secret-bearing JSON compatibility mirror.

`NodeIdentity` retains the existing HMAC-compatible secret and transport root
behavior unchanged. TLS
credentials are replaceable transport generations, identified by their pinned
certificate fingerprint. A generation proof is signed by the root and binds the
`NodeId`, generation number, and fingerprint. An advertised replacement is not
trusted merely because its `NodeId` matches.

`TransportGenerationManager` owns `current`, optional `next`, accepted overlap
generations, activation, explicit retirement, rollback, and atomic persistence.
Activation grants a bounded grace period to the previous generation. Corrupt or
unknown versioned transport state fails closed. Version-one state containing a
single fingerprint migrates to generation one; old identity JSON without an
explicit root is upgraded through the existing compatibility owner before the
canonical `DeviceIdentity` view is adopted.

`ConnectRuntime.rotate_transport()` prepares and activates a new generation,
restarts the listener, and rolls back if the replacement listener cannot start.
Discovery advertisements and authenticated hello responses carry the root key,
generation, fingerprint, and proof. A trusted peer may advance only to a
root-verified newer generation, and the accepted generation is persisted after
successful reconnect. Discovery does not commit a rotation; pairing still
requires exact stored-root continuity, while unchanged transport pins retain
their existing context-specific handling.

Logical sessions are separate from sockets. Every replacement connection still
passes TLS pinning, HMAC authentication, identity validation, and authorization;
only the session registry state is resumed. A session has an absolute TTL that
use and resume never extend, an owner bound to the authenticated identity, one
active opaque connection generation, and a permanent set of retired generations.
`assert_current` always checks that the session exists and has not expired, even
for `generation=None` (no external socket generation), and rejects any retired
or stale generation so an old in-flight handler cannot publish after a resume.
The active-session count and per-session retired-generation history are bounded;
when a bound is reached the registry fails closed and the caller must establish a
new session rather than evicting or forgetting state. The session clock defaults
to monotonic time and is separate from the wall-clock freshness clock. Mutating
requests use bounded request-ID result reuse so a lost response cannot execute
the operation twice. See `docs/SESSION_MODEL.md`.

## Persistence And Diagnostics

Identity, device identity, trust/pending pairing, transport generations, and
optional cluster membership are separate files. Legacy documents without a
schema marker are read through a fail-closed migration adapter and are written
in the current schema only after successful validation. Malformed documents are
not replaced automatically. Diagnostics report NodeId, fingerprints, transport
generations, connection states, logical session presence, and the non-secret
hardware-hint status (`match`, `changed`, `unavailable`, or `not_recorded`), but
never keys, pairing secrets, invitation tokens, raw hardware identifiers, or
fencing tokens.
