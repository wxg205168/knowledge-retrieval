# -*- coding: utf-8 -*-
"""
QueryReformulator —— 追问改写 + 领域检测（同一 LLM 调用顺带完成）

配合前端多轮 session：前端每轮 askAnswer 只发当前问题、不带历史，后端看不到上文。
本模块在用户连续发问时，做两件事（复用同一次 LLM 调用，不增加额外往返）：

  任务一【改写】：判定当前问题是否承接上文，若是则补全为独立完整问题（指代消解/实体补全），
                  否则原样返回，避免无关历史污染检索。
  任务二【领域检测】：仅依据“当前提问”本身，判断它最相关的业务领域（从候选领域列表里选），
                  返回 detected_domain + domain_confidence(high/low/null)。前端据此在
                  “默认全领域”时自动收窄(high)或重排加权(low)；用户显式选了领域时永远尊重用户。

设计要点（见 docs/reformulate-endpoint.md）：
- 复用现有 LLM 调用链路（与生成回答同一套模型/通道），一次性、短输入短输出。
- Prompt 固化为常量，不做可运营配置。
- JSON 解析要防御：LLM 输出多余文本/解析失败 → 原样返回 query、is_followup=false、
  detected_domain=null、domain_confidence=null，等价于回退，绝不阻塞前端。
- 拿不准就判独立 / 不收窄：prompt 写死 + 代码兜底再保险一次。
- 领域判断只看当前提问，不因 history 上文领域而强行归属（避免误关联）。
- detected_domain 必须在候选领域集内，否则视为未检出（null/null）——前端也会校验，
  后端这里再保险一次。
- 首轮（history 空）仍需做领域检测（领域判断只看 query，不依赖历史）。
- LLM 不可用 → 直接原样返回（等价回退），绝不阻塞调用方。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from commons import logs
from commons.confs import Configer

try:
    from langchain_core.messages import SystemMessage, HumanMessage
    _LC_OK = True
except Exception:  # pragma: no cover
    SystemMessage = None  # type: ignore
    HumanMessage = None  # type: ignore
    _LC_OK = False


# ---- 固定 Prompt（一次写好，不随用户输入变化，不做可运营配置）----
# 任务三「查询类型」顺带在同一次 LLM 调用里输出 knowledge_types+intent（零额外往返）。
# 改写/领域检测两任务的约束一字未改，仅新增第三任务；安全阀不变。
_SYSTEM_PROMPT = (
    "你是一个“问题独立性判定 + 改写 + 领域检测 + 查询类型”模块。给你上一轮的提问与回答（若有）、"
    "用户当前的提问、以及候选业务领域列表，你要完成三件事：\n\n"
    "【任务一：改写】判断当前提问能否脱离上文独立成立。\n"
    "- 若当前提问含指代（它/该/上述/前面/这个等）或省略了上文已出现的实体/限制，"
    "去掉上文就无法理解 → 判为追问，把上文中的实体/限制补回来，改写为一个独立完整问题。\n"
    "- 若当前提问本身已完整、不依赖上文 → 判为独立话题，原样返回，不补任何内容。\n\n"
    "【任务二：领域检测】仅依据“当前提问”本身，判断它最相关的业务领域（从给定的候选领域列表里选）。\n"
    "- high：当前提问明显只属于某一单一领域（含该领域专有名词/实体，且不涉它域）。\n"
    "- low：弱倾向某一领域，但仍可能跨域。\n"
    "- null：拿不准 / 明显跨域 / 候选列表里没有合适项。\n"
    "- 注意：领域判断只看当前提问，不要因为上文在某个领域就把当前问题也归到该领域。\n\n"
    "【任务三：查询类型】仅依据“当前提问”本身，从下列知识类型里选 1~N 个最相关的：\n"
    "- RULE：交易规则/办法条款（如“3.1.5条规定了什么”“维持担保比例130%”）\n"
    "- TESTCASE：测试用例/场景（如“普通买入资金不足有哪些测试用例”）\n"
    "- QA：常见业务问答（如“股票质押融入资金能否打新股”）\n"
    "- API：接口报文/字段（如“新订单委托的ApplID是什么”）\n"
    "- MAPPING：数据库表/字段结构（如“uftfundreal表有哪些字段”）\n"
    "- knowledge_types 必须是大写且属于 {RULE,TESTCASE,QA,API,MAPPING}；拿不准的语义/解释类优先 QA。\n\n"
    "硬约束：\n"
    "1. 只做指代消解/实体补全。绝不改写原意、绝不扩写、绝不加入上文没有的信息、绝不回答问题本身。\n"
    "2. 补全时只从上文的“提问与回答”里取实体，不要把回答里的推测或结论当成事实塞进问题。\n"
    "3. 若拿不准当前提问是否依赖上文，一律判为独立话题（is_followup=false），原样返回——"
    "宁可漏补，也不要把无关话题误关联到上文。\n"
    "4. history 为空时必为首轮，直接原样返回，is_followup=false；但领域检测与查询类型仍照常进行。\n"
    "5. detected_domain 必须是候选领域列表里存在的项；拿不准或无合适项时 "
    "detected_domain=null、domain_confidence=null。\n"
    "6. 输出必须是严格 JSON，不要任何解释文字、不要 markdown 代码块。\n\n"
    "输出格式：\n"
    '{"query": "改写后的独立完整问题", "is_followup": true或false, '
    '"detected_domain": "候选领域之一或null", "domain_confidence": "high或low或null", '
    '"knowledge_types": ["RULE或TESTCASE或QA或API或MAPPING"], "intent": "一句话概述查询意图"}'
)

# 改写是一次性短输入短输出请求：少量 token 足够，timeout 留余裕
_REQUEST_TIMEOUT = 60
_MAX_COMPLETION_TOKENS = 256

# 合法置信度取值（其余一律视为未判定）
_VALID_CONFIDENCE = {"high", "low"}


def _fallback(query: str) -> Dict[str, Any]:
    """
    安全阀：原样返回，判为独立，领域未检出。任何异常/拿不准/解析失败都走这里。
    knowledge_types 一律空（交给下游 planner 自分类），intent 空。
    """
    return {"query": (query or "").strip(), "is_followup": False,
            "detected_domain": None, "domain_confidence": None,
            "knowledge_types": [], "intent": ""}


class QueryReformulator:
    """追问改写 + 领域检测器。"""

    def __init__(self, conf: Optional[Configer] = None) -> None:
        self._conf = conf or Configer()
        self._llm = None
        if _LC_OK:
            try:
                from rag.llm_client import get_chat_openai_with_json_retry
                self._llm = get_chat_openai_with_json_retry(
                    self._conf,
                    model_config_key="llm-model-text-default",
                    request_timeout=_REQUEST_TIMEOUT,
                    max_completion_tokens=_MAX_COMPLETION_TOKENS,
                )
            except Exception as e:
                logs.warn(f"QueryReformulator: LLM 客户端构建失败，将原样返回：{e}")
                self._llm = None

    def reformulate(
        self,
        query: str,
        history: Optional[List[Dict[str, Any]]] = None,
        candidate_domains: Optional[List[Any]] = None,
    ) -> Dict[str, Any]:
        """
        判定并改写当前问题，顺带检测领域与查询类型。

        参数：
        - query: 当前问题
        - history: 上一轮历史，目前固定 0 或 1 条；每条 {query, answer}
        - candidate_domains: 候选业务领域，元素为 {code, name, desc}（来自 /domains）；
          兼容纯字符串（按 code 处理、name=code、desc 空）。领域检测只从中选。

        返回 dict：
        - {query, is_followup, detected_domain, domain_confidence, knowledge_types, intent}
        - 独立话题/任何异常 → {原 query, False, None, None, [], ""}
        - 追问 → {补全实体后的独立完整问题, True, 领域或None, 置信度或None, knowledge_types, intent}
        - knowledge_types 为空时表示未检出/拿不准，交由下游 planner 自分类（不阻塞）。
        """
        q = (query or "").strip()
        if not q:
            return _fallback(q)

        # 规整候选领域：统一成 {code, name, desc}，兼容字符串入参
        cands: List[Dict[str, str]] = []
        for d in (candidate_domains or []):
            if isinstance(d, dict):
                code = str(d.get("code") or d.get("domain") or "").strip()
                if not code:
                    continue
                name = str(d.get("name") or code).strip() or code
                desc = str(d.get("desc") or "").strip()
            else:
                code = str(d).strip()
                if not code:
                    continue
                name = code
                desc = ""
            cands.append({"code": code, "name": name, "desc": desc})
        # 候选集大小写归一映射(LLM 可能返回大小写不一致的代码);
        # 同时纳入中文 name → code 归一:LLM 常返回显示名(深交所)而非 code(szse),
        # 只认 code 会把合法判定丢成 null,导致前端不收窄领域。命中 name 时归一到规范 code。
        cand_lookup: Dict[str, str] = {c["code"].lower(): c["code"] for c in cands}
        for c in cands:
            nm = c.get("name") or ""
            if nm and nm.lower() not in cand_lookup:
                cand_lookup[nm.lower()] = c["code"]
            # 登记 "code name" 组合 key:候选行格式为 "{code} {name}：{desc}",LLM 常
            # 原样回抄整行前缀 "sse 上交所",只认 code/name 单独 key 会丢成 null。
            combo = f"{c['code']} {nm}".strip().lower()
            if combo and combo not in cand_lookup:
                cand_lookup[combo] = c["code"]
            # 含 desc 的完整候选行前缀也登记:LLM 可能连描述一起回抄。
            if c.get("desc"):
                full = f"{c['code']} {nm}：{c['desc']}".lower()
                if full not in cand_lookup:
                    cand_lookup[full] = c["code"]

        # ---- 拼接 User 指令 ----
        # 候选业务领域：把“代码→含义”一起喂给 LLM，提升跨业务域检测准确率；
        # 格式 `code name：desc`，LLM 据中文语义匹配、返回 code。空集显式“（无）”，
        # prompt 硬约束 5 会令其返回 null。
        if cands:
            domains_line = "、".join(
                f"{c['code']} {c['name']}：{c['desc']}" if c["desc"] else f"{c['code']} {c['name']}"
                for c in cands
            )
        else:
            domains_line = "（无）"
        user_parts: List[str] = [f"候选业务领域：{domains_line}"]

        # history：只取最近一轮（前端目前只传 1 条）
        hist = history or []
        prev = hist[0] if isinstance(hist, list) and len(hist) > 0 else None
        if isinstance(prev, dict):
            prev_q = str(prev.get("query") or "").strip()
            prev_a = str(prev.get("answer") or "").strip()
            if prev_q or prev_a:
                if prev_q:
                    user_parts.append(f"上一轮提问：{prev_q}")
                if prev_a:
                    user_parts.append(f"上一轮回答：{prev_a}")
        # 首轮：去掉“上一轮提问/回答”两行，只剩候选业务领域 + 当前提问
        user_parts.append(f"当前提问：{q}")
        user_prompt = "\n".join(user_parts)

        # LLM 不可用 → 回退（仍返回原 query；领域检测也无法进行）
        if self._llm is None:
            return _fallback(q)

        try:
            parsed = self._llm.invoke(
                [SystemMessage(content=_SYSTEM_PROMPT), HumanMessage(content=user_prompt)]
            )
        except Exception as e:
            logs.warn(f"QueryReformulator: LLM 调用失败，回退原样：{e}")
            return _fallback(q)

        # ChatOpenAIWithJsonRetry.invoke 返回已解析的 Python 对象（dict/list）或 None
        if not isinstance(parsed, dict):
            logs.warn(
                f"QueryReformulator: LLM 返回非对象，parsed_preview={str(parsed)[:200]}"
            )
            return _fallback(q)

        return self._coerce_result(parsed, q, cand_lookup)

    @staticmethod
    def _coerce_result(
        parsed: Dict[str, Any],
        original: str,
        cand_lookup: Dict[str, str],
    ) -> Dict[str, Any]:
        """
        把 LLM 解析出的 dict 规整为 {query, is_followup, detected_domain,
        domain_confidence, knowledge_types, intent}。

        安全阀：拿不准就判独立 / 不收窄 / 查询类型空（交下游自分类）。
        - 改写：结果为空 / 与原问题一致 / 类型异常 → 回退原问题、is_followup=False。
        - 领域：detected_domain 不在候选集内 → null；置信度非 high/low → null；
          detected_domain 为 null → 置信度强制 null。
        - 查询类型：knowledge_types 元素必须在 ALL 内，去重；非法/缺失 → []。
          intent 非字符串/过长 → ""。
        """
        # ---- 任务一：改写 ----
        rq = parsed.get("query")
        rf = parsed.get("is_followup")

        if not isinstance(rq, str):
            rq = original
            rf_final = False
        else:
            rq = rq.strip()
            if not rq:
                rq = original
                rf_final = False
            elif rq == original:
                # 改写后与原问题一致 → 视为独立话题
                rq = original
                rf_final = False
            else:
                # is_followup 必须是布尔；非布尔一律 False
                rf_bool = rf if isinstance(rf, bool) else False
                if not rf_bool:
                    # 模型改写了却自说不承接，语义矛盾；保守起见判独立、原样返回
                    rq = original
                    rf_final = False
                else:
                    rf_final = True

        # ---- 任务二：领域检测 ----
        dd = parsed.get("detected_domain")
        dc = parsed.get("domain_confidence")

        detected: Optional[str] = None
        if isinstance(dd, str):
            dd_s = dd.strip()
            if dd_s.lower() in ("null", "none", ""):
                detected = None
            else:
                # 必须在候选集内（大小写归一匹配），否则视为未检出
                key = dd_s.lower()
                hit = cand_lookup.get(key)
                if hit is None:
                    # 兜底:LLM 可能回抄整行或带描述的候选串(如 "sse 上交所：…"),
                    # 整体查不到时按分隔符切分,逐 token 再查,命中即归一到规范 code。
                    for sep in ("：", ":", " ", "\t"):
                        key = key.replace(sep, " ")
                    for tok in key.split():
                        hit = cand_lookup.get(tok)
                        if hit is not None:
                            break
                detected = hit  # 命中则用候选集里的规范名，否则 None

        confidence: Optional[str] = None
        if isinstance(dc, str) and dc.strip().lower() in _VALID_CONFIDENCE:
            confidence = dc.strip().lower()
        # detected_domain 为 null 时置信度强制 null
        if detected is None:
            confidence = None

        # ---- 任务三：查询类型（顺带，与改写/领域同一次 LLM 调用）----
        kt_raw = parsed.get("knowledge_types")
        kt_types: List[str] = []
        if isinstance(kt_raw, list):
            from rag.recaller.knowledge_type import KnowledgeType
            seen_kt = set()
            for t in kt_raw:
                if not isinstance(t, str):
                    continue
                tt = t.strip().upper()
                if tt in KnowledgeType._ALL_SET and tt not in seen_kt:
                    seen_kt.add(tt)
                    kt_types.append(tt)

        intent = ""
        iv = parsed.get("intent")
        if isinstance(iv, str):
            intent = iv.strip()[:200]

        return {
            "query": rq or original,
            "is_followup": bool(rf_final),
            "detected_domain": detected,
            "domain_confidence": confidence,
            "knowledge_types": kt_types,
            "intent": intent,
        }