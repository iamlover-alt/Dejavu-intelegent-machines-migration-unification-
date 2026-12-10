# Contract changelog

Snapshots live in `contracts/snapshots/`. They are the compatibility baseline.

| Snapshot | What it freezes |
| --- | --- |
| `openapi-v0.1.0.yaml` | The served OpenAPI 3.1 document, including `x-audience` |
| `episode-record-v0.schema.json` | The episode row |
| `decision-trace-v0.schema.json` | A decision-trace row |
| `ops-event-v0.schema.json` | The CloudEvent envelope sent to Rail and served from `GET /v1/events` |
| `agents-v0.json` | `GET /v1/agents` rows (`id`, `name`, `kind`, `status`, `title`) |
| `connectors-v0.json` | Connector name, kind, status, and `real_money` |
| `clearance-states-v0.json` | Proposed Clearance run states, including `not_executed` |
| `consent-record-v0.schema.json` | Internal stored consent record. `training_use` and `export_authorized` are const false. Includes `consent_text_version` and the supersession link |

`openapi/midplane-v0.yaml` is the same document as the OpenAPI snapshot. CI fails if the served schema and that file differ. Regenerate both together.

## What fails CI

Client paths and the `Error` component fail on a breaking change against the snapshot:

- a path, field, or enum value was removed or renamed
- a required field was added to a request

`task_type` is an open enum (`x-enum-open`). Adding a known value is not breaking. The property stays a string so generated clients keep accepting new values. Known values are listed in `x-task-type-values`.

Internal paths (`POST /v1/retrieve`, `GET /v1/events`, readiness, and the graph summary) may change without counting as a client break. A difference that is only internal passes when `docs/contracts/CHANGELOG.md` names the path. The decision-trace schema and the ops-event schema are internal in the same way. The episode record is client-visible.

`GET /v1/agents` must match `agents-v0.json`. Connector identity must match `connectors-v0.json`.

The Swift generator config still maps the OpenAPI component `Error` to `GatewayErrorEnvelope`.

## How to change a contract on purpose

1. Change the gateway or the model.
2. Regenerate the snapshots:

```bash
python scripts/contract_diff.py --update
```

`MIDPLANE_UPDATE_CONTRACTS=1` is the same switch.

3. If the diff was a client breaking change, add a section below that names the path or field and why.
4. If the diff was only an internal path, name that path in this file. A snapshot update is still the usual way to move the baseline.
5. Commit the snapshots and this file together.

`python scripts/contract_diff.py` with no flag prints the drift and exits non-zero on an undeclared client break, or on an internal change this file does not mention. `python -m midplane.ops.checks` runs that check, readiness, and the graph self-test. It does not open a network connection.

## 0.1.0 baseline

This baseline is the contract shipped with the continuous-development branch. It adds client health, the open `clearance` task type, roster `id` and `kind`, and the approval queue. It adds internal readiness, the graph summary, retrieval (already present), and the ops outbox. No field that 0.1.0 clients already required was removed.

Adding `not_executed` to the run status enum, the episode outcome enum, and the ops event type `midplane.run.not_executed` is additive. Existing `succeeded` and `run.completed` values stay. A Clearance run that never executes uses `not_executed` and `midplane.run.not_executed`, not `succeeded`.

## Consent record v0

`consent-record-v0.schema.json` is an internal schema for a stored consent row. It is not a client path. `training_use` and `export_authorized` are `const: false`. A consent record does not authorize training or export. The gate that reads it is specified in [the consent recorder](../architecture/consent-recorder.md).
