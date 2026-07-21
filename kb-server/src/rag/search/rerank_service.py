# -*- coding: utf-8 -*-
from __future__ import annotations

import os
from typing import Any, Dict, List
from logging import getLogger

from ..reranker import Reranker, RerankerConfig
from .models import VectorHit, CombinedScores

logger = getLogger(__name__)


class RerankService:
    def __init__(self, conf: Any):
        self.conf = conf
        cfg: Dict[str, Any] = conf.find_first_value("$.reranker") or {}
        endpoint = cfg.get("url") or ""
        # P1-K:reranker api_key 支持环境变量外置,优先 env RERANKER_API_KEY > 配置 api_key。
        # 避免密钥随 config-dev.json 分发进镜像/源码仓库。
        api_key = (os.environ.get("RERANKER_API_KEY") or "").strip() or cfg.get("api_key")
        timeout = float(cfg.get("timeout", 5.0))
        max_retries = int(cfg.get("max_retries", 2))
        model = cfg.get("model")
        if endpoint:
            self._cfg = RerankerConfig(endpoint=endpoint, timeout=timeout, api_key=api_key, max_retries=max_retries, model=model)
            self._client = Reranker(self._cfg)
            self._enabled = True
        else:
            self._cfg = None
            self._client = None
            self._enabled = False

    def enabled(self) -> bool:
        return bool(self._enabled)

    def rerank(self, query: str, texts: List[str], items: List[VectorHit]) -> List[VectorHit]:
        if not self.enabled() or not texts or not items:
            return items
        try:
            result = self._client.rerank(query, texts)  # type: ignore
            if not result:
                return items
            idx_to_score: Dict[int, float] = {}
            for it in result:
                try:
                    idx = int(it.get("index", -1))
                    score = it.get("relevance_score")
                    if score is None:
                        continue
                    idx_to_score[idx] = float(score)
                except Exception:
                    continue
            if not idx_to_score:
                return items
            for i, item in enumerate(items):
                if i in idx_to_score:
                    sc = float(idx_to_score[i])
                    # update similarity and combined vector score if present
                    item.similarity = sc
            items_sorted = sorted(
                items, key=lambda x: x.similarity , reverse=True
            )
            return items_sorted
        except Exception as e:
            logger.warning("Rerank failed: %s", str(e))
            return items