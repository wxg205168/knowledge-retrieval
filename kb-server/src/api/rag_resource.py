"""
RAG upload and collections API
"""

from flask import request
from flask_babel import gettext as _
from flask_restx import Resource, fields

from commons import logs
from commons.confs import Configer
from objs import Result
# Services
from rag.es_store_service import list_files_unified
from .knowledge_domains import normalize_domain, filter_existing_domains
from rag.recaller import agentic_recaller
from rag.search.filter_builder import FilterBuilder
from rag.search import SearchPipeline
from rag.recaller.agentic_recaller import AgenticRecaller
from rag.recaller.agentic_rag_orchestrator import AgenticRAGOrchestrator
from rag.search.models import (
    SearchRequest,
    VectorScoreWeights,
    Thresholds,
    Filters,
    DirectResponse,
    SmallToBigResponse,
)
from . import api, agent_ns,  result_specification

# ---- API models
# ---- Search request body models (for Swagger)
vector_score_weights_specification = api.model('RagSummaryWeights', {
    # Each weight pair is represented as a list of two floats in the API:
    #   chunk_weights: [summary_weight, text_weight]
    #   segment_weights: [summary_weight, text_weight]
    #   qa_weights: [query_weight, answer_weight]
    "chunk_weights": fields.List(fields.Float, required=False, description=_("(summary_weight, text_weight) for chunk fusion"), default=[0.5, 0.5]),
    "segment_weights": fields.List(fields.Float, required=False, description=_("(summary_weight, text_weight) for segment fusion"), default=[0.5, 0.5]),
    "qa_weights": fields.List(fields.Float, required=False, description=_("(query_weight, answer_weight) for qa fusion"), default=[0.5, 0.5]),
})



rag_search_request_specification = api.model('RagSearchRequest', {
    "query": fields.String(required=True, description=_("查询文本")),
    "mode": fields.String(required=True, description=_("检索模式：direct（向量） | small_to_big（向量从小到大） | keyword（ES关键字）"), enum=["direct", "small_to_big", "keyword"]),
    "domain": fields.String(required=True, description=_("域名（决定集合前缀，如：{domain}_chunk_store）")),
    "level": fields.String(required=False, description=_("direct/keyword 模式必填：chunk | segment | qa"), enum=["chunk", "segment", "qa"]),
    # "vector_score_weights": fields.Nested(vector_score_weights_specification, required=False, description=_("多向量融合权重（w_t + w_s = 1）")),
    "top_k": fields.Integer(required=False, description=_("direct 模式召回数量（direct默认10）"), default=10),
    "threshold": fields.Float(required=False, description=_("相似度阈值，0..1；仅用于 direct 检索 和 small_to_big 的 qa 层"), default=0.6),
    "rerank": fields.Boolean(required=False, description=_("是否对候选文本进行语义重排序"), default=False),
    "tags": fields.String(required=False, description=_("标签过滤：逗号分隔"), default=""),
    "filenames": fields.String(required=False, description=_("文件名过滤：逗号分隔"), default=""),
    "filter_expr": fields.String(required=False, description=_("Milvus 过滤表达式，若存在将直接作为 milvus filter 使用，忽略 tags 与 filenames"), default=""),
    # # Small-to-Big 额外参数
    # "K": fields.Integer(required=False, description=_("Small-to-Big 第1步 Sentence 召回K，默认50"), default=50),
    # "M": fields.Integer(required=False, description=_("Small-to-Big 第2步 Segment 保留M，默认5"), default=5),
    # "N": fields.Integer(required=False, description=_("Small-to-Big 第3步 Chunk 输出N，默认2"), default=2),
})

