# Dejavú Intelligent Machines — Unified AI Platform mid-plane

This repository is the home of the **mid-plane**: the persistent digital identity layer of the Dejavú Intelligent Machines Unified AI Platform.

The mid-plane gives every platform run a durable identity — what was asked, which agent ran, which models and tools were used, what it cost, and how it turned out — and keeps that identity available to the rest of the platform. Three surfaces sit on it:

- **Dev Guild** — AI coding agents that do the engineering work. Each agent is a worker subgraph under a hierarchical supervisor.
- **Trading** — the trading bot that funds the platform. Operation is paper-only until hard external controls allow anything else. Real-money actions stay behind those controls. Agents reach trading only by calling an external trading control service.
- **iOS apps** — product surfaces. They start runs and read the resulting identity. The agent runtime stays on the mid-plane.

Every graph run writes one **episode**. The episode database is the closed-loop corpus for training and eval.

The [first vertical slice](docs/architecture/first-slice.md) is implemented in the `midplane` package: `supervisor` → `router` → `code_review` → `episode_writer`.

## Run the first slice

```bash
python -m pip install -e ".[dev]"
python -m midplane.run --diff path/to/change.diff
```

The command prints the episode id. With no API key it uses the built-in fake model provider and writes episodes to `sqlite:///midplane_episodes.sqlite`. Override the database with `--database` or `MIDPLANE_DATABASE_URL` (`sqlite:///...` or `postgres://...`).

`MIDPLANE_MODEL_PROVIDER=openai` or `anthropic` selects a real provider. Those modes read `OPENAI_API_KEY` or `ANTHROPIC_API_KEY`, and they require `MIDPLANE_PRIMARY_MODEL` (optional `MIDPLANE_FALLBACK_MODEL`). Apply `migrations/001_episodes.sql` before using Postgres, and install the Postgres driver with `pip install -e ".[postgres]"`.

Routing thresholds, when you want to override the defaults: `MIDPLANE_MAX_COST`, `MIDPLANE_MAX_LATENCY_MS`, `MIDPLANE_MIN_CONFIDENCE`.

`MIDPLANE_SCORER` chooses the episode quality scorer. Leave it unset to keep `heuristic-v0`. Set it to `rubric-v1` to score with the [quality rubric](docs/architecture/quality-rubric.md). The export command is the same either way.

## Run the gateway

One command, with Postgres and a dev API key printed in the logs:

```bash
docker compose up --build
```

The same start is `sh scripts/dev-up.sh`. The contract and the iOS checklist are in [docs/api/gateway-v0.md](docs/api/gateway-v0.md). `GET /healthz` needs no key. Other `/v1` routes use the bearer key from the seed line `dev api key:`.

On a shared or hosted process, start the public wrapper so `/docs`, `/redoc`, and `/openapi.json` also require a key, and so the phone-friendly UI at `/app` is available:

```bash
python -m midplane.gateway.public
```

Sign in at `/app` by pasting a bearer token. The server prefers an HttpOnly, Secure (on HTTPS), SameSite=Lax cookie. If the browser (including an iOS in-app webview) does not send that cookie back, the page keeps the token in this tab only (`sessionStorage`) and sends `Authorization: Bearer`. That fallback is readable by XSS, so `/app` is served with a strict Content-Security-Policy and no inline script or style. A 401 from a dashboard API call returns to the sign-in form. `render.yaml` describes a free Render web service; SQLite on the instance is ephemeral and resets when the service sleeps or is redeployed.

Export scored episodes for training (SQLite by default, or `DATABASE_URL`):

```bash
python -m midplane.export --since 2026-11-01T00:00:00.000000Z --min-score 0.5 --source dev_guild --out train.jsonl
```

The JSONL shape is documented in [docs/architecture/episode-flywheel.md](docs/architecture/episode-flywheel.md).

## Export disjoint train and eval sets

```bash
python -m midplane.export --out-dir out/ --eval-fraction 0.2 --min-score 0.5
```

Writes `train.jsonl` and `eval.jsonl` in that same JSONL shape. The split is a deterministic hash of `--seed` and `run_id`, so the sets are disjoint and an episode keeps its set across exports. `--since`, `--min-score`, `--source`, and `--outcome` filter first. Pass `--out` for one file, or `--out-dir` for the split.

## Doc map

| Document | What it decides |
| --- | --- |
| [Mid-plane architecture](docs/architecture/mid-plane.md) | Supervisor, model routing, shared state, the episode flywheel, Dev Guild workers, the trading boundary, observability, the iOS surface, and open questions |
| [First vertical slice](docs/architecture/first-slice.md) | What to build first: supervisor → router → code-review worker → `episode_writer`, plus acceptance criteria and a test plan |
| [Gateway API v0](docs/api/gateway-v0.md) | The HTTP contract an iOS app can build against, including auth v0 and the iOS checklist |
| [Episode flywheel v0](docs/architecture/episode-flywheel.md) | Postgres episodes, heuristic score, JSONL export, and `GET /v1/episodes` |
| [Quality rubric v1](docs/architecture/quality-rubric.md) | Weighted deterministic episode score, off unless `MIDPLANE_SCORER=rubric-v1` |
| [Schema agent](docs/architecture/schema-agent.md) | Schema and connector registries, utilization plans, and the schema-agent worker |
| [Retrieval layer](docs/architecture/retrieval.md) | Local embedder, episode / schema / trace stores, chaining, and `POST /v1/retrieve` |
| [Integration points](docs/architecture/integration-points.md) | Contracts for iOS Studio, Clearance, Rail, and NodeOS. Neighbours keep their domains |
| [NodeOS active inference](docs/architecture/nodeos-active-inference.md) | Optional advisory prior. Ephemeral cohorts, metered messages, no actions |
| [Contract changelog](docs/contracts/CHANGELOG.md) | How to regenerate snapshots and which changes are breaking |
| [Multi-agent readiness](docs/status/multi-agent-readiness.md) | What is ready, stubbed, and blocked |
| [90-day tracker](docs/plan/90-day-tracker.md) | Placeholder milestones. Replace the rows from `dejavu_90day_plan.xlsx` |
| [Website agent](docs/agents/website-agent.md) | Dev Guild Squarespace worker: audit, copy, and an implementation guide |

## How to read

1. [Mid-plane architecture](docs/architecture/mid-plane.md) for the decisions.
2. [First vertical slice](docs/architecture/first-slice.md) for the build order and the tests that prove it.
3. [90-day tracker](docs/plan/90-day-tracker.md) for the placeholder plan skeleton.
4. [Website agent](docs/agents/website-agent.md) for the Squarespace Dev Guild worker.

## Website agent

The website agent is a Dev Guild worker for Squarespace design. It audits a structured site snapshot, writes page copy from a brief, and returns an ordered implementation guide for déjàvuintelligentmachines.com. It does not buy a plan, change DNS, or call an external service. Behavior and tests are in the [website agent doc](docs/agents/website-agent.md).

```bash
python -m pip install -e ".[dev]"
python -m pytest
```

## Invariants

- One episode is written at the end of every graph run, including failed runs.
- Provenance on every episode is `dev_guild`, `trading`, or `app`.
- Trading actions go through the external trading control service. Broker credentials stay in that service. Paper mode, hard limits, and the kill switch are enforced there, outside the LLM.
- Registered Dev Guild workers are `code_review` and `schema_agent`. `clearance` is an adapter route, not a guild worker. Clearance keeps its workflow.

## External artifacts

The team already holds the artifacts below. They are the source of truth for the details they own. They are not vendored in this repository, so this README links only to documents that exist here. Where a section depends on an artifact, that section is marked `RECONCILE with <artifact>`, and the artifact wins over any illustrative snippet in these docs.

| Artifact | What it owns |
| --- | --- |
| `episode_schema.sql` | The `episodes` table |
| `episode_example.json` | The canonical episode payload |
| `langgraph_nodes_pseudocode.py` | Node behavior |
| `langgraph_state_management.md` | State fields and checkpointing |
| `dev_guild_prompt_templates.md` | Guild role list and prompts |
| `trading_control_service_spec.md` | Trading control service contract |
| `trading_risk_mitigation.md` | Trading risk controls |
| `risk_register.md` | Platform risk register |
| `integration_guide.md` | iOS and service integration |
| `dejavu_90day_plan.xlsx` | 90-day plan of record |
