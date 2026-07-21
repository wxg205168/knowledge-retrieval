"""
智能问答接口（RAG 的 Generation 步）

- `POST /api/v1/knowledge/answer` body {query, domains:[...], level?, top_k?, threshold?}
    同步跑 Agentic RAG 闭环（每域）→ 合并 kept → 分配全局引用号 [1]..[n] → 组装 citations；
    起**后台线程**流式生成回答（token 落 Redis 列表 `answer:stream:{session_id}`）；
    立即返回 {session_id, citations, trace_ids, status}。
    retrieval 为空 → status="no_evidence"，不起生成线程。
- `GET  /api/v1/knowledge/answer/stream?session_id=&offset=` → 增量拉取 token 片段 + done/final。
- `GET  /api/v1/knowledge/answer/trace?session_id=` → 合并 trace（各域 trace_ids + generation 段）。

流式交付复用 ingest_log_capture 的 list+offset 范式；后台线程复用 split_document_tasks_new 范式。
"""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

from flask import request
from flask_restx import Resource, fields
from flask_babel import gettext as _

from commons import logs
from commons.confs import Configer
from commons.redis_builder import StrRedisBuilder
from objs import Result

from rag.recaller.agentic_rag_orchestrator import AgenticRAGOrchestrator
from rag.answer.answer_generator import AnswerGenerator
from rag.answer.claim_verifier import ClaimVerifier
from rag.answer.answer_stream_capture import publish_chunk, publish_event, fetch_chunks
from rag.answer.query_reformulator import QueryReformulator

from . import api, v1_ns, result_specification
from .knowledge_domains import list_available_domains, load_domain_maps, resolve_domain_code


# ---- Swagger models ----
answer_request_specification = api.model('AnswerRequest', {
    "query": fields.String(required=True, description=_("用户问题")),
    "domains": fields.List(fields.String, required=True, description=_("目标领域列表（决定集合前缀）；跨域时传多个")),
    "level": fields.String(required=False, description=_("检索层级：chunk | segment | qa（默认 qa）"), enum=["chunk", "segment", "qa"], default="qa"),
    "top_k": fields.Integer(required=False, description=_("每域召回数量，默认 10"), default=10),
    "threshold": fields.Float(required=False, description=_("相似度阈值 0..1，默认 0.6"), default=0.6),
    "boost_domain": fields.String(required=False, description=_("低置信领域检测时，在该 domains 范围内给该领域作重排加权（提权、不硬过滤）；未传/不在 domains 内时忽略")),
    "knowledge_types": fields.List(fields.String, required=False, description=_("知识类型路由：RULE|TESTCASE|QA|API|MAPPING。由 /answer/reformulate 顺带分类得到；传入则按类型路由检索，未传则后端自分类"), enum=["RULE", "TESTCASE", "QA", "API", "MAPPING"]),
})

answer_stream_specification = api.model('AnswerStream', {
    "session_id": fields.String(required=True, description=_("问答会话 ID")),
    "offset": fields.Integer(required=False, description=_("已拉取 offset，从该位置增量返回"), default=0),
})

reformulate_history_specification = api.model('ReformulateHistory', {
    "query": fields.String(required=True, description=_("上一轮提问")),
    "answer": fields.String(required=True, description=_("上一轮回答摘要（≤600 字），仅作指代参考")),
})

reformulate_request_specification = api.model('ReformulateRequest', {
    "query": fields.String(required=True, description=_("当前问题")),
    "history": fields.List(fields.Nested(reformulate_history_specification), required=False,
                            description=_("上一轮历史，当前固定 0 或 1 条；为空表示首轮")),
})


direct_request_specification = api.model('DirectAnswerRequest', {
    "query": fields.String(required=True, description=_("用户问题（直答不检索知识库）")),
})


def _gen_answer_trace_key(session_id: str) -> str:
    return f"rag:answer:trace:{session_id}"


def _persist_answer_trace(session_id: str, trace: Dict[str, Any], ttl: int = 24 * 3600) -> None:
    try:
        r = StrRedisBuilder().instance
        r.set(_gen_answer_trace_key(session_id), json.dumps(trace, ensure_ascii=False), ex=ttl)
    except Exception as e:
        logs.warn(f"[answer] trace 持久化失败 session={session_id}: {e}")


def _fetch_answer_trace(session_id: str) -> Optional[Dict[str, Any]]:
    try:
        r = StrRedisBuilder().instance
        raw = r.get(_gen_answer_trace_key(session_id))
        if not raw:
            return None
        s = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        return json.loads(s)
    except Exception:
        return None


