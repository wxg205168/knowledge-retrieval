"""
RAG upload and collections API
"""

import json
from typing import Any, Dict, List, Optional

from flask_babel import gettext as _
from flask_restx import Resource, fields

from commons import logs
from commons.confs import Configer
from commons.redis_builder import StrRedisBuilder
from objs import Result
# Services
from rag.es_store_service import ElasticsearchStoreService, IndicesManager, list_domains_from_indices, list_files_unified
from . import api, v1_ns, result_specification


# ---- 领域元数据存储（Redis）----
# 领域名（code）仍由 Milvus/ES 集合前缀决定；中文名/描述作为元数据存 Redis，
# 供 /domains 返回与 reformulate 领域检测喂给 LLM（代码→含义）。无 TTL，持久。
_DOMAIN_META_KEY_PREFIX = "kb:domain:meta:"

# 存量领域（部署时已存在的集合）的默认中文元数据——仅当 Redis 无对应元数据时作兜底，
# 首次被 list_available_domains 读到时回填进 Redis，之后以 Redis 为权威。
_DEFAULT_DOMAIN_META: Dict[str, Dict[str, str]] = {
    "sse": {"code": "sse", "name": "上交所",
            "desc": "上海证券交易所上市、交易、披露规则"},
    "szse": {"code": "szse", "name": "深交所",
             "desc": "深圳证券交易所（含创业板）上市、交易、披露规则"},
    "bse": {"code": "bse", "name": "北交所",
            "desc": "北京证券交易所上市、交易、披露规则"},
}


def _domain_meta_key(code: str) -> str:
    return f"{_DOMAIN_META_KEY_PREFIX}{code}"


def _redis_instance():
    try:
        return StrRedisBuilder().instance
    except Exception as e:
        logs.warn(f"[domain_meta] Redis 不可用，元数据降级为内存兜底：{e}")
        return None


def get_domain_meta(conf: Configer, code: str) -> Optional[Dict[str, str]]:
    """读取单个领域元数据；Redis 缺失返回 None。"""
    r = _redis_instance()
    if r is None:
        return None
    try:
        raw = r.get(_domain_meta_key(code))
        if not raw:
            return None
        s = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        meta = json.loads(s)
        if isinstance(meta, dict):
            return {"code": code, "name": str(meta.get("name") or ""), "desc": str(meta.get("desc") or "")}
    except Exception as e:
        logs.warn(f"[domain_meta] 读取 {code} 失败：{e}")
    return None


def set_domain_meta(conf: Configer, code: str, name: str, desc: str = "") -> bool:
    """写入/更新领域元数据。"""
    r = _redis_instance()
    if r is None:
        return False
    try:
        payload = json.dumps({"name": name, "desc": desc}, ensure_ascii=False)
        r.set(_domain_meta_key(code), payload)
        return True
    except Exception as e:
        logs.warn(f"[domain_meta] 写入 {code} 失败：{e}")
        return False


def delete_domain_meta(conf: Configer, code: str) -> None:
    """删除领域元数据（与集合/索引删除联动）。"""
    r = _redis_instance()
    if r is None:
        return
    try:
        r.delete(_domain_meta_key(code))
    except Exception as e:
        logs.warn(f"[domain_meta] 删除 {code} 失败：{e}")


