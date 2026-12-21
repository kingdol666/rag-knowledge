"""向量与两阶段检索 API 路由。"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from app.config import config
from app.models.search_models import (
    BatchIndexDocumentRequest,
    BatchVectorSearchRequest,
    ContextRequest,
    EmbedTextRequest,
    IndexDocumentRequest,
    ReindexRequest,
    RerankRequest,
    TwoStageSearchRequest,
    VectorSearchRequest,
)
from app.services.embedding_service import EmbeddingService
from app.services.reranker_service import RerankerService
from app.services.storage_reader_service import storage_reader, StorageReaderService
from app.services.two_stage_search_service import (
    PrimarySearchUnavailable, _vector_runner, two_stage_search_service,
)
from app.services.vector_service import vector_service as _vs
from app.services.vector_service import VectorUnavailableError
from app.api.deps.auth import verify_token

# vector_service with graceful fallback
def _get_vs():
    if hasattr(_vs, 'is_ready') and _vs.is_ready():
        return _vs
    return None

logger = logging.getLogger(__name__)

# Lazily import graph_service to avoid dependency on neo4j when graph is disabled
def _get_graph_service():
    try:
        from app.services.graph_service import graph_service as _gs
        return _gs
    except ImportError:
        logger.warning("graph_service not available (neo4j not installed)")
        return None


def _find_vector_similar_docs(doc_path: str, content: str, kb_id: str) -> list[dict]:
    """计算新文档与已有文档的向量相似度，返回 top-3 相似文档。

    用于给 graph_service.index_document 的 similar_docs 参数。
    用新文档的内容作为 query，在向量库搜索最相似的文档。
    """
    try:
        vs = _get_vs()
        if not vs:
            return []
        # 用文档内容前 2000 字作为查询
        query = content[:2000] if content else ""
        if not query:
            return []
        results = vs.search(query=query, kb_id=kb_id, top_k=3,
                            score_threshold=config.vector_score_threshold)
        # 排除自身
        return [
            {"doc_path": r["doc_path"], "score": r["score"]}
            for r in results
            if r.get("doc_path", "") != doc_path
        ]
    except Exception as e:
        logger.warning("Vector similar docs calc failed: %s", e)
        return []


router = APIRouter(prefix="/api/v1/search", tags=["Search"])


@router.get("/debug-paths")
async def debug_paths(kb_id: str = "", doc_path: str = "") -> dict[str, Any]:
    """Debug: test path resolution logic. Dev-mode only — exposes internal
    storage paths, KB enumeration, and config internals that have no place in
    a production deployment."""
    if config.app_mode != "dev":
        raise HTTPException(404, "Not found")
    kbs = storage_reader.list_knowledge_bases()
    kb_path = next(
        (kb["path"] for kb in kbs
         if kb["kb_id"] == kb_id or kb["path"] == kb_id),
        ""
    ) if kb_id else ""
    resolved = f"{kb_path}/{doc_path}" if kb_path and doc_path else doc_path
    content = storage_reader.read_document_content(resolved) if resolved else ""
    return {
        "kb_id": kb_id,
        "kb_path": kb_path,
        "doc_path": doc_path,
        "resolved": resolved,
        "content_len": len(content) if content else 0,
        "kbs_count": len(kbs),
        "kbs": [{"id": k["kb_id"], "path": k["path"]} for k in kbs[:5]],
        "storage_root": str(storage_reader.root),
        "tree_fs_exists": storage_reader.tree_fs_path.exists(),
        "config_tree_fs_root": config.storage_tree_fs_root,
    }


@router.post("/vector")
async def vector_search(req: VectorSearchRequest) -> dict[str, Any]:
    """Pure vector search. Optional wait budgets do not cancel backend work."""
    if not config.vector_enabled:
        raise HTTPException(503, "Vector search is disabled")
    vs = _get_vs()
    if not vs:
        # 向量通道不可用必须表现为失败：返回 success=True + 空结果会让调用方
        # 把「服务没准备好」误判成「库里没有相关内容」。
        raise HTTPException(503, detail={
            "error": "vector_unavailable",
            "detail": "vector service not ready (embedding model unavailable)",
            "retrieval": {"degraded": True, "status": "unavailable",
                          "degraded_reasons": ["vector_unavailable"]},
        })
    kwargs = dict(
        query=req.query, kb_id=req.kb_id, top_k=req.top_k, doc_paths=req.doc_paths,
        score_threshold=req.score_threshold, balance_kbs=req.balance_kbs)
    try:
        if req.wait_budget_ms is None:
            results = await asyncio.to_thread(vs.search, **kwargs)
        else:
            status, results = await asyncio.to_thread(
                _vector_runner.run, lambda: vs.search(**kwargs), req.wait_budget_ms)
            if status != "completed":
                raise HTTPException(503, detail={
                    "error": f"vector_{status}",
                    "detail": "wait ended; synchronous vector work may continue",
                    "retrieval": {"degraded": True, "degraded_reasons": [f"vector_{status}"],
                                  "status": status},
                })
            return {"success": True, "results": results, "count": len(results),
                    "retrieval": {"degraded": False, "status": "completed"}}
    except VectorUnavailableError as e:
        raise HTTPException(503, detail={
            "error": "vector_unavailable",
            "detail": str(e),
            "retrieval": {"degraded": True, "status": "unavailable",
                          "degraded_reasons": ["embedding_not_ready"]},
        }) from e
    return {"success": True, "results": results, "count": len(results)}


@router.post("/batch-vector")
async def batch_vector_search(req: BatchVectorSearchRequest) -> dict[str, Any]:
    """批量向量相似度查询：对多个源文档，找出与每个源文档最相似的文档片段。

    典型使用场景：
    - 跨文档相似度分析
    - 批量文档去�?   - 相关文档发现

    Args:
        query_doc_paths: 源文档路径列表（相对于 tree-fs root）
        kb_id: 可选，限定在某个知识库内搜�?        top_k: 每个源文档返回的相似文档�?        score_threshold: 最低余弦相似度阈值 (0~1)

    Returns:
        {success, results: {doc_path: [{content, score, matched_doc_path, ...}], ...}}
    """
    if not config.vector_enabled:
        raise HTTPException(503, "Vector search is disabled")
    vs = _get_vs()
    if not vs:
        return {"success": True, "results": {}, "count": 0, "note": "vector service not ready"}
    results = await asyncio.to_thread(
        vs.find_similar_docs,
        doc_paths=req.query_doc_paths,
        kb_id=req.kb_id,
        top_k=req.top_k,
        score_threshold=req.score_threshold,
    )
    total = sum(len(v) for v in results.values())
    return {"success": True, "results": results, "count": total}


@router.post("/two-stage")
async def two_stage_search(req: TwoStageSearchRequest) -> dict[str, Any]:
    """两阶段精准检索：广搜索 → 文档向量精筛。"""
    if not config.vector_enabled:
        raise HTTPException(503, "Vector search is disabled")
    try:
        result = await two_stage_search_service.search_async(
            query=req.query, kb_id=req.kb_id,
            stage1_top_k=req.stage1_top_k, stage2_top_k=req.stage2_top_k,
            enable_graph_expansion=req.enable_graph_expansion,
            score_threshold=req.score_threshold,
            balance_kbs=req.balance_kbs,
            graph_budget_ms=req.graph_budget_ms,
            vector_budget_ms=req.vector_budget_ms,
            allow_scope_fallback=req.allow_scope_fallback,
        )
    except PrimarySearchUnavailable as exc:
        if exc.status == "capacity_exhausted":
            raise HTTPException(429, "Primary search queue is full; retry later",
                                headers={"Retry-After": "1"}) from exc
        raise HTTPException(503, "Primary search wait timed out; synchronous work may still be running",
                            headers={"Retry-After": "1"}) from exc
    return {"success": True, **result}


@router.post("/rerank")
async def rerank(req: RerankRequest) -> dict[str, Any]:
    """Cross-encoder 重排：对 GHR 内容门保留的候选 chunk 打分（0..1）。

    `scores` 与 `candidates` 一一对应（含空文本，分数为 0），`ranking` 是按分数
    降序的下标。重排模型不可用时返回 503 `reranker_unavailable`，由调用方降级。
    """
    texts = [str(t) for t in (req.candidates or [])]
    if not texts:
        return {"success": True, "model": RerankerService.model_name(),
                "scores": [], "ranking": [], "count": 0, "ms": 0.0}
    if not RerankerService.is_available():
        raise HTTPException(503, detail={
            "error": "reranker_unavailable",
            "detail": "reranker is disabled or its model could not be loaded",
            "retrieval": {"degraded": True, "degraded_reasons": ["reranker_unavailable"]},
        })
    t0 = time.perf_counter()
    scores = await asyncio.to_thread(RerankerService.rerank, req.query, texts)
    ms = round((time.perf_counter() - t0) * 1000.0, 1)
    if scores is None or len(scores) != len(texts):
        raise HTTPException(503, detail={
            "error": "reranker_failed",
            "detail": "reranker inference failed; caller should keep its ordering",
            "retrieval": {"degraded": True, "degraded_reasons": ["reranker_failed"]},
        })
    order = sorted(range(len(scores)), key=lambda i: (-scores[i], i))
    if req.top_n:
        order = order[: int(req.top_n)]
    return {"success": True, "model": RerankerService.model_name(),
            "scores": [round(float(s), 6) for s in scores],
            "ranking": order, "count": len(scores), "ms": ms}


@router.post("/embed")
async def embed_texts(req: EmbedTextRequest) -> dict[str, Any]:
    """任意文本向量化（与向量索引同一模型，L2 归一化；点积即余弦）。

    供 kb-mcp 的 GHR 目录发现计算 query↔目录卡相似度。
    """
    texts = [str(t)[:2000] for t in (req.texts or [])]
    if not texts:
        return {"success": True, "model": config.embedding_model_name,
                "dimensions": 0, "embeddings": [], "count": 0, "ms": 0.0}
    t0 = time.perf_counter()
    vecs = await asyncio.to_thread(EmbeddingService.embed, texts)
    ms = round((time.perf_counter() - t0) * 1000.0, 1)
    if not vecs or len(vecs) != len(texts):
        raise HTTPException(503, detail={
            "error": "embedding_unavailable",
            "detail": "embedding model unavailable",
            "retrieval": {"degraded": True, "degraded_reasons": ["embedding_unavailable"]},
        })
    return {"success": True, "model": config.embedding_model_name,
            "dimensions": len(vecs[0]), "embeddings": vecs,
            "count": len(vecs), "ms": ms}


@router.post("/context")
async def kb_context(req: ContextRequest) -> dict[str, Any]:
    """闭环任务前知识注入原语（plan 阶段 5）。

    一次调用 = 定向两阶段检索（快车道，秒级）+ 跨库经验检索。
    预览定位：证据只做定位（标注 unverified=true）；结论级引用请调用方
    用 kb_doc_read / kb_hier_search 返回的 chunk 原文核对并逐字引用。延迟预算 ≤2s。
    """
    import time as _time
    t0 = _time.perf_counter()
    if not req.task_desc.strip():
        raise HTTPException(400, "task_desc must not be empty")
    ts = await asyncio.to_thread(
        two_stage_search_service.search,
        query=req.task_desc, kb_id=req.kb_scope,
        stage1_top_k=20, stage2_top_k=req.top_k,
        enable_graph_expansion=False, score_threshold=None,
        balance_kbs=True,
    )
    evidence = (ts.get("stage2") or {}).get("results", [])
    try:
        from app.services.experience_service import experience_service
        exp = await experience_service.search_experiences_global(req.task_desc, top_k=req.top_k)
    except Exception as exc:  # noqa: BLE001 — 经验通道失败不阻塞证据注入
        logger.warning("context: experience search failed: %s", exc)
        exp = {}
    experiences = exp.get("experiences", []) if isinstance(exp, dict) else []
    return {
        "success": True,
        "task_desc": req.task_desc,
        "evidence": [{"doc_path": e.get("doc_path"), "kb_id": e.get("kb_id"),
                      "score": e.get("score"), "content": e.get("content"),
                      "unverified": True} for e in evidence],
        "experiences": experiences,
        "latency_ms": int((_time.perf_counter() - t0) * 1000),
        "note": "evidence 为预览定位（unverified）；结论级引用请用 kb_hier_search / kb_doc_read 获取 chunk 原文并逐字引用",
    }


@router.post("/index-document", dependencies=[Depends(verify_token)])
async def index_document(req: IndexDocumentRequest) -> dict[str, Any]:
    """单文档索引：向量 + 图谱。

    支持两种调用方式：
    1. 提供 doc_id（文档 UUID）→ 自动解析 kb_id 和 doc_path
    2. 提供 kb_id + doc_path → 直接使用
    """
    # ── doc_id 优先：从 .knowledge-base.yml 解析 kb_id 和 doc_path ──
    if req.doc_id and not req.doc_path:
        found = storage_reader.find_document_by_id(req.doc_id)
        if not found:
            raise HTTPException(404, f"Document not found by id: {req.doc_id}")
        req.kb_id = found["kb_id"] or found["kb_path"]
        req.doc_path = found["doc"]["path"]
        if not req.doc_name:
            req.doc_name = found["doc"].get("name", "")
        if not req.description:
            req.description = found["doc"].get("description", "")
        logger.info("index_document: resolved doc_id=%s -> kb_id=%s, doc_path=%s",
                     req.doc_id, req.kb_id, req.doc_path)

    content = req.content

    # Resolve bare doc_path (e.g. "doc.md") to full path (e.g. "kb_name/doc.md")
    # by using the kb_id to find the KB's path prefix.
    resolved_doc_path = req.doc_path
    # 裸文件名一律解析为全路径（kb_path/doc.md）—— 不论 content 是否由调用方提供。
    # 这样 ChromaDB 元数据与 BM25 返回的全路径一致（修复 two_stage stage2 content 为空），
    # 也保证 read_document_content 能命中磁盘文件。
    if "/" not in req.doc_path.replace("\\", "/"):
        kbs = storage_reader.list_knowledge_bases()
        kb_path = next(
            (kb["path"] for kb in kbs
             if kb["kb_id"] == req.kb_id or kb["path"] == req.kb_id),
            ""
        )
        if kb_path:
            resolved_doc_path = f"{kb_path}/{req.doc_path.lstrip('/').lstrip('\\')}"
            logger.info("index_document: resolved %r -> %r", req.doc_path, resolved_doc_path)

    # 统一正斜杠：增量 BM25/向量元数据/磁盘读取共用此值，Windows 反斜杠
    # 会让 two_stage 候选路径与 ChromaDB 元数据(正斜杠)无法对齐(stage2 内容为空)
    resolved_doc_path = resolved_doc_path.replace("\\", "/")

    if not content:
        content = storage_reader.read_document_content(resolved_doc_path)
        if not content:
            raise HTTPException(404, f"Document content not found: {resolved_doc_path}")

    # 解析 kb_path 用于 YAML 写回与标签回退：按文档实际位置解析，
    # 子库文档必须写回子库自身的 .knowledge-base.yml（否则写回静默失败）。
    kb_path = storage_reader.resolve_kb_path_for_doc(resolved_doc_path, req.kb_id)
    # 向量 collection 同样按文档实际归属解析（UUID 形式）：
    # 调用方传父库/路径名 kb_id 时，若直接用原值，chunk 会写进父库 collection，
    # 与子库旧 chunk 分裂成两份（R3 回归发现的向量分裂缺陷）。
    owner_kb_id = (
        storage_reader.resolve_kb_uuid_for_path(kb_path) or req.kb_id
        if kb_path else req.kb_id
    )

    # 标签回退：调用方未传 tags（move/auto-index/batch 路径）时，
    # 从 YAML 元数据读取文档标签，保证图谱 HAS_TAG 边不丢失。
    if not req.tags and kb_path:
        try:
            meta = storage_reader.get_document_metadata(resolved_doc_path)
        except Exception:
            meta = None
        if meta and meta.get("tags"):
            req.tags = [
                t.get("name", str(t)) if isinstance(t, dict) else str(t)
                for t in meta["tags"]
            ]

    vector_index = {}
    vs = _get_vs()
    if vs:
        try:
            # 单文档索引受全局 chroma/embedding 锁串行化；并发保存时若无上界，
            # 请求会无限排队并把 backend 拖入长尾。超过 180s 显式失败，调用方
            # 可重试；kb-mcp 侧还有 auto-index 信号量限制并发。
            vector_index = await asyncio.wait_for(
                asyncio.to_thread(
                    vs.index_document,
                    kb_id=owner_kb_id, doc_path=resolved_doc_path, content=content,
                    metadata={"description": req.description, "name": req.doc_name},
                ),
                timeout=180.0,
            )
        except asyncio.TimeoutError as e:
            logger.error("Vector indexing timed out after 180s: %s", resolved_doc_path)
            raise HTTPException(503, detail={
                "error": "index_timeout",
                "detail": "vector indexing exceeded 180s; the request may be retried",
            }) from e
        except VectorUnavailableError as e:
            # embedding 未就绪：显式失败，避免调用方把「没索引上」当成「索引成功」。
            raise HTTPException(503, detail={
                "error": "vector_unavailable",
                "detail": str(e),
            }) from e
        except Exception as e:
            logger.error("Vector indexing failed: %s", e)

    graph_stats = {}
    # skip_graph=True（默认, 解析上传时）→ 不构建图谱, 图谱在整理阶段由 graph_build_kb 统一构建
    if not req.skip_graph and config.graph_enabled:
        gs = _get_graph_service()
        if gs:
            try:
                similar_docs = _find_vector_similar_docs(resolved_doc_path, content, req.kb_id)
                graph_stats = await asyncio.to_thread(
                    gs.index_document,
                    doc_path=resolved_doc_path, content=content,
                    kb_id=req.kb_id, doc_name=req.doc_name,
                    description=req.description,
                    tags=req.tags,
                    similar_docs=similar_docs,
                )
            except Exception as e:
                logger.warning("Graph indexing failed: %s", e)

    # 解析 kb_path 用于 YAML 写回（复用上方按文档位置解析的结果）
    if not kb_path:
        kbs = storage_reader.list_knowledge_bases()
        kb_path = next(
            (kb["path"] for kb in kbs
             if kb["kb_id"] == req.kb_id or kb["path"] == req.kb_id),
            ""
        )

    if vector_index and kb_path:
        storage_reader.update_document_vector_index(
            kb_path=kb_path, doc_path=resolved_doc_path, vector_index=vector_index,
        )

    # Phase 1: graph_index 写回 .knowledge-base.yml（与 vector_index 对称）
    # 仅当 skip_graph=False（整理阶段）才写回 graph_index
    if graph_stats and kb_path and not req.skip_graph:
        try:
            storage_reader.update_document_graph_index(
                kb_path=kb_path, doc_path=resolved_doc_path, graph_index=graph_stats,
            )
        except Exception as e:
            logger.warning("Failed to write back graph_index: %s", e)

    if vector_index or graph_stats:
        # Incremental BM25 update — avoids forcing a full rebuild (which
        # re-reads every doc from disk) on the next two-stage search.
        # kb_id 必须用规范 UUID(owner_kb_id)：检索侧 resolve_kb_ids_with_children
        # 把名字归一化为 UUID，若此处存调用方原始值(常为 KB 名)，KB 限定的
        # stage1 会静默返回 0 候选(实测: kb_doc_create 自动索引路径踩中)。
        two_stage_search_service.add_document({
            "path": resolved_doc_path,
            "name": req.doc_name or "",
            "description": req.description or "",
            "content": content,
            "kb_id": owner_kb_id or req.kb_id,
        })

    # P2 fix (2026-10-04): skip_graph(default)=True used to yield
    # graph_index={} — an empty dict callers misread as "graph built". Be
    # explicit: say WHY nothing was built and what to call instead.
    if not graph_stats and (req.skip_graph or not config.graph_enabled):
        reason = ("skip_graph=true — 图谱在整理阶段由 POST /api/v1/graph/build-kb 统一构建"
                  if req.skip_graph else "graph.enabled=false (config.yml)")
        graph_index_payload = {"skipped": True, "reason": reason}
    else:
        graph_index_payload = graph_stats

    return {"success": True, "vector_index": vector_index,
            "graph_index": graph_index_payload, "graph_stats": graph_stats}


@router.post("/batch-index", dependencies=[Depends(verify_token)])
async def batch_index_documents(req: BatchIndexDocumentRequest) -> dict[str, Any]:
    """批量文档向量索引。

    Args:
        kb_id: 知识库 ID
        doc_paths: 文档路径列表
        force: 是否覆盖已有索�?

    Returns:
        {success, indexed: [...], skipped: [...], errors: [...]}
    """
    vs = _get_vs()
    gs = _get_graph_service() if config.graph_enabled else None
    kbs = storage_reader.list_knowledge_bases()
    kb_path = next(
        (kb["path"] for kb in kbs
         if kb["kb_id"] == req.kb_id or kb["path"] == req.kb_id),
        ""
    )

    indexed = []
    skipped = []
    errors = []

    for doc_path in req.doc_paths:
        # 将裸 doc_path 解析为全路径（kb_path/doc.md）—— read_document_content /
        # get_document_metadata / update_document_vector_index 都按 root+doc_path 拼接，
        # 裸名会读不到内容；同时让 ChromaDB 元数据存全路径，与 BM25 返回值一致。
        resolved = doc_path
        if kb_path and "/" not in doc_path.replace("\\", "/"):
            resolved = f"{kb_path}/{doc_path.lstrip('/').lstrip('\\')}"

        # 按文档实际位置解析其 YAML 归属（子库文档写子库 YAML，避免写回空操作）
        doc_kb_path = storage_reader.resolve_kb_path_for_doc(resolved, req.kb_id) or kb_path

        if not req.force:
            # 检查是否已有向量索引
            if doc_kb_path:
                try:
                    doc_meta = storage_reader.get_document_metadata(resolved)
                except Exception:
                    doc_meta = None
                if doc_meta and doc_meta.get("vector_index"):
                    skipped.append({"doc_path": doc_path, "reason": "already indexed"})
                    continue

        content = storage_reader.read_document_content(resolved)
        if not content:
            errors.append({"doc_path": doc_path, "reason": "no content"})
            continue

        try:
            vi = {}
            if vs:
                # 向量 collection 按文档实际归属解析（子库文档写子库 collection，
                # 避免与调用方 kb_id 不一致时分裂成两份 chunk）
                owner_kb_id = (
                    storage_reader.resolve_kb_uuid_for_path(doc_kb_path) or req.kb_id
                    if doc_kb_path else req.kb_id
                )
                vi = await asyncio.to_thread(
                    vs.index_document,
                    kb_id=owner_kb_id, doc_path=resolved, content=content,
                )
            # 批量索引仅建向量（skip_graph=True 逻辑）
            # 图谱在整理阶段由 graph_build_kb 按 KB 统一构建，
            # 比逐文档构建更高效且能建立 KB 内文档间关联
            gi = {}
            if vi and doc_kb_path:
                storage_reader.update_document_vector_index(
                    kb_path=doc_kb_path, doc_path=resolved, vector_index=vi,
                )
            # Phase 1: graph_index 写回 YAML
            if gi and doc_kb_path:
                try:
                    storage_reader.update_document_graph_index(
                        kb_path=doc_kb_path, doc_path=resolved, graph_index=gi,
                    )
                except Exception as e:
                    logger.warning("graph_index writeback failed for %s: %s", doc_path, e)
            indexed.append({
                "doc_path": doc_path,
                "vector_index": vi,
                "graph_index": gi,
            })
        except Exception as e:
            logger.error("Batch index failed for %s: %s", doc_path, e)
            errors.append({"doc_path": doc_path, "reason": str(e)[:200]})

    if indexed:
        two_stage_search_service.invalidate_keyword_index()

    return {
        "success": True,
        "indexed": indexed,
        "skipped": skipped,
        "errors": errors,
        "total_indexed": len(indexed),
    }


@router.post("/reindex", dependencies=[Depends(verify_token)])
async def reindex(req: ReindexRequest) -> dict[str, Any]:
    """重建向量索引和知识图谱。kb_id 为空则重建全部。"""
    kbs = storage_reader.list_knowledge_bases()
    if req.kb_id:
        kbs = [kb for kb in kbs if kb["kb_id"] == req.kb_id or kb["path"] == req.kb_id]

    total_docs = total_chunks = total_relations = 0
    errors = []

    for kb in kbs:
        kb_id, kb_path = kb["kb_id"], kb["path"]

        # force=True: clear stale chunks before re-adding current documents.
        # Prefer in-place clearing: delete_collection + recreate can leave the
        # new HNSW segment unreadable after a restart (measured on 8-chunk
        # shelves: in-process OK, next process "Nothing found on disk").
        # Fall back to delete+recreate only when the collection cannot be read
        # (already broken) — that is the repair path.
        if req.force:
            try:
                vs = _get_vs()
                if vs:
                    cleared = vs.clear_kb(kb_id)
                    if cleared == 0:
                        vs.delete_kb(kb_id)
            except Exception as e:
                logger.debug("Collection clear for reindex: %s", e)
            # Phase 6.6: 同步清理该 KB 的图谱数据（与 vector 对称）
            if config.graph_enabled:
                gs = _get_graph_service()
                if gs:
                    try:
                        gs.delete_kb_graph(kb_id)
                    except Exception as e:
                        logger.debug("Graph delete for reindex: %s", e)

        docs = storage_reader.list_documents(kb_path)
        for doc in docs:
            doc_path = doc.get("path", "")
            if not doc_path:
                continue
            if not req.force and doc.get("vector_index"):
                continue
            content = storage_reader.read_document_content(doc_path)
            if not content:
                continue
            try:
                vs = _get_vs()
                vi = {}
                if vs:
                    vi = vs.index_document(
                        kb_id=kb_id, doc_path=doc_path, content=content,
                        metadata={"description": doc.get("description", "")},
                    )
                gi = {}
                if config.graph_enabled:
                    gs = _get_graph_service()
                    if gs:
                        # 提取标签
                        raw_tags = doc.get("tags", [])
                        doc_tags = []
                        if isinstance(raw_tags, list):
                            doc_tags = [t.get("name", str(t)) if isinstance(t, dict) else str(t) for t in raw_tags]
                        elif isinstance(raw_tags, str):
                            doc_tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
                        # 计算向量 top-3 相似文档
                        similar_docs = _find_vector_similar_docs(doc_path, content, kb_id)
                        gi = gs.index_document(
                            doc_path=doc_path, content=content, kb_id=kb_id,
                            doc_name=doc.get("name", ""),
                            description=doc.get("description", ""),
                            tags=doc_tags,
                            similar_docs=similar_docs,
                        )
                if vi:
                    storage_reader.update_document_vector_index(
                        kb_path=kb_path, doc_path=doc_path, vector_index=vi,
                    )
                    total_chunks += vi.get("total_chunks", 0)
                if gi:
                    try:
                        storage_reader.update_document_graph_index(
                            kb_path=kb_path, doc_path=doc_path, graph_index=gi,
                        )
                    except Exception as e:
                        logger.warning("graph_index writeback failed for %s: %s", doc_path, e)
                    total_relations += gi.get("vector_relations", 0) + gi.get("agent_relations", 0)
                total_docs += 1
            except Exception as e:
                logger.error("Reindex failed for %s: %s", doc_path, e)
                errors.append({"doc_path": doc_path, "error": str(e)})

    return {"success": True, "total_docs": total_docs, "total_chunks": total_chunks,
            "total_relations": total_relations,
            "errors": errors}


@router.get("/stats")
async def search_stats(kb_id: str | None = None) -> dict[str, Any]:
    """向量索引统计。

    R9 fix (P-05): get_stats() walks every collection calling count() under
    the Chroma lock — run it in the threadpool instead of the event loop so a
    slow stats sweep cannot stall /api/v1/health or other requests.
    """
    vs = _get_vs()
    if not vs:
        return {"success": True, "stats": {}}
    stats = await asyncio.to_thread(vs.get_stats, kb_id)
    return {"success": True, "stats": stats}


@router.delete("/kb/{kb_id}", dependencies=[Depends(verify_token)])
async def delete_kb_vectors(kb_id: str, kb_path: str = "", path_only: bool = False) -> dict[str, Any]:
    """删除某知识库的整个向量 collection。

    自动清理两种命名约定（kb_{uuid} 与 kb_{path}），因为历史索引可能用 UUID 也可能用 path。
    KB 删除时由 web 端联动调用，避免孤儿 collection 累积（Fix 4.2）。
    delete_kb 内部对不存在的 collection 静默处理，故可安全地对两个候选都调用。

    path_only=True：仅删除 kb_{kb_id} 原名形式（不做 canonical/UUID 解析），
    用于 duplicate 清理 —— 库仍存在且持有 UUID 真数据时，只应删 path-named
    重复集合，绝不能把 UUID 版一并删掉（2026-07-31 事故：cleanup 误删 714/548 chunks）。
    """
    candidates = list(dict.fromkeys([c for c in [kb_id, kb_path] if c]))  # 去重保序
    # Use _get_vs() readiness guard (not the bare _vs singleton) so we don't
    # trigger a lazy ChromaDB init when the service isn't ready — matching the
    # sibling delete_document_vectors handler and all other search routes.
    vs = _get_vs()
    if not vs:
        return {"success": True, "kb_id": kb_id, "kb_path": kb_path,
                "cleaned": [], "note": "vector service not ready — nothing to delete"}
    cleaned = []
    # The split-brain sweep (ancestor collections, see VectorService.delete_kb)
    # runs ONCE per request — on the last candidate — instead of once per
    # candidate; and the Chroma work runs off the event loop: measured
    # 2026-12-19, deleting 56 KBs inline blocked every request (health
    # included) for 30+ minutes.
    last = len(candidates) - 1
    for i, cand in enumerate(candidates):
        try:
            if path_only:
                await asyncio.to_thread(vs.delete_kb_path_only, cand)
            else:
                await asyncio.to_thread(vs.delete_kb, cand, kb_path if i == last else "")
            cleaned.append(cand)
            logger.info("Deleted vector collection for %s (path_only=%s)", cand, path_only)
        except Exception as e:
            logger.warning("delete_kb failed for %s: %s", cand, e)
    if not path_only:
        # KB 删除必须同时失效全局 BM25 关键词索引，否则 two-stage stage1 会继续
        # 返回已删库的陈旧条目（实测 2026-12-12：删除 matrix 库后 feat-a.md 仍可搜到）。
        # 与文档删除的增量更新不同：整库条目没有逐条 remove 接口，直接整体失效，
        # 下次搜索惰性重建。
        try:
            two_stage_search_service.invalidate_keyword_index()
            logger.info("Invalidated BM25 keyword index after KB delete %s", kb_id)
        except Exception as e:
            logger.warning("keyword index invalidation failed after KB delete: %s", e)
    return {"success": True, "kb_id": kb_id, "kb_path": kb_path,
            "path_only": path_only, "cleaned": cleaned}


@router.delete("/document", dependencies=[Depends(verify_token)])
async def delete_document_vectors(
    kb_id: str, doc_path: str,
) -> dict[str, Any]:
    """删除单文档的向量 chunks（文档移动/删除时联动清理）。

    与 ``DELETE /api/v1/graph/document`` 配合使用：
    移动文档时先清旧向量+旧图谱节点，再对新路径重新索引。
    """
    vs = _get_vs()
    deleted_chunks = 0
    if vs:
        try:
            # delete_document 内部按 doc_path 匹配 chunks
            vs.delete_document(kb_id, doc_path)
            deleted_chunks = 1
            logger.info("Deleted vector chunks for %s in %s", doc_path, kb_id)
        except Exception as e:
            logger.warning("delete_document vectors failed for %s: %s", doc_path, e)
    # A moved/renamed document keeps its old path in the BM25 keyword index
    # unless the index is invalidated. GHR's two_stage lane would otherwise
    # keep returning the removed old-path document until the next full rebuild.
    two_stage_search_service.invalidate_keyword_index()
    return {"success": True, "kb_id": kb_id, "doc_path": doc_path,
            "cleaned": deleted_chunks}
