# -*- coding: utf-8 -*-
"""Claim Verifier(P7-A)——回答声明级忠实度核验(NLI)。

audit_faithfulness 是纯规则:只查「每句有没有 [n]」「[n] 是否越界」,
**不查引用是否真的支持该论断**。金融场景下这是最危险的幻觉来源——
一句「不能买 ST 股票」挂个 [3],但 [3] 其实讲的是 ST 定义而非买入限制,
正则审计完全放行。本模块补这一层:对每个带引用的声明,用一次 LLM 批量
做 NLI 判定(supports / refutes / insufficient),输出 unsupported/refuted
声明清单与 claim_accuracy,进 answer trace,满足「回答可追溯」的合规要求。

设计要点:
- 复用 get_chat_openai_with_json_retry(同 EvidenceEvaluator),invoke 直出 JSON。
- 一次 LLM 调用批量判所有 claim,不在检索 loop 内,不占 max_llm_calls 预算。
- 仅核验「带 [n] 引用的陈述句」;无引用句由 audit_faithfulness 负责,职责不重叠。
- 证据按 [n] 从 citations 列表(含全局 n 字段)取 content,截断 ~300 字控 token。
- 降级:LLM 不可用 → degraded=True,空结果,不阻塞回答交付。
"""
from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Optional

from commons import logs
from commons.confs import Configer

try:
    from rag.llm_client import get_chat_openai_with_json_retry
    from langchain_core.messages import SystemMessage, HumanMessage
    _LC_OK = True
except Exception:  # pragma: no cover
    _LC_OK = False
    SystemMessage = HumanMessage = None  # type: ignore


# 单条证据片段截断长度(控 token,与 EvidenceEvaluator 一致风格)
_EVID_FRAG_LEN = 300
# 单次核验的声明上限(防 token 爆炸;超出的声明跳过,记入 skipped)
_MAX_CLAIMS = 30


def _split_sentences(text: str) -> List[str]:
    """按中文句号/分号/换行/问号拆句,与 audit_faithfulness 同口径。"""
    return [s.strip() for s in re.split(r"(?<=[。；!?\n])", text) if s and s.strip()]


def _cited_nums(sentence: str) -> List[int]:
    """提取句中所有 [n] 编号(去重保序)。"""
    nums: List[int] = []
    seen = set()
    for m in re.findall(r"\[(\d+)\]", sentence):
        try:
            n = int(m)
        except Exception:
            continue
        if n not in seen:
            seen.add(n)
            nums.append(n)
    return nums


