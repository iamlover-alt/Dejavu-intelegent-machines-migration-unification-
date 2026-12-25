# LangGraph state and checkpointer contract v0

This document is the v0 contract for [Open Question #1](mid-plane.md#open-questions) in `docs/architecture/mid-plane.md`: frozen state fields, reducers, and the checkpointer backend.

The local authority for field names, reducer annotations, and node read/write keys is `midplane/state.py`. The local authority for graph compilation is `midplane/graph.py`. Both files still carry `RECONCILE` notes.

> RECONCILE with `langgraph_state_management.md`

`langgraph_state_management.md` remains the team artifact of record. If that document names a different field, reducer, backend, TTL, or namespace rule, the artifact wins and this contract is updated before the graph is rewired. Until that reconciliation, this file freezes the v0 shape the code already runs, plus the fail-closed backend policy a later wiring change must obey.

`MIDPLANE_CHECKPOINTER_ENABLED` defaults off. This change does not edit `midplane/graph.py`. With the flag off, `build_graph` still compiles with LangGraph's in-memory `MemorySaver`, keyed by `thread_id`, exactly as the first slice does today. Trading stays paper-only. Training exports stay gated. `CLEARANCE_CONSENT_MODE=block` stays intact. The OpenAPI document and the client Error envelope are unchanged.

## Feature flag

`checkpointer_enabled_from_env` reads `MIDPLANE_CHECKPOINTER_ENABLED`.

| Value after strip and lowercasing | Enabled |
| --- | --- |
| `1`, `true`, `yes`, `on` | yes |
| missing, empty, or any other string | no |

The default is off. Loading `config/state_checkpointer_policy.yaml` is always allowed so tests can validate the file. The flag is the switch a later wiring change reads before it asks `resolve_checkpointer` for a durable backend. Turning the variable on does not by itself change graph compilation, open a database, or persist a checkpoint.

With the flag off, `resolve_checkpointer` returns a `MemorySaver` and ignores backend, DSN, path, and environment. That is the current runtime.

## Canonical `MidPlaneState`

One typed state object travels through the graph. The v0 field list is exactly the keys of `MidPlaneState` in `midplane/state.py`:

| Field | Type | Reducer | Who sets it |
| --- | --- | --- | --- |
| `run_id` | `str` | last-write-wins | caller, at graph entry |
| `thread_id` | `str` | last-write-wins | caller; checkpoint key |
| `source` | `dev_guild` \| `trading` \| `app` | last-write-wins | caller |
| `task` | `dict` | last-write-wins | caller |
| `plan` | `dict` | last-write-wins | `supervisor` |
| `route` | `dict` | last-write-wins | `router` |
| `model_choices` | `list[dict]` | append-only `operator.add` | `router`, workers |
| `tool_calls` | `list[dict]` | append-only `operator.add` | workers |
| `output` | `dict` | last-write-wins | worker, then `episode_writer` |
| `cost` | `dict` | last-write-wins | worker, then `episode_writer` |
| `latency_ms` | `int` | last-write-wins | each node adds its duration into the running total |
| `outcome` | `success` \| `error` \| `null` | last-write-wins | worker, supervisor, or `episode_writer` |
| `quality_score` | `float` \| `null` | last-write-wins | `episode_writer` |
| `score_version` | `str` \| `null` | last-write-wins | `episode_writer` |
| `created_at` | `str` \| `null` | last-write-wins | `episode_writer` |
| `trace` | `list[dict]` | append-only `operator.add` | every node |
| `error` | `str` \| `null` | last-write-wins | the node that failed |
| `retrieval` | `dict` | last-write-wins | `schema_agent` or `retrieve_context` when retrieval is on |

`latency_ms` is last-write-wins at the reducer layer. Each node reads the current total and writes the new sum. That is a node convention, not an append reducer.

Two identifiers stay distinct, matching the [shared state](mid-plane.md#shared-state-and-checkpoints) decision:

| Id | Role |
| --- | --- |
| `thread_id` | Checkpoint key. Resume and debug use it. |
| `run_id` | Episode key. One run, one episode. A retry of the same run upserts that episode. |

> RECONCILE with `langgraph_state_management.md`

If the team artifact adds, removes, or renames a field, `MidPlaneState`, this table, and `validate_state_contract` change together.

## Reducer semantics

Append-only fields use `Annotated[..., operator.add]`. A node returns only the new items. LangGraph concatenates them onto the prior list, so two nodes cannot overwrite each other's history.

| Field | Reducer |
| --- | --- |
| `model_choices` | append-only `operator.add` |
| `tool_calls` | append-only `operator.add` |
| `trace` | append-only `operator.add` |

Every other `MidPlaneState` field is last-write-wins. A node that writes `plan`, `route`, `output`, `cost`, `latency_ms`, `outcome`, `quality_score`, `score_version`, `created_at`, `error`, `retrieval`, `run_id`, `thread_id`, `source`, or `task` replaces the previous value.

A last-write-wins field annotated with `operator.add`, or an append-only field missing `operator.add`, fails `validate_state_contract`.

## Node read/write boundary

`NODE_CONTRACTS` in `midplane/state.py` is the v0 boundary. A node may read only the keys on its `reads` TypedDict and may write only the keys on its `writes` TypedDict. Every key on either side must already exist on `MidPlaneState`. An undeclared key fails closed.

| Node | Reads | Writes |
| --- | --- | --- |
| `supervisor` | `source`, `task` | `plan`, `trace`, `latency_ms`, `error`, `outcome` |
| `router` | `plan` | `route`, `model_choices`, `trace`, `latency_ms`, `error`, `outcome` |
| `code_review` | `task`, `route` | `output`, `model_choices`, `tool_calls`, `cost`, `latency_ms`, `trace`, `outcome`, `error` |
| `schema_agent` | `task`, `route` | `output`, `model_choices`, `tool_calls`, `cost`, `latency_ms`, `trace`, `outcome`, `error`, `retrieval` |
| `episode_writer` | `run_id`, `source`, `task`, `plan`, `model_choices`, `tool_calls`, `output`, `cost`, `latency_ms`, `outcome`, `trace`, `error`, `created_at` | `trace`, `latency_ms`, `outcome`, `output`, `cost`, `quality_score`, `score_version`, `created_at` |

`retrieve_context` and `clearance` run on the compiled graph. They are not yet entries in `NODE_CONTRACTS`. Adding them is a later contract change, after the team artifact names those nodes.

> RECONCILE with `langgraph_nodes_pseudocode.py`
>
> RECONCILE with `langgraph_state_management.md`

`validate_state_contract(state_cls=MidPlaneState, node_contracts=NODE_CONTRACTS)` returns a `StateContractReport`. The report is `ok` only when:

1. Every required v0 field is present on `state_cls`.
2. `state_cls` declares no key outside that required set.
3. `model_choices`, `tool_calls`, and `trace` use append-only `operator.add`.
4. Every other state field is last-write-wins.
5. Every `NODE_CONTRACTS` read key and write key exists on `state_cls`.
6. No node contract names an undeclared key.

Failure cases the tests cover: a missing field, a wrong reducer, and an undeclared node write key.

## Pluggable checkpointer backend

Operational memory is a checkpointer that snapshots graph state after each node so a run can resume. Training memory stays the `episodes` table. Checkpoints may expire. Episodes are the long-lived record.

The backend is selected behind a typed interface. v0 names three backends:

| Backend | Role | Required connection setting |
| --- | --- | --- |
| `memory` | Local and test. LangGraph `MemorySaver`. This is what `main` runs today. | none |
| `sqlite` | Durable file target for a later wiring change. | path (`MIDPLANE_CHECKPOINTER_PATH`) |
| `postgres` | Durable server target, in the same database family as `episodes`, keyed by `thread_id`. | DSN (`MIDPLANE_CHECKPOINTER_DSN`, or `MIDPLANE_DATABASE_URL` as a fallback name) |

`resolve_checkpointer(env=..., policy=...)` returns a deterministic `CheckpointerResolution`. It does not open a live Postgres server. A later slice may construct `SqliteSaver` or `PostgresSaver` from the resolved path or DSN. v0 only decides whether that construction would be allowed.

Resolution order:

1. Flag off → `MemorySaver`, `enabled=false`, `backend=memory`, reason `flag_off`.
2. Flag on → load and validate the policy, then read `MIDPLANE_ENV` and `MIDPLANE_CHECKPOINTER_BACKEND`.
3. Unknown backend → `CheckpointerConfigError`.
4. `memory` in an environment that disallows it, without the explicit test override → `CheckpointerConfigError`.
5. `sqlite` without a path, or `postgres` without a DSN → `CheckpointerConfigError`.
6. `memory` permitted → `MemorySaver`.
7. `sqlite` or `postgres` with the required path or DSN → a resolution that names the durable target and does not connect.

The slice default on `main`, used only while `langgraph_state_management.md` is unreconciled, stays the in-memory saver so the CLI and CI do not need a database server.

> RECONCILE with `langgraph_state_management.md`

If that document names Postgres as the production checkpointer, this policy already treats `postgres` as the production default backend. Wiring it into `build_graph` is a later change, and only after the flag is allowed on.

## Fail-closed rules

When `MIDPLANE_CHECKPOINTER_ENABLED` is on, resolution fails closed. There is no silent fallback from a misconfigured durable backend to `MemorySaver`.

| Condition | Result |
| --- | --- |
| Unknown backend name | `CheckpointerConfigError` |
| `MIDPLANE_ENV=production` (or `prod`) requesting `memory` without `MIDPLANE_CHECKPOINTER_ALLOW_MEMORY` | `CheckpointerConfigError` |
| `sqlite` requested without `MIDPLANE_CHECKPOINTER_PATH` | `CheckpointerConfigError` |
| `postgres` requested without `MIDPLANE_CHECKPOINTER_DSN` and without `MIDPLANE_DATABASE_URL` | `CheckpointerConfigError` |
| Unknown `MIDPLANE_ENV` | `CheckpointerConfigError` |
| Policy file missing, unreadable, or schema-invalid | `CheckpointerConfigError` |
| Policy `enabled` is not `false` in the checked-in v0 file | `CheckpointerConfigError` |

`MIDPLANE_CHECKPOINTER_ALLOW_MEMORY` is the explicit test override. It is accepted only as `1`, `true`, `yes`, or `on`. Production memory without that override is refused even when the flag is on.

Flag-off resolution never raises for a missing DSN. The current graph keeps `MemorySaver`.

## Thread and run namespace isolation

A checkpoint is addressed by `thread_id` plus `run_id`. Resume uses `thread_id`. The episode identity stays `run_id`.

Rules:

- Two runs with different `thread_id` values never share a checkpoint namespace.
- Two runs that reuse a `thread_id` still carry distinct `run_id` values on the state payload. A resume that finds a checkpoint whose `run_id` does not match the caller's `run_id` fails closed. It does not continue the other run.
- A lookup that omits `thread_id` fails closed. There is no global checkpoint scan.
- Checkpoints are not copied across `source` values.

v0 does not implement the durable store. The isolation rule is part of the contract a later saver must keep. The current `MemorySaver` path already keys `graph.invoke` by `thread_id`.

## Secret hygiene

Checkpoint payloads must not store bearer tokens, API keys, or broker credentials. `scrub_checkpoint_payload(payload, policy=...)` walks mappings and lists and replaces any denied key's value with `[REDACTED]`. Matching is case-insensitive. Nested keys are scrubbed. The helper returns a copy. It does not mutate the caller's object.

Denied names and patterns live in `config/state_checkpointer_policy.yaml`. The v0 denylist covers at least:

- `authorization`, `bearer`, `api_key`, `apikey`, `access_token`, `refresh_token`, `token`
- `secret`, `password`, `private_key`, `client_secret`
- `broker_key`, `broker_secret`, `broker_credentials`, `alpaca_key`, `alpaca_secret`
- patterns for `*api*key*`, `*secret*`, `*password*`, `*token*`, `*credential*`, `*broker*`

A scrubbed payload is what a later durable saver may persist. Episodes remain a separate record with their own export gates. This helper does not enable training exports.

Graphs still do not embed broker SDKs, broker keys, or exchange URLs. The trading control service stays the only authorizer, and it stays paper-only.

## Retention and TTL

Checkpoints are operational. v0 TTL bounds:

| Bound | Seconds | Meaning |
| --- | --- | --- |
| default TTL | `86400` | One day after the last write, a checkpoint is eligible to expire |
| minimum TTL | `300` | A configured TTL below five minutes is rejected |
| maximum TTL | `604800` | A configured TTL above seven days is rejected |

Episode rows are outside this TTL. Expiring a checkpoint does not delete the episode for the same `run_id`. Confirmed per-source retention windows, if they differ from these bounds, follow the retention contract once that work lands.

> RECONCILE with `langgraph_state_management.md`

If the team artifact names a different TTL, the artifact wins.

A TTL outside `[min_ttl_seconds, max_ttl_seconds]`, or a non-integer TTL, fails policy load.

## Policy file

`config/state_checkpointer_policy.yaml` is the machine-readable v0 policy. `load_state_checkpointer_policy` reads it with `yaml.safe_load`. Unknown keys are rejected. Required top-level keys:

- `schema_version`: exact `state-checkpointer-policy/v0`
- `policy_version`
- `enabled`: must be `false` in v0
- `fail_closed`: must be `true`
- `allowed_backends`: `memory`, `sqlite`, `postgres`
- `default_backend`
- `environments`: `local`, `test`, `production`
- `secret_field_denylist`
- `secret_field_patterns`
- `retention`
- `namespace`

Each environment entry names `default_backend`, `allow_memory`, and `require_durable`. Production sets `allow_memory: false` and `require_durable: true`. Local and test allow `memory`.

## What this change does not do

- It does not change `midplane/graph.py` compilation. Flag off keeps `MemorySaver`.
- It does not open Postgres or SQLite for checkpoints.
- It does not change trading controls. Trading stays paper-only.
- It does not enable training exports or change consent enforcement.
- It does not change `openapi/midplane-v0.yaml` or the client Error envelope.
- It does not deploy, publish, or spend money.

## Related documents

- [Mid-plane architecture](mid-plane.md)
- [First vertical slice](first-slice.md)
- [Episode flywheel](episode-flywheel.md)
