# -*- coding: utf-8 -*-
"""Loop Engineer Controller(阶段 D)——检索反馈闭环编排。

把 AgenticRAGOrchestrator.run() 的固定 for-loop(max_retry+1 轮)升级为动态多轮闭环:

每轮:retrieve(带 hints)→ pretrim → EvidenceEvaluator(score+missing_dims)
      → 累计 kept_by_id(跨轮不丢)→ 动态停判 → QueryOptimizer(类型化改写+hints)→ 下一轮

动态停判(任一满足即停):
  - sufficient(score ≥ threshold,权威判据)
  - iteration ≥ max_iterations(硬上限,默认 3)
  - 本轮无新证据(kept_by_id 无增长,防空转)
  - LLM 调用预算耗尽(max_llm_calls,每轮≈2 次:评估+优化)
  - optimizer 返回 ok=False(无明确深化方向,QA/MAPPING 单轮)

预算感知:每轮记 LLM 调用数,超 max_llm_calls 即停(延迟/成本可控)。
装配不在 LoopController——run() 尾部按 prio 调 _assemble_rule/_assemble_structured/_assemble,
契约不变(对 /answer 零影响)。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from commons.confs import Configer
from commons import logs

from .loop_types import RetrievalHints, OptimizationPlan, SubTask
from .evidence_evaluator import EvidenceEvaluator, EvidenceVerdict
from .query_optimizer import QueryOptimizer


@dataclass
class LoopStats:
    iterations: int = 0
    final_score: float = 0.0
    score_history: List[float] = field(default_factory=list)
    kept_count: int = 0
    stop_reason: str = ""  # sufficient / max_iterations / no_new_evidence / budget / optimizer_empty
    llm_calls: int = 0
    stages: Dict[str, int] = field(default_factory=dict)


class LoopController:
    """检索反馈闭环编排器。"""

    def __init__(self, orchestrator, conf: Optional[Configer] = None,
                 config_key: str = "agentic_rag.loop"):
        self._orch = orchestrator
        self._conf = conf or getattr(orchestrator, "_conf", None) or Configer()
        cfg: Dict[str, Any] = self._conf.find_first_value(f"$.{config_key}") or {}
        self._enabled = bool(cfg.get("enabled", True))
        self._max_iterations = int(cfg.get("max_iterations", 3))
        self._max_llm_calls = int(cfg.get("max_llm_calls", 6))
        self._evaluator = EvidenceEvaluator(self._conf, config_key=config_key)
        self._optimizer = QueryOptimizer(self._conf, config_key=config_key)

    @property
    def enabled(self) -> bool:
        return self._enabled

    def run_loop(self, q: str, plan, domain: str, level: str, filters,
                 threshold: float, knowledge_types: Optional[List[str]],
                 intent: Optional[str], trace,
                 sub_tasks: Optional[List[SubTask]] = None,
                 on_round: Optional[Callable[[Dict[str, Any]], None]] = None) -> tuple:
        """执行闭环,返回 (last_kept, plan, stats)。trace.rounds 原地追加(Loop 视角)。

        sub_tasks(P7-B):子任务分解结果。>1 时每轮按子任务并行召回各类型通道再合并;
        ≤1 或 None 时走单通道(等价 Phase 6 行为,零回归)。

        enabled=False 时退化为单轮(等价 Phase 4 后 max_retry=0 行为)。

        on_round（可选）:每轮 trace.rounds.append 之后回调一次,参数为 trace 快照 dict,
        供上层向 answer stream 推 trace 事件,实现逐轮实时。
        """
        if not self._enabled:
            return self._single_round(q, plan, domain, level, filters, threshold, trace, on_round=on_round)

        # P7-B:子任务。None/空 → 单通道兜底(以 plan 的优先类型或通用为准)。
        if not sub_tasks:
            from .loop_types import SubTask as _ST
            prio = self._orch._priority_type(knowledge_types or []) if (plan.routed and knowledge_types) else ""
            sub_tasks = [_ST(goal=q, ktype=prio)]
        multi = len(sub_tasks) > 1
        prio_ktype = self._orch._priority_type(knowledge_types or []) if knowledge_types else ""

        current_queries: List[str] = [q]
        hints: Optional[RetrievalHints] = None
        kept_by_id: Dict[Any, Dict[str, Any]] = {}
        score_history: List[float] = []
        llm_calls = 0
        stages = {"retrieve_ms": 0, "evaluate_ms": 0, "optimize_ms": 0, "plan_ms": 0}
        stop_reason = "max_iterations"
        last_plan = plan
        import time as _t

        for iteration in range(self._max_iterations):
            # 1. 召回(带 hints)。多 sub_task → 并行各通道召回再合并;单 sub_task → 原路径。
            ts = _t.time()
            if multi:
                merged_raw, v_count, k_count = self._fanout_retrieve(
                    sub_tasks, last_plan, current_queries, q, iteration,
                    domain, level, filters, threshold, hints, prio_ktype,
                )
            else:
                merged_raw, v_count, k_count = self._orch._retrieve(
                    last_plan, current_queries, domain, level, filters, threshold, hints=hints,
                )
            retrieve_ms = int((_t.time() - ts) * 1000)
            stages["retrieve_ms"] += retrieve_ms
            candidates = self._orch._pretrim(merged_raw, self._orch._max_candidates)
            logs.info(
                f"[loop] iter={iteration+1} queries={current_queries} candidates={len(candidates)} "
                f"hints={'yes' if hints and not hints.is_empty() else 'no'} sub_tasks={len(sub_tasks)}"
            )

            # 2. 证据评估(score + missing_dims + P7-C:conflicts/coverage,同次 LLM 调用)
            ts = _t.time()
            coverage_targets = self._coverage_targets(sub_tasks)
            verdict: EvidenceVerdict = self._evaluator.evaluate(
                q, candidates, knowledge_types, coverage_targets=coverage_targets,
            )
            evaluate_ms = int((_t.time() - ts) * 1000)
            stages["evaluate_ms"] += evaluate_ms
            llm_calls += 1 if not verdict.degraded else 0

            # 3. 累计 kept_by_id(跨轮不丢)
            new_evidence = 0
            for k in verdict.kept:
                key = k.get("id") or (k.get("content") or "").strip()
                if key and key not in kept_by_id:
                    kept_by_id[key] = k
                    new_evidence += 1
            last_kept = list(kept_by_id.values())
            score_history.append(verdict.score)

            # 4. trace 记录(Loop 视角,与 orchestrator run() 的 round 结构对齐)
            recall_titles = [(c.get("title") or (c.get("content") or "")[:40] or "")
                             for c in merged_raw][:20]
            trace.rounds.append({
                "iteration": iteration + 1,
                "queries": list(current_queries),
                "candidates": len(candidates),
                "vector_count": v_count,
                "keyword_count": k_count,
                "merged_count": len(merged_raw),
                "recall_titles": recall_titles,
                "kept": len(verdict.kept),
                "cumulative_kept": len(last_kept),
                "new_evidence": new_evidence,
                "score": verdict.score,
                "dims": verdict.dims,
                "missing_dims": verdict.missing_dims,
                "sufficient": verdict.sufficient,
                "degraded": verdict.degraded,
                "conflicts": verdict.conflicts,
                "coverage": verdict.coverage,
                "coverage_targets": coverage_targets,
                "hints": ({"must_terms": hints.must_terms, "chapter_expand": hints.chapter_expand,
                           "msg_type": hints.msg_type, "include_error_codes": hints.include_error_codes}
                          if hints and not hints.is_empty() else {}),
                "stages": {"retrieve_ms": retrieve_ms, "evaluate_ms": evaluate_ms},
                "plan": last_plan.to_dict(),
            })
            if on_round:
                try:
                    on_round(trace.to_dict())
                except Exception as _oe:
                    logs.warn(f"[loop] on_round 回调失败(忽略): {_oe}")
            logs.info(
                f"[loop] iter={iteration+1} score={verdict.score} kept={len(verdict.kept)} "
                f"cum_kept={len(last_kept)} new={new_evidence} missing={verdict.missing_dims} "
                f"sufficient={verdict.sufficient}"
            )

            # 5. 动态停判
            if verdict.sufficient:
                stop_reason = "sufficient"
                break
            if iteration == self._max_iterations - 1:
                stop_reason = "max_iterations"
                break
            if iteration > 0 and new_evidence == 0:
                # 本轮无新证据(连续两轮不增长)→ 再优化也难有突破,停。
                # P1-G:充分性应看累计 kept(返回的就是累计),不是只看本轮 verdict。
                # 累计 kept 已达 sufficient_kept → 视为充分(标 sufficient 而非 no_new_evidence),
                # 让 trace/日志如实反映“证据够了、无需再轮”,而不是误报“找不到更多”。
                if len(kept_by_id) >= self._evaluator._sufficient_kept:
                    stop_reason = "sufficient"
                    logs.info(
                        f"[loop] iter={iteration+1} 本轮无新证据但累计 kept={len(kept_by_id)}"
                        f"≥sufficient_kept={self._evaluator._sufficient_kept},标 sufficient 停"
                    )
                else:
                    stop_reason = "no_new_evidence"
                break
            if llm_calls >= self._max_llm_calls:
                stop_reason = "budget"
                break

            # 6. Query 优化(类型化改写 + hints)
            ts = _t.time()
            opt: OptimizationPlan = self._optimizer.optimize(
                q, verdict.missing_dims, knowledge_types, last_kept, iteration + 1,
            )
            optimize_ms = int((_t.time() - ts) * 1000)
            stages["optimize_ms"] += optimize_ms
            trace.rounds[-1]["optimize"] = {
                "queries": list(opt.queries), "hints": (opt.hints.__dict__ if opt.hints else {}),
                "ok": opt.ok, "ms": optimize_ms,
            }
            if on_round:
                try:
                    on_round(trace.to_dict())
                except Exception as _oe:
                    logs.warn(f"[loop] on_round(optimize) 回调失败(忽略): {_oe}")
            llm_calls += 1  # optimizer LLM 调用(降级时未真正调,粗估)
            if not opt.ok or not (opt.queries or (opt.hints and not opt.hints.is_empty())):
                stop_reason = "optimizer_empty"
                break

            # 7. 重新规划(用优化后首问;保留 knowledge_types 路由)
            ts = _t.time()
            try:
                new_plan = self._orch._planner.plan(
                    (opt.queries or [q])[0], filters, knowledge_types=knowledge_types, intent=intent,
                    domain=domain,
                )
            except Exception as e:
                logs.warn(f"[loop] re-plan failed,沿用上轮 plan: {e}")
                new_plan = last_plan
            # 保持原知识类型路由(re-plan 默认 plan 的 knowledge_types 可能为空,补上)
            if knowledge_types and not new_plan.knowledge_types:
                from .knowledge_type import _normalize_types
                new_plan.knowledge_types = _normalize_types(list(knowledge_types))
            if knowledge_types:
                new_plan.routed = True
            stages["plan_ms"] += int((_t.time() - ts) * 1000)
            last_plan = new_plan
            current_queries = opt.queries or [q]
            hints = opt.hints

        stats = LoopStats(
            iterations=len(score_history),
            final_score=score_history[-1] if score_history else 0.0,
            score_history=score_history,
            kept_count=len(kept_by_id),
            stop_reason=stop_reason,
            llm_calls=llm_calls,
            stages=stages,
        )
        logs.info(
            f"[loop] done iterations={stats.iterations} final_score={stats.final_score} "
            f"kept={stats.kept_count} stop={stats.stop_reason} llm_calls={stats.llm_calls}"
        )
        return last_kept, last_plan, stats

    # ---------------- P7-B:多子任务并行召回 ----------------

    @staticmethod
    def _coverage_targets(sub_tasks: List[SubTask]) -> List[str]:
        """P7-C:展平各子任务 evidence_needs 作为覆盖判定目标(去重保序)。"""
        out: List[str] = []
        seen = set()
        for st in sub_tasks or []:
            for n in (st.evidence_needs or []):
                n = (n or "").strip()
                if n and n not in seen:
                    seen.add(n)
                    out.append(n)
        return out

    def _sub_plan(self, plan, ktype: str):
        """从 last_plan 派生单类型子 plan。ktype 空 → 返回原 plan(通用非路由通道)。"""
        if not ktype:
            return plan
        from .retrieval_planner import RetrievalPlan
        return RetrievalPlan(
            mode=plan.mode,  # type: ignore
            vector_enable=plan.vector_enable,
            keyword_enable=plan.keyword_enable,
            vector_topk=plan.vector_topk,
            keyword_topk=plan.keyword_topk,
            reasoning=plan.reasoning,
            source=plan.source,  # type: ignore
            knowledge_types=[ktype],
            intent=plan.intent,
            routed=True,
        )

    def _fanout_retrieve(
        self, sub_tasks: List[SubTask], plan, current_queries: List[str],
        q: str, iteration: int, domain: str, level: str, filters,
        threshold: float, hints: Optional[RetrievalHints], prio_ktype: str,
    ) -> tuple:
        """多子任务并行召回 + 去重合并,返回 (merged, v_count, k_count)。

        - 第 0 轮用各 sub_task 的 goal(分解器针对类型改写过的问句);
          后续轮用 optimizer 改写后的 current_queries[0](仍对各通道有效)。
        - hints 只施加给与优先类型匹配的子任务(optimizer 按优先类型产 hints)。
        """
        import concurrent.futures as _cf
        ref_q = current_queries[0] if current_queries else q

        def _one(st: SubTask):
            sub_plan = self._sub_plan(plan, st.ktype)
            sub_q = st.goal if iteration == 0 else ref_q
            if not sub_q:
                sub_q = q
            # hints 仅匹配优先类型子任务(类型化 hints 施加到错类型会误导召回)
            st_hints = hints if (hints and not hints.is_empty() and st.ktype == prio_ktype) else None
            try:
                raw, v, k = self._orch._retrieve(
                    sub_plan, [sub_q], domain, level, filters, threshold, hints=st_hints,
                )
            except Exception as e:
                logs.warn(f"[loop] sub_task ktype={st.ktype} recall failed: {e}")
                raw, v, k = [], 0, 0
            return raw, v, k

        merged: List[Dict[str, Any]] = []
        seen: set = set()
        v_total = k_total = 0
        max_workers = max(1, min(len(sub_tasks), 4))
        with _cf.ThreadPoolExecutor(max_workers=max_workers) as ex:
            for raw, v, k in ex.map(_one, sub_tasks):
                v_total += v
                k_total += k
                for it in raw:
                    key = it.get("id") or (it.get("content") or "").strip()[:64]
                    if key and key in seen:
                        continue
                    if key:
                        seen.add(key)
                    merged.append(it)
        return merged, v_total, k_total

    def _single_round(self, q: str, plan, domain: str, level: str, filters,
                      threshold: float, trace,
                      on_round: Optional[Callable[[Dict[str, Any]], None]] = None) -> tuple:
        """降级单轮(enabled=False):行为等价 Phase 4 后 max_retry=0。"""
        import time as _t
        ts = _t.time()
        merged_raw, v_count, k_count = self._orch._retrieve(
            plan, [q], domain, level, filters, threshold, hints=None,
        )
        retrieve_ms = int((_t.time() - ts) * 1000)
        candidates = self._orch._pretrim(merged_raw, self._orch._max_candidates)
        verdict = self._evaluator.evaluate(q, candidates, None)
        kept_by_id = {}
        for k in verdict.kept:
            key = k.get("id") or (k.get("content") or "").strip()
            if key and key not in kept_by_id:
                kept_by_id[key] = k
        last_kept = list(kept_by_id.values())
        trace.rounds.append({
            "iteration": 1, "queries": [q], "candidates": len(candidates),
            "kept": len(verdict.kept), "cumulative_kept": len(last_kept),
            "score": verdict.score, "missing_dims": verdict.missing_dims,
            "sufficient": verdict.sufficient, "degraded": verdict.degraded,
            "hints": {}, "stages": {"retrieve_ms": retrieve_ms}, "plan": plan.to_dict(),
        })
        if on_round:
            try:
                on_round(trace.to_dict())
            except Exception as _oe:
                logs.warn(f"[loop] on_round(single) 回调失败(忽略): {_oe}")
        stats = LoopStats(iterations=1, final_score=verdict.score,
                          score_history=[verdict.score], kept_count=len(last_kept),
                          stop_reason="single_round_disabled", llm_calls=0,
                          stages={"retrieve_ms": retrieve_ms})
        return last_kept, plan, stats