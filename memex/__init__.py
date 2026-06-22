"""MemEX — epistemic memory provider.

Backs the agent's cross-session memory with a typed, scored, provenance-tracked
graph (the ``memex`` library). Unlike a flat note store, every belief carries
three orthogonal 0..1 scores — **authority** (system trust), **conviction**
(author confidence), **importance** (salience) — and disagreements are kept as
``CONTRADICTS`` edges rather than silently overwritten. The agent can record
beliefs with provenance, retrieve them ranked by trust × salience (contradictions
surfaced), trace *why* it believes something, and supersede claims without
deleting history.

Pure and local: no API key, no network. The graph is one JSON file under the
active ``$HERMES_HOME`` (wire-compatible with the TypeScript ``@ai2070/memex``).

Config in ``$HERMES_HOME/config.yaml`` (profile-scoped):

    plugins:
      memex:
        graph_path: $HERMES_HOME/memex/graph.json   # omit for the default
        default_scope: user:hermes
        default_author: agent:hermes
        decay_interval: day                          # hour | day | week
        prefetch: true
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any, Dict, List, Optional

from agent.memory_provider import MemoryProvider
from hermes_cli.config import cfg_get
from tools.registry import tool_error

from .store import MEMORY_KINDS, SOURCE_KINDS, MemexBackend

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Tool schemas
# ---------------------------------------------------------------------------

RECALL_SCHEMA = {
    "name": "recall",
    "description": (
        "Retrieve what you BELIEVE about a topic from epistemic memory, ranked by a "
        "weighted blend of trust and salience — not just text similarity.\n\n"
        "Before answering questions about the user, their projects, prior decisions, or "
        "anything you may have recorded earlier, recall first.\n\n"
        "Each result carries authority (system trust), conviction (author confidence), "
        "and importance (salience now), plus its id. When two beliefs conflict, "
        "`contradictions: \"surface\"` returns both sides with `contradicted_by` populated "
        "so you can see the disagreement; `\"filter\"` keeps only the higher-scoring side."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Keywords to match in belief content/scope (optional; omit for a pure ranked pull)."},
            "scope": {"type": "string", "description": "Exact scope to restrict to, e.g. 'user:laz/general'."},
            "scope_prefix": {"type": "string", "description": "Scope prefix, e.g. 'project:cyberdeck/'."},
            "kinds": {"type": "array", "items": {"type": "string", "enum": list(MEMORY_KINDS)}, "description": "Restrict to these kinds."},
            "min_authority": {"type": "number", "description": "Drop beliefs below this trust floor (0..1)."},
            "weights": {
                "type": "object",
                "description": "Score weights (default {authority:0.6, importance:0.4}). Raise importance for an attention queue; raise authority for high-trust recall.",
                "properties": {
                    "authority": {"type": "number"},
                    "conviction": {"type": "number"},
                    "importance": {"type": "number"},
                },
            },
            "contradictions": {"type": "string", "enum": ["surface", "filter", "none"], "description": "Default 'surface'."},
            "decay": {"type": "boolean", "description": "Down-weight stale beliefs by age (default false)."},
            "limit": {"type": "integer", "description": "Max results (default 8)."},
        },
    },
}

BELIEF_SCHEMA = {
    "name": "belief",
    "description": (
        "Record and manage beliefs in epistemic memory. Every belief carries three "
        "0..1 scores you should set deliberately:\n"
        "• authority — how much the SYSTEM should trust it (a filing ≫ a rumor)\n"
        "• conviction — how sure the AUTHOR was when they said it\n"
        "• importance — how much it matters RIGHT NOW (salience)\n\n"
        "ACTIONS:\n"
        "• remember — store a belief the user would expect you to keep. Set `parents` to the "
        "ids of the beliefs it was derived from (provenance).\n"
        "• why — trace the provenance chain that justifies a belief (its support set).\n"
        "• contradict — record that two beliefs conflict (kept as data, both stay live).\n"
        "• supersede — a winner replaces a loser (restatement / correction / overrule): adds a "
        "SUPERSEDES edge and lowers the loser's authority WITHOUT deleting it.\n"
        "• forget — retract a belief; `cascade: true` also retracts everything derived from it.\n"
        "• stats — counts by kind / source / edges."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["remember", "why", "contradict", "supersede", "forget", "stats"]},
            "content": {"type": "string", "description": "The belief, for 'remember'."},
            "kind": {"type": "string", "enum": list(MEMORY_KINDS), "description": "What it is (default 'observation'). Use 'policy'/'trait' for durable user facts, 'hypothesis' for unverified."},
            "scope": {"type": "string", "description": "Namespacing key for 'remember', e.g. 'user:laz/general' or 'project:xyz'."},
            "authority": {"type": "number", "description": "System trust 0..1 (default 0.6)."},
            "conviction": {"type": "number", "description": "Author confidence 0..1."},
            "importance": {"type": "number", "description": "Current salience 0..1."},
            "source_kind": {"type": "string", "enum": list(SOURCE_KINDS), "description": "How it got here (default 'agent_inferred'; use 'user_explicit' for things the user stated)."},
            "parents": {"type": "array", "items": {"type": "string"}, "description": "Ids this belief is derived from (provenance)."},
            "id": {"type": "string", "description": "Target belief id for 'why' / 'forget'."},
            "id_a": {"type": "string", "description": "First belief id for 'contradict'."},
            "id_b": {"type": "string", "description": "Second belief id for 'contradict'."},
            "winner_id": {"type": "string", "description": "Surviving belief for 'supersede'."},
            "loser_id": {"type": "string", "description": "Superseded belief for 'supersede'."},
            "rationale": {"type": "string", "description": "Why they conflict ('contradict')."},
            "reason": {"type": "string", "description": "Why the winner supersedes the loser ('supersede')."},
            "cascade": {"type": "boolean", "description": "For 'forget': also retract dependents."},
        },
        "required": ["action"],
    },
}


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def _load_plugin_config() -> dict:
    try:
        from hermes_constants import get_hermes_home
        config_path = get_hermes_home() / "config.yaml"
        if not config_path.exists():
            return {}
        import yaml
        with open(config_path, encoding="utf-8-sig") as f:
            all_config = yaml.safe_load(f) or {}
        return cfg_get(all_config, "plugins", "memex", default={}) or {}
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# Provider
# ---------------------------------------------------------------------------

class MemexMemoryProvider(MemoryProvider):
    """Epistemic memory: a typed, scored, provenance-tracked belief graph."""

    def __init__(self, config: dict | None = None):
        self._config = config or {}
        self._backend: Optional[MemexBackend] = None
        self._prefetch_enabled = str(self._config.get("prefetch", True)).lower() not in ("false", "0", "no")
        self._maintenance_enabled = str(self._config.get("maintenance", True)).lower() not in ("false", "0", "no")
        self._agent_context = "primary"
        # Cached maintenance report, produced by the backgrounded queue_prefetch()
        # and consumed by the hot-path prefetch(). The lock keeps the (report,
        # version) pair consistent across the manager's worker thread and the
        # foreground thread; we own no thread of our own (the MemoryManager
        # serializes queue_prefetch/sync_turn on a single shared worker).
        self._lock = threading.Lock()
        self._report: Optional[Dict[str, Any]] = None
        self._report_version = -1

    @property
    def name(self) -> str:
        return "memex"

    def is_available(self) -> bool:
        # Local, no credentials — available iff the `memex` library is installed.
        try:
            import memex  # noqa: F401
            return True
        except Exception:
            logger.debug("memex library not importable; install `memex-python`")
            return False

    def get_config_schema(self) -> List[Dict[str, Any]]:
        from hermes_constants import display_hermes_home
        return [
            {"key": "graph_path", "description": "Belief-graph JSON path", "default": f"{display_hermes_home()}/memex/graph.json"},
            {"key": "default_scope", "description": "Default scope for new beliefs", "default": "user:hermes"},
            {"key": "default_author", "description": "Author recorded for agent-created beliefs", "default": "agent:hermes"},
            {"key": "decay_interval", "description": "Time-decay interval used by recall", "default": "day", "choices": ["hour", "day", "week"]},
            {"key": "maintenance", "description": "Background maintenance sweep (stale/contradiction/attention) surfaced in context", "default": "true", "choices": ["true", "false"]},
        ]

    def save_config(self, values: Dict[str, Any], hermes_home: str) -> None:
        from pathlib import Path
        config_path = Path(hermes_home) / "config.yaml"
        try:
            import yaml
            existing: dict = {}
            if config_path.exists():
                with open(config_path, encoding="utf-8-sig") as f:
                    existing = yaml.safe_load(f) or {}
            existing.setdefault("plugins", {})
            existing["plugins"]["memex"] = values
            with open(config_path, "w", encoding="utf-8") as f:
                yaml.dump(existing, f, default_flow_style=False)
        except Exception as exc:
            logger.warning("Failed to save memex config: %s", exc)

    def initialize(self, session_id: str, **kwargs) -> None:
        from hermes_constants import get_hermes_home
        hermes_home = str(kwargs.get("hermes_home") or get_hermes_home())

        default_path = f"{hermes_home}/memex/graph.json"
        graph_path = str(self._config.get("graph_path", default_path))
        graph_path = graph_path.replace("$HERMES_HOME", hermes_home).replace("${HERMES_HOME}", hermes_home)

        self._backend = MemexBackend(
            graph_path,
            default_scope=str(self._config.get("default_scope", "user:hermes")),
            default_author=str(self._config.get("default_author", "agent:hermes")),
            decay_rate=float(self._config.get("decay_rate", 0.05)),
            decay_interval=str(self._config.get("decay_interval", "day")),
            decay_type=str(self._config.get("decay_type", "exponential")),
        )
        self._session_id = session_id
        # "primary" | "subagent" | "cron" | "flush" — only sweep the user's
        # interactive graph, not transient/automated contexts.
        self._agent_context = str(kwargs.get("agent_context") or "primary")
        with self._lock:
            self._report = None
            self._report_version = -1
        logger.debug("MemEX memory initialized at %s (%d beliefs)", graph_path, self._backend.count())

    def system_prompt_block(self) -> str:
        if not self._backend:
            return ""
        total = self._backend.count()
        head = (
            "# Epistemic Memory (MemEX)\n"
            "You have a typed, scored belief graph that persists across sessions. "
            "Every belief has three 0..1 scores: authority (system trust), conviction "
            "(author confidence), importance (salience).\n"
        )
        if total == 0:
            return head + (
                "It's empty. As you learn durable facts about the user, their projects, and "
                "decisions, store them with `belief(action='remember', ...)` — set scores deliberately "
                "and link derived beliefs to their sources via `parents`.\n"
                "Before answering from memory, call `recall`."
            )
        return head + (
            f"{total} beliefs stored. Use `recall` before answering about the user/projects/past "
            "decisions; `belief(action='remember')` to store new ones (set `parents` for provenance); "
            "`belief(action='why')` to justify a claim; `contradict`/`supersede` to keep disagreements "
            "and corrections as data instead of overwriting."
        )

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        # Hot path — must stay fast: a query-driven recall plus the *cached*
        # maintenance block (computed off-thread in queue_prefetch). No scans here.
        if not self._backend:
            return ""
        blocks: List[str] = []

        if self._prefetch_enabled and query:
            try:
                results = self._backend.recall(
                    query=query, decay=True, contradictions="surface", limit=5,
                )
                if results:
                    lines = []
                    for r in results:
                        flag = " ⚠conflict" if r.get("contradicted_by") else ""
                        lines.append(
                            f"- [{r['kind']} a={r['authority']:.2f} i={_fmt(r['importance'])}]"
                            f" {r['content']}{flag}  ({r['id']})"
                        )
                    blocks.append("## Recalled beliefs (MemEX)\n" + "\n".join(lines))
            except Exception as exc:
                logger.debug("MemEX prefetch failed: %s", exc)

        maintenance = self._maintenance_block()
        if maintenance:
            blocks.append(maintenance)

        return "\n\n".join(blocks)

    def queue_prefetch(self, query: str, *, session_id: str = "") -> None:
        # Runs on the MemoryManager's shared background worker (off the hot path).
        # Recompute the read-only maintenance report only when the graph changed
        # since the last sweep (dirty check via the backend's mutation counter),
        # and only for the user's primary interactive context.
        if not (self._maintenance_enabled and self._backend) or self._agent_context != "primary":
            return
        try:
            version = self._backend.version()
            with self._lock:
                if version == self._report_version and self._report is not None:
                    return  # graph unchanged — nothing to recompute
            report = self._backend.health_report()
            with self._lock:
                self._report = report
                self._report_version = version
        except Exception as exc:
            logger.debug("MemEX maintenance sweep failed: %s", exc)

    def _maintenance_block(self) -> str:
        if not (self._maintenance_enabled and self._agent_context == "primary"):
            return ""
        with self._lock:
            report = self._report
        if not report:
            return ""
        lines: List[str] = []
        for s in report.get("stale", [])[:3]:
            miss = ", ".join(s["missing_parents"][:3])
            lines.append(f"- ⚠ stale (parents gone: {miss}): {s['content']}  ({s['id']})")
        for c in report.get("contradictions", [])[:3]:
            lines.append(f"- ⚠ unresolved contradiction: \"{c['a']['content']}\" ⟷ \"{c['b']['content']}\"")
        for a in report.get("attention", [])[:3]:
            lines.append(
                f"- 🔎 verify (a={a['authority']:.2f} i={_fmt(a['importance'])}): {a['content']}  ({a['id']})"
            )
        if not lines:
            return ""
        return (
            "## Memory maintenance (MemEX)\n"
            "Act on these: re-derive or forget stale beliefs, resolve contradictions "
            "with `belief(action='supersede')`, and verify the flagged low-trust items.\n"
            + "\n".join(lines)
        )

    def sync_turn(self, user_content, assistant_content, *, session_id: str = "", messages=None) -> None:
        # Beliefs are recorded explicitly via the `belief` tool (and mirrored from
        # built-in memory writes). Auto-capturing every raw turn would flood the
        # graph with low-signal observations, so this is intentionally a no-op.
        return

    def get_tool_schemas(self) -> List[Dict[str, Any]]:
        return [RECALL_SCHEMA, BELIEF_SCHEMA]

    def handle_tool_call(self, tool_name: str, args: Dict[str, Any], **kwargs) -> str:
        if not self._backend:
            return tool_error("MemEX memory is not initialized")
        if tool_name == "recall":
            return self._handle_recall(args)
        if tool_name == "belief":
            return self._handle_belief(args)
        return tool_error(f"Unknown tool: {tool_name}")

    def on_memory_write(self, action: str, target: str, content: str,
                        metadata: Optional[Dict[str, Any]] = None) -> None:
        """Mirror built-in MEMORY.md / USER.md writes into the belief graph."""
        if action not in ("add", "replace") or not (self._backend and content):
            return
        try:
            if target == "user":
                kind, source_kind, authority, scope = "trait", "user_explicit", 0.9, "user:hermes/profile"
            else:
                kind, source_kind, authority, scope = "observation", "observed", 0.7, "user:hermes/memory"
            self._backend.remember(
                content, kind=kind, scope=scope, authority=authority,
                source_kind=source_kind, author="system:memory-mirror",
            )
        except Exception as exc:
            logger.debug("MemEX memory_write mirror failed: %s", exc)

    def shutdown(self) -> None:
        # No thread of our own to join (the MemoryManager owns/serializes the
        # background worker); just drop state. queue_prefetch guards on None.
        self._backend = None
        with self._lock:
            self._report = None
            self._report_version = -1

    # -- tool handlers -------------------------------------------------------

    def _handle_recall(self, args: Dict[str, Any]) -> str:
        try:
            results = self._backend.recall(
                query=str(args.get("query", "")),
                scope=args.get("scope"),
                scope_prefix=args.get("scope_prefix"),
                kinds=args.get("kinds"),
                min_authority=args.get("min_authority"),
                weights=args.get("weights"),
                contradictions=str(args.get("contradictions", "surface")),
                decay=bool(args.get("decay", False)),
                limit=int(args.get("limit", 8)),
            )
            return json.dumps({"results": results, "count": len(results)}, ensure_ascii=False)
        except Exception as exc:
            return tool_error(str(exc))

    def _handle_belief(self, args: Dict[str, Any]) -> str:
        try:
            action = args["action"]
            be = self._backend

            if action == "remember":
                if not args.get("content"):
                    return tool_error("remember requires 'content'")
                view = be.remember(
                    args["content"],
                    kind=str(args.get("kind", "observation")),
                    scope=args.get("scope"),
                    authority=float(args.get("authority", 0.6)),
                    conviction=_opt_float(args.get("conviction")),
                    importance=_opt_float(args.get("importance")),
                    source_kind=str(args.get("source_kind", "agent_inferred")),
                    parents=args.get("parents"),
                )
                return json.dumps({"status": "remembered", "belief": view}, ensure_ascii=False)

            if action == "why":
                return json.dumps(be.why(_req(args, "id")), ensure_ascii=False)

            if action == "contradict":
                return json.dumps(
                    be.contradict(_req(args, "id_a"), _req(args, "id_b"), rationale=args.get("rationale")),
                    ensure_ascii=False,
                )

            if action == "supersede":
                return json.dumps(
                    be.supersede(_req(args, "winner_id"), _req(args, "loser_id"), reason=args.get("reason")),
                    ensure_ascii=False,
                )

            if action == "forget":
                return json.dumps(
                    be.forget(_req(args, "id"), cascade=bool(args.get("cascade", False))),
                    ensure_ascii=False,
                )

            if action == "stats":
                return json.dumps(be.stats(), ensure_ascii=False)

            return tool_error(f"Unknown action: {action}")

        except KeyError as exc:
            return tool_error(f"Missing required argument: {exc}")
        except Exception as exc:
            return tool_error(str(exc))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _fmt(value: Optional[float]) -> str:
    return f"{value:.2f}" if isinstance(value, (int, float)) else "-"


def _opt_float(value: Any) -> Optional[float]:
    return None if value is None else float(value)


def _req(args: Dict[str, Any], key: str) -> Any:
    if key not in args or args[key] in (None, ""):
        raise KeyError(key)
    return args[key]


# ---------------------------------------------------------------------------
# Plugin entry point
# ---------------------------------------------------------------------------

def register(ctx) -> None:
    """Register the MemEX memory provider with the plugin system."""
    ctx.register_memory_provider(MemexMemoryProvider(config=_load_plugin_config()))
