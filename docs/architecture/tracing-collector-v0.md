# Tracing collector and span export contract v0

This document is the v0 contract for [Open Question #13](mid-plane.md#open-questions) in `docs/architecture/mid-plane.md`: which tracing collector the mid-plane uses if `integration_guide.md` does not name one.

The default answer is fail-closed and local-only. `MIDPLANE_TRACING_COLLECTOR_ENABLED` defaults off. `MIDPLANE_TRACING_SINK` defaults to `none`. With the flag off, export is a no-op: no files are written and no network sockets are opened, even if a path or endpoint is present in config.

> RECONCILE with `integration_guide.md` if that external team artifact names a specific collector, span schema, or metric names. If it does, that artifact wins and this contract is updated before any sink is turned on.

This change does not edit the graph, `episode_writer`, `decision_traces`, the training exporter, or trading controls. A later wiring change may call the collector after a run. Until then the module is a library a test can import.

## Relationship to open drafts

This contract has no hard import dependency on other open pull requests.

- It composes **downstream** of Observability v0 ([pull request #35](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/35)). That draft records in-process traces and metrics. This collector, when enabled, exports a sanitized span envelope. It does not replace the in-process recorder and does not require that branch to be merged.
- Retention & Redaction v0 ([pull request #37](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/37)) remains the pre-export strip for episode rows. This collector never reads an episode row and never writes one.
- `decision_traces` and training exports stay untouched. A span export is not a training dataset and does not authorize one.

Span names and the privacy boundary follow the closed sets in Observability v0. Attribute keys add the metadata fields this export path needs (`episode_id`, `task_type`, `status_code`, `error_type`, `score_version`, `contract_version`) and keep the Observability v0 keys that are already metadata-only (`thread_id`, `role`, `status`, token counts).

## Feature flags and sink modes

| Variable | Default | Rule |
| --- | --- | --- |
| `MIDPLANE_TRACING_COLLECTOR_ENABLED` | off | unset, empty, `off`, `0`, `false`, `no`, or any other value: no-op. `on`, `1`, `true`, `yes`: active |
| `MIDPLANE_TRACING_SINK` | `none` | `none`, `jsonl_file`, or `otlp_http`. Any other value is rejected fail-closed |
| `MIDPLANE_OTLP_ENDPOINT` | unset | Required only when the sink is `otlp_http` and export is active |
| `MIDPLANE_OTLP_ALLOW_INSECURE` | off | `1` permits `http://` to a non-localhost host, for local development only |
| `MIDPLANE_TRACING_JSONL_PATH` | unset | Required only when the sink is `jsonl_file` and export is active |

Checked-in `config/tracing_collector.yaml` sets `enabled: false` and `sink: "none"`. Environment variables overlay that file. An unset enable flag leaves the YAML value in force, which is off.

Sink modes:

| Sink | Behavior |
| --- | --- |
| `none` | Default. Fail-closed and local-only. Export returns success with zero spans written |
| `jsonl_file` | Append-only local JSONL of sanitized envelopes. `$0` cost. Works offline |
| `otlp_http` | Vendor-neutral OpenTelemetry OTLP/HTTP JSON `POST` to `/v1/traces`. Compatible with a self-hosted OpenTelemetry Collector, Jaeger, Tempo, or Phoenix. No vendor lock-in |

`otlp_http` requires `https://` for every non-localhost endpoint unless `MIDPLANE_OTLP_ALLOW_INSECURE=1` is set. Localhost (`localhost`, `127.0.0.1`, `::1`) may use `http://` for a collector on the same machine. Config never stores secrets or auth header values. `headers_env` maps a header name to the **environment variable name** that holds the value at export time.

`sample_rate` is `1.0` in the checked-in file and is inactive while export is disabled. After William confirms a rate, a value in `[0, 1]` samples by a stable hash of `run_id`.

## Closed span names and attribute allowlist

Span names are a closed set, aligned with Observability v0:

- `midplane.run`
- `midplane.node.supervisor`
- `midplane.node.router`
- `midplane.node.retrieve_context`
- `midplane.node.code_review`
- `midplane.node.schema_agent`
- `midplane.node.clearance`
- `midplane.node.episode_writer`
- `midplane.node.website`
- `midplane.model_call`
- `midplane.tool_call`
- `midplane.approval`

A span whose name is outside this set is dropped. It is not renamed and it is not exported.

Attributes are a closed set of metadata keys:

`run_id`, `episode_id`, `thread_id`, `source`, `task_type`, `role`, `outcome`, `node`, `model_id`, `tool_name`, `approver_role`, `latency_ms`, `status`, `status_code`, `error_type`, `score_version`, `cost_usd`, `contract_version`, `input_tokens`, `output_tokens`, `cached_tokens`.

Any other key is stripped. Keys matching a forbidden pattern are stripped even if a caller tried to allowlist them: `prompt`, `completion`, `secret`, `token`, `password`, `authorization`, `api_key`, `brief`, `handoff`, `face`, `voice`, `recording`, `likeness`, `pii`, `email`, `phone`.

The collector builds from the allowlist. It does not start from a raw payload and delete fields. Explicitly forbidden on every span:

- Prompt text and completion or output text
- Raw tool arguments
- API keys, tokens, secrets, passwords, and authorization headers
- PII, including email addresses and phone numbers
- Faces, voices, recordings, and likeness
- Clearance briefs and handoffs

Allowed keys still lose a value that looks like a secret, an email, a phone number, or a string longer than 256 characters. Approvers are a role id only.

## Reliability and non-blocking guarantee

Collector failures MUST NEVER fail a mid-plane run or alter an episode row. `TracingCollector.export` catches every sink error, records it on `ExportResult`, and returns. It does not raise into the caller.

Bounds:

- `max_spans_per_envelope`: 256. Extra spans are dropped and counted
- `timeout_seconds`: 2.0 for OTLP HTTP
- Counters: `exported_count`, `dropped_count`, `error_count`

OTLP HTTP uses an injectable transport callable. Tests pass a fake. CI never opens a socket. The default transport is `urllib.request` and is unused while the flag is off.

## What this change does not do

- No edit to `docs/architecture/mid-plane.md`, the graph, `episode_writer`, `decision_traces`, or `python -m midplane.export`
- No new dependency, no paid service, no network call in CI
- No trading-control change and no training-export enablement
- No hook from `episode_writer` into this collector. Wiring is a later change, after William picks a sink

## Open decisions for William

1. Preferred sink and backend: `jsonl_file` local-only, a self-hosted OTLP collector, or a managed vendor.
2. Trace retention window and sampling rate.
3. Hosting target if self-hosted OTLP is chosen (for example a Dell PowerEdge T430, or a Render sidecar).

Until those are answered, the checked-in config stays `enabled: false`, `sink: "none"`, `jsonl_path: null`, `otlp_endpoint: null`, and `headers_env: {}`.

## Related documents

- [Mid-plane architecture](mid-plane.md#observability)
- [Observability v0](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/35) (in-process traces; open draft)
- [Retention and redaction v0](https://github.com/iamlover-alt/Dejavu-intelegent-machines-migration-unification-/pull/37) (open draft)
