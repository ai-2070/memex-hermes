# MemEX installed ✓

You've installed **memex-hermes**, an epistemic-memory provider — a typed, scored,
provenance-tracked belief graph (local, no API key).

## Finish setup

```bash
hermes memory setup        # select "memex" — installs memex-python, activates the provider
```

Or do it manually:

```bash
pip install memex-python
hermes config set memory.provider memex
```

## Then

- The agent gains two tools: **`recall`** (retrieve beliefs ranked by trust × salience,
  contradictions surfaced) and **`belief`** (`remember` / `why` / `contradict` /
  `supersede` / `forget` / `stats`).
- Inspect the graph anytime: `hermes memex stats`, `hermes memex export`.
- Configure (optional) under `plugins.memex` in `$HERMES_HOME/config.yaml`.

The belief graph lives at `$HERMES_HOME/memex/graph.json` and is covered by `hermes backup`.
