# Episode schema

Canonical contract for one mid-plane episode. This document closes the reconciliation the other architecture notes mark as `RECONCILE with episode_schema.sql` and `RECONCILE with episode_example.json`.

| Record | File |
| --- | --- |
| Table | [`episode_schema.sql`](../../episode_schema.sql) at the repository root |
| Payload | [`episode_example.json`](../../episode_example.json) at the repository root |
| Python row | `Episode` in `midplane/store.py` |
| JSON Schema | `contracts/snapshots/episode-record-v0.schema.json`, generated from `EPISODE_COLUMNS` |
| Writer | `episode_writer` in `midplane/graph.py`, through `canonical_episode_fields` |

`migrations/001_episodes.sql` and `migrations/003_episode_indexes.sql` stay in place. They are the historical forward-only chain. Together they name the same columns, types, checks, and indexes as `episode_schema.sql`. Stores apply the canonical file.

The gateway OpenAPI document is unchanged. iOS reads `episode_id`. The stored primary key remains `run_id`. Those two strings are the same value.

`docs/plan/risk-register.md` is not on `main`. No risk-register edit.

## Columns

Every column is `NOT NULL`. Postgres types are the table of record. SQLite stores `jsonb` as `text` and `double precision` as `real`. The JSON values are the same on both.

| Column | Postgres | JSON | Python | Notes |
| --- | --- | --- | --- | --- |
| `run_id` | `text` primary key | string | `str` | One row per run. Upsert replaces that row. Gateway field name is `episode_id`. |
| `source` | `text` | string | `str` | `dev_guild`, `trading`, or `app`. |
| `inputs` | `jsonb` | object | `dict` | The graph `task`. |
| `plan` | `jsonb` | object | `dict` | Supervisor plan. |
| `tool_calls` | `jsonb` | array | `list` | Ordered tool calls. Empty is valid. |
| `model_choices` | `jsonb` | array | `list` | Route record and model attempts. The route object lives here, not in its own column. |
| `outputs` | `jsonb` | object | `dict` | Worker result. A non-object result is stored as `{"value": ...}`. |
| `cost` | `jsonb` | object | `dict` | `input_tokens`, `output_tokens`, `total_usd`, `by_model`. |
| `latency_ms` | `integer` | integer | `int` | Sum of node durations. |
| `outcome` | `text` | string | `str` | `success`, `error`, or `not_executed`. |
| `quality_score` | `double precision` | number | `float` | Scorer output. Application range is `[0, 1]`. `1.0` stays reserved for a later judge. |
| `trace` | `jsonb` | array | `list` | Ordered events. Each event has `node`, `event`, `outcome`, `latency_ms`, and `at`. |
| `score_version` | `text` default `stub-v0` | string | `str` | Scorer that wrote `quality_score`. The default writer persists `heuristic-v0`. |
| `created_at` | `text` default `''` | string | `str` | UTC `YYYY-MM-DDTHH:MM:SS.ffffffZ` on new writes. |

Indexes, all `IF NOT EXISTS`:

| Index | Supports |
| --- | --- |
| `episodes_source_quality_score_idx` | `source` plus `min_score` |
| `episodes_source_created_at_idx` | `source` plus `--since` |
| `episodes_created_at_run_id_idx` | newest-first pages and the cursor |

`created_at` sorts as text because the writer uses a fixed-width UTC form. Trace `at` uses that same form.

## Payload shape

`episode_example.json` is a representative `code_review` success payload. A live run does not have to equal its sample strings or its score. It has to match the shape:

- The same top-level keys, in column order, with the same JSON kinds.
- `source` and `outcome` inside the SQL checks.
- `cost` containing exactly `input_tokens` (integer), `output_tokens` (integer), `total_usd` (number), and `by_model` (object).
- `quality_score` in `[0, 1]`.
- `score_version` a non-empty string. The default writer stores `heuristic-v0`.
- `created_at` matching `YYYY-MM-DDTHH:MM:SS.ffffffZ`.
- `trace` a list of objects. Every event has the keys shared by every example event. The `episode_writer` / `end` event also has `node_sequence`, `model_choices`, `tokens`, and `cost`. Each `at` uses the same timestamp form.

