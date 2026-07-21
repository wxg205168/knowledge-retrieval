# -*- coding: utf-8 -*-
from __future__ import annotations

from typing import Any, Dict, List, Optional
from commons import logs

try:
    from elasticsearch import Elasticsearch
except Exception:  # pragma: no cover
    Elasticsearch = None  # type: ignore

from ..es_store_service import _parse_es_conn
from ..obf import decode_or_plain as _obf_dec, query_or_plain as _obf_q
from ..obf_bootstrap import bootstrap as _obf_bootstrap
from .collection_resolver import CollectionNameResolver
from .models import VectorHit, CombinedScores



class ESSearchService:
    """
    Elasticsearch search service for text-based keyword search.
    Similar to VectorSearchService but without vector operations.
    """
    
    def __init__(self, conf: Any, domain: str):
        self.conf = conf
        es_cfg: Dict[str, Any] = conf.find_first_value("$.es") or {}
        self.domain = (domain or "").strip()
        self._resolver = CollectionNameResolver(self.domain)
        
        # Initialize ES client
        kwargs = _parse_es_conn(es_cfg)
        self.client = Elasticsearch(**kwargs) if Elasticsearch else None
        # 启动期幂等触发 obf 接线（IK 断言 + 码表 init；未配置 $.obf 则休眠明文）
        _obf_bootstrap(conf)

    def _get_index_name(self, level: str) -> str:
        """Get Elasticsearch index name for given level"""
        return self._resolver.for_level(level)

    def search_text(
        self,
        level: str,
        query_text: str,
        top_k: int,
        filters: Optional[Dict[str, Any]] = None,
        search_fields: Optional[List[str]] = None,
        timeout: float = 30,
    ) -> List[VectorHit]:
        """
        Perform text-based keyword search.
        
        Args:
            level: Search level (chunk/segment/qa)
            query_text: Query text for keyword search
            top_k: Number of results to return
            filters: Optional ES query DSL filters
            search_fields: Fields to search in (default depends on level)
            timeout: Query timeout in seconds
        
        Returns:
            List of VectorHit objects (without vector fields)
        """
        if not query_text or not self.client:
            return []
        
        try:
            index_name = self._get_index_name(level)
            
            # Default search fields by level
            if not search_fields:
                search_field_map = {
                    "chunk": ["text", "summary"],
                    "segment": ["text", "summary"],
                    "qa": ["question", "answer"],
                }
                search_fields = search_field_map.get(level, ["text"])

            # 查询改写（S5）：multi_match 前把用户查询改写为与写入侧混淆体同形的
            # `\x1e code \x1e code ...` 串（在册 token 实码、OOV 占位码、gap 原样穿过），
            # 方能命中倒排。未启用混淆时原样穿过（休眠）。
            query_text = _obf_q(query_text)

            # Build query
            must_clauses = []
            
            # Multi-match query for text search
            must_clauses.append({
                "multi_match": {
                    "query": query_text,
                    "fields": search_fields,
                    "type": "best_fields",
                    "operator": "or"
                }
            })
            
            # Add filters if provided
            if filters:
                must_clauses.append(filters)
            
            query = {
                "query": {
                    "bool": {
                        "must": must_clauses
                    }
                }
            }
            
            # Execute search
            result = self.client.search(
                index=index_name,
                body=query,
                size=int(top_k),
                timeout=f"{int(timeout)}s"
            )
            
            if not result or "hits" not in result:
                return []
            
            # Parse results
            return self._parse_hits(result["hits"]["hits"], level, index_name)
            
        except Exception as e:
            logs.error(f"ES search failed level={level} query={query_text} err={str(e)}")
            return []

    def search_by_expr(
        self,
        level: str,
        expr: Optional[Dict[str, Any]],
        top_k: Optional[int] = None,
        timeout: float = 30,
    ) -> List[VectorHit]:
        """
        Search using ES query DSL expression directly.
        
        Args:
            level: Search level (chunk/segment/qa)
            expr: ES query DSL filter expression
            top_k: Number of results (None for unlimited)
            timeout: Query timeout in seconds
        
        Returns:
            List of VectorHit objects
        """
        if not expr or not self.client:
            return []
        
        try:
            index_name = self._get_index_name(level)

            # 注：expr 为调用方构造的 ES query DSL。本服务不遍历 DSL 改写自由文本查询
            # （召回流中此路径不承载自由文本，仅 ID/过滤型 DSL；若将来此处传含
            # multi_match/match 自由文本的 DSL，调用方须先用 rag.obf.query_or_plain 改写）。
            query = {"query": expr}
            
            search_kwargs = {
                "index": index_name,
                "body": query,
                "timeout": f"{int(timeout)}s"
            }
            
            if top_k is not None:
                search_kwargs["size"] = int(top_k)
            else:
                search_kwargs["size"] = 10000  # ES default max
            
            result = self.client.search(**search_kwargs)
            
            if not result or "hits" not in result:
                return []
            
            return self._parse_hits(result["hits"]["hits"], level, index_name)
            
        except Exception as e:
            logs.error(f"ES query by expr failed level={level} err={str(e)}")
            return []

    def _parse_hits(
        self,
        hits: List[Dict[str, Any]],
        level: str,
        index_name: str
    ) -> List[VectorHit]:
        """
        Parse Elasticsearch hits into VectorHit objects.
        
        Args:
            hits: ES search hits
            level: Search level
            index_name: Index name
        
        Returns:
            List of VectorHit objects
        """
        from ..models import ChunkUnit, SegmentUnit, QAPair

        id_field_map = {
            "chunk": "chunk_id",
            "segment": "segment_id",
            "qa": "qa_id",
        }
        id_field = id_field_map.get(level, "chunk_id")
        
        out: List[VectorHit] = []
        
        for hit in hits:
            try:
                source = hit.get("_source", {})
                score = float(hit.get("_score", 0.0))
                doc_id = hit.get("_id", "")
                
                rid = str(source.get(id_field, doc_id))
                if not rid:
                    continue
                
                # Parse metadata
                md_raw = source.get("metadata")
                if isinstance(md_raw, str):
                    import json
                    try:
                        metadata = json.loads(md_raw)
                    except Exception:
                        metadata = {"__raw": md_raw}
                elif isinstance(md_raw, dict):
                    metadata = md_raw
                else:
                    metadata = {}
                
                # Normalize fields
                tags = source.get("tags") or []
                created_at = source.get("created_at") or ""
                updated_at = source.get("updated_at") or ""
                
                # Create domain unit based on level
                data = None
                if level == "chunk":
                    data = ChunkUnit(
                        chunk_id=rid,
                        doc_id=str(source.get("doc_id") or ""),
                        chunk_index=int(source.get("chunk_index") or 0),
                        metadata=metadata,
                        text=_obf_dec(str(source.get("text") or "")),
                        summary=_obf_dec(source.get("summary")),
                        vector=None,
                        tags=tags,
                        created_at=str(created_at),
                        updated_at=str(updated_at),
                    )
                elif level == "segment":
                    data = SegmentUnit(
                        segment_id=rid,
                        chunk_id=str(source.get("chunk_id") or ""),
                        segment_index=int(source.get("segment_index") or 0),
                        metadata=metadata,
                        text=_obf_dec(str(source.get("text") or "")),
                        summary=_obf_dec(source.get("summary")),
                        vector=None,
                        tags=tags,
                        created_at=str(created_at),
                        updated_at=str(updated_at),
                    )
                elif level == "qa":
                    data = QAPair(
                        qa_id=rid,
                        doc_id=str(source.get("doc_id") or "") if "doc_id" in source else None,
                        chunk_id=str(source.get("chunk_id") or "") if "chunk_id" in source else None,
                        question=_obf_dec(str(source.get("question") or "")),
                        answer=_obf_dec(str(source.get("answer") or "")),
                        question_vector=None,
                        answer_vector=None,
                        metadata=metadata,
                        tags=tags,
                        created_at=str(created_at),
                        updated_at=str(updated_at),
                    )
                
                out.append(
                    VectorHit(
                        id=rid,
                        collection=index_name,
                        field="text",  # ES text search
                        distance=0.0,  # No vector distance
                        similarity=score,  # Use ES score as similarity
                        combined_scores=None,
                        data=data,
                    )
                )
            except Exception as e:
                logs.warn(f"Failed to parse ES hit: {str(e)}")
                continue
        
        return out

