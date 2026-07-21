"""
原始文件归档管理接口

- `GET  /api/v1/knowledge/raw/{domain}/{doc_id}` → 下载归档原件（解密后 attachment 返回）。
- `GET  /api/v1/knowledge/raw/list[?domain=]` → 列示归档文件。
- `POST /api/v1/knowledge/raw/delete` body {domain, doc_id} → 级联删除：
    ES(chunk/segment/qa/rule) + MinIO 归档 + Redis 元数据/计数。
    保证 raw 归档 / ES 二者一致。

强一致：seed 缺失/对象不存在/HMAC 校验失败 → 下载返回错误，不回退明文。
级联删除顺序(Phase 5:去向量,无 Milvus)：先删 ES(主存,抛错即整体失败、保留 raw 以重试)
→ raw(MinIO 对象 + Redis 元数据 + 计数回退)。
"""
from flask import Response, request
from flask_restx import Resource, fields
from flask_babel import gettext as _

from commons import logs
from commons.confs import Configer
from objs import Result
from rag.raw_store import RawFileStore, ObfError
from rag.es_store_service import ElasticsearchStoreService
from rag.pg_store_service import PGStoreService
from .knowledge_domains import normalize_domain
from . import api, v1_ns, result_specification

try:
    from urllib.parse import quote
except Exception:  # pragma: no cover
    from urllib import quote  # type: ignore


raw_delete_request_model = v1_ns.model(_('raw delete request model'), {
    "domain": fields.String(required=True, description="知识域"),
    "doc_id": fields.String(required=True, description="文档ID（形如 doc:xxxx）"),
})


@v1_ns.route('/knowledge/raw/<string:domain>/<string:doc_id>')
class KnowledgeRawDownload(Resource):
    @v1_ns.doc(description="下载归档的原始文件（混淆保存，服务端解密后返回）")
    def get(self, domain: str, doc_id: str):
        conf = Configer()
        if not RawFileStore.enabled(conf):
            return {"message": "raw_store 未启用"}, 404
        try:
            store = RawFileStore(conf)
            plain, meta = store.load(domain, doc_id)
        except ObfError as e:
            logs.warn(f"raw_download: 解密失败 domain={domain} doc_id={doc_id}: {e}")
            return {"message": f"归档文件不可读：{e}"}, 410
        except Exception as e:
            logs.warn(f"raw_download: 取回失败 domain={domain} doc_id={doc_id}: {e}")
            return {"message": f"归档文件取回失败：{e}"}, 404

        filename = (meta.filename if meta else "") or f"{doc_id}.bin"
        mime = (meta.mime if meta else "") or "application/octet-stream"
        safe = quote(filename, safe="")
        # Content-Disposition 头必须为 ASCII：filename= 用 ASCII 回退名，
        # 真名（可能含中文）只放 filename*=UTF-8''<percent-encoded>，否则 gunicorn
        # 解析到非 ASCII 字节会丢弃整个响应 → 浏览器「该网页无法正常运作」
        ascii_fallback = filename.encode("ascii", "ignore").decode("ascii").strip() or "rawfile"
        resp = Response(plain, mimetype=mime)
        resp.headers["Content-Disposition"] = f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{safe}"
        resp.headers["Content-Length"] = str(len(plain))
        return resp


@v1_ns.route('/knowledge/raw/list')
class KnowledgeRawList(Resource):
    @v1_ns.marshal_with(result_specification)
    @v1_ns.doc(description="列示归档的原始文件（可选 domain 过滤）")
    def get(self):
        conf = Configer()
        if not RawFileStore.enabled(conf):
            return Result.succ1("").set_data({"enabled": False}).to_succ_resp1()
        domain = (request.args.get("domain") or "").strip() or None
        try:
            store = RawFileStore(conf)
            items = store.list(domain=domain)
        except Exception as e:
            logs.warn(f"raw_list: 列示失败 domain={domain}: {e}")
            return Result.fail("", 500, str(e)).to_fail_resp()
        return Result.succ1("").set_data({"enabled": True, "items": items}).to_succ_resp1()


@v1_ns.route('/knowledge/raw/delete')
class KnowledgeRawDelete(Resource):
    @v1_ns.expect(raw_delete_request_model, validate=False)
    @v1_ns.marshal_with(result_specification)
    @v1_ns.doc(description="级联删除归档文件：Milvus + ES + MinIO 归档 + Redis 元数据/计数，保证三者一致")
    def post(self):
        payload = api.payload or {}
        domain = str((payload or {}).get("domain") or "").strip()
        doc_id = str((payload or {}).get("doc_id") or "").strip()
        if not domain or not doc_id:
            return Result.fail("", 400, "domain/doc_id 不能为空").to_fail_resp()

        conf = Configer()
        # name→code 归一:前端可能传中文显示名(上交所),归一到 code 再喂 ES,
        # 避免 ElasticsearchStoreService.__init__→ensure_all 凭空建出 {中文}_*_store 脏索引。
        domain = normalize_domain(conf, domain)
        if not RawFileStore.enabled(conf):
            return Result.fail("", 404, "raw_store 未启用").to_fail_resp()

        logs.info(f"raw_delete(cascade): domain={domain} doc_id={doc_id}")

        # 1) ES(Phase 5 主存,去向量后无 Milvus)——抛错即整体失败,保留 raw 以重试。
        #    ensure=False:删除无需先建索引,避免对已删/不存在的域凭空造 {domain}_*_store 空索引。
        es_ret: dict
        try:
            ess = ElasticsearchStoreService(conf, domain=domain, ensure=False)
            es_ret = ess.delete_all_by_doc_id(doc_id)
        except Exception as e:
            logs.error(f"raw_delete: ES 删除失败 domain={domain} doc_id={doc_id}: {e}", e)
            return Result.fail("", 500, f"ES 删除失败：{e}").to_fail_resp()

        # 2) raw 归档（MinIO + Redis 元数据 + 计数回退）
        raw_ret: dict
        try:
            store = RawFileStore(conf)
            raw_ret = store.delete(domain, doc_id, decrement_counters=True)
        except Exception as e:
            logs.error(f"raw_delete: 归档删除失败 domain={domain} doc_id={doc_id}: {e}", e)
            raw_ret = {"error": str(e)}

        # 3) PG 结构化四表(Phase4 testcase/api/mapping/qa)+ KG 两表(Phase9a kg_node/kg_edge)
        #    按 doc_id 级联清。delete_by_doc_id 遍历 _TABLE_DEFS 已含 kg 表;PG 未启用或不可用
        #    时跳过(结构化知识降级 ES chunk 时无 PG 行可删)。失败非阻塞:残留孤儿不致命,
        #    但记 error 便于追,因这是删除正确性的关键一环。
        pg_ret: dict
        try:
            pg = PGStoreService(conf, domain=domain)
            if pg.available:
                pg_ret = pg.delete_by_doc_id(doc_id)
            else:
                pg_ret = {"skipped": "pg unavailable"}
        except Exception as e:
            logs.error(f"raw_delete: PG 删除失败 domain={domain} doc_id={doc_id}: {e}", e)
            pg_ret = {"error": str(e)}

        logs.info(
            f"raw_delete(cascade) done domain={domain} doc_id={doc_id} "
            f"es={es_ret} raw={raw_ret} pg={pg_ret}"
        )
        return Result.succ1("").set_data({
            "domain": domain,
            "doc_id": doc_id,
            "es": es_ret,
            "raw": raw_ret,
            "pg": pg_ret,
        }).to_succ_resp1()