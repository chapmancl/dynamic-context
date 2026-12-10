"""
Built-in handlers for collection-backed query tools.

Each handler is a QueryHandler subclass. register_query_tools() registers a handler's
``run`` method under every tool name whose config selects it, so several tools can share
one handler with different collection/index values.
"""

import logging
from typing import Any, Dict, List, Optional, Annotated

from bson import ObjectId
from pydantic import Field

from .base import QueryHandler, substitute_params

try:
    # Available inside a FastMCP request context (MCP path). On the invoke_llm/API
    # path the token is passed explicitly, so import failure is non-fatal.
    from fastmcp.server.dependencies import get_access_token
except Exception:  # pragma: no cover - optional dependency path
    get_access_token = None

logger = logging.getLogger(__name__)

# Aggregation stages that write to a collection. Read-mode custom pipelines must
# never contain these; aggregate_write mode requires at least one.
_WRITE_STAGES = frozenset({"$merge", "$out"})

# What rerank_ids and the multi_step `rerank` step ALWAYS return: the join key plus both
# scores. A caller/author `projection` only ADDS top-level fields on top of this floor.
_RERANK_FLOOR_FIELDS = ["_id", "relevance_score", "score"]


def _pipeline_write_stages(pipeline: List[Dict[str, Any]]) -> set:
    """Return the set of write stages ($merge/$out) present in a pipeline."""
    found = set()
    for stage in pipeline or []:
        if isinstance(stage, dict):
            found |= _WRITE_STAGES & set(stage.keys())
    return found


def _get_nested_field(doc: Any, path: str) -> Any:
    """Read a possibly dot-nested field (e.g. 'a.b.c') from a document dict.

    Returns None if any segment is missing or an intermediate value is not a dict.
    """
    cur = doc
    for part in str(path).split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


def _cast_object_ids(ids: List[Any]) -> List[Any]:
    """Cast a list of _id values for a $in match, preserving native types.

    A valid 24-char hex string is cast to ObjectId; an existing ObjectId (or any other
    value, e.g. a string _id that is not a hex ObjectId) is passed through unchanged.
    """
    out: List[Any] = []
    for v in ids or []:
        if isinstance(v, ObjectId):
            out.append(v)
        elif isinstance(v, str):
            try:
                out.append(ObjectId(v))
            except Exception:
                out.append(v)
        else:
            out.append(v)
    return out


def _project_doc(doc: Any, fields: List[str]) -> Any:
    """Return a shallow copy of `doc` keeping only the top-level keys in `fields`.

    Missing keys are simply absent; a non-dict input is returned unchanged.
    """
    if not isinstance(doc, dict):
        return doc
    return {k: doc[k] for k in fields if k in doc}


def _rerank_candidates(docs: List[Any], field: str) -> tuple:
    """Split docs into (the docs that have text in `field`, that text), in matching order."""
    kept: List[Any] = []
    texts: List[str] = []
    for doc in docs:
        text = _get_nested_field(doc, field)
        if text is None or not str(text).strip():
            continue
        kept.append(doc)
        texts.append(str(text))
    return kept, texts


def _embedding_model(embedding_result: Any) -> Optional[str]:
    return embedding_result.get("embedding_model") if isinstance(embedding_result, dict) else None


def _extract_scopes(token: Any) -> tuple:
    """Return (scopes:set, client_id:str) from a dict token, AccessToken, or the
    ambient FastMCP request token. Mirrors the logic in upsert_document."""
    scopes: set = set()
    client_id = ""
    if token is None and get_access_token is not None:
        try:
            token = get_access_token()
        except Exception:
            token = None
    if isinstance(token, dict):
        scopes = set(token.get("scope", []))
        client_id = token.get("agent_key", "")
    elif token is not None:
        scopes = set(getattr(token, "scopes", []) or [])
        client_id = getattr(token, "client_id", "")
    return scopes, client_id


_RERANK_FIELD = {"rerank_field": "the document text field to rerank on"}