rag_recall_request_specification = api.model('RagRecallRequest', {
    "query": fields.String(required=False, description=_("查询文本")),
    # "mode": fields.String(required=True, description=_("检索模式：direct | small_to_big"), enum=["direct", "small_to_big"]),
    "domain": fields.String(required=True, description=_("域名（决定集合前缀，如：{domain}_chunk_store）")),
    # "level": fields.String(required=False, description=_("direct模式必填：chunk | segment | qa"), enum=["chunk", "segment", "qa"]),
    # "vector_score_weights": fields.Nested(vector_score_weights_specification, required=False, description=_("多向量融合权重（w_t + w_s = 1）")),
    # "top_k": fields.Integer(required=False, description=_("direct 模式召回数量（direct默认10）"), default=10),
    "threshold": fields.Float(required=False, description=_("相似度阈值，0..1；仅用于 direct 检索 和 small_to_big 的 qa 层"), default=0.6),
    "smooth_threshold": fields.Float(required=False, description=_("补召平滑阈值，用于 recall_with_llmfilter 的 smoothing_threshold（默认3）"), default=3),
    # "rerank": fields.Boolean(required=False, description=_("是否对候选文本进行语义重排序"), default=False),
    "tags": fields.String(required=False, description=_("标签过滤：逗号分隔"), default=""),
    "filenames": fields.String(required=False, description=_("文件名过滤：逗号分隔"), default=""),
    "filter_expr": fields.String(required=False, description=_("Milvus 过滤表达式，若存在将直接作为 milvus filter 使用，忽略 tags 与 filenames"), default=""),
    "extra_filter_rule": fields.String(required=False, description=_("额外优先过滤规则文本，传递给 recall_with_llmfilter 用于 LLM 过滤提示词"), default=""),
    "query_expand": fields.Boolean(required=False, description=_("是否启用 LLM 查询扩展；默认关闭以提升工作流召回速度"), default=False),
    "strategy": fields.String(required=False, description=_("检索策略：legacy（默认，recall_with_llmfilter） | agentic_v2（规划+双通道+闭环+option A 兜底）"), enum=["legacy", "agentic_v2"], default="legacy"),
    # # Small-to-Big 额外参数
    # "K": fields.Integer(required=False, description=_("Small-to-Big 第1步 Sentence 召回K，默认50"), default=50),
    # "M": fields.Integer(required=False, description=_("Small-to-Big 第2步 Segment 保留M，默认5"), default=5),
    # "N": fields.Integer(required=False, description=_("Small-to-Big 第3步 Chunk 输出N，默认2"), default=2),
})

rag_result_specification = api.inherit('RagResultSpecification', result_specification, {
    "data": fields.List(fields.String, readonly=True, description=_("Simplified id list, e.g. ['chunk:xxxx', 'segment:yyyy']"), default=[]),
    "trace_id": fields.String(readonly=True, description=_("agentic_v2 链路 trace_id；用 POST /rag/trace 凭此取结构化链路。legacy/未持久化时为空串"), default=""),
})

rag_trace_request_specification = api.model('RagTraceRequest', {
    "trace_id": fields.String(required=True, description=_("AgenticRAGOrchestrator run 返回的 trace_id")),
})

rag_trace_result_specification = api.inherit('RagTraceResultSpecification', result_specification, {
    "data": fields.Raw(readonly=True, description=_("结构化链路 trace；不存在/过期时为 null"), default=None),
})

rag_domain_files_request_specification = api.model('RagDomainFilesRequest', {
    "domain": fields.String(required=True, description=_("域名（决定集合前缀，如：{domain}_chunk_store）")),
})

rag_domain_file_item_specification = api.model('RagDomainFileItem', {
    "doc_id": fields.String(readonly=True, description=_("Document ID")),
    "file_name": fields.String(readonly=True, description=_("File name")),
})

rag_domain_files_result_specification = api.inherit('RagDomainFilesResultSpecification', result_specification, {
    "data": fields.List(fields.Nested(rag_domain_file_item_specification), readonly=True, description=_("Domain file list"), default=[]),
})


def _simplify_response(resp, req_obj):
    """
    Normalize pipeline.run response into a flat list of strings formed as "<level>:<content>".

    Rules:
    - direct + chunk/segment/qa => ["chunk:<content>", ...] for that level
    - small_to_big => ["chunk:<content>", "segment:<content>", "qa:<content>", ...] in that order
    """
    def _extract_content_for_level(item, lvl):
        """
        Extract content depending on the result level:
        - chunk/segment: use item.content
        - qa: concatenate item.question and item.answer (if present)
        """
        if lvl in ("chunk", "segment"):
            v = getattr(item, "content", None)
            return v.strip() if isinstance(v, str) and v.strip() else None
        if lvl == "qa":
            q = getattr(item, "question", None)
            a = getattr(item, "answer", None)
            q_str = q.strip() if isinstance(q, str) and q.strip() else ""
            a_str = a.strip() if isinstance(a, str) and a.strip() else ""
            parts = []
            if q_str:
                parts.append(f"question: {q_str}")
            if a_str:
                parts.append(f"answer: {a_str}")
            if parts:
                return " ".join(parts)
            return None
        return None

    def _norm_content(item, lvl, include_prefix=True):
        content = _extract_content_for_level(item, lvl)
        if not content:
            return None
        normalized = " ".join(content.split())
        return f"{lvl}:{normalized}" if include_prefix else normalized

    simplified = []
    mode = (getattr(req_obj, "mode", None) or "direct").lower()
    try:
        if mode in ("direct", "keyword"):
            # direct（向量）与 keyword（ES）均返回 DirectResponse，按 level 提取 content
            level = (getattr(req_obj, "level", None) or "chunk").lower()
            if isinstance(resp, DirectResponse):
                if resp.results:
                    for it in resp.results:
                        content = _norm_content(it, level, False)
                        if content:
                            simplified.append(content)
        elif mode == "small_to_big":
            if isinstance(resp, SmallToBigResponse):
                for lvl, attr in (("chunk", "chunk_results"), ("segment", "segment_results"), ("qa", "qa_results")):
                    results = getattr(resp, attr, None)
                    if results:
                        for it in results:
                            content = _norm_content(it, lvl)
                            if content:
                                simplified.append(content)
        if not simplified:
            return []
    except Exception:
        return []
    return simplified

