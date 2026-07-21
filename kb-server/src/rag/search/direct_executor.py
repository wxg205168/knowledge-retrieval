# -*- coding: utf-8 -*-
from __future__ import annotations

from time import time
import math
from typing import Any, Dict, List, Optional, Tuple
from logging import getLogger

from .query_embedding_service import QueryEmbeddingService
from .rerank_service import RerankService
from .vector_search_service import VectorSearchService
from .filter_builder import FilterBuilder
from .result_assembler import ResultAssembler
from .models import (
    VectorScoreWeights,
    Thresholds,
    SearchItem,
    QAItem,
    SearchRequest,
    DirectResponse,
    CombinedScores,
    VectorHit,
)

logger = getLogger(__name__)


class DirectExecutor:
    def __init__(self, conf: Any):
        self.conf = conf
        self.emb = QueryEmbeddingService(conf)
        self.rerank_svc = RerankService(conf)
        self._vss: Optional[VectorSearchService] = None

    def _init_vs(self, domain: str) -> None:
        self._vss = VectorSearchService(self.conf, domain)

    @staticmethod
    def _normalize_weights(vsw: Optional[VectorScoreWeights], level: str) -> Tuple[float, float]:
        """
        归一化并返回 QA 的权重对 (question_weight, answer_weight)。
        chunk/segment 不再需要权重（已移除双向量）。
        """
        if not vsw:
            return 0.5, 0.5
        level = (level or "").strip().lower()
        try:
            if level == "qa":
                # stored as (question_weight, answer_weight)
                qw, aw = vsw.qa_weights
                qw = float(qw)
                aw = float(aw)
                s = qw + aw
                if s <= 0:
                    return 0.5, 0.5
                return qw / s, aw / s
        except Exception:
            return 0.5, 0.5
        return 0.5, 0.5

    @staticmethod
    def _apply_threshold(items: List[VectorHit], thresholds: Optional[Thresholds]) -> List[VectorHit]:
        if not thresholds:
            return items
        min_score = thresholds.min_score
        if min_score is None:
            return items
        ms = float(min_score)
        out: List[VectorHit] = []
        for it in items:
            score = it.combined_scores.combined_score if it.combined_scores else it.similarity
            if float(score or 0.0) >= ms:
                out.append(it)
        return out

    def execChunk(self, req: SearchRequest) -> DirectResponse:
        t0 = time()
        domain = (req.domain or "").strip()
        if not domain:
            raise ValueError("domain 不能为空")
        self._init_vs(domain)
        top_k = int(req.top_k or 10)
        search_k = int(max(40, min(top_k * 4, 64)))
        expr = FilterBuilder.toExpr(req.filters, "chunk")

        q = self.emb.embed_single(req.query)

        if not self._vss:
            raise RuntimeError("VectorSearchService is not initialized")

        hits = self._vss.search_field("chunk", "vector", q, search_k, expr)
        hits = self._apply_threshold(hits, req.thresholds)

        # rerank operates on _VectorHit items; perform rerank before converting to SearchItem
        if req.rerank:
            texts = []
            for h in hits:
                d = getattr(h, "data", None)
                texts.append(str(getattr(d, "text", "") or ""))
            hits = self.rerank_svc.rerank(req.query, texts, hits)

        items = ResultAssembler.toDirectResults("chunk", hits[:top_k])

        elapsed = int((time() - t0) * 1000)
        return DirectResponse(
            query=req.query,
            domain=domain,
            level="chunk",
            elapsed_ms=elapsed,
            results=items,
        )

    def execSegment(self, req: SearchRequest) -> DirectResponse:
        t0 = time()
        domain = (req.domain or "").strip()
        if not domain:
            raise ValueError("domain 不能为空")
        self._init_vs(domain)
        top_k = int(req.top_k or 10)
        search_k = int(max(40, min(top_k * 4, 64)))
        expr = FilterBuilder.toExpr(req.filters, "segment")

        q = self.emb.embed_single(req.query)

        if not self._vss:
            raise RuntimeError("VectorSearchService is not initialized")

        hits = self._vss.search_field("segment", "vector", q, search_k, expr)
        hits = self._apply_threshold(hits, req.thresholds)

        if req.rerank:
            texts = []
            for h in hits:
                d = getattr(h, "data", None)
                texts.append(str(getattr(d, "text", "") or ""))
            hits = self.rerank_svc.rerank(req.query, texts, hits)

        items = ResultAssembler.toDirectResults("segment", hits[:top_k])

        elapsed = int((time() - t0) * 1000)
        return DirectResponse(
            query=req.query,
            domain=domain,
            level="segment",
            elapsed_ms=elapsed,
            results=items,
        )

    def execQA(self, req: SearchRequest) -> DirectResponse:
        t0 = time()
        domain = (req.domain or "").strip()
        if not domain:
            raise ValueError("domain 不能为空")
        self._init_vs(domain)
        top_k = int(req.top_k or 10)
        search_k = int(max(40, min(top_k * 4, 64)))
        expr = FilterBuilder.toExpr(req.filters, "qa")
 
        q = self.emb.embed_single(req.query)
        w_q, w_a = self._normalize_weights(req.vector_score_weights, "qa")

        if not self._vss:
            raise RuntimeError("VectorSearchService is not initialized")

        hits_q = [] if math.isclose(float(w_q or 0.0), 0.0) else self._vss.search_field(
            "qa", "question_vector", q, search_k, expr
        )
        hits_a = [] if math.isclose(float(w_a or 0.0), 0.0) else self._vss.search_field(
            "qa", "answer_vector", q, search_k, expr
        )
        fused = self._vss.multi_field_fuse(hits_q, hits_a, w_q, w_a, search_k, level="qa", q_a=q, q_b=q)
        fused = self._apply_threshold(fused, req.thresholds)
 
        # rerank on fused _VectorHit items before building SearchItem list
        if req.rerank:
            texts = []
            for h in fused:
                d = getattr(h, "data", None)
                qtext = str(getattr(d, "question", "") or "")
                atext = str(getattr(d, "answer", "") or "")
                texts.append(f"Q: {qtext}\nA: {atext}".strip())
            fused = self.rerank_svc.rerank(req.query, texts, fused)

        fused = fused[:top_k]
 
        items: List[QAItem] = []
        for h in fused:
            d = getattr(h, "data", None)
            md = getattr(d, "metadata", {}) or {}
            qtext = str(getattr(d, "question", ""))
            atext = str(getattr(d, "answer", ""))
            vs = h.combined_scores
            items.append(
                QAItem(
                    id=h.id,
                    collection=h.collection,
                    score=float(vs.combined_score if (vs and vs.combined_score is not None) else h.similarity),
                    answer=atext,
                    question=qtext,
                    metadata=md,
                    combined_scores=CombinedScores(
                        first_score=float(vs.first_score if vs else 0.0),
                        second_score=float(vs.second_score if vs else 0.0),
                        combined_score=float(vs.combined_score if vs else 0.0),
                    ),
                )
            )
 
        elapsed = int((time() - t0) * 1000)
        return DirectResponse(
            query=req.query,
            domain=domain,
            level="qa",
            elapsed_ms=elapsed,
            results=items,
        )

    def execByExpr(
        self,
        domain: str,
        level: str,
        expr: Optional[str],
        top_k: Optional[int] = None,
        timeout: float = 60,
    ) -> DirectResponse:
        """
        Phase 5:去向量后,execByExpr 改走 ES(ESSearchService.search_by_expr)。
        原实现走 Milvus col.query(expr=...),容器拆除后不可用。

        兼容调用方传入的简单 Milvus 表达式(仅 chunk_id/segment_id/qa_id 的 `==` / `in`):
          - `chunk_id == 'id'`        → {"term": {"chunk_id": "id"}}
          - `chunk_id in ['a','b']`   → {"terms": {"chunk_id": ["a","b"]}}
        其它字段/复杂表达式回退为 match_all(返回空,不阻断)。

        参数:
          - domain: 知识库域名
          - level: 检索级别(chunk/segment/qa)
          - expr:  简单过滤表达式(Milvus 风格,见上)
          - top_k: 返回结果数量上限(None 表示不限制,默认 None)
          - timeout: 查询超时时间秒数

        返回:
          - DirectResponse 对象
        """
        import re as _re
        from .es_search_service import ESSearchService

        t0 = time()
        domain = (domain or "").strip()
        if not domain:
            raise ValueError("domain 不能为空")

        if not expr:
            elapsed = int((time() - t0) * 1000)
            return DirectResponse(
                query="",
                domain=domain,
                level=level,
                elapsed_ms=elapsed,
                results=[],
            )

        # 解析简单 Milvus 表达式 → ES DSL
        id_field_map = {"chunk": "chunk_id", "segment": "segment_id", "qa": "qa_id"}
        field = id_field_map.get(level, "chunk_id")
        es_expr: Optional[Dict[str, Any]] = None
        m_in = _re.match(rf"\s*{field}\s+in\s+\[(.*?)\]\s*$", expr, flags=_re.S)
        if m_in:
            vals = _re.findall(r"'([^']*)'|\"([^\"]*)\"", m_in.group(1))
            ids = [a or b for a, b in vals if (a or b)]
            if ids:
                es_expr = {"terms": {field: ids}}
        else:
            m_eq = _re.match(rf"\s*{field}\s*==\s*'([^']*)'\s*$", expr)
            if not m_eq:
                m_eq = _re.match(rf'\s*{field}\s*==\s*"([^"]*)"\s*$', expr)
            if m_eq:
                es_expr = {"term": {field: m_eq.group(1)}}

        if es_expr is None:
            # 无法解析的表达式:返回空(不阻断上游回退)
            logs.warn(f"DirectExecutor.execByExpr: 无法解析 expr={expr!r}(Phase 5 仅支持 {field} ==/in),返回空")
            elapsed = int((time() - t0) * 1000)
            return DirectResponse(query="", domain=domain, level=level, elapsed_ms=elapsed, results=[])

        try:
            ess = ESSearchService(self.conf, domain)
            hits = ess.search_by_expr(level, es_expr, top_k, timeout)
        except Exception as e:
            logs.error(f"DirectExecutor.execByExpr: ES 查询失败 expr={es_expr}: {e}", e)
            hits = []

        # 根据 level 转换为相应的结果格式
        if level == "qa":
            items: List[QAItem] = []
            for h in hits:
                d = getattr(h, "data", None)
                md = getattr(d, "metadata", {}) or {}
                qtext = str(getattr(d, "question", ""))
                atext = str(getattr(d, "answer", ""))
                items.append(
                    QAItem(
                        id=h.id,
                        collection=h.collection,
                        score=0.0,  # 非向量查询,无相似度分数
                        answer=atext,
                        question=qtext,
                        metadata=md,
                        combined_scores=None,
                    )
                )
            results = items
        else:
            # 对于 chunk/segment，使用 ResultAssembler
            results = ResultAssembler.toDirectResults(level, hits)

        elapsed = int((time() - t0) * 1000)
        return DirectResponse(
            query="",
            domain=domain,
            level=level,
            elapsed_ms=elapsed,
            results=results,
        )