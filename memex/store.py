"""MemEX-backed storage and query for the memory provider.

Thin wrapper around the ``memex`` library (the ``MemexStore`` facade plus the
functional retrieval helpers). Owns one on-disk graph (JSON, byte-compatible
with the TS library) and persists atomically after every mutation. All the
epistemic semantics — three-axis scoring, contradictions-as-data, provenance,
supersession — come straight from ``memex``; this module just adapts them to
the agent's tool surface.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Canonical value sets (open unions in MemEX; we expose them as tool enums).
MEMORY_KINDS = (
    "observation", "assertion", "assumption", "hypothesis",
    "derivation", "simulation", "policy", "trait",
)
SOURCE_KINDS = (
    "user_explicit", "observed", "derived_deterministic",
    "agent_inferred", "simulated", "imported",
)


class MemexBackend:
    """Owns the MemEX graph for one profile and exposes agent-shaped operations."""

    def __init__(
        self,
        graph_path: str,
        *,
        default_scope: str = "user:hermes",
        default_author: str = "agent:hermes",
        decay_rate: float = 0.05,
        decay_interval: str = "day",
        decay_type: str = "exponential",
    ) -> None:
        self.graph_path = Path(graph_path)
        self.default_scope = default_scope
        self.default_author = default_author
        self._decay = {"rate": decay_rate, "interval": decay_interval, "type": decay_type}
        self._writes = 0  # monotonic mutation counter — a dirty signal for the sweep
        self._store = self._load()

    # -- persistence ---------------------------------------------------------

    def _load(self):
        from memex import MemexStore

        if self.graph_path.exists():
            try:
                return MemexStore.loads(self.graph_path.read_text(encoding="utf-8"))
            except Exception as exc:  # corrupt/old file — start fresh, keep a backup
                logger.warning("MemEX graph at %s unreadable (%s); starting fresh", self.graph_path, exc)
                try:
                    self.graph_path.rename(self.graph_path.with_suffix(".corrupt"))
                except Exception:
                    pass
        return MemexStore()

    def _save(self) -> None:
        self.graph_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.graph_path.with_suffix(".tmp")
        tmp.write_text(self._store.dumps(), encoding="utf-8")
        os.replace(tmp, self.graph_path)  # atomic on POSIX and Windows
        self._writes += 1  # every committed mutation bumps the version

    def version(self) -> int:
        """Monotonic counter of committed mutations — lets the sweep skip clean graphs."""
        return self._writes

    # -- writes --------------------------------------------------------------

    def remember(
        self,
        content: Any,
        *,
        kind: str = "observation",
        scope: Optional[str] = None,
        authority: float = 0.6,
        conviction: Optional[float] = None,
        importance: Optional[float] = None,
        source_kind: str = "agent_inferred",
        parents: Optional[List[str]] = None,
        author: Optional[str] = None,
    ) -> Dict[str, Any]:
        body = content if isinstance(content, dict) else {"text": str(content)}
        item = self._store.create(
            scope=scope or self.default_scope,
            kind=kind,
            content=body,
            author=author or self.default_author,
            source_kind=source_kind,
            authority=_clamp(authority),
            conviction=_clamp(conviction),
            importance=_clamp(importance),
            parents=parents or None,
        )
        self._save()
        return _item_view(item)

    def contradict(self, id_a: str, id_b: str, *, rationale: Optional[str] = None,
                   author: Optional[str] = None) -> Dict[str, Any]:
        self._require(id_a)
        self._require(id_b)
        meta = {"rationale": rationale} if rationale else None
        self._store.mark_contradiction(id_a, id_b, author or self.default_author, meta)
        self._save()
        return {"contradicted": [id_a, id_b], "rationale": rationale}

    def supersede(self, winner_id: str, loser_id: str, *, reason: Optional[str] = None,
                  author: Optional[str] = None) -> Dict[str, Any]:
        self._require(winner_id)
        self._require(loser_id)
        # resolve_contradiction needs an open CONTRADICTS edge; create one if the
        # caller is recording a fresh restatement/overrule rather than resolving
        # a previously-marked conflict.
        if not self._contradiction_exists(winner_id, loser_id):
            self._store.mark_contradiction(winner_id, loser_id, author or self.default_author)
        self._store.resolve_contradiction(winner_id, loser_id, author or self.default_author, reason)
        self._save()
        loser = self._store.item(loser_id)
        return {
            "winner": winner_id,
            "loser": loser_id,
            "loser_authority": getattr(loser, "authority", None),
            "reason": reason,
        }

    def forget(self, item_id: str, *, cascade: bool = False,
               author: Optional[str] = None) -> Dict[str, Any]:
        self._require(item_id)
        who = author or self.default_author
        if cascade:
            retracted = self._store.cascade_retract(item_id, who)
            self._save()
            return {"retracted": retracted, "count": len(retracted)}
        self._store.retract(item_id, who)
        self._save()
        return {"retracted": [item_id], "count": 1}

    # -- reads ---------------------------------------------------------------

    def recall(
        self,
        *,
        query: str = "",
        scope: Optional[str] = None,
        scope_prefix: Optional[str] = None,
        kinds: Optional[List[str]] = None,
        min_authority: Optional[float] = None,
        weights: Optional[Dict[str, float]] = None,
        contradictions: str = "surface",
        decay: bool = False,
        limit: int = 8,
    ) -> List[Dict[str, Any]]:
        from memex import filter_contradictions, get_scored_items, surface_contradictions

        w: Dict[str, Any] = dict(weights) if weights else {"authority": 0.6, "importance": 0.4}
        if decay:
            w["decay"] = dict(self._decay)

        pre: Dict[str, Any] = {}
        if scope:
            pre["scope"] = scope
        if scope_prefix:
            pre["scope_prefix"] = scope_prefix
        if min_authority is not None:
            pre["range"] = {"authority": {"min": float(min_authority)}}
        if kinds:
            pre["or"] = [{"kind": k} for k in kinds]

        state = self._store.mem
        scored = get_scored_items(state, w, {"pre": pre} if pre else None)

        if contradictions == "filter":
            scored = filter_contradictions(state, scored)
        elif contradictions == "surface":
            scored = surface_contradictions(state, scored)

        if query:
            terms = [t for t in query.lower().split() if t]
            scored = [s for s in scored if _matches_terms(s.item, terms)]

        return [_scored_view(s) for s in scored[: max(1, int(limit))]]

    def why(self, item_id: str, *, limit: int = 25) -> Dict[str, Any]:
        from memex import get_support_set

        item = self._store.item(item_id)
        if item is None:
            raise KeyError(item_id)
        support = get_support_set(self._store.mem, item_id)
        # support[0] is the item itself; the rest is its provenance closure.
        chain = [_item_view(i) for i in support[1 : limit + 1]]
        return {
            "item": _item_view(item),
            "supported_by": chain,
            "support_count": len(support) - 1,
        }

    def stats(self) -> Dict[str, Any]:
        st = self._store.stats()
        return {
            "items": {
                "total": st.items.total,
                "by_kind": dict(st.items.by_kind),
                "by_source_kind": dict(st.items.by_source_kind),
                "with_parents": st.items.with_parents,
                "root": st.items.root,
            },
            "edges": {
                "total": st.edges.total,
                "active": st.edges.active,
                "by_kind": dict(st.edges.by_kind),
            },
        }

    def count(self) -> int:
        return len(self._store.mem.items)

    # -- maintenance (read-only) --------------------------------------------

    def health_report(
        self,
        *,
        stale_limit: int = 5,
        contradiction_limit: int = 5,
        attention_limit: int = 5,
        attention_min: float = 0.3,
    ) -> Dict[str, Any]:
        """Deterministic, read-only maintenance scan over the current graph.

        Surfaces three signals the agent should act on, computed without an LLM
        and without mutating any stored scores (time decay stays a query-time
        concern, per MemEX's design):

        - **stale**: beliefs whose ``parents`` were retracted (their support is gone)
        - **contradictions**: unresolved, active CONTRADICTS pairs (both ends live)
        - **attention**: the highest ``importance * (1 - authority)`` items —
          low-trust-but-salient beliefs that are *worth verifying*
        """
        from memex import get_contradictions, get_stale_items

        state = self._store.mem

        stale = [
            {
                "id": s.item.id,
                "content": _content_text(s.item),
                "missing_parents": list(s.missing_parents),
            }
            for s in get_stale_items(state)[:stale_limit]
        ]

        contradictions = [
            {
                "a": {"id": c.a.id, "content": _content_text(c.a)},
                "b": {"id": c.b.id, "content": _content_text(c.b)},
            }
            for c in get_contradictions(state)[:contradiction_limit]
        ]

        superseded = {
            e.to for e in state.edges.values() if e.kind == "SUPERSEDES" and e.active
        }
        ranked = []
        for item in state.items.values():
            if item.id in superseded:
                continue
            priority = (item.importance or 0.0) * (1.0 - (item.authority or 0.0))
            if priority >= attention_min:
                ranked.append((priority, item))
        ranked.sort(key=lambda pi: pi[0], reverse=True)
        attention = []
        for priority, item in ranked[:attention_limit]:
            view = _item_view(item)
            view["priority"] = round(priority, 4)
            attention.append(view)

        return {"stale": stale, "contradictions": contradictions, "attention": attention}

    # -- internals -----------------------------------------------------------

    def _require(self, item_id: str) -> None:
        if self._store.item(item_id) is None:
            raise KeyError(item_id)

    def _contradiction_exists(self, a: str, b: str) -> bool:
        for edge in self._store.mem.edges.values():
            if edge.kind == "CONTRADICTS" and edge.active and {edge.from_, edge.to} == {a, b}:
                return True
        return False


# ---------------------------------------------------------------------------
# View helpers — compact, model-friendly dicts
# ---------------------------------------------------------------------------


def _clamp(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    return max(0.0, min(1.0, float(value)))


def _content_text(item: Any) -> str:
    content = item.content or {}
    if isinstance(content, dict) and "text" in content and len(content) == 1:
        return str(content["text"])
    import json

    return json.dumps(content, ensure_ascii=False)


def _matches_terms(item: Any, terms: List[str]) -> bool:
    # Recall-oriented: a belief is a candidate if it matches ANY term; the score
    # blend (authority/conviction/importance) does the precision ranking.
    haystack = (_content_text(item) + " " + item.scope + " " + item.kind).lower()
    return any(t in haystack for t in terms)


def _item_view(item: Any) -> Dict[str, Any]:
    return {
        "id": item.id,
        "kind": item.kind,
        "scope": item.scope,
        "content": _content_text(item),
        "authority": item.authority,
        "conviction": item.conviction,
        "importance": item.importance,
        "source_kind": item.source_kind,
        "parents": list(item.parents) if item.parents else [],
    }


def _scored_view(scored: Any) -> Dict[str, Any]:
    view = _item_view(scored.item)
    view["score"] = round(scored.score, 4)
    if scored.contradicted_by:
        view["contradicted_by"] = [c.id for c in scored.contradicted_by]
    return view