@agent_ns.route('/rag/recall-raw')
class RagSearchResource(Resource):
    @agent_ns.expect(rag_search_request_specification, validate=False)
    @agent_ns.marshal_with(rag_result_specification)
    @agent_ns.doc(description="检索：direct 或 small_to_big；支持多向量融合与可选重排序",
               consumes=["application/json"])
    def post(self):
        conf = Configer()
        try:
            payload = request.get_json(silent=True) or {}
            if not isinstance(payload, dict):
                payload = {}

            # 将 JSON 直接映射为强类型 dataclass，保持最小改动
            sw_data = payload.get("vector_score_weights")
            sw = None
            if isinstance(sw_data, dict):
                try:
                    def _to_tuple(key, default=(0.5, 0.5)):
                        v = sw_data.get(key)
                        if isinstance(v, (list, tuple)) and len(v) >= 2:
                            return (float(v[0]), float(v[1]))
                        return default
 
                    qa_w = _to_tuple("qa_weights")
                    # chunk_weights / segment_weights accepted for backward compat but ignored
                    sw = VectorScoreWeights(qa_weights=qa_w)
                except Exception:
                    sw = VectorScoreWeights()
            else:
                sw = VectorScoreWeights()

            th_data = payload.get("threshold")
            th = None
            if isinstance(th_data, (int, float, str)):
                try:
                    th_val = float(th_data)
                    th = Thresholds(min_score=th_val)
                except Exception:
                    th = Thresholds(min_score=0.6)
            else:
                th = Thresholds(min_score=0.6)


            filter_expr_raw = payload.get("filter_expr") or ""
            filters_obj = None
            if filter_expr_raw:
                filters_obj = FilterBuilder.build_expr_filter(filter_expr_raw)
                if not filters_obj:
                    filters_obj = Filters()
            else:
                filenames_raw = payload.get("filenames") or ""
                filenames = [name.strip() for name in filenames_raw.split(",") if name.strip()]
                tags_raw = payload.get("tags") or ""
                tags = [tag.strip() for tag in tags_raw.split(",") if tag.strip()]
                filters_obj = FilterBuilder.build_filters_from_filenames_and_tags(filenames, tags) or Filters()

            top_k=int(payload.get("top_k", 16) or 16)
            if top_k > 16: top_k = 16
            domain = str(payload.get("domain") or "").strip()
            if not domain:
                return Result.fail("", 400, "domain 不能为空").to_fail_resp()
            # name→code 归一:前端可能传中文显示名(上交所),归一到 code 再喂检索/ES,
            # 避免 ElasticsearchStoreService.__init__→ensure_all 凭空建出 {中文}_*_store 脏索引。
            domain = normalize_domain(conf, domain)
            # 读端点:未落地的域不造伪域索引,直接返回空结果(SearchPipeline 内部会 ensure_all)。
            if not filter_existing_domains(conf, [domain]):
                logs.info(f"recall-raw: domain={domain} 未落地,返回空结果(不造伪域)")
                return Result.succ("").set_data([]).to_succ_resp()
            req_obj = SearchRequest(
                query=str(payload.get("query") or ""),
                mode=str(payload.get("mode") or "direct"),  # type: ignore
                domain=domain,
                level=(str(payload.get("level")).strip().lower() if payload.get("level") else None),  # type: ignore
                vector_score_weights=sw,
                top_k=top_k,
                thresholds=th,
                rerank=bool(payload.get("rerank", False)),
                filters=filters_obj,
                K=int(payload.get("K")) if payload.get("K") is not None else 50,
                M=int(payload.get("M")) if payload.get("M") is not None else 5,
                N=int(payload.get("N")) if payload.get("N") is not None else 2,
            )

            pipeline = SearchPipeline(conf)
            resp = pipeline.run(req_obj)
            
            simplified = _simplify_response(resp, req_obj)
            return Result.succ("").set_data(simplified).to_succ_resp()
        except ValueError as ve:
            logs.error(f"检索参数错误: {str(ve)}", ve)
            return Result.fail("", 400, str(ve)).to_fail_resp()
        except Exception as e:
            # 降级返回错误响应，不抛出异常导致服务崩溃
            logs.error(f"检索失败: {str(e)}", e)
            return Result.fail("", 500, str(e)).to_fail_resp()

