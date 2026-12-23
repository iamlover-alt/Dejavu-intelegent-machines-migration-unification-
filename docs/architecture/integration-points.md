# Integration points

The mid-plane owns routing, episodes, and traces. Neighbours own their domains. These are typed interfaces, fakes, and the HTTP contract. They do not move neighbour logic into this process.

Trading stays paper-only. No connector sets `real_money`. The approval queue rejects brokerage and live-money actions at creation.

## iOS Studio

The stable client contract is OpenAPI 3.1 at `openapi/midplane-v0.yaml`, version `0.1.0`. The Swift package generates from that file. `clients/swift/Sources/MidplaneGateway/openapi-generator-config.yaml` maps the component `Error` to `GatewayErrorEnvelope`. Do not rename the component.

Every path is tagged `x-audience`:

| Audience | Paths |
| --- | --- |
| `client` | `GET /healthz`, `GET /v1/health`, runs (create, status, SSE), episodes, `GET /v1/agents`, the approval queue, and the `Error` component |
| `internal` | `GET /v1/ready`, `GET /v1/health/graph`, `POST /v1/retrieve`, `GET /v1/events` |

Drift checks fail on a breaking change to a client path or to `Error`: a removed or renamed path, field, or enum value, or a required field added to a request. Internal paths may change when this file's sibling [changelog](../contracts/CHANGELOG.md) names them.

`task_type` is an open string, not a closed enum. Known values are `code_review`, `schema_agent`, and `clearance`. Adding a value is not a breaking change. Clients must tolerate values they do not know yet.

`GET /v1/agents` rows carry a stable `id`, `kind`, and `status`, plus the existing `name` and `title`. `kind` is an open string (`surface`, `worker`, `ops`, `client` today). Later rows can use `clearance` or `nodeos` without a new response shape.

Versioning: the document version stays `0.1.0` until a client-breaking change ships. That change updates the snapshot, bumps the version, and records the break in the changelog. Additive client fields and new optional request fields do not bump it.

Auth v0 is a bearer API key on every path except the four health routes above. Errors are one envelope: `{"error": {"code", "message", "request_id"}}`. `details` appears only on `validation_error`.

### Gated steps

`MIDPLANE_APPROVALS` is off by default. It must stay off in any shared environment until a device-bound owner verifier ships. `FakeOwnerVerifier` is for tests only and refuses to load unless `MIDPLANE_ENV=test`. When the flag is on:

- `GET /v1/approvals?status=pending` lists pending steps for the caller's client
- `GET /v1/approvals/{id}` returns one step
- `POST /v1/approvals/{id}/decision` takes `{decision: approve|reject, reason?, digest?}`

A step stores an id (ULID), kind (`publish`, `deploy`, `post`, `spend`, `other`), the requesting agent, run id, episode id, trace id, a summary, the SHA-256 of the canonical action payload, `created_at`, and `expires_at`. Status is `pending`, `approved`, `rejected`, `expired`, or `executed`.

The decision route needs an owner principal from a pluggable verifier. The header is `X-Owner-Credential`. With no verifier configured the route returns 401 `owner_auth_required`. A principal whose role is not `owner` is refused: an approval relayed by an agent never counts. The real verifier is not built. The interface is the place for device-bound auth.

The queue records the decision and writes an append-only audit row (who, device or client id, time, decision, reason, digest). It does not run the action. The owning service marks the step `executed` only when the digest still matches. A changed digest or an expired step is rejected.

Real-money trading, brokerage, and live order payloads are rejected at creation. They stay behind the paper-only trading control client and its hard external controls.

`midplane.approval.requested` and `midplane.approval.decided` go to the ops outbox.

The iOS approve tap is a proposed client feature. It is not confirmed. It waits on William's direct confirmation before anyone treats the buttons as the product. Until then the endpoints exist so the contract can be reviewed, and they stay dark unless `MIDPLANE_APPROVALS` is on.

## Clearance Orchestrator

Read at `iamlover-alt/clearance-agent-network` commit `2275b5310b8ba64242ea25bbb89c030f36680b4a`.

What exists there:

