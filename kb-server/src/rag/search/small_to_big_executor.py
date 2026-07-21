# -*- coding: utf-8 -*-
from __future__ import annotations

from time import time
import math
from typing import Any, Dict, List, Optional

from .es_search_service import ESSearchService
from .rerank_service import RerankService
from .filter_builder import FilterBuilder
from .result_assembler import ResultAssembler
from .models import (
    SearchRequest,
    SearchItem,
    QAItem,
    SmallToBigResponse,
)


class SmallToBigExecutor:
    """
    三步 Small-to-Big 策略(Phase 5 去向量版,召回源全部改 ES BM25 + 可选 cross-encoder rerank):

    1. segment 召回(K)→ ES segment_store multi_match(text/summary)+ rerank
    2. 由 segment 推导 chunk_ids → ES chunk_store 限定 chunk_id 的 multi_match(保留前 M)
    3. 并行 QA 召回(N)→ ES qa_store multi_match(question/answer),简单加权(取代双向量融合)
    """

    def __init__(self, conf: Any):
        self.conf = conf
        self.rerank_svc = RerankService(conf)

    def _ess(self, domain: str) -> ESSearchService:
        return ESSearchService(self.conf, domain)

    @staticmethod
    def _merge_filters(a: Optional[Dict[str, Any]], b: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """合并两个 ES must 子句为单个 bool.must(去向量后 filters 走 ES DSL)。"""
        clauses: List[Dict[str, Any]] = []
        for f in (a, b):
            if not f:
                continue
            if "bool" in f and isinstance(f["bool"], dict) and f["bool"].get("must"):
                clauses.extend(f["bool"]["must"])
            else:
                clauses.append(f)
        if not clauses:
            return None
        return {"bool": {"must": clauses}}

    def exec(self, req: SearchRequest) -> SmallToBigResponse:
        t0 = time()
        domain = (req.domain or "").strip()
        if not domain:
            raise ValueError("domain 不能为空")
        K = int(req.K if req.K is not None else (req.top_k if req.top_k is not None else 50))
        M = int(req.M if req.M is not None else 5)
        N = int(req.N if req.N is not None else 2)
        ess = self._ess(domain)
        base_filters = FilterBuilder.toESFilter(req.filters)

        # 第一步:segment 召回(ES multi_match on text/summary)
        seg_hits = ess.search_text(
            level="segment", query_text=req.query, top_k=K,
            filters=base_filters,
        )
        seg_hits = self._apply_threshold(seg_hits, req.thresholds)
        if req.rerank and seg_hits:
            texts = [str(getattr(h.data, "text", "") or "") for h in seg_hits]
            seg_hits = self.rerank_svc.rerank(req.query, texts, seg_hits)

        # 从 segment 推导 chunk_ids
        chunk_ids: List[str] = []
        for it in seg_hits:
            cid = str(getattr(it.data, "chunk_id", "") or "")
            if cid and cid not in chunk_ids:
                chunk_ids.append(cid)

        # 第二步:chunk 召回——ES chunk_store multi_match,有 chunk_ids 时限定到该集合
        chunk_filter = None
        if chunk_ids:
            chunk_filter = {"terms": {"chunk_id": chunk_ids}}
        ch_filters = self._merge_filters(base_filters, chunk_filter)
        ch_hits = ess.search_text(
            level="chunk", query_text=req.query, top_k=max(M * 4, M),
            filters=ch_filters,
        ) if ch_filters else ess.search_text(
            level="chunk", query_text=req.query, top_k=max(M * 4, M),
        )
        chunk_items = ResultAssembler.toDirectResults("chunk", ch_hits[:M])

        # 第三步:并行 QA 召回(ES qa_store multi_match on question/answer,简单加权)
        # 双向量融合在去向量后简化为:对 question / answer 分别 multi_match 取 top,按权重加权合分。
        w_q, w_a = self._normalize_weights(req.vector_score_weights)
        qa_items: List[QAItem] = []
        if N > 0 and (not math.isclose(float(w_q or 0.0), 0.0) or not math.isclose(float(w_a or 0.0), 0.0)):
            qa_filters = base_filters
            hits_q: List = []
            hits_a: List = []
            if not math.isclose(float(w_q or 0.0), 0.0):
                hits_q = ess.search_text(
                    level="qa", query_text=req.query, top_k=N * 4,
                    filters=qa_filters, search_fields=["question"],
                )
            if not math.isclose(float(w_a or 0.0), 0.0):
                hits_a = ess.search_text(
                    level="qa", query_text=req.query, top_k=N * 4,
                    filters=qa_filters, search_fields=["answer"],
                )
            qa_items = self._fuse_qa(hits_q, hits_a, w_q, w_a, N)

        elapsed = int((time() - t0) * 1000)
        return SmallToBigResponse(
            query=req.query,
            domain=domain,
            elapsed_ms=elapsed,
            chunk_results=chunk_items,
            segment_results=ResultAssembler.toDirectResults("segment", seg_hits[:M]),
            qa_results=qa_items,
        )

    @staticmethod
    def _normalize_weights(vector_score_weights: Any):
        """归一化 qa 权重;无配置默认 (0.5, 0.5)。"""
        w_q, w_a = 0.5, 0.5
        try:
            if vector_score_weights and getattr(vector_score_weights, "qa_weights", None):
                qw, aw = vector_score_weights.qa_weights
                s = float(qw) + float(aw)
                if s > 0:
                    w_q, w_a = float(qw) / s, float(aw) / s
        except Exception:
            pass
        return w_q, w_a

    @staticmethod
    def _apply_threshold(hits: List, thresholds: Any) -> List:
        if not thresholds:
            return hits
        min_score = getattr(thresholds, "min_score", None)
        if min_score is None:
            return hits
        try:
            min_score = float(min_score)
        except Exception:
            return hits
        return [h for h in hits if float(getattr(h, "similarity", 0.0) or 0.0) >= min_score]

    @staticmethod
    def _fuse_qa(hits_q: List, hits_a: List, w_q: float, w_a: float, top_n: int) -> List[QAItem]:
        """按 qa_id 合并 question/answer 两路 ES 命中,加权打分后取 top_n。"""
        merged: Dict[str, Dict[str, Any]] = {}
        for h in hits_q:
            key = str(getattr(h, "id", "") or "")
            if not key:
                continue
            merged.setdefault(key, {"hit": h, "sq": 0.0, "sa": 0.0})["sq"] = float(getattr(h, "similarity", 0.0) or 0.0)
        for h in hits_a:
            key = str(getattr(h, "id", "") or "")
            if not key:
                continue
            slot = merged.setdefault(key, {"hit": h, "sq": 0.0, "sa": 0.0})
            slot["sa"] = float(getattr(h, "similarity", 0.0) or 0.0)
            if "hit" not in slot:
                slot["hit"] = h
        scored: List[QAItem] = []
        for key, slot in merged.items():
            h = slot["hit"]
            d = getattr(h, "data", None)
            if d is None:
                continue
            md = getattr(d, "metadata", {}) or {}
            score = w_q * slot["sq"] + w_a * slot["sa"]
            scored.append(QAItem(
                id=str(getattr(h, "id", "") or key),
                collection=getattr(h, "collection", "") or "",
                score=float(score),
                question=str(getattr(d, "question", "") or ""),
                answer=str(getattr(d, "answer", "") or ""),
                metadata=md,
                combined_scores=getattr(h, "combined_scores", None),
            ))
        scored.sort(key=lambda x: x.score, reverse=True)
        return scored[:top_n]