def _merge_kept_to_citations(
    per_domain_kept: List[tuple],
    domains: List[str],
    boost_domain: Optional[str],
    conf: Configer,
    domain_names: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """
    合并各域已跑完的 kept 候选，去重，按 score 降序，分配全局引用号 [1]..[n]。
    per_domain_kept: [(domain, kept_list), ...]（orch.run 已完成）。
    citations item: {n, domain, domain_name, filename, chunk_id, source_id, source_type, chapter_path, content, score}

    boost_domain：在全局合并排序前给该 domain 候选加小幅 score bonus（提权、不硬过滤）。
    """
    boost = (boost_domain or "").strip()
    boost_bonus = 0.0
    if boost and boost in domains:
        answer_cfg = conf.find_first_value("$.answer") or {}
        boost_bonus = float(answer_cfg.get("boost_domain_bonus", 0.05) or 0.0)

    citations: List[Dict[str, Any]] = []
    seen_chunk: set = set()
    for d, kept in per_domain_kept:
        for it in (kept or []):
            content = (it.get("content") or "").strip()
            if not content:
                continue
            cids = it.get("chunk_ids")
            cid = ""
            if isinstance(cids, list) and cids:
                cid = str(cids[0])
            source_id = str(it.get("source_id") or cid or "")
            source_type = str(it.get("source_type") or "")
            chapter_path = str(it.get("chapter_path") or "")
            score = float(it.get("score") or 0.0)
            # P7-B:多子任务召回会混来源类型,去重键含 source_type,避免不同类型撞 content 前缀或 id 形态。
            dedup_key = f"{source_type}::{cid}" if cid else f"{source_type}::{content[:64]}"
            if dedup_key in seen_chunk:
                continue
            seen_chunk.add(dedup_key)
            # boost_domain 加权：同范围内的该域候选提权（不硬过滤，不改变检索范围）
            if boost_bonus > 0.0 and d == boost:
                score += boost_bonus
            citations.append({
                "domain": d,
                "domain_name": (domain_names or {}).get(d, d),
                "filename": it.get("filename") or "",
                "chunk_id": cid,
                "source_id": source_id,
                "source_type": source_type,
                "chapter_path": chapter_path,
                "content": content,
                "score": score,
            })
            # TESTCASE：透传结构化字段，供前端按表格展示
            if source_type == "TESTCASE":
                tcf = it.get("tc_fields")
                if isinstance(tcf, list) and tcf:
                    citations[-1]["tc_fields"] = tcf
    # 按分数降序排序后分配全局引用号
    citations.sort(key=lambda c: c["score"], reverse=True)
    for i, c in enumerate(citations, start=1):
        c["n"] = i
    return citations


# ---- 测试用例：LLM 语义筛选 + 直出用例详情（不写总结） ----
# 检索回来的用例可能很多（如 80 条），用户要的是"用例详情"而非 LLM 加工后的总结。
# 故对纯 TESTCASE 检索结果：先让 LLM 按语义判断哪些与用户问题相关（剔除不合适的），
# 再把筛选后用例的结构化字段以 markdown 表格直出为答案。仅当用户明确要求"总结/归纳"时
# 才回落到既有 LLM 生成（写成一段总结）。

_SUMMARY_INTENT_RE = re.compile(r"总结|概括|归纳|汇总|概述|综述|帮我总结|总结一下|归纳一下|概括一下")


def _is_summary_intent(query: str) -> bool:
    return bool(_SUMMARY_INTENT_RE.search(query or ""))


def _is_testcase_only(citations: List[Dict[str, Any]]) -> bool:
    if not citations:
        return False
    return all(str(c.get("source_type") or "") == "TESTCASE" for c in citations)


def _tc_field(c: Dict[str, Any], label: str) -> str:
    for f in (c.get("tc_fields") or []):
        if str(f.get("label") or "") == label:
            return str(f.get("value") or "")
    return ""


def _llm_filter_testcases(conf: Configer, query: str, citations: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """LLM 语义筛选：从检索到的用例中保留与用户问题相关者，剔除不合适的。
    失败/不可用/结果为空时回落到原列表（宁可多留不误删）。"""
    if not citations:
        return citations
    try:
        from rag.llm_client import get_chat_openai_with_json_retry
        from langchain_core.messages import SystemMessage, HumanMessage
        client = get_chat_openai_with_json_retry(conf)
    except Exception as e:
        logs.warn(f"_llm_filter_testcases: LLM 客户端不可用: {e}")
        return citations
    if not client:
        return citations

    cand: Dict[str, str] = {}
    for c in citations:
        n = c.get("n")
        scenario = _tc_field(c, "场景") or str(c.get("chapter_path") or "")
        purpose = _tc_field(c, "目的")
        cand[str(n)] = f"场景:{(scenario or '')[:60]} | 目的:{(purpose or '')[:80]}"

    guide = (
        "你是测试用例相关性判定专家。给定用户问题和一批测试用例的摘要（编号->场景/目的），"
        "判断哪些用例与用户问题直接相关（能对应/回答用户所问场景）。\n"
        "- 按业务语义判断，不局限于字面匹配：用户问「普通交易」则保留主板A股买入、中小板股票买入、"
        "创业板股票买入、国债买入等具体普通交易类型用例；用户问「深交所普通交易」则保留场景涉及"
        "深圳证券交易所普通交易（含集中竞价/连续竞价/收盘竞价时段、合法/非法数量委托等）的用例，"
        "剔除明显无关的（如其他交易所、其他业务类别、与问题语义不符的）。\n"
        "- 只能从给定候选编号中选，不得臆造编号。\n"
        "- 若拿不准或多数相关，倾向保留（宁可多留不误删）。\n"
        "- 输出要求：先给出简短推理，最后一行严格返回一个 JSON 数组，仅包含相关用例的编号"
        "（如 [1,3,5]）；若全部相关则全部返回。"
    )
    user = (
        f"用户问题：{query}\n\n"
        f"待判定用例（编号->摘要）：\n{json.dumps(cand, ensure_ascii=False)}"
    )
    try:
        parsed = client.invoke([SystemMessage(content=guide), HumanMessage(content=user)])
    except Exception as e:
        logs.warn(f"_llm_filter_testcases: LLM invoke 失败: {e}")
        return citations
    if not isinstance(parsed, list) or not parsed:
        return citations
    keep: set = set()
    for x in parsed:
        try:
            keep.add(int(str(x).strip()))
        except Exception:
            continue
    filtered = [c for c in citations if c.get("n") in keep]
    if not filtered:
        return citations
    logs.info(f"[answer] testcase LLM 筛选: retrieved={len(citations)} kept={len(filtered)} kept_n={sorted(keep)}")
    return filtered

def _tc_cell(s: str) -> str:
    """pipe 表格单元格文本：转义 |，换行转 <br>（前端表格单元格内折行，
    保留步骤/预期的子步骤分行可读性；pipe 行仍为单行不破坏表格结构）。"""
    v = str(s or "").strip()
    return (v.replace("|", "\\|")
             .replace("\r\n", "<br>").replace("\r", "<br>").replace("\n", "<br>"))


def _testcase_full_table(rows: List[Dict[str, Any]], num_fn) -> str:
    """同一用例多步骤合并为横向表：首行字段名，其后每步一行；# + 出现的非空字段(固定顺序
    场景/目的/前提/步骤/预期)做列，字段在每行重复。num_fn(c, j)->str 给 # 列文本
    （详情路径用 [n] 引用徽标，列举路径用步序号）。无 tc_fields 的行回退用 content。"""
    labels = ["场景", "目的", "前提", "步骤", "预期"]
    present = [lab for lab in labels if any(_tc_field(c, lab) for c in rows)]
    has_struct = bool(present) and any((c.get("tc_fields") or []) for c in rows)
    cols = (["#"] + present) if has_struct else ["#", "内容"]
    out = ["| " + " | ".join(cols) + " |",
           "| " + " | ".join("---" for _ in cols) + " |"]
    for j, c in enumerate(rows, start=1):
        if has_struct:
            cells = [num_fn(c, j)] + [_tc_cell(_tc_field(c, lab)) for lab in present]
        else:
            cells = [num_fn(c, j), _tc_cell(c.get("content") or "")]
        cells = (cells + [""] * len(cols))[:len(cols)]
        out.append("| " + " | ".join(cells) + " |")
    return "\n".join(out)


def _testcase_details_answer(citations: List[Dict[str, Any]], total_retrieved: int) -> str:
    """把筛选后的用例按 case_id(source_id) 聚合：每用例一个小标题 + 一张横向表
    （字段名做表头、每个步骤一行、# 列为 [n] 引用），比逐步骤一张竖表更紧凑、步骤天然换行。"""
    parts = [
        f"已从 {total_retrieved} 条检索用例中按语义筛选出 {len(citations)} 条相关用例，详情如下：",
        "",
    ]
    # 按 source_id(case_id) 聚合，保持首次出现顺序；无 case_id 的各自成块
    groups: List[List[Dict[str, Any]]] = []
    idx: Dict[str, int] = {}
    for c in citations:
        key = str(c.get("source_id") or "")
        if key and key in idx:
            groups[idx[key]].append(c)
        else:
            idx[key] = len(groups)
            groups.append([c])
    for grp in groups:
        first = grp[0]
        title = (_tc_field(first, "场景")
                 or str(first.get("chapter_path") or first.get("filename") or f"用例 {first.get('n')}"))
        parts.append(f"### {title}")
        parts.append("")
        parts.append(_testcase_full_table(grp, lambda c, j: f"[{c.get('n')}]"))
        parts.append("")
    return "\n".join(parts).strip()


def _finalize_testcase_answer(
    session_id: str,
    query: str,
    all_citations: List[Dict[str, Any]],
    filtered: List[Dict[str, Any]],
    trace_ids: List[str],
    retrieval_ms: int,
    filter_ms: int,
) -> None:
    """测试用例分支的降级兜底：最终 LLM 不可用时，用代码模板直出用例详情表。
    主路径已改为最终 LLM 生成(table_testcase)；此函数仅在 LLM 不可用/筛选为空时回退，
    answer_kind 标注 testcase_details_fallback 以与主路径区分。"""
    answer = _testcase_details_answer(filtered, total_retrieved=len(all_citations))
    audit = {"unsupported_count": 0, "unsupported_sentences": [], "valid_count": len(filtered)}
    publish_chunk(
        session_id,
        text=answer,
        done=True,
        final={
            "answer_full": answer,
            "audit": audit,
            "claim_verification": {},
            "generation_ms": 0,
            "filter_ms": filter_ms,
            "error": None,
            "answer_kind": "testcase_details_fallback",
        },
    )
    trace = {
        "session_id": session_id,
        "query": query,
        "trace_ids": trace_ids,
        "retrieval_ms": retrieval_ms,
        "filter_ms": filter_ms,
        "generation": {
            "answer_full": answer,
            "citations_count": len(filtered),
            "audit": audit,
            "claim_verification": {},
            "generation_ms": 0,
            "filter_ms": filter_ms,
            "error": None,
            "total_ms": filter_ms,
            "answer_kind": "testcase_details_fallback",
        },
        "elapsed_ms": retrieval_ms + filter_ms,
    }
    _persist_answer_trace(session_id, trace)


def _run_retrieval_generation_thread(
    session_id: str,
    query: str,
    domains: List[str],
    tids: Dict[str, str],
    level: str,
    top_k: int,
    threshold: float,
    boost_domain: Optional[str],
    knowledge_types: Optional[List[str]],
    conf: Configer,
    domain_names: Optional[Dict[str, str]] = None,
) -> None:
    """后台线程：逐域 Agentic RAG 检索（每轮 on_trace 下发 trace 事件）→ 合并 citations 事件
    → 无证据下发 no_evidence → 否则复用 _run_generation_thread 流式生成。"""
    t0 = time.time()
    per_domain_kept: List[tuple] = []
    trace_ids: List[str] = []
    for d in domains:
        try:
            orch = AgenticRAGOrchestrator(conf, trace_id=tids.get(d, ""))
            kept = orch.run(
                query=query, domain=d, level=level,
                top_k=top_k, threshold=threshold,
                knowledge_types=knowledge_types,
                on_trace=lambda tr, dd=d: publish_event(
                    session_id, "trace", {"domain": dd, "trace": tr}
                ),
            )
            tid = orch.last_trace_id()
            if tid:
                trace_ids.append(f"{d}::{tid}")
        except Exception as e:
            logs.error(f"[answer] domain={d} agentic 检索失败：{e}", e)
            continue
        per_domain_kept.append((d, kept or []))

    retrieval_ms = int((time.time() - t0) * 1000)
    citations = _merge_kept_to_citations(per_domain_kept, domains, boost_domain, conf, domain_names)

    if not citations:
        publish_event(session_id, "no_evidence", {}, done=True)
        _persist_answer_trace(session_id, {
            "session_id": session_id, "query": query, "trace_ids": trace_ids,
            "retrieval_ms": retrieval_ms,
            "generation": {"answer_full": "", "citations_count": 0, "audit": {}, "error": "no_evidence"},
            "elapsed_ms": retrieval_ms,
        })
        return

    # 测试用例（纯 TESTCASE 检索）：先经检索期 LLM(_llm_filter_testcases)按语义筛选/收窄，
    # 再统一走最终 LLM 生成转置表格（table_testcase）；最终 LLM 不可用时回退代码模板表。
    # 检索期筛选耗时记 filter_ms，不计入 generation_ms。用户要求"总结/归纳"时落 prose(下方 else 分支)。
    if _is_testcase_only(citations) and not _is_summary_intent(query):
        t_filter = time.time()
        filtered = _llm_filter_testcases(conf, query, citations)
        filter_ms = int((time.time() - t_filter) * 1000)
        publish_event(session_id, "citations", {"citations": citations})
        gen = AnswerGenerator(conf)
        if gen.enabled and filtered:
            _run_generation_thread(session_id, query, filtered, trace_ids, conf, retrieval_ms,
                                   answer_form="table_testcase", retrieval_total=len(filtered),
                                   filter_ms=filter_ms, max_context_chunks=30)
        else:
            _finalize_testcase_answer(session_id, query, citations, filtered, trace_ids,
                                      retrieval_ms, filter_ms)
        return

    # 下发证据列表，随后复用既有生成线程（token 走 publish_chunk，结束 done=True+final）
    publish_event(session_id, "citations", {"citations": citations})
    _run_generation_thread(session_id, query, citations, trace_ids, conf, retrieval_ms)


# ---- 计数意图短路(Plan A)----
# "统计/多少/几个/数量 ... 用例/接口/表/问答" 类问句,RAG(召回样本→LLM 计数)结构上算不准
# (LLM 只看 max_context_chunks 截断后的证据)。这里直接对 PG 结构化表精确 COUNT + 抽样引用,
# 绕过 RAG 闭环,返回"共 N 条" + 样本 citation + trace。
# 收紧计数关键词:去掉误命中高的弱词(统计→"统计字段";几个→口语;数量→"申报数量"字段名),
# 只保留明确计数语义的:多少/几条/条数/共有/总数/计数。宁可漏触发(回落 RAG),不要把
# "总数字段是什么"这类误判成计数问句。
_COUNT_INTENT_RE = re.compile(r"多少|几条|条数|共有|总数|计数")
# 非计数疑问尾:命中计数词但句尾是"是什么/有哪些/怎么样/是什么意思"等解释类疑问 → 不是计数,
# 落回 RAG。避免"总数字段是什么"被 _COUNT_INTENT_RE 命中后误短路。
_COUNT_NEG_TAIL_RE = re.compile(r"(是什么|有哪些|怎么样|是什么意思|指什么|什么意思|含义|定义)[？?。\.]?$")
# 计数问句的知识类型推断(无 knowledge_types 时按关键词推断目标类型)
_COUNT_KTYPE_HINTS: List[tuple] = [
    ("TESTCASE", re.compile(r"用例|场景|测试")),
    ("API",      re.compile(r"接口|报文|applid|应用标识|消息")),
    ("MAPPING",  re.compile(r"表结构|数据库表|映射|表有|表的字段|有哪些字段")),
    ("QA",       re.compile(r"问答|常见问题|qa")),
]
# 可精确计数的类型(RULE 在 ES,不走此短路)
_COUNTABLE = {"TESTCASE", "API", "MAPPING", "QA"}
_KTYPE_LABEL = {"TESTCASE": "测试用例", "API": "接口条目", "MAPPING": "表/字段", "QA": "问答"}


# ---- 列举意图短路(Plan A 的并列分支)----
# "返回/列出/列举/导出/全部/所有 ... 用例/接口/表/问答" 类问句,用户要的是"整张清单"
# 而非按检索词评分后的 top_k 截断。这里直接对 PG 结构化表全量取数(list_structured,不评分、
# 不过滤),绕过 RAG 闭环与 recall_* 的 top_k 上限,返回完整列表 + 每条引用。
# 计数意图(_COUNT_INTENT_RE)在入口先于本短路判定,故"返回全部用例多少条"走计数;
# "有哪些类/分类/种类"是分类语义(走 API narrative/KG),不是列举,排除。
_LIST_INTENT_RE = re.compile(r"返回|列出|列举|导出|列表|清单|全部|所有")
_LIST_NEG_RE = re.compile(r"有哪些类|有那些类|有哪些种类|有哪些类型|分类|类别|种类")
# 列举目标类型推断:复用计数短路的关键词提示表(用例/接口/表/问答)。
_LISTABLE = {"TESTCASE", "API", "MAPPING", "QA"}


def _detect_list_target(query: str, knowledge_types: Optional[List[str]]) -> Optional[str]:
    """判定是否列举意图 + 目标知识类型。返回单个 ktype 或 None(不短路,回落 RAG)。
    - 必须含列举关键词(返回/列出/全部/所有...),否则 None。
    - 命中分类语义(有哪些类/分类/种类)→ 不是列举,None(走 API narrative/KG)。
    - knowledge_types 恰好 1 个可列类型 → 直接用;含多个(歧义)→ None。
    - knowledge_types 为空 → 按问句关键词推断;推断不出 → None。
    """
    q = query or ""
    if not _LIST_INTENT_RE.search(q):
        return None
    if _LIST_NEG_RE.search(q):
        return None
    kts = [k for k in (knowledge_types or []) if k in _LISTABLE]
    if kts:
        return kts[0] if len(kts) == 1 else None  # 多类型歧义 → 不短路
    ql = q.lower()
    for ktype, pat in _COUNT_KTYPE_HINTS:
        if pat.search(ql):
            return ktype
    return None


def _testcase_grouped_answer(citations: List[Dict[str, Any]]) -> str:
    """列举意图:按 case_id 聚合用例(一个用例一个块),每块一个标题 + 目的/前提简介 +
    一张横向步骤表(表头 '# | 步骤 | 预期',每步一行)。比逐 step 一块更紧凑,
    贴合"返回所有用例"=返回所有用例(而非所有步骤行)。"""
    # 按 case_id 聚合,保持出现顺序;无 case_id 的行各自成块
    groups: List[tuple] = []  # (case_id, scenario, [rows])
    idx: Dict[str, int] = {}
    for c in citations:
        cid = str(c.get("case_id") or "")
        scen = _tc_field(c, "场景") or str(c.get("scenario") or c.get("chapter_path") or "")
        if cid and cid in idx:
            groups[idx[cid]][2].append(c)
        else:
            idx[cid] = len(groups)
            groups.append((cid, scen, [c]))
    parts: List[str] = []
    for i, (cid, scen, rows) in enumerate(groups, start=1):
        title = scen or str(rows[0].get("title") or f"用例 {i}")
        # 标题用「i.」而非「[i]」：避免前端把 [1] 当成引用徽标（这里 i 是用例序号、非引用号）
        parts.append(f"### {i}. {title}")
        parts.append("")
        parts.append(_testcase_full_table(rows, lambda c, j: f"[{c.get('n')}]"))
        parts.append("")
    return "\n".join(parts).strip()


def _list_answer_text(target_ktype: str, citations: List[Dict[str, Any]],
                      total: int, by_domain: Dict[str, int],
                      domain_names: Optional[Dict[str, str]] = None) -> str:
    """构造列举意图的直出答案(不走 LLM 生成)。TESTCASE 按 case 分组列表;
    API/MAPPING/QA 列标题清单(完整 citations 随事件下发,前端可展开)。"""
    label = _KTYPE_LABEL.get(target_ktype, target_ktype)
    shown = len(citations)
    # 若展示条数 < 检索总数，说明经 LLM 按提问筛选过：文案体现筛选结果
    if shown < total:
        head = f"已按提问从 {total} 条中筛选出 {shown} 条{label}。"
        # by_domain 为检索时统计，筛选后已失真；从筛选结果重算（若有 domain 字段）
        recalc: Dict[str, int] = {}
        for c in citations:
            d = c.get("domain") or ""
            if d:
                recalc[d] = recalc.get(d, 0) + 1
        by_domain = recalc or by_domain
    else:
        head = f"共列出 {total} 条{label}。"
    dom_line = ", ".join(
        f"{(domain_names or {}).get(d, d)}({d}): {c} 条" for d, c in by_domain.items()
    ) if by_domain else ""
    if dom_line:
        head += f"\n按域: {dom_line}"
    body = ""
    if target_ktype == "TESTCASE":
        body = _testcase_grouped_answer(citations)
    elif target_ktype == "API":
        lines = []
        for c in citations:
            mt = c.get("msg_type") or ""
            fn = c.get("title") or c.get("content", "")[:40]
            lines.append(f"- [{c.get('n')}] {mt} {fn}".rstrip())
        body = "\n".join(lines)
    elif target_ktype == "MAPPING":
        lines = []
        for c in citations:
            lines.append(f"- [{c.get('n')}] {c.get('title') or c.get('content', '')[:40]}".rstrip())
        body = "\n".join(lines)
    elif target_ktype == "QA":
        lines = []
        for c in citations:
            q = str(c.get("title") or "")[:80]
            a = str(c.get("content") or "").replace("\n", " ")[:80]
            lines.append(f"- [{c.get('n')}] Q: {q}\n  A: {a}")
        body = "\n".join(lines)
    return (head + "\n\n" + body).strip() if body else head


def _run_list(
    query: str,
    domains: List[str],
    target_ktype: str,
    conf: Configer,
    domain_names: Optional[Dict[str, str]] = None,
) -> (List[Dict[str, Any]], Dict[str, Any]):
    """对每个域跑 pg.list_structured(target_ktype),汇总全量引用(全局编号)。
    返回 (citations, list_info)。list_info = {total, by_domain}。
    """
    from rag.pg_store_service import PGStoreService, pg_enabled
    _struct = conf.find_first_value("$.agentic_rag.structured") or {}
    limit = int(_struct.get("list_top_k", 5000))
    total = 0
    by_domain: Dict[str, int] = {}
    raw: List[Dict[str, Any]] = []
    for d in domains:
        try:
            if not pg_enabled(conf):
                break
            pg = PGStoreService(conf, domain=d)
            if not pg.available:
                continue
            items = pg.list_structured(target_ktype, limit=limit)
            for it in items:
                it["_domain"] = d
                raw.append(it)
            by_domain[d] = len(items)
            total += len(items)
        except Exception as e:
            logs.error(f"[answer/list] domain={d} list_structured({target_ktype}) 失败: {e}", e)
            continue
    citations: List[Dict[str, Any]] = []
    for i, it in enumerate(raw, start=1):
        d = it.pop("_domain", "")
        citations.append({
            "n": i,
            "domain": d,
            "domain_name": (domain_names or {}).get(d, d),
            "filename": it.get("filename") or "",
            "chunk_id": "",
            "source_id": str(it.get("source_id") or ""),
            "source_type": str(it.get("source_type") or target_ktype),
            "chapter_path": it.get("chapter_path") or "",
            "content": (it.get("content") or "").strip(),
            "title": it.get("title") or "",
            "score": float(it.get("score") or 1.0),
            **{k: v for k, v in it.items()
               if k not in {"filename", "source_id", "source_type", "chapter_path",
                            "content", "title", "score", "id"}},
        })
    info = {"total": total, "by_domain": by_domain}
    return citations, info


def _run_list_thread(
    session_id: str,
    query: str,
    target_ktype: str,
    citations: List[Dict[str, Any]],
    list_info: Dict[str, Any],
    conf: Configer,
    retrieval_ms: int,
    domain_names: Optional[Dict[str, str]] = None,
) -> None:
    """后台线程:列举意图统一收口到最终 LLM 生成(输入=全部检索结果+问题，一次调用)。
    不再单独跑选取 LLM——把检索全部结果 + 问题一次性发给最终 LLM，由它自己按问题选取并生成表格。
    (模型 256K 上下文可装下全量；未来超限由模型自行截断。)最终 LLM 不可用时回退 _list_answer_text 模板。"""
    t0 = time.time()
    total = int(list_info.get("total") or 0)
    by_domain = list_info.get("by_domain") or {}
    # evidence = 检索的全部结果(全量下发到证据面板，供用户核对 LLM 的选取/处理)；
    # 最终 LLM 拿全量 citations 生成展示表(由 LLM 按问题选取)。两者分离。
    publish_event(session_id, "citations", {"citations": citations})

    form_by_ktype = {
        "TESTCASE": "table_testcase",
        "API": "table_api",
        "MAPPING": "table_mapping",
        "QA": "table_qa",
    }
    answer_form = form_by_ktype.get(target_ktype, "prose")
    gen = AnswerGenerator(conf)
    if gen.enabled and citations:
        _run_generation_thread(
            session_id, query, citations, [], conf, retrieval_ms,
            answer_form=answer_form, retrieval_total=total,
            filter_ms=0, max_context_chunks=10000,
        )
        return

    # 降级：最终 LLM 不可用 → 代码模板直出(_list_answer_text)
    out_citations = citations
    answer_full = _list_answer_text(target_ktype, out_citations, total, by_domain, domain_names)
    publish_chunk(session_id, text=answer_full, done=True, final={
        "answer_full": answer_full,
        "list_ktype": target_ktype,
        "list_total": total,
        "list_by_domain": by_domain,
        "citations_count": len(out_citations),
        "generation_ms": 0,
        "error": None,
        "answer_kind": "list_structured_fallback",
    })
    trace = {
        "session_id": session_id,
        "query": query,
        "trace_ids": [],
        "retrieval_ms": retrieval_ms,
        "list": {
            "answer_full": answer_full,
            "list_ktype": target_ktype,
            "list_total": total,
            "list_by_domain": by_domain,
            "citations_count": len(out_citations),
            "total_ms": int((time.time() - t0) * 1000),
            "answer_kind": "list_structured_fallback",
        },
        "elapsed_ms": retrieval_ms,
    }
    _persist_answer_trace(session_id, trace)


def _detect_count_target(query: str, knowledge_types: Optional[List[str]]) -> Optional[str]:
    """判定是否计数意图 + 目标知识类型。返回单个 ktype 或 None(不短路)。
    - 必须含计数关键词,否则 None。
    - 句尾是解释类疑问(是什么/有哪些/怎么样等)→ 不是计数,None(回落 RAG)。
    - knowledge_types 恰好 1 个可计类型 → 直接用;含多个可计类型(歧义)→ None。
    - knowledge_types 为空 → 按问句关键词推断;推断不出 → None。
    """
    if not _COUNT_INTENT_RE.search(query or ""):
        return None
    if _COUNT_NEG_TAIL_RE.search((query or "").strip()):
        return None
    kts = [k for k in (knowledge_types or []) if k in _COUNTABLE]
    if kts:
        return kts[0] if len(kts) == 1 else None  # 多类型计数歧义 → 不短路
    # 无 knowledge_types → 推断
    ql = (query or "").lower()
    for ktype, pat in _COUNT_KTYPE_HINTS:
        if pat.search(ql):
            return ktype
    return None


def _run_count(
    query: str,
    domains: List[str],
    target_ktype: str,
    conf: Configer,
    domain_names: Optional[Dict[str, str]] = None,
) -> (List[Dict[str, Any]], Dict[str, Any]):
    """对每个域跑 pg.count_*(target_ktype),汇总计数 + 抽样引用(全局编号)。
    返回 (citations, count_info)。count_info = {total, by_domain, matched_terms}。
    """
    from rag.pg_store_service import PGStoreService, pg_enabled
    total = 0
    by_domain: Dict[str, int] = {}
    matched_terms: List[str] = []
    raw_samples: List[Dict[str, Any]] = []
    for d in domains:
        try:
            if not pg_enabled(conf):
                break
            pg = PGStoreService(conf, domain=d)
            if not pg.available:
                continue
            if target_ktype == "TESTCASE":
                r = pg.count_testcase(query)
            elif target_ktype == "API":
                r = pg.count_interface(query)
            elif target_ktype == "MAPPING":
                r = pg.count_mapping(query)
            else:
                r = pg.count_qa(query)
            total += int(r.get("count") or 0)
            by_domain[d] = int(r.get("count") or 0)
            if r.get("matched_terms") and not matched_terms:
                matched_terms = list(r["matched_terms"])
            for s in (r.get("sample") or []):
                s["_domain"] = d
                raw_samples.append(s)
        except Exception as e:
            logs.error(f"[answer/count] domain={d} count_{target_ktype} 失败: {e}", e)
            continue

    # 抽样引用分配全局编号(最多 8 条,跨域合并)
    citations: List[Dict[str, Any]] = []
    for i, s in enumerate(raw_samples[:8], start=1):
        d = s.pop("_domain", "")
        citations.append({
            "n": i,
            "domain": d,
            "domain_name": (domain_names or {}).get(d, d),
            "filename": s.get("filename") or "",
            "chunk_id": "",
            "source_id": str(s.get("source_id") or ""),
            "source_type": str(s.get("source_type") or target_ktype),
            "chapter_path": s.get("chapter_path") or "",
            "content": (s.get("content") or "").strip(),
            "score": float(s.get("score") or 1.0),
        })
    info = {"total": total, "by_domain": by_domain, "matched_terms": matched_terms}
    return citations, info


def _run_count_thread(
    session_id: str,
    query: str,
    target_ktype: str,
    citations: List[Dict[str, Any]],
    count_info: Dict[str, Any],
    conf: Configer,
    retrieval_ms: int,
    domain_names: Optional[Dict[str, str]] = None,
) -> None:
    """后台线程:计数意图统一收口到最终 LLM 生成(输入=问题+计数结果+样本)。
    计数结果(总数/按域)作为附加上下文喂给最终 LLM，由其自然复述；最终 LLM 不可用时回退模板。"""
    t0 = time.time()
    label = _KTYPE_LABEL.get(target_ktype, target_ktype)
    total = int(count_info.get("total") or 0)
    by_domain = count_info.get("by_domain") or {}
    matched = count_info.get("matched_terms") or []
    filter_txt = " ".join(matched) if matched else query.strip()
    # 按域拆分计数描述
    parts: List[str] = []
    for d, c in by_domain.items():
        dn = (domain_names or {}).get(d, d)
        parts.append(f"{dn}({d}): {c} 条")
    domain_line = ", ".join(parts) if parts else ""
    # 样本 citation 通过事件下发(证据面板)
    publish_event(session_id, "citations", {"citations": citations})

    count_note = f"【计数结果】关于「{filter_txt}」的{label}共 {total} 条。"
    if domain_line:
        count_note += f" 按域: {domain_line}。"
    count_note += " 以下为抽样证据(编号即证据前的 [n])，请在回答中引用样本编号。"

    gen = AnswerGenerator(conf)
    if gen.enabled:
        _run_generation_thread(
            session_id, query, citations, [], conf, retrieval_ms,
            answer_form="count", context_note=count_note,
        )
        return

    # 降级：最终 LLM 不可用 → 代码模板直出计数
    answer_full = f"关于「{filter_txt}」的{label}共 {total} 条。"
    if domain_line:
        answer_full += f"\n按域: {domain_line}"
    if citations:
        sample_line = "; ".join(f"[{c['n']}] {c.get('chapter_path') or c.get('content','')[:24]}" for c in citations[:5])
        answer_full += f"\n样本: {sample_line}"
    # 流式发布(一次性给全量文本,前端逐字渲染)
    publish_chunk(session_id, text=answer_full, done=True, final={
        "answer_full": answer_full,
        "count": total,
        "count_by_domain": by_domain,
        "count_ktype": target_ktype,
        "matched_terms": matched,
        "citations_count": len(citations),
        "generation_ms": 0,
        "error": None,
        "answer_kind": "count_fallback",
    })
    trace = {
        "session_id": session_id,
        "query": query,
        "trace_ids": [],
        "retrieval_ms": retrieval_ms,
        "count": {
            "answer_full": answer_full,
            "count": total,
            "count_by_domain": by_domain,
            "count_ktype": target_ktype,
            "matched_terms": matched,
            "citations_count": len(citations),
            "total_ms": int((time.time() - t0) * 1000),
            "answer_kind": "count_fallback",
        },
        "elapsed_ms": retrieval_ms,
    }
    _persist_answer_trace(session_id, trace)


def _run_generation_thread(
    session_id: str,
    query: str,
    citations: List[Dict[str, Any]],
    trace_ids: List[str],
    conf: Configer,
    retrieval_ms: int,
    answer_form: str = "prose",
    retrieval_total: Optional[int] = None,
    filter_ms: int = 0,
    max_context_chunks: Optional[int] = None,
    context_note: Optional[str] = None,
) -> None:
    """后台线程：最终大模型处理（输入 = 问题 + 检索结果）→ 流式落 Redis → 写合并 trace。
    answer_form 决定输出形态；retrieval_total 用于大列表"共N条/列前K条"声明；
    context_note 为附加上下文（如计数结果）；filter_ms 为检索期 LLM(筛选/选取)耗时，单独记录，不计入 generation_ms。"""
    t0 = time.time()
    gen = AnswerGenerator(conf)
    audit: Dict[str, Any] = {}
    final_answer = ""
    gen_result: Dict[str, Any] = {}

    if not gen.enabled:
        publish_chunk(session_id, text="（回答生成未启用：LLM 不可用）", done=True,
                      final={"error": "answer generation disabled", "answer_form": answer_form})
        return

    try:
        gen_result = gen.generate_stream(
            query=query,
            citations=citations,
            on_chunk=lambda txt: publish_chunk(session_id, text=txt),
            answer_form=answer_form,
            retrieval_total=retrieval_total,
            max_context_chunks=max_context_chunks,
            context_note=context_note,
        )
        final_answer = gen_result.get("answer_full") or ""
        valid_count = gen_result.get("valid_count") or len(citations)
        try:
            audit = AnswerGenerator.audit_faithfulness(final_answer, valid_count)
        except Exception as ae:
            audit = {"error": str(ae)}
        # P7-A:声明级忠实度核验(NLI)。规则 audit 只查有无/越界引用,
        # claim verification 进一步判定引用是否真正支持该论断,堵金融幻觉。
        claim_verification: Dict[str, Any] = {}
        try:
            cv = ClaimVerifier(conf)
            if cv.enabled:
                claim_verification = cv.verify(final_answer, citations)
        except Exception as ce:
            claim_verification = {"enabled": True, "degraded": True, "error": str(ce)}
        publish_chunk(
            session_id,
            text="",
            done=True,
            final={
                "answer_full": final_answer,
                "audit": audit,
                "claim_verification": claim_verification,
                "generation_ms": gen_result.get("generation_ms"),
                "filter_ms": filter_ms,
                "answer_form": answer_form,
                "error": gen_result.get("error"),
            },
        )
    except Exception as e:
        logs.error(f"[answer] 生成线程异常 session={session_id}: {e}", e)
        publish_chunk(session_id, text="", done=True,
                      final={"error": str(e), "answer_full": final_answer, "filter_ms": filter_ms,
                            "answer_form": answer_form})

    # 写合并 trace
    trace = {
        "session_id": session_id,
        "query": query,
        "trace_ids": trace_ids,
        "retrieval_ms": retrieval_ms,
        "filter_ms": filter_ms,
        "generation": {
            "answer_full": final_answer,
            "citations_count": len(citations),
            "audit": audit,
            "claim_verification": claim_verification,
            "generation_ms": gen_result.get("generation_ms"),
            "filter_ms": filter_ms,
            "answer_form": answer_form,
            "error": gen_result.get("error"),
            "total_ms": int((time.time() - t0) * 1000),
        },
        "elapsed_ms": retrieval_ms + filter_ms + (gen_result.get("generation_ms") or 0),
    }
    _persist_answer_trace(session_id, trace)


def _run_direct_thread(
    session_id: str,
    query: str,
    conf: Configer,
) -> None:
    """后台线程：大模型直答（不检索知识库）→ 流式落 Redis。复用 answer_stream_capture 的 session 维度。"""
    gen = AnswerGenerator(conf)
    if not gen.enabled:
        publish_chunk(session_id, text="（大模型直答未启用：LLM 不可用）", done=True,
                      final={"error": "direct answer generation disabled"})
        return
    try:
        result = gen.generate_direct_stream(
            query=query,
            on_chunk=lambda txt: publish_chunk(session_id, text=txt),
        )
        publish_chunk(
            session_id,
            text="",
            done=True,
            final={
                "answer_full": result.get("answer_full") or "",
                "generation_ms": result.get("generation_ms"),
                "error": result.get("error"),
            },
        )
    except Exception as e:
        logs.error(f"[answer/direct] 直答线程异常 session={session_id}: {e}", e)
        publish_chunk(session_id, text="", done=True,
                      final={"error": str(e), "answer_full": ""})


@v1_ns.route('/knowledge/answer')
class KnowledgeAnswerResource(Resource):
    @v1_ns.expect(answer_request_specification, validate=False)
    @v1_ns.marshal_with(result_specification)
    @v1_ns.doc(description="智能问答：Agentic RAG 检索 → 流式生成带引用回答。响应立即返回 session_id+citations，回答经 /knowledge/answer/stream 流式拉取",
               consumes=["application/json"])
    def post(self):
        conf = Configer()
        try:
            payload = request.get_json(silent=True) or {}
            if not isinstance(payload, dict):
                payload = {}
            query = str(payload.get("query") or "").strip()
            domains_raw = payload.get("domains") or []
            domains_raw = [str(d).strip() for d in domains_raw if str(d).strip()]
            # 防御性 name→code 归一:前端可能传中文显示名(上交所),统一归一到小写 code(sse)
            # 再检索,避免 PG _validate_domain 拒中文致结构化四类静默 0 命中。
            # 同步取 code2name,供展示边界(citations/生成上下文)做 code→中文映射。
            _domain_aliases, _domain_names = load_domain_maps(conf)
            domains = [resolve_domain_code(d, _domain_aliases) for d in domains_raw]
            if not query:
                return Result.fail("", 400, "query 不能为空").to_fail_resp()
            if not domains:
                return Result.fail("", 400, "domains 不能为空").to_fail_resp()
            level = str(payload.get("level") or "qa").strip().lower()
            if level not in ("chunk", "segment", "qa"):
                level = "qa"
            top_k = int(payload.get("top_k", 10) or 10)
            threshold = float(payload.get("threshold", 0.6) or 0.6)
            # 可选 boost_domain：低置信领域检测时前端传，在该 domains 范围内给该域加权（不硬过滤）；
            # 未传 / 不在 domains 内 / 未实现时忽略，等价于普通全领域检索。
            boost_domain = str(payload.get("boost_domain") or "").strip()
            if boost_domain:
                # boost_domain 同样可能传中文,归一到 code 再做范围判断
                boost_domain = resolve_domain_code(boost_domain, _domain_aliases)
            if boost_domain and boost_domain not in domains:
                # 不在检索范围内则无加权对象，直接忽略（不报错、不扩 domains）
                boost_domain = ""
                logs.info("[answer] boost_domain 不在 domains 内，忽略加权")

            # 可选 knowledge_types：知识类型路由（来自 /answer/reformulate）。规整为大写、去重、过滤非法。
            kt_raw = payload.get("knowledge_types") or []
            knowledge_types: List[str] = []
            if isinstance(kt_raw, list):
                _valid = {"RULE", "TESTCASE", "QA", "API", "MAPPING"}
                _seen = set()
                for t in kt_raw:
                    if isinstance(t, str):
                        tt = t.strip().upper()
                        if tt in _valid and tt not in _seen:
                            _seen.add(tt)
                            knowledge_types.append(tt)

            t0 = time.time()
            # 计数意图短路(Plan A):统计/多少/几条+单一可计类型 → 直接 PG COUNT,绕过 RAG 闭环。
            # PG 不可用时不短路:count_* 全靠 PG,无 PG 会得到"共 0 条"的假结果,应回落 RAG(_merge_and_number)。
            count_target = _detect_count_target(query, knowledge_types or None)
            from rag.pg_store_service import pg_enabled as _pg_enabled_for_count
            if count_target and not _pg_enabled_for_count(conf):
                logs.info(f"[answer] 计数短路检测到 ktype={count_target} 但 PG 未启用,回落 RAG")
                count_target = None
            if count_target:
                count_citations, count_info = _run_count(
                    query, domains, count_target, conf, domain_names=_domain_names,
                )
                retrieval_ms = int((time.time() - t0) * 1000)
                session_id = uuid.uuid4().hex[:12]
                th = threading.Thread(
                    target=_run_count_thread,
                    args=(session_id, query, count_target, count_citations, count_info,
                          conf, retrieval_ms, _domain_names),
                    daemon=True,
                )
                th.start()
                data = {
                    "session_id": session_id,
                    "citations": count_citations,
                    "trace_ids": [],
                    "status": "count",
                    "count": int(count_info.get("total") or 0),
                    "count_by_domain": count_info.get("by_domain") or {},
                    "count_ktype": count_target,
                    "matched_terms": count_info.get("matched_terms") or [],
                    "retrieval_ms": retrieval_ms,
                    "boost_domain": boost_domain or None,
                    "knowledge_types": knowledge_types or None,
                }
                logs.info(
                    f"[answer] 计数短路 ktype={count_target} total={count_info.get('total')} "
                    f"by_domain={count_info.get('by_domain')} matched={count_info.get('matched_terms')}"
                )
                return Result.succ1("").set_data(data).to_succ_resp1()

            # 列举意图短路:返回/列出/全部 + 单一可列类型 → PG 全量取数,绕过 RAG 与 top_k 截断。
            # PG 不可用不短路(否则假空列表)。计数意图已在上面先行判定,此处只接非计数的列举问句。
            list_target = _detect_list_target(query, knowledge_types or None)
            if list_target and not _pg_enabled_for_count(conf):
                logs.info(f"[answer] 列举短路检测到 ktype={list_target} 但 PG 未启用,回落 RAG")
                list_target = None
            if list_target:
                list_citations, list_info = _run_list(
                    query, domains, list_target, conf, domain_names=_domain_names,
                )
                retrieval_ms = int((time.time() - t0) * 1000)
                session_id = uuid.uuid4().hex[:12]
                th = threading.Thread(
                    target=_run_list_thread,
                    args=(session_id, query, list_target, list_citations, list_info,
                          conf, retrieval_ms, _domain_names),
                    daemon=True,
                )
                th.start()
                data = {
                    "session_id": session_id,
                    "citations": list_citations,
                    "trace_ids": [],
                    "status": "list",
                    "list_ktype": list_target,
                    "list_total": int(list_info.get("total") or 0),
                    "list_by_domain": list_info.get("by_domain") or {},
                    "retrieval_ms": retrieval_ms,
                    "boost_domain": boost_domain or None,
                    "knowledge_types": knowledge_types or None,
                }
                logs.info(
                    f"[answer] 列举短路 ktype={list_target} total={list_info.get('total')} "
                    f"by_domain={list_info.get('by_domain')}"
                )
                return Result.succ1("").set_data(data).to_succ_resp1()

            # 正常 QA：检索改为后台逐域执行（每轮 trace 事件实时下发），立即返回 session_id + trace_ids。
            # citations 不再同步返回，改由 /answer/stream 的 "citations" 事件下发；无证据由 "no_evidence" 事件下发。
            session_id = uuid.uuid4().hex[:12]
            tids = {d: uuid.uuid4().hex[:12] for d in domains}
            trace_ids = [f"{d}::{tids[d]}" for d in domains]
            th = threading.Thread(
                target=_run_retrieval_generation_thread,
                args=(session_id, query, domains, tids, level, top_k, threshold,
                      boost_domain or None, knowledge_types or None, conf, _domain_names),
                daemon=True,
            )
            th.start()

            data = {
                "session_id": session_id,
                "citations": [],
                "trace_ids": trace_ids,
                "status": "retrieving",
                "retrieval_ms": None,
                "boost_domain": boost_domain or None,
                "knowledge_types": knowledge_types or None,
            }
            return Result.succ1("").set_data(data).to_succ_resp1()
        except ValueError as ve:
            logs.error(f"[answer] 参数错误: {ve}", ve)
            return Result.fail("", 400, str(ve)).to_fail_resp()
        except Exception as e:
            logs.error(f"[answer] 失败: {e}", e)
            return Result.fail("", 500, str(e)).to_fail_resp()


@v1_ns.route('/knowledge/answer/stream')
class KnowledgeAnswerStreamResource(Resource):
    @v1_ns.expect(answer_stream_specification, validate=False)
    @v1_ns.marshal_with(result_specification)
    @v1_ns.doc(description="增量拉取回答流：返回 offset 之后的 token 片段 + 新 offset + finished + final(audit)",
               consumes=["application/json"])
    def get(self):
        try:
            session_id = str(request.args.get("session_id") or "").strip()
            offset = int(request.args.get("offset") or 0)
            if not session_id:
                return Result.fail("", 400, "session_id 不能为空").to_fail_resp()
            data = fetch_chunks(session_id, offset)
            return Result.succ1("").set_data(data).to_succ_resp1()
        except Exception as e:
            logs.error(f"[answer stream] 失败: {e}", e)
            return Result.fail("", 500, str(e)).to_fail_resp()


@v1_ns.route('/knowledge/answer/trace')
class KnowledgeAnswerTraceResource(Resource):
    @v1_ns.expect(answer_stream_specification, validate=False)
    @v1_ns.marshal_with(result_specification)
    @v1_ns.doc(description="凭 session_id 取智能问答合并 trace（各域 trace_ids + generation 段）",
               consumes=["application/json"])
    def get(self):
        try:
            session_id = str(request.args.get("session_id") or "").strip()
            if not session_id:
                return Result.fail("", 400, "session_id 不能为空").to_fail_resp()
            trace = _fetch_answer_trace(session_id)
            if trace is None:
                return Result.fail("", 404, f"trace 不存在或未生成: {session_id}").to_fail_resp()
            return Result.succ1("").set_data(trace).to_succ_resp1()
        except Exception as e:
            logs.error(f"[answer trace] 失败: {e}", e)
            return Result.fail("", 500, str(e)).to_fail_resp()


@v1_ns.route('/knowledge/answer/reformulate')
class KnowledgeAnswerReformulateResource(Resource):
    @v1_ns.expect(reformulate_request_specification, validate=False)
    @v1_ns.marshal_with(result_specification)
    @v1_ns.doc(description="追问改写 + 领域检测 + 查询类型：判定当前问题是否承接上文（是则补全为独立完整问题），"
                           "并顺带检测问题最相关的业务领域与知识类型(RULE|TESTCASE|QA|API|MAPPING)。"
                           "失败/缺字段时静默回退"
                           "（原问题、is_followup=false、detected_domain=null、domain_confidence=null、knowledge_types=[]）",
               consumes=["application/json"])
    def post(self):
        """
        请求体：{query, history: [{query, answer}]}（history 当前固定 0 或 1 条）
        响应 data：{query, is_followup, detected_domain, domain_confidence, knowledge_types, intent}
        """
        conf = Configer()
        try:
            payload = request.get_json(silent=True) or {}
            if not isinstance(payload, dict):
                payload = {}
            query = str(payload.get("query") or "").strip()
            if not query:
                return Result.fail("", 400, "query 不能为空").to_fail_resp()

            history_raw = payload.get("history") or []
            if not isinstance(history_raw, list):
                history_raw = []
            # 规整 history：每条取 query/answer 字符串，过滤掉既无问题又无回答的空项
            history: List[Dict[str, Any]] = []
            for h in history_raw:
                if not isinstance(h, dict):
                    continue
                hq = str(h.get("query") or "").strip()
                ha = str(h.get("answer") or "").strip()
                if not hq and not ha:
                    continue
                history.append({"query": hq, "answer": ha})
                # 目前只取最近 1 轮（前端约定），防御性只保留首条
                break

            # 候选领域来自 /domains 同源（避免凭空输出不存在的领域名）
            try:
                candidate_domains = list_available_domains(conf)
            except Exception as de:
                logs.warn(f"[answer reformulate] 候选领域获取失败，降级为空集：{de}")
                candidate_domains = []

            reformulator = QueryReformulator(conf)
            result = reformulator.reformulate(
                query=query, history=history, candidate_domains=candidate_domains,
            )

            data = {
                "query": result.get("query") or query,
                "is_followup": bool(result.get("is_followup")),
                "detected_domain": result.get("detected_domain"),
                "domain_confidence": result.get("domain_confidence"),
                "knowledge_types": result.get("knowledge_types") or [],
                "intent": result.get("intent") or "",
            }
            return Result.succ1("").set_data(data).to_succ_resp1()
        except Exception as e:
            logs.error(f"[answer reformulate] 失败: {e}", e)
            # 任何异常都回退到原问题，绝不阻塞前端
            query = str((request.get_json(silent=True) or {}).get("query") or "").strip()
            data = {
                "query": query,
                "is_followup": False,
                "detected_domain": None,
                "domain_confidence": None,
                "knowledge_types": [],
                "intent": "",
            }
            return Result.succ1("").set_data(data).to_succ_resp1()


@v1_ns.route('/knowledge/answer/direct')
class KnowledgeAnswerDirectResource(Resource):
    @v1_ns.expect(direct_request_specification, validate=False)
    @v1_ns.marshal_with(result_specification)
    @v1_ns.doc(description="大模型直答：不检索知识库，由 LLM 直接处理用户问题并流式生成。"
                           "响应立即返回 session_id，回答经 /knowledge/answer/stream 流式拉取（与 RAG 复用同一轮询接口）",
               consumes=["application/json"])
    def post(self):
        conf = Configer()
        try:
            payload = request.get_json(silent=True) or {}
            if not isinstance(payload, dict):
                payload = {}
            query = str(payload.get("query") or "").strip()
            if not query:
                return Result.fail("", 400, "query 不能为空").to_fail_resp()

            session_id = "d" + uuid.uuid4().hex[:11]
            th = threading.Thread(
                target=_run_direct_thread,
                args=(session_id, query, conf),
                daemon=True,
            )
            th.start()

            data = {
                "session_id": session_id,
                "status": "generating",
            }
            return Result.succ1("").set_data(data).to_succ_resp1()
        except Exception as e:
            logs.error(f"[answer direct] 失败: {e}", e)
            return Result.fail("", 500, str(e)).to_fail_resp()