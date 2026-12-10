"""Embeddings, rerank and their result cache."""

import asyncio
import datetime
import hashlib
import json
import logging
import os
from typing import Any, Dict, List, Optional

import httpx
from bson.binary import Binary, BinaryVectorDtype

logger = logging.getLogger(__name__)


class EmbeddingClient:
    """Voyage and Bedrock embeddings, Voyage rerank, and the mcp_cache result cache."""

    def __init__(self, settings):
        self.settings = settings

    def _bedrock_runtime(self):
        """Lazily create the Bedrock runtime client used by non-Voyage embedding models."""
        client = getattr(self, "_bedrock_runtime_client", None)
        if client is None:
            try:
                import boto3
                from botocore.config import Config as BotoConfig
            except ImportError as error:
                from .extras import missing_extra_error

                raise missing_extra_error("Bedrock embedding", "aws") from error

            client = self._bedrock_runtime_client = boto3.client(
                "bedrock-runtime",
                region_name=self.settings.aws_region,
                config=BotoConfig(
                    read_timeout=120,
                    connect_timeout=10,
                    retries={"max_attempts": 2, "mode": "adaptive"},
                ),
            )
        return client

    async def generate_embedding(self, text: str, model_id: Optional[str] = None, is_query: bool = True) -> list:
        """Generates an embedding for the input text using the given model.
        
        Args:
            text: Input text to embed.
            model_id: The ID of the model to use. Defaults to self.settings.EMBEDDING_MODEL_ID.
                      Routes to Voyage AI for "voyage-*" models, Bedrock for "amazon.*" models.
            is_query: True (default) embeds as a QUERY (search text); pass False for stored
                      DOCUMENTS (memory/strategy/schema content) so Voyage uses input_type=
                      "document" for better asymmetric retrieval. Ignored for Bedrock models.
        
        Returns:
            list: Embedding vector (list of floats) produced by the model.
        """
        if model_id is None:
            model_id = self.settings.EMBEDDING_MODEL_ID

        # Resolve the effective model up front so the cache key is identical between the
        # cache-check and the cache-store, and across the query/document + voyage/bedrock
        # paths (query embeds resolve to QUERY_EMBEDDING_MODEL_ID). Keying by model means two
        # different embedding models never collide on the same text and return each other's
        # vectors.
        if model_id.startswith("voyage-"):
            effective_model = self._resolve_voyage_model(model_id, is_query)
        else:
            effective_model = model_id

        # Cache QUERY embeddings only (deterministic + high reuse on the search path).
        # Document embeds are one-off stored content — low reuse.
        use_cache = is_query and self._cache_enabled("EMBED_CACHE")
        if use_cache:
            cached = await self._embed_cache_get(effective_model, text)
            if cached is not None:
                return cached

        if model_id.startswith("voyage-"):
            enabled, _linger_s, _max_batch = self._embed_cfg()
            if enabled:
                # Coalesce concurrent single embeds into ONE batched Voyage call.
                result = await self._coalesced_embed(text, model_id, is_query=is_query)
            else:
                result = await self.generate_voyage_embeddings(text, model_id=model_id, is_query=is_query)
        else:
            logger.debug(f"Generating embedding using Bedrock model {model_id} for input text of length {len(text)}")
            # amazon.* — use Bedrock. Titan returns the vector at the TOP level of the response
            # body ({"embedding": [...], "inputTextTokenCount": N}), NOT nested under data[0].
            body = json.dumps({"inputText": text})
            runtime = self._bedrock_runtime()
            loop = asyncio.get_event_loop()
            response = await loop.run_in_executor(
                None,
                lambda: runtime.invoke_model(
                    modelId=model_id,
                    contentType="application/json",
                    accept="application/json",
                    body=body
                )
            )
            data = json.loads(response["body"].read())
            result = {
                "embedding_model": model_id,
                "vector": data["embedding"],
            }

        if use_cache and isinstance(result, dict) and result.get("vector"):
            # Embeddings are immutable for a given (model, text) — safe to cache long.
            # Default 30 days; override via EMBED_CACHE_TTL (seconds).
            await self._embed_cache_put(effective_model, text, result, self._cache_ttl("EMBED_CACHE_TTL", 2592000))
        return result


    def _get_voyage_client(self) -> "httpx.AsyncClient":
        """Lazily create a SHARED, pooled httpx client for Voyage embedding/rerank calls.

        Reused across all calls on this instance (memory intakes funnel through the shared
        llm_client) so we don't open a fresh TLS connection per embedding — that per-call
        client churn caused ConnectTimeout storms under sub-agent fan-out. Connection reuse +
        a bounded pool + a generous connect timeout make concurrent embeds resilient.
        """
        c = getattr(self, "_voyage_http", None)
        if c is None or c.is_closed:
            limits = httpx.Limits(max_connections=20, max_keepalive_connections=10)
            timeout = httpx.Timeout(connect=15.0, read=60.0, write=15.0, pool=15.0)
            c = self._voyage_http = httpx.AsyncClient(limits=limits, timeout=timeout)
        return c

    def _embed_semaphore(self) -> "asyncio.Semaphore":
        """Bound concurrent embedding requests (default 8; override via EMBED_MAX_CONCURRENCY).

        Per-instance → per-worker cap, so it scales naturally with uvicorn --workers.
        """
        s = getattr(self, "_embed_sema", None)
        if s is None:
            limit = getattr(self.settings, "EMBED_MAX_CONCURRENCY", None) or os.environ.get("EMBED_MAX_CONCURRENCY") or 8
            s = self._embed_sema = asyncio.Semaphore(int(limit))
        return s

    # ------------------------------------------------------------------
    # Embedding / rerank result cache (mcp_config.mcp_cache)
    # ------------------------------------------------------------------
    # Query embeddings are deterministic — the same query text always yields the same
    # vector — so we cache them keyed by sha256(text) as the document _id (auto-indexed,
    # no extra index needed). Vectors are stored as BSON binData float32 (subtype 9) to
    # keep docs compact and avoid float-array bloat. A TTL index on expires_at lets Mongo
    # auto-purge stale entries. Reranks are cached by (model, query, candidate docs, top_k)
    # since a rerank score depends on all of them. Cache lives in the backend server's one
    # long-lived event loop, so the Motor client stays loop-stable (no per-turn reset).

    def _cache_enabled(self, env_name: str) -> bool:
        raw = getattr(self.settings, env_name, None)
        if raw is None:
            raw = os.environ.get(env_name, "1")
        return str(raw).strip().lower() not in ("0", "false", "no", "off")

    def _cache_ttl(self, env_name: str, default: int = 300) -> int:
        raw = getattr(self.settings, env_name, None) or os.environ.get(env_name) or default
        try:
            return max(1, int(raw))
        except (TypeError, ValueError):
            return default

    async def _get_cache_collection(self):
        """Lazy Motor handle to mcp_config.mcp_cache with a TTL index (created once)."""
        mc = getattr(self, "_cache_mongo", None)
        if mc is None:
            from .mongodb_client import MongoDBClient
            mc = self._cache_mongo = MongoDBClient(settings=self.settings)
        await mc.ensure_connection()
        col = mc.get_collection("mcp_cache")
        if not getattr(self, "_cache_ttl_index_ready", False):
            try:
                # A TTL index on expires_at may already exist under another name (setup
                # creates mcp_cache_entry_ttl). Reuse it rather than creating a
                # duplicate, which Mongo rejects with IndexOptionsConflict.
                existing = await col.index_information()
                has_ttl = any(
                    spec.get("expireAfterSeconds") is not None
                    and any(field == "expires_at" for field, _dir in spec.get("key", []))
                    for spec in existing.values()
                )
                if not has_ttl:
                    await col.create_index("expires_at", expireAfterSeconds=0, name="cache_ttl")
            except Exception as e:
                logger.debug("mcp_cache TTL index ensure failed (non-fatal): %s", e)
            self._cache_ttl_index_ready = True
        return col

    @staticmethod
    def _embed_cache_id(model: str, text: str) -> str:
        # Key by (model, text): the same text embedded by different models yields different
        # vectors, so the model MUST be part of the identity or caches collide.
        h = hashlib.sha256()
        h.update((model or "").encode("utf-8")); h.update(b"\x00")
        h.update(text.encode("utf-8"))
        return "emb:" + h.hexdigest()

    async def _embed_cache_get(self, model: str, text: str) -> Optional[dict]:
        try:
            col = await self._get_cache_collection()
            doc = await col.find_one({"_id": self._embed_cache_id(model, text)})
        except Exception as e:
            logger.debug("embed cache get failed (non-fatal): %s", e)
            return None
        if not doc or doc.get("vector") is None:
            return None
        vec = doc["vector"]
        try:
            vector = list(vec.as_vector().data)   # binData float32 -> list[float]
        except AttributeError:
            vector = list(vec)                    # legacy: stored as a plain array
        return {"embedding_model": doc.get("embedding_model"), "vector": vector}

    async def _embed_cache_put(self, model: str, text: str, result: dict, ttl: int) -> None:
        try:
            vector = result.get("vector")
            if not vector:
                return
            col = await self._get_cache_collection()
            now = datetime.datetime.now(datetime.timezone.utc)
            _id = self._embed_cache_id(model, text)
            await col.update_one(
                {"_id": _id},
                {"$set": {
                    "type": "embedding",
                    "embedding_model": result.get("embedding_model"),
                    "vector": Binary.from_vector([float(x) for x in vector], BinaryVectorDtype.FLOAT32),
                    "expires_at": now + datetime.timedelta(seconds=ttl),
                    "updated_at": now,
                }},
                upsert=True,
            )
        except Exception as e:
            logger.warning("embed cache put FAILED: _id=%s err=%r", self._embed_cache_id(model, text), e)

    @staticmethod
    def _rerank_cache_id(model: str, query: str, documents: List[str], top_k: Optional[int]) -> str:
        h = hashlib.sha256()
        h.update(model.encode("utf-8")); h.update(b"\x00")
        h.update(query.encode("utf-8")); h.update(b"\x00")
        for d in documents:
            h.update(str(d).encode("utf-8")); h.update(b"\x00")
        h.update(str(top_k).encode("utf-8"))
        return "rrk:" + h.hexdigest()

    async def _rerank_cache_get(self, cache_id: str, documents: List[str]) -> Optional[List[dict]]:
        try:
            col = await self._get_cache_collection()
            doc = await col.find_one({"_id": cache_id})
        except Exception as e:
            logger.debug("rerank cache get failed (non-fatal): %s", e)
            return None
        if not doc or doc.get("results") is None:
            return None
        # Rehydrate the document text from the caller's list (we only cache index+score).
        out = []
        for r in doc["results"]:
            idx = r.get("index")
            entry = {"index": idx, "relevance_score": r.get("relevance_score")}
            if isinstance(idx, int) and 0 <= idx < len(documents):
                entry["document"] = documents[idx]
            out.append(entry)
        return out

    async def _rerank_cache_put(self, cache_id: str, results: List[dict], ttl: int) -> None:
        try:
            col = await self._get_cache_collection()
            now = datetime.datetime.now(datetime.timezone.utc)
            slim = [{"index": r.get("index"), "relevance_score": r.get("relevance_score")} for r in results]
            await col.update_one(
                {"_id": cache_id},
                {"$set": {
                    "type": "rerank",
                    "results": slim,
                    "expires_at": now + datetime.timedelta(seconds=ttl),
                    "updated_at": now,
                }},
                upsert=True,
            )
            logger.debug("rerank cache WRITE ok: _id=%s entries=%d ttl=%d", cache_id, len(slim), ttl)
        except Exception as e:
            logger.warning("rerank cache put FAILED: _id=%s err=%r", cache_id, e)

    # ------------------------------------------------------------------
    # Embedding request-coalescing (micro-batching)
    # ------------------------------------------------------------------
    # Many independent concurrent generate_embedding() callers (e.g. fan-out sub-agent
    # intakes) are collected into ONE batched Voyage call. Each caller awaits a future;
    # a short linger window (or hitting max-batch) triggers a flush that fires the batch
    # and resolves every future. All on the single event loop — no locks needed (buffer
    # mutations happen between awaits). Grouped by (resolved_model_id, input_type) since a
    # Voyage batch is one model + one input_type.

    def _embed_cfg(self):
        """(enabled, linger_seconds, max_batch) — from settings/env, cached. Voyage caps batch at 1000."""
        cfg = getattr(self, "_embed_cfg_cache", None)
        if cfg is None:
            raw_enabled = getattr(self.settings, "EMBED_BATCH", None)
            if raw_enabled is None:
                raw_enabled = os.environ.get("EMBED_BATCH", "0")
            enabled = str(raw_enabled).strip().lower() not in ("0", "false", "no", "off")
            linger_ms = int(getattr(self.settings, "EMBED_BATCH_LINGER_MS", None) or os.environ.get("EMBED_BATCH_LINGER_MS") or 20)
            max_batch = int(getattr(self.settings, "EMBED_MAX_BATCH", None) or os.environ.get("EMBED_MAX_BATCH") or 128)
            max_batch = max(1, min(max_batch, 1000))  # Voyage API hard cap
            cfg = self._embed_cfg_cache = (enabled, max(0.0, linger_ms / 1000.0), max_batch)
        return cfg

    def _resolve_voyage_model(self, model_id: Optional[str], is_query: bool) -> str:
        """Mirror generate_voyage_embeddings model resolution so batched + single paths agree."""
        if is_query:
            model_id = self.settings.QUERY_EMBEDDING_MODEL_ID
        if model_id is None:
            model_id = self.settings.EMBEDDING_MODEL_ID
        if not str(model_id).startswith("voyage-"):
            model_id = "voyage-4"
        return model_id

    async def _coalesced_embed(self, text: str, model_id: Optional[str], is_query: bool) -> dict:
        """Buffer this embed and await its slot in the next batched Voyage call."""
        if not hasattr(self, "_embed_buffers"):
            self._embed_buffers: Dict[tuple, list] = {}
            self._embed_timers: Dict[tuple, Any] = {}
        resolved = self._resolve_voyage_model(model_id, is_query)
        input_type = "query" if is_query else "document"
        key = (resolved, input_type)
        _, linger_s, max_batch = self._embed_cfg()
        loop = asyncio.get_event_loop()
        fut = loop.create_future()
        buf = self._embed_buffers.setdefault(key, [])
        buf.append((text, fut))
        if len(buf) >= max_batch:
            self._cancel_embed_timer(key)
            loop.create_task(self._flush_embed(key))
        elif key not in self._embed_timers:
            self._embed_timers[key] = loop.call_later(linger_s, self._fire_embed_flush, key)
        return await fut

    def _fire_embed_flush(self, key):
        self._embed_timers.pop(key, None)
        asyncio.get_event_loop().create_task(self._flush_embed(key))

    def _cancel_embed_timer(self, key):
        t = self._embed_timers.pop(key, None)
        if t is not None:
            t.cancel()

    async def _flush_embed(self, key):
        """Drain up to max_batch pending embeds for `key`, fire one batch, resolve futures."""
        self._cancel_embed_timer(key)
        buf = self._embed_buffers.get(key)
        if not buf:
            return
        _, _, max_batch = self._embed_cfg()
        # Drain atomically (no await between slice + delete on the single loop thread).
        items = buf[:max_batch]
        del buf[:len(items)]
        if buf:  # leftover beyond max_batch — schedule another drain
            asyncio.get_event_loop().create_task(self._flush_embed(key))
        model_id, input_type = key
        texts = [t for t, _ in items]
        try:
            results = await self.generate_voyage_embeddings_batch(
                texts, model_id=model_id, is_query=(input_type == "query"),
            )
        except Exception as e:
            for _, fut in items:
                if not fut.done():
                    fut.set_exception(e)
            return
        n = len(results)
        for i, (_, fut) in enumerate(items):
            if fut.done():
                continue
            if i < n:
                fut.set_result(results[i])
            else:
                fut.set_exception(RuntimeError("voyage batch returned fewer results than inputs"))

    async def generate_voyage_embeddings(self, text: str, model_id: Optional[str] = None, is_query: bool = True) -> list:
        """Generates an embedding for the input text using the Voyage AI API.
        https://www.mongodb.com/docs/api/doc/atlas-embedding-and-reranking-api/operation/operation-createembedding
        Args:
            text: Input text to embed.
            model_id: Voyage model to use. Defaults to self.settings.EMBEDDING_MODEL_ID.
            is_query: Whether the embedding is for a query. Defaults to True.
        
        Returns:
            list: Embedding vector (list of floats) produced by the model.
        """
        api_key = self.settings.mongo_voyage_apikey()
        if is_query:
            model_id = self.settings.QUERY_EMBEDDING_MODEL_ID   
        if model_id is None:                                     
            model_id = self.settings.EMBEDDING_MODEL_ID
        if not model_id.startswith("voyage-"):
            logger.debug(f"Model ID {model_id} for generate_voyage_embeddings is not a Voyage model. Defaulting to {model_id}.")
            model_id = "voyage-4"  # default to voyage-4 if not specified or incorrectly specified
            
        
        # voyage distinguishes between query and document embeddings for better performance
        input_type = "query" if is_query else "document"
        
        logger.debug(f"Using {input_type} embedding model: {model_id}")
        
        max_retries = 6
        base_delay = 2.0  # seconds
        client = self._get_voyage_client()
        sema = self._embed_semaphore()
        last_exc: Optional[Exception] = None
        for attempt in range(max_retries):
            try:
                # Cap concurrent in-flight embedding requests (fan-out storms caused
                # ConnectTimeout); hold the slot only for the POST, release during backoff.
                async with sema:
                    response = await client.post(
                        "https://ai.mongodb.com/v1/embeddings",
                        headers={
                            "Authorization": f"Bearer {api_key}",
                            "Content-Type": "application/json",
                        },
                        json={
                            "input": text,
                            "model": model_id,
                            "input_type": input_type
                        },
                    )
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout,
                    httpx.PoolTimeout, httpx.WriteTimeout, httpx.RemoteProtocolError) as e:
                last_exc = e
                delay = base_delay * (2 ** attempt)
                logger.warning(
                    f"Voyage transport error {type(e).__name__} (attempt {attempt+1}/{max_retries}) — retrying in {delay:.1f}s"
                )
                await asyncio.sleep(delay)
                continue
            if response.status_code == 429 or response.status_code >= 500:
                retry_after = float(response.headers.get("Retry-After", base_delay * (2 ** attempt)))
                logger.warning(
                    f"Voyage {response.status_code} — waiting {retry_after:.1f}s (attempt {attempt+1}/{max_retries})"
                )
                await asyncio.sleep(retry_after)
                continue
            response.raise_for_status()
            data = response.json()
            return {
                "embedding_model": model_id,
                "vector": data["data"][0]["embedding"]
            }
        raise RuntimeError(f"generate_voyage_embeddings: exceeded {max_retries} retries (last error: {last_exc})")

    async def generate_voyage_embeddings_batch(
        self,
        texts: List[str],
        model_id: Optional[str] = None,
        is_query: bool = False,
        batch_size: int = 1000,
    ) -> List[dict]:
        """Generate embeddings for a list of texts using the Voyage AI API.

        Splits *texts* into batches of up to *batch_size* (max 1000 per API limit),
        sends each batch in a single request, and returns results in input order.
        https://www.mongodb.com/docs/api/doc/atlas-embedding-and-reranking-api/operation/operation-createembedding
        Args:
            texts: List of strings to embed.
            model_id: Voyage model to use. Defaults to EMBEDDING_MODEL_ID (document)
                      or QUERY_EMBEDDING_MODEL_ID (query).
            is_query: When True, uses the query embedding model and input_type="query".
            batch_size: Items per API call. Capped at 1000 (API maximum).

        Returns:
            List of dicts, one per input text, each with keys:
                - "embedding_model": str
                - "vector": list[float]
        """
        api_key = self.settings.mongo_voyage_apikey()
        if is_query:
            model_id = model_id or self.settings.QUERY_EMBEDDING_MODEL_ID
        if model_id is None:
            model_id = self.settings.EMBEDDING_MODEL_ID
        if not model_id.startswith("voyage-"):
            model_id = "voyage-4"

        input_type = "query" if is_query else "document"
        batch_size = min(batch_size, 1000)

        results: List[dict] = [None] * len(texts)

        max_retries = 6
        base_delay = 2.0

        client = self._get_voyage_client()
        sema = self._embed_semaphore()
        for batch_start in range(0, len(texts), batch_size):
            batch = texts[batch_start: batch_start + batch_size]
            last_exc: Optional[Exception] = None
            for attempt in range(max_retries):
                try:
                    async with sema:
                        response = await client.post(
                            "https://ai.mongodb.com/v1/embeddings",
                            headers={
                                "Authorization": f"Bearer {api_key}",
                                "Content-Type": "application/json",
                            },
                            json={
                                "input": batch,
                                "model": model_id,
                                "input_type": input_type,
                            },
                        )
                except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout,
                        httpx.PoolTimeout, httpx.WriteTimeout, httpx.RemoteProtocolError) as e:
                    last_exc = e
                    delay = base_delay * (2 ** attempt)
                    logger.warning(
                        f"Voyage batch transport error {type(e).__name__} "
                        f"(batch {batch_start}, attempt {attempt + 1}/{max_retries}) — retrying in {delay:.1f}s"
                    )
                    await asyncio.sleep(delay)
                    continue
                if response.status_code == 429 or response.status_code >= 500:
                    retry_after = float(
                        response.headers.get("Retry-After", base_delay * (2 ** attempt))
                    )
                    logger.warning(
                        f"Voyage batch {response.status_code} — waiting {retry_after:.1f}s "
                        f"(batch {batch_start}, attempt {attempt + 1}/{max_retries})"
                    )
                    await asyncio.sleep(retry_after)
                    continue
                response.raise_for_status()
                data = response.json()
                # data["data"] is ordered by "index" within the batch
                for item in data["data"]:
                    global_idx = batch_start + item["index"]
                    results[global_idx] = {
                        "embedding_model": model_id,
                        "vector": item["embedding"],
                    }
                break  # success — move to next batch
            else:
                raise RuntimeError(
                    f"generate_voyage_embeddings_batch: exceeded {max_retries} retries "
                    f"on batch starting at index {batch_start} (last error: {last_exc})"
                )

        return results

    async def embed_documents(self, texts: List[str]) -> List[dict]:
        """Document embeddings for many texts with EMBEDDING_MODEL_ID, in input order."""
        if self.settings.EMBEDDING_MODEL_ID.startswith("voyage-"):
            return await self.generate_voyage_embeddings_batch(texts, is_query=False)
        return [await self.generate_embedding(text, is_query=False) for text in texts]

    async def rerank(
        self,
        query: str,
        documents: List[str],        
        top_k: Optional[int] = 10,
        truncation: bool = True,
    ) -> List[dict]:
        """Rerank *documents* against *query* using the Voyage AI reranker API.

        Returns a list of dicts sorted by descending relevance_score:
            [{"index": <original_index>, "document": <str>, "relevance_score": <float>}, ...]

        Raises httpx.HTTPStatusError on API errors.
        """
        model = getattr(self.settings, "RERANK_MODEL_ID", "rerank-2.5")
        # Cache by (model, query, candidate docs, top_k) — a rerank score depends on all of
        # them. On a hit we rehydrate document text from the caller's list (only index+score
        # are stored) so the cached doc stays small.
        use_cache = self._cache_enabled("RERANK_CACHE") and bool(documents)
        cache_id = None
        if use_cache:
            cache_id = self._rerank_cache_id(model, query, documents, top_k)
            cached = await self._rerank_cache_get(cache_id, documents)
            if cached is not None:
                logger.debug("rerank cache HIT: _id=%s docs=%d", cache_id, len(documents))
                return cached
            logger.debug("rerank cache MISS: _id=%s docs=%d top_k=%s", cache_id, len(documents), top_k)
        else:
            logger.debug("rerank cache DISABLED: enabled=%s docs=%d", self._cache_enabled("RERANK_CACHE"), len(documents))
        api_key = self.settings.mongo_voyage_apikey()
        payload: Dict[str, Any] = {
            "query": query,
            "documents": documents,
            "model": model,
            "truncation": truncation,
            "top_k": top_k
        }
        
        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://ai.mongodb.com/v1/rerank",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            response.raise_for_status()
            data = response.json()

        results = data.get("data", [])
        if use_cache and results:
            # 30-day default: rerank scores are deterministic for a fixed (model, query,
            # docs, top_k). Override via RERANK_CACHE_TTL (seconds).
            await self._rerank_cache_put(cache_id, results, self._cache_ttl("RERANK_CACHE_TTL", 2592000))
        elif use_cache:
            logger.warning("rerank cache NOT written: empty results (data keys=%s)", list(data.keys()))
        return results
