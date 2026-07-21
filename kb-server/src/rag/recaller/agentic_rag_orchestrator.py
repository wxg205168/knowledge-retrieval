# -*- coding: utf-8 -*-
"""
Agentic RAG Orchestrator
========================

把 RetrievalPlanner + 现有召回/过滤/补全能力组装成一条闭环：

    Planner 规划
        ↓
    多通道召回（vector / keyword / hybrid，按 plan）
        ↓
    轻量预筛（rank/分数截断，不引入 reranker）
        ↓
    LLM 评估（复用 LLMFilter 做相关性判定 → kept）
        ↓
    kept 够用？──否──→ QueryRewriter 改写 → 重新规划 → 再召回（最多 max_retry 次）
        │是
        ↓
    装配（chunk 平滑补召 + 表格补全 + 连续段合并，复用 AgenticRecaller 既有逻辑）

返回 List[dict]（{filename, chunk_ids, content}），与 legacy `/plugin/rag/recall` 输出同构。

设计要点：
- 不引入 reranker：用"廉价预筛（top-N 截断）+ LLM 精判（LLMFilter）"替代粗排。
- max_retry 默认 1（共两轮检索），避免延迟爆炸；可配置。
- 全程容错：任一环失败 → 降级，返回当前最佳结果，不抛异常。
- 复用而非重写：召回走 KBRecaller，RRF/补全/表格修复走 AgenticRecaller 既有方法。
"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from commons import logs
from commons.confs import Configer

try:
    from redis import Redis
    _REDIS_OK = True
except Exception:
    Redis = None  # type: ignore
    _REDIS_OK = False


def _connect_redis(conf: Configer) -> Any:
    """从 $.redis 初始化连接；失败/未装则返回 None。供 orchestrator 实例与 fetch_trace 共用。"""
    if not _REDIS_OK:
        return None
    try:
        rconf = conf.find_first_value("$.redis") or {}
        return Redis(
            host=rconf.get("host", "localhost"),
            port=int(rconf.get("port", 6379)),
            db=int(rconf.get("db", 0)),
            decode_responses=True,
        )
    except Exception as e:
        logs.warn(f"[orchestrator] Redis 初始化失败，trace 仅保留内存：{e}")
        return None

from rag.search.direct_executor import DirectExecutor
from rag.search.models import Filters
from .retrieval_planner import RetrievalPlan, RetrievalPlanner
from .kb_recaller import KBRecaller
from .agentic_recaller import AgenticRecaller
from .loop_types import RetrievalHints
from .evidence_evaluator import EvidenceEvaluator, EvidenceVerdict
from .query_optimizer import QueryOptimizer
from .loop_engineer import LoopController


@dataclass
class OrchestratorTrace:
    """链路 trace（阶段3 会接到 Redis/HTTP，当前先结构化打印）。"""
    query: str = ""
    plan_history: List[Dict[str, Any]] = field(default_factory=list)
    rounds: List[Dict[str, Any]] = field(default_factory=list)
    final_count: int = 0
    elapsed_ms: int = 0
    # 各阶段累计耗时（ms）：plan/retrieve/evaluate/rewrite/assemble
    stages: Dict[str, int] = field(default_factory=dict)
    # Phase 1:知识类型路由（来自 plan，透传到 trace 供观测）
    knowledge_types: List[str] = field(default_factory=list)
    intent: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "query": self.query,
            "plan_history": self.plan_history,
            "rounds": self.rounds,
            "final_count": self.final_count,
            "elapsed_ms": self.elapsed_ms,
            "stages": self.stages,
            "knowledge_types": self.knowledge_types,
            "intent": self.intent,
        }


class AgenticRAGOrchestrator:
    """Agentic RAG 闭环编排器。"""

    def __init__(self, conf: Optional[Configer] = None, config_key: str = "agentic_rag.orchestrator",
                 trace_id: str = ""):
        self._conf = conf or Configer()
        cfg: Dict[str, Any] = self._conf.find_first_value(f"$.{config_key}") or {}
        self._max_retry = int(cfg.get("max_retry", 1))
        self._max_candidates = int(cfg.get("max_candidates", 40))
        self._smoothing_threshold = float(cfg.get("smoothing_threshold", 3))
        # Phase 3:RULE 召回条数上限(条款号直达 / 章内 BM25 共用)
        self._rule_top_k = int((self._conf.find_first_value("$.agentic_rag.rule") or {}).get("recall_top_k", 20))
        # Phase 4:四类结构化知识(TESTCASE/API/MAPPING/QA)PG 召回条数上限,按类型独立。
        # 与 RULE 同理:结构化召回是唯一通道,不能依赖 plan.keyword_topk(mode=vector 时为 0)。
        # recall_top_k=fallback;{type}_top_k=该类型上限(testcase 全表放宽,api/mapping/qa 100)。
        _struct = self._conf.find_first_value("$.agentic_rag.structured") or {}
        self._structured_top_k = int(_struct.get("recall_top_k", 60))  # fallback
        self._structured_top_k_by_type = {
            "TESTCASE": int(_struct.get("testcase_top_k", self._structured_top_k)),
            "API":      int(_struct.get("api_top_k", self._structured_top_k)),
            "MAPPING":  int(_struct.get("mapping_top_k", self._structured_top_k)),
            "QA":       int(_struct.get("qa_top_k", self._structured_top_k)),
        }
        self._list_top_k = int(_struct.get("list_top_k", 5000))  # 列举型短路全表上限
        # Phase 5:cross-encoder rerank 总开关。关掉则 recall_by_es 传 rerank=False,降级纯 BM25。
        self._rerank_enabled = bool(cfg.get("rerank_enabled", True))
        # trace 持久化（Redis，可选）；关闭或无 Redis 时仅保留内存 _last_trace
        self._trace_enabled = bool(cfg.get("trace_enabled", True))
        self._trace_ttl = int(cfg.get("trace_ttl", 24 * 3600))
        self._redis = _connect_redis(self._conf) if self._trace_enabled else None
        # 预注入 trace_id（供 /answer 提前下发给前端逐轮实时）；为空则在首次 _save_trace 时生成
        self._last_trace_id = (trace_id or "").strip()

        self._planner = RetrievalPlanner(self._conf)
        self._kb = KBRecaller(self._conf)
        # Phase 6:Loop Engineer(检索反馈闭环)。enabled=false 时退化为单轮。
        self._loop = LoopController(self, self._conf)
        # 复用 AgenticRecaller 的 RRF 融合 / chunk 补全 / 表格修复等既有方法
        self._agentic = AgenticRecaller(self._conf)
        self._direct_executor = DirectExecutor(self._conf) if self._conf else None

    # ---------------- public API ----------------

    def run(
        self,
        query: str,
        domain: str,
        level: str = "qa",
        filters: Optional[Filters] = None,
        top_k: int = 10,
        threshold: float = 0.6,
        knowledge_types: Optional[List[str]] = None,
        intent: Optional[str] = None,
        on_trace: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> List[Dict[str, Any]]:
        """运行 Agentic RAG 闭环，返回装配后的结果列表。

        knowledge_types/intent（可选）:由上游 QueryReformulator 顺带分类得到,
        透传给 planner 做检索路由。未传则 planner 自分类。

        on_trace（可选）:每个阶段（规划后/每轮后/装配后）回调一次，参数为当前 trace 快照 dict，
        供上层向 answer stream 推 trace 事件，实现逐轮实时。
        """
        t0 = time.time()
        trace = OrchestratorTrace(query=query)
        q = (query or "").strip()
        if not q:
            return []

        # 预注入 trace_id 时先 publish 空骨架，使前端能立即凭 trace_id 轮到该域占位
        if self._last_trace_id:
            self._emit_trace(trace, on_trace)

        # 各阶段累计耗时
        plan_ms_total = 0
        retrieve_ms_total = 0
        evaluate_ms_total = 0
        rewrite_ms_total = 0

        ts = time.time()
        plan = self._planner.plan(q, filters, knowledge_types=knowledge_types, intent=intent, domain=domain)
        plan_ms = int((time.time() - ts) * 1000)
        plan_ms_total += plan_ms
        plan_dict = plan.to_dict()
        plan_dict["ms"] = plan_ms
        trace.plan_history.append(plan_dict)
        # 透传知识类型到 trace（路由观测）
        if plan.knowledge_types:
            trace.knowledge_types = list(plan.knowledge_types)
        if plan.intent:
            trace.intent = plan.intent
        # 规划完成：下发首帧（含 plan_history）
        self._emit_trace(trace, on_trace)
        logs.info(f"[orchestrator] start query={q!r} ktypes={plan.knowledge_types} intent={plan.intent!r} plan=mode:{plan.mode} v:{plan.vector_enable}/{plan.vector_topk} k:{plan.keyword_enable}/{plan.keyword_topk} src:{plan.source} from_exp:{plan.from_exp}")
        # from_exp:本 plan 来自经验记忆复用(非本次自分类),供失效守卫判定。
        used_exp_route = plan.from_exp

        # Phase 6(Loop Engineer):检索反馈闭环——委托 LoopController 做多轮
        # retrieve→evaluate(score+missing_dims)→optimize(类型化改写+hints)→动态停判。
        # 跨轮 kept_by_id 累计在 LoopController 内部(跨轮不丢,行为同 Phase 4 后)。
        # enabled=false → LoopController 退化为单轮(等价 max_retry=0)。
        last_kept, plan, loop_stats, routed_ktypes, sub_tasks = self._run_loop_phase(
            q, plan, domain, level, filters, threshold, knowledge_types, intent, trace, on_trace,
        )

        # 失效守卫(P7-C 补强):经验记忆路由复用却 0 kept → 该经验已陈旧/错误,
        # 失效该 query 的经验 + plan 缓存,并同次用自分类(skip_cache)重跑一遍,取更优结果。
        # 不修则该 query 会被坏经验锁死 30 天,期间自分类(可能正确)被完全旁路,每次静默 no_evidence。
        # 仅当未显式传 knowledge_types 时触发(显式传则 used_exp_route 必为 False,经验不介入)。
        if used_exp_route and len(last_kept) == 0:
            logs.warn(f"[orchestrator] 经验路由 0 kept,失效经验并自分类重跑 query={q!r} exp_ktypes={routed_ktypes}")
            self._planner.invalidate_experience_query(domain, q)
            ts = time.time()
            fresh_plan = self._planner.plan(
                q, filters, knowledge_types=knowledge_types, intent=intent, domain=domain, skip_cache=True,
            )
            plan_ms2 = int((time.time() - ts) * 1000)
            plan_ms_total += plan_ms2
            fp_dict = fresh_plan.to_dict()
            fp_dict["ms"] = plan_ms2
            fp_dict["retry"] = "exp_failed_fresh_classify"
            trace.plan_history.append(fp_dict)
            if fresh_plan.knowledge_types:
                trace.knowledge_types = list(fresh_plan.knowledge_types)
            self._emit_trace(trace, on_trace)
            logs.info(f"[orchestrator] fresh classify query={q!r} ktypes={fresh_plan.knowledge_types}")
            last_kept2, plan2, loop_stats2, routed_ktypes2, _st2 = self._run_loop_phase(
                q, fresh_plan, domain, level, filters, threshold, knowledge_types, intent, trace, on_trace,
            )
            # 取 kept 更多的那次;并列取 final_score 更高者。两遍都空则保持空(等价原 no_evidence)。
            def _better(a_kept, a_stats, b_kept, b_stats) -> bool:
                la, lb = len(a_kept), len(b_kept)
                if la != lb:
                    return la > lb
                sa = float(a_stats.final_score) if a_stats else 0.0
                sb = float(b_stats.final_score) if b_stats else 0.0
                return sa >= sb
            if _better(last_kept2, loop_stats2, last_kept, loop_stats):
                last_kept, plan, loop_stats = last_kept2, plan2, loop_stats2
                routed_ktypes, sub_tasks = routed_ktypes2, _st2
                logs.info(
                    f"[orchestrator] 自分类重跑胜出 kept={len(last_kept)} "
                    f"score={loop_stats.final_score if loop_stats else 0}"
                )
            else:
                logs.info(
                    f"[orchestrator] 自分类重跑未更优,保留经验遍历 kept={len(last_kept)}"
                )

        # stages 合并 + 经验记忆写入(用获胜 pass 的数据)
        if loop_stats is not None:
            # 把 Loop 阶段累计耗时回填到 trace.stages
            for k, v in (loop_stats.stages or {}).items():
                trace.stages[k] = trace.stages.get(k, 0) + v
            trace.stages["loop_iterations"] = loop_stats.iterations
            trace.stages["loop_final_score"] = int(loop_stats.final_score)
            trace.stages["loop_llm_calls"] = loop_stats.llm_calls
            logs.info(
                f"[orchestrator] loop done iterations={loop_stats.iterations} "
                f"final_score={loop_stats.final_score} kept={loop_stats.kept_count} "
                f"stop={loop_stats.stop_reason}"
            )
            # P7-C:闭环成功 → 记录路由经验(下次同/相似查询跳过 LLM 规划,走推荐路由)。
            # 只存路由不存答案;remember_experience 内部按 exp_min_score 过滤,低分不入库。
            # 失效守卫重跑胜出后,这里写入的是【正确】路由(覆盖被删的坏经验)。
            try:
                self._planner.remember_experience(
                    q, domain, routed_ktypes, plan, sub_tasks, float(loop_stats.final_score),
                )
            except Exception as ee:
                logs.warn(f"[orchestrator] 经验记忆写入失败(忽略): {ee}")

        # Phase 9a:KG-lite 图扩展——识别 query 实体,沿 kg_edge 拉 1-2 跳跨类型邻居
        # 作 score=0.1 上下文补充并入 last_kept(零 LLM,失败非阻塞)。装配时排直接命中之后。
        # routed_type:本查询路由到的单一结构化类型;TESTCASE 时 _graph_expand 仅补同类型邻居
        # (见 _graph_expand 说明),避免业务图把 RULE 混进纯用例结果顶掉用例直出分支。
        last_kept = self._graph_expand(last_kept, q, domain,
                                       routed_type=self._priority_type(routed_ktypes))

        # 6. 装配
        ts = time.time()
        # Phase 4:结构化知识(RULE/TESTCASE/API/MAPPING/QA)走专用装配——
        # 每条 kept 已是原子(条款/用例行/字段/问答对),不做平滑补召/连续段合并。
        # _assemble 依赖 _extract_chunk_id 解析 `doc:xxx:idx` 数字索引,结构化 id 形如
        # `doc:xxx:rule:3.1.5` / `qa:xxx` / `tc:xxx` 会被解析失败而丢弃,故必须短路。
        # P7-B:多子任务召回的 kept 可能混多种 source_type → 按 source_type 分组装配再拼接,
        # 不能再按单一 prio 类型一刀切(否则非 prio 类型项被错误装配)。
        distinct_types = {str(it.get("source_type") or "") for it in last_kept if it.get("source_type")}
        if len(distinct_types) > 1:
            assembled = self._assemble_mixed(last_kept, domain, level)
            prio = ""
        else:
            if plan.routed and plan.knowledge_types:
                prio = self._priority_type(plan.knowledge_types)
            else:
                prio = ""
            if prio == "RULE":
                assembled = self._assemble_rule(last_kept, domain)
            elif prio in ("TESTCASE", "API", "MAPPING", "QA"):
                assembled = self._assemble_structured(last_kept, prio)
            else:
                assembled = self._assemble(last_kept, domain, level)
        # Phase 1:给装配结果打 source_id/source_type(citation 用)。
        # _assemble 走补召分支时会重建 item 丢掉召回阶段打的 source_type,这里按 plan 兜底回填。
        # 仅当 routed 时才标 source_type;Phase 4 起自分类也路由,故也回填。
        routed_type = prio if (plan.routed and plan.knowledge_types) else ""
        for it in assembled:
            # _assemble_rule 已打好 source_id(=clause_no)/source_type/chapter_path,
            # 这里仅对未打好的(_assemble 出口)兜底回填。
            if it.get("source_id"):
                continue
            cid = ""
            cids = it.get("chunk_ids")
            if isinstance(cids, list) and cids:
                cid = str(cids[0])
            it["source_id"] = cid or str(it.get("id") or "")
            it["source_type"] = str(it.get("source_type") or routed_type or "")
        assemble_ms = int((time.time() - ts) * 1000)
        trace.final_count = len(assembled)
        trace.elapsed_ms = int((time.time() - t0) * 1000)
        # trace.stages:LoopController 已写入 retrieve_ms/evaluate_ms/optimize_ms/plan_ms
        # + loop_iterations/loop_final_score/loop_llm_calls;此处补 plan_ms(首轮)与 assemble_ms。
        trace.stages["plan_ms"] = trace.stages.get("plan_ms", 0) + plan_ms_total
        trace.stages["assemble_ms"] = assemble_ms
        logs.info(f"[orchestrator] done final={len(assembled)} elapsed={trace.elapsed_ms}ms rounds={len(trace.rounds)} stages={trace.stages}")
        self._last_trace = trace
        # 装配完成：下发终态 trace 并落 Redis（复用预注入 trace_id 或生成新 id）
        self._save_trace(trace)
        if on_trace:
            try:
                on_trace(trace.to_dict())
            except Exception as e:
                logs.warn(f"[orchestrator] on_trace 终态回调失败: {e}")
        return assembled

    def last_trace(self) -> Optional[OrchestratorTrace]:
        return getattr(self, "_last_trace", None)

    def last_trace_id(self) -> str:
        """最近一次 run 的 trace_id；未持久化（trace 关闭/Redis 缺失）时为空串。"""
        return getattr(self, "_last_trace_id", "")

    # ---------------- trace 持久化 ----------------

    def _save_trace(self, trace: OrchestratorTrace) -> str:
        """把 trace 覆盖写入 Redis（前缀 rag:trace:），返回 trace_id；失败/未启用返回空串。

        复用 self._last_trace_id（预注入或上一次写入的 id），为空则生成新 id。
        每次调用都 setex 覆盖，使 fetch_trace 能读到检索过程中的中途快照（逐轮实时）。
        """
        if not self._trace_enabled or self._redis is None:
            return ""
        try:
            if not self._last_trace_id:
                self._last_trace_id = uuid.uuid4().hex[:12]
            self._redis.setex(
                f"rag:trace:{self._last_trace_id}",
                self._trace_ttl,
                json.dumps(trace.to_dict(), ensure_ascii=False),
            )
            return self._last_trace_id
        except Exception as e:
            logs.warn(f"[orchestrator] save trace 失败：{e}")
            return ""

    def _emit_trace(self, trace: OrchestratorTrace,
                    on_trace: Optional[Callable[[Dict[str, Any]], None]] = None) -> None:
        """落 Redis + 触发 on_trace 回调，向 answer stream 推当前 trace 快照。"""
        self._save_trace(trace)
        if on_trace:
            try:
                on_trace(trace.to_dict())
            except Exception as e:
                logs.warn(f"[orchestrator] on_trace 回调失败: {e}")

    @classmethod
    def fetch_trace(cls, trace_id: str, conf: Optional[Configer] = None) -> Optional[Dict[str, Any]]:
        """按 trace_id 从 Redis 取链路 trace；不存在/Redis 缺失返回 None。"""
        if not trace_id:
            return None
        r = _connect_redis(conf or Configer())
        if r is None:
            return None
        try:
            raw = r.get(f"rag:trace:{trace_id}")
            if raw:
                return json.loads(raw)
        except Exception as e:
            logs.warn(f"[orchestrator] fetch trace 失败：{e}")
        return None

    # ---------------- 内部：单遍检索闭环 ----------------

    def _run_loop_phase(
        self,
        q: str,
        plan: RetrievalPlan,
        domain: str,
        level: str,
        filters: Optional[Filters],
        threshold: float,
        knowledge_types: Optional[List[str]],
        intent: Optional[str],
        trace: "OrchestratorTrace",
        on_trace: Optional[Callable[[Dict[str, Any]], None]],
    ) -> tuple:
        """单遍检索闭环:decompose → LoopController.run_loop。

        不做 stages 合并 / 经验写入(由 run() 统一处理,避免重跑场景重复写)。
        返回 (last_kept, plan, loop_stats, routed_ktypes, sub_tasks)。
        - plan:可能被 run_loop 内部多轮 re-plan 更新,返回最终 plan。
        - routed_ktypes:本遍实际路由的知识类型(plan.knowledge_types 优先,入参兜底)。
        - loop_stats:LoopController 异常时返回 None,last_kept 返回 []。
        """
        routed_ktypes = list(plan.knowledge_types or knowledge_types or [])
        try:
            sub_tasks = self._planner.decompose(q, plan.knowledge_types, plan.intent)
        except Exception as e:
            logs.warn(f"[orchestrator] decompose 失败,降级单通道: {e}")
            sub_tasks = None
        try:
            last_kept, plan, loop_stats = self._loop.run_loop(
                q, plan, domain, level, filters, threshold,
                routed_ktypes, intent, trace, sub_tasks=sub_tasks,
                on_round=(lambda _tr: self._emit_trace(trace, on_trace)) if on_trace else None,
            )
        except Exception as e:
            logs.exception(f"[orchestrator] LoopController 异常,退化为空结果: {e}", e)
            last_kept, loop_stats = [], None
        return last_kept, plan, loop_stats, routed_ktypes, sub_tasks

    # ---------------- 内部：召回 ----------------

    def _top_k_for(self, ktype: str) -> int:
        """按知识类型取结构化召回上限(per-type),未知类型回退 _structured_top_k。"""
        return self._structured_top_k_by_type.get(str(ktype or "").upper(), self._structured_top_k)

    def _retrieve(
        self,
        plan: RetrievalPlan,
        queries: List[str],
        domain: str,
        level: str,
        filters: Optional[Filters],
        threshold: float,
        hints: Optional["RetrievalHints"] = None,
    ) -> tuple:
        """召回并返回 (合并后候选列表, 向量通道条数, 关键词通道条数)。

        Phase 1 路由分派:
        - plan.knowledge_types 非空(新链路):按类型映射 level,全部走 ES 关键词通道
          (Phase 4 起各类才换各自后端)。多类型并行召回后 RRF 合并。向量通道不触发。
        - plan.knowledge_types 空(旧链路/未传):保留原 vector+keyword 双通道行为,不退化。

        hints(阶段 C/D):RetrievalHints 透传给 recall_*(TESTCASE AND 收紧 / RULE 章节扩展 /
        API 同报文+错误码)。非路由类型忽略。
        """
        if not queries:
            return [], 0, 0
        workers = max(1, min(5, len(queries)))
        vec_results: List[Dict[str, Any]] = []
        es_results: List[Dict[str, Any]] = []

        # ---- 新链路:按 knowledge_type 路由(Phase 4 起:四类全默认路由) ----
        if plan.routed and plan.knowledge_types:
            # Phase 4:四类结构化知识各走专用后端(RULE→rule_store,QA→PG exact+ES 兜底,
            # TESTCASE/API/MAPPING→PG 精确/LIKE)。多类型命中按优先级取一个后端:
            # QA > RULE > TESTCASE > API > MAPPING;未知类型回退通用 ES chunk。
            kt = self._priority_type(plan.knowledge_types)

            if kt == "RULE":
                try:
                    es_results = self._kb.recall_rule(
                        queries, domain=domain, top_k=self._rule_top_k,
                        filters=filters, max_workers=workers,
                        hints=hints,
                    )
                except Exception as e:
                    logs.warn(f"[orchestrator] RULE recall_rule failed: {e}")
                    es_results = []
                for it in es_results:
                    if not it.get("source_type"):
                        it["source_type"] = "RULE"
                # Phase 9b:业务图谱 KG-first 前置候选(高分)与 BM25 并集去重(同 id 取 KG-first)。
                # 失败/无业务命中返回 [],自然回退纯 BM25。
                kg_first = self._business_recall_first(queries, domain, self._rule_top_k)
                if kg_first:
                    seen: set = set()
                    merged: List[Dict[str, Any]] = []
                    for it in kg_first:
                        iid = str(it.get("id") or "")
                        if iid and iid in seen:
                            continue
                        if iid:
                            seen.add(iid)
                        merged.append(it)
                    for it in es_results:
                        iid = str(it.get("id") or "")
                        if iid and iid in seen:
                            continue
                        if iid:
                            seen.add(iid)
                        merged.append(it)
                    logs.info(f"[orchestrator] RULE KG-first merge: kg={len(kg_first)} "
                              f"bm25={len(es_results)} merged={len(merged)}")
                    es_results = merged
                return es_results, 0, len(es_results)

            if kt == "QA":
                try:
                    es_results = self._kb.recall_qa(
                        queries, domain=domain, top_k=self._top_k_for("QA"), filters=filters,
                        hints=hints,
                    )
                except Exception as e:
                    logs.warn(f"[orchestrator] QA recall_qa failed: {e}")
                    es_results = []
                for it in es_results:
                    if not it.get("source_type"):
                        it["source_type"] = "QA"
                return es_results, 0, len(es_results)

            if kt == "TESTCASE":
                try:
                    es_results = self._kb.recall_testcase(
                        queries, domain=domain, top_k=self._top_k_for("TESTCASE"), filters=filters,
                        hints=hints,
                    )
                except Exception as e:
                    logs.warn(f"[orchestrator] TESTCASE recall_testcase failed: {e}")
                    es_results = []
                for it in es_results:
                    if not it.get("source_type"):
                        it["source_type"] = "TESTCASE"
                # Phase 9b:业务图谱 KG-first 前置候选(高分)与 recall_testcase 并集去重(同 id 取 KG-first)。
                # 失败/无业务命中返回 [],自然回退纯 recall_testcase。
                kg_first = self._business_recall_first_testcase(queries, domain, self._top_k_for("TESTCASE"))
                if kg_first:
                    seen: set = set()
                    merged: List[Dict[str, Any]] = []
                    for it in kg_first:
                        iid = str(it.get("id") or "")
                        if iid and iid in seen:
                            continue
                        if iid:
                            seen.add(iid)
                        merged.append(it)
                    for it in es_results:
                        iid = str(it.get("id") or "")
                        if iid and iid in seen:
                            continue
                        if iid:
                            seen.add(iid)
                        merged.append(it)
                    logs.info(f"[orchestrator] TESTCASE KG-first merge: kg={len(kg_first)} "
                              f"sub+llm={len(es_results)} merged={len(merged)}")
                    es_results = merged
                return es_results, 0, len(es_results)

            if kt == "API":
                try:
                    es_results = self._kb.recall_interface(
                        queries, domain=domain, top_k=self._top_k_for("API"), filters=filters,
                        hints=hints,
                    )
                except Exception as e:
                    logs.warn(f"[orchestrator] API recall_interface failed: {e}")
                    es_results = []
                for it in es_results:
                    if not it.get("source_type"):
                        it["source_type"] = "API"
                # Phase A:业务图谱 KG-first 前置候选(高分)与 BM25 并集去重(同 id 取 KG-first)。
                # 失败/无业务命中返回 [],自然回退纯 BM25。
                kg_first = self._business_recall_first_api(queries, domain, self._top_k_for("API"))
                if kg_first:
                    seen: set = set()
                    merged: List[Dict[str, Any]] = []
                    for it in kg_first:
                        iid = str(it.get("id") or "")
                        if iid and iid in seen:
                            continue
                        if iid:
                            seen.add(iid)
                        merged.append(it)
                    for it in es_results:
                        iid = str(it.get("id") or "")
                        if iid and iid in seen:
                            continue
                        if iid:
                            seen.add(iid)
                        merged.append(it)
                    logs.info(f"[orchestrator] API KG-first merge: kg={len(kg_first)} "
                              f"bm25={len(es_results)} merged={len(merged)}")
                    es_results = merged
                return es_results, 0, len(es_results)

            if kt == "MAPPING":
                try:
                    es_results = self._kb.recall_mapping(
                        queries, domain=domain, top_k=self._top_k_for("MAPPING"), filters=filters,
                        hints=hints,
                    )
                except Exception as e:
                    logs.warn(f"[orchestrator] MAPPING recall_mapping failed: {e}")
                    es_results = []
                for it in es_results:
                    if not it.get("source_type"):
                        it["source_type"] = "MAPPING"
                return es_results, 0, len(es_results)

            # 未知/未实现类型:回退通用 ES chunk(降级,接口仍通)。
            routed_level = self._level_for_types(plan.knowledge_types, level)
            try:
                es_results = self._kb.recall_by_es(
                    queries, domain=domain, level=routed_level,
                    es_top_k=plan.keyword_topk, filters=filters, max_workers=workers,
                    rerank=self._rerank_enabled,
                )
            except Exception as e:
                logs.warn(f"[orchestrator] routed ES recall failed (types={plan.knowledge_types}): {e}")
            # 给召回结果打 source_type 标签(供下游 citation 透传);Phase 1 全部来自 ES
            for it in es_results:
                it["source_type"] = plan.knowledge_types[0] if plan.knowledge_types else ""
            return es_results, 0, len(es_results)

        # ---- 旧链路:ES-only(Phase 5 去向量,默认链路掉向量通道)
        # 向量语义召回能力由 recall_by_es 内部 cross-encoder rerank 补(查询时编码,
        # 不落库,符合「向量技术可用但不存储」)。原 vector+keyword hybrid 双通道已收口为
        # ES BM25+rerank 单通道:plan.mode=vector/keyword/hybrid 均走 ES,topk 取 keyword_topk。
        if plan.keyword_enable and plan.keyword_topk > 0:
            try:
                es_results = self._kb.recall_by_es(
                    queries, domain=domain, level=level,
                    es_top_k=plan.keyword_topk, filters=filters, max_workers=workers,
                    rerank=self._rerank_enabled,
                )
            except Exception as e:
                logs.warn(f"[orchestrator] ES recall failed: {e}")
        return es_results, 0, len(es_results)

    @staticmethod
    def _priority_type(knowledge_types: List[str]) -> str:
        """Phase 4:多类型命中时按优先级取一个后端。优先级 QA > RULE > TESTCASE > API > MAPPING。
        未知类型返回空串(由调用方回退通用 ES chunk)。
        """
        order = ["QA", "RULE", "TESTCASE", "API", "MAPPING"]
        for t in order:
            if t in knowledge_types:
                return t
        return ""

    @staticmethod
    def _level_for_types(knowledge_types: List[str], fallback_level: str) -> str:
        """Phase 1:按知识类型把检索 level 映射到现有 ES 三级索引。

        - QA → qa (语义问答对索引)
        - RULE → chunk (规则文档章节级;Phase 3 接 PageIndex 后改)
        - TESTCASE/API/MAPPING → chunk (Phase 1 暂走 chunk 兜底,Phase 4 换 PG)
        映射失败/未知类型回退 fallback_level。
        """
        from .knowledge_type import KnowledgeType
        # 多类型:取优先级最高的(QA > RULE > 其余)
        for t in (KnowledgeType.QA, KnowledgeType.RULE):
            if t in knowledge_types:
                return "qa" if t == KnowledgeType.QA else "chunk"
        return "chunk"

    # ---------------- 内部：轻量预筛（替代 reranker） ----------------

    def _pretrim(self, candidates: List[Dict[str, Any]], max_candidates: int) -> List[Dict[str, Any]]:
        """候选已按 RRF rank / 分数排序，直接截断到 max_candidates，控制 LLM 输入规模。"""
        if not candidates:
            return []
        if max_candidates and len(candidates) > max_candidates:
            return candidates[:max_candidates]
        return candidates

    # ---------------- Phase 9a:KG-lite 图扩展(零 LLM) ----------------

    @staticmethod
    def _rule_descend_clauses(ess, node_ref: str, max_clauses: int = 10, max_depth: int = 4) -> List[Dict[str, Any]]:
        """从章/节节点沿 parent_id 下钻到条款(chapter→section→clause 多级),收集
        node_type=clause 的 ES hit(含 text 正文)。BFS,上限 max_clauses 条防过度扩展。
        Phase 8 文档树 parent_id 是确定性边,零 LLM。失败/无树字段返回 []。
        """
        if not node_ref:
            return []
        collected: List[Dict[str, Any]] = []
        visited: set = set()
        frontier = [node_ref]
        for _depth in range(max_depth):
            if not frontier or len(collected) >= max_clauses:
                break
            nxt: List[str] = []
            for pid in frontier:
                if pid in visited:
                    continue
                visited.add(pid)
                try:
                    body = {"query": {"term": {"parent_id": pid}}, "size": max_clauses * 2}
                    resp = ess.client.search(index=ess.im.rule_idx, body=body)
                    hits = (resp or {}).get("hits", {}).get("hits", []) or []
                except Exception:
                    hits = []
                for h in hits:
                    src = h.get("_source", {}) or {}
                    nt = str(src.get("node_type") or "clause")
                    if nt == "clause":
                        if len(collected) < max_clauses:
                            collected.append(h)
                    else:
                        # section/chapter 子节点:继续下钻
                        nid = str(src.get("node_id") or src.get("clause_id") or h.get("_id") or "")
                        if nid:
                            nxt.append(nid)
            frontier = nxt
        return collected

    def _business_recall_first(self, queries: List[str], domain: str, top_k: int) -> List[Dict[str, Any]]:
        """Phase 9b:业务图谱 KG-first 前置召回(零 LLM,非阻塞)。

        在 RULE BM25 召回之前/同时,先用 query 在 BUSINESS 节点上做实体链接(只链业务节点,
        减少结构实体噪声),沿 covers/business-business 边无向遍历 1-2 跳,收集命中业务覆盖的
        条款 id(+ 关联业务覆盖的条款 id),批量从 ES rule_store 回取,返回与 recall_rule 同
        形态 dict,打高分(默认 2.0)作高优先候选,供 _retrieve RULE 分支与 BM25 并集去重。

        守卫:kg.enabled 且 kg.business.recall_first_enabled。无业务命中/异常返回 [](自然
        回退纯 BM25)。仅 RULE。
        """
        try:
            from rag.pg_store_service import PGStoreService, kg_enabled
            kg_cfg = self._conf.find_first_value("$.agentic_rag.kg") or {}
            biz_cfg = kg_cfg.get("business") or {}
            if not kg_enabled(self._conf) or not biz_cfg.get("recall_first_enabled", False):
                return []
            recall_top_k = int(biz_cfg.get("recall_top_k", top_k))
            hops = int(biz_cfg.get("expand_hops", kg_cfg.get("expand_hops", 2)))
            pg = PGStoreService(self._conf, domain=domain)
            if not pg.available:
                return []
            q = " ".join(x for x in (queries or []) if x).strip()
            if not q:
                return []
            from rag.kg_entity_linker import recognize_entities
            seeds = recognize_entities(pg, domain, q, top_k=10, entity_type="BUSINESS")
            if not seeds:
                return []
            neighbors = pg.query_neighbors(seeds, max_hops=hops, top_k=max(10, recall_top_k * 2))
            if not neighbors:
                return []
            # 收集 RULE 邻居的 clause_id:RULE_CLAUSE 直收,chapter/section 经 parent_id 下钻
            clause_ids: List[str] = []
            seen_ids: set = set()
            need_descend: List[str] = []
            for nb in neighbors:
                st = str(nb.get("source_type") or "")
                et = str(nb.get("entity_type") or "")
                ref = str(nb.get("source_ref") or "")
                if st != "RULE" or not ref:
                    continue
                if et == "RULE_CLAUSE":
                    if ref not in seen_ids:
                        seen_ids.add(ref)
                        clause_ids.append(ref)
                else:
                    need_descend.append(ref)
            if need_descend:
                try:
                    from rag.es_store_service import ElasticsearchStoreService
                    ess = ElasticsearchStoreService(self._conf, domain=domain)
                    for ref in need_descend:
                        for h in self._rule_descend_clauses(ess, ref, max_clauses=10):
                            src = h.get("_source", {}) or {}
                            cid = str(src.get("clause_id") or h.get("_id") or "")
                            if cid and cid not in seen_ids:
                                seen_ids.add(cid)
                                clause_ids.append(cid)
                except Exception as ee:
                    logs.warn(f"[business_recall_first] descend 失败: {ee}")
            clause_ids = clause_ids[:recall_top_k]
            if not clause_ids:
                return []
            items = self._kb.fetch_rule_clauses_by_ids(domain, clause_ids, top_k=recall_top_k, score=2.0)
            logs.info(f"[business_recall_first] domain={domain} seeds={len(seeds)} "
                      f"neighbors={len(neighbors)} clause_ids={len(clause_ids)} got={len(items)}")
            return items
        except Exception as e:
            logs.warn(f"[business_recall_first] 失败 domain={domain}: {e}")
            return []

    def _business_recall_first_testcase(self, queries: List[str], domain: str, top_k: int) -> List[Dict[str, Any]]:
        """Phase 9b:业务图谱 KG-first 前置召回——TESTCASE 版(零 LLM,非阻塞)。

        与 _business_recall_first(RULE 版)对称:在 recall_testcase 之前/同时,用 query 在
        BUSINESS 节点上做实体链接,沿 tests/business-business/covers 边无向遍历 1-2 跳,收集
        命中业务 tests 的 TESTCASE 邻居(其 source_ref=case_id),按 case_id 批量从 PG 取该用例
        全部步骤行,返回与 recall_testcase 同形态 dict,打高分(默认 2.0)作高优先候选,供
        _retrieve TESTCASE 分支与 recall_testcase 并集去重(同 id 取 KG-first)。

        守卫:kg.enabled 且 kg.business.recall_first_enabled。无业务命中/异常返回 [](自然
        回退纯 recall_testcase 子串+LLM 召回)。仅 TESTCASE。
        """
        try:
            from rag.pg_store_service import PGStoreService, kg_enabled
            kg_cfg = self._conf.find_first_value("$.agentic_rag.kg") or {}
            biz_cfg = kg_cfg.get("business") or {}
            if not kg_enabled(self._conf) or not biz_cfg.get("recall_first_enabled", False):
                return []
            if not biz_cfg.get("link_testcase_enabled", False):
                return []  # 未建 tests 边,KG-first 无意义
            recall_top_k = int(biz_cfg.get("recall_top_k", top_k))
            hops = int(biz_cfg.get("expand_hops", kg_cfg.get("expand_hops", 2)))
            pg = PGStoreService(self._conf, domain=domain)
            if not pg.available:
                return []
            q = " ".join(x for x in (queries or []) if x).strip()
            if not q:
                return []
            from rag.kg_entity_linker import recognize_entities
            seeds = recognize_entities(pg, domain, q, top_k=10, entity_type="BUSINESS")
            if not seeds:
                return []
            neighbors = pg.query_neighbors(seeds, max_hops=hops, top_k=max(10, recall_top_k * 2))
            if not neighbors:
                return []
            # 收集 TESTCASE 邻居的 case_id(=source_ref),无需下钻(用例节点按 case_id 建)
            case_ids: List[str] = []
            seen_ids: set = set()
            for nb in neighbors:
                st = str(nb.get("source_type") or "")
                et = str(nb.get("entity_type") or "")
                ref = str(nb.get("source_ref") or "")
                if st != "TESTCASE" or et != "TESTCASE" or not ref:
                    continue
                if ref in seen_ids:
                    continue
                seen_ids.add(ref)
                case_ids.append(ref)
            case_ids = case_ids[:recall_top_k]
            if not case_ids:
                return []
            items = self._kb.fetch_testcases_by_ids(domain, case_ids, top_k=recall_top_k, score=2.0)
            logs.info(f"[business_recall_first_tc] domain={domain} seeds={len(seeds)} "
                      f"neighbors={len(neighbors)} case_ids={len(case_ids)} got={len(items)}")
            return items
        except Exception as e:
            logs.warn(f"[business_recall_first_tc] 失败 domain={domain}: {e}")
            return []

    def _business_recall_first_api(self, queries: List[str], domain: str, top_k: int) -> List[Dict[str, Any]]:
        """Phase A:业务图谱 KG-first 前置召回——API 版(零 LLM,非阻塞)。

        与 _business_recall_first_testcase 对称:在 recall_interface 之前/同时,用 query 在
        BUSINESS 节点上做实体链接,沿 uses/business-business/covers 边无向遍历 1-2 跳,收集
        命中业务 uses 的 INTERFACE_MSG 邻居(其 source_ref=msg_type),按 msg_type 批量从 PG
        拉该报文全部字段,返回与 recall_interface 同形态 dict,打高分(2.0)作高优先候选,供
        _retrieve API 分支与 recall_interface 并集去重(同 id 取 KG-first)。

        守卫:kg.enabled 且 kg.business.recall_first_enabled 且 kg.business.link_interface_enabled
        (未建 uses 边则 KG-first 无意义)。无业务命中/异常返回 [](自然回退纯 recall_interface)。
        """
        try:
            from rag.pg_store_service import PGStoreService, kg_enabled
            kg_cfg = self._conf.find_first_value("$.agentic_rag.kg") or {}
            biz_cfg = kg_cfg.get("business") or {}
            if not kg_enabled(self._conf) or not biz_cfg.get("recall_first_enabled", False):
                return []
            if not biz_cfg.get("link_interface_enabled", False):
                return []  # 未建 uses 边,KG-first 无意义
            recall_top_k = int(biz_cfg.get("recall_top_k", top_k))
            hops = int(biz_cfg.get("expand_hops", kg_cfg.get("expand_hops", 2)))
            pg = PGStoreService(self._conf, domain=domain)
            if not pg.available:
                return []
            q = " ".join(x for x in (queries or []) if x).strip()
            if not q:
                return []
            from rag.kg_entity_linker import recognize_entities
            seeds = recognize_entities(pg, domain, q, top_k=10, entity_type="BUSINESS")
            if not seeds:
                return []
            neighbors = pg.query_neighbors(seeds, max_hops=hops, top_k=max(10, recall_top_k * 2))
            if not neighbors:
                return []
            # 收集 INTERFACE_MSG 邻居的 msg_type(=source_ref)
            msg_types: List[str] = []
            seen_m: set = set()
            for nb in neighbors:
                st = str(nb.get("source_type") or "")
                et = str(nb.get("entity_type") or "")
                ref = str(nb.get("source_ref") or "")
                if st != "API" or et != "INTERFACE_MSG" or not ref:
                    continue
                if ref in seen_m:
                    continue
                seen_m.add(ref)
                msg_types.append(ref)
            msg_types = msg_types[:recall_top_k]
            if not msg_types:
                return []
            items = self._kb.fetch_interfaces_by_msg_types(domain, msg_types, top_k=recall_top_k, score=2.0)
            logs.info(f"[business_recall_first_api] domain={domain} seeds={len(seeds)} "
                      f"neighbors={len(neighbors)} msg_types={len(msg_types)} got={len(items)}")
            return items
        except Exception as e:
            logs.warn(f"[business_recall_first_api] 失败 domain={domain}: {e}")
            return []

    def _graph_expand(self, kept: List[Dict[str, Any]], query: str, domain: str,
                      routed_type: str = "") -> List[Dict[str, Any]]:
        """对已召回证据做图扩展:识别 query 实体 → 沿 kg_edge 拉 1-2 跳跨类型邻居 →
        回取原记录作 score=0.1 上下文补充并入 kept。零 LLM。

        关闭(result_enabled=false)或无实体命中则原样返回。失败非阻塞(记 warn)。
        与 Phase 8 recall_rule 阶段 C 同型:补充项 score=0.1,装配时排直接命中之后。

        routed_type:本查询路由到的单一结构化类型。TESTCASE 时只补【同类型】邻居(其他
        同业务用例),丢弃跨类型(RULE 等)补充——Phase 9b 业务图把 BUSINESS 同时连了
        TESTCASE(tests)与 RULE_CLAUSE(covers),TESTCASE 查询经业务节点 2 跳会扩到 RULE,
        混进纯用例结果,顶掉 answer 端的"纯用例直出表格"分支(改成 prose)。其他类型(走
        prose 生成)保留跨类型补充,不回归。
        """
        try:
            from rag.pg_store_service import PGStoreService, kg_enabled
            kg_cfg = self._conf.find_first_value("$.agentic_rag.kg") or {}
            if not kg_enabled(self._conf) or not kg_cfg.get("result_enabled", True):
                return kept
            hops = int(kg_cfg.get("expand_hops", 2))
            top_k = int(kg_cfg.get("expand_top_k", 10))

            pg = PGStoreService(self._conf, domain=domain)
            if not pg.available:
                return kept
            from rag.kg_entity_linker import recognize_entities
            entity_ids = recognize_entities(pg, domain, query)
            if not entity_ids:
                return kept
            neighbors = pg.query_neighbors(entity_ids, max_hops=hops, top_k=top_k)
            if not neighbors:
                return kept
            logs.info(f"[kg_expand] domain={domain} entities={len(entity_ids)} neighbors={len(neighbors)}")

            # P2 去重改业务键:直接召回项 id 与图扩展项 id 命名空间不一致
            # (TESTCASE 直接=id=case_id,图=kg:tc:{case_id}),只比 id 会让同一用例重复进结果。
            # 改按业务键 (source_type, source_id) 去重——两类项都带这两字段,同源同键即同一记录。
            def _biz_key(item: Dict[str, Any]) -> str:
                st = str(item.get("source_type") or "")
                sid = str(item.get("source_id") or "")
                if st and sid:
                    return f"{st}:{sid}"
                return f"id:{item.get('id') or ''}"

            existing_keys = {_biz_key(it) for it in kept}
            # 同时保留 id 集合作 fallback(无 source_type/source_id 的项按 id 去重)
            existing_ids = {str(it.get("id") or "") for it in kept if it.get("id")}
            added: List[Dict[str, Any]] = []

            # 按邻居 source_type 分组回取
            by_type: Dict[str, List[Dict[str, Any]]] = {}
            for nb in neighbors:
                by_type.setdefault(str(nb.get("source_type") or ""), []).append(nb)

            # TESTCASE 单类型路由:只补同类型邻居,丢弃跨类型(见 _graph_expand docstring)。
            restrict_same_type = (routed_type == "TESTCASE")

            # RULE:从 ES rule_store 按 clause_id(条款)或 parent_id(章/节子条款)取
            if "RULE" in by_type and not restrict_same_type:
                try:
                    from rag.es_store_service import ElasticsearchStoreService
                    from rag.obf import decode_or_plain as _dec
                    ess = ElasticsearchStoreService(self._conf, domain=domain)
                    for nb in by_type["RULE"]:
                        et = str(nb.get("entity_type") or "")
                        ref = str(nb.get("source_ref") or "")
                        if not ref:
                            continue
                        if et == "RULE_CLAUSE":
                            body = {"query": {"term": {"clause_id": ref}}, "size": 1}
                        else:
                            # 章节节点:递归下钻到条款(chapter→section→clause 多级),
                            # parent_id=ref 只取直接子,若是 section 子节点则取不到条款正文。
                            # 改 BFS:从 ref 沿 parent_id 下钻,收集 node_type=clause 节点(含 text),
                            # 上限 10 条防过度扩展。下方 hits 处理统一按 clause 节点走。
                            body = None  # 标记走递归分支
                        if body is not None:
                            try:
                                resp = ess.client.search(index=ess.im.rule_idx, body=body)
                                hits = (resp or {}).get("hits", {}).get("hits", []) or []
                            except Exception as ee:
                                logs.warn(f"[kg_expand] RULE 取失败 ref={ref}: {ee}")
                                hits = []
                        else:
                            hits = self._rule_descend_clauses(ess, ref, max_clauses=10)
                        for h in hits:
                            src = h.get("_source", {}) or {}
                            cid = str(src.get("clause_id") or h.get("_id") or "")
                            if not cid:
                                continue
                            # 业务键去重:RULE 直接召回与图扩展的 source_id 都用 clause_no
                            # (直接召回 source_id 可能是 clause_no 或 chapter_path,取两者都可能的 fallback)
                            bkey = f"RULE:{src.get('clause_no') or cid}"
                            if bkey in existing_keys or cid in existing_ids:
                                continue
                            existing_keys.add(bkey)
                            existing_ids.add(cid)
                            added.append({
                                "id": cid, "clause_no": str(src.get("clause_no") or ""),
                                "chapter_path": str(src.get("chapter_path") or ""),
                                "content": _dec(str(src.get("text") or "")),
                                "source_type": "RULE", "source_id": str(src.get("clause_no") or cid),
                                "filename": str((src.get("metadata") or {}).get("filename") or ""),
                                "score": 0.1, "graph_expand": True,
                            })
                except Exception as ee:
                    logs.warn(f"[kg_expand] RULE 分组失败: {ee}")

            # TESTCASE/API/MAPPING:从 PG 取
            try:
                from rag.obf import decode_or_plain as _dec
            except Exception:
                _dec = lambda s: s  # noqa
            for st, refs in by_type.items():
                if st not in ("TESTCASE", "API", "MAPPING"):
                    continue
                if restrict_same_type and st != routed_type:
                    continue
                try:
                    rows = pg.fetch_source_records(st, [str(nb.get("source_ref") or "") for nb in refs if nb.get("source_ref")])
                except Exception as ee:
                    logs.warn(f"[kg_expand] {st} 取失败: {ee}")
                    rows = []
                if st == "TESTCASE":
                    by_case: Dict[str, List[Dict[str, Any]]] = {}
                    for r in rows:
                        by_case.setdefault(str(r.get("case_id") or ""), []).append(r)
                    for cid, rs in by_case.items():
                        iid = f"kg:tc:{cid}"
                        bkey = f"TESTCASE:{cid}"
                        if not cid or bkey in existing_keys or iid in existing_ids:
                            continue
                        existing_keys.add(bkey)
                        existing_ids.add(iid)
                        content = "\n".join(
                            f"步骤{r.get('step_no') or ''}:{_dec(str(r.get('step') or ''))} 预期:{_dec(str(r.get('expected') or ''))}"
                            for r in rs
                        )
                        added.append({
                            "id": iid, "case_id": cid, "scenario": str(rs[0].get("scenario") or ""),
                            "content": content, "source_type": "TESTCASE",
                            "source_id": cid, "chapter_path": str(rs[0].get("scenario") or ""),
                            "filename": str(rs[0].get("source_file") or ""), "score": 0.1, "graph_expand": True,
                        })
                elif st == "API":
                    for r in rows:
                        mt = str(r.get("msg_type") or "")
                        iid = f"kg:api:{mt}"
                        bkey = f"API:{mt}"
                        if not mt or bkey in existing_keys or iid in existing_ids:
                            continue
                        existing_keys.add(bkey)
                        existing_ids.add(iid)
                        added.append({
                            "id": iid, "msg_type": mt, "section_path": str(r.get("section_path") or ""),
                            "content": f"报文 {mt}:{_dec(str(r.get('msg_name') or ''))} 业务:{r.get('business') or ''}",
                            "source_type": "API", "source_id": mt,
                            "chapter_path": str(r.get("section_path") or ""),
                            "filename": str(r.get("source_file") or ""), "score": 0.1, "graph_expand": True,
                        })
                elif st == "MAPPING":
                    for r in rows:
                        tn = str(r.get("table_name") or "")
                        if "\x1f" in (r.get("source_ref") or "") or "field_name" in r:
                            fn = str(r.get("field_name") or "")
                            iid = f"kg:map:{tn}:{fn}"
                            bkey = f"MAPPING:{tn}:{fn}"
                            if not fn or bkey in existing_keys or iid in existing_ids:
                                continue
                            existing_keys.add(bkey)
                            existing_ids.add(iid)
                            added.append({
                                "id": iid, "table_name": tn, "field_name": fn, "module": str(r.get("module") or ""),
                                "content": f"字段 {tn}.{fn}:{_dec(str(r.get('field_desc') or '')) or r.get('field_comment') or ''}",
                                "source_type": "MAPPING", "source_id": f"{tn}:{fn}",
                                "chapter_path": str(r.get("module") or ""),
                                "filename": str(r.get("source_file") or ""), "score": 0.1, "graph_expand": True,
                            })
                        else:
                            iid = f"kg:map:{tn}"
                            bkey = f"MAPPING:{tn}"
                            if not tn or bkey in existing_keys or iid in existing_ids:
                                continue
                            existing_keys.add(bkey)
                            existing_ids.add(iid)
                            added.append({
                                "id": iid, "table_name": tn, "module": str(r.get("module") or ""),
                                "content": f"表 {tn}({_dec(str(r.get('cn_name') or '')) or tn})",
                                "source_type": "MAPPING", "source_id": tn,
                                "chapter_path": str(r.get("module") or ""),
                                "filename": str(r.get("source_file") or ""), "score": 0.1, "graph_expand": True,
                            })

            if added:
                logs.info(f"[kg_expand] domain={domain} 补入 {len(added)} 条跨类型邻居")
                return kept + added
            return kept
        except Exception as e:
            logs.warn(f"[kg_expand] 图扩展失败(忽略,返回原 kept): {e}")
            return kept

    # ---------------- 内部：装配（复用 AgenticRecaller 既有逻辑） ----------------

    def _assemble(self, filtered_results: List[Dict[str, Any]], domain: str, level: str) -> List[Dict[str, Any]]:
        if not filtered_results:
            return []

        # chunk_id 平滑补召（仅对 doc:xxx:idx 形式的 id 有效，qa 级 id 会自动跳过）
        chunk_id_map: Dict[str, int] = {}
        for item in filtered_results:
            cid = self._agentic._extract_chunk_id(item.get("id", ""))
            if cid:
                chunk_id_map[cid] = chunk_id_map.get(cid, 0) + 1

        completed = self._agentic._complete_chunk_ids(chunk_id_map, smoothing_threshold=self._smoothing_threshold) if chunk_id_map else set()

        if completed and self._direct_executor:
            try:
                ids_list = list(completed)
                expr = "chunk_id in [" + ", ".join(f"'{c}'" for c in ids_list) + "]"
                resp = self._direct_executor.execByExpr(domain=domain, level="chunk", expr=expr, top_k=None)
                if resp and resp.results:
                    results_list = self._agentic._convert_response_to_dict(resp.results, "chunk")
                    return self._agentic._process_and_format_results(results_list, domain, "chunk")
            except Exception as e:
                logs.warn(f"[orchestrator] assemble 补召失败，回退到过滤结果装配：{e}")

        return self._agentic._process_and_format_results(filtered_results, domain, level)

    def _assemble_rule(self, filtered_results: List[Dict[str, Any]], domain: str) -> List[Dict[str, Any]]:
        """Phase 3 / Phase 8:RULE 装配——条款已是原子,每条 kept 直接转一条结果。

        不做平滑补召/表格补全/连续段合并(那些都是 chunk 级 `doc:xxx:idx` 专用)。
        透传 clause_no/chapter_path/source_type,供下游 citation 使用。

        Phase 8:按 clause_no 数值排序(章.节.条),让 PageIndex Navigator 补全的
        兄弟条按文档原序平铺进 evidence,LLM 读到的是"章-节-条"自然序而非乱序召回。
        上下文补全条(score=0.1)排在本组直接命中条之后,不抢直接命中条的引用位。
        """
        def _sort_key(it: Dict[str, Any]) -> tuple:
            cn = str(it.get("clause_no") or "")
            nums = []
            for seg in cn.split("."):
                try:
                    nums.append(int(seg))
                except Exception:
                    nums.append(0)
            # 直接命中(score>0.1)优先于补全条,同组内按 clause_no 升序
            try:
                score = float(it.get("score") or 0.0)
            except Exception:
                score = 0.0
            return (0 if score > 0.1 else 1, tuple(nums))

        ordered = sorted(filtered_results, key=_sort_key)

        out: List[Dict[str, Any]] = []
        for it in ordered:
            clause_id = str(it.get("id") or "")
            clause_no = str(it.get("clause_no") or "")
            chapter_path = str(it.get("chapter_path") or "")
            content = str(it.get("content") or "")
            filename = str(it.get("filename") or "")
            if not content:
                continue
            try:
                score = float(it.get("score") or 0.0)
            except Exception:
                score = 0.0
            out.append({
                "filename": filename or clause_id,
                "chunk_ids": [clause_id] if clause_id else [],
                "content": content,
                "source_id": clause_no or clause_id,
                "source_type": "RULE",
                "chapter_path": chapter_path,
                # Phase 5:透传召回分(ES BM25/rerank),供 /answer citations 排序。
                "score": score,
            })
        return out

    def _assemble_structured(self, filtered_results: List[Dict[str, Any]],
                              source_type: str) -> List[Dict[str, Any]]:
        """Phase 4:结构化知识装配——TESTCASE/API/MAPPING/QA 每条 kept 已是原子,
        直接转一条 citation 结果。recall_* 已在召回阶段打好 source_id/chapter_path/
        source_type,这里以召回值优先、按类型键兜底回填。

        类型 → 关键字映射(召回 dict 中的键):
          - TESTCASE: source_id=case_id, chapter_path=scenario
          - API:      source_id=msg_type 或 field_tag, chapter_path=section_path
          - MAPPING:  source_id=table_name(或 table:field), chapter_path=module
          - QA:       source_id=qa_id, chapter_path=""
        """
        out: List[Dict[str, Any]] = []
        for it in filtered_results:
            iid = str(it.get("id") or "")
            content = str(it.get("content") or "")
            if not content:
                continue
            filename = str(it.get("filename") or "")

            # source_id:召回已打则透传,否则按类型兜底
            source_id = str(it.get("source_id") or "")
            if not source_id:
                if source_type == "TESTCASE":
                    source_id = str(it.get("case_id") or iid)
                elif source_type == "API":
                    source_id = str(it.get("msg_type") or it.get("field_tag") or iid)
                elif source_type == "MAPPING":
                    tn = str(it.get("table_name") or "")
                    fn = str(it.get("field_name") or "")
                    source_id = f"{tn}:{fn}" if tn and fn else (tn or iid)
                elif source_type == "QA":
                    source_id = str(it.get("qa_id") or iid)
                else:
                    source_id = iid

            # chapter_path:召回已打则透传,否则按类型兜底
            chapter_path = str(it.get("chapter_path") or "")
            if not chapter_path:
                if source_type == "TESTCASE":
                    chapter_path = str(it.get("scenario") or "")
                elif source_type == "API":
                    chapter_path = str(it.get("section_path") or "")
                elif source_type == "MAPPING":
                    chapter_path = str(it.get("module") or "")
                # QA: 留空

            try:
                score = float(it.get("score") or 0.0)
            except Exception:
                score = 0.0
            out.append({
                "filename": filename or iid,
                "chunk_ids": [iid] if iid else [],
                "content": content,
                "source_id": source_id,
                "source_type": source_type,
                "chapter_path": chapter_path,
                "score": score,
            })
            # TESTCASE：透传结构化字段，供前端按表格展示（content 仍为可读明文不变）
            if source_type == "TESTCASE":
                tcf = it.get("tc_fields")
                if isinstance(tcf, list) and tcf:
                    out[-1]["tc_fields"] = tcf
                title = it.get("title")
                if title:
                    out[-1]["title"] = str(title)
        return out

    def _assemble_mixed(self, filtered_results: List[Dict[str, Any]],
                        domain: str, level: str) -> List[Dict[str, Any]]:
        """P7-B:混合类型装配——按 source_type 分组,各组走对应装配器,拼接返回。

        RULE→_assemble_rule,TESTCASE/API/MAPPING/QA→_assemble_structured(按各自 type),
        其余(空/未知)→_assemble 通用补全。顺序保持 RULE→结构化→通用,与单类型优先级一致。
        """
        groups: Dict[str, List[Dict[str, Any]]] = {}
        order = ["RULE", "TESTCASE", "API", "MAPPING", "QA", ""]
        for it in filtered_results:
            st = str(it.get("source_type") or "")
            groups.setdefault(st, []).append(it)
        out: List[Dict[str, Any]] = []
        for st in order:
            items = groups.get(st)
            if not items:
                continue
            if st == "RULE":
                out.extend(self._assemble_rule(items, domain))
            elif st in ("TESTCASE", "API", "MAPPING", "QA"):
                out.extend(self._assemble_structured(items, st))
            else:
                out.extend(self._assemble(items, domain, level))
        # 兜底:order 未覆盖的 source_type(理论上不会出现)
        for st, items in groups.items():
            if st in order or not items:
                continue
            out.extend(self._assemble(items, domain, level))
        return out