Worker-specific objects (`inputs`, `plan`, `outputs`, and the objects inside `model_choices`) stay objects or arrays. Their inner keys depend on the worker.

## Drifts found and how they were resolved

1. **The named artifacts were not in the repo.** Docs called `episode_schema.sql` the table of record and `episode_example.json` the payload of record. Neither file existed. Resolution: both files are checked in at the repository root. Stores apply the SQL file. The writer persists a payload that matches the example's shape.

2. **The table was split.** `migrations/001_episodes.sql` and `POSTGRES_EPISODES_DDL` create the row without `score_version` or `created_at`. `migrations/003_episode_indexes.sql` adds those columns and the indexes. The SQLite `CREATE` already included both columns. Resolution: the canonical `CREATE` includes every column. `001` and `003` stay as the historical chain and are checked for equality with the canonical file. `apply_episode_schema` creates a fresh table, or adds the missing columns and indexes on a table that already ran `001`.

3. **The illustrative JSON was short.** `docs/architecture/mid-plane.md` shows an episode without `score_version` or `created_at`, with `quality_score` `0.5` and `cost` `{}`. Resolution: `episode_example.json` is the payload of record. It includes the flywheel fields and the four cost keys. The mid-plane snippet stays an illustration.

4. **`outcome` disagreed with the first-slice illustration.** That illustration allows `success` and `error`. Migration `001`, the episode-record schema, and the writer also allow `not_executed`, which clearance writes. Resolution: the canonical check keeps all three values. Dropping `not_executed` would reject rows the graph already stores and would narrow the client-visible episode record.

5. **`run_id` and `episode_id` are different names for one value.** The table, `Episode`, and `episode-record-v0` use `run_id`. `EpisodeResponse`, `EpisodeSummary`, and the iOS client use `episode_id`. The gateway sets `episode_id` from `run_id`. Resolution: storage keeps `run_id`. OpenAPI is unchanged. The contract test locks that projection: the response fields are the storage fields, with `run_id` presented as `episode_id`.

6. **`quality_score` has no SQL range.** The scorers write a float in `[0, 1]` and leave `1.0` unused. The column is `double precision` with no `CHECK`. The JSON Schema says `number` and does not set a minimum or maximum. Resolution: the range stays an application rule in the scorers and in the payload check. This change does not add a `CHECK`, so a database does not start rejecting scores the previous schema accepted.

7. **`score_version` default is `stub-v0` while the writer stores `heuristic-v0`.** Resolution: the default stays `stub-v0`. That is the label for a row that received the column through `ADD COLUMN`, which is what the flywheel doc already says about migrated rows. New writer calls store `scorer.version`. The example uses `heuristic-v0` because that is the default writer.

8. **`created_at` default is an empty string.** `ADD COLUMN ... NOT NULL` on a populated table needs a default. The flywheel's real value is a UTC timestamp. Resolution: the default stays `''` for that backfill. The writer stores `episode_timestamp()` when the run has no timestamp. This change does not rewrite existing empty values.

9. **Trace `at` and `created_at` used two UTC spellings.** `created_at` used `YYYY-MM-DDTHH:MM:SS.ffffffZ`. Node traces used `datetime.isoformat()`, which ends in `+00:00`. Clearance events already used the `Z` form. Resolution: timestamps written onto the episode trace use `episode_timestamp()`, so one episode uses one form. Gateway run records and SSE `at` values are unchanged. OpenAPI describes those as a UTC timestamp and does not pin a pattern.

10. **`cost` was an empty object in the illustration and a four-key object in the writer.** Resolution: the four keys are the canonical cost. The writer fills anything missing with zeros before insert. Keys other than those four are not stored.