class VectorSearchHandler(QueryHandler):
    name = "vector_search"
    config_fields = ("index", "vector_path", "projection")

    async def run(
        self,
        query_text: Annotated[str, Field(description="Natural language query describing what to search for.")],
        limit: Annotated[int, Field(default=10, description="Maximum number of results to return.", ge=1, le=50)] = 10,
        num_candidates: Annotated[int, Field(default=100, description="Number of candidates for vector search.", ge=10, le=1000)] = 100,
        filters: Annotated[Optional[List], Field(default=None, description="Optional list of filters to narrow results.")] = None,
        collection: Annotated[Optional[str], Field(default=None, description="Injected from tool config by middleware.")] = None,
        index: Annotated[Optional[str], Field(default=None, description="Injected from tool config by middleware.")] = None,
        vector_path: Annotated[Optional[str], Field(default=None, description="Injected from tool config by middleware.")] = None,
        projection: Annotated[Optional[Dict], Field(default=None, description="Injected from tool config by middleware.")] = None,
    ) -> Dict[str, Any]:
        """Semantic vector similarity search."""
        try:
            if not collection or not str(collection).strip():
                raise ValueError("handlers.vector_search:collection must be a non-empty string")
            if not query_text or not isinstance(query_text, str):
                return {"error": "handlers.vector_search:query_text must be a non-empty string"}
            vector_qry, embedding_result = await self.embed(query_text)
            if vector_qry is None:
                return {"error": f"Embedding generation returned unexpected format: {type(embedding_result)}"}
            results = await self.mongo.vector_search(collection, vector_qry, filters, limit, num_candidates, index=index, vector_path=vector_path, projection=projection)
            return {
                "results": results,
                "count": len(results),
                "query_info": {
                    "embedding_model": _embedding_model(embedding_result),
                    "limit": limit,
                    "num_candidates": num_candidates,
                },
            }
        except Exception as e:
            logger.error(f"Vector search failed: {e}")
            return {"error": f"Error executing vector_search: {str(e)}"}


class VectorRerankSearchHandler(VectorSearchHandler):
    """Vector retrieval followed by a Voyage rerank on the configured text field."""

    name = "vector_rerank_search"
    aliases = ("rerank_search",)
    config_fields = (*VectorSearchHandler.config_fields, "rerank_field")
    required_fields = _RERANK_FIELD

    async def run(
        self,
        query_text: Annotated[str, Field(description="Natural language query. Used for vector retrieval and Voyage reranking.")],
        limit: Annotated[int, Field(default=10, description="Number of final results to return after reranking.", ge=1, le=50)] = 10,
        candidates: Annotated[int, Field(default=50, description="How many vector-search hits to retrieve before reranking.", ge=1, le=200)] = 50,
        num_candidates: Annotated[int, Field(default=200, description="Vector search ANN candidate pool size.", ge=10, le=1000)] = 200,
        filters: Annotated[Optional[List], Field(default=None, description="Optional list of filters to narrow results.")] = None,
        collection: Annotated[Optional[str], Field(default=None, description="Injected from tool config by middleware.")] = None,
        index: Annotated[Optional[str], Field(default=None, description="Injected from tool config by middleware.")] = None,
        vector_path: Annotated[Optional[str], Field(default=None, description="Injected from tool config by middleware.")] = None,
        projection: Annotated[Optional[Dict], Field(default=None, description="Injected from tool config by middleware.")] = None,
        rerank_field: Annotated[Optional[str], Field(default=None, description="Injected from tool config by middleware — document field (dot-path) whose text is reranked.")] = None,
    ) -> Dict[str, Any]:
        """Vector search, then rerank the hits."""
        try:
            if not collection or not str(collection).strip():
                raise ValueError("handlers.vector_rerank_search:collection must be a non-empty string")
            if not query_text or not isinstance(query_text, str):
                return {"error": "handlers.vector_rerank_search:query_text must be a non-empty string"}
            if not rerank_field or not str(rerank_field).strip():
                return {"error": "handlers.vector_rerank_search:rerank_field must be set in the tool config"}

            vector_qry, embedding_result = await self.embed(query_text)
            if vector_qry is None:
                return {"error": f"Embedding generation returned unexpected format: {type(embedding_result)}"}

            # Stage 1 — vector retrieval (over-fetch candidates for the reranker).
            retrieve_n = max(candidates, limit)
            results = await self.mongo.vector_search(
                collection, vector_qry, filters, retrieve_n, num_candidates,
                index=index, vector_path=vector_path, projection=projection,
            )

            # Stage 2 — keep only the docs that have text to rerank.
            candidate_docs, documents = _rerank_candidates(results, rerank_field)
            if not documents:
                return {
                    "results": results[:limit],
                    "count": min(len(results), limit),
                    "query_info": {
                        "search_type": "vector (rerank skipped — no rerank_field text found)",
                        "rerank_field": rerank_field,
                        "limit": limit,
                    },
                }

            # Stage 3 — Voyage rerank; map reranked order back to original documents.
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

            return {
                "results": reranked_docs,
                "count": len(reranked_docs),
                "query_info": {
                    "embedding_model": _embedding_model(embedding_result),
                    "search_type": "vector + Voyage rerank",
                    "rerank_field": rerank_field,
                    "candidates_retrieved": len(results),
                    "candidates_reranked": len(documents),
                    "limit": limit,
                    "num_candidates": num_candidates,
                },
            }
        except Exception as e:
            logger.error(f"Rerank search failed: {e}")
            return {"error": f"Error executing vector_rerank_search: {str(e)}"}