@agent_ns.route('/rag/recall')
class RagSearchResource(Resource):
    @agent_ns.expect(rag_recall_request_specification, validate=False)
    @agent_ns.marshal_with(rag_result_specification)
    @agent_ns.doc(description="检索：strategy=legacy（recall_with_llmfilter） | agentic_v2（规划+双通道+闭环+option A 兜底）；agentic_v2 响应附 trace_id，可凭此调 /rag/trace 取结构化链路",
               consumes=["application/json"])
    def post(self):
        conf = Configer()
        try:
            payload = request.get_json(silent=True) or {}
            if not isinstance(payload, dict):
                payload = {}

            th_data = float(payload.get("threshold", 0.6) or 0.6)
            query = str(payload.get("query") or "")
            domain = str(payload.get("domain") or "").strip()
            if not domain:
                return Result.fail("", 400, "domain 不能为空").to_fail_resp()
            # name→code 归一(见同文件 recall 接口注释)。
            domain = normalize_domain(conf, domain)
            # 读端点:未落地的域不造伪域索引,直接返回空结果(orchestrator/recaller 内部会 ensure_all)。
            if not filter_existing_domains(conf, [domain]):
                logs.info(f"recall: domain={domain} 未落地,返回空结果(不造伪域)")
                return Result.succ("").set_data([]).to_succ_resp()
            level = (str(payload.get("level")).strip().lower() if payload.get("level") else "qa")  # type: ignore
            top_k=int(payload.get("top_k", 10) or 10)
            if top_k > 16: top_k = 16
            
            filter_expr_raw = payload.get("filter_expr") or ""
            filters_obj = None
            if filter_expr_raw:
                filters_obj = FilterBuilder.build_expr_filter(filter_expr_raw)
                if not filters_obj:
                    filters_obj = Filters()
            else:
                filenames_raw = payload.get("filenames") or ""
                filenames = [name.strip() for name in filenames_raw.split(",") if name.strip()]
                tags_raw = payload.get("tags") or ""
                tags = [tag.strip() for tag in tags_raw.split(",") if tag.strip()]
                filters_obj = FilterBuilder.build_filters_from_filenames_and_tags(filenames, tags) or Filters()
            
            # Use agentic_recaller for retrieval
            agentic_recaller = AgenticRecaller(conf)
            smooth_threshold = float(payload.get("smooth_threshold", 3) or 3)
            extra_filter_rule = payload.get("extra_filter_rule") or None
            query_expand_raw = payload.get("query_expand", False)
            query_expand = query_expand_raw if isinstance(query_expand_raw, bool) else str(query_expand_raw).strip().lower() in ("1", "true", "yes", "y", "on")

            # ---- strategy A/B 开关：legacy | agentic_v2 ----
            strat_raw = (str(payload.get("strategy")).strip().lower() if payload.get("strategy") else "")
            if strat_raw not in ("legacy", "agentic_v2"):
                strat_raw = str(conf.find_first_value("$.agentic_rag.orchestrator.default_strategy") or "legacy").strip().lower()
                if strat_raw not in ("legacy", "agentic_v2"):
                    strat_raw = "legacy"
            strategy = strat_raw

            if strategy == "agentic_v2" and query and query.strip():
                # Agentic RAG 闭环：规划→双通道召回→预筛→LLM评估→改写重试→装配（含 option A 兜底）
                orch_results = None
                try:
                    orch = AgenticRAGOrchestrator(conf)
                    orch_results = orch.run(
                        query=query, domain=domain, level=level,
                        filters=filters_obj, top_k=top_k, threshold=th_data,
                    )
                    trace_id = orch.last_trace_id()
                except Exception as e:
                    logs.error(f"agentic_v2 检索失败，降级 legacy：{e}", e)
                    orch_results = None
                    trace_id = ""
                if orch_results is not None:
                    simplified = []
                    for item in orch_results:
                        filename = item.get("filename", "")
                        content = item.get("content", "")
                        if not content:
                            continue
                        simplified.append(f"{filename}: {content}" if filename else content)
                    resp_body, status = Result.succ("").set_data(simplified).to_succ_resp()
                    if trace_id:
                        resp_body["trace_id"] = trace_id
                    return resp_body, status
                # orch_results is None ⇒ 异常降级，继续走 legacy 链路

            # If query is None or empty, use recall_with_sliding_window_filter
            if not query or not query.strip():
                resp = agentic_recaller.recall_with_sliding_window_filter(
                    task_context="",  # Empty task_context when query is None
                    domain=domain,
                    filters=filters_obj,
                    extra_filter_rule=extra_filter_rule,
                    cfg=conf,
                    window_size=3,
                    step_size=1,
                )
            else:
                resp = agentic_recaller.recall_with_llmfilter(
                    task_context=query,
                    domain=domain,
                    level=level,
                    cfg=conf,
                    filters=filters_obj,
                    threshold=th_data,
                    top_k=top_k,
                    smoothing_threshold=smooth_threshold,
                    extra_filter_rule=extra_filter_rule,
                    query_expand=query_expand,
                )
            
            simplified = []
            try:
                if resp and isinstance(resp, list):
                    for item in resp:
                        filename = item.get("filename", "")
                        content = item.get("content", "") 
                        if not content:
                            continue
                        simplified.append(f"{filename}: {content}" if filename else content)
                if not simplified:
                    simplified = []
            except Exception:
                simplified = []
            return Result.succ("").set_data(simplified).to_succ_resp()
        except ValueError as ve:
            logs.error(f"检索参数错误: {str(ve)}", ve)
            return Result.fail("", 400, str(ve)).to_fail_resp()
        except Exception as e:
            # 降级返回错误响应，不抛出异常导致服务崩溃
            logs.error(f"检索失败: {str(e)}", e)
            return Result.fail("", 500, str(e)).to_fail_resp()


