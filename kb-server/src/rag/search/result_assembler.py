# -*- coding: utf-8 -*-
from __future__ import annotations

from typing import Any, Dict, List

from .models import (
    SearchItem,
    CombinedScores,
    VectorHit,
)


class ResultAssembler:
    @staticmethod
    def _to_search_item(level: str, h: VectorHit) -> SearchItem:
        # 分数来源：优先使用融合后的 combined_scores，否则回退到 similarity
        vs = h.combined_scores
        score = float(vs.combined_score) if (vs and vs.combined_score is not None) else float(h.similarity or 0.0)
 
        # 如果存在则构建 CombinedScores 的副本
        combined_scores = None
        if vs:
            combined_scores = CombinedScores(
                first_score=float(vs.first_score),
                second_score=float(vs.second_score),
                combined_score=float(vs.combined_score),
            )
 
        content = ""
        summary = None
        metadata: Dict[str, Any] = {}

        if getattr(h, "data", None) is not None:
            d = h.data
            # common fields across units
            if hasattr(d, "text"):
                content = str(getattr(d, "text") or "")
            if hasattr(d, "summary"):
                summary = getattr(d, "summary")
            metadata = getattr(d, "metadata", {}) or {}
        else:
            raise Exception("data 不能为空")

        return SearchItem(
            id=h.id,
            collection=h.collection,
            score=score,
            content=content,
            summary=summary,
            metadata=metadata,
            combined_scores=combined_scores,
        )

    @staticmethod
    def toDirectResults(level: str, hits: List[VectorHit]) -> List[SearchItem]:
        return [ResultAssembler._to_search_item(level, h) for h in hits]