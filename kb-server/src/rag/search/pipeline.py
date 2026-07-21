# -*- coding: utf-8 -*-
from __future__ import annotations

import time
from typing import Any, Dict, List, Tuple, Union

from logging import getLogger

from .small_to_big_executor import SmallToBigExecutor
from .es_direct_executor import ESDirectExecutor
from .models import SearchRequest, SearchItem, DirectResponse, SmallToBigResponse

logger = getLogger(__name__)


def _item_text(it: Any) -> str:
    """统一取文本：SearchItem 取 content；QAItem 取 Q/A 拼接。"""
    c = getattr(it, "content", None)
    if c:
        return str(c)
    q = getattr(it, "question", None)
    a = getattr(it, "answer", None)
    if q or a:
        return f"Q: {q or ''}\nA: {a or ''}".strip()
    return ""


def _dedup_key(it: Any) -> Tuple[str, str]:
    """融合去重键：优先 (collection, id)，id 缺失时退化到文本前缀。"""
    if getattr(it, "id", ""):
        return (getattr(it, "collection", "") or "", it.id)
    return (getattr(it, "collection", "") or "", "c:" + _item_text(it)[:200])


def _rrf_fuse(vec_items: List[Any], es_items: List[Any], top_k: int = 10, k: int = 60) -> List[SearchItem]:
    """Reciprocal Rank Fusion：score = Σ 1/(k + rank)，按去重键合并；最终归一化到 [0,1]。

    入参可为 SearchItem 或 QAItem（QA 级），统一归一为 SearchItem 输出。
    """
    scores: Dict[Tuple[str, str], float] = {}
    best: Dict[Tuple[str, str], Any] = {}
    for items in (vec_items, es_items):
        for rank, it in enumerate(items):
            key = _dedup_key(it)
            s = 1.0 / (k + rank)
            scores[key] = scores.get(key, 0.0) + s
            if key not in best:
                best[key] = it
    if not scores:
        return []
    max_s = max(scores.values())
    merged: List[SearchItem] = []
    for key, s in scores.items():
        it = best[key]
        merged.append(SearchItem(
            id=getattr(it, "id", ""),
            collection=getattr(it, "collection", ""),
            score=(s / max_s) if max_s > 0 else 0.0,
            content=_item_text(it),
            summary=getattr(it, "summary", None),
            metadata=dict(getattr(it, "metadata", {}) or {}),
            combined_scores=getattr(it, "combined_scores", None),
        ))
    merged.sort(key=lambda x: x.score, reverse=True)
    return merged[:top_k]