@agent_ns.route('/rag/trace')
class RagTraceResource(Resource):
    @agent_ns.expect(rag_trace_request_specification, validate=False)
    @agent_ns.marshal_with(rag_trace_result_specification)
    @agent_ns.doc(description="凭 trace_id 取 Agentic RAG 闭环的结构化链路 trace（plan_history/rounds/final_count/elapsed_ms）",
                  consumes=["application/json"])
    def post(self):
        try:
            payload = request.get_json(silent=True) or {}
            if not isinstance(payload, dict):
                payload = {}
            trace_id = str(payload.get("trace_id") or "").strip()
            if not trace_id:
                return Result.fail("", 400, "trace_id 不能为空").to_fail_resp()
            conf = Configer()
            trace = AgenticRAGOrchestrator.fetch_trace(trace_id, conf)
            if trace is None:
                return Result.fail("", 404, f"trace 不存在或已过期: {trace_id}").to_fail_resp()
            return Result.succ("").set_data(trace).to_succ_resp()
        except Exception as e:
            logs.error(f"trace 查询失败: {str(e)}", e)
            return Result.fail("", 500, str(e)).to_fail_resp()


@agent_ns.route('/rag/domains/files')
class RagDomainFilesResource(Resource):
    @agent_ns.expect(rag_domain_files_request_specification, validate=False)
    @agent_ns.marshal_with(rag_domain_files_result_specification)
    @agent_ns.doc(description="查询指定 domain 在 Milvus chunk 层中的文件列表（仅返回 doc_id 和 file_name）",
                  consumes=["application/json"])
    def post(self):
        try:
            payload = request.get_json(silent=True) or {}
            if not isinstance(payload, dict):
                payload = {}

            domain = str(payload.get("domain") or "").strip()

            if not domain:
                return Result.fail("", 400, _("域名不能为空")).to_fail_resp()

            conf = Configer()
            # name→code 归一,避免中文域凭空 ensure_all 出脏索引(见同文件 recall 接口注释)。
            domain = normalize_domain(conf, domain)
            # 读端点:未落地的域返回空集,不造伪域索引。
            if not filter_existing_domains(conf, [domain]):
                logs.info(f"rag domain 文件列表: domain={domain} 未落地,返回空集")
                return Result.succ("").set_data([]).to_succ_resp()
            # 跨 ES+PG 聚合(RULE/结构化文件不落 chunk_store,纯扫 chunk 恒空)。
            raw = list_files_unified(conf, domain)
            files = [{"doc_id": f.get("doc_id"), "file_name": f.get("file_name")} for f in raw]

            logs.info(f"rag domain 文件列表查询完成 domain={domain} files={len(files)}")
            return Result.succ("").set_data(files).to_succ_resp()
        except Exception as e:
            logs.error(f"rag domain 文件列表查询失败: {str(e)}", e)
            return Result.fail("", 500, str(e)).to_fail_resp()