class RerankDocumentsHandler(QueryHandler):
    """Reranks documents the caller supplies; it never reads a collection."""

    name = "rerank_documents"
    needs_collection = False
    config_fields = ("rerank_field",)
    required_fields = _RERANK_FIELD

    async def run(
        self,
        query_text: Annotated[str, Field(description="Natural language query. Candidates are reranked against this — no retrieval or embedding is performed.")],
        documents: Annotated[Optional[List[Dict]], Field(default=None, description="Array of candidate result documents to rerank directly (e.g. the output of a prior search step).")] = None,
        limit: Annotated[int, Field(default=10, description="Number of final results to return after reranking.", ge=1, le=50)] = 10,
        min_relevance: Annotated[float, Field(default=0.0, description="Optional floor on relevance_score; candidates scoring below this are dropped.", ge=0.0, le=1.0)] = 0.0,
        rerank_field: Annotated[Optional[str], Field(default=None, description="Injected from tool config by middleware — document field (dot-path) whose text is reranked.")] = None,
    ) -> Dict[str, Any]:
        """Rerank the supplied documents against the query."""
        try:
            if not query_text or not isinstance(query_text, str):
                return {"error": "handlers.rerank_documents:query_text must be a non-empty string"}
            if not rerank_field or not str(rerank_field).strip():
                return {"error": "handlers.rerank_documents:rerank_field must be set in the tool config"}
            if documents is None or not isinstance(documents, list):
                return {"error": "handlers.rerank_documents:documents must be a non-empty list of result objects"}
            if not documents:
                return {"results": [], "count": 0, "query_info": {"search_type": "rerank (no documents supplied)", "rerank_field": rerank_field, "limit": limit}}

            candidate_docs, texts = _rerank_candidates(documents, rerank_field)
            if not texts:
                return {
                    "results": documents[:limit],
                    "count": min(len(documents), limit),
                    "query_info": {
                        "search_type": "rerank (skipped — no rerank_field text found)",
                        "rerank_field": rerank_field,
                        "limit": limit,
                    },
                }

            # Voyage rerank; map reranked order back to original documents, applying floor.
            ranked = await self.llm.rerank(query_text, texts, top_k=limit)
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
                reranked_docs.append(doc)

            return {
                "results": reranked_docs,
                "count": len(reranked_docs),
                "query_info": {
                    "search_type": "Voyage rerank (documents)",
                    "rerank_field": rerank_field,
                    "candidates_supplied": len(documents),
                    "candidates_reranked": len(texts),
                    "min_relevance": min_relevance,
                    "limit": limit,
                },
            }
        except Exception as e:
            logger.error(f"Rerank documents failed: {e}")
            return {"error": f"Error executing rerank_documents: {str(e)}"}


