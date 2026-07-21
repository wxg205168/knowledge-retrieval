# -*- coding: utf-8 -*-
"""Evidence Evaluation Agent(阶段 A)——证据充分性多维评分 + missing_dims 诊断。

替代 AgenticRAGOrchestrator._evaluate 的二元判据(kept 条数 ≥ sufficient_kept)。
给定 query + 候选 + 知识类型,单次 LLM 调用返回:
  - kept:相关候选索引(替代 LLMFilter 的 difflib 匹配,改用索引直达,更准)
  - score:0-100 证据充分性总分
  - dims:各维度得分(按知识类型加权)
  - missing_dims:缺什么维度(喂给 QueryOptimizer 做类型化改写)
  - sufficient:LLM 判断是否充分(辅参;权威判据是 score ≥ threshold)

维度按知识类型(见 _DIM_DEFS):
  - TESTCASE:业务匹配 / 场景匹配 / 字段完整(步骤+预期) / 来源可信
  - RULE:条款命中 / 章节相关 / 内容完整
  - API:接口命中 / 字段完整 / 错误码覆盖
  - MAPPING:表命中 / 字段命中
  - QA:问题精确度 / 答案完整(QA 一般不进 Loop,exact 命中即 sufficient)

降级:LLM 不可用 → 退化为计数判据(kept 数 ≥ sufficient_kept → sufficient,missing_dims=[]),
行为等同 Phase 4 后现状,Loop 不阻断。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from commons.confs import Configer
from commons import logs

try:
    from rag.llm_client import get_chat_openai_with_json_retry
    from langchain_core.messages import SystemMessage, HumanMessage
    _LC_OK = True
except Exception as _e:  # pragma: no cover
    _LC_OK = False
    SystemMessage = HumanMessage = None


# 各知识类型的评估维度(名称 → 默认权重,权重仅作 prompt 提示,总分由 LLM 直出)。
_DIM_DEFS: Dict[str, Dict[str, int]] = {
    "TESTCASE": {"业务匹配": 30, "场景匹配": 30, "字段完整": 20, "来源可信": 20},
    "RULE": {"条款命中": 40, "章节相关": 30, "内容完整": 30},
    "API": {"接口命中": 35, "字段完整": 30, "错误码覆盖": 35},
    "MAPPING": {"表命中": 50, "字段命中": 50},
    "QA": {"问题精确度": 60, "答案完整": 40},
}

# 各知识类型默认充分性阈值(score ≥ threshold → sufficient)。
_DEFAULT_THRESHOLDS: Dict[str, int] = {
    "TESTCASE": 85, "RULE": 80, "API": 85, "MAPPING": 75, "QA": 90,
}


@dataclass
class EvidenceVerdict:
    """单轮证据评估结果(扩展 _Verdict,增 score/dims/missing_dims)。"""
    kept: List[Dict[str, Any]] = field(default_factory=list)
    score: float = 0.0
    dims: Dict[str, float] = field(default_factory=dict)
    missing_dims: List[str] = field(default_factory=list)
    sufficient: bool = False
    need_retry: bool = False
    degraded: bool = False  # True=走计数降级(LLM 不可用)
    # P7-C:同次 LLM 调用顺带产出,零额外调用。
    # conflicts:候选间相互矛盾/冲突的对 [{a_idx,b_idx,reason}]
    conflicts: List[Dict[str, Any]] = field(default_factory=list)
    # coverage:对 coverage_targets 的覆盖判定 {covered:[...], uncovered:[...]}
    coverage: Dict[str, Any] = field(default_factory=dict)


def _pick_type(knowledge_types: Optional[List[str]]) -> str:
    """从 plan.knowledge_types 取优先级类型(与 orchestrator._priority_type 一致)。"""
    if not knowledge_types:
        return ""
    for t in ("QA", "RULE", "TESTCASE", "API", "MAPPING"):
        if t in knowledge_types:
            return t
    return knowledge_types[0]


class EvidenceEvaluator:
    """证据充分性多维评估器。"""

    def __init__(self, conf: Optional[Configer] = None, config_key: str = "agentic_rag.loop"):
        self._conf = conf or Configer()
        cfg: Dict[str, Any] = self._conf.find_first_value(f"$.{config_key}") or {}
        ev = cfg.get("evaluator", {}) or {}
        self._enabled = bool(cfg.get("enabled", True)) and bool(ev.get("enabled", True))
        self._thresholds: Dict[str, int] = dict(_DEFAULT_THRESHOLDS)
        self._thresholds.update({k: int(v) for k, v in (ev.get("thresholds") or {}).items()})
        self._sufficient_kept = int((self._conf.find_first_value("$.agentic_rag.orchestrator") or {}).get("sufficient_kept", 3))
        # 维度定义可被配置覆盖(一般不动)
        cust_dims = ev.get("dims") or {}
        if cust_dims:
            self._dims = {t: dict(d) for t, d in cust_dims.items()}
        else:
            self._dims = _DIM_DEFS
        self._llm = None
        if self._enabled and _LC_OK:
            try:
                self._llm = get_chat_openai_with_json_retry(self._conf)
            except Exception as e:
                logs.warn(f"[evidence_eval] LLM 客户端构建失败,将走计数降级: {e}")
                self._llm = None

    def evaluate(self, query: str, candidates: List[Dict[str, Any]],
                 knowledge_types: Optional[List[str]] = None,
                 coverage_targets: Optional[List[str]] = None) -> EvidenceVerdict:
        """评估候选对 query 的证据充分性。

        coverage_targets(P7-C):该查询需要覆盖的证据点(来自子任务 evidence_needs)。
        命中 LLM 时顺带判定覆盖与冲突,零额外调用;降级时这两项为空。
        """
        if not candidates:
            return EvidenceVerdict(kept=[], sufficient=False, need_retry=True)

        ktype = _pick_type(knowledge_types)

        # LLM 不可用 → 计数降级(行为同 Phase 4 后 _evaluate)
        if self._llm is None or not self._enabled:
            return self._degrade(candidates)

        try:
            return self._evaluate_llm(query, candidates, ktype, coverage_targets)
        except Exception as e:
            logs.warn(f"[evidence_eval] LLM 评估失败,走计数降级: {e}")
            return self._degrade(candidates)

    def _degrade(self, candidates: List[Dict[str, Any]]) -> EvidenceVerdict:
        """计数降级:全留 kept,sufficient = kept 数 ≥ sufficient_kept(同现状)。"""
        kept = list(candidates)
        sufficient = len(kept) >= self._sufficient_kept
        return EvidenceVerdict(
            kept=kept, score=100.0 if sufficient else 40.0,
            dims={}, missing_dims=[], sufficient=sufficient,
            need_retry=not sufficient, degraded=True,
        )

    def _evaluate_llm(self, query: str, candidates: List[Dict[str, Any]],
                      ktype: str, coverage_targets: Optional[List[str]] = None) -> EvidenceVerdict:
        dims_def = self._dims.get(ktype) or self._dims.get("TESTCASE") or {}
        dims_names = list(dims_def.keys())
        threshold = self._thresholds.get(ktype, 85)

        # 构造索引化候选(只取 title+content 片段,控 token)
        items = []
        for i, c in enumerate(candidates):
            title = str(c.get("title") or "").strip()
            content = str(c.get("content") or "").strip()
            frag = (title + " | " + content)[:300] if title else content[:300]
            items.append({"idx": i, "text": frag})
        # 上限候选条数(防 token 爆炸)
        items = items[:40]

        cov_targets = [str(t).strip() for t in (coverage_targets or []) if str(t).strip()]
        cov_clause = ""
        if cov_targets:
            cov_clause = (
                f"- coverage:给定需覆盖的证据点 {json.dumps(cov_targets, ensure_ascii=False)},"
                "逐项判定当前证据是否覆盖,返回 covered(已覆盖)与 uncovered(未覆盖)两个数组。\n"
            )
        guide = (
            "你是证据充分性评估专家。给定用户问题与若干候选证据(带索引),判断当前证据是否足以回答问题。\n"
            f"知识类型={ktype or '未知'}。评估维度(按此知识类型):{json.dumps(dims_def, ensure_ascii=False)}。\n"
            "- 逐维打分(0-100),再给总分 score(0-100,加权综合,不是简单平均)。\n"
            "- 列出 missing_dims:回答该问题还缺哪些维度/信息(具体,如'信用账户维度''错误码''预期结果')。\n"
            "- kept:与问题相关的候选索引数组(可支撑回答的)。\n"
            "- sufficient:当前证据是否已充分(score 是否达到要求)。\n"
            "- conflicts:列出相互矛盾/冲突的候选对(如同一事项不同规定/用例与规则矛盾),"
            "格式 [{\"a_idx\":0,\"b_idx\":2,\"reason\":\"简短理由\"}];无冲突返回空数组 []。\n"
            + cov_clause +
            "- 严格返回一个 JSON 对象,不要其它说明,格式:\n"
            '  {"kept":[0,2], "score":65, "dims":{"业务匹配":30,"场景匹配":20,"字段完整":10,"来源可信":5}, '
            '"missing_dims":["信用账户维度","预期结果"], "sufficient":false, "conflicts":[], '
            '"coverage":{"covered":[],"uncovered":[]}}\n'
            f"- 阈值参考:score≥{threshold} 视为充分;维度名必须来自:{json.dumps(dims_names, ensure_ascii=False)}。"
        )
        user = (
            f"用户问题:{query}\n\n"
            f"候选证据(索引->片段):\n{json.dumps(items, ensure_ascii=False, indent=2)}"
        )
        parsed = self._llm.invoke([SystemMessage(content=guide), HumanMessage(content=user)])
        if not isinstance(parsed, dict):
            logs.warn(f"[evidence_eval] LLM 返回非对象,走计数降级 preview={str(parsed)[:200]}")
            return self._degrade(candidates)

        kept_idx = parsed.get("kept") or []
        kept: List[Dict[str, Any]] = []
        seen = set()
        # P2:LLM 只看到 items[:40](上限防 token 爆炸),kept_idx 必须以 LLM 实际可见的条数
        # 为上界,否则 LLM 返回 idx≥40 时会取到它从未看过、未评估的候选,误判充分性。
        kept_upper = len(items)
        for k in kept_idx:
            try:
                idx = int(str(k).strip())
            except Exception:
                continue
            if 0 <= idx < kept_upper and idx not in seen:
                seen.add(idx)
                kept.append(candidates[idx])
        try:
            score = float(parsed.get("score") or 0.0)
        except Exception:
            score = 0.0
        dims_raw = parsed.get("dims") or {}
        dims = {str(k): float(v) for k, v in dims_raw.items()} if isinstance(dims_raw, dict) else {}
        missing = parsed.get("missing_dims") or []
        missing = [str(m).strip() for m in missing if str(m).strip()] if isinstance(missing, list) else []
        # P7-C:冲突
        conflicts: List[Dict[str, Any]] = []
        raw_conf = parsed.get("conflicts") or []
        if isinstance(raw_conf, list):
            for c in raw_conf:
                if not isinstance(c, dict):
                    continue
                try:
                    a = int(c.get("a_idx")); b = int(c.get("b_idx"))
                except Exception:
                    continue
                conflicts.append({"a_idx": a, "b_idx": b, "reason": str(c.get("reason") or "").strip()})
        # P7-C:覆盖
        coverage: Dict[str, Any] = {}
        raw_cov = parsed.get("coverage") or {}
        if isinstance(raw_cov, dict):
            coverage = {
                "covered": [str(x).strip() for x in (raw_cov.get("covered") or []) if str(x).strip()],
                "uncovered": [str(x).strip() for x in (raw_cov.get("uncovered") or []) if str(x).strip()],
            }
        # 权威判据:score ≥ threshold → sufficient;LLM 的 sufficient 作辅
        sufficient = score >= threshold or bool(parsed.get("sufficient"))
        need_retry = not sufficient
        logs.info(
            f"[evidence_eval] ktype={ktype} score={score} threshold={threshold} "
            f"kept={len(kept)} missing={missing} sufficient={sufficient} "
            f"conflicts={len(conflicts)} uncovered={len(coverage.get('uncovered', []))}"
        )
        return EvidenceVerdict(
            kept=kept, score=score, dims=dims, missing_dims=missing,
            sufficient=sufficient, need_retry=need_retry, degraded=False,
            conflicts=conflicts, coverage=coverage,
        )