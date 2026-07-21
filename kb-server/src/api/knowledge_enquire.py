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
from rag.search import SearchPipeline
from rag.search.models import (
    SearchRequest,
    VectorScoreWeights,
    Thresholds,
    Filters,
    DateRange,
    SearchItem,
)
from rag.recaller.agentic_rag_orchestrator import AgenticRAGOrchestrator
from .knowledge_domains import normalize_domain, filter_existing_domains
from . import api, v1_ns, result_specification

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


date_range_specification = api.model('RagDateRange', {
    "field": fields.String(required=False, description=_("时间字段：created_at | updated_at"), default="updated_at"),
    "gte": fields.String(required=False, description=_("起始时间(ISO8601)"), default=""),
    "lte": fields.String(required=False, description=_("结束时间(ISO8601)"), default=""),
})

filters_specification = api.model('RagFilters', {
    "tags": fields.List(fields.String, required=False, description=_("标签过滤：完全匹配任一标签"), default=[]),
    "ids": fields.List(fields.String, required=False, description=_("ID 过滤：完全匹配任一 id"), default=[]),
    "metadata": fields.Raw(required=False, description=_("metadata 过滤：JSON 对象，支持嵌套键")),
    "date_range": fields.Nested(date_range_specification, required=False, description=_("时间范围过滤")),
    "milvus_filter": fields.String(required=False, description=_("Milvus 过滤表达式：自定义过滤条件")),
})

rag_search_request_specification = api.model('RagSearchRequest', {
    "query": fields.String(required=True, description=_("查询文本")),
    "mode": fields.String(required=True, description=_("检索模式：direct（向量） | small_to_big（向量从小到大） | keyword（ES关键字） | hybrid（向量+ES RRF融合） | agentic（规划+双通道+LLM评估+改写重试闭环）"), enum=["direct", "small_to_big", "keyword", "hybrid", "agentic"]),
    "domain": fields.String(required=True, description=_("域名（决定集合前缀，如：{domain}_chunk_store）")),
    "level": fields.String(required=False, description=_("direct/keyword/hybrid 模式必填：chunk | segment | qa"), enum=["chunk", "segment", "qa"]),
    "vector_score_weights": fields.Nested(vector_score_weights_specification, required=False, description=_("多向量融合权重（w_t + w_s = 1）")),
    "top_k": fields.Integer(required=False, description=_("direct 模式召回数量（direct默认10）"), default=10),
    "threshold": fields.Float(required=False, description=_("相似度阈值，0..1；仅用于 direct 检索 和 small_to_big 的 qa 层"), default=0.6),
    "rerank": fields.Boolean(required=False, description=_("是否对候选文本进行语义重排序"), default=False),
    "filters": fields.Nested(filters_specification, required=False, description=_("过滤条件：tags/ids/date_range/metadata")),
    # Small-to-Big 额外参数
    "K": fields.Integer(required=False, description=_("Small-to-Big 第1步 Segment 召回K，默认50"), default=50),
    "M": fields.Integer(required=False, description=_("Small-to-Big 第2步 Segment 保留M，默认5"), default=5),
    "N": fields.Integer(required=False, description=_("Small-to-Big 第3步 Chunk 输出N，默认2"), default=2),
})

