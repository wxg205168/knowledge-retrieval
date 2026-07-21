# -*- coding: utf-8 -*-
from __future__ import annotations

from typing import Any, Dict, List
from logging import getLogger

from .vector_search_service import VectorSearchService

logger = getLogger(__name__)


class IdMappingService:
    def __init__(self, conf: Any, domain: str):
        self.conf = conf
        self.domain = (domain or "").strip()
        self._vs = VectorSearchService(conf, self.domain)

    def _query(self, level: str, id_field: str, ids: List[str], output_fields: List[str]) -> Dict[str, Dict[str, Any]]:
        if not ids:
            return {}
        try:
            col, _ = self._vs._get_collection(level)
            quoted = ",".join([f'"{str(x)}"' for x in ids if str(x)])
            expr = f"{id_field} in [{quoted}]"
            rows: List[Dict[str, Any]] = col.query(expr=expr, output_fields=output_fields)  # type: ignore
            out: Dict[str, Dict[str, Any]] = {}
            for r in rows or []:
                out[str(r.get(id_field))] = r
            return out
        except Exception as e:
            logger.warning("Query ids failed level=%s: %s", level, str(e))
            return {}

    def fetchSegmentsByIds(self, segment_ids: List[str]) -> Dict[str, Dict[str, Any]]:
        return self._query(
            "segment",
            "segment_id",
            segment_ids,
            ["segment_id", "chunk_id", "text", "summary", "metadata", "created_at", "updated_at", "segment_index"],
        )

    def fetchChunksByIds(self, chunk_ids: List[str]) -> Dict[str, Dict[str, Any]]:
        return self._query(
            "chunk",
            "chunk_id",
            chunk_ids,
            ["chunk_id", "doc_id", "text", "summary", "metadata", "created_at", "updated_at", "chunk_index"],
        )

    def fetchQAByIds(self, qa_ids: List[str]) -> Dict[str, Dict[str, Any]]:
        return self._query(
            "qa",
            "qa_id",
            qa_ids,
            ["qa_id", "doc_id", "chunk_id", "question", "answer", "metadata", "created_at", "updated_at"],
        )