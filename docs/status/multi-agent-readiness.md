# Multi-agent readiness

The mid-plane can route a code review, a schema-agent question, and a Clearance handoff, write the episode, and check its own contract. Neighbouring systems are not wired to live endpoints. Nothing here has been merged.

## Ready

- Graph routes `code_review`, `schema_agent`, and `clearance`, plus `retrieve_context` when `MIDPLANE_RETRIEVAL` is on. The default retrieval flag is off.
- `GET /v1/health` (liveness) and `GET /v1/ready` (graph compile, routed nodes, episode store write, registries, and retrieval stores when the flag is on).
- `GET /v1/health/graph` lists nodes, route sequences, and the trace fields `node`, `event`, `outcome`, `latency_ms`, `at`.
- A self-test runs one fake-provider episode through each route. `python -m midplane.ops.checks` runs that self-test, readiness, and the contract diff. The CI test job runs pytest and that command. Neither step sets a Rail URL.
- OpenAPI, episode, decision-trace, and ops-event snapshots, plus agent and connector snapshots. Client breaking changes fail. `task_type` stays an open string. Swift still maps `Error` to `GatewayErrorEnvelope`.
- Approval records, audit rows, and the three approval routes. They are off unless `MIDPLANE_APPROVALS` is set, and the decision route fails closed without an owner verifier.
- Ops events in a local outbox, `GET /v1/events`, HMAC signing, and a webhook pump that does not start unless `MIDPLANE_RAIL_EVENTS_URL` is set.
- Paper-only trading. The approval queue refuses brokerage and live-money payloads. `real_money` is false on every connector.
- On 2026-11-28 William decided the consent gate blocks until consent is recorded. `CLEARANCE_CONSENT_MODE` defaults to `block`. `warn` is a non-default test switch, not the operating mode.

## Stubbed

- `FakeClearanceAdapter` returns titled steps and in-memory files. It does not run Clearance's desks. Action gates and the consent hold stay off until `transport_executes` is set.
- `UnavailableClearanceTransport` is the empty slot. Clearance's intended order is a CLI that reads ClearanceRun JSON and writes events to stdout, then HTTP.
- `FakeNodeOSField` returns numeric signals. It is not the `dejavu` simulator and not `synthetic-brain-os`.
- `FakeOwnerVerifier` accepts one test credential. Device-bound auth is a TODO on `ApprovalVerifier`.
- Rail's urllib transport exists and is unused in CI. The ingest URL is documented, not configured.
- Clearance's seven run states (`queued`, `running`, `step_completed`, `awaiting_approval`, `completed`, `failed`, `skipped`) are names in the episode output. Clearance has not built them.
- Desk defaults classify deploy, post, and publish. Spend is any step that calls a vendor API or uses credits. Which vendors charge is an open question.

## Blocked

- The open stack is unmerged: [#2](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/2) → [#3](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/3) → [#7](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/7) → [#8](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/8) / [#9](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/9) → [#11](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/11). This branch sits on #11.
- No Fly.io account is used from this repo, and no Apple Developer team is attached. `fly.toml` is config only. See [gateway hosting](../api/gateway-v0.md#what-william-needs-before-a-hosted-deploy).
- Rail ingest `POST /api/events/mid-plane` is not in `william-peterson/ops-hub`. `GET /api/health` stays `{ok}` with 200 or 503 on purpose. Every other Rail endpoint uses `{data}` or `{error}`.
- Clearance has no HTTP or CLI entrypoint, no run states, and no events.
- `synthetic-brain-os` has no implementation. `dejavu`'s NodeOS engine has no request API.
- The iOS approve tap is proposed only. It needs William's direct confirmation. An agent cannot relay that approval.

## Next

1. Merge the stack in order. Do not deploy from this change.
2. Clearance ships the CLI, then HTTP, behind `ClearanceTransport`. Until that transport executes steps, the action and consent gates stay idle. When they run, a missing consent blocks.
3. Rail adds the ingest route. This side will post every event. Then set `MIDPLANE_RAIL_EVENTS_URL`, the bearer token, and the signing secret outside the repo.
4. NodeOS exposes an advisory call that returns the signal fields and nothing else. Keep `MIDPLANE_NODEOS` off until that exists.
5. Replace `FakeOwnerVerifier` with device-bound owner auth. Until William confirms the approve tap, leave `MIDPLANE_APPROVALS` off in any shared environment.