- Runs start only through a local ESM import: `runChain` and `buildRepo` from `integration/index.mjs`. There is no HTTP endpoint, CLI, or dispatch.
- `integration/schema.json` describes `ClearanceRun`: `brief` (required string), `agentIds` (1 to 8 strings), optional `commit`. The module does not enforce it. Unknown ids are dropped.
- `runChain(ids, brief)` returns `{agentId, title, summary, handoff, sections}`.
- `buildRepo` returns in-memory `{path, content}` files and writes nothing.
- There are no run states and no events.

What this repo does:

- `task_type: clearance` routes `supervisor` → `router` → `clearance` → `episode_writer`.
- The request model mirrors `ClearanceRun` (`brief`, `agent_ids`, `commit`). The mid-plane requires the brief, requires 1 to 8 ids, and rejects unknown ids. The id list is a snapshot of `catalog/agents.json` at that commit, not a copy of the templates.
- The result model mirrors the step array and the file list. `FakeClearanceAdapter` fills them for tests. It does not import the ESM package and CI does not shell out to Node.
- `UnavailableClearanceTransport.submit` is the slot for a future Clearance-owned entrypoint. It raises. Clearance owns that entrypoint. The intended order is a CLI that reads ClearanceRun JSON and writes events to stdout, then HTTP. Both are TBD. This repo does not add code to the Clearance repository and does not shell out to Node.

Episode recording:

- Each step is an episode event with `agent_id` and `title`.
- Handoff text and file contents are stored only as SHA-256 digests.

Run states are not built in Clearance. All eight are proposed and Clearance-owned: `queued`, `running`, `step_completed`, `awaiting_approval`, `completed`, `failed`, `skipped`, and `not_executed`. `skipped` is a held or rejected step. `not_executed` means the transport never sent execute, so the gates did not run. The mid-plane maps them like this:

| Proposed state | Where it shows up |
| --- | --- |
| `queued`, `running` | `midplane.run.started` |
| `step_completed` | episode step event |
| `awaiting_approval` | an approval row, plus `midplane.approval.requested` |
| `completed` | `midplane.run.completed` when the transport finished with nothing waiting or skipped |
| `failed` | `midplane.run.failed` |
| `skipped` | a held or rejected step. The run is not `midplane.run.completed` |
| `not_executed` | the transport did not send execute. `gate_status` is `not_enforced`. The run status is `not_executed`, the clearance node outcome is `not_executed`, and the ops event is `midplane.run.not_executed`. It is not `succeeded` and it is not `midplane.run.completed` |

Gates follow what the step does, not which desk ran it. A declared action is added to the desk default. It never replaces that default:

| Action | Desk default |
| --- | --- |
| `deploy` | `replit`, `bolt`, `v0` |
| `post` | `opus` |
| `publish` | `gamma`. `notion` only when the step sets a public-share flag |
| `spend` | every desk that calls a vendor, unless it is on the reviewed allowlist. That list starts empty. |

A declared action is added beside the desk default. Naming `post` on `replit` is `deploy`, `post`, and `spend`. Naming `spend` on `bolt` is `deploy` and `spend`. A declaration cannot remove consent or spend.

Every catalog desk counts as spend until a review adds it to the allowlist. Which vendors should be exempt is open because the list is empty.

Faces, voices, and recordings (`deepswap`, `eleven`, `did`, `cleanup`, `otter`) need consent before the step can run. `sadtalker`, `kling`, and `runway` are on that list too, because they can generate or alter people. Whether they stay there after review is an open question.

Consent is a record of subject, scope, who recorded it, when, and the step digest. It comes from a `ConsentRecorder`. A request body cannot carry it. With no recorder configured the step stays held.

A consent-gated step declares its subject or subjects and its scope before the gate runs. Examples of a scope are `voice_clone`, `face_swap`, and `transcription`. A step that is missing either one is rejected. The recorder matches agent, digest, subject, and scope exactly. Wildcard values such as `anyone` or `anything` are rejected and do not satisfy the gate.

Owner decision 2026-11-28: block until consent is recorded. William chose this directly in Platform Architect's chat. `CLEARANCE_CONSENT_MODE` defaults to `block`, and a request cannot set another mode. A missing consent skips that step and the steps after it. A rejected approval is also `skipped`. `warn` is allowed only when `MIDPLANE_ENV=test`. Outside test, startup refuses it, and a read of the setting treats it as `block` and logs an error. When a recorder is configured and the setting is `warn`, a missing record does not hold the step. It is not the operating mode. No recorder still holds the step. The test recorder matches agent, subject, and scope together with the step digest.

