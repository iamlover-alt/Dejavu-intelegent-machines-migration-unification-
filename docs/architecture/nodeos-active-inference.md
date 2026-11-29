# NodeOS active inference

The mid-plane may ask a NodeOS field for advice before it picks a model. The field cannot act. `MIDPLANE_NODEOS` defaults off. With the flag off the router does not call the field, and `choose_model` keeps cost rank, then latency rank.

## What the neighbouring repos actually are

`iamlover-alt/dejavu` (tree `e47d40425d780ea3846b8e2b90b4d0e1f6374ac4`) is a browser simulation in `src/lib/nodeos/engine.ts`. A field is `createField`. `advance` walks four phases: predict, act, update, rest. Nodes carry a private belief, a prior, a precision, a surprise, and a free-energy scalar. Temporary cohorts (`HyperBrain`) form when nearby nodes agree and dissolve when they do not. The act phase sends a bounded number of messages and defers the rest. There is no HTTP API and no persistent hive.

`iamlover-alt/synthetic-brain-os` (tree `dee49cd9a1005a153f993ad104f2b22fbc06ecf8`) is a one-line README plus empty files (`ARCHITECTURE.md`, `BUILD_PLAN.md`, `extended_node_os.py`, `node_os_extended.py`, `node_os_prototype.py`). It describes a multi-agent runtime with Grok nodes, an oscillatory scheduler, and temporary HyperBrains. It does not export a callable interface.

This adapter does not import either tree. It copies the constraints those trees state: temporary cohorts, metered messages, and signals rather than a shared mind.

## Design

Before `choose_model`, and only when the flag is on, the router asks a `NodeOSField` for one `Advisory`:

- `decision_id` and `cohort_id` for this request
- `expected_free_energy`, `uncertainty`, and `precision` per candidate model
- how many messages were sent, the budget, and how many were deferred

The cohort lives in that return value. It is not written to a table. The next request gets a new id. `MIDPLANE_NODEOS_COHORT_TTL` defaults to 30 seconds. `MIDPLANE_NODEOS_MESSAGE_BUDGET` defaults to 4. Candidates past the budget are deferred and get no signal.

The default policy turns precision and free energy into a soft bonus, `precision / (1 + free energy)`, and subtracts it from the cost rank. Equal signals do not reorder `fake-small` ahead of `fake-large`. A strong prior can. A custom routing policy replaces this ranking and ignores the prior. If the field raises, the router keeps the unprioritized choice and records `nodeos_status: unavailable`. The exception text is not stored.

The episode trace for the router stores `nodeos_decision_id` and the numeric signals. A decision-trace row, when tracing is on, stores the decision id in the rationale. Beliefs, message bodies, and any `action` field are dropped before the trace is built.

`FakeNodeOSField` is the test double. It is deterministic and does not open a socket.

## Hard rules

- No permanent hive and no shared mind. The cohort is per request. Nothing in the field object retains members or beliefs across calls.
- Messages are counted and capped by the budget.
- Traces store signals and decision ids. They do not store raw shared state.
- The advisory has no method that starts a run, calls a tool, or writes an episode. Consequential work stays on the existing graph, the paper-only trading client, and the approval queue.

## Alternatives

1. **Call `dejavu`'s `advance` inside the router.** That pulls a UI simulation, a 6-dimensional belief, and a flocking step into the request path. The mid-plane would own a field it does not own. Rejected.
2. **Wait for `synthetic-brain-os` to grow an API, and block routing on it.** The package is empty, and a missing field would stop code review. Rejected. The flag stays off, and a field error does not change the route.
3. **Treat free energy as a hard gate** that refuses a route above a threshold. That lets the field veto a worker. The field would be choosing the action. Rejected. The number is a bonus on the existing sort.
4. **Log the belief vectors for debugging.** That stores shared latent state in the episode, which is the corpus other agents retrieve. Rejected.

## Open questions

- Who serves the real field, and what is the request path? Neither repo has an endpoint.
- Should candidates be model ids, as implemented, or the worker names (`code_review`, `schema_agent`, `clearance`)? The worker is already chosen by `resolve_worker` before the router runs. A signal on workers would have to move in front of the supervisor.
- What budget and TTL should production use? 4 messages and 30 seconds are local defaults.
- Does a Grok node in `synthetic-brain-os` mean a model call? If it does, it cannot run on the request path while tests are required to stay on the fake provider.
- Should a deferred candidate be invisible to the prior, as it is now, or receive an explicit high-uncertainty signal?