def list_available_domains(conf: Configer) -> List[Dict[str, str]]:
    """
    返回知识库当前可用的 domain 元数据列表（与 GET /knowledge/domains 同源）。

    Phase 5:从 ES 索引名解析(替代 Milvus 集合名):形如 `{domain}_{chunk|segment|qa|rule}_store`
    的索引,去掉层级后缀得到 domain code;再从 Redis 取每个 code 的元数据 {name, desc}。
    Redis 无元数据时:命中 _DEFAULT_DOMAIN_META 则回填 Redis 并使用默认值,
    否则 name=code、desc=""。返回按 code 排序的 [{code, name, desc}]。

    供 /domains 接口与 reformulate 领域检测候选集复用,避免凭空输出不存在的领域名,
    并把"代码→含义"一并交给 LLM 提升跨业务域检测准确率。
    """
    codes = set(list_domains_from_indices(conf))

    result: List[Dict[str, str]] = []
    for code in sorted(codes):
        meta = get_domain_meta(conf, code)
        if meta is None:
            default = _DEFAULT_DOMAIN_META.get(code)
            if default:
                meta = {"code": code, "name": default["name"], "desc": default["desc"]}
                # 回填 Redis，后续以 Redis 为权威
                set_domain_meta(conf, code, meta["name"], meta["desc"])
            else:
                meta = {"code": code, "name": code, "desc": ""}
        else:
            # 既有元数据但 desc 为空时,用默认描述回填 Redis:历史行曾被写入空 desc,
            # reformulate 喂给 LLM 的候选行退化为光秃秃的 "code name",跨域识别质量下降。
            default = _DEFAULT_DOMAIN_META.get(code)
            if default and not (meta.get("desc") or "").strip():
                meta = {"code": code,
                        "name": meta.get("name") or default["name"],
                        "desc": default["desc"]}
                set_domain_meta(conf, code, meta["name"], meta["desc"])
        result.append({"code": code, "name": meta.get("name") or code, "desc": meta.get("desc") or ""})
    return result


def load_domain_maps(conf: Configer):
    """一次读取领域元数据,返回 (aliases, code2name)。

    aliases: {小写 code 或中文显示名: code}——供 /answer、/knowledge/add 入参做
    name→code 归一(前端可能传"上交所",统一归一到 code "sse" 再喂检索/入库,
    避免 PG _validate_domain 拒中文致结构化四类静默 0 命中)。
    code2name: {code: 中文显示名}——供展示边界(citations / 生成上下文)做
    code→name 映射,让面向用户的输出显示中文而内部键仍用 code。

    设计依据:code 作标识符、中文纯显示(见 memory domain-naming-chinese-vs-lowercase)。
    """
    aliases: Dict[str, str] = {}
    code2name: Dict[str, str] = {}
    # 先注入存量默认域的别名(_DEFAULT_DOMAIN_META 反查 name→code + code→code),
    # 使中文显示名(上交所)即使 ES 当前没有对应 code 索引(被脏数据污染/未建)也能归一到 code。
    # 否则别名仅来自 list_available_domains(读 ES),一旦 ES 被 {上交所}_* 脏索引占据,
    # 别名就是 {上交所→上交所},resolve 变 no-op,脏数据自强化。见 memory domain-narrative-parse-proliferation。
    for _code, _meta in _DEFAULT_DOMAIN_META.items():
        _name = (_meta.get("name") or "").strip()
        if _code:
            aliases[_code.lower()] = _code
        if _name and _name != _code:
            aliases[_name.lower()] = _code
    try:
        for d in list_available_domains(conf):
            code = (d.get("code") or "").strip()
            if not code:
                continue
            aliases[code.lower()] = code
            name = (d.get("name") or "").strip()
            code2name[code] = name or code
            if name and name != code:
                aliases[name.lower()] = code
    except Exception as e:
        logs.warn(f"[domain_meta] 加载域映射失败,跳过 name↔code 归一: {e}")
    return aliases, code2name


def resolve_domain_code(value: str, aliases: Dict[str, str]) -> str:
    """单个 domain 值经别名表归一到 code;命中归一,不命中原样透传(下游校验/自然 0 命中)。"""
    v = (value or "").strip()
    if not v:
        return ""
    return aliases.get(v.lower(), v)