class ClaimVerifier:
    """回答声明级忠实度核验器。"""

    def __init__(self, conf: Optional[Configer] = None, config_key: str = "answer") -> None:
        self._conf = conf or Configer()
        cfg: Dict[str, Any] = self._conf.find_first_value(f"$.{config_key}") or {}
        cv = cfg.get("claim_verification", {}) or {}
        self._enabled = bool(cfg.get("enabled", True)) and bool(cv.get("enabled", True))
        self._max_claims = int(cv.get("max_claims", _MAX_CLAIMS))
        self._llm = None
        if self._enabled and _LC_OK:
            try:
                self._llm = get_chat_openai_with_json_retry(self._conf)
            except Exception as e:
                logs.warn(f"[claim_verify] LLM 客户端构建失败,跳过声明核验: {e}")
                self._llm = None
        if self._llm is None:
            self._enabled = False

    @property
    def enabled(self) -> bool:
        return self._enabled

    def verify(self, answer_full: str, citations: List[Dict[str, Any]]) -> Dict[str, Any]:
        """
        对回答中带 [n] 引用的声明做 NLI 核验。
        citations item 需含 {n, content}(n 为全局引用号,与 answer 中 [n] 对应)。
        返回 {enabled, degraded, claims_total, claims, unsupported_claims,
              refuted_claims, insufficient_claims, claim_accuracy, verification_ms, error?}。
        """
        t0 = time.time()
        if not self._enabled or self._llm is None:
            return {"enabled": False, "degraded": True, "claims_total": 0,
                    "claims": [], "claim_accuracy": None, "verification_ms": 0}

        answer = (answer_full or "").strip()
        if not answer:
            return {"enabled": True, "degraded": False, "claims_total": 0,
                    "claims": [], "claim_accuracy": None, "verification_ms": 0}

        # 证据映射: n -> 截断 content
        ev_map: Dict[int, str] = {}
        for c in citations or []:
            try:
                n = int(c.get("n"))
            except Exception:
                continue
            content = str(c.get("content") or "").strip()
            if content:
                ev_map[n] = content[:_EVID_FRAG_LEN]

        # 仅核验带引用的陈述句
        claims_in: List[Dict[str, Any]] = []
        for s in _split_sentences(answer):
            nums = _cited_nums(s)
            if not nums:
                continue
            evid: List[Dict[str, Any]] = []
            for n in nums:
                evid.append({"n": n, "text": ev_map.get(n, "")})
            claims_in.append({"claim": s, "evidence": evid})

        if not claims_in:
            return {"enabled": True, "degraded": False, "claims_total": 0,
                    "claims": [], "claim_accuracy": None,
                    "verification_ms": int((time.time() - t0) * 1000)}

        skipped = max(0, len(claims_in) - self._max_claims)
        claims_in = claims_in[: self._max_claims]

        try:
            return self._verify_llm(claims_in, len(claims_in) + skipped, skipped, t0)
        except Exception as e:
            logs.warn(f"[claim_verify] LLM 核验失败,降级返回: {e}")
            return {"enabled": True, "degraded": True, "claims_total": len(claims_in),
                    "claims": [], "claim_accuracy": None, "skipped": skipped,
                    "verification_ms": int((time.time() - t0) * 1000), "error": str(e)}

    def _verify_llm(self, claims_in: List[Dict[str, Any]], total: int,
                    skipped: int, t0: float) -> Dict[str, Any]:
        guide = (
            "你是回答忠实度审核员(claim verifier)。给定若干声明(claim)及其引用的证据,"
            "逐条判定证据是否真正支持该声明。\n"
            "判定类别:supports(证据明确支持该声明) / refutes(证据与声明矛盾) / "
            "insufficient(证据不足以支撑该声明,或仅部分相关、或证据缺失/越界)。\n"
            "- 只能依据给定证据判定,不得引入外部知识。\n"
            "- 证据 text 为空表示该引用越界或缺失,直接判 insufficient。\n"
            "- 严格返回一个 JSON 对象,不要其它说明,格式:\n"
            '  {"claims":[{"idx":0,"verdict":"supports","reason":"简短中文理由"}], '
            '"claim_accuracy":96}\n'
            "- claim_accuracy = supports 的声明数 / 总声明数 * 100(整数)。"
        )
        user = (
            "声明列表(带索引与所引证据,逐条判定):\n"
            + _json_compact(claims_in)
        )
        parsed = self._llm.invoke([SystemMessage(content=guide), HumanMessage(content=user)])
        if not isinstance(parsed, dict):
            logs.warn(f"[claim_verify] LLM 返回非对象,降级 preview={str(parsed)[:200]}")
            return {"enabled": True, "degraded": True, "claims_total": len(claims_in),
                    "claims": [], "claim_accuracy": None, "skipped": skipped,
                    "verification_ms": int((time.time() - t0) * 1000)}

        raw_claims = parsed.get("claims") or []
        verdicts: List[Dict[str, Any]] = []
        by_idx = {int(c.get("idx")): c for c in raw_claims
                  if isinstance(c, dict) and c.get("idx") is not None}
        for i, cin in enumerate(claims_in):
            item = by_idx.get(i, {})
            verdict = str(item.get("verdict") or "insufficient").strip().lower()
            if verdict not in ("supports", "refutes", "insufficient"):
                verdict = "insufficient"
            reason = str(item.get("reason") or "").strip()
            cited_nums = [e["n"] for e in cin["evidence"]]
            verdicts.append({
                "text": cin["claim"],
                "citations": cited_nums,
                "verdict": verdict,
                "reason": reason,
            })
        unsupported = [v for v in verdicts if v["verdict"] != "supports"]
        refuted = [v for v in verdicts if v["verdict"] == "refutes"]
        insufficient = [v for v in verdicts if v["verdict"] == "insufficient"]
        acc_raw = parsed.get("claim_accuracy")
        acc: Optional[int] = None
        try:
            if acc_raw is not None:
                acc = int(round(float(acc_raw)))
        except Exception:
            acc = None
        if acc is None and verdicts:
            sup = len(verdicts) - len(unsupported)
            acc = round(sup * 100 / len(verdicts))
        return {
            "enabled": True,
            "degraded": False,
            "claims_total": len(verdicts),
            "claims": verdicts,
            "unsupported_claims": unsupported,
            "refuted_claims": refuted,
            "insufficient_claims": insufficient,
            "claim_accuracy": acc,
            "skipped": skipped,
            "verification_ms": int((time.time() - t0) * 1000),
        }


def _json_compact(obj: Any) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False, indent=2)