class RerankIdsHandler(RerankDocumentsHandler):
    """Fetches documents by _id from the tool's collection, then reranks them."""

    name = "rerank_ids"
    needs_collection = True

    async def run(
        self,
        query_text: Annotated[str, Field(description="Natural language query. Candidates are reranked against this — no vector retrieval or embedding is performed.")],
        candidate_ids: Annotated[Optional[List], Field(default=None, description="Array of document _id values (ObjectId hex strings or ObjectIds) to fetch from the collection and rerank.")] = None,
        limit: Annotated[int, Field(default=10, description="Number of final results to return after reranking.", ge=1, le=50)] = 10,
        candidates: Annotated[int, Field(default=100, description="Max candidate ids to fetch/rerank; incoming ids are truncated to this cap to bound cost.", ge=1, le=500)] = 100,
        min_relevance: Annotated[float, Field(default=0.0, description="Optional floor on relevance_score; candidates scoring below this are dropped.", ge=0.0, le=1.0)] = 0.0,
        projection: Annotated[Optional[List[str]], Field(default=None, description="Extra top-level field names to return, IN ADDITION to the always-included floor (_id, relevance_score, score). Omit for floor-only — drops the large source body.")] = None,
        collection: Annotated[Optional[str], Field(default=None, description="Injected from tool config by middleware.")] = None,
        rerank_field: Annotated[Optional[str], Field(default=None, description="Injected from tool config by middleware — document field (dot-path) whose text is reranked.")] = None,
    ) -> Dict[str, Any]:
        """Fetch the candidate ids, then rerank them against the query."""
        try:
            if not collection or not str(collection).strip():
                raise ValueError("handlers.rerank_ids:collection must be a non-empty string")
            if not query_text or not isinstance(query_text, str):
                return {"error": "handlers.rerank_ids:query_text must be a non-empty string"}
            if not rerank_field or not str(rerank_field).strip():
                return {"error": "handlers.rerank_ids:rerank_field must be set in the tool config"}
            if candidate_ids is None or not isinstance(candidate_ids, list) or not candidate_ids:
                return {"error": "handlers.rerank_ids:candidate_ids must be a non-empty list of _id values"}

            extra = list(projection) if projection else []
            keep_fields = list(dict.fromkeys(list(_RERANK_FLOOR_FIELDS) + extra))

            # Fetch only the fields we return plus rerank_field (needed to feed the reranker).
            # relevance_score is not stored; it is attached after reranking.
            ids = _cast_object_ids(candidate_ids[:candidates])
            fetch_proj = {f: 1 for f in keep_fields if f != "relevance_score"}
            fetch_proj[rerank_field] = 1
            docs = await self.mongo.agg_pipeline(
                collection, [{"$match": {"_id": {"$in": ids}}}, {"$project": fetch_proj}]
            )

            result = await super().run(
                query_text=query_text,
                documents=docs,
                limit=limit,
                min_relevance=min_relevance,
                rerank_field=rerank_field,
            )
            if isinstance(result, dict) and isinstance(result.get("results"), list):
                # Trim the source body (e.g. rerank_field) from the returned docs.
                result["results"] = [_project_doc(d, keep_fields) for d in result["results"]]
            if isinstance(result, dict) and "query_info" in result:
                result["query_info"]["source"] = "id_lookup"
                result["query_info"]["candidate_ids_supplied"] = len(candidate_ids)
                result["query_info"]["candidate_ids_fetched"] = len(docs)
                result["query_info"]["collection"] = collection
                result["query_info"]["projection"] = keep_fields
            return result
        except Exception as e:
            logger.error(f"Rerank ids failed: {e}")
            return {"error": f"Error executing rerank_ids: {str(e)}"}


class TextSearchHandler(QueryHandler):
    name = "text_search"
    config_fields = ("projection",)

    async def run(
        self,
        query_text: Annotated[str, Field(description="Keywords or phrases to search for.")],
        limit: Annotated[int, Field(default=10, description="Maximum number of results to return.", ge=1, le=100)] = 10,
        projection: Annotated[Optional[Dict], Field(default=None, description="Optional $project fields for the results.")] = None,
        collection: Annotated[Optional[str], Field(default=None, description="Injected from tool config by middleware.")] = None,
    ) -> Dict[str, Any]:
        """Full-text keyword search."""
        try:
            if not query_text:
                return {"error": "query_text is required"}
            results = await self.mongo.text_search(collection, query_text, limit, projection=projection)
            return {
                "results": results,
                "count": len(results),
                "query_info": {"query_text": query_text, "limit": limit},
            }
        except Exception as e:
            logger.error(f"Text search failed: {e}")
            return {"error": f"Error executing text_search: {str(e)}"}