def normalize_domain(conf: Configer, value: Optional[str]) -> str:
    """单值域归一便捷封装:前端可能传中文显示名(上交所),统一归一到小写 code 再入库/检索。
    命中别名(含 _DEFAULT_DOMAIN_META 反查)→code;不命中原样透传(下游 IndicesManager 格式 guard 兜底)。
    供 raw_delete/del/enquire/rag_resource 等原先直接把用户 domain 喂 ElasticsearchStoreService
    的入口调用,避免中文域凭空 ensure_all 出 {中文}_*_store 脏索引。"""
    v = (value or "").strip()
    if not v:
        return ""
    try:
        aliases, _ = load_domain_maps(conf)
        return resolve_domain_code(v, aliases)
    except Exception as e:
        logs.warn(f"[domain_meta] normalize_domain 归一失败(忽略,原样透传): {e}")
        return v


def filter_existing_domains(conf: Configer, domains: List[str]) -> List[str]:
    """读端点专用:从 domain 列表里筛出“已落地”的域,不触发建索引。
    未落地的 domain 直接丢弃——读端点对空域返回空集,而非 ensure_all 造出
    {domain}_*_store 脏索引(用户拼错域名 / 域已删未清前端缓存时的根因)。去重保序。
    供 similar/enquire/rag recall/stats/files 等读路径在检索前收口。

    “已落地”= 任一 ES store 索引存在 或 任一 PG 结构化表有数据(domain_is_landed)。
    仅查 chunk_store 会对 RULE/QA/API/TESTCASE/MAPPING 类域误判未落地(它们不落 chunk_store),
    致文件列表/统计恒空。
    """
    from rag.es_store_service import domain_is_landed
    out: List[str] = []
    seen: set = set()
    for d in (domains or []):
        d = (d or "").strip()
        if not d or d in seen:
            continue
        seen.add(d)
        try:
            if domain_is_landed(conf, d):
                out.append(d)
            else:
                logs.info(f"[domain] 跳过未落地 domain={d}(无 ES 索引且无 PG 结构化数据,读端点不造伪域)")
        except Exception as e:
            # domain 格式非法(IndicesManager guard 抛错)或 ES/PG 不可用:跳过,不阻塞其余域
            logs.warn(f"[domain] domain_is_landed 检查失败 domain={d}: {e}")
    return out


# ---- API models


domain_meta_specification = api.model('DomainMeta', {
    'code': fields.String(required=True, description=_("领域代码（集合前缀，小写字母数字）")),
    'name': fields.String(required=True, description=_("领域中文显示名")),
    'desc': fields.String(required=False, description=_("领域描述，供领域检测/展示")),
})

domains_result_specification = api.inherit('RagDomainsResult', result_specification, {
    "data": fields.List(fields.Nested(domain_meta_specification), description=_("领域元数据列表"))
})

create_domain_input_model = api.model('CreateDomainInput', {
    "request_id": fields.String(readonly=False, description=_('Request ID'), default=""),
    'code': fields.String(required=True, description=_("领域代码（小写字母数字，作为集合前缀）")),
    'name': fields.String(required=True, description=_("领域中文显示名")),
    'desc': fields.String(required=False, description=_("领域描述，可选")),
})

create_domain_result_specification = api.inherit('CreateDomainResult', result_specification, {
    "data": fields.Raw(description=_("Domain creation result"))
})

delete_domain_input_model = api.model('DeleteDomainInput', {
    "request_id": fields.String(readonly=False, description=_('Request ID'), default=""),
    'domain': fields.String(required=True, description=_("Domain name"))
})

delete_domain_result_specification = api.inherit('DeleteDomainResult', result_specification, {
    "data": fields.Raw(description=_("Domain deletion result"))
})

domain_files_input_model = api.model('DomainFilesInput', {
    "request_id": fields.String(readonly=False, description=_('Request ID'), default=""),
    'domain': fields.String(required=True, description=_("Domain name"))
})

domain_files_result_specification = api.inherit('DomainFilesResult', result_specification, {
    "data": fields.List(fields.Raw, description=_("Domain files from chunk layer"))
})

