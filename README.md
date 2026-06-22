# memex-hermes

**An epistemic-memory provider for [Hermes Agent](https://github.com/nousresearch/hermes).** Gives the agent a typed, scored, provenance-tracked **belief graph** instead of flat notes — powered by [`memex-python`](https://pypi.org/project/memex-python/) (a faithful port of [`@ai2070/memex`](https://www.npmjs.com/package/@ai2070/memex)).

> Vector search tells you what is **similar**. MemEX tells you what you **believe**.

Every belief the agent stores records *who said it, why it believes it, what it conflicts with, and how confident it is*. Pure and local — no API key, no network. The graph is one JSON file under your Hermes profile.

---

## Why

Flat memory stores text and answers *"what did I write about X?"*. That breaks down the moment the question is **epistemic**: *what should I believe about X*, given rumors, retractions, corrections, and contradictions? memex-hermes adds the structure that question needs:

- **Three orthogonal 0..1 scores** per belief — `authority` (system trust), `conviction` (author confidence), `importance` (salience now). Recall ranks by a weighted blend, so *"trusted but stale"* and *"unverified but urgent"* are distinct, retrievable states.
- **Contradictions are data.** Conflicting beliefs are linked, not overwritten; recall can **surface** both sides (flagged) or **filter** to the stronger one.
- **Provenance.** Beliefs link to the `parents` they were derived from; `belief action=why` reconstructs the support chain back to root observations.
- **Supersession without deletion.** A correction/restatement adds a `SUPERSEDES` edge and lowers the loser's trust but keeps it queryable — *"what did we believe before?"* still has an answer.

---

## Install

Requires Hermes Agent and `git`.

```bash
hermes plugins install ai-2070/memex-hermes
hermes memory setup        # select "memex" (installs memex-python, sets the provider)
```

`hermes memory setup` installs the `memex-python` dependency and writes `memory.provider: memex` to your config. To do it by hand instead:

```bash
pip install memex-python
hermes config set memory.provider memex
```

> Only one external memory provider is active at a time. Selecting `memex` replaces any previously active provider.

### Manual install (no `hermes plugins`)

Clone into your Hermes plugins directory and install the dependency:

```bash
git clone https://github.com/ai-2070/memex-hermes "$HERMES_HOME/plugins/memex"
pip install memex-python
hermes config set memory.provider memex
```

---

## Configuration

All optional — sensible defaults apply. Set in `$HERMES_HOME/config.yaml` under `plugins.memex`:

```yaml
plugins:
  memex:
    graph_path: $HERMES_HOME/memex/graph.json   # belief-graph JSON file
    default_scope: user:hermes                  # scope for new beliefs when unspecified
    default_author: agent:hermes                # author recorded for agent-created beliefs
    decay_interval: day                         # recall time-decay: hour | day | week
    prefetch: true                              # auto-recall relevant beliefs each turn
```

---

## Tools the agent gets

| Tool | What it does |
|------|--------------|
| **`recall`** | Retrieve beliefs ranked by *trust × salience* (not similarity). Keyword / scope / kind filters, optional time-decay, contradictions **surfaced** (`contradicted_by`) or **filtered**. |
| **`belief`** | Manage beliefs: `remember` (with scores + `parents`), `why` (provenance chain), `contradict`, `supersede`, `forget` (optional `cascade`), `stats`. |

### Tool argument examples

```jsonc
// Store a durable user fact with explicit scores
{ "action": "remember", "content": "Prefers Python over TypeScript",
  "kind": "trait", "scope": "user:laz/profile", "source_kind": "user_explicit",
  "authority": 0.9, "conviction": 0.9, "importance": 0.6 }

// Recall about a topic, seeing any disagreements
{ "query": "deploy process", "contradictions": "surface", "limit": 5 }

// A correction supersedes the old belief without erasing it
{ "action": "supersede", "winner_id": "<new-id>", "loser_id": "<old-id>",
  "reason": "user corrected the staging URL" }
```

A belief's `kind` is one of `observation · assertion · assumption · hypothesis · derivation · simulation · policy · trait`; its `source_kind` is one of `user_explicit · observed · derived_deterministic · agent_inferred · simulated · imported`.

---

## CLI

When `memex` is the active provider:

```bash
hermes memex stats     # counts by kind / source / edge kind
hermes memex path      # print the graph file path
hermes memex export    # dump the graph JSON
```

---

## How it works

memex-hermes implements Hermes's `MemoryProvider` ABC and stores everything in a single MemEX `GraphState`, serialized to JSON (byte-compatible with the TypeScript `@ai2070/memex`, so the graph is portable across implementations). Writes are atomic (temp file + rename). The graph lives under `$HERMES_HOME`, so `hermes backup` captures it automatically.

- `prefetch` runs a decayed, contradiction-aware recall each turn and injects the top beliefs.
- `system_prompt_block` teaches the model the three-score model and when to record/recall.
- `on_memory_write` mirrors built-in `MEMORY.md` / `USER.md` writes into the belief graph.

Beliefs are recorded **explicitly** via the `belief` tool (and the memory-write mirror) — raw turns are not auto-captured, to keep the graph high-signal.

---

## Storage layout

```
$HERMES_HOME/
├── config.yaml                 # plugins.memex config
└── memex/
    └── graph.json              # the belief graph (atomic writes; .corrupt backup on parse failure)
```

---

## Development

```bash
pip install memex-python pytest
# The tests need the Hermes Agent package importable. Point at your checkout:
HERMES_AGENT_PATH=/path/to/hermes-agent pytest -q
```

The suite spins up the provider against a temp `HERMES_HOME` and exercises remember → recall → why → contradict → supersede → forget, plus the on-disk round-trip. It skips automatically if Hermes or `memex-python` isn't importable.

---

## License

Apache-2.0 — see [LICENSE](LICENSE). Matches `memex-python` and `@ai2070/memex` upstream.
