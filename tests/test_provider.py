"""End-to-end tests for the MemEX Hermes memory provider.

Loads *this repo's* plugin files the same way Hermes loads a user-installed
provider (synthetic package + preloaded submodules), against a throwaway
``HERMES_HOME``. Skips automatically when the Hermes Agent package or
``memex-python`` isn't importable.

Run::

    HERMES_AGENT_PATH=/path/to/hermes-agent pytest -q
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_DIR = REPO_ROOT / "memex"

# The plugin package directory is named ``memex`` — same as the import name of the
# memex-python *library*. When pytest runs from the repo root, the root is on
# sys.path and ``memex/`` would shadow the library. Drop the repo root (and the
# cwd "" entry) so ``import memex`` resolves to the installed library, mirroring
# production where the plugin loads under a namespaced package and never as
# top-level ``memex``.
_ROOT_STR = str(REPO_ROOT)
sys.path[:] = [p for p in sys.path if os.path.abspath(p or os.getcwd()) != _ROOT_STR]

import pytest  # noqa: E402


def _locate_hermes() -> bool:
    """Make the Hermes Agent package importable, if we can find it."""
    try:
        import agent.memory_provider  # noqa: F401
        return True
    except Exception:
        pass

    candidates = []
    env = os.environ.get("HERMES_AGENT_PATH")
    if env:
        candidates.append(Path(env))
    candidates += [
        REPO_ROOT.parent / "memex-python" / "hermes-agent",
        REPO_ROOT.parent / "hermes-agent",
        REPO_ROOT.parent / "hermes",
    ]
    for c in candidates:
        if c and (c / "agent" / "memory_provider.py").exists():
            sys.path.insert(0, str(c))
            try:
                import agent.memory_provider  # noqa: F401
                return True
            except Exception:
                continue
    return False


_HERMES_OK = _locate_hermes()
try:
    import memex  # noqa: F401
    _MEMEX_OK = True
except Exception:
    _MEMEX_OK = False

pytestmark = pytest.mark.skipif(
    not (_HERMES_OK and _MEMEX_OK),
    reason="requires Hermes Agent (set HERMES_AGENT_PATH) and memex-python",
)


def _load_repo_provider():
    """Load the provider from this repo's files as a user-style plugin package."""
    ns = "_memex_hermes_test"
    pkg = f"{ns}.memex"

    if ns not in sys.modules:
        spec = importlib.machinery.ModuleSpec(ns, None, is_package=True)
        spec.submodule_search_locations = []  # type: ignore[attr-defined]
        sys.modules[ns] = importlib.util.module_from_spec(spec)

    pkg_spec = importlib.util.spec_from_file_location(
        pkg, str(PLUGIN_DIR / "__init__.py"),
        submodule_search_locations=[str(PLUGIN_DIR)],
    )
    assert pkg_spec and pkg_spec.loader
    mod = importlib.util.module_from_spec(pkg_spec)
    sys.modules[pkg] = mod

    # Preload submodules so the package's relative imports resolve.
    for sub in ("store", "cli"):
        sub_spec = importlib.util.spec_from_file_location(f"{pkg}.{sub}", str(PLUGIN_DIR / f"{sub}.py"))
        assert sub_spec and sub_spec.loader
        sub_mod = importlib.util.module_from_spec(sub_spec)
        sys.modules[f"{pkg}.{sub}"] = sub_mod
        sub_spec.loader.exec_module(sub_mod)

    pkg_spec.loader.exec_module(mod)

    captured = {}

    class _Ctx:
        def register_memory_provider(self, provider):
            captured["provider"] = provider

    mod.register(_Ctx())
    return captured["provider"]