The store-backed recorder is specified in [consent-recorder.md](consent-recorder.md). When that recorder is passed in, every identified subject needs an active row for every required modality, the desk, the declared use, and the consent-text version. A voice row does not cover likeness. Evidence is an opaque reference and a sha256 digest, not the document, and the row does not authorize training or export. Renewal is a new digest linked with `supersedes_id`. The graph does not construct a recorder. No consent write route is exposed. The recorder does not choose an e-sign provider.

Gates enforce only once a transport sends execute (`transport_executes`). A run that never executes reports `not_executed` and `gate_status` `not_enforced`. It does not report `completed`. Recording a plan with the fake adapter does not open an approval and does not hold a consent desk. Each gated action on a step gets its own approval.

Clearance keeps the workflow, the catalog, and the presets.

## Neutral Ops and Rail

Rail's ops hub is the Origin repository `william-peterson/ops-hub`, checked out in this reading at tree `58f356f7186cf85f4e075be16bb8e332224f5ef6`. The live host named by Neutral Ops is `https://rail-ops-hub.fly.dev`.

What the source actually serves:

- `GET /api/health` stays unwrapped on purpose: `{ok: true}` with 200, or `{ok: false}` with 503. It is not a `{data}` body.
- Every other Rail endpoint uses the `{data}` envelope on success and `{error: {code, message}}` on failure.
- `src/lib/api-index.ts` does not list `POST /api/events/mid-plane`. The ingest route is not built. This process does not call the live host.

Outbound events are CloudEvents. The mid-plane writes them to a local outbox (`ops_events`) and can POST them.

- URL: `MIDPLANE_RAIL_EVENTS_URL`. Unset means the emitter is off. The documented target, not the default, is `POST https://rail-ops-hub.fly.dev/api/events/mid-plane`.
- Rail dedupes on `id` and returns 202 when it accepts. Anything else is retried with exponential backoff (1s, 2s, 4s, … capped at 6 hours) until about 24 hours after the event was created, then the row is `dead`.
- Poll fallback: `GET /v1/events?after=<cursor>` reads the outbox. `after` is the last event id. This route is internal and does not call Rail.
- Auth on the webhook: `Authorization: Bearer` from `MIDPLANE_RAIL_TOKEN`, and `X-Rail-Signature: t=<unix>,v1=<hex>`. `v1` is HMAC-SHA256 over `<t>.<raw body>` with `MIDPLANE_RAIL_SIGNING_SECRET`. Rail rejects a timestamp more than five minutes off. The token and the secret are not logged.
- Fields: `specversion` `1.0`, `id` (ULID), `type`, `source` `midplane/gateway`, `time`, `severity` (`info`, `warn`, `critical`), `subject`, `data`, plus `dataschema`, `episodeid` and `traceid` when a run has them, and `contractversion`.
- Types: `midplane.health.changed`, `midplane.readiness.changed`, `midplane.run.started`, `midplane.run.completed`, `midplane.run.not_executed`, `midplane.run.failed`, `midplane.contract.drift_detected`, `midplane.contract.drift_resolved`, `midplane.approval.requested`, `midplane.approval.decided`. A Clearance run that never executes emits `midplane.run.not_executed`, not `midplane.run.completed`.

The pump posts every outbox event once the URL is set. It does not pre-filter. Rail's routing decides what becomes a request: warn and critical events, failed runs, and drift alerts become requests, and info events go to the dashboard. This repo does not implement that routing.

`midplane.health.changed` and `midplane.readiness.changed` are written only when the status changes. A repeated probe that sees the same status adds nothing.

The pump runs only when the URL is set, and only from the gateway lifespan. Tests inject a fake transport. CI does not set the URL, so CI does not call the network.

## NodeOS

The advisory adapter is specified in [nodeos-active-inference.md](nodeos-active-inference.md). `MIDPLANE_NODEOS` is off by default. With the flag off, model choice is the existing cost-then-latency order.
