"""
RAG delete API - delete knowledge corpus from ES store (Phase 5:去向量,不再删 Milvus)
"""
import json
from typing import List, Optional, Dict, Any

from flask_restx import Resource, fields
from flask_babel import gettext as _
from flask import request

from commons import logs
from objs import Result
from . import api, v1_ns, result_specification

from commons.confs import Configer
from rag.es_store_service import ElasticsearchStoreService
from rag.search.filter_builder import FilterBuilder
from rag.pg_store_service import PGStoreService
from rag.raw_store import RawFileStore
from .knowledge_domains import normalize_domain

# API models
knowledge_del_request_model = v1_ns.model(_('knowledge del request model'), {
    "request_id": fields.String(readonly=False, description=_('Request ID,the same as the "request_id" in the request'), default=""),
    "domain": fields.String(required=False, description="Knowledge domain (optional)"),
    "filenames": fields.List(fields.String, required=False, description="List of filenames to delete (with or without extension)"),
    "tags": fields.List(fields.String, required=False, description="Optional list of tags to narrow deletion"),
})

@v1_ns.route('/knowledge/del')
class KnowledgeDel(Resource):
    @v1_ns.expect(knowledge_del_request_model, validate=False)
    @v1_ns.marshal_with(result_specification)
    @v1_ns.doc(description="Delete knowledge corpus from ES store by filenames and/or tags")
    def post(self):
        """
        知识库删除接口
        """
        payload = api.payload or {}
        logs.info(f"开始处理知识删除请求 Content-Type={request.content_type}")
        request_id = payload.get("request_id")
        domain = payload.get("domain")
        filenames = payload.get("filenames") or []
        tags = payload.get("tags") or []

        logs.info(f"knowledge_del: request_id={request_id} domain={domain} filenames={filenames} tags={tags}")

        try:
            conf = Configer()

            # name→code 归一:前端可能传中文显示名(上交所),归一到 code 再喂 ES,
            # 避免 ElasticsearchStoreService.__init__→ensure_all 凭空建出 {中文}_*_store 脏索引。
            if domain:
                domain = normalize_domain(conf, domain)
            else:
                # 无 domain 时原先 IndicesManager(domain="") 会试图建空前缀全局索引失败被吞,
                # 静默返回 deleted=0。改为显式 400,要求调用方指定域(级联清 PG/raw 须按域)。
                return Result.fail(request_id, 400, "domain 必填(按域级联清理 PG/raw/KG)").to_fail_resp()
            if not filenames and not tags:
                return Result.fail(request_id, 400, "filenames 和 tags 至少传一项").to_fail_resp()

            # 删除前先按 filters 收集命中 doc_id,供 PG/raw 级联(删完就收不到了)。
            filters_built = FilterBuilder.build_filters_from_filenames_and_tags(
                filenames=filenames or [], tags=tags or [])
            ess = ElasticsearchStoreService(conf, domain=domain)
            doc_ids = ess.collect_doc_ids_by_filter(filters_built) if filters_built else []
            logs.info(f"knowledge_del: domain={domain} filenames={filenames} tags={tags} doc_ids={doc_ids}")

            # 1) ES:chunk/segment/qa/rule/narrative 五索引按 filter 批删。
            es_deleted = 0
            try:
                es_deleted = ess.delete_by_filenames_and_tags(filenames=filenames, tags=tags)
                logs.info(f"knowledge_del: deleted from ES count={es_deleted}")
            except Exception as es_exc:
                logs.error(f"knowledge_del: ES deletion failed: {es_exc}", es_exc)

            # 2) 按命中的 doc_id 级联清 raw 归档(MinIO + Redis 元数据/计数)。
            raw_ret: dict = {"skipped": "no doc_ids"}
            if doc_ids and RawFileStore.enabled(conf):
                try:
                    store = RawFileStore(conf)
                    raw_ret = {}
                    for did in doc_ids:
                        try:
                            raw_ret[did] = store.delete(domain, did, decrement_counters=True)
                        except Exception as e:
                            logs.error(f"knowledge_del: raw 删除失败 doc_id={did}: {e}", e)
                            raw_ret[did] = {"error": str(e)}
                except Exception as e:
                    logs.error(f"knowledge_del: raw_store 初始化失败: {e}", e)
                    raw_ret = {"error": str(e)}

            # 3) 按命中的 doc_id 级联清 PG 结构化四表 + KG 两表(Phase9a)。delete_by_doc_id
            #    遍历 _TABLE_DEFS(含 kg_node/kg_edge)。PG 不可用时跳过(结构化降级 ES 时无 PG 行)。
            pg_ret: dict = {"skipped": "no doc_ids or pg unavailable"}
            if doc_ids:
                try:
                    pg = PGStoreService(conf, domain=domain)
                    if pg.available:
                        pg_ret = {}
                        for did in doc_ids:
                            pg_ret[did] = pg.delete_by_doc_id(did)
                    else:
                        pg_ret = {"skipped": "pg unavailable"}
                except Exception as e:
                    logs.error(f"knowledge_del: PG 删除失败 domain={domain}: {e}", e)
                    pg_ret = {"error": str(e)}

            return Result.succ1(request_id).set_data({
                "deleted": es_deleted,
                "es_deleted": es_deleted,
                "doc_ids": doc_ids,
                "raw": raw_ret,
                "pg": pg_ret,
            }).to_succ_resp1()
        except Exception as exc:  # pragma: no cover
            logs.error(f"knowledge_del failed: {exc}", exc)
            return Result.fail(request_id, 500, str(exc)).to_fail_resp()