@v1_ns.route('/knowledge/enquire')
class RagSearchResource(Resource):
    @v1_ns.expect(rag_search_request_specification, validate=False)
    @v1_ns.marshal_with(result_specification)
    @v1_ns.doc(description="检索：direct | small_to_big | keyword | hybrid（向量+ES RRF融合） | agentic（Agentic RAG 闭环，响应附 trace_id）",
               consumes=["application/json"])
    def post(self):
        """
        知识库内容召回接口
        """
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


            f_data = payload.get("filters")
            flt = None
            if isinstance(f_data, dict):
                dr_data = f_data.get("date_range")
                dr = None
                if isinstance(dr_data, dict):
                    field_name = dr_data.get("field") or "created_at"
                    if field_name not in ("created_at", "updated_at"):
                        field_name = "created_at"
                    dr = DateRange(
                        field=field_name,  # type: ignore
                        gte=str(dr_data.get("gte") or ""),
                        lte=str(dr_data.get("lte") or ""),
                    )
                flt = Filters(
                    ids=[str(x) for x in f_data.get("ids", []) if str(x)],
                    tags=[str(x) for x in f_data.get("tags", []) if str(x)],
                    metadata=(f_data.get("metadata") if isinstance(f_data.get("metadata"), dict) else {}),
                    date_range=dr,
                    milvus_filter=(str(f_data.get("milvus_filter")) if f_data.get("milvus_filter") else None),
                )

            domain = str(payload.get("domain") or "").strip()
            if not domain:
                return Result.fail("", 400, _("domain 不能为空")).to_fail_resp()
            # name→code 归一:前端可能传中文显示名(上交所),归一到 code 再喂检索/ES,
            # 避免 ElasticsearchStoreService.__init__→ensure_all 凭空建出 {中文}_*_store 脏索引。
            domain = normalize_domain(conf, domain)
            # 读端点:未落地的域不造伪域索引,直接返回空结果(pipeline/orchestrator 内部会 ensure_all)。
            if not filter_existing_domains(conf, [domain]):
                logs.info(f"enquire: domain={domain} 未落地,返回空结果(不造伪域)")
                return Result.succ1("").set_data({
                    "query": str(payload.get("query") or ""),
                    "mode": (str(payload.get("mode") or "direct")).strip().lower(),
                    "domain": domain,
                    "level": (str(payload.get("level")).strip().lower() if payload.get("level") else "chunk"),
                    "elapsed_ms": 0,
                    "results": [],
                }).to_succ_resp1()

            # ---- mode=agentic：Agentic RAG 闭环（规划→双通道召回→预筛→LLM评估→改写重试→装配） ----
            mode_raw = (str(payload.get("mode") or "direct")).strip().lower()
            if mode_raw == "agentic":
                level_raw = (str(payload.get("level")).strip().lower() if payload.get("level") else "qa")  # type: ignore
                if level_raw not in ("chunk", "segment", "qa"):
                    level_raw = "qa"
                try:
                    orch = AgenticRAGOrchestrator(conf)
                    orch_results = orch.run(
                        query=str(payload.get("query") or ""),
                        domain=domain,
                        level=level_raw,  # type: ignore
                        filters=flt,
                        top_k=int(payload.get("top_k", 10) or 10),
                        threshold=(th.min_score if th is not None else 0.6),
                    )
                    trace_id = orch.last_trace_id()
                    elapsed_ms = orch.last_trace().elapsed_ms if orch.last_trace() else 0
                except Exception as e:
                    logs.error(f"agentic 检索失败：{e}", e)
                    return Result.fail("", 500, str(e)).to_fail_resp()
                items: list = []
                for i, it in enumerate(orch_results or []):
                    content = it.get("content") or ""
                    if not content:
                        continue
                    fn = it.get("filename") or ""
                    cid = ""
                    cids = it.get("chunk_ids")
                    if isinstance(cids, list) and cids:
                        cid = str(cids[0])
                    meta: dict = {"filename": fn, "match_type": "Agentic RAG"}
                    st = str(it.get("source_type") or "")
                    if st:
                        meta["source_type"] = st
                    tcf = it.get("tc_fields")
                    if isinstance(tcf, list) and tcf:
                        meta["tc_fields"] = tcf
                    items.append(SearchItem(
                        id=cid or fn,
                        collection="chunk",
                        score=1.0 - i * 0.001,
                        content=content,
                        summary=None,
                        metadata=meta,
                    ))
                data = {
                    "mode": "agentic",
                    "elapsed_ms": elapsed_ms,
                    "results": [it.to_dict() for it in items],
                    "trace_id": trace_id,
                }
                return Result.succ1("").set_data(data).to_succ_resp1()

            req_obj = SearchRequest(
                query=str(payload.get("query") or ""),
                mode=str(payload.get("mode") or "direct"),  # type: ignore
                domain=domain,
                level=(str(payload.get("level")).strip().lower() if payload.get("level") else None),  # type: ignore
                vector_score_weights=sw,
                top_k=int(payload.get("top_k", 10) or 10),
                thresholds=th,
                rerank=bool(payload.get("rerank", False)),
                filters=flt,
                K=int(payload.get("K")) if payload.get("K") is not None else 50,
                M=int(payload.get("M")) if payload.get("M") is not None else 5,
                N=int(payload.get("N")) if payload.get("N") is not None else 2,
            )

            pipeline = SearchPipeline(conf)
            resp = pipeline.run(req_obj)
            return Result.succ1("").set_data(resp.to_dict()).to_succ_resp1()
        except ValueError as ve:
            logs.error(f"检索参数错误: {str(ve)}", ve)
            return Result.fail("", 400, str(ve)).to_fail_resp()
        except Exception as e:
            # 降级返回错误响应，不抛出异常导致服务崩溃
            logs.error(f"检索失败: {str(e)}", e)
            return Result.fail("", 500, str(e)).to_fail_resp()