class GeospatialSearchHandler(QueryHandler):
    name = "geospatial_search"
    config_fields = ("projection",)

    def prepare(self, tool_name: str, cfg: dict, kwargs: dict) -> dict:
        super().prepare(tool_name, cfg, kwargs)
        current = kwargs.get("geo_field")
        if (current is None or not str(current).strip()) and cfg.get("location_field"):
            kwargs["geo_field"] = cfg["location_field"]
        return kwargs

    def hidden_parameters(self, cfg: dict) -> set:
        return {"geo_field"} if cfg.get("location_field") else set()

    async def run(
        self,
        longitude: Annotated[float, Field(description="Longitude for the center point in WGS84.", ge=-180, le=180)],
        latitude: Annotated[float, Field(description="Latitude for the center point in WGS84.", ge=-90, le=90)],
        limit: Annotated[int, Field(default=10, description="Maximum number of results to return.", ge=1, le=100)] = 10,
        max_distance_meters: Annotated[Optional[float], Field(default=None, description="Optional maximum distance from center in meters.", ge=0)] = None,
        min_distance_meters: Annotated[Optional[float], Field(default=None, description="Optional minimum distance from center in meters.", ge=0)] = None,
        filters: Annotated[Optional[List], Field(default=None, description="Optional list of filters in [field, value] format.")] = None,
        projection: Annotated[Optional[Dict], Field(default=None, description="Optional $project fields for the results.")] = None,
        collection: Annotated[Optional[str], Field(default=None, description="Injected from tool config by middleware.")] = None,
        geo_field: Annotated[Optional[str], Field(default=None, description="Injected from tool config location_field by middleware.")] = None,
    ) -> Dict[str, Any]:
        """Search by distance from a point."""
        try:
            results = await self.mongo.geospatial_search(
                collection=collection,
                longitude=longitude,
                latitude=latitude,
                max_distance_meters=max_distance_meters,
                min_distance_meters=min_distance_meters,
                filters=filters,
                limit=limit,
                geo_field=geo_field,
                projection=projection,
            )
            return {
                "results": results,
                "count": len(results),
                "query_info": {
                    "longitude": longitude,
                    "latitude": latitude,
                    "limit": limit,
                    "max_distance_meters": max_distance_meters,
                    "min_distance_meters": min_distance_meters,
                    "geo_field": geo_field,
                },
            }
        except Exception as e:
            logger.error(f"Geospatial search failed: {e}")
            return {"error": f"Error executing geospatial_search: {str(e)}"}


