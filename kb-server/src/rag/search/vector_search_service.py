# -*- coding: utf-8 -*-
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple
from logging import getLogger

try:
    from pymilvus import connections, Collection, utility  # type: ignore
except Exception:  # pragma: no cover
    connections = None  # type: ignore
    Collection = None  # type: ignore
    utility = None  # type: ignore

from ..vector_store_service import _parse_milvus_conn
from ..obf import decode_or_plain as _obf_dec
from ..obf_bootstrap import bootstrap as _obf_bootstrap
from .collection_resolver import CollectionNameResolver
from .models import VectorHit, CombinedScores

logger = getLogger(__name__)


class VectorSearchService:
    def __init__(self, conf: Any, domain: str):
        self.conf = conf
        milvus_cfg: Dict[str, Any] = conf.find_first_value("$.milvus") or {}
        self.metric_type = (milvus_cfg.get("metric_type") or "COSINE").upper()
        self.domain = (domain or "").strip()
        self._resolver = CollectionNameResolver(self.domain)
        # 启动期幂等触发 obf 接线（纯向量召回路径可能只构造本服务、不构造 ES 服务，
        # 故此处须自触发；幂等，已 bootstrap 则首调生效、余调空转）
        _obf_bootstrap(conf)

    def _ensure_connection(self) -> None:
        try:
            milvus_cfg: Dict[str, Any] = self.conf.find_first_value("$.milvus") or {}
            alias, kwargs = _parse_milvus_conn(milvus_cfg)
            try:
                if alias not in connections.list_connections():  # type: ignore
                    connections.connect(alias=alias, **kwargs)  # type: ignore
            except Exception:
                connections.connect(alias=alias, **kwargs)  # type: ignore
        except Exception as e:
            logger.error("Milvus connect failed: %s", str(e))

    def _get_collection(self, level: str) -> Tuple["Collection", str]:
        self._ensure_connection()
        name = self._resolver.for_level(level)
        col = Collection(name)  # type: ignore
        try:
            col.load()  # type: ignore
        except Exception:
            pass
        return col, name  # type: ignore

    def search_field(
        self,
        level: str,
        field: str,
        query_vec: Optional[List[float]],
        top_k: int,
        expr: Optional[str],
        timeout: float = 30,
    ) -> List[VectorHit]:
        if not query_vec:
            return []
        try:
            col, collection_name = self._get_collection(level)
            search_params = {"metric_type": self.metric_type, "params": {"ef": 64}}
            output_map: Dict[str, List[str]] = {
                "chunk": ["chunk_id", "doc_id", "text", "summary", "metadata", "tags", "created_at", "updated_at", "chunk_index"],
                "segment": ["segment_id", "chunk_id", "text", "summary", "metadata", "tags", "created_at", "updated_at", "segment_index"],
                "qa": ["qa_id", "doc_id", "chunk_id", "question", "answer", "metadata", "tags", "created_at", "updated_at"],
            }
            output_fields = output_map.get(level, [])

            res = col.search(  # type: ignore
                data=[query_vec],
                anns_field=field,
                param=search_params,
                limit=int(top_k),
                expr=expr,
                output_fields=output_fields,
                timeout=timeout,
            )

            if not res:
                return []

            id_field = {
                "chunk": "chunk_id",
                "segment": "segment_id",
                "qa": "qa_id",
            }.get(level, "chunk_id")

            from ..models import ChunkUnit, SegmentUnit, QAPair  # local domain units
            out: List[VectorHit] = []
            for hit in res[0]:
                try:
                    dist = float(getattr(hit, "distance", 0.0))
                except Exception:
                    dist = 0.0
                sim = getattr(hit, "score", 0.0)
                entity = getattr(hit, "entity", None)
                row: Dict[str, Any] = {}
                if entity is not None:
                    for f in output_fields:
                        try:
                            row[f] = entity.get(f)
                        except Exception:
                            try:
                                row[f] = entity[f]  # type: ignore
                            except Exception:
                                pass
                else:
                    try:
                        row = dict(hit)  # type: ignore
                    except Exception:
                        row = {}
    
                rid = str(row.get(id_field, ""))
    
                md_raw = row.get("metadata")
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
    
                # normalize fields used by domain units
                tags = row.get("tags") or []
                created_at = row.get("created_at") or ""
                updated_at = row.get("updated_at") or ""
    
                data = None
                if level == "chunk":
                    data = ChunkUnit(
                        chunk_id=rid,
                        doc_id=str(row.get("doc_id") or ""),
                        chunk_index=int(row.get("chunk_index") or 0),
                        metadata=metadata,
                        text=_obf_dec(str(row.get("text") or "")),
                        summary=_obf_dec(row.get("summary")),
                        vector=None,
                        tags=tags,
                        created_at=str(created_at),
                        updated_at=str(updated_at),
                    )
                elif level == "segment":
                    data = SegmentUnit(
                        segment_id=rid,
                        chunk_id=str(row.get("chunk_id") or ""),
                        segment_index=int(row.get("segment_index") or 0),
                        metadata=metadata,
                        text=_obf_dec(str(row.get("text") or "")),
                        summary=_obf_dec(row.get("summary")),
                        vector=None,
                        tags=tags,
                        created_at=str(created_at),
                        updated_at=str(updated_at),
                    )
                elif level == "qa":
                    data = QAPair(
                        qa_id=rid,
                        doc_id=str(row.get("doc_id") or "") if "doc_id" in row else None,
                        chunk_id=str(row.get("chunk_id") or "") if "chunk_id" in row else None,
                        question=_obf_dec(str(row.get("question") or "")),
                        answer=_obf_dec(str(row.get("answer") or "")),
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
                        collection=collection_name,
                        field=field,
                        distance=dist,
                        similarity=float(sim),
                        combined_scores=None,
                        data=data,
                    )
                )
            return out
        except Exception as e:
            logger.error("Milvus search failed level=%s field=%s err=%s", level, field, str(e))
            return []

    def multi_field_fuse(
        self,
        first_hits: List[VectorHit],
        second_hits: List[VectorHit],
        first_weight: float,
        second_weight: float,
        top_k: int,
        level: str = "qa",
        q_a: Optional[List[float]] = None,
        q_b: Optional[List[float]] = None,
    ) -> List[VectorHit]:
        """Fuse two vector hit lists by id using weighted similarity scores."""
        _ = (level, q_a, q_b)
        fw = float(first_weight or 0.0)
        sw = float(second_weight or 0.0)
        merged: Dict[str, VectorHit] = {}
        first_scores: Dict[str, float] = {}
        second_scores: Dict[str, float] = {}

        for h in first_hits or []:
            if not h or not h.id:
                continue
            first_scores[h.id] = max(first_scores.get(h.id, 0.0), float(h.similarity or 0.0))
            merged.setdefault(h.id, h)

        for h in second_hits or []:
            if not h or not h.id:
                continue
            second_scores[h.id] = max(second_scores.get(h.id, 0.0), float(h.similarity or 0.0))
            if h.id not in merged or getattr(merged[h.id], "data", None) is None:
                merged[h.id] = h

        fused: List[VectorHit] = []
        for rid, h in merged.items():
            first_score = first_scores.get(rid, 0.0)
            second_score = second_scores.get(rid, 0.0)
            combined_score = first_score * fw + second_score * sw
            h.combined_scores = CombinedScores(
                first_score=first_score,
                second_score=second_score,
                combined_score=combined_score,
            )
            h.similarity = combined_score
            fused.append(h)

        fused.sort(key=lambda x: float(x.combined_scores.combined_score if x.combined_scores else x.similarity), reverse=True)
        return fused[: int(top_k)] if top_k is not None else fused

    def search_field_by_expr(
        self,
        level: str,
        expr: Optional[str],
        top_k: Optional[int] = None,
        timeout: float = 30,
    ) -> List[VectorHit]:
        """
        使用表达式（expr）直接查询，不依赖向量。
        
        参数：
          - level: 检索级别（chunk/segment/qa）
          - expr: 过滤表达式（例如 "chunk_id in ['id1', 'id2']"）
          - top_k: 返回结果数量上限（None 表示不限制）
          - timeout: 查询超时时间（秒）
        
        返回：
          - VectorHit 列表
        """
        if not expr:
            return []
        try:
            col, collection_name = self._get_collection(level)
            output_map: Dict[str, List[str]] = {
                "chunk": ["chunk_id", "doc_id", "text", "summary", "metadata", "tags", "created_at", "updated_at", "chunk_index"],
                "segment": ["segment_id", "chunk_id", "text", "summary", "metadata", "tags", "created_at", "updated_at", "segment_index"],
                "qa": ["qa_id", "doc_id", "chunk_id", "question", "answer", "metadata", "tags", "created_at", "updated_at"],
            }
            output_fields = output_map.get(level, [])

            # 使用 query 方法而不是 search 方法（query 不需要向量）
            query_kwargs = {
                "expr": expr,
                "output_fields": output_fields,
                "timeout": timeout,
            }
            # 如果 top_k 不为 None，添加 limit 参数；否则不限制
            if top_k is not None:
                query_kwargs["limit"] = int(top_k)
            
            res = col.query(**query_kwargs)  # type: ignore

            if not res:
                return []

            id_field = {
                "chunk": "chunk_id",
                "segment": "segment_id",
                "qa": "qa_id",
            }.get(level, "chunk_id")

            from ..models import ChunkUnit, SegmentUnit, QAPair  # local domain units
            out: List[VectorHit] = []
            for row in res:
                if isinstance(row, dict):
                    entity = row
                else:
                    try:
                        entity = dict(row)  # type: ignore
                    except Exception:
                        entity = {}
    
                rid = str(entity.get(id_field, ""))
                if not rid:
                    continue
    
                md_raw = entity.get("metadata")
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
    
                # normalize fields used by domain units
                tags = entity.get("tags") or []
                created_at = entity.get("created_at") or ""
                updated_at = entity.get("updated_at") or ""
    
                data = None
                if level == "chunk":
                    data = ChunkUnit(
                        chunk_id=rid,
                        doc_id=str(entity.get("doc_id") or ""),
                        chunk_index=int(entity.get("chunk_index") or 0),
                        metadata=metadata,
                        text=_obf_dec(str(entity.get("text") or "")),
                        summary=_obf_dec(entity.get("summary")),
                        vector=None,
                        tags=tags,
                        created_at=str(created_at),
                        updated_at=str(updated_at),
                    )
                elif level == "segment":
                    data = SegmentUnit(
                        segment_id=rid,
                        chunk_id=str(entity.get("chunk_id") or ""),
                        segment_index=int(entity.get("segment_index") or 0),
                        metadata=metadata,
                        text=_obf_dec(str(entity.get("text") or "")),
                        summary=_obf_dec(entity.get("summary")),
                        vector=None,
                        tags=tags,
                        created_at=str(created_at),
                        updated_at=str(updated_at),
                    )
                elif level == "qa":
                    data = QAPair(
                        qa_id=rid,
                        doc_id=str(entity.get("doc_id") or "") if "doc_id" in entity else None,
                        chunk_id=str(entity.get("chunk_id") or "") if "chunk_id" in entity else None,
                        question=_obf_dec(str(entity.get("question") or "")),
                        answer=_obf_dec(str(entity.get("answer") or "")),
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
                        collection=collection_name,
                        field="",  # 无向量字段
                        distance=0.0,
                        similarity=0.0,  # 无相似度分数
                        combined_scores=None,
                        data=data,
                    )
                )
            return out
        except Exception as e:
            logger.error("Milvus query by expr failed level=%s expr=%s err=%s", level, expr, str(e))
            return []