11. **Postgres `jsonb` / `double precision` and SQLite `text` / `real`.** Resolution: column names and JSON values match. `apply_episode_schema` rewrites the two type names on SQLite only. JSON columns round-trip through `json.dumps` / `json.loads`.

12. **Graph fields that are not columns.** `thread_id` stays on the checkpoint. `error` is reflected in `outcome` and the trace. `route` is the `kind=route` object inside `model_choices`. `retrieval` is not an episode column. The state field `task` is stored as `inputs`. Resolution: this change adds no columns. New columns would widen the client-visible episode record.

13. **Gateway field types are wider than the SQL checks.** OpenAPI types `source` and `outcome` as strings, without the SQL enums. Resolution: the OpenAPI file and the Swift client contract are left as they are.

14. **`episode-record-v0` describes columns, not the inside of `cost` or `trace`.** Resolution: the snapshot stays the column contract. Nested shape lives in `episode_example.json`. The snapshot was not tightened, so the client schema does not gain new required nested fields.

## Migration plan

`apply_episode_schema(connection, dialect)` in `midplane/episode_schema.py` is the apply step.

- Dialect `postgres` or `postgresql` runs `episode_schema.sql`.
- Dialect `sqlite` runs the same statements after the type rewrite. `ADD COLUMN` runs only when `pragma table_info` shows the column is absent, so a second apply does not fail on SQLite versions that reject a duplicate add.
- `CREATE TABLE IF NOT EXISTS`, `ADD COLUMN IF NOT EXISTS`, and `CREATE INDEX IF NOT EXISTS` make the Postgres script idempotent.
- The script is forward-only. It does not drop, rename, or rebuild the table, and it does not update existing `created_at` or `score_version` values.
- `SqliteEpisodeStore` and `PostgresEpisodeStore` call it when they open. Tests use SQLite. Postgres uses the same file when the process opens a Postgres store.
- A database that already applied `001` and `003` sees the `CREATE` and `ALTER` as no-ops and the indexes as no-ops.
- A database that only applied `001` gains `score_version` (`stub-v0`) and `created_at` (`''`), then the indexes. Existing rows stay.

The Docker image copies `episode_schema.sql` and `episode_example.json` next to the package so the gateway process can apply the file. No new service is introduced.

Export defaults are unchanged. Training export stays an operator command. Trading control is untouched.

## Acceptance criteria

1. `apply_episode_schema` on a fresh SQLite database creates the canonical columns, checks, and indexes. Running it again does not change the table or a row written in between. `not_executed` is accepted. A `source` outside the check is rejected.
2. Applying it to a table shaped like `001` (no `score_version`, no `created_at`) adds those columns and the indexes, and keeps the existing row. The backfill values are `stub-v0` and `''`.
3. `episode_writer` on a successful `code_review` run and on a run where both models fail persists a payload that matches `episode_example.json`'s shape. Reading the row back yields the same payload.
4. A contract test fails if `episode_schema.sql`, `migrations/001_episodes.sql` plus `migrations/003_episode_indexes.sql`, `episode_example.json`, `Episode`, and `episode-record-v0` disagree on names, types, nullability, or the `source` / `outcome` checks. It also fails if the gateway episode models or `openapi/midplane-v0.yaml` stop being the `episode_id` projection of that row.

## Open questions

These are decisions for the platform owner. This change does not guess them.

1. Should a later migration add a SQL `CHECK` that `quality_score` is in `[0, 1]`, and a column for judge reasoning? Both stay application-level until then.
2. Should rows whose `created_at` is still the `''` backfill be rewritten to a real timestamp, or does that sentinel stay?
3. Should a later gateway revision also return `run_id` on the episode body, or does the iOS client keep receiving only `episode_id`?

## Related documents

- [Episode flywheel v0](episode-flywheel.md)
- [First vertical slice](first-slice.md)
- [Mid-plane architecture](mid-plane.md)
- [Gateway API v0](../api/gateway-v0.md)
- [90-day tracker](../plan/90-day-tracker.md)
