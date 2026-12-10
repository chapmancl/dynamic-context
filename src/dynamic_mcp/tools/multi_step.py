"""
dynamic_mcp.tools.multi_step
=========================
Multi-step read-only query functions.

A "function" is a stored, config-driven chain of read-only query steps. Each step
runs a query (vector search, geospatial search, or aggregation); values extracted
from its results are bound to named variables that later steps reference via
whole-value ``{{token}}`` placeholders. This lets one AI request run e.g. "vector
search -> collect _ids -> second query keyed on those _ids" without the model
round-tripping between calls.

Each kind of step is a QueryStep subclass, selected by the step's ``uses`` value.

Key invariant — NATIVE TYPES BETWEEN STEPS:
    Steps return raw BSON. An ``_id`` stays an ``ObjectId`` while it is extracted from
    step N and injected into step N+1's ``$in`` filter, so the match actually works.
    Serialization (default=str) happens exactly once, on the final output step.

Read-only only: every step is validated to contain no write stages
($merge/$out) and no dangerous operators ($function/$where/$accumulator). There is
no write path here at all.
"""

import logging
from typing import Any, Dict, List, Optional, Set, Tuple

from .base import HandlerRegistry, QueryHandler, QueryStep, TOKEN_RE, substitute_params
from .handlers import (
    _RERANK_FLOOR_FIELDS,
    _cast_object_ids,
    _get_nested_field,
    _pipeline_write_stages,
    _project_doc,
    _rerank_candidates,
)

logger = logging.getLogger(__name__)

# Operators that can execute arbitrary code or write; never allowed in a function step.
_FORBIDDEN_OPERATORS = frozenset({"$function", "$where", "$accumulator", "$out", "$merge"})

# Caps to keep a broad early step from blowing up a later $in / result set.
_MAX_EXTRACT = 1000
_DEFAULT_STEP_LIMIT = 1000


def _resolve_int(value: Any, binds: Dict[str, Any], default: int) -> int:
    """Resolve a numeric step field (limit / num_candidates) to a native int.

    The field may be a whole-value ``{{token}}`` bound to a declared parameter that the
    caller supplied as a JSON string ("50"); $vectorSearch rejects a string limit, so it
    is coerced here. Falls back to *default* on a missing token or an un-coercible value
    rather than failing the whole step.
    """
    try:
        resolved = substitute_params(value, binds)
    except KeyError:
        return default
    if resolved is None or isinstance(resolved, bool):
        return default
    try:
        return int(resolved)
    except (TypeError, ValueError):
        return default


def _collect_tokens(obj: Any, acc: Set[str]) -> None:
    """Recursively collect every ``{{name}}`` placeholder found in a structure."""
    if isinstance(obj, dict):
        for v in obj.values():
            _collect_tokens(v, acc)
    elif isinstance(obj, list):
        for v in obj:
            _collect_tokens(v, acc)
    elif isinstance(obj, str):
        for m in TOKEN_RE.finditer(obj):
            acc.add(m.group(1))


def _collect_operators(obj: Any, acc: Set[str]) -> None:
    """Recursively collect every MongoDB operator ($-prefixed key) in a pipeline."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and k.startswith("$"):
                acc.add(k)
            _collect_operators(v, acc)
    elif isinstance(obj, list):
        for v in obj:
            _collect_operators(v, acc)


def validate_function_config(cfg: Dict[str, Any], registry: HandlerRegistry) -> Tuple[List[str], Dict[str, Any]]:
    """Statically validate a function config (steps chain) against the registered steps.

    Checks, per step in order:
      - ``uses`` names a registered step;
      - every ``{{token}}`` resolves to a declared parameter or a bind produced by an
        EARLIER step's ``extract`` (guarantees no unresolved token at run time);
      - the step's own rules (``QueryStep.validate``).

    Returns (errors, info). ``info`` carries the produced-bind names for diagnostics.
    Does NOT execute anything — safe to run cross-database.
    """
    errors: List[str] = []
    steps = cfg.get("steps")
    if not isinstance(steps, list) or not steps:
        return (["multi_step config must have a non-empty 'steps' list"], {})

    declared: Set[str] = set((cfg.get("parameters") or {}).keys())
    produced: Set[str] = set()
    names: List[str] = []
    token_fields = registry.token_fields()

    for i, step in enumerate(steps):
        if not isinstance(step, dict):
            errors.append(f"step {i} must be an object")
            continue
        name = step.get("name") or f"step{i}"
        names.append(name)
        uses = step.get("uses", "aggregate")
        kind = registry.step(uses)
        if kind is None:
            errors.append(f"step '{name}': unsupported 'uses' {uses!r} (allowed: {registry.step_names()})")

        # Token resolvability — tokens may only reference params or earlier extracts.
        toks: Set[str] = set()
        for field in token_fields:
            _collect_tokens(step.get(field), toks)
        unresolved = toks - declared - produced
        if unresolved:
            errors.append(
                f"step '{name}': unresolved placeholders {sorted(unresolved)} "
                f"(not a declared parameter or an earlier step's extract)"
            )

        if kind is not None:
            errors.extend(kind.validate(step, name))

        # Register this step's extracts for later steps.
        extract = step.get("extract") or {}
        if not isinstance(extract, dict):
            errors.append(f"step '{name}': 'extract' must be an object of {{bind_name: rule}}")
        else:
            produced |= set(extract.keys())

    output = cfg.get("output")
    if output and output not in names:
        errors.append(f"'output' {output!r} does not name any step (steps: {names})")

    return (errors, {"produced_binds": sorted(produced), "step_names": names})


def apply_extract(rule: Dict[str, Any], results: List[Dict[str, Any]]) -> Any:
    """Pull a value out of a step's raw results into a bind, preserving native types.

    rule = {"field": "<dot.path>", "mode": "list"|"set"|"scalar"|"docs"}
      list   (default) — every row's field value, in order (capped at _MAX_EXTRACT).
      set    — deduped (order-preserving), capped.
      scalar — first row's field value (or None).
      docs   — the whole rows (full documents), capped. Feeds a downstream rerank
               step's 'documents' input so the upstream projection + score carry
               through and rerank just appends relevance_score (no re-fetch).
    Rows missing the field are skipped.
    """
    field = rule.get("field", "_id")
    mode = rule.get("mode", "list")
    if mode == "docs":
        return results[:_MAX_EXTRACT]
    values: List[Any] = []
    for row in results:
        v = _get_nested_field(row, field)
        if v is not None:
            values.append(v)
    if mode == "scalar":
        return values[0] if values else None
    if mode == "set":
        seen: Set[str] = set()
        deduped: List[Any] = []
        for v in values:
            key = str(v)
            if key not in seen:
                seen.add(key)
                deduped.append(v)
        return deduped[:_MAX_EXTRACT]
    return values[:_MAX_EXTRACT]


def _resolve_step_filters(raw_filters: Any, binds: Dict[str, Any]) -> Optional[List]:
    """Substitute params into a step's [field, value] filter list, then DROP any pair whose
    value is null or an empty/whitespace string.

    This makes an OMITTED optional param a no-op: when {{param}} defaults to "" or null the
    pair would otherwise become an exclusionary ``["field", ""]`` filter that matches nothing.
    Falsy-but-valid values (0, False) are preserved. Returns None when nothing remains.
    """
    if not raw_filters:
        return None
    resolved = substitute_params(raw_filters, binds)
    if not isinstance(resolved, list):
        return resolved
    pruned: List[Any] = []
    for pair in resolved:
        if isinstance(pair, (list, tuple)) and len(pair) == 2:
            _field, value = pair
            if value is None:
                continue
            if isinstance(value, str) and value.strip() == "":
                continue
            pruned.append([_field, value])
        else:
            pruned.append(pair)
    return pruned or None


class _QueryTextStep(QueryStep):
    """Base for steps driven by a 'query_text'."""

    token_fields = ("query_text",)

    def query_text(self, step: dict, binds: Dict[str, Any]) -> str:
        text = substitute_params(step.get("query_text", ""), binds)
        if not text or not isinstance(text, str):
            raise ValueError(f"multi_step: step '{step.get('name')}' {step.get('uses')} needs a 'query_text'")
        return text

    async def query_vector(self, text: str) -> list:
        vector, _ = await self.embed(text)
        if vector is None:
            raise ValueError("multi_step: embedding generation returned unexpected format")
        return vector


class VectorSearchStep(_QueryTextStep):
    uses = "vector_search"
    token_fields = ("query_text", "filters")

    def validate(self, step: dict, label: str) -> List[str]:
        if not step.get("index") or not step.get("vector_path"):
            return [f"step '{label}': {step.get('uses')} step requires 'index' and 'vector_path'"]
        return []

    async def run(self, step: dict, binds: Dict[str, Any]) -> List[Dict[str, Any]]:
        vector_qry = await self.query_vector(self.query_text(step, binds))
        filters = _resolve_step_filters(step.get("filters"), binds)
        return await self.mongo.vector_search(
            step["collection"], vector_qry, filters,
            _resolve_int(step.get("limit", 10), binds, 10),
            _resolve_int(step.get("num_candidates", 100), binds, 100),
            index=step.get("index"), vector_path=step.get("vector_path"),
            projection=step.get("projection"),
        )


class VectorRerankSearchStep(VectorSearchStep):
    """Vector retrieval, then a rerank on 'rerank_field'."""

    uses = "vector_rerank_search"
    aliases = ("rerank_search",)

    def validate(self, step: dict, label: str) -> List[str]:
        errors = super().validate(step, label)
        if not step.get("rerank_field"):
            errors.append(f"step '{label}': {step.get('uses')} step requires 'rerank_field'")
        return errors

    async def run(self, step: dict, binds: Dict[str, Any]) -> List[Dict[str, Any]]:
        query_text = self.query_text(step, binds)
        rerank_field = step.get("rerank_field")
        if not rerank_field or not str(rerank_field).strip():
            raise ValueError(f"multi_step: step '{step.get('name')}' rerank_search needs a 'rerank_field'")
        vector_qry = await self.query_vector(query_text)
        filters = _resolve_step_filters(step.get("filters"), binds)
        limit = _resolve_int(step.get("limit", 10), binds, 10)
        candidates = _resolve_int(step.get("candidates", 50), binds, 50)
        results = await self.mongo.vector_search(
            step["collection"], vector_qry, filters, max(candidates, limit),
            _resolve_int(step.get("num_candidates", 200), binds, 200),
            index=step.get("index"), vector_path=step.get("vector_path"),
            projection=step.get("projection"),
        )
        # The reranked docs are the same raw docs, reordered with a relevance_score added,
        # so _id stays an ObjectId for downstream $in chaining.
        candidate_docs, documents = _rerank_candidates(results, rerank_field)
        if not documents:
            return results[:limit]
        ranked = await self.llm.rerank(query_text, documents, top_k=limit)
        reranked_docs: List[Any] = []
        for item in ranked:
            idx = item.get("index")
            if idx is None or idx < 0 or idx >= len(candidate_docs):
                continue
            doc = candidate_docs[idx]
            if isinstance(doc, dict):
                doc = {**doc, "relevance_score": item.get("relevance_score")}
            reranked_docs.append(doc)
        return reranked_docs


class RerankStep(_QueryTextStep):
    """Rescores a candidate set produced by an EARLIER step; it does no retrieval or embedding.

    Candidates come from 'documents' (an earlier step's full rows, via a mode:'docs' extract;
    preferred, since the upstream projection and score pass straight through) or from
    'candidate_ids' (re-fetched by _id, projected so the source body stays out).
    """

    uses = "rerank"
    token_fields = ("query_text", "candidate_ids", "documents")

    def validate(self, step: dict, label: str) -> List[str]:
        errors = []
        if not step.get("rerank_field"):
            errors.append(f"step '{label}': rerank step requires 'rerank_field'")
        if not step.get("documents") and not step.get("candidate_ids"):
            errors.append(
                f"step '{label}': rerank step requires 'documents' or 'candidate_ids' "
                f"(a whole-value {{{{token}}}} bound to an earlier step's extract)"
            )
        return errors

    async def run(self, step: dict, binds: Dict[str, Any]) -> List[Dict[str, Any]]:
        query_text = self.query_text(step, binds)
        rerank_field = step.get("rerank_field")
        if not rerank_field or not str(rerank_field).strip():
            raise ValueError(f"multi_step: step '{step.get('name')}' rerank needs a 'rerank_field'")
        limit = _resolve_int(step.get("limit", 10), binds, 10)
        candidates = _resolve_int(step.get("candidates", 100), binds, 100)
        min_relevance = step.get("min_relevance", 0.0)
        # The floor (_id, relevance_score, score) is ALWAYS returned; an optional step
        # 'projection' (list of top-level field names) ADDS fields on top.
        step_projection = step.get("projection")
        extra = list(step_projection) if isinstance(step_projection, list) else []
        keep_fields = list(dict.fromkeys(list(_RERANK_FLOOR_FIELDS) + extra))

        raw_docs = substitute_params(step.get("documents"), binds) if step.get("documents") is not None else None
        if isinstance(raw_docs, list) and raw_docs:
            results = raw_docs[:candidates]
            # Supplied docs are trimmed ONLY if the author set a projection.
            trim_fields = keep_fields if step_projection else None
        else:
            raw_ids = substitute_params(step.get("candidate_ids"), binds) if step.get("candidate_ids") is not None else None
            if not isinstance(raw_ids, list) or not raw_ids:
                raise ValueError(
                    f"multi_step: step '{step.get('name')}' rerank needs a non-empty "
                    f"'documents' or 'candidate_ids' (bound from an earlier step's extract)"
                )
            ids = _cast_object_ids(raw_ids[:candidates])
            fetch_proj = {f: 1 for f in keep_fields if f != "relevance_score"}
            fetch_proj[rerank_field] = 1
            results = await self.mongo.agg_pipeline(
                step["collection"], [{"$match": {"_id": {"$in": ids}}}, {"$project": fetch_proj}]
            )
            trim_fields = keep_fields

        candidate_docs, documents = _rerank_candidates(results, rerank_field)
        if not documents:
            out = results[:limit]
            return [_project_doc(d, trim_fields) for d in out] if trim_fields else out
        ranked = await self.llm.rerank(query_text, documents, top_k=limit)
        reranked_docs: List[Any] = []
        for item in ranked:
            idx = item.get("index")
            if idx is None or idx < 0 or idx >= len(candidate_docs):
                continue
            score = item.get("relevance_score")
            if min_relevance and score is not None and score < min_relevance:
                continue
            doc = candidate_docs[idx]
            if isinstance(doc, dict):
                doc = {**doc, "relevance_score": score}
                if trim_fields:
                    doc = _project_doc(doc, trim_fields)
            reranked_docs.append(doc)
        return reranked_docs


class TextSearchStep(_QueryTextStep):
    uses = "text_search"

    async def run(self, step: dict, binds: Dict[str, Any]) -> List[Dict[str, Any]]:
        return await self.mongo.text_search(
            step["collection"], self.query_text(step, binds), _resolve_int(step.get("limit", 10), binds, 10),
        )


class HybridSearchStep(_QueryTextStep):
    uses = "hybrid_search"
    token_fields = ("query_text", "filters")

    def validate(self, step: dict, label: str) -> List[str]:
        if not step.get("vector_index") or not step.get("text_index") or not step.get("vector_path"):
            return [f"step '{label}': hybrid_search step requires 'vector_index', 'text_index' and 'vector_path'"]
        return []

    async def run(self, step: dict, binds: Dict[str, Any]) -> List[Dict[str, Any]]:
        query_text = self.query_text(step, binds)
        vector_qry = await self.query_vector(query_text)
        filters = _resolve_step_filters(step.get("filters"), binds)
        return await self.mongo.hybrid_search(
            collection=step["collection"],
            vector_qry=vector_qry,
            query_text=query_text,
            limit=_resolve_int(step.get("limit", 10), binds, 10),
            num_candidates=_resolve_int(step.get("num_candidates", 100), binds, 100),
            filters=filters,
            vector_index=step.get("vector_index"),
            text_index=step.get("text_index"),
            vector_path=step.get("vector_path"),
            text_fields=step.get("text_fields"),
            vector_weight=step.get("vector_weight", 0.6),
            text_weight=step.get("text_weight", 0.4),
            projection=step.get("projection"),
        )


class GeospatialSearchStep(QueryStep):
    uses = "geospatial_search"
    token_fields = ("filters", "longitude", "latitude", "max_distance_meters", "min_distance_meters")

    def validate(self, step: dict, label: str) -> List[str]:
        errors = []
        if not step.get("geo_field"):
            errors.append(f"step '{label}': geospatial_search step requires 'geo_field'")
        if step.get("longitude") is None or step.get("latitude") is None:
            errors.append(f"step '{label}': geospatial_search step requires 'longitude' and 'latitude'")
        return errors

    async def run(self, step: dict, binds: Dict[str, Any]) -> List[Dict[str, Any]]:
        geo_field = step.get("geo_field")
        if not geo_field:
            raise ValueError(f"multi_step: step '{step.get('name')}' geospatial_search needs a 'geo_field'")

        def _num(v: Any) -> Optional[float]:
            v = substitute_params(v, binds)
            return float(v) if v is not None else None

        longitude = _num(step.get("longitude"))
        latitude = _num(step.get("latitude"))
        if longitude is None or latitude is None:
            raise ValueError(
                f"multi_step: step '{step.get('name')}' geospatial_search needs 'longitude' and 'latitude'"
            )
        filters = _resolve_step_filters(step.get("filters"), binds)
        return await self.mongo.geospatial_search(
            collection=step["collection"],
            longitude=longitude,
            latitude=latitude,
            max_distance_meters=_num(step.get("max_distance_meters")),
            min_distance_meters=_num(step.get("min_distance_meters")),
            filters=filters,
            limit=_resolve_int(step.get("limit", 10), binds, 10),
            geo_field=geo_field,
        )


class AggregateStep(QueryStep):
    """A read-only aggregation pipeline. Also the step used when 'uses' is omitted."""

    uses = "aggregate"
    token_fields = ("pipeline",)

    def validate(self, step: dict, label: str) -> List[str]:
        pipeline = step.get("pipeline")
        if not isinstance(pipeline, list) or not pipeline:
            return [f"step '{label}': aggregate step requires a non-empty 'pipeline' list"]
        ops: Set[str] = set()
        _collect_operators(pipeline, ops)
        forbidden = ops & _FORBIDDEN_OPERATORS
        if forbidden:
            return [f"step '{label}': forbidden operator(s) {sorted(forbidden)} not allowed"]
        return []

    async def run(self, step: dict, binds: Dict[str, Any]) -> List[Dict[str, Any]]:
        pipeline = substitute_params(step.get("pipeline") or [], binds)
        if not isinstance(pipeline, list) or not pipeline:
            raise ValueError(f"multi_step: step '{step.get('name')}' aggregate needs a non-empty 'pipeline'")
        bad_stages = _pipeline_write_stages(pipeline)
        if bad_stages:
            raise ValueError(f"multi_step: step '{step.get('name')}' has write stage(s) {sorted(bad_stages)}")
        ops: Set[str] = set()
        _collect_operators(pipeline, ops)
        forbidden = ops & _FORBIDDEN_OPERATORS
        if forbidden:
            raise ValueError(f"multi_step: step '{step.get('name')}' forbidden operator(s) {sorted(forbidden)}")
        if not any(isinstance(s, dict) and "$limit" in s for s in pipeline):
            pipeline = [*pipeline, {"$limit": _resolve_int(step.get("limit", _DEFAULT_STEP_LIMIT), binds, _DEFAULT_STEP_LIMIT)}]
        return await self.mongo.agg_pipeline(step["collection"], pipeline)


class MultiStepHandler(QueryHandler):
    """Runs a stored chain of steps. The chain comes from the tool config, never from the caller."""

    name = "multi_step"
    needs_collection = False  # steps carry their own; the tool's collection is only a default
    hidden_fields = ("collection", "steps", "output")

    def prepare(self, tool_name: str, cfg: dict, kwargs: dict) -> dict:
        self.fold_params(cfg, kwargs)
        self.discard_hidden(cfg, kwargs)
        kwargs["steps"] = cfg.get("steps") or []
        if cfg.get("output") is not None:
            kwargs["output"] = cfg.get("output")
        self.apply_collection(tool_name, cfg, kwargs)
        return kwargs

    async def run_step(self, step: Dict[str, Any], binds: Dict[str, Any]) -> List[Dict[str, Any]]:
        collection = step.get("collection")
        if not collection or not str(collection).strip():
            raise ValueError(f"multi_step: step '{step.get('name')}' has no 'collection'")
        # An unregistered 'uses' has always run as an aggregate step; defining a function rejects it.
        kind = self.registry.step(step.get("uses", "aggregate")) or self.registry.step("aggregate")
        return await kind.run(step, binds)

    async def run(
        self,
        params: Optional[Dict[str, Any]] = None,
        steps: Optional[List[Dict[str, Any]]] = None,
        output: Optional[str] = None,
        collection: Optional[str] = None,  # optional default; steps carry their own
        token: Any = None,
    ) -> Dict[str, Any]:
        """Run the configured steps in order and return the output step's rows."""
        try:
            if not steps or not isinstance(steps, list):
                return {"error": "multi_step: no 'steps' configured"}
            binds: Dict[str, Any] = dict(params or {})
            step_results: Dict[str, List[Dict[str, Any]]] = {}
            last: List[Dict[str, Any]] = []
            for i, step in enumerate(steps):
                # Apply an optional default collection to steps that omit one.
                if not step.get("collection") and collection:
                    step = {**step, "collection": collection}
                name = step.get("name") or f"step{i}"
                results = await self.run_step(step, binds)
                step_results[name] = results
                last = results
                for bind_name, rule in (step.get("extract") or {}).items():
                    if isinstance(rule, dict):
                        binds[bind_name] = apply_extract(rule, results)
            final = step_results.get(output, last) if output else last
            return {
                "results": final,
                "count": len(final),
                "query_info": {
                    "steps": [s.get("name") or f"step{i}" for i, s in enumerate(steps)],
                    "output": output,
                },
            }
        except ValueError as e:
            return {"error": str(e)}
        except KeyError as e:
            return {"error": f"multi_step parameter error: {str(e)}"}
        except Exception as e:
            logger.error(f"multi_step failed: {e}")
            return {"error": f"Error executing multi_step: {str(e)}"}


BUILTIN_STEPS = (
    VectorSearchStep,
    VectorRerankSearchStep,
    RerankStep,
    TextSearchStep,
    HybridSearchStep,
    GeospatialSearchStep,
    AggregateStep,
)
