# Multi-agent readiness

The mid-plane can route a code review, a schema-agent question, and a Clearance handoff, write the episode, and check its own contract. Neighbouring systems are not wired to live endpoints. Nothing here has been merged.

## Ready

- Graph routes `code_review`, `schema_agent`, and `clearance`, plus `retrieve_context` when `MIDPLANE_RETRIEVAL` is on. The default retrieval flag is off.
- `GET /v1/health` (liveness) and `GET /v1/ready` (graph compile, routed nodes, episode store write, registries, and retrieval stores when the flag is on).
- `GET /v1/health/graph` lists nodes, route sequences, and the trace fields `node`, `event`, `outcome`, `latency_ms`, `at`.
- A self-test runs one fake-provider episode through each route. `python -m midplane.ops.checks` runs that self-test, readiness, and the contract diff. The CI test job runs pytest and that command. Neither step sets a Rail URL.
- OpenAPI, episode, decision-trace, and ops-event snapshots, plus agent and connector snapshots. Client breaking changes fail. `task_type` stays an open string. Swift still maps `Error` to `GatewayErrorEnvelope`.
- Approval records, audit rows, and the three approval routes. `MIDPLANE_APPROVALS` must stay off in shared environments until a device-bound owner verifier ships. `FakeOwnerVerifier` loads only when `MIDPLANE_ENV=test`. The decision route fails closed without a verifier.
- Ops events in a local outbox, `GET /v1/events`, HMAC signing, and a webhook pump that does not start unless `MIDPLANE_RAIL_EVENTS_URL` is set.
- Paper-only trading. The approval queue refuses brokerage and live-money payloads. `real_money` is false on every connector.
- Owner decision 2026-11-28: block until consent is recorded. William chose this directly in Platform Architect's chat. `CLEARANCE_CONSENT_MODE` defaults to `block`. A request cannot weaken it. `warn` is refused outside `MIDPLANE_ENV=test`. Consent comes from a `ConsentRecorder`; with none configured the step stays held. The v0 store-backed recorder is specified in [the consent recorder](../architecture/consent-recorder.md). The graph does not configure one. The step proceeds only when a recorder is passed in and every required modality, the desk, the use, and the consent-text version match an active row. A voice row does not cover likeness. A consent record does not authorize training or export.

## Stubbed

- `FakeClearanceAdapter` returns titled steps and in-memory files. It does not run Clearance's desks. Gates enforce only once a transport sends execute.
- `UnavailableClearanceTransport` is the empty slot. Clearance's intended order is a CLI that reads ClearanceRun JSON and writes events to stdout, then HTTP.
- `FakeNodeOSField` returns numeric signals. It is not the `dejavu` simulator and not `synthetic-brain-os`.
- `FakeOwnerVerifier` is the test credential. It refuses to load unless `MIDPLANE_ENV=test`. Device-bound auth is still the missing production verifier.
- Rail's urllib transport exists and is unused in CI. The ingest URL is documented, not configured.
- Clearance's run states (`queued`, `running`, `step_completed`, `awaiting_approval`, `completed`, `failed`, `skipped`, `not_executed`) are names in the episode output. Clearance has not built them. A run with no `transport_executes` is `not_executed` end to end: run status, clearance outcome, and `midplane.run.not_executed`. It is not `succeeded`.
- Desk defaults classify deploy, post, and publish. Every vendor desk is spend until a reviewed allowlist exempts it. That list is empty. `sadtalker`, `kling`, and `runway` stay consent-gated until reviewed.

## Blocked

- The open stack is unmerged: [#2](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/2) → [#3](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/3) → [#7](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/7) → [#8](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/8) / [#9](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/9) → [#11](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/11). This branch sits on #11.
- No Fly.io account is used from this repo, and no Apple Developer team is attached. `fly.toml` is config only. See [gateway hosting](../api/gateway-v0.md#what-william-needs-before-a-hosted-deploy).
- Rail ingest `POST /api/events/mid-plane` is not in `william-peterson/ops-hub`. `GET /api/health` stays `{ok}` with 200 or 503 on purpose. Every other Rail endpoint uses `{data}` or `{error}`.
- Clearance has no HTTP or CLI entrypoint, no run states, and no events.
- `synthetic-brain-os` has no implementation. `dejavu`'s NodeOS engine has no request API.
- The iOS approve tap is proposed only. It needs William's direct confirmation. An agent cannot relay that approval.

## Still open

- Configuring the store-backed `ConsentRecorder` in a shared environment. Record, verify, revoke, and expire exist, and the gate consults them when a recorder is passed in. Nothing configures one on the graph, there is no consent write route, and e-sign evidence is an opaque reference. With none configured, a consent step stays held. Retention, erasure, withdrawal, expiry, and whether client attestation satisfies BIPA 15(b)(3) are open lawyer questions in [the consent recorder spec](../architecture/consent-recorder.md). A null `expires_at` is a high open risk. A consent record does not authorize training or export.
- A device-bound owner verifier. `FakeOwnerVerifier` is for tests only and refuses to load unless `MIDPLANE_ENV=test`.

## Next

1. Merge the stack in order. Do not deploy from this change.
2. Clearance ships the CLI, then HTTP, behind `ClearanceTransport`. Gates stay idle until that transport sends execute. When it does, a missing consent blocks.
3. Rail adds the ingest route. This side will post every event. Then set `MIDPLANE_RAIL_EVENTS_URL`, the bearer token, and the signing secret outside the repo. Leave `MIDPLANE_APPROVALS` off until a device-bound owner verifier ships.
4. NodeOS exposes an advisory call that returns the signal fields and nothing else. Keep `MIDPLANE_NODEOS` off until that exists.
5. Replace `FakeOwnerVerifier` with device-bound owner auth. Until William confirms the approve tap, leave `MIDPLANE_APPROVALS` off in any shared environment.
