from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import List, Dict, Optional, Any


def _now_iso() -> str:
    return datetime.now().isoformat()


def _empty_dict() -> Dict[str, Any]:
    return {}


def _empty_list() -> List[str]:
    return []


@dataclass
class DocumentMeta:
    doc_id: str
    filename: str
    size: int = 0
    tags: List[str] = field(default_factory=_empty_list)
    extra: Dict[str, Any] = field(default_factory=_empty_dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ChunkUnit:
    chunk_id: str
    doc_id: str
    chunk_index: int
    metadata: Dict[str, Any]
    text: str
    summary: Optional[str] = None
    vector: Optional[List[float]] = None
    summary_vector: Optional[List[float]] = None
    tags: List[str] = field(default_factory=_empty_list)
    created_at: str = field(default_factory=_now_iso)
    updated_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class SegmentUnit:
    segment_id: str
    chunk_id: str
    segment_index: int
    metadata: Dict[str, Any]
    text: str
    summary: Optional[str] = None
    vector: Optional[List[float]] = None
    summary_vector: Optional[List[float]] = None
    tags: List[str] = field(default_factory=_empty_list)
    created_at: str = field(default_factory=_now_iso)
    updated_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class QAPair:
    qa_id: str
    doc_id: Optional[str]
    chunk_id: Optional[str]
    question: str
    answer: str
    question_vector: Optional[List[float]] = None
    answer_vector: Optional[List[float]] = None
    metadata: Dict[str, Any] = field(default_factory=_empty_dict)
    tags: List[str] = field(default_factory=_empty_list)
    created_at: str = field(default_factory=_now_iso)
    updated_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class StatsResult:
    counts: Dict[str, int] = field(default_factory=lambda: {"ch": 0, "seg": 0, "qa": 0})
    error_counts: int = 0
    elapsed_ms: int = 0
    doc_id: str = ""
    # 去重动作：new=新入库；replaced=内容已存在但 ticket 不同，删旧重导（更新替换）；
    # skipped=同 ticket 内重复，直接跳过未入库。供前端「明显提示」用。
    dedup_action: str = "new"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
