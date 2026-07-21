# -*- coding: utf-8 -*-
from __future__ import annotations

from typing import Any, List, Optional, Tuple
from logging import getLogger

from ..embedding_service import EmbeddingsAdapter, EmbeddingService

logger = getLogger(__name__)


class QueryEmbeddingService:
    def __init__(self, conf: Any) -> None:
        self.conf = conf
        self._svc: Optional[EmbeddingService] = None
        try:
            emb_cfg = conf.find_first_value("$.embedding") or {}
            if emb_cfg.get("url") and emb_cfg.get("api_key") is not None:
                self._svc = EmbeddingService(conf)
        except Exception as e:
            logger.warning("EmbeddingService disabled: %s", str(e))
            self._svc = None

    def embed_single(self, query: str) -> Optional[List[float]]:
        try:
            adapter = EmbeddingsAdapter(self._svc) if self._svc else None
            if adapter:
                return adapter.embed_query(query)
            arr = self._svc.embed_texts([query]) if self._svc else []
            return arr[0] if arr else None
        except Exception as e:
            logger.error("embed_single failed: %s", str(e))
            return None