"""CLI commands for the MemEX memory plugin.

Exposed as ``hermes memex <subcommand>`` when memex is the active provider:

    hermes memex stats     # counts by kind / source / edge kind
    hermes memex path      # print the graph file path
    hermes memex export    # print the graph JSON to stdout (pretty)
"""

from __future__ import annotations

from pathlib import Path


def _resolve_graph_path() -> Path:
    from hermes_constants import get_hermes_home
    from hermes_cli.config import cfg_get, load_config

    hermes_home = str(get_hermes_home())
    cfg = load_config() or {}
    configured = cfg_get(cfg, "plugins", "memex", "graph_path", default=None)
    path = str(configured) if configured else f"{hermes_home}/memex/graph.json"
    path = path.replace("$HERMES_HOME", hermes_home).replace("${HERMES_HOME}", hermes_home)
    return Path(path)


def memex_command(args) -> None:
    """Handler dispatched by argparse for `hermes memex ...`."""
    sub = getattr(args, "memex_command", None)
    path = _resolve_graph_path()

    if sub == "path":
        print(path)
        return

    if not path.exists():
        print(f"No MemEX graph yet at {path}")
        return

    if sub == "export":
        print(path.read_text(encoding="utf-8"))
        return

    if sub == "stats":
        try:
            from memex import get_stats, parse
        except Exception:
            print("memex library not installed (pip install memex-python)")
            return
        state = parse(path.read_text(encoding="utf-8"))
        st = get_stats(state)
        print(f"MemEX graph: {path}")
        print(f"  beliefs: {st.items.total}  (with parents: {st.items.with_parents}, root: {st.items.root})")
        if st.items.by_kind:
            print("  by kind:        " + ", ".join(f"{k}={v}" for k, v in sorted(st.items.by_kind.items())))
        if st.items.by_source_kind:
            print("  by source kind: " + ", ".join(f"{k}={v}" for k, v in sorted(st.items.by_source_kind.items())))
        print(f"  edges: {st.edges.total} (active: {st.edges.active})")
        if st.edges.by_kind:
            print("  edge kinds:     " + ", ".join(f"{k}={v}" for k, v in sorted(st.edges.by_kind.items())))
        return

    print("Usage: hermes memex <stats|path|export>")


def register_cli(subparser) -> None:
    """Build the `hermes memex` argparse tree.

    Called by discover_plugin_cli_commands() at argparse setup time.
    """
    subs = subparser.add_subparsers(dest="memex_command")
    subs.add_parser("stats", help="Show belief-graph statistics")
    subs.add_parser("path", help="Print the graph file path")
    subs.add_parser("export", help="Print the graph JSON to stdout")
    subparser.set_defaults(func=memex_command)