@v1_ns.route('/knowledge/domains')
class RagDomainsResource(Resource):
    @v1_ns.marshal_with(domains_result_specification)
    @v1_ns.doc(description="返回可用的 domain 元数据列表 [{code, name, desc}]")
    def get(self):
        """返回知识库可用的 domain 元数据列表"""
        logs.info("获取 domain 元数据列表")
        conf = Configer()
        domains_list = list_available_domains(conf)
        logs.info(f"返回 domain 元数据列表 数量={len(domains_list)}")
        return Result.succ1("").set_data(domains_list).to_succ_resp1()


@v1_ns.route('/knowledge/domains/create')
class RagDomainCreateResource(Resource):
    @v1_ns.expect(create_domain_input_model)
    @v1_ns.marshal_with(create_domain_result_specification)
    @v1_ns.doc(description="创建并初始化新的知识域")
    def post(self):
        """创建并初始化新的知识域

        Phase 5:去向量后,仅初始化 ES 存储服务(chunk/segment/qa/rule 索引)。
        域名（code）将作为前缀用于创建相应的索引；中文显示名与描述作为元数据存 Redis。
        """
        from flask import request
        import re

        payload = api.payload or {}
        request_id = payload.get("request_id", "")
        code = str(payload.get('code') or payload.get('domain') or '').strip()
        name = str(payload.get('name') or '').strip()
        desc = str(payload.get('desc') or '').strip()

        if not code:
            return Result.fail(request_id, 400, _("域名(code)不能为空")).to_fail_resp()

        # Validate domain code: only lowercase letters and numbers
        if not re.match(r'^[a-z0-9]+$', code):
            return Result.fail(request_id, 400, _("domain code 只能由小写字母数字组成")).to_fail_resp()

        # name 缺失时用 code 兜底，避免元数据为空
        if not name:
            name = code

        logs.info(f"开始创建知识域 code={code} name={name}")

        result_data = {
            "domain": code,
            "code": code,
            "name": name,
            "desc": desc,
            "vector_store_initialized": False,
            "es_store_initialized": False,
            "collections": [],
            "indices": []
        }

        try:
            conf = Configer()

            # Phase 5:初始化 ES 存储服务(ensure_all 创建 chunk/segment/qa/rule 索引);无 Milvus。
            ess = None
            try:
                ess = ElasticsearchStoreService(conf, domain=code)
                result_data["es_store_initialized"] = True
                result_data["indices"] = [
                    ess.im.chunk_idx,
                    ess.im.segment_idx,
                    ess.im.qa_idx,
                    ess.im.rule_idx,
                    ess.im.narrative_idx,
                ]
                # 兼容旧契约:vector_store_initialized 与 collections 保留(值为空/false)
                logs.info(f"ES存储服务已初始化 域={code} 索引={result_data['indices']}")
            except Exception as e:
                logs.error(f"ES存储服务初始化失败 域={code}: {e}", e)
                return Result.fail(request_id, 500, f"ES存储服务初始化失败: {str(e)}").to_fail_resp()

            # Phase 4:PG 结构化表(TESTCASE/API/MAPPING/QA 精确匹配后端)。
            # PG 不可用时 warning 不阻断(四类回退 ES chunk,接口仍通)。
            pg_tables: List[str] = []
            try:
                from rag.pg_store_service import PGSchemaManager, pg_enabled
                if pg_enabled(conf):
                    mgr = PGSchemaManager(conf, domain=code)
                    ok = mgr.ensure_all()
                    pg_tables = mgr.table_names if ok else []
                    result_data["pg_tables_created"] = pg_tables
                    logs.info(f"PG结构化表已创建 域={code} tables={pg_tables}")
                else:
                    result_data["pg_tables_created"] = []
                    logs.info(f"PG 未启用,跳过结构化表创建 域={code}")
            except Exception as e:
                logs.warn(f"PG结构化表创建失败 域={code}: {e}")
                result_data["pg_tables_created"] = []

            # 持久化领域元数据（中文名/描述）到 Redis，供 /domains 与 reformulate 领域检测使用
            set_domain_meta(conf, code, name, desc)

            logs.info(f"知识域创建成功 code={code} name={name} es={result_data['es_store_initialized']}")
            return Result.succ1(request_id).set_data(result_data).to_succ_resp1()

        except Exception as e:
            logs.error(f"知识域创建失败 code={code}: {e}", e)
            return Result.fail(request_id, 500, str(e)).to_fail_resp()