@pytest.fixture()
def provider(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    prov = _load_repo_provider()
    assert prov is not None and prov.name == "memex"
    assert prov.is_available() is True
    prov.initialize(session_id="t1", hermes_home=str(tmp_path), platform="cli")
    yield prov
    prov.shutdown()


def _call(prov, tool, **args):
    return json.loads(prov.handle_tool_call(tool, args))


def test_tools_exposed(provider):
    names = {t["name"] for t in provider.get_tool_schemas()}
    assert names == {"recall", "belief"}


def test_remember_and_recall(provider):
    out = _call(provider, "belief", action="remember", content="coffee was 190F",
                kind="observation", scope="case:x", authority=0.95, importance=0.7)
    assert out["status"] == "remembered"
    res = _call(provider, "recall", query="coffee", limit=5)
    assert res["count"] >= 1
    assert any("coffee" in r["content"] for r in res["results"])


def test_provenance_why(provider):
    obs = _call(provider, "belief", action="remember", content="700 prior complaints",
                kind="observation", scope="case:x", authority=0.9)["belief"]
    hyp = _call(provider, "belief", action="remember", content="not frivolous",
                kind="hypothesis", scope="case:x", authority=0.55, parents=[obs["id"]])["belief"]
    why = _call(provider, "belief", action="why", id=hyp["id"])
    assert any(s["id"] == obs["id"] for s in why["supported_by"])


def test_contradiction_surfaced(provider):
    a = _call(provider, "belief", action="remember", content="claim is true",
              scope="c", kind="assertion", authority=0.6)["belief"]
    b = _call(provider, "belief", action="remember", content="claim is false",
              scope="c", kind="assertion", authority=0.5)["belief"]
    _call(provider, "belief", action="contradict", id_a=a["id"], id_b=b["id"], rationale="opposite")
    res = _call(provider, "recall", scope="c", contradictions="surface", limit=10)
    assert any(r.get("contradicted_by") for r in res["results"])


def test_supersede_lowers_loser_authority(provider):
    old = _call(provider, "belief", action="remember", content="old value",
                scope="s", kind="assertion", authority=0.6)["belief"]
    new = _call(provider, "belief", action="remember", content="corrected value",
                scope="s", kind="assertion", authority=0.8)["belief"]
    out = _call(provider, "belief", action="supersede", winner_id=new["id"],
                loser_id=old["id"], reason="correction")
    assert out["loser_authority"] is not None and out["loser_authority"] < 0.6


def test_cascade_forget(provider):
    root = _call(provider, "belief", action="remember", content="root",
                 scope="f", authority=0.7)["belief"]
    child = _call(provider, "belief", action="remember", content="child",
                  scope="f", authority=0.7, parents=[root["id"]])["belief"]
    out = _call(provider, "belief", action="forget", id=root["id"], cascade=True)
    assert root["id"] in out["retracted"] and child["id"] in out["retracted"]


def test_persistence_round_trip(provider, tmp_path):
    _call(provider, "belief", action="remember", content="durable fact",
          scope="p", authority=0.8)
    total = _call(provider, "belief", action="stats")["items"]["total"]
    provider.shutdown()

    reloaded = _load_repo_provider()
    reloaded.initialize(session_id="t2", hermes_home=str(tmp_path), platform="cli")
    again = json.loads(reloaded.handle_tool_call("belief", {"action": "stats"}))
    assert again["items"]["total"] == total
    reloaded.shutdown()


def test_memory_write_mirror(provider):
    provider.on_memory_write("add", "user", "Vegetarian — no meat or fish")
    res = _call(provider, "recall", query="vegetarian", limit=5)
    assert any("Vegetarian" in r["content"] for r in res["results"])


# --- Background maintenance sweep (deterministic, read-only) ---------------

def test_maintenance_sweep_surfaces_signals(provider):
    # Stale: parents point at an id that doesn't exist.
    _call(provider, "belief", action="remember", content="orphan derivation",
          kind="derivation", scope="m", authority=0.7, parents=["ghost-id-xyz"])
    # Contradiction: two beliefs marked as conflicting.
    a = _call(provider, "belief", action="remember", content="ship on Friday",
              kind="assertion", scope="m", authority=0.6)["belief"]
    b = _call(provider, "belief", action="remember", content="do not ship on Friday",
              kind="assertion", scope="m", authority=0.6)["belief"]
    _call(provider, "belief", action="contradict", id_a=a["id"], id_b=b["id"])
    # Attention: low authority, high importance -> high importance*(1-authority).
    _call(provider, "belief", action="remember", content="rumor: vendor will restate revenue",
          kind="hypothesis", scope="m", authority=0.2, importance=0.9)

    provider.queue_prefetch("anything")          # off-hot-path sweep
    block = provider._maintenance_block()
    assert "Memory maintenance (MemEX)" in block
    assert "stale" in block and "ghost-id-xyz" in block
    assert "unresolved contradiction" in block
    assert "verify" in block and "restate revenue" in block

    # The block also rides along in prefetch output.
    assert "Memory maintenance (MemEX)" in provider.prefetch("vendor")


def test_maintenance_dirty_throttle(provider):
    _call(provider, "belief", action="remember", content="seed", scope="m", authority=0.3, importance=0.9)
    provider.queue_prefetch("x")
    v1 = provider._report_version
    r1 = provider._report
    assert r1 is not None

    provider.queue_prefetch("x")                 # no writes since -> must not recompute
    assert provider._report_version == v1
    assert provider._report is r1                # same object, not rebuilt

    _call(provider, "belief", action="remember", content="new", scope="m", authority=0.3, importance=0.9)
    provider.queue_prefetch("x")                 # graph changed -> recompute
    assert provider._report_version > v1
    assert provider._report is not r1


def test_maintenance_gated_to_primary_context(tmp_path):
    prov = _load_repo_provider()
    prov.initialize(session_id="c1", hermes_home=str(tmp_path), platform="cron", agent_context="cron")
    prov.handle_tool_call("belief", {"action": "remember", "content": "x",
                                     "scope": "m", "authority": 0.2, "importance": 0.9})
    prov.queue_prefetch("x")
    assert prov._report is None                  # sweep skipped for non-primary context
    assert prov._maintenance_block() == ""
    prov.shutdown()