class SearchPipeline:
    def __init__(self, conf: Any):
        self.conf = conf

    def run(self, req: SearchRequest) -> Union[DirectResponse, SmallToBigResponse]:
        query = (req.query or "").strip()
        if not query:
            raise ValueError("query is required")

        mode = (req.mode or "direct").strip().lower()
        domain = (req.domain or "").strip()
        if not domain:
            raise ValueError("domain 不能为空")
        # Phase 5:去向量后不再连 Milvus 校验 collection;ES 索引由 ESDirectExecutor 内部
        # ESSearchService 按需创建/查询,索引缺失时返回空命中(不阻断)。

        if req.vector_score_weights:
            # Normalize qa_weights to sum to 1
            try:
                qw, aw = req.vector_score_weights.qa_weights
                s = float(qw) + float(aw)
                if s > 0:
                    req.vector_score_weights.qa_weights = (float(qw) / s, float(aw) / s)
            except Exception:
                pass

        if mode == "direct":
            # Phase 5:direct 原为向量召回,去向量后改走 ES(BM25 + cross-encoder rerank)。
            # 契约不变:level 仍需 chunk/segment/qa,内部当 keyword 处理。
            level = (req.level or "").strip().lower()
            if level not in ("chunk", "segment", "qa"):
                raise ValueError("level must be one of chunk/segment/qa for direct mode")
            ex = ESDirectExecutor(self.conf)
            common = dict(
                query=query,
                domain=domain,
                top_k=int(req.top_k or 10),
                filters=req.filters,
                rerank=bool(req.rerank),
            )
            if level == "chunk":
                resp = ex.execChunk(**common)
            elif level == "segment":
                resp = ex.execSegment(**common)
            else:
                resp = ex.execQA(**common)
            resp.mode = "direct"
            return resp

        if mode == "small_to_big":
            ex = SmallToBigExecutor(self.conf)
            return ex.exec(req)

        if mode == "keyword":
            # 关键字检索（ES/BM25）：与 direct 同样需要 level，复用 ESDirectExecutor
            level = (req.level or "").strip().lower()
            if level not in ("chunk", "segment", "qa"):
                raise ValueError("level must be one of chunk/segment/qa for keyword mode")
            ex = ESDirectExecutor(self.conf)
            common = dict(
                query=query,
                domain=domain,
                top_k=int(req.top_k or 10),
                filters=req.filters,
                rerank=bool(req.rerank),
            )
            if level == "chunk":
                resp = ex.execChunk(**common)
            elif level == "segment":
                resp = ex.execSegment(**common)
            else:
                resp = ex.execQA(**common)
            resp.mode = "keyword"  # ESDirectExecutor 默认填 direct，这里回填为 keyword
            return resp

        if mode == "hybrid":
            # Phase 5:去向量后 hybrid 不再有向量通道——收口为 ES BM25+rerank 单通道。
            # 保留 hybrid 的 trace 结构(含 vector 段,字段置 0/空)以兼容前端面板契约;
            # fused 即 ES 结果自身排序(RerankService 在 ESDirectExecutor 内部已重排)。
            level = (req.level or "").strip().lower()
            if level not in ("chunk", "segment", "qa"):
                raise ValueError("level must be one of chunk/segment/qa for hybrid mode")
            top_k = int(req.top_k or 10)
            threshold = float(req.thresholds.min_score) if req.thresholds and req.thresholds.min_score is not None else None
            t0 = time.time()
            common = dict(
                query=query,
                domain=domain,
                top_k=top_k,
                filters=req.filters,
                rerank=bool(req.rerank),
            )
            # ES 关键词召回(BM25 + 可选 cross-encoder rerank)
            es_items: List[SearchItem] = []
            te0 = time.time()
            try:
                eex = ESDirectExecutor(self.conf)
                if level == "chunk":
                    es_resp = eex.execChunk(**common)
                elif level == "segment":
                    es_resp = eex.execSegment(**common)
                else:
                    es_resp = eex.execQA(**common)
                es_items = es_resp.results or []
            except Exception as e:
                logger.warning(f"hybrid keyword(ES) recall failed: {e}")
            es_ms = int((time.time() - te0) * 1000)
            # 单通道即 ES 自身排序,无需 RRF 融合
            tf0 = time.time()
            fused = es_items[:top_k]
            fuse_ms = int((time.time() - tf0) * 1000)
            elapsed_ms = int((time.time() - t0) * 1000)

            # ---- 检索链路 trace(字段兼容前端,vector 段置 0/空) ----
            es_keys = {_dedup_key(it) for it in es_items}
            fused_items_trace = []
            for it in fused:
                key = _dedup_key(it)
                chans: List[str] = []
                if key in es_keys:
                    chans.append("es")
                fused_items_trace.append({
                    "id": it.id,
                    "title": (_item_text(it) or "").split("\n", 1)[0][:120],
                    "score": round(float(it.score), 4),
                    "channels": chans,
                })
            trace = {
                "mode": "hybrid",
                "query": query,
                "domain": domain,
                "level": level,
                "elapsed_ms": elapsed_ms,
                "stages": {"vector_ms": 0, "es_ms": es_ms, "fuse_ms": fuse_ms},
                "vector": {
                    "count": 0,
                    "top_k": top_k,
                    "threshold": threshold,
                    "titles": [],
                },
                "es": {
                    "count": len(es_items),
                    "top_k": top_k,
                    "titles": [(_item_text(it) or "").split("\n", 1)[0][:120] for it in es_items[:20]],
                },
                "fused": {
                    "algorithm": "single_channel_es",
                    "k": 0,
                    "before_dedup": len(es_items),
                    "unique_count": len(es_keys),
                    "final_count": len(fused),
                    "items": fused_items_trace,
                },
            }
            return DirectResponse(
                query=query,
                mode="hybrid",
                domain=domain,
                level=level,  # type: ignore
                elapsed_ms=elapsed_ms,
                results=fused,
                trace=trace,
            )

        raise ValueError("mode must be one of direct / small_to_big / keyword / hybrid")