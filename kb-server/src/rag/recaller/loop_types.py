# -*- coding: utf-8 -*-
"""Loop Engineer 共享类型(阶段 A-E)。

RetrievalHints:QueryOptimizer 产出 → recall_* 消费的结构化检索提示。
  - must_terms:TESTCASE/MAPPING 用,recall 改 AND 收紧(必须同时命中)
  - chapter_expand:RULE 用,章节内补召兄弟条款(chapter_path 限定)
  - msg_type:API 用,拉同报文全部字段
  - include_error_codes:API 用,narrative 查询补错误码段
注意:Phase 9a KG 图扩展不在此 hints 里传实体——_graph_expand 自行调
  recognize_entities 识别 query 实体(零 LLM),故无需 entity_ids 字段。
OptimizationPlan:QueryOptimizer 单轮优化结果。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List


@dataclass
class RetrievalHints:
    must_terms: List[str] = field(default_factory=list)
    chapter_expand: str = ""
    msg_type: str = ""
    include_error_codes: bool = False

    def is_empty(self) -> bool:
        return not (self.must_terms or self.chapter_expand or self.msg_type
                    or self.include_error_codes)


@dataclass
class OptimizationPlan:
    queries: List[str] = field(default_factory=list)
    hints: "RetrievalHints" = field(default_factory=RetrievalHints)
    ok: bool = False  # 是否成功产出(空 queries 视为放弃优化,Loop 应停)


@dataclass
class SubTask:
    """P7-B:子任务分解产物。一个查询可拆为多个 sub_task,各走自己的知识类型通道并行召回。

    - goal:该子任务聚焦的检索问句(可由 LLM 针对性改写,降级时=原 query)
    - ktype:目标知识类型 RULE/TESTCASE/QA/API/MAPPING;空串=通用 ES chunk(非路由)
    - evidence_needs:该子任务需要覆盖的证据点(P7-C coverage 用,可空)
    """
    goal: str = ""
    ktype: str = ""
    evidence_needs: List[str] = field(default_factory=list)