# -*- coding: utf-8 -*-
from __future__ import annotations

from dataclasses import dataclass, field as _field, asdict
from typing import Any, Dict, List, Optional, Literal, Union, Tuple
from ..models import ChunkUnit, SegmentUnit, QAPair
 
 
@dataclass
class VectorScoreWeights:
    # qa_weights: (question_weight, answer_weight) for QA dual-vector fusion
    qa_weights: Tuple[float, float] = (0.5, 0.5)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Thresholds:
    min_score: Optional[float] = 0.6

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DateRange:
    field: Literal["created_at", "updated_at"] = "created_at"
    gte: str = ""
    lte: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Filters:
    ids: List[str] = _field(default_factory=list)
    tags: List[str] = _field(default_factory=list)
    date_range: Optional[DateRange] = None
    metadata: Dict[str, Any] = _field(default_factory=dict)
    milvus_filter: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        if self.date_range:
            d["date_range"] = self.date_range.to_dict()
        if self.milvus_filter:
            d["milvus_filter"] = self.milvus_filter
        return d


@dataclass
class CombinedScores:
    """
    first_score (float):
        对应 chunk/segment 的摘要向量（summary）以及 QA 的 question 向量。
    second_score (float):
        对应 chunk/segment 的文本向量（text）以及 QA 的 answer 向量。
    combined_score (float):
        聚合的组合分数，用于最终排序。
    """
    first_score: float = 0.0
    second_score: float = 0.0
    combined_score: float = 0.0
 
    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class SearchItem:
    id: str = ""
    collection: str = ""
    score: float = 0.0
    content: str = ""
    summary: Optional[str] = None
    metadata: Dict[str, Any] = _field(default_factory=dict)
    combined_scores: Optional[CombinedScores] = None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        if self.combined_scores:
            d["combined_scores"] = self.combined_scores.to_dict()
        return d


@dataclass
class QAItem:
    id: str = ""
    collection: str = ""
    score: float = 0.0
    question: str = ""
    answer: str = ""
    metadata: Dict[str, Any] = _field(default_factory=dict)
    combined_scores: Optional[CombinedScores] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class SearchRequest:
    query: str = ""
    mode: Literal["direct", "small_to_big", "keyword", "hybrid"] = "direct"
    domain: str = ""
    level: Optional[Literal["chunk", "segment", "qa"]] = None
    vector_score_weights: Optional[VectorScoreWeights] = None
    top_k: int = 10
    thresholds: Optional[Thresholds] = None
    rerank: bool = False
    filters: Optional[Filters] = None
    # small_to_big params
    K: Optional[int] = None
    M: Optional[int] = None
    N: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        if self.vector_score_weights:
            d["summary_weights"] = self.vector_score_weights.to_dict()
        if self.thresholds:
            d["thresholds"] = self.thresholds.to_dict()
        if self.filters:
            d["filters"] = self.filters.to_dict()
        return d


@dataclass
class DirectResponse:
    query: str
    mode: Literal["direct", "keyword", "hybrid"] = "direct"
    domain: str = ""
    level: Literal["chunk", "segment", "qa"] = "chunk"
    elapsed_ms: int = 0
    results: List[SearchItem] = _field(default_factory=list)
    # 混合检索（向量+ES RRF）的检索链路 trace；仅 mode=hybrid 时填充，其余为 None。
    # 结构见 SearchPipeline 的 hybrid 分支（stages / vector / es / fused）。
    trace: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        d = {
            "query": self.query,
            "mode": self.mode,
            "domain": self.domain,
            "level": self.level,
            "elapsed_ms": self.elapsed_ms,
            "results": [r.to_dict() for r in self.results],
        }
        if self.trace is not None:
            d["trace"] = self.trace
        return d


@dataclass
class SmallToBigResponse:
    query: str
    mode: Literal["small_to_big"] = "small_to_big"
    domain: str = ""
    elapsed_ms: int = 0
    chunk_results: List[SearchItem] = _field(default_factory=list)
    segment_results: List[SearchItem] = _field(default_factory=list)
    qa_results: List[QAItem] = _field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "query": self.query,
            "mode": self.mode,
            "domain": self.domain,
            "elapsed_ms": self.elapsed_ms,
            "chunk_results": [r.to_dict() for r in self.chunk_results],
            "segment_results": [r.to_dict() for r in self.segment_results],
            "qa_results": [q.to_dict() for q in self.qa_results],
        }


@dataclass
class VectorHit:
    # id 对应到 data 的 chunk_id, segment_id, qa_id
    id: str = ""
    # data holds the domain unit for this hit (ChunkUnit | SegmentUnit | QAPair)
    data: Optional[Union[ChunkUnit, SegmentUnit, QAPair]] = None
    collection: str = ""
    field: str = ""
    distance: float = 0.0
    similarity: float = 0.0
    combined_scores: Optional[CombinedScores] = None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        if self.combined_scores:
            d["combined_scores"] = self.combined_scores.to_dict()
        if self.data is not None:
            try:
                d["data"] = self.data.to_dict()
            except Exception:
                d["data"] = self.data
        return d


__all__ = [
    "VectorScoreWeights",
    "Thresholds",
    "DateRange",
    "Filters",
    "CombinedScores",
    "SearchItem",
    "QAItem",
    "SearchRequest",
    "DirectResponse",
    "SmallToBigResponse",
    "VectorHit",
]