@v1_ns.route('/knowledge/domains/delete')
class RagDomainDeleteResource(Resource):
    @v1_ns.expect(delete_domain_input_model)
    @v1_ns.marshal_with(delete_domain_result_specification)
    @v1_ns.doc(description="删除知识域及其所有数据")
    def post(self):
        """删除知识域及其所有数据

        Phase 5:去向量后,删除该域的全部 ES 索引(chunk/segment/qa/rule);无 Milvus 集合。
        此操作会永久删除该域下的所有数据，无法恢复。
        """
        from flask import request
        import re

        payload = api.payload or {}
        request_id = payload.get("request_id", "")
        domain = str(payload.get('domain') or payload.get('code') or '').strip()

        if not domain:
            return Result.fail(request_id, 400, _("域名不能为空")).to_fail_resp()

        # name→code 归一:前端可能传中文显示名(上交所),归一到 code 再校验/删索引。
        conf = Configer()
        domain = normalize_domain(conf, domain)

        # Validate domain name: only lowercase letters and numbers
        if not re.match(r'^[a-z0-9]+$', domain):
            return Result.fail(request_id, 400, _("domain 只能由小写字母和数字组成")).to_fail_resp()

        logs.info(f"开始删除知识域 domain={domain}")

        result_data = {
            "domain": domain,
            "vector_collections_dropped": [],
            "vector_collections_failed": [],
            "es_indices_dropped": [],
            "es_indices_failed": []
        }

        try:
            conf = Configer()

            # Phase 5:删除 ES 索引(去向量,无 Milvus 集合)。
            try:
                im = IndicesManager(conf, domain=domain)
                es_result = im.drop_all_indices()
                result_data["es_indices_dropped"] = es_result.get("indices_dropped", [])
                result_data["es_indices_failed"] = es_result.get("indices_failed", [])
                logs.info(f"ES索引删除完成 域={domain} dropped={len(result_data['es_indices_dropped'])} failed={len(result_data['es_indices_failed'])}")
            except Exception as e:
                logs.error(f"ES索引删除失败 域={domain}: {e}", e)
                return Result.fail(request_id, 500, f"ES索引删除失败: {str(e)}").to_fail_resp()

            # Phase 4:删除 PG 结构化表(TESTCASE/API/MAPPING/QA)。PG 不可用不阻断。
            result_data["pg_tables_dropped"] = []
            result_data["pg_tables_failed"] = []
            try:
                from rag.pg_store_service import PGSchemaManager, pg_enabled
                if pg_enabled(conf):
                    pg_result = PGSchemaManager(conf, domain=domain).drop_all_tables()
                    result_data["pg_tables_dropped"] = pg_result.get("pg_tables_dropped", [])
                    result_data["pg_tables_failed"] = pg_result.get("pg_tables_failed", [])
                    logs.info(f"PG表删除完成 域={domain} dropped={len(result_data['pg_tables_dropped'])} failed={len(result_data['pg_tables_failed'])}")
            except Exception as e:
                logs.warn(f"PG表删除失败 域={domain}: {e}")

            # 一并清理领域元数据（Redis）
            delete_domain_meta(conf, domain)

            # 清理 raw 归档(MinIO 对象 + raw:meta:{domain}:* + raw:count:{domain} + 全局/今日计数)。
            # 域下曾入库即有归档,删域不删归档会留下可解的明文原件残留。
            # decrement_counters=True：同步递减 raw:count:{domain} 与 raw:count:__global__ 及 raw:today:*,
            # 否则首页归档统计(stats 读全局计数)会残留已删归档的旧计数。
            result_data["raw_deleted"] = 0
            try:
                from rag.raw_store import RawFileStore
                if RawFileStore.enabled(conf):
                    store = RawFileStore(conf)
                    metas = store.list(domain) or []
                    for m in metas:
                        did = str(m.get("doc_id") or "")
                        if did:
                            try:
                                store.delete(domain, did, decrement_counters=True)
                                result_data["raw_deleted"] += 1
                            except Exception as e:
                                logs.warn(f"raw 删除失败 域={domain} doc_id={did}: {e}")
                    logs.info(f"raw 归档删除完成 域={domain} count={result_data['raw_deleted']}")
            except Exception as e:
                logs.warn(f"raw 归档删除失败 域={domain}: {e}")

            # 清理检索经验记忆 rag:exp:{domain}:*(整域失效,防陈旧路由)。
            result_data["exp_deleted"] = 0
            try:
                r = _redis_instance()
                if r is not None:
                    pattern = f"rag:exp:{domain}:*"
                    keys = []
                    deleted = 0
                    for k in r.scan_iter(match=pattern, count=500):
                        keys.append(k)
                        if len(keys) >= 500:
                            deleted += int(r.delete(*keys))
                            keys = []
                    if keys:
                        deleted += int(r.delete(*keys))
                    result_data["exp_deleted"] = deleted
                    logs.info(f"exp 经验记忆失效 域={domain} deleted={deleted}")
            except Exception as e:
                logs.warn(f"exp 经验记忆失效失败 域={domain}: {e}")

            # Check if deletion was successful
            total_failed = len(result_data["es_indices_failed"])
            if total_failed > 0:
                logs.warn(f"知识域删除部分失败 domain={domain} total_failed={total_failed}")

            logs.info(f"知识域删除完成 domain={domain}")
            return Result.succ1(request_id).set_data(result_data).to_succ_resp1()

        except Exception as e:
            logs.error(f"知识域删除失败 domain={domain}: {e}", e)
            return Result.fail(request_id, 500, str(e)).to_fail_resp()