class HybridSearchHandler(QueryHandler):
    name = "hybrid_search"
    config_fields = ("vector_index", "text_index", "vector_path", "text_fields", "projection")

    async def run(
        self,
        query_text: Annotated[str, Field(description="Natural language query — used for both semantic vector search and BM25 full-text scoring. $rankFusion combines both signals.")],
        limit: Annotated[int, Field(default=10, description="Maximum number of results to return.", ge=1, le=50)] = 10,
        num_candidates: Annotated[int, Field(default=100, description="Vector search candidate pool size.", ge=10, le=1000)] = 100,
        filters: Annotated[Optional[List], Field(default=None, description="Optional list of [field, value] filters. Applied as a $match stage after $rankFusion scoring — narrows fused results by exact field value.")] = None,
        vector_weight: Annotated[float, Field(default=0.6, description="Weight for vector similarity score in fusion (0.0–1.0).", ge=0.0, le=1.0)] = 0.6,
        text_weight: Annotated[float, Field(default=0.4, description="Weight for BM25 text score in fusion (0.0–1.0).", ge=0.0, le=1.0)] = 0.4,
        collection: Annotated[Optional[str], Field(default=None, description="Injected from tool config by middleware.")] = None,
        vector_index: Annotated[Optional[str], Field(default=None, description="Injected from tool config by middleware.")] = None,
        text_index: Annotated[Optional[str], Field(default=None, description="Injected from tool config by middleware.")] = None,
        vector_path: Annotated[Optional[str], Field(default=None, description="Injected from tool config by middleware.")] = None,
        text_fields: Annotated[Optional[List[str]], Field(default=None, description="Injected from tool config by middleware.")] = None,
        projection: Annotated[Optional[Dict], Field(default=None, description="Injected from tool config by middleware.")] = None,
    ) -> Dict[str, Any]:
        """Combined vector and full-text search."""
        try:
            if not collection or not str(collection).strip():
                raise ValueError("handlers.hybrid_search: collection must be a non-empty string")
            if not query_text or not isinstance(query_text, str):
                return {"error": "handlers.hybrid_search: query_text must be a non-empty string"}
            vector_qry, embedding_result = await self.embed(query_text)
            if vector_qry is None:
                return {"error": f"Embedding generation returned unexpected format: {type(embedding_result)}"}
            results = await self.mongo.hybrid_search(
                collection=collection,
                vector_qry=vector_qry,
                query_text=query_text,
                limit=limit,
                num_candidates=num_candidates,
                filters=filters,
                vector_index=vector_index,
                text_index=text_index,
                vector_path=vector_path,
                text_fields=text_fields,
                vector_weight=vector_weight,
                text_weight=text_weight,
                projection=projection,
            )
            return {
                "results": results,
                "count": len(results),
                "query_info": {
                    "embedding_model": _embedding_model(embedding_result),
                    "search_type": "hybrid ($rankFusion)",
                    "vector_weight": vector_weight,
                    "text_weight": text_weight,
                    "limit": limit,
                    "num_candidates": num_candidates,
                },
            }
        except Exception as e:
            logger.error(f"Hybrid search failed: {e}")
            return {"error": f"Error executing hybrid_search: {str(e)}"}


