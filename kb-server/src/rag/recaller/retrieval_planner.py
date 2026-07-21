# -*- coding: utf-8 -*-
"""
Retrieval Planner Agent
=======================

在召回执行前，根据用户问题自动决定检索策略。三层决策：

  1. 规则前置层（纯正则 + 字符特征，0 次 LLM 调用）
     覆盖大部分简单题：条款编号 / 第X条 / 百分比参数 / 短查询精准查 → keyword；
     问句谓词 / 业务过程 / 测试设计 / 解释对比 → vector；两者并存 → hybrid。
  2. LLM 兜底层（仅规则无信号时触发一次）
     让 LLM 把 query 归类为 keyword / vector / hybrid 并建议 topK。
  3. 结果缓存层（L1 进程内 + L2 Redis，前缀 rag:plan:）
     相同 query 命中即返回，避免重复规划 / 重复 LLM 调用。

输出 RetrievalPlan = 通道开关 + 各自 topK（不输出动态权重，与现有 RRF 融合天然兼容）。
LLM 不可用 / 规则无信号时降级为 hybrid 默认策略，不阻断主流程。
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from dataclasses import dataclass, asdict, field
from typing import Any, Dict, List, Literal, Optional, Tuple

from commons import logs
from commons.confs import Configer

try:
    from redis import Redis
    _REDIS_OK = True
except Exception:
    Redis = None  # type: ignore
    _REDIS_OK = False


# ---------------------------------------------------------------------------
# 规则信号：纯字符 / 句式谓词特征（非业务实体词表，零维护成本）
# ---------------------------------------------------------------------------

# 条款编号：3.2.1 / 3.1.5 / 10.2  （1-3 级点分数字）
_CLAUSE_NUM = re.compile(r"\d+(?:\.\d+){1,3}")
# 第X条 / 第X章 / 第X节 / 第X款 / 第X项（中文数字或阿拉伯数字）
_ARTICLE = re.compile(r"第[一二三四五六七八九十百千零0-9]+[条章节款项]")
# 百分比 / 数值参数：130% / 130 % / 1.5倍
_PERCENT = re.compile(r"\d+(?:\.\d+)?\s*%")
# 字母数字标识符（如 IS101 / CPXX0201MMDD / 科创板代码 688xxx）—— 至少含1个字母、长度≥4
_IDENT = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9]{3,}(?![A-Za-z0-9])")
# 6 位及以上纯数字代码（如 688001）
_CODE_NUM = re.compile(r"(?<![0-9])[0-9]{6,}(?![0-9])")
# 监管文档名词后缀（规则/办法/规定/细则/通知/指引/条例/公告/准则）—— 文档名精准查信号
_REG_DOC_NOUN = re.compile(r"(规则|办法|规定|细则|通知|指引|条例|公告|准则)")

# 向量信号——句式 / 谓词，分两档权重
_VEC_STRONG = ("如何", "怎么", "怎样", "为什么", "为何", "什么是", "何为", "是多少", "多少", "哪种", "哪些")  # +2
_VEC_WEAK = (
    "流程", "步骤", "处理", "办理", "操作", "怎么办",
    "设计", "测试", "案例", "场景", "异常", "用例",
    "解释", "说明", "区别", "对比", "关系", "影响", "适用",
)  # +1

# 问句词集合（用于短查询判定，命中任一即视为"有问句词"）
_QUESTION_WORDS = _VEC_STRONG + ("是不是", "对吗", "可以吗", "行吗")


@dataclass
class RetrievalPlan:
    """检索规划结果：通道开关 + 各自 topK + 知识类型路由。"""
    mode: Literal["vector", "keyword", "hybrid"]
    vector_enable: bool
    keyword_enable: bool
    vector_topk: int
    keyword_topk: int
    reasoning: str
    source: Literal["rule", "llm", "cache", "default"]
    # Phase 1:知识类型路由。空列表表示未指定(下游按通道模式走,兼容旧行为)。
    knowledge_types: List[str] = field(default_factory=list)
    intent: str = ""
    # routed=True 表示 knowledge_types 由调用方显式传入(Phase 1 仅此时改召回路径);
    # False 表示自分类(只填 trace 标签,不动老 hybrid 召回,保证不传 knowledge_types 时行为不变)。
    routed: bool = False
    # P7-C:from_exp=True 表示本 plan 来自经验记忆(rag:exp:)复用,非本次自分类。
    # 供 orchestrator 失效守卫判定:经验路由若 0 kept,视为陈旧路由,失效该条经验并自分类重跑。
    from_exp: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class RetrievalPlanner:
    """检索规划智能体：规则前置 + LLM 兜底 + 缓存。"""

    def __init__(self, conf: Optional[Configer] = None, config_key: str = "agentic_rag.planner"):
        self._conf = conf or Configer()
        cfg: Dict[str, Any] = self._conf.find_first_value(f"$.{config_key}") or {}

        # topK 默认值（均可被配置覆盖）
        self._vector_topk = int(cfg.get("vector_topk", 10))
        self._keyword_topk = int(cfg.get("keyword_topk", 20))
        self._hybrid_vector_topk = int(cfg.get("hybrid_vector_topk", 20))
        self._hybrid_keyword_topk = int(cfg.get("hybrid_keyword_topk", 15))

        self._llm_enabled = bool(cfg.get("llm_fallback", True))
        self._cache_enabled = bool(cfg.get("cache_enabled", True))
        self._cache_ttl = int(cfg.get("cache_ttl", 7 * 24 * 3600))

        # P7-B:子任务分解。多知识类型查询拆成多 sub_task 各走一类通道并行召回。
        # 关闭或单类型 → 返回单 sub_task(等价 Phase 6 单通道行为,零回归)。
        self._decompose_enabled = bool(cfg.get("decompose_enabled", True))
        self._decompose_llm_enabled = bool(cfg.get("decompose_llm", True))
        self._max_sub_tasks = int(cfg.get("max_sub_tasks", 4))

        # P7-C:检索经验记忆(路由级)。成功路径按 query 入库,下次相似/同查询命中即跳过
        # LLM 规划,直接走推荐 knowledge_types + mode + topk。只存路由不存答案(合规安全)。
        # 与 rag:plan: 缓存的区别:exp 只记成功路径(score≥exp_min_score),可覆盖失败缓存。
        self._exp_enabled = bool(cfg.get("exp_enabled", True))
        self._exp_ttl = int(cfg.get("exp_ttl", 30 * 24 * 3600))
        self._exp_min_score = float(cfg.get("exp_min_score", 80.0))

        # LLM 客户端（懒加载，配置不全则为 None -> 跳过 LLM 层）
        self._llm = None
        if self._llm_enabled:
            try:
                from rag.llm_client import get_chat_openai_with_json_retry
                self._llm = get_chat_openai_with_json_retry(self._conf)
            except Exception as e:
                logs.warn(f"RetrievalPlanner: LLM 客户端构建失败，将仅用规则层+默认策略：{e}")
                self._llm = None

        # L1 进程内缓存
        self._l1: Dict[str, Dict[str, Any]] = {}
        self._l1_lock = threading.Lock()
        self._l1_max = 1000
        # L2 Redis 缓存（可选）
        self._redis = self._init_redis()

        # 知识类型分类器（上游未传 knowledge_types 时自分类用）
        try:
            from .knowledge_type import KnowledgeTypeClassifier
            self._kt_classifier = KnowledgeTypeClassifier(self._conf)
        except Exception as e:
            logs.warn(f"RetrievalPlanner: KnowledgeTypeClassifier 构建失败,知识类型将留空:{e}")
            self._kt_classifier = None

    def _init_redis(self) -> Any:
        """从配置初始化 Redis 连接；失败/未启用则返回 None，缓存降级为仅 L1。"""
        if not self._cache_enabled or not _REDIS_OK:
            return None
        try:
            rconf = self._conf.find_first_value("$.redis") or {}
            host = rconf.get("host", "localhost")
            port = int(rconf.get("port", 6379))
            db = int(rconf.get("db", 0))
            return Redis(host=host, port=port, db=db, decode_responses=True)
        except Exception as e:
            logs.warn(f"RetrievalPlanner: Redis 初始化失败，缓存降级为内存模式：{e}")
            return None

    # ---------------- public API ----------------

    def plan(
        self,
        query: str,
        filters: Optional[Any] = None,
        knowledge_types: Optional[List[str]] = None,
        intent: Optional[str] = None,
        domain: Optional[str] = None,
        skip_cache: bool = False,
    ) -> RetrievalPlan:
        """
        对一个 query 产出检索规划。

        filters 当前不参与规划（v1 仅 query 驱动），保留参数供后续阶段/扩展使用。

        knowledge_types（可选）:由上游 QueryReformulator 顺带分类得到。传入则直接用,
            跳过本类的知识类型分类(零额外往返);未传入则本类自分类(规则+LLM 兜底)。
        intent（可选）:查询意图一句话,顺带透传到 trace。
        domain（可选,P7-C）:业务域,用于检索经验记忆 rag:exp:{domain}:{md5(query)}。
            命中成功路径经验 → 跳过 LLM 规划,直接走推荐 knowledge_types + mode + topk。
        skip_cache（可选,失效守卫）:True 时跳过经验记忆与 plan 缓存读取,强制走规则+LLM
            自分类。供经验路由失败后 orchestrator 用自分类重跑;新 plan 仍会写入缓存供后续命中。
        """
        q = (query or "").strip()
        if not q:
            return self._default("empty query")

        ext_types: List[str] = []
        if knowledge_types:
            from .knowledge_type import _normalize_types
            ext_types = _normalize_types(list(knowledge_types))
        ext_intent = (intent or "").strip()

        # P7-C:经验记忆命中 → 直接走成功过的路由(跳过 LLM 规划/分类)。
        # 仅当调用方未显式传 knowledge_types 时启用(ext_types 优先,避免覆盖上游路由决策)。
        # skip_cache=True 时跳过(失效守卫:强制自分类重跑)。
        # 不把经验 plan 写入 rag:plan: 缓存,避免经验过期后 plan 缓存仍长期服务陈旧路由。
        if self._exp_enabled and not ext_types and not skip_cache:
            exp = self._exp_get(domain, q)
            if exp is not None:
                plan = self._exp_build(exp, q)
                if plan is not None:
                    return self._attach_knowledge_types(plan, q, ext_types, ext_intent)

        if self._cache_enabled and not skip_cache:
            cached = self._cache_get(q)
            if cached is not None:
                cached = dict(cached)
                cached["source"] = "cache"
                try:
                    plan = RetrievalPlan(**cached)
                except Exception:
                    logs.warn("RetrievalPlanner: 缓存反序列化失败，回退到重新规划")
                    plan = None
                if plan is not None:
                    # plan 缓存只存规则/LLM 自分类产物(经验 plan 不入此缓存),from_exp 置 False。
                    plan.from_exp = False
                    return self._attach_knowledge_types(plan, q, ext_types, ext_intent)

        # 第 1 层：规则
        plan = self._rule_plan(q)
        if plan is None and self._llm is not None:
            # 第 2 层：LLM 兜底
            plan = self._llm_plan(q)
        if plan is None:
            # 第 3 层：默认 hybrid
            plan = self._default("no rule/llm signal -> hybrid")
        self._cache_set(q, plan)
        return self._attach_knowledge_types(plan, q, ext_types, ext_intent)

    def _attach_knowledge_types(
        self,
        plan: RetrievalPlan,
        q: str,
        ext_types: List[str],
        ext_intent: str,
    ) -> RetrievalPlan:
        """给 plan 贴上 knowledge_types + intent。外部传入优先;否则自分类。"""
        if ext_types:
            plan.knowledge_types = ext_types
            plan.routed = True
            if ext_intent:
                plan.intent = ext_intent
            return plan
        if not plan.knowledge_types and self._kt_classifier is not None:
            res = self._kt_classifier.classify(q)
            plan.knowledge_types = res["knowledge_types"]
            if not plan.intent:
                plan.intent = res["intent"]
        # Phase 4:自分类结果也驱动路由(默认开启,打破 Phase 1 opt-in 约束)。
        # 只要 knowledge_types 非空(无论显式传入还是自分类),都置 routed=True。
        if plan.knowledge_types and not plan.routed:
            plan.routed = True
        return plan

    # ---------------- P7-B:子任务分解 ----------------

    def decompose(
        self,
        query: str,
        knowledge_types: Optional[List[str]] = None,
        intent: Optional[str] = None,
    ) -> List["SubTask"]:
        """把查询拆成 1..N 个 sub_task,各带 goal + ktype。

        三层降级(与 plan() 同风格):
          1. 不启用 / 单类型 / 无类型 → 单 sub_task(ktype=该类型或空),等价 Phase 6 单通道。
          2. LLM 层(多类型时触发):为每个类型产聚焦 goal + evidence_needs。
          3. 默认层:多类型时每个类型一个 sub_task,goal=原 query。

        ktype 约束在 knowledge_types 集合内;未知类型归为通用(ktype="")。
        """
        from .loop_types import SubTask
        q = (query or "").strip()
        if not q:
            return [SubTask(goal="", ktype="")]

        kts = self._normalize_kts(knowledge_types)

        # 不启用 / ≤1 类型 → 不分解,保持单通道行为
        if not self._decompose_enabled or len(kts) <= 1:
            return [SubTask(goal=q, ktype=(kts[0] if kts else ""))]

        # 多类型:先 LLM 细化 goal,失败/未启用 → 默认每类型一任务
        if self._decompose_llm_enabled and self._llm is not None:
            sts = self._decompose_llm(q, kts, intent)
            if sts:
                return sts[: self._max_sub_tasks]
        # 默认:每类型一个 sub_task,goal=原 query
        return [SubTask(goal=q, ktype=t) for t in kts[: self._max_sub_tasks]]

    @staticmethod
    def _normalize_kts(knowledge_types: Optional[List[str]]) -> List[str]:
        from .knowledge_type import _normalize_types
        if not knowledge_types:
            return []
        try:
            return _normalize_types(list(knowledge_types))
        except Exception:
            return [str(t).strip().upper() for t in knowledge_types if str(t).strip()]

    def _decompose_llm(self, q: str, kts: List[str], intent: Optional[str]) -> Optional[List["SubTask"]]:
        """LLM 子任务分解:为每个类型产聚焦 goal + evidence_needs。失败返回 None。"""
        from .loop_types import SubTask
        try:
            from langchain_core.messages import SystemMessage, HumanMessage
        except Exception:
            return None
        import json as _json
        guide = (
            "你是检索任务规划助手。用户问题需要从多个知识类型并行取证,请把问题拆成若干子任务,"
            "每个子任务聚焦一个知识类型并给出针对性的检索问句(goal)与该任务需覆盖的证据点(evidence_needs)。\n"
            "知识类型含义:RULE=业务规则/条款,TESTCASE=测试用例/场景,QA=现成问答对,"
            "API=接口/报文/字段,MAPPING=数据表/字段映射。\n"
            "约束:每个 sub_task 的 ktype 必须来自给定候选类型;goal 是针对该类型改写后的检索问句(中文);"
            "evidence_needs 是 1~3 个短词(该子任务必须找到的证据维度,如'买入限制''可买证券范围''预期结果')。\n"
            "严格返回一个 JSON 对象,不要其它说明,格式:\n"
            '  {"sub_tasks":[{"goal":"...","ktype":"RULE","evidence_needs":["...","..."]}]}\n'
            f"候选类型(只准从中选):{_json.dumps(kts, ensure_ascii=False)}。子任务数 ≤ {self._max_sub_tasks}。"
        )
        user = f"用户问题:{q}" + (f"\n查询意图:{intent}" if intent else "")
        try:
            parsed = self._llm.invoke([SystemMessage(content=guide), HumanMessage(content=user)])
        except Exception as e:
            logs.warn(f"RetrievalPlanner: LLM 分解失败,走默认每类型一任务: {e}")
            return None
        if not isinstance(parsed, dict):
            return None
        raw = parsed.get("sub_tasks") or []
        if not isinstance(raw, list) or not raw:
            return None
        kt_set = set(kts)
        sts: List[SubTask] = []
        for r in raw:
            if not isinstance(r, dict):
                continue
            goal = str(r.get("goal") or "").strip()
            ktype = str(r.get("ktype") or "").strip().upper()
            if ktype not in kt_set:
                # LLM 编造了候选外的类型,跳过该条(不 silently 路由到错误通道)
                continue
            needs = r.get("evidence_needs") or []
            needs = [str(n).strip() for n in needs if str(n).strip()] if isinstance(needs, list) else []
            if not goal:
                goal = q
            sts.append(SubTask(goal=goal, ktype=ktype, evidence_needs=needs))
        return sts or None

    # ---------------- 规则层 ----------------

    def _rule_plan(self, q: str) -> Optional[RetrievalPlan]:
        """返回 RetrievalPlan 或 None（无信号，交给 LLM）。"""
        kw_score = 0
        vec_score = 0
        reasons: List[str] = []

        # --- keyword 信号 ---
        if _CLAUSE_NUM.search(q):
            kw_score += 2
            reasons.append("条款编号")
        if _ARTICLE.search(q):
            kw_score += 2
            reasons.append("第X条/章/节")
        if _PERCENT.search(q):
            kw_score += 1
            reasons.append("百分比参数")
        if _CODE_NUM.search(q):
            kw_score += 1
            reasons.append("数字代码")
        if _IDENT.search(q):
            kw_score += 1
            reasons.append("字母标识符")
        if _REG_DOC_NOUN.search(q):
            kw_score += 1
            reasons.append("文档名词")

        # --- 向量信号 ---
        for w in _VEC_STRONG:
            if w in q:
                vec_score += 2
                reasons.append(f"问句:{w}")
                break  # 强信号只计一次
        for w in _VEC_WEAK:
            if w in q:
                vec_score += 1
                reasons.append(f"谓词:{w}")
                break  # 弱信号只计一次

        # --- 短查询精准查：短 + 无问句词 + 含数字/字母标识 ---
        has_question = any(w in q for w in _QUESTION_WORDS)
        if len(q) <= 12 and not has_question and bool(re.search(r"[A-Za-z0-9]", q)):
            kw_score += 2
            reasons.append("短查询+无问句+含标识")

        # --- 判定 ---
        reasoning = f"rule kw={kw_score} vec={vec_score} [{', '.join(reasons)}]" if reasons else f"rule kw={kw_score} vec={vec_score}"

        if kw_score > 0 and vec_score > 0:
            return self._build("hybrid", reasoning, "rule")
        if kw_score >= 2 and vec_score == 0:
            return self._build("keyword", reasoning, "rule")
        if kw_score > 0 and vec_score == 0:
            # 弱 keyword 信号（如仅一个百分比）也走 keyword 精准查
            return self._build("keyword", reasoning, "rule")
        if vec_score > 0 and kw_score == 0:
            return self._build("vector", reasoning, "rule")

        return None  # 无任何信号

    # ---------------- LLM 层 ----------------

    def _llm_plan(self, q: str) -> Optional[RetrievalPlan]:
        if self._llm is None:
            return None
        try:
            from langchain_core.messages import SystemMessage, HumanMessage
        except Exception:
            return None

        guide = (
            "你是检索策略规划助手，负责为知识库召回选择最优策略。三种模式：\n"
            "- keyword：精确查找条款编号、具体参数数值、专有名词、文件名等（例：'3.2.1条'、'维持担保比例130%'、'科创板交易规则'）\n"
            "- vector：语义理解类问题（例：'如何处理维持担保比例不足'、'设计异常交易测试场景'、'解释融资融券与股票质押的区别'）\n"
            "- hybrid：既有精确标识又有语义理解的复杂业务问题\n"
            "请严格返回一个 JSON 对象：\n"
            '{"mode":"keyword|vector|hybrid","vector_topk":int,"keyword_topk":int,"reasoning":"简短理由"}\n'
            "topK 取值范围 5~40；keyword 模式 keyword_topk 通常 20、vector_topk=0；"
            "vector 模式 vector_topk 通常 10、keyword_topk=0；hybrid 两者都给（如 vector_topk=20,keyword_topk=15）。"
        )
        user = f"用户问题：{q}"
        try:
            parsed = self._llm.invoke([SystemMessage(content=guide), HumanMessage(content=user)])
        except Exception as e:
            logs.warn(f"RetrievalPlanner: LLM 规划失败，回退默认：{e}")
            return None

        if not isinstance(parsed, dict):
            logs.warn(f"RetrievalPlanner: LLM 返回非 dict，parsed_preview={str(parsed)[:200]}")
            return None

        mode = str(parsed.get("mode") or "").strip().lower()
        if mode not in ("vector", "keyword", "hybrid"):
            logs.warn(f"RetrievalPlanner: LLM 返回非法 mode={mode}")
            return None

        v_topk = self._clamp_int(parsed.get("vector_topk"), 0, 40, self._hybrid_vector_topk if mode == "hybrid" else self._vector_topk)
        k_topk = self._clamp_int(parsed.get("keyword_topk"), 0, 40, self._hybrid_keyword_topk if mode == "hybrid" else self._keyword_topk)

        # 按 mode 归一化通道开关（keyword 模式关掉向量，vector 模式关掉关键字）
        vec_enable, keyword_enable = (mode != "keyword"), (mode != "vector")
        if mode == "keyword":
            v_topk = 0
        if mode == "vector":
            k_topk = 0

        reasoning = f"llm: {str(parsed.get('reasoning') or '')[:120]}"
        return RetrievalPlan(
            mode=mode,  # type: ignore
            vector_enable=vec_enable,
            keyword_enable=keyword_enable,
            vector_topk=v_topk,
            keyword_topk=k_topk,
            reasoning=reasoning,
            source="llm",
        )

    # ---------------- 构建/默认 ----------------

    def _build(self, mode: str, reasoning: str, source: str) -> RetrievalPlan:
        if mode == "keyword":
            return RetrievalPlan(mode="keyword", vector_enable=False, keyword_enable=True,
                                 vector_topk=0, keyword_topk=self._keyword_topk,
                                 reasoning=reasoning, source=source)  # type: ignore
        if mode == "vector":
            return RetrievalPlan(mode="vector", vector_enable=True, keyword_enable=False,
                                 vector_topk=self._vector_topk, keyword_topk=0,
                                 reasoning=reasoning, source=source)  # type: ignore
        return RetrievalPlan(mode="hybrid", vector_enable=True, keyword_enable=True,
                             vector_topk=self._hybrid_vector_topk, keyword_topk=self._hybrid_keyword_topk,
                             reasoning=reasoning, source=source)  # type: ignore

    def _default(self, reason: str) -> RetrievalPlan:
        return self._build("hybrid", f"default: {reason}", "default")

    # ---------------- 缓存 ----------------

    def _cache_key(self, q: str) -> str:
        return hashlib.md5(q.encode("utf-8")).hexdigest()

    def _cache_get(self, q: str) -> Optional[Dict[str, Any]]:
        key = self._cache_key(q)
        with self._l1_lock:
            if key in self._l1:
                # 简单 LRU：命中后挪到末尾
                val = self._l1.pop(key)
                self._l1[key] = val
                return val
        if self._redis is not None:
            try:
                raw = self._redis.get(f"rag:plan:{key}")
                if raw:
                    obj = json.loads(raw)
                    with self._l1_lock:
                        if len(self._l1) >= self._l1_max:
                            self._l1.pop(next(iter(self._l1)))
                        self._l1[key] = obj
                    return obj
            except Exception as e:
                logs.warn(f"RetrievalPlanner: Redis 读缓存失败：{e}")
        return None

    def _cache_set(self, q: str, plan: RetrievalPlan) -> None:
        key = self._cache_key(q)
        obj = plan.to_dict()
        with self._l1_lock:
            if len(self._l1) >= self._l1_max:
                self._l1.pop(next(iter(self._l1)))
            self._l1[key] = obj
        if self._redis is not None:
            try:
                self._redis.setex(f"rag:plan:{key}", self._cache_ttl, json.dumps(obj, ensure_ascii=False))
            except Exception as e:
                logs.warn(f"RetrievalPlanner: Redis 写缓存失败：{e}")

    # ---------------- P7-C:检索经验记忆(路由级) ----------------

    def _exp_key(self, domain: Optional[str], q: str) -> str:
        return f"rag:exp:{domain or '_all'}:{hashlib.md5(q.encode('utf-8')).hexdigest()}"

    def _exp_get(self, domain: Optional[str], q: str) -> Optional[Dict[str, Any]]:
        if not self._exp_enabled or self._redis is None:
            return None
        try:
            raw = self._redis.get(self._exp_key(domain, q))
            if raw:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    return obj
        except Exception as e:
            logs.warn(f"RetrievalPlanner: 经验记忆读失败: {e}")
        return None

    def _exp_build(self, exp: Dict[str, Any], q: str) -> Optional[RetrievalPlan]:
        """从经验记忆构造 plan(跳过 LLM 规划/分类)。"""
        try:
            mode = str(exp.get("mode") or "hybrid").lower()
            if mode not in ("vector", "keyword", "hybrid"):
                mode = "hybrid"
            v_topk = int(exp.get("vector_topk") or 0)
            k_topk = int(exp.get("keyword_topk") or self._keyword_topk)
            kts = [str(t) for t in (exp.get("knowledge_types") or []) if str(t).strip()]
            return RetrievalPlan(
                mode=mode,  # type: ignore
                vector_enable=(mode != "keyword"),
                keyword_enable=(mode != "vector"),
                vector_topk=v_topk,
                keyword_topk=k_topk,
                reasoning=f"exp: score={exp.get('score')} reuse route",
                source="cache",  # type: ignore  (复用 cache 枚举语义;trace 区分靠 reasoning)
                knowledge_types=kts,
                intent=str(exp.get("intent") or ""),
                routed=bool(kts),
                from_exp=True,
            )
        except Exception as e:
            logs.warn(f"RetrievalPlanner: 经验记忆构造 plan 失败,走常规规划: {e}")
            return None

    def remember_experience(
        self,
        query: str,
        domain: Optional[str],
        knowledge_types: List[str],
        plan: RetrievalPlan,
        sub_tasks: Optional[List[Any]] = None,
        score: float = 0.0,
    ) -> None:
        """闭环成功后记录路由经验(score ≥ exp_min_score 才入库)。只存路由,不存答案。"""
        if not self._exp_enabled or self._redis is None:
            return
        try:
            if float(score) < self._exp_min_score:
                return
            q = (query or "").strip()
            if not q:
                return
            payload = {
                "knowledge_types": [str(t) for t in (knowledge_types or []) if str(t).strip()],
                "mode": plan.mode,
                "vector_topk": plan.vector_topk,
                "keyword_topk": plan.keyword_topk,
                "intent": plan.intent or "",
                "score": float(score),
                "subtask_count": len(sub_tasks or []) or 1,
            }
            self._redis.setex(self._exp_key(domain, q), self._exp_ttl,
                              json.dumps(payload, ensure_ascii=False))
        except Exception as e:
            logs.warn(f"RetrievalPlanner: 经验记忆写失败: {e}")

    def invalidate_experience(self, domain: Optional[str] = None) -> int:
        """失效经验记忆。domain 指定 → 清该域;None → 清全部。ingest 后调用,防陈旧路由。

        粗粒度整域失效:规则文件重灌无法精准定位受影响查询,故整域清空(保守)。
        返回删除键数。
        """
        if self._redis is None:
            return 0
        pattern = f"rag:exp:{domain or '*'}:*" if domain else "rag:exp:*"
        deleted = 0
        try:
            # scan 防大 keyset 阻塞
            keys = []
            for k in self._redis.scan_iter(match=pattern, count=500):
                keys.append(k)
                if len(keys) >= 500:
                    if keys:
                        deleted += int(self._redis.delete(*keys))
                    keys = []
            if keys:
                deleted += int(self._redis.delete(*keys))
            logs.info(f"RetrievalPlanner: 经验记忆失效 domain={domain or 'ALL'} deleted={deleted}")
        except Exception as e:
            logs.warn(f"RetrievalPlanner: 经验记忆失效失败: {e}")
        return deleted

    def invalidate_experience_query(self, domain: Optional[str], q: str) -> bool:
        """失效单条 query 的经验记忆(失效守卫:经验路由 0 kept 时由 orchestrator 调用)。

        精准删除 rag:exp:{domain}:{md5(q)} + 该 query 的 plan 缓存(L1 + Redis),下次同查询
        回到自分类(规则+LLM),不再走陈旧经验。与整域 invalidate_experience 互补:后者入库时
        粗粒度清域,前者运行时按 query 细粒度清坏经验。返回是否删到经验键。
        """
        if not self._exp_enabled or self._redis is None:
            return False
        qq = (q or "").strip()
        if not qq:
            return False
        try:
            exp_key = self._exp_key(domain, qq)
            plan_key = f"rag:plan:{self._cache_key(qq)}"
            deleted = int(self._redis.delete(exp_key, plan_key))
            # L1 进程内 plan 缓存同步清(gunicorn 多 worker 各自持有,仅清本进程)
            with self._l1_lock:
                self._l1.pop(self._cache_key(qq), None)
            if deleted:
                logs.info(f"RetrievalPlanner: 经验单条失效 domain={domain} q={qq!r} deleted={deleted}")
            return deleted > 0
        except Exception as e:
            logs.warn(f"RetrievalPlanner: 经验单条失效失败: {e}")
            return False

    # ---------------- 工具 ----------------

    @staticmethod
    def _clamp_int(v: Any, lo: int, hi: int, default: int) -> int:
        try:
            x = int(v)
        except Exception:
            return default
        if x < lo:
            return lo
        if x > hi:
            return hi
        return x