@v1_ns.route('/knowledge/domains/files')
class RagDomainFilesResource(Resource):
    @v1_ns.expect(domain_files_input_model)
    @v1_ns.marshal_with(domain_files_result_specification)
    @v1_ns.doc(description="查询指定 domain 中的文件列表")
    def post(self):
        payload = api.payload or {}
        request_id = payload.get("request_id", "")
        domain = str(payload.get('domain', '') or '').strip()

        if not domain:
            return Result.fail(request_id, 400, _("域名不能为空")).to_fail_resp()

        try:
            conf = Configer()
            # name→code 归一,避免中文域凭空 ensure_all 出 {中文}_*_store 脏索引。
            domain = normalize_domain(conf, domain)
            # 读端点:domain 未落地(无 ES 索引且无 PG 结构化数据)直接返回空集,不造伪域索引。
            if not filter_existing_domains(conf, [domain]):
                logs.info(f"domain 文件列表: domain={domain} 未落地,返回空集")
                return Result.succ1(request_id).set_data([]).to_succ_resp1()
            # 跨 ES+PG 聚合(RULE/结构化文件不落 chunk_store,纯扫 chunk 恒空)。
            raw = list_files_unified(conf, domain)
            files = [{"doc_id": f.get("doc_id"), "file_name": f.get("file_name")} for f in raw]
            logs.info(f"domain 文件列表查询完成 domain={domain} files={len(files)}")
            return Result.succ1(request_id).set_data(files).to_succ_resp1()
        except Exception as e:
            logs.error(f"domain 文件列表查询失败 domain={domain}: {e}", e)
            return Result.fail(request_id, 500, str(e)).to_fail_resp()
