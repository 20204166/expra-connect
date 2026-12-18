# Authorization Pipeline Implementation Plan

> **For agentic workers:** Use `executing-plans` to implement this plan task by task. Do not delegate. Before the first Python edit, load `senior-python-engineering` and select the relevant general, security, concurrency, public-API, persistence, and testing scopes.

**Goal:** Coordinate one inbound authorization decision at `RemoteService` while preserving independent policy and grant authorities.

**Architecture:** Keep `RemoteService` as the request-boundary coordinator. Declare target capability and caller permission requirements independently; delegate resource, role, sharing, session, and fencing checks to their current owners. Perform applicable non-mutating authorization checks before session creation/use, then re-check mutable authorities before publishing handler results.

**Tech Stack:** Python 3.10+, existing `unittest`, Ruff, Pyright, Mypy, current HMAC wire protocol.

---

## Decisions and constraints

- `process_request_quit` requires `PROCESS_TERMINATION`.
- `process_force_quit` requires `PROCESS_FORCE_TERMINATION` only; neither permission implies the other.
- Both operations still require target `REMOTE_MANAGEMENT` capability.
- `REMOTE_MANAGEMENT` alone no longer authorizes either process operation. Do not migrate or elevate persisted grants automatically.
- Preserve wire fields and stable signed error codes; the intentional permission correction is the only behavior compatibility change.
- `PairingManager`, `CapabilityShare`, `SurfaceRegistry`, cluster/role state, `LogicalSessionRegistry`, and `TrustTransitionCoordinator` keep their distinct authority/lifecycle ownership.
- The current checkout has no general canonical RPC operation-contract API. Make bounded changes in current owners; defer any metadata relocation until that contract exists. Do not add a parallel registry.
- `src/expra_connect/remote/wire_protocol.py` is 999 lines. Consolidate in place before adding lines and keep it at or below the 1000-line limit.

## File map

| File | Responsibility |
|---|---|
| `src/expra_connect/remote/wire_protocol.py` | Current generic operation metadata and wire validation; separate permission mapping from capability mapping. |
| `src/expra_connect/surfaces/protocol.py` | Surface-owned capability and permission requirements. |
| `src/expra_connect/remote/service.py` | Request authorization coordination and pre/post-handler rechecks. |
| `src/expra_connect/sharing/capabilities.py` | Non-executing preflight for named capability grants; retain generation fencing during execution. |
| `src/expra_connect/remote/role_operations.py` | Side-effect-free preflight using existing Pair and role policy; re-check before mutation. |
| `src/expra_connect/cluster/operations.py` | Share non-consuming invite validation with invite consumption if needed by role preflight. |
| `tests/test_wire_protocol.py`, `tests/test_remote_service.py` | Operation metadata and request-boundary regressions. |
| `tests/test_sharing.py`, `tests/test_surface_integration.py`, `tests/test_session.py`, `tests/test_role_engine.py`, `tests/test_role_hardening.py`, `tests/test_cluster.py`, `tests/test_runtime.py`, `tests/test_pairing.py` | Feature-owner, directionality, session, cluster/fence, and trust-transition regressions. |
| `docs/SECURITY_MODEL.md`, `docs/ARCHITECTURE.md`, `docs/USER_GUIDE.md` | Permission and ownership contract. |

## Task 1 — Specify operation capabilities and permissions independently

**Files:** `tests/test_wire_protocol.py`, `tests/test_remote_service.py`, `src/expra_connect/remote/wire_protocol.py`, `src/expra_connect/surfaces/protocol.py`.

1. Add failing protocol tests asserting that capability and permission metadata cover the same operation keys but have independent values.
2. Assert both process operations require `REMOTE_MANAGEMENT` capability, but their exact separate permissions are enforced and do not imply one another.
3. Add service tests with a counting process-manager stub: management-only grants are denied; exact narrow permission plus target capability is accepted; missing capability denies even with the narrow permission; denied calls never reach the manager.
4. Run the focused tests and confirm they fail because the current permission mapping is derived from capabilities.
5. Replace the generated generic permission mapping with explicit per-operation requirements. Add complete `SURFACE_REQUIRED_PERMISSION` metadata in `surfaces/protocol.py` (`READ_STATE` for read/review, `REMOTE_MANAGEMENT` for action) and compose it into the existing `OP_REQUIRED_PERMISSION` export.
6. Consolidate repeated metadata in `wire_protocol.py` in place before adding lines. Do not exceed 1000 lines, create a competing contract module, or weaken the code-size test.
7. Run:

   ```bash
   .venv/bin/python -m unittest tests.test_wire_protocol tests.test_remote_service tests.test_code_size -v
   ```

## Task 2 — Authorize before session creation or use

