# -*- coding: utf-8 -*-
from __future__ import annotations

from time import time
from typing import Any, Dict, List, Optional
from logging import getLogger

from .rerank_service import RerankService
from .es_search_service import ESSearchService
from .result_assembler import ResultAssembler
from .filter_builder import FilterBuilder
from .models import (
    QAItem,
    DirectResponse,
    VectorHit,
)

logger = getLogger(__name__)


class ESDirectExecutor:
    """
    Elasticsearch-based direct executor for text/keyword search.
    """
    
    def __init__(self, conf: Any):
        self.conf = conf
        self.rerank_svc = RerankService(conf)
        self._ess: Optional[ESSearchService] = None

    def _init_es(self, domain: str) -> None:
        self._ess = ESSearchService(self.conf, domain)

    def execChunk(
        self,
        query: str,
        domain: str = "",
        top_k: int = 10,
        filters: Optional[Any] = None,
        rerank: bool = False,
        timeout: float = 30,
    ) -> DirectResponse:
        """
        Execute chunk-level text search.
        
        Args:
            query: Search query text
            domain: Knowledge base domain (default: "default")
            top_k: Number of results to return (default: 10)
            filters: Optional filter object
            rerank: Whether to apply reranking (default: False)
            timeout: Query timeout in seconds (default: 30)
        
        Returns:
            DirectResponse with search results
        """
        t0 = time()
        domain = (domain or "").strip()
        if not domain:
            raise ValueError("domain 不能为空")
        self._init_es(domain)
        
        if not self._ess:
            raise RuntimeError("ESSearchService is not initialized")
        
        # Build ES filters
        es_filters = FilterBuilder.toESFilter(filters)
        
        # Search both text and summary fields
        hits = self._ess.search_text(
            level="chunk",
            query_text=query,
            top_k=top_k,
            filters=es_filters,
            search_fields=["text", "summary"],
            timeout=timeout
        )
        
        # Rerank if requested
        if rerank and hits:
            texts = []
            for h in hits:
                d = getattr(h, "data", None)
                texts.append(str(getattr(d, "text", "") or ""))
            hits = self.rerank_svc.rerank(query, texts, hits)
        
        items = ResultAssembler.toDirectResults("chunk", hits[:top_k])
        
        elapsed = int((time() - t0) * 1000)
        return DirectResponse(
            query=query,
            domain=domain,
            level="chunk",
            elapsed_ms=elapsed,
            results=items,
        )

    def execSegment(
        self,
        query: str,
        domain: str = "",
        top_k: int = 10,
        filters: Optional[Any] = None,
        rerank: bool = False,
        timeout: float = 30,
    ) -> DirectResponse:
        """
        Execute segment-level text search.
        
        Args:
            query: Search query text
            domain: Knowledge base domain (default: "default")
            top_k: Number of results to return (default: 10)
            filters: Optional filter object
            rerank: Whether to apply reranking (default: False)
            timeout: Query timeout in seconds (default: 30)
        
        Returns:
            DirectResponse with search results
        """
        t0 = time()
        domain = (domain or "").strip()
        if not domain:
            raise ValueError("domain 不能为空")
        self._init_es(domain)
        
        if not self._ess:
            raise RuntimeError("ESSearchService is not initialized")
        
        es_filters = FilterBuilder.toESFilter(filters)
        
        # Search both text and summary fields
        hits = self._ess.search_text(
            level="segment",
            query_text=query,
            top_k=top_k,
            filters=es_filters,
            search_fields=["text", "summary"],
            timeout=timeout
        )
        
        if rerank and hits:
            texts = []
            for h in hits:
                d = getattr(h, "data", None)
                texts.append(str(getattr(d, "text", "") or ""))
            hits = self.rerank_svc.rerank(query, texts, hits)
        
        items = ResultAssembler.toDirectResults("segment", hits[:top_k])
        
        elapsed = int((time() - t0) * 1000)
        return DirectResponse(
            query=query,
            domain=domain,
            level="segment",
            elapsed_ms=elapsed,
            results=items,
        )

    def execQA(
        self,
        query: str,
        domain: str = "",
        top_k: int = 10,
        filters: Optional[Any] = None,
        rerank: bool = False,
        timeout: float = 30,
    ) -> DirectResponse:
        """
        Execute QA-level text search.
        
        Args:
            query: Search query text
            domain: Knowledge base domain (default: "default")
            top_k: Number of results to return (default: 10)
            filters: Optional filter object
            rerank: Whether to apply reranking (default: False)
            timeout: Query timeout in seconds (default: 30)
        
        Returns:
            DirectResponse with search results
        """
        t0 = time()
        domain = (domain or "").strip()
        if not domain:
            raise ValueError("domain 不能为空")
        self._init_es(domain)
        
        if not self._ess:
            raise RuntimeError("ESSearchService is not initialized")
        
        es_filters = FilterBuilder.toESFilter(filters)
        
        # Search both question and answer fields
        hits = self._ess.search_text(
            level="qa",
            query_text=query,
            top_k=top_k,
            filters=es_filters,
            search_fields=["question", "answer"],
            timeout=timeout
        )
        
        if rerank and hits:
            texts = []
            for h in hits:
                d = getattr(h, "data", None)
                qtext = str(getattr(d, "question", "") or "")
                atext = str(getattr(d, "answer", "") or "")
                texts.append(f"Q: {qtext}\nA: {atext}".strip())
            hits = self.rerank_svc.rerank(query, texts, hits)
        
        # Convert to QAItem format
        items: List[QAItem] = []
        for h in hits[:top_k]:
            d = getattr(h, "data", None)
            md = getattr(d, "metadata", {}) or {}
            qtext = str(getattr(d, "question", ""))
            atext = str(getattr(d, "answer", ""))
            items.append(
                QAItem(
                    id=h.id,
                    collection=h.collection,
                    score=float(h.similarity),
                    answer=atext,
                    question=qtext,
                    metadata=md,
                    combined_scores=None,  # No combined scores for ES search
                )
            )
        
        elapsed = int((time() - t0) * 1000)
        return DirectResponse(
            query=query,
            domain=domain,
            level="qa",
            elapsed_ms=elapsed,
            results=items,
        )

    def execByExpr(
        self,
        domain: str,
        level: str,
        expr: Optional[Dict[str, Any]],
        top_k: Optional[int] = None,
        timeout: float = 60,
    ) -> DirectResponse:
        """
        Execute query using ES query DSL expression directly (no query text).
        
        Args:
            domain: Knowledge base domain
            level: Search level (chunk/segment/qa)
            expr: ES query DSL filter expression (dict)
            top_k: Maximum number of results (None for unlimited, default None)
            timeout: Query timeout in seconds (default 60)
        
        Returns:
            DirectResponse object
        """
        t0 = time()
        domain = (domain or "").strip()
        if not domain:
            raise ValueError("domain 不能为空")
        self._init_es(domain)
        
        if not expr:
            # If expression is empty, return empty results
            elapsed = int((time() - t0) * 1000)
            return DirectResponse(
                query="",
                domain=domain,
                level=level,
                elapsed_ms=elapsed,
                results=[],
            )
        
        # Query using ES query DSL expression
        hits = self._ess.search_by_expr(level, expr, top_k, timeout) if self._ess else []
        
        # Convert to appropriate result format based on level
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
                        score=float(h.similarity),  # ES score
                        answer=atext,
                        question=qtext,
                        metadata=md,
                        combined_scores=None,
                    )
                )
            results = items
        else:
            # For chunk/segment, use ResultAssembler
            results = ResultAssembler.toDirectResults(level, hits)
        
        elapsed = int((time() - t0) * 1000)
        return DirectResponse(
            query="",
            domain=domain,
            level=level,
            elapsed_ms=elapsed,
            results=results,
        )