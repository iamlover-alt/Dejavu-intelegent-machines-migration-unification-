# Dev Guild role catalog v0

This document is the role catalog for the supervisor contract in the [Dev Guild workers](mid-plane.md#dev-guild-workers) section. A Dev Guild role is a worker subgraph. The supervisor selects a role. The router selects a model. The worker executes. `episode_writer` is the only node that writes an episode.

The machine-readable copy is [`midplane/dev_guild/catalog.yaml`](../../midplane/dev_guild/catalog.yaml). [`midplane/dev_guild/roles.py`](../../midplane/dev_guild/roles.py) loads and validates it. `MIDPLANE_DEV_GUILD_CATALOG` defaults off. This catalog does not change a running graph. Wiring it into `midplane/graph.py` is a [follow-up](#follow-up-wire-the-catalog-into-the-supervisor). That file, `pyproject.toml`, and the 90-day tracker stay untouched here.

> RECONCILE with `dev_guild_prompt_templates.md`

`dev_guild_prompt_templates.md` is not in this repository. A search of the tree finds no file by that name. The [90-day tracker](../plan/90-day-tracker.md) definition of done says every role in that file is registered as a worker subgraph. This catalog cannot close that sentence. It registers the roles this repository already defines. Roles that exist only in the missing file are not given names here. They stay unregistered placeholders until that file is reconciled. Inventing ids for it would put roles on the supervisor that the templates never named.

The registry index is the canonical list of registered roles. The `dev-guild-role-ids` fence repeats those ids. The `dev-guild-placeholder-ids` fence repeats `unknown_roles.ids`. The index, both fences, and the YAML have to name the same ids.

## Catalog format

One YAML document. `version` is `v0`. `templates_present` matches whether `dev_guild_prompt_templates.md` is on disk. `flag.default` is false.

| Field | Meaning |
| --- | --- |
| `id` | Worker subgraph name. Lowercase letters, digits, and underscores. Unique. |
| `kind` | `worker`. Product surfaces, ops rows, and client rows are not guild roles. |
| `status` | `defined` for a role this repo implements. `placeholder` for a named role that is not routable. |
| `purpose` | One sentence on the work product. |
| `task_type` | Router eligibility key. |
| `prompt_ref` | Key into the prompt the repo actually ships. The missing templates file still owns prompt text when it arrives. |
| `aliases` | Extra names the existing routers already accept. An alias is not a second role. |
| `inputs` / `outputs` | Name, type, required flag, and a short description. |
| `allowed_tools` | Allowlist. Empty is valid. |
| `safety` | Five booleans, all false, plus notes. See [Safety invariants](#safety-invariants). |
| `episode_source` | Provenance tag for a guild run. `dev_guild` on every role in this catalog. |
| `gateway_source` | Source the gateway stores when it starts the role, or empty when the gateway does not start it. |
| `persists_episode` | Whether the role's current graph reaches `episode_writer`. |
| `subgraph` | Module, node, whether that node is on the main supervisor, and the default node sequence. |
| `roster_id` | `GET /v1/agents` id when the roster already lists this role. |
| `defined_in` | Repo paths that define the role. The loader checks that each path is a file. |

`unknown_roles.policy` is `placeholder`. `unknown_roles.ids` lists placeholder role ids in catalog order. It is empty in v0 because the templates file is absent and this catalog refuses to invent ids. A future named placeholder is a role entry with `status: placeholder`, no tools, no main-supervisor node, no episode writer, and an id in that list. `active_registry` never returns a placeholder.

## Registry index

| id | status | kind | task_type | prompt_ref | episode_source | gateway_source | persists_episode | on_main_supervisor | roster_id | allowed_tools |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| code_review | defined | worker | code_review | code_review | dev_guild | app | true | true | none | none |
| schema_agent | defined | worker | schema_agent | schema_agent | dev_guild | dev_guild | true | true | schema-agent | lookup_schema, search_schemas, list_connectors, select_connectors, plan_utilization |
| website | defined | worker | website_design | website | dev_guild | none | false | false | none | none |

```dev-guild-role-ids
code_review
schema_agent
website
```

```dev-guild-placeholder-ids
```

## code_review

First Dev Guild worker, specified in the [first slice](first-slice.md) and named in the [Dev Guild section](mid-plane.md#dev-guild-workers). The prompt stand-in is `render_code_review_prompt` in `midplane/prompts/__init__.py`, `prompt_ref` `code_review`. The main graph node is `code_review`.

| | |
| --- | --- |
| Aliases already routed | `review`, `code-review` |
| Inputs | `role`, `repo`, `diff`, `instructions` |
| Outputs | `summary`, `findings` (`severity`, `detail`, `ref`), `confidence` |
| Allowed tools | none |
| Episode source tag | `dev_guild` |
| Gateway source | `app` on `POST /v1/runs` |
| Subgraph | `midplane.graph`: `supervisor` → `router` → `code_review` → `episode_writer` |

`run_review` defaults `source` to `dev_guild`. The gateway overrides that to `app` for a code-review run. The catalog keeps the guild tag and records the gateway override separately. With `MIDPLANE_RETRIEVAL` on, the main graph inserts `retrieve_context` before `code_review`. That flag defaults off, so the sequence above is the default path.

The slice tool allowlist is empty. `tool_allowlist()` in `midplane/graph.py` returns that empty tuple and rejects any tool, including a broker or trading tool.

## schema_agent

Dev Guild worker for schemas and connectors. The contract is the [schema agent doc](schema-agent.md). The prompt file is `midplane/prompts/schema_agent.md`, version `v0`, `prompt_ref` `schema_agent`. The main graph node is `schema_agent`.

| | |
| --- | --- |
| Aliases already routed | `schema`, `schema-agent` |
| Roster id | `schema-agent` |
| Inputs | `role`, `goal`, optional `constraints` (`allow_writes`, `allow_side_effects`, `real_money`, each defaulting false) |
| Outputs | `agent`, `agent_version`, `prompt_ref`, `prompt_version`, `goal`, `summary`, `schemas`, `connectors`, `excluded_connectors`, `strategies` |
| Allowed tools | `lookup_schema`, `search_schemas`, `list_connectors`, `select_connectors`, `plan_utilization` |
| Episode source tag | `dev_guild` |
| Gateway source | `dev_guild` |
| Subgraph | `midplane.graph`: `supervisor` → `router` → `schema_agent` → `episode_writer` |

The worker calls those five tools itself. The structured result comes from the registries. `select_connectors` drops a connector with `real_money: true`. A request that sets `real_money` true does not enable live trading. Write and side-effect capabilities stay off unless the caller opens them. The default is closed.

Retrieval for this worker, when `MIDPLANE_RETRIEVAL` is on, loads documents inside the node. The graph edges stay the sequence above.

## website

Dev Guild worker for Squarespace design. The contract is the [website agent doc](../agents/website-agent.md). `midplane/guild/registry.py` already registers `WorkerSpec` `website` with task type `website_design`, an empty tool list, and `prompt_ref` `website`. This catalog records that role. It does not replace `midplane/guild/registry.py`, and the guild graph does not read this catalog.

| | |
| --- | --- |
| Aliases already routed on the guild graph | `website_design`, `squarespace`, `website_agent` |
| Roster id | none |
| Inputs | `action` (`audit`, `write_copy`, `implementation_guide`), plus `text`, `role`, `snapshot`, `page`, `brief`, or `target` as that action requires |
| Outputs | `action`, `worker`, `result` (the rule-core object), `provider` |
| Allowed tools | none |
| Episode source tag | `dev_guild` on guild state |
| Gateway source | none |
| Persists an episode | no |
| Subgraph | `midplane.guild.graph`: `supervisor` → `router` → `website` |

The rule core produces the result. The provider hook cannot replace it unless it echoes it. `provider_from_env` accepts only the fake provider. An implementation guide sets `executed` false. The worker does not change DNS, buy a plan, or sign in. Trading copy stays paper-only.

The main supervisor does not select `website`. `resolve_worker` leaves that role unrouted. The guild graph also does not call `episode_writer`. Both facts are recorded here so a later wiring change has to say so on purpose.

## Placeholder roles

`dev_guild_prompt_templates.md` is not in this repository. This catalog does not invent role ids for it. Any role that file names, and that is absent from the registry index, is an unregistered placeholder. A placeholder is not routed, has no tools, and stays out of `active_registry` while the flag is on. The placeholder fence is empty on purpose.

## Not guild roles

These names show up beside the guild and stay out of the catalog.

| Name | What it is |
| --- | --- |
| `clearance` | A main-graph route and a neighbour integration. `resolve_worker` returns it for role `clearance` or `clearance_workflow`, and for `task_type` `clearance`. It is not named as a Dev Guild worker. |
| `supervisor`, `router`, `episode_writer` | Graph nodes. `episode_writer` is the only episode writer. It is not a role. |
| `retrieve_context` | A retrieval node inserted on the code-review path when `MIDPLANE_RETRIEVAL` is on. |
| Roster rows whose `kind` is `surface`, `ops`, or `client` | Product and operator identities in `roster.json`: `bot-builder`, `storefront`, `front-desk`, `grok-bot`, `money-desk`, `skeptic-lab`, `neutral-ops`, `platform-architect`, `ghost-engineer`, `ios-studio`. |
| Trading control | An external service. Paper mode, hard limits, and the kill switch stay in that service. No guild role receives a trading tool or broker credentials. |

## GET /v1/agents

`load_roster()` in `midplane/gateway/app.py` reads `midplane/gateway/roster.json`. The handler returns that list in file order, paginated by `name`. Each row is `id`, `name`, `title`, `kind`, and `status`. `kind` is an open string. Current kinds are `surface`, `worker`, `ops`, and `client`.

The handler does not read this catalog and does not read worker subgraphs. The only Dev Guild worker on the roster is `schema-agent` (`kind: worker`), which this catalog records as `schema_agent`. `code_review` and `website` are not roster rows.

This change does not edit `roster.json`. A roster edit would change the HTTP list clients already page through.

## How the supervisor routes today

Two supervisors exist. Neither consults this catalog.

**Main graph** (`resolve_worker` in `midplane/graph.py`). The role string is stripped, lowercased, and hyphens become underscores.

1. `code_review` or `review` selects `code_review`. An explicit code-review role stays on that worker when the text mentions a schema.
2. `schema_agent` or `schema` selects `schema_agent`. `schema-agent` matches because the hyphen is normalized.
3. `clearance` or `clearance_workflow`, or `task_type` `clearance`, selects `clearance`. That route is outside this catalog.
4. Any other explicit role stays unrouted. `website` is in this group on the main graph.
5. An empty role, `auto`, or `question` selects `schema_agent` when `goal`, `instructions`, or `question` contains `schema`, `connector`, or `integration`.
6. Otherwise the task stays unrouted.

The supervisor writes a one-step plan whose step is the selected worker. The router then chooses a model for that step's task type and records task type, cost, latency, and confidence. The worker runs. `episode_writer` runs on success and on failure.

**Guild graph** (`is_website_request` in `midplane/guild/routing.py`, supervisor in `midplane/guild/graph.py`).

1. Role `website`, `website_design`, `squarespace`, or `website_agent` selects `website`.
2. Text that matches a website, Squarespace, or design-target pattern selects `website`.
3. Any other task errors as an unsupported role. The run ends. No episode is written.

The guild router ranks models for task type `website_design`.

The target, once a follow-up wires this catalog, is the contract in the [Dev Guild section](mid-plane.md#dev-guild-workers): the supervisor reads registered roles, chooses a role id, the router uses that role's `task_type`, and the worker is the compiled subgraph. v0 does not implement that read.

## What stays off by default

`MIDPLANE_DEV_GUILD_CATALOG` defaults off. `catalog_enabled()` is false when the variable is unset, empty, `0`, `false`, `no`, or `off`. It is true for `1`, `true`, `yes`, or `on`. While it is off, `active_roles()` and `active_registry()` return nothing. `load_catalog()` still validates the file so tests and an operator can inspect it.

Turning the flag on changes those two return values only. No graph, gateway handler, export command, or existing guild registry imports this module. A run with the flag on follows the same nodes as a run with the flag off.

These neighbouring switches also stay at their current defaults. This catalog does not set them.

| Switch | Default | What stays idle |
| --- | --- | --- |
| `MIDPLANE_DEV_GUILD_CATALOG` | off | The supervisor does not read this registry. |
| `MIDPLANE_RETRIEVAL` | off | `retrieve_context` stays off the code-review path. Schema-agent retrieval stays off. |
| `MIDPLANE_APPROVALS` | off | Gated steps are not approved or executed. |
| `MIDPLANE_NODEOS` | off | The advisory prior is not consulted. |
| `MIDPLANE_RAIL_EVENTS_URL` | unset | The ops webhook does not start. |
| `CLEARANCE_CONSENT_MODE` | `block` | A missing consent holds the step. |
| Website `MIDPLANE_MODEL_PROVIDER` | `fake` | The website worker rejects any other provider. |
| Schema constraints | all false | Writes, side effects, and `real_money` stay closed. |
| Training export | operator CLI | No role is given a tool that runs the export. |

## Safety invariants

The loader rejects a catalog that breaks any of these. They are checks on the data, not a new runtime gate.

- `episode_source` is `dev_guild` on every role.
- Each safety boolean is false: `broker_credentials`, `trading_tool`, `bypass_consent`, `bypass_training_export`, `real_money`.
- A tool name cannot contain `broker`, `trading`, `exchange`, `alpaca`, `binance`, `ccxt`, `oanda`, `credential`, `secret`, `api_key`, `bypass_consent`, `skip_consent`, `training_export`, or `export_episode`.
- Role ids are unique. Aliases are unique and do not reuse a role id.
- A placeholder cannot carry tools, a main-supervisor node, an episode writer, or `defined_in` paths.
- `flag.default` is false.

Trading stays paper-only. Broker credentials stay inside the trading control service. No role in this catalog can place an order, receive a broker key, skip consent, or start a training export. The approval queue's refusal of brokerage and live-money payloads is unchanged.

## Follow-up: wire the catalog into the supervisor

Do this in a later change. This change does not edit `midplane/graph.py`. That file is in the merge-queue conflict set, and the catalog has to land without touching it.

1. Keep today's `resolve_worker` and `is_website_request` as the path while `MIDPLANE_DEV_GUILD_CATALOG` is off. Call `active_registry()` only when the flag is on.
2. When the flag is on, select a role id from that registry. Pass the role's `task_type` to the router. Invoke the compiled subgraph named by `subgraph.node`. Leave `episode_writer` as the only writer.
3. Decide whether `website` joins the main graph. Today it lives on `midplane.guild.graph` and does not write an episode. Moving it means adding a node, an edge, and an episode write. Record that decision before editing the graph.
4. Leave `clearance` outside the guild catalog unless a later spec names it as a guild role.
5. Leave `roster.json` alone unless a contract change adds `code_review` or `website` to `GET /v1/agents`.
6. When `dev_guild_prompt_templates.md` arrives, add its roles. A role the file names and this repo does not implement is `status: placeholder` with the safety booleans false. A role the file renames replaces the id here. The templates file wins on prompt text.
7. Keep the tool checks. Do not put a broker client, a consent bypass, or a training-export tool on a `WorkerSpec`.
8. Package `catalog.yaml` in the wheel by extending `package-data` in `pyproject.toml`. That file is also in the conflict set, so v0 loads the YAML beside the module via `Path(__file__)`, which is enough for the editable install CI uses.

## Open questions

| # | Question | Why it is open |
| --- | --- | --- |
| 1 | Which role ids does `dev_guild_prompt_templates.md` name, and where is the file? | It is not in this repository. v0 refuses to invent the missing ids. |
| 2 | Should `website` join the main supervisor and write an episode, or stay on `midplane/guild/graph.py`? | The two graphs disagree today. This change does not pick a side in code. |
| 3 | Should `GET /v1/agents` grow `code_review` and `website`, or stay a product roster that overlaps the guild only on `schema-agent`? | The roster and the catalog are different lists. A roster edit changes the HTTP contract. |
| 4 | Which `source` should a gateway code-review episode train under, `app` or `dev_guild`? | The gateway stores `app`. The guild tag on the role is `dev_guild`. The flywheel partitions datasets by `source`. |
| 5 | When the flag turns on, does the supervisor replace `resolve_worker`, or only consult the catalog for roles that function already returns? | v0 does not wire the flag into the graph, so the question is still open. |

## Related documents

- [Mid-plane architecture](mid-plane.md)
- [First vertical slice](first-slice.md)
- [Schema agent](schema-agent.md)
- [Website agent](../agents/website-agent.md)
- [Gateway API v0](../api/gateway-v0.md)
- [Integration points](integration-points.md)