**Files:** `src/expra_connect/remote/service.py`, `src/expra_connect/sharing/capabilities.py`, `src/expra_connect/remote/role_operations.py`, `src/expra_connect/cluster/operations.py`, and focused tests.

1. Add a failing test for a validly signed but underprivileged first request: it must not create a logical session, return a session ID, or invoke the operation handler.
2. Order request handling so credential lookup supports HMAC verification first; after HMAC, freshness, replay, and caller/target identity checks, validate the current directional grant and operation policy before calling `LogicalSessionRegistry.authenticate`.
3. Keep `RemoteService` as coordinator. Check target capability, exact operation permission, applicable cluster restriction, and applicable resource/role/fence policies before session use. Do not make sessions an authorization source.
4. Add or reuse a non-executing `CapabilityShare` preflight for the named capability. Reuse the same grant check in `request()` and retain its grant-generation recheck around the handler.
5. Reuse `SurfaceRegistry.authorize()` before dispatch. Move the service-owned dashboard-share/expiry check into the preflight path and repeat it before publishing the result.
6. Move the role fence check before session use. Add a side-effect-free role-operation preflight using existing Pair membership and role rules; re-check authorization immediately before role mutation. For invite consumption, factor token/target/expiry/epoch/replay validation so preflight is non-consuming; do not mutate or persist during preflight.
7. Preserve signed errors (`permission_denied`, `capability_unavailable`, `target_offline`). A denial before session creation omits the already-optional `session_id`; do not change the response schema. Test first-request denial and resumed-session denial behavior.
8. Add tests for denied surface/capability requests, dashboard-share expiry, non-member/wrong-role/stale-fence cluster requests before session creation, valid session creation/resume, and invalid/stale sessions not executing handlers.
9. Run:

   ```bash
   .venv/bin/python -m unittest tests.test_remote_service tests.test_sharing tests.test_surface_integration tests.test_session tests.test_role_engine tests.test_role_hardening tests.test_cluster -v
   ```

## Task 3 — Preserve stale-work and trust-transition fencing

**Files:** `src/expra_connect/remote/service.py` and focused tests in `tests/test_remote_service.py`, `tests/test_runtime.py`, `tests/test_pairing.py`, `tests/test_session.py`, and `tests/test_role_hardening.py`.

1. Add or retain an in-flight handler regression: `RemoteService.update_grants()` during a request must prevent the result from being published.
2. Verify inbound `PeerGrant` authorizes inbound requests only; outbound `TrustedPeer` alone creates neither an inbound service grant nor cluster membership.
3. Verify cluster capability grants narrow but never broaden Pair permissions. Preserve role membership, target role, cluster ID, epoch, and fencing token as independent gates; changed fence/grant state must not publish stale results.
4. Preserve `CapabilityShare` generation checks, surface resource rechecks, session `assert_current`, and role/fence rechecks. Consume the existing service grant-version invalidation path updated by the trust-transition coordinator. Do not take its lock in the request path or hold it across handlers, callbacks, or network I/O.
5. Run focused authorization, session, role, pairing, and runtime suites.

## Task 4 — Document compatibility and future RPC-contract integration

**Files:** `docs/SECURITY_MODEL.md`, `docs/ARCHITECTURE.md`, `docs/USER_GUIDE.md`.

1. Document target capability support and caller permission as independent gates; name the exact process permissions.
2. Document that existing `REMOTE_MANAGEMENT`-only grants are not migrated or elevated and no longer authorize process termination.
3. Document that `RemoteService` coordinates the request decision while feature owners retain their separate authorities.
4. Record the current generic metadata owner. When canonical RPC operation contracts become available, integrate the existing metadata there in a follow-up; do not invent a schema or retain duplicate tables now.

## Task 5 — Full validation and stop condition

Run the repository-required validation after editable installation:

```bash
.venv/bin/pip install -e . --no-build-isolation
.venv/bin/python -m unittest discover -s tests -t .
ruff check .
ruff format --check .
pyright
.venv/bin/mypy --ignore-missing-imports src tests
```

**Acceptance criteria:** Exact process permissions are enforced at the service boundary; unauthorized requests cannot create/use a session or invoke handlers; current session, resource, cluster, and fence behavior is preserved; stale grant/session/resource/fence changes cannot publish results; directional grants remain distinct; wire shapes and stable error codes are unchanged except the intended permission correction; line budgets and all focused/full checks pass.

**Stop condition:** Stop when operation requirements are explicit, applicable owner checks are coordinated before session use and rechecked as required, the regression matrix passes, and no duplicate authority or RPC-contract registry has been introduced. Revisit contract relocation only when the canonical RPC operation-contract owner/API exists.
