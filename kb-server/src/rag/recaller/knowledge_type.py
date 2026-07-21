# -*- coding: utf-8 -*-
"""
KnowledgeType —— 知识类型常量 + 查询类型分类器

配合按 knowledge_type 路由的检索架构(替代单一向量/keyword 通道选择)。
Phase 1:分类器只决定「该查哪类知识」,所有 retriever 仍指向现有 ES;
Phase 4 起,各类知识才换到各自后端(PG / PageIndex 等)。

三层分类(与 RetrievalPlanner 同构,保持代码风格一致):
  1. 规则前置层(纯正则 + 字符特征,0 次 LLM 调用)
     覆盖带强标识的查询:条款编号/第X条 → RULE;用例/场景 → TESTCASE;
     表/字段 → MAPPING;报文/接口字段 → API。多类型命中可并行(返回多个)。
  2. LLM 兜底层(规则无信号时触发一次)
     让 LLM 从候选类型里选 1~N 个并给 intent。
  3. 默认层(LLM 不可用/无信号)→ default_types(语义题与规则题并查)。

设计要点:
- 零维护:规则信号来自五类数据的真实形态(见 memory data-samples-real-schema),
  是字符特征而非业务实体词表。
- 与 RetrievalPlanner 解耦:分类器只产 knowledge_types+intent;通道开关/topK
  仍由 planner 决定(Phase 1 RULE/QA 仍走 ES keyword)。
- 容错:任何异常 → 返回 default_types,不阻断主流程。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from commons import logs
from commons.confs import Configer


class KnowledgeType:
    """知识类型常量。"""
    RULE = "RULE"            # 规则文档(条款/第X条/十进制编号 3.1.5)
    TESTCASE = "TESTCASE"    # 测试用例
    QA = "QA"                # 问答库
    API = "API"              # 接口报文/字段
    MAPPING = "MAPPING"      # DB 表/字段结构

    ALL: Tuple[str, ...] = (RULE, TESTCASE, QA, API, MAPPING)
    _ALL_SET = set(ALL)


# ---------------------------------------------------------------------------
# 规则信号表:纯正则字符特征(从已核对的五类数据提炼)
# 每项 (regex, 分值, 原因标签)。同一 type 命中多条则累加;≥阈值分入选。
# ---------------------------------------------------------------------------

_KW_SIGNALS: Dict[str, List[Tuple[str, int, str]]] = {
    KnowledgeType.RULE: [
        (r"\d+(?:\.\d+){1,3}", 2, "条款编号"),  # 3.1.5 / 2.1.1
        (r"第[一二三四五六七八九十百零0-9]+[条章节款项]", 2, "第X条/章/节"),
        (r"\d+(?:\.\d+)?\s*%", 2, "百分比参数"),  # 130% / 1.5倍类数值参数
        (r"(规则|办法|规定|细则|指引|条例|公告|准则)", 1, "文档名词"),
    ],
    KnowledgeType.TESTCASE: [
        (r"(测试用例|测试案例|测试场景|测试步骤|测试期望|用例)", 2, "用例词"),
        (r"(前置条件|预期结果|场景)", 1, "用例字段词"),
    ],
    KnowledgeType.MAPPING: [
        (r"(表结构|字段名|字段类型|字段说明|数据表|表名|字段)", 2, "DB元数据词"),
    ],
    KnowledgeType.API: [
        (r"(报文|消息类型|消息体|接口规范|ApplID|MsgType|字段长度)", 2, "报文字段词"),
        (r"(接口|委托|回报|请求|响应)", 1, "接口词"),
    ],
    KnowledgeType.QA: [
        # QA 是兜底语义类,无强字符信号;靠 LLM 兜底层判定。
    ],
}

# 规则层入选阈值:某 type 累加分 ≥ 此值才入选
_RULE_THRESHOLD = 2

# 编译一次,复用
_COMPILED: Dict[str, List[Tuple["re.Pattern[str]", int, str]]] = {
    t: [(re.compile(p), s, lbl) for p, s, lbl in sigs]
    for t, sigs in _KW_SIGNALS.items()
}


def _normalize_types(types: Optional[List[str]]) -> List[str]:
    """规整:去重、过滤非法、保留 ALL 内的元素。"""
    if not types:
        return []
    out: List[str] = []
    seen = set()
    for t in types:
        if not isinstance(t, str):
            continue
        tt = t.strip().upper()
        if tt in KnowledgeType._ALL_SET and tt not in seen:
            seen.add(tt)
            out.append(tt)
    return out


class KnowledgeTypeClassifier:
    """查询类型分类器:规则 + LLM 兜底 + 默认。"""

    def __init__(self, conf: Optional[Configer] = None, config_key: str = "agentic_rag.knowledge_type") -> None:
        self._conf = conf or Configer()
        cfg: Dict[str, Any] = self._conf.find_first_value(f"$.{config_key}") or {}
        self._llm_enabled = bool(cfg.get("llm_fallback", True))
        self._default_types = _normalize_types(cfg.get("default_types", [KnowledgeType.QA, KnowledgeType.RULE]))
        if not self._default_types:
            self._default_types = [KnowledgeType.QA, KnowledgeType.RULE]

        self._llm = None
        if self._llm_enabled:
            try:
                from rag.llm_client import get_chat_openai_with_json_retry
                self._llm = get_chat_openai_with_json_retry(self._conf)
            except Exception as e:
                logs.warn(f"KnowledgeTypeClassifier: LLM 客户端构建失败,仅用规则层+默认:{e}")
                self._llm = None

    def classify(self, query: str) -> Dict[str, Any]:
        """
        返回 {"knowledge_types": [...], "intent": "..."}。
        任何异常/无信号 → 默认类型 + 空 intent。
        """
        q = (query or "").strip()
        if not q:
            return {"knowledge_types": list(self._default_types), "intent": ""}

        # 1. 规则层
        rule_types = self._rule_classify(q)
        if rule_types:
            return {"knowledge_types": rule_types, "intent": ""}

        # 2. LLM 兜底
        if self._llm is not None:
            llm_result = self._llm_classify(q)
            if llm_result["knowledge_types"]:
                return llm_result

        # 3. 默认
        return {"knowledge_types": list(self._default_types), "intent": ""}

    # ---------------- 规则层 ----------------

    @staticmethod
    def _rule_classify(q: str) -> List[str]:
        scores: Dict[str, int] = {}
        for t, sigs in _COMPILED.items():
            s = 0
            for pat, w, _ in sigs:
                if pat.search(q):
                    s += w
            if s >= _RULE_THRESHOLD:
                scores[t] = s
        # 多类型命中按分降序返回(并列不强制排序稳定,仅用于 trace 透传)
        return [t for t, _ in sorted(scores.items(), key=lambda kv: kv[1], reverse=True)]

    # ---------------- LLM 层 ----------------

    _SYSTEM_PROMPT = (
        "你是证券测试知识库的查询类型分类器。从候选类型里选 1~N 个最相关的:\n"
        "- RULE:交易规则/办法条款(如\"3.1.5条规定了什么\"\"维持担保比例130%\")\n"
        "- TESTCASE:测试用例/场景(如\"普通买入资金不足有哪些测试用例\")\n"
        "- QA:常见业务问答(如\"股票质押融入资金能否打新股\")\n"
        "- API:接口报文/字段(如\"新订单委托的ApplID是什么\")\n"
        "- MAPPING:数据库表/字段结构(如\"uftfundreal表有哪些字段\")\n"
        "硬约束:\n"
        "1. knowledge_types 元素必须是大写且属于 {RULE,TESTCASE,QA,API,MAPPING}。\n"
        "2. 拿不准的语义/解释类问题优先 QA,可能同时涉及 RULE。\n"
        "3. 输出必须是严格 JSON,不要任何解释文字、不要 markdown 代码块。\n\n"
        '输出格式:{"knowledge_types":["..."],"intent":"一句话概述查询意图","reasoning":"简短"}'
    )

    def _llm_classify(self, q: str) -> Dict[str, Any]:
        if self._llm is None:
            return {"knowledge_types": [], "intent": ""}
        try:
            from langchain_core.messages import SystemMessage, HumanMessage
        except Exception:
            return {"knowledge_types": [], "intent": ""}
        try:
            parsed = self._llm.invoke(
                [SystemMessage(content=self._SYSTEM_PROMPT), HumanMessage(content=f"用户问题:{q}")]
            )
        except Exception as e:
            logs.warn(f"KnowledgeTypeClassifier: LLM 调用失败,回退默认:{e}")
            return {"knowledge_types": [], "intent": ""}
        if not isinstance(parsed, dict):
            logs.warn(f"KnowledgeTypeClassifier: LLM 返回非 dict,preview={str(parsed)[:200]}")
            return {"knowledge_types": [], "intent": ""}
        types = _normalize_types(parsed.get("knowledge_types"))
        intent = ""
        if isinstance(parsed.get("intent"), str):
            intent = parsed["intent"].strip()[:200]
        return {"knowledge_types": types, "intent": intent}