class CustomPipelineHandler(QueryHandler):
    """A stored procedure: the tool config holds the operation and its templates."""

    name = "custom_pipeline"
    template_fields = ("pipeline", "filter", "update", "document", "upsert", "multi")
    hidden_fields = ("collection", "operation", *template_fields)

    def prepare(self, tool_name: str, cfg: dict, kwargs: dict) -> dict:
        # Only declared parameters and 'limit' come from the caller; the rest is the stored config.
        # Parameters are gathered first, so one named like a config field ("filter") is not lost.
        self.fold_params(cfg, kwargs, keep=("params", "limit"))
        self.discard_hidden(cfg, kwargs)
        self.apply_collection(tool_name, cfg, kwargs)
        kwargs["operation"] = cfg.get("operation", "aggregate")
        for field in self.template_fields:
            if cfg.get(field) is not None:
                kwargs[field] = cfg[field]
        return kwargs

    async def run(
        self,
        params: Annotated[Optional[Dict], Field(default=None, description="Values for the stored procedure's declared placeholders (e.g. {\"status\": \"open\"}). Substituted into the configured template.")] = None,
        limit: Annotated[Optional[int], Field(default=None, description="Optional result limit for read operations.", ge=1, le=1000)] = None,
        collection: Annotated[Optional[str], Field(default=None, description="Injected from tool config by middleware.")] = None,
        operation: Annotated[Optional[str], Field(default=None, description="Injected from tool config by middleware.")] = None,
        pipeline: Annotated[Optional[List], Field(default=None, description="Injected from tool config by middleware.")] = None,
        filter: Annotated[Optional[Dict], Field(default=None, description="Injected from tool config by middleware.")] = None,
        update: Annotated[Optional[Dict], Field(default=None, description="Injected from tool config by middleware.")] = None,
        document: Annotated[Optional[Any], Field(default=None, description="Injected from tool config by middleware.")] = None,
        upsert: Annotated[Optional[bool], Field(default=None, description="Injected from tool config by middleware.")] = None,
        multi: Annotated[Optional[bool], Field(default=None, description="Injected from tool config by middleware.")] = None,
        token: Any = None,
    ) -> Dict[str, Any]:
        """Run the configured operation with the caller's parameters."""
        try:
            if not collection or not str(collection).strip():
                return {"error": "handlers.custom_pipeline: collection must be provided in tool config"}
            op = (operation or "aggregate").lower()
            p = params if isinstance(params, dict) else {}

            # ---- Authorization: writes require scope; delete requires stricter scope ----
            read_ops = {"aggregate", "read", "find"}
            if op not in read_ops:
                scopes, client_id = _extract_scopes(token)
                needed = "delete" if op == "delete" else "write"
                if needed not in scopes:
                    logger.error(f"custom_pipeline: insufficient scope '{needed}' for op '{op}' (agent {client_id})")
                    return {"error": f"Insufficient scope: '{needed}' permission required for operation '{op}'."}

            # ---- Read / aggregate ----
            if op in read_ops:
                pl = substitute_params(pipeline or [], p)
                if not isinstance(pl, list):
                    return {"error": "custom_pipeline: configured 'pipeline' must be a list of stages"}
                bad = _pipeline_write_stages(pl)
                if bad:
                    return {"error": f"custom_pipeline: write stage(s) {sorted(bad)} not allowed in read operation"}
                final_pipeline = list(pl)
                if limit is not None and not any("$limit" in s for s in final_pipeline if isinstance(s, dict)):
                    final_pipeline.append({"$limit": limit})
                results = await self.mongo.agg_pipeline(collection, final_pipeline)
                return {
                    "results": results,
                    "count": len(results),
                    "query_info": {"operation": op, "stages_count": len(final_pipeline), "limit_applied": limit},
                }

            # ---- Aggregate write ($merge / $out) ----
            if op == "aggregate_write":
                pl = substitute_params(pipeline or [], p)
                if not isinstance(pl, list) or not pl:
                    return {"error": "custom_pipeline: aggregate_write requires a non-empty 'pipeline'"}
                if not _pipeline_write_stages(pl):
                    return {"error": "custom_pipeline: aggregate_write requires a terminal $merge or $out stage"}
                await self.mongo.agg_pipeline(collection, pl)
                return {"status": "ok", "query_info": {"operation": op, "stages_count": len(pl)}}

            # ---- Update (filter + update doc, upsert/multi) ----
            if op == "update":
                f = substitute_params(filter or {}, p)
                u = substitute_params(update or {}, p)
                if not isinstance(u, dict) or not u:
                    return {"error": "custom_pipeline: update requires a non-empty 'update' document"}
                res = await self.mongo.run_update(collection, f, u, upsert=bool(upsert), multi=bool(multi))
                return {"status": "ok", "result": res, "query_info": {"operation": op}}

            # ---- Insert ----
            if op == "insert":
                doc = substitute_params(document, p)
                if not isinstance(doc, (dict, list)) or not doc:
                    return {"error": "custom_pipeline: insert requires a non-empty 'document' object or array"}
                res = await self.mongo.run_insert(collection, doc)
                return {"status": "ok", "result": res, "query_info": {"operation": op}}

            # ---- Delete ----
            if op == "delete":
                f = substitute_params(filter or {}, p)
                if not isinstance(f, dict) or not f:
                    return {"error": "custom_pipeline: delete requires a non-empty 'filter' (refusing to delete all docs)"}
                res = await self.mongo.run_delete(collection, f, multi=bool(multi))
                return {"status": "ok", "result": res, "query_info": {"operation": op}}

            return {"error": f"custom_pipeline: unknown operation '{op}'"}
        except KeyError as e:
            return {"error": f"custom_pipeline parameter error: {str(e)}"}
        except Exception as e:
            logger.error(f"custom_pipeline failed: {e}")
            return {"error": f"Error executing custom_pipeline: {str(e)}"}


BUILTIN_HANDLERS = (
    VectorSearchHandler,
    VectorRerankSearchHandler,
    RerankDocumentsHandler,
    RerankIdsHandler,
    TextSearchHandler,
    GeospatialSearchHandler,
    HybridSearchHandler,
    CustomPipelineHandler,
)
