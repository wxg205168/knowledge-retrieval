# -*- coding: utf-8 -*-
"""Query Optimization Agent(阶段 B)——消费 missing_dims 做类型化改写 + 产出 RetrievalHints。

替代/包装 AgenticRAGOrchestrator._rewrite(原 QueryRewriter,通用等价替代问)。
区别:不是盲目生成替代问,而是消费 EvidenceEvaluator 的 missing_dims 诊断,
按知识类型策略化产出:
  - 优化后的检索问(queries)
  - 结构化 RetrievalHints(喂给 recall_* 做收紧/章节/同报文深化)

类型策略(对应方案"五类数据如何设计 Loop"):
  - TESTCASE:missing_dims → must_terms(实体词),recall 收紧为 AND;queries 强调缺失维度
  - RULE:missing="章节上下文" → chapter_expand=round1 命中条款的 chapter_path;queries 章节内检索
  - API:missing="错误码/同报文字段" → msg_type=round1 命中 + include_error_codes;queries 补错误码
  - QA:不优化(exact-first 已命中即停,未命中转 ES 兜底,不进多轮)→ 返回空 ok=False
  - MAPPING:基本不优化(SQL 即可)→ 返回空 ok=False,Loop 单轮

降级:LLM 不可用 → 回退 QueryRewriter 通用改写(queries=alts,hints 空),保留 Phase 4 后行为。
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from commons.confs import Configer
from commons import logs

try:
    from rag.llm_client import get_chat_openai_with_json_retry
    from langchain_core.messages import SystemMessage, HumanMessage
    _LC_OK = True
except Exception:  # pragma: no cover
    _LC_OK = False
    SystemMessage = HumanMessage = None

from .loop_types import RetrievalHints, OptimizationPlan


def _pick_type(knowledge_types: Optional[List[str]]) -> str:
    if not knowledge_types:
        return ""
    for t in ("QA", "RULE", "TESTCASE", "API", "MAPPING"):
        if t in knowledge_types:
            return t
    return knowledge_types[0]


def _chapter_from_kept(kept: List[Dict[str, Any]]) -> str:
    """从 round1 kept 提取一个代表性 chapter_path(RULE 章节扩展用)。"""
    for k in kept or []:
        cp = str(k.get("chapter_path") or "").strip()
        if cp:
            return cp
    return ""


def _msg_type_from_kept(kept: List[Dict[str, Any]]) -> str:
    """从 round1 kept 提取一个代表性 msg_type(API 同报文深化用)。"""
    for k in kept or []:
        mt = str(k.get("msg_type") or "").strip()
        if mt:
            return mt
    return ""


class QueryOptimizer:
    """类型化 query 优化器。"""

    def __init__(self, conf: Optional[Configer] = None, config_key: str = "agentic_rag.loop"):
        self._conf = conf or Configer()
        cfg: Dict[str, Any] = self._conf.find_first_value(f"$.{config_key}") or {}
        opt = cfg.get("optimizer", {}) or {}
        self._enabled = bool(cfg.get("enabled", True)) and bool(opt.get("enabled", True))
        self._llm = None
        if self._enabled and _LC_OK:
            try:
                self._llm = get_chat_openai_with_json_retry(self._conf)
            except Exception as e:
                logs.warn(f"[query_opt] LLM 客户端构建失败: {e}")
                self._llm = None

    def optimize(self, query: str, missing_dims: List[str],
                 knowledge_types: Optional[List[str]],
                 last_kept: List[Dict[str, Any]] = None,
                 iteration: int = 1) -> OptimizationPlan:
        """产出一轮的优化 queries + hints。返回 ok=False 表示放弃(Loop 应停)。"""
        q = (query or "").strip()
        ktype = _pick_type(knowledge_types)

        # QA / MAPPING 不进多轮优化
        if ktype in ("QA", "MAPPING"):
            return OptimizationPlan(queries=[], hints=RetrievalHints(), ok=False)

        missing = [str(m).strip() for m in (missing_dims or []) if str(m).strip()]

        # 无 missing_dims → 无明确深化方向,放弃(避免空转)
        if not missing:
            return OptimizationPlan(queries=[], hints=RetrievalHints(), ok=False)

        if self._llm is None or not self._enabled:
            # 降级:无 LLM 时用原 query + 空 hints(不再改写)
            return OptimizationPlan(queries=[q], hints=RetrievalHints(), ok=True)

        try:
            return self._optimize_llm(q, ktype, missing, last_kept or [])
        except Exception as e:
            logs.warn(f"[query_opt] LLM 优化失败,降级: {e}")
            return OptimizationPlan(queries=[q], hints=RetrievalHints(), ok=True)

    def _optimize_llm(self, query: str, ktype: str, missing: List[str],
                      kept: List[Dict[str, Any]]) -> OptimizationPlan:
        # 类型策略 prompt
        if ktype == "TESTCASE":
            chapter_hint = _chapter_from_kept(kept)
            guide = (
                "你是证券测试用例检索优化助手。用户问题当前证据缺以下维度:"
                f"{json.dumps(missing, ensure_ascii=False)}。\n"
                "- 生成 1 个收紧的检索问(强调缺失维度,如把'信用账户''委托失败'补进问句)。\n"
                "- must_terms:必须**同时**命中的实体词数组(用于 SQL AND 收紧),从缺失维度抽 2-4 个高区分度词。\n"
                '- 严格返回 JSON:{"queries":["优化问"], "must_terms":["信用账户","委托失败"]}'
            )
            user = f"原问题:{query}"
            parsed = self._llm.invoke([SystemMessage(content=guide), HumanMessage(content=user)])
            queries, must = self._parse_common(parsed, query)
            return OptimizationPlan(
                queries=queries, hints=RetrievalHints(must_terms=must),
                ok=bool(queries) or bool(must),
            )

        if ktype == "RULE":
            chapter = _chapter_from_kept(kept)
            guide = (
                "你是证券规则文档检索优化助手。用户问题当前证据缺章节上下文:"
                f"{json.dumps(missing, ensure_ascii=False)}。\n"
                "- 生成 1 个章节内检索问(更聚焦条款上下文/前后条款)。\n"
                "- chapter_expand:当前命中条款所属章节路径(从 round1 kept 推断);若无可填 ''。\n"
                '- 严格返回 JSON:{"queries":["优化问"], "chapter_expand":"第3章 > 3.1"}'
            )
            user = f"原问题:{query}\nround1 命中章节:{chapter}"
            parsed = self._llm.invoke([SystemMessage(content=guide), HumanMessage(content=user)])
            queries, _ = self._parse_common(parsed, query)
            ce = ""
            if isinstance(parsed, dict):
                ce = str(parsed.get("chapter_expand") or "").strip()
            if not ce:
                ce = chapter
            return OptimizationPlan(
                queries=queries, hints=RetrievalHints(chapter_expand=ce),
                ok=bool(queries) or bool(ce),
            )

        if ktype == "API":
            mt = _msg_type_from_kept(kept)
            guide = (
                "你是证券交易接口文档检索优化助手。用户问题当前证据缺:"
                f"{json.dumps(missing, ensure_ascii=False)}。\n"
                "- 生成 1 个补充检索问(聚焦错误码/失败返回/同报文字段)。\n"
                "- msg_type:当前命中的报文类型(从 round1 kept 推断);若无可填 ''。\n"
                "- include_error_codes:是否需要补查错误码表(true/false)。\n"
                '- 严格返回 JSON:{"queries":["优化问"], "msg_type":"10xx01", "include_error_codes":true}'
            )
            user = f"原问题:{query}\nround1 命中报文:{mt}"
            parsed = self._llm.invoke([SystemMessage(content=guide), HumanMessage(content=user)])
            queries, _ = self._parse_common(parsed, query)
            ce = False
            mtype = ""
            if isinstance(parsed, dict):
                mtype = str(parsed.get("msg_type") or "").strip()
                ce = bool(parsed.get("include_error_codes"))
            if not mtype:
                mtype = mt
            return OptimizationPlan(
                queries=queries,
                hints=RetrievalHints(msg_type=mtype, include_error_codes=ce),
                ok=bool(queries) or bool(mtype),
            )

        # 未知类型:不优化
        return OptimizationPlan(queries=[], hints=RetrievalHints(), ok=False)

    def _parse_common(self, parsed: Any, fallback_q: str) -> (List[str], List[str]):
        """解析 LLM 返回的 queries + must_terms(通用),失败回退原问。"""
        if not isinstance(parsed, dict):
            return [fallback_q], []
        qraw = parsed.get("queries") or []
        queries = [str(x).strip() for x in qraw if str(x).strip()] if isinstance(qraw, list) else []
        if fallback_q and fallback_q not in queries:
            # 保留原问参与召回(不丢召回面)
            queries = [fallback_q] + queries
        mraw = parsed.get("must_terms") or []
        must = [str(x).strip() for x in mraw if str(x).strip()] if isinstance(mraw, list) else []
        return queries[:5], must[:6]