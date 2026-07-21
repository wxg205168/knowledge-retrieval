from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

from commons.confs import Configer
from commons import logs
from rag.search.filter_builder import FilterBuilder
from rag.search.models import Filters
from rag.obf import encode_or_skip as _obf_enc
from rag.obf_bootstrap import bootstrap as _obf_bootstrap

# Elasticsearch
try:
    from elasticsearch import Elasticsearch
    from elasticsearch.helpers import bulk
except Exception as e:  # pragma: no cover
    raise ImportError("elasticsearch is required. Please `pip install elasticsearch`") from e


# ES 混淆索引 settings：obf_analyzer 用 pattern tokenizer 的捕获组（group=1），
# 仅把 `\x1e` 后的 6 位 base62 码提为倒排 token；gap 与 OOV 占位码（`~` 不在 base62）
# 均不进倒排。于是写入侧 obf 的 `\x1e code...` 与查询侧 obf_query 的 `\x1e code / \x1e~~~~~~`
# 经同一 analyzer 后倒排里只剩实码，multi_match 码对码命中。
# 修正点：§5.1 原写的 `pattern:"\\x1e"`（split）会把 gap 粘到码上、跨文本命中失败；
# 改用捕获组 `group:1` 才正确。{N} 与 [0-9A-Za-z] 须与 core._CODE_LEN(=10)/_BASE62 一致
# （码长为锁定常量 10，改动需同步本 pattern）。
_OBF_INDEX_SETTINGS = {
    "number_of_shards": 1,
    "number_of_replicas": 1,
    "analysis": {
        "tokenizer": {
            "obf_tok": {
                "type": "pattern",
                "pattern": r"\x1e([0-9A-Za-z]{10})",
                "group": 1,
            }
        },
        "analyzer": {
            "obf_analyzer": {"type": "custom", "tokenizer": "obf_tok"},
        },
    },
}


# domain code 契约:小写字母数字(与 create_domain 入参校验一致)。
# IndicesManager.__init__ 用此 guard,中文显示名(上交所)等非法值直接抛错,
# 杜绝 ensure_all 副作用凭空建出 {中文}_*_store 脏索引。
_DOMAIN_CODE_RE = re.compile(r"^[a-z0-9]+$")


def _parse_es_conn(conf: Dict[str, Any]) -> Dict[str, Any]:
    """
    Returns connection kwargs for Elasticsearch client.
    Accepts conf like:
      { "hosts": ["http://host:port"], "username":"...", "password":"...", "api_key":"..." }
    """
    hosts = (conf or {}).get("hosts", ["http://127.0.0.1:9200"])
    username = (conf or {}).get("username", "")
    password = (conf or {}).get("password", "")
    api_key = (conf or {}).get("api_key", "")
    
    kwargs: Dict[str, Any] = {"hosts": hosts}
    
    if api_key:
        kwargs["api_key"] = api_key
    elif username and password:
        kwargs["basic_auth"] = (username, password)
    
    # Additional connection parameters
    if "ca_certs" in (conf or {}):
        kwargs["ca_certs"] = conf["ca_certs"]
    if "verify_certs" in (conf or {}):
        kwargs["verify_certs"] = conf["verify_certs"]
    
    return kwargs


def _prepare_tags(tags: Optional[List[str]], max_len_per_tag: int = 1024) -> List[str]:
    """
    Prepare tags as an array of trimmed strings.
    Each tag is truncated to max_len_per_tag to avoid overly long elements.
    Returns an empty list when input is falsy.
    """
    result: List[str] = []
    for t in (tags or []):
        if t is None:
            continue
        s = str(t).strip()
        if not s:
            continue
        if len(s) > max_len_per_tag:
            s = s[: max_len_per_tag - 3] + "..."
        result.append(s)
    return result


def _split_long_text(text: str, budget: int) -> List[str]:
    """把超长文本按 budget 字符切成多块,优先在换行/句号边界切,避免硬切词。

    用于 narrative 入 ES 前防 obf 的 ES `_analyze` 10000-token 上限崩(每块独立编码独立入)。
    """
    if not text:
        return []
    out: List[str] = []
    cur = ""
    for para in text.split("\n"):
        sep = "\n" if cur else ""
        if len(cur) + len(sep) + len(para) <= budget:
            cur = cur + sep + para
            continue
        # 当前行装不下:先把 cur 落块
        if cur:
            out.append(cur)
            cur = ""
        # 单段就超 budget:按 budget 硬切
        while len(para) > budget:
            out.append(para[:budget])
            para = para[budget:]
        cur = para
    if cur:
        out.append(cur)
    return out


class IndicesManager:
    """
    Ensure 3 indices exist with proper mappings for Elasticsearch.

    Domain-aware naming:
      {domain}_chunk_store / {domain}_segment_store / {domain}_qa_store

    Features:
      - Dense vector fields for semantic search
      - Keyword and text fields for exact and full-text search
      - Nested object support for metadata
    """

    def __init__(self, conf: Configer, domain: Optional[str] = None) -> None:
        self.conf = conf
        self.es_cfg: Dict[str, Any] = conf.find_first_value("$.es") or {}

        kwargs = _parse_es_conn(self.es_cfg)
        self.client = Elasticsearch(**kwargs)

        self.domain: str = (domain or "").strip()
        # 防御性 domain code 格式 guard:非空 domain 必须为小写字母数字(与 create_domain
        # 的 ^[a-z0-9]+$ 契约一致)。中文显示名(上交所)等非法值在此抛错,而非静默 ensure_all
        # 出 {中文}_*_store 脏索引(历史增殖/污染根因)。空 domain 放行(内部无域构造)。
        # 见 memory domain-narrative-parse-proliferation / domain-naming-chinese-vs-lowercase。
        if self.domain and not _DOMAIN_CODE_RE.match(self.domain):
            raise ValueError(
                f"domain code 非法(只能小写字母数字): {self.domain!r}; "
                "请先经 normalize_domain 把中文显示名归一到 code"
            )
        # domain-based index names
        self.chunk_idx = f"{self.domain}_chunk_store"
        self.segment_idx = f"{self.domain}_segment_store"
        self.qa_idx = f"{self.domain}_qa_store"
        # Phase 3:RULE 规则文档条款级索引(去向量化,跳过 embedding/Milvus)。
        # clause_no/chapter/section/chapter_path 明文 keyword(供精确查找);
        # text 走 obf_analyzer(条款正文混淆,符合结构标识明文+自由文本加密策略)。
        self.rule_idx = f"{self.domain}_rule_store"
        # Phase 4:API 叙述章节索引(PageIndex 双通道——字段表走 PG,叙述走 ES)。
        self.narrative_idx = f"{self.domain}_api_narrative_store"
        logs.info(f"Elasticsearch 索引初始化完成 domain={self.domain} chunk={self.chunk_idx} segment={self.segment_idx} qa={self.qa_idx} rule={self.rule_idx} narrative={self.narrative_idx}")

    def ensure_all(self) -> None:
        self.ensure_chunk_index()
        self.ensure_segment_index()
        self.ensure_qa_index()
        self.ensure_rule_index()
        self.ensure_api_narrative_index()

    def _index_exists(self, name: str) -> bool:
        try:
            return bool(self.client.indices.exists(index=name))
        except Exception as e:
            logs.warn(f"[exists_all] 查询索引存在性失败 index={name}: {e}")
            return False

    def exists_all(self) -> bool:
        """只读检查:domain 的任一 ES store 索引是否已存在(不创建)。

        供读端点(enquire/similar/recall/domains files/raw/stats)在构造服务前判断,
        避免对不存在的 domain 触发 ensure_all 凭空建出 {domain}_*_store 脏索引。

        Phase 5 起 knowledge_type 必填(无 GENERAL):RULE→rule_store,QA→qa_store,
        API→api_narrative_store,业务文件不再落 chunk_store。若仍只查 chunk_store 会对
        RULE/QA/API-only 域恒返 False,误判为未落地 → 文件列表/统计恒空。故改为任一
        五索引存在即视为已落地(TESTCASE/MAPPING 纯 PG 域另由 domain_is_landed 的 PG 分支补)。
        """
        if not self.domain:
            return False
        for idx in (self.chunk_idx, self.segment_idx, self.qa_idx, self.rule_idx, self.narrative_idx):
            if self._index_exists(idx):
                return True
        return False

    def list_indices(self) -> List[str]:
        """List all indices in the cluster"""
        try:
            indices = self.client.indices.get_alias(index="*")
            return list(indices.keys())
        except Exception as e:
            logs.error(f"Elasticsearch 索引列表获取失败：{str(e)}", e)
            return []

    def _ensure_index(self, name: str, mappings: Dict[str, Any], settings: Optional[Dict[str, Any]] = None) -> None:
        """
        Create index if it doesn't exist with given mappings and settings.
        """
        try:
            if not self.client.indices.exists(index=name):
                body = {"mappings": mappings}
                if settings:
                    body["settings"] = settings
                self.client.indices.create(index=name, body=body)
                logs.info(f"Elasticsearch 索引创建成功 index={name}")
            else:
                logs.info(f"Elasticsearch 索引已存在 index={name}")
        except Exception as e:
            logs.error(f"Elasticsearch 索引创建失败 index={name}：{str(e)}", e)
            raise e

    def ensure_chunk_index(self) -> None:
        """Create chunk index optimized for text search without vectors"""
        mappings = {
            "properties": {
                "chunk_id": {"type": "keyword"},
                "doc_id": {"type": "keyword"},
                "chunk_index": {"type": "long"},
                "metadata": {"type": "object", "enabled": True},
                "text": {
                    "type": "text",
                    "analyzer": "obf_analyzer",
                    "search_analyzer": "obf_analyzer",
                    # "fields": {
                    #     "keyword": {"type": "keyword", "ignore_above": 256}
                    # }
                },
                "summary": {
                    "type": "text",
                    "analyzer": "obf_analyzer",
                    "search_analyzer": "obf_analyzer",
                    # "fields": {
                    #     "keyword": {"type": "keyword", "ignore_above": 256}
                    # }
                },
                "tags": {"type": "keyword"},
                "created_at": {"type": "keyword"},
                "updated_at": {"type": "keyword"},
            }
        }
        settings = _OBF_INDEX_SETTINGS
        self._ensure_index(self.chunk_idx, mappings, settings)

    def ensure_segment_index(self) -> None:
        """Create segment index optimized for text search without vectors"""
        mappings = {
            "properties": {
                "segment_id": {"type": "keyword"},
                "chunk_id": {"type": "keyword"},
                "segment_index": {"type": "long"},
                "metadata": {"type": "object", "enabled": True},
                "text": {
                    "type": "text",
                    "analyzer": "obf_analyzer",
                    "search_analyzer": "obf_analyzer",
                    # "fields": {
                    #     "keyword": {"type": "keyword", "ignore_above": 256}
                    # }
                },
                "summary": {
                    "type": "text",
                    "analyzer": "obf_analyzer",
                    "search_analyzer": "obf_analyzer",
                    # "fields": {
                    #     "keyword": {"type": "keyword", "ignore_above": 256}
                    # }
                },
                "tags": {"type": "keyword"},
                "created_at": {"type": "keyword"},
                "updated_at": {"type": "keyword"},
            }
        }
        settings = _OBF_INDEX_SETTINGS
        self._ensure_index(self.segment_idx, mappings, settings)

    def ensure_qa_index(self) -> None:
        """Create QA index optimized for text search without vectors"""
        mappings = {
            "properties": {
                "qa_id": {"type": "keyword"},
                "doc_id": {"type": "keyword"},
                "chunk_id": {"type": "keyword"},
                "question": {
                    "type": "text",
                    "analyzer": "obf_analyzer",
                    "search_analyzer": "obf_analyzer",
                    # "fields": {
                    #     "keyword": {"type": "keyword", "ignore_above": 256}
                    # }
                },
                "answer": {
                    "type": "text",
                    "analyzer": "obf_analyzer",
                    "search_analyzer": "obf_analyzer",
                    # "fields": {
                    #     "keyword": {"type": "keyword", "ignore_above": 256}
                    # }
                },
                "metadata": {"type": "object", "enabled": True},
                "tags": {"type": "keyword"},
                "created_at": {"type": "keyword"},
                "updated_at": {"type": "keyword"},
            }
        }
        settings = _OBF_INDEX_SETTINGS
        self._ensure_index(self.qa_idx, mappings, settings)

    def ensure_rule_index(self) -> None:
        """Phase 3 / Phase 8:RULE 规则文档层级索引(章/节/条三级节点)。

        - clause_id/doc_id/clause_no/chapter/section/chapter_path:明文 keyword,
          供条款号精确查找(ES term)与 chapter_path 展示。
        - text:obf_analyzer(条款正文混淆,倒排码对码命中)。
        - Phase 8 文档树字段:node_id/parent_id/level/node_type/title —— 供 PageIndex
          Navigator 按 parent_id 确定性图遍历拉兄弟/父/子(零 LLM)。章/节也落为节点。
        - 无 vector 字段、无 Milvus:本索引去向量化,召回走 BM25 + clause_no 直达 + parent_id 遍历。
        """
        mappings = {
            "properties": {
                "clause_id": {"type": "keyword"},
                "doc_id": {"type": "keyword"},
                "clause_no": {"type": "keyword"},
                "chapter": {"type": "keyword", "ignore_above": 256},
                "section": {"type": "keyword", "ignore_above": 256},
                "chapter_path": {"type": "keyword", "ignore_above": 1024},
                # Phase 8 文档树字段(向后兼容:旧文档缺这些字段为 null,导航降级跳过)
                "node_id": {"type": "keyword"},
                "parent_id": {"type": "keyword"},
                "node_type": {"type": "keyword"},
                "level": {"type": "integer"},
                "title": {"type": "keyword", "ignore_above": 512},
                "text": {
                    "type": "text",
                    "analyzer": "obf_analyzer",
                    "search_analyzer": "obf_analyzer",
                },
                "metadata": {"type": "object", "enabled": True},
                "tags": {"type": "keyword"},
                "created_at": {"type": "keyword"},
                "updated_at": {"type": "keyword"},
            }
        }
        settings = _OBF_INDEX_SETTINGS
        self._ensure_index(self.rule_idx, mappings, settings)

    def ensure_api_narrative_index(self) -> None:
        """Phase 4 / Phase B:API 叙述章节索引(PageIndex 双通道 + 层级树)。

        字段表(字段名/Tag/类型/长度/说明)走 PG interface_field;非字段表的叙述段落
        走此 ES 索引,供 API 自由文本召回(BM25 obf_analyzer)。
        - section_path:明文 keyword,供 chapter_path 展示与过滤。
        - text:obf_analyzer(叙述正文混淆,倒排码对码命中)。
        - Phase B 文档树字段:node_id/parent_id/node_type/level/title —— 按 section_path
          数字前缀 + ' > ' 切分派生(零 LLM),供 recall_interface narrative 兜底按 parent_id
          拉兄弟 section(同章接口)补上下文。向后兼容:旧文档缺字段为 null,遍历降级跳过。
        """
        mappings = {
            "properties": {
                "narrative_id": {"type": "keyword"},
                "doc_id": {"type": "keyword"},
                "section_path": {"type": "keyword", "ignore_above": 1024},
                # Phase B 文档树字段
                "node_id": {"type": "keyword"},
                "parent_id": {"type": "keyword"},
                "node_type": {"type": "keyword"},
                "level": {"type": "integer"},
                "title": {"type": "keyword", "ignore_above": 512},
                "text": {
                    "type": "text",
                    "analyzer": "obf_analyzer",
                    "search_analyzer": "obf_analyzer",
                },
                "metadata": {"type": "object", "enabled": True},
                "tags": {"type": "keyword"},
                "created_at": {"type": "keyword"},
                "updated_at": {"type": "keyword"},
            }
        }
        settings = _OBF_INDEX_SETTINGS
        self._ensure_index(self.narrative_idx, mappings, settings)

    def drop_all_indices(self) -> Dict[str, Any]:
        """
        Drop all indices associated with this domain.
        
        Returns:
            dict: Information about the deletion operation
        """
        result = {
            "domain": self.domain,
            "indices_dropped": [],
            "indices_failed": [],
        }
        
        indices_to_drop = [
            self.chunk_idx,
            self.segment_idx,
            self.qa_idx,
            self.rule_idx,
            self.narrative_idx,
        ]
        
        logs.info(f"开始删除域索引 domain={self.domain} indices={indices_to_drop}")
        
        for idx_name in indices_to_drop:
            try:
                if self.client.indices.exists(index=idx_name):
                    self.client.indices.delete(index=idx_name)
                    result["indices_dropped"].append(idx_name)
                    logs.info(f"Elasticsearch 索引已删除 index={idx_name}")
                else:
                    logs.info(f"Elasticsearch 索引不存在，跳过 index={idx_name}")
            except Exception as e:
                result["indices_failed"].append(idx_name)
                logs.error(f"Elasticsearch 索引删除失败 index={idx_name}: {e}", e)
        
        logs.info(f"域索引删除完成 domain={self.domain} dropped={len(result['indices_dropped'])} failed={len(result['indices_failed'])}")
        
        return result


# domain 索引的完整后缀(按已知 layer 命名约定)。长后缀必须优先匹配,
# 否则 `_api_narrative_store` 会被 `_narrative_store`/`_store` 等短后缀截断,
# 把 `{domain}_api` 误解析成 domain(历史增殖 bug 的根因)。
_DOMAIN_INDEX_SUFFIXES: List[str] = [
    "_api_narrative_store",  # narrative 索引多一段 _api
    "_chunk_store",
    "_segment_store",
    "_qa_store",
    "_rule_store",
]


def list_domains_from_indices(conf: Configer) -> List[str]:
    """Phase 5:从 ES 索引名解析全部 domain,替代 Milvus CollectionsManager.list_collections。

    命中形如 `{domain}_{layer}_store`(layer ∈ chunk/segment/qa/rule)或
    `{domain}_api_narrative_store` 的索引,剥离已知完整后缀取前缀为 domain code。
    必须按完整后缀(最长优先)剥离——narrative 索引名含 `_api_narrative_store`,
    若只剥最后两段会把 `{domain}_api` 当成 domain,触发 stats 遍历创建该伪域,
    其 narrative 索引再变 `{domain}_api_api_narrative_store`,无限增殖 `_api`。
    """
    try:
        es_cfg: Dict[str, Any] = conf.find_first_value("$.es") or {}
        kwargs = _parse_es_conn(es_cfg)
        client = Elasticsearch(**kwargs)
        # 通配 `*_store` 列举所有 store 索引
        resp = client.indices.get(index="*_store")
        # resp: {index_name: {...}}
        codes: set = set()
        for idx_name in (resp or {}).keys():
            s = str(idx_name)
            if not s.endswith("_store"):
                continue
            domain = ""
            for suffix in _DOMAIN_INDEX_SUFFIXES:
                if s.endswith(suffix):
                    domain = s[:-len(suffix)]
                    break
            if domain:
                codes.add(domain)
        return sorted(codes)
    except Exception as e:
        logs.error(f"ES 列举 domain 索引失败: {e}", e)
        return []


def domain_is_landed(conf: Configer, domain: str) -> bool:
    """domain 是否已落地:任一 ES store 索引存在 或 任一 PG 结构化表有数据。

    替代 IndicesManager.exists_all() 仅查 ES——TESTCASE/MAPPING 类文件只入 PG、不建任何
    ES 索引,纯 ES 判定会把这类域误判为未落地,读端点返回空集,文件列表/统计恒 0。
    供 filter_existing_domains 等读路径在检索前收口。任一侧异常不阻塞,退回另一侧结果。
    """
    try:
        im = IndicesManager(conf, domain=domain)
        if im.exists_all():
            return True
    except Exception as e:
        logs.warn(f"[domain_is_landed] ES 检查失败 domain={domain}: {e}")
    try:
        from .pg_store_service import pg_enabled, PGStoreService
        if pg_enabled(conf):
            if PGStoreService(conf, domain=domain).domain_has_structured():
                return True
    except Exception as e:
        logs.warn(f"[domain_is_landed] PG 检查失败 domain={domain}: {e}")
    return False


def list_files_unified(conf: Configer, domain: str, include_tags: bool = False) -> List[Dict[str, Any]]:
    """跨 ES(chunk/segment/qa/rule/narrative)+ PG(六结构化表)按 doc_id 聚合文件清单。

    Phase 5 起 knowledge_type 必填且无 GENERAL:RULE→rule_store,TESTCASE/MAPPING/API/QA
    →PG 结构化表(API/QA 另双写 ES narrative/qa),业务文件不再落 chunk_store。故旧
    list_files_from_chunk_layer(仅扫 chunk_store)对结构化/RULE 域恒返空——入库提示成功
    但所有文件计数/列表位置显示 0 的回归根因。本函数补全:ES 五索引 terms+top_hits 聚合,
    PG 六表 DISTINCT ON 聚合,按 doc_id 合并,返回与 list_files_from_chunk_layer 同形状
    [{doc_id, file_name, chunk_count, created_at, updated_at, tags}]。chunk_count 仅计
    chunk_store 命中文档数(结构化/RULE 文件非 chunk,诚实地为 0)。任一存储查询失败跳过,
    不阻塞其余存储。
    """
    by_doc: Dict[str, Dict[str, Any]] = {}

    # ---- ES 侧:五索引各做 doc_id terms 聚合 + top_hits 取 metadata/tags/时间 ----
    try:
        ess = ElasticsearchStoreService(conf, domain=domain, ensure=False)
    except Exception as e:
        logs.warn(f"[list_files_unified] ES 服务构造失败 domain={domain}: {e}")
        ess = None

    if ess is not None:
        # is_chunk=True 的索引把 doc_count 计入 chunk_count;其余仅取元数据
        idx_attrs = [
            (ess.im.chunk_idx, True),
            (ess.im.segment_idx, False),
            (ess.im.qa_idx, False),
            (ess.im.rule_idx, False),
            (ess.im.narrative_idx, False),
        ]
        for idx, is_chunk in idx_attrs:
            if not idx:
                continue
            try:
                if not ess.client.indices.exists(index=idx):
                    continue
                body = {
                    "size": 0,
                    "aggs": {
                        "by_doc": {
                            "terms": {"field": "doc_id", "size": 100000},
                            "aggs": {
                                "latest": {"top_hits": {"size": 1, "_source": ["metadata", "tags", "created_at", "updated_at"]}},
                            },
                        }
                    },
                }
                resp = ess.client.search(index=idx, body=body)
                buckets = (((resp.get("aggregations", {}) or {}).get("by_doc", {}) or {}).get("buckets", [])) or []
                for b in buckets:
                    did = str(b.get("key") or "").strip()
                    if not did:
                        continue
                    doc_count = int(b.get("doc_count") or 0)
                    hits = ((b.get("latest", {}) or {}).get("hits", {}).get("hits", [])) or []
                    src = (hits[0] or {}).get("_source", {}) if hits else {}
                    md = src.get("metadata")
                    if isinstance(md, str):
                        try:
                            md = json.loads(md)
                        except Exception:
                            md = {}
                    md = md if isinstance(md, dict) else {}
                    fn = str(md.get("filename") or md.get("file_name") or "").strip()
                    tags: List[str] = []
                    if include_tags:
                        t = src.get("tags") or []
                        if isinstance(t, list):
                            tags = [str(x).strip() for x in t if str(x).strip()]
                    ca = str(src.get("created_at") or "").strip()
                    ua = str(src.get("updated_at") or "").strip()
                    e = by_doc.get(did)
                    if e is None:
                        e = {"doc_id": did, "file_name": fn, "chunk_count": 0,
                             "created_at": ca, "updated_at": ua, "tags": tags}
                        by_doc[did] = e
                    if not e["file_name"] and fn:
                        e["file_name"] = fn
                    if include_tags and not e["tags"] and tags:
                        e["tags"] = tags
                    if is_chunk:
                        e["chunk_count"] = doc_count
                    if ca and (not e["created_at"] or ca < e["created_at"]):
                        e["created_at"] = ca
                    if ua and (not e["updated_at"] or ua > e["updated_at"]):
                        e["updated_at"] = ua
            except Exception as e:
                logs.warn(f"[list_files_unified] ES 聚合失败 domain={domain} idx={idx}: {e}")

    # ---- PG 侧:六结构化表 DISTINCT ON 聚合,补 PG-only 文件(TESTCASE/MAPPING) ----
    try:
        from .pg_store_service import pg_enabled, PGStoreService
        if pg_enabled(conf):
            for r in PGStoreService(conf, domain=domain).list_files_pg():
                did = str(r.get("doc_id") or "").strip()
                if not did:
                    continue
                fn = str(r.get("file_name") or "").strip()
                tags = list(r.get("tags") or [])
                ca = str(r.get("created_at") or "").strip()
                ua = str(r.get("updated_at") or "").strip()
                e = by_doc.get(did)
                if e is None:
                    e = {"doc_id": did, "file_name": fn, "chunk_count": 0,
                         "created_at": ca, "updated_at": ua, "tags": tags}
                    by_doc[did] = e
                    continue
                if not e["file_name"] and fn:
                    e["file_name"] = fn
                if include_tags and not e["tags"] and tags:
                    e["tags"] = tags
                if ca and (not e["created_at"] or ca < e["created_at"]):
                    e["created_at"] = ca
                if ua and (not e["updated_at"] or ua > e["updated_at"]):
                    e["updated_at"] = ua
    except Exception as e:
        logs.warn(f"[list_files_unified] PG 聚合失败 domain={domain}: {e}")

    out = list(by_doc.values())
    for e in out:
        if not e.get("file_name"):
            e["file_name"] = e.get("doc_id") or ""
    out.sort(key=lambda x: (str(x.get("updated_at") or ""), str(x.get("file_name") or "")), reverse=True)
    return out


class ElasticsearchStoreService:
    """
    Elasticsearch store service for RAG system.
    Domain-aware via IndicesManager.
    Focuses on text-based keyword search without vector storage.
    """

    def __init__(self, conf: Configer, im: Optional[IndicesManager] = None, domain: Optional[str] = None, ensure: bool = True) -> None:
        self.conf = conf
        self.im = im or IndicesManager(conf, domain=domain)
        self.domain = self.im.domain
        # ensure=True(默认,写入/入库路径):幂等建全部索引。
        # ensure=False(读端点):不建索引,仅用于查询;调用方应先用 im.exists_all() 判定 domain
        # 是否已落地,不存在则直接返回空集,避免凭空造 {domain}_*_store 脏索引。
        if ensure:
            self.im.ensure_all()
        self.client = self.im.client
        # 启动期幂等触发 obf 接线（IK 断言 + 码表 init；未配置 $.obf 则休眠明文）
        _obf_bootstrap(conf)

    def upsert_chunks(self, items: List["ChunkUnit"], batch_size: int = 1000) -> int:
        """Upsert chunks for text-based search (no vectors)"""
        if not items:
            return 0
        
        total_inserted = 0
        
        for batch_start in range(0, len(items), batch_size):
            batch_end = min(batch_start + batch_size, len(items))
            batch_items = items[batch_start:batch_end]
            
            actions = []
            for it in batch_items:
                et = _obf_enc(it.text or "")
                es = _obf_enc(it.summary or "")
                if et is None or es is None:
                    logs.warn(f"obf 超长跳过 chunk_id={it.chunk_id}（混淆后超 65535，禁止静默截断）")
                    continue
                doc = {
                    "_index": self.im.chunk_idx,
                    "_id": it.chunk_id,
                    "_source": {
                        "chunk_id": it.chunk_id,
                        "doc_id": it.doc_id,
                        "chunk_index": int(it.chunk_index),
                        "metadata": it.metadata,
                        "text": et,
                        "summary": es,
                        "tags": _prepare_tags(it.tags),
                        "created_at": it.created_at,
                        "updated_at": it.updated_at,
                    }
                }
                actions.append(doc)
            
            try:
                success, failed = bulk(self.client, actions, stats_only=True)
                total_inserted += success
                if failed > 0:
                    logs.warn(f"Elasticsearch 批量写入部分失败 index={self.im.chunk_idx} success={success} failed={failed}")
                logs.info(f"Elasticsearch 批量写入完成 index={self.im.chunk_idx} batch={batch_start // batch_size + 1} count={success}")
            except Exception as e:
                logs.error(f"Elasticsearch 批量写入失败 index={self.im.chunk_idx}：{str(e)}", e)
                raise e
        
        # Refresh index to make documents searchable
        try:
            self.client.indices.refresh(index=self.im.chunk_idx)
        except Exception as e:
            logs.warn(f"Elasticsearch 索引刷新失败 index={self.im.chunk_idx}：{str(e)}")
        
        return total_inserted

    @staticmethod
    def _batch_list(items: List[str], batch_size: int) -> List[List[str]]:
        if batch_size <= 0:
            batch_size = 200
        return [items[i:i + batch_size] for i in range(0, len(items), batch_size)]

    def _collect_field_values_by_terms(
        self,
        index_name: str,
        terms_field: str,
        terms_values: List[str],
        output_field: str,
        batch_size: int = 200,
    ) -> List[str]:
        ret: List[str] = []
        if not terms_values:
            return ret
        for batch in self._batch_list(terms_values, batch_size):
            try:
                query = {"query": {"terms": {terms_field: batch}}, "_source": [output_field], "size": 10000}
                resp = self.client.search(index=index_name, body=query)
                for hit in (resp.get("hits", {}) or {}).get("hits", []) or []:
                    v = ((hit or {}).get("_source", {}) or {}).get(output_field)
                    if v is not None and str(v).strip():
                        ret.append(str(v).strip())
            except Exception as e:
                logs.warn(f"ES 查询字段集合失败 index={index_name} field={output_field}: {e}")
        return list(dict.fromkeys(ret))

    def find_first_chunk_ticket_by_doc_id(self, doc_id: str) -> Tuple[bool, str]:
        """Phase 5:按 doc_id 在 chunk_store 查首条记录,返回 (存在?, ticket)。

        替代 Milvus VectorStoreService.find_first_chunk_ticket_by_doc_id——去向量后
        dedup 改走 ES(明文 doc_id term 直达)。ticket 存于 metadata.ticket。
        """
        normalized = str(doc_id or "").strip()
        if not normalized:
            return False, ""
        try:
            if not self.client.indices.exists(index=self.im.chunk_idx):
                return False, ""
            query = {"query": {"term": {"doc_id": normalized}}, "_source": ["metadata"], "size": 1}
            resp = self.client.search(index=self.im.chunk_idx, body=query)
            hits = (resp.get("hits", {}) or {}).get("hits", []) or []
            if not hits:
                return False, ""
            md = ((hits[0] or {}).get("_source", {}) or {}).get("metadata")
            if isinstance(md, dict):
                return True, str(md.get("ticket") or "").strip()
            if isinstance(md, str):
                try:
                    parsed = json.loads(md)
                    if isinstance(parsed, dict):
                        return True, str(parsed.get("ticket") or "").strip()
                except Exception:
                    return True, ""
            return True, ""
        except Exception as e:
            logs.error(f"ES 按 doc_id 查 chunk ticket 失败 domain={self.domain} doc_id={normalized}: {e}", e)
            return False, ""

    def list_files_from_chunk_layer(self, include_tags: bool = False) -> List[Dict[str, Any]]:
        """Phase 5:从 ES chunk_store 聚合文件列表,替代 Milvus list_files_from_chunk_layer。

        返回每条:doc_id, file_name, chunk_count, created_at, updated_at(,tags)。
        用 doc_id terms 聚合 + top_hits 取 metadata.filename / created_at / updated_at。
        """
        try:
            if not self.client.indices.exists(index=self.im.chunk_idx):
                return []
            aggs: Dict[str, Any] = {
                "by_doc": {
                    "terms": {"field": "doc_id", "size": 100000},
                    "aggs": {
                        "latest": {"top_hits": {"size": 1, "_source": ["metadata", "created_at", "updated_at", "tags"]}},
                    },
                }
            }
            body = {"size": 0, "aggs": aggs}
            resp = self.client.search(index=self.im.chunk_idx, body=body)
            buckets = (((resp.get("aggregations", {}) or {}).get("by_doc", {}) or {}).get("buckets", [])) or []
            out: List[Dict[str, Any]] = []
            for b in buckets:
                doc_id = str(b.get("key") or "").strip()
                chunk_count = int(b.get("doc_count") or 0)
                hits = ((b.get("latest", {}) or {}).get("hits", {}).get("hits", [])) or []
                src = ((hits[0] or {}).get("_source", {})) if hits else {}
                md = src.get("metadata")
                if isinstance(md, str):
                    try:
                        md = json.loads(md)
                    except Exception:
                        md = {}
                md = md if isinstance(md, dict) else {}
                file_name = str(md.get("filename") or md.get("file_name") or doc_id or "").strip()
                item: Dict[str, Any] = {
                    "doc_id": doc_id,
                    "file_name": file_name,
                    "chunk_count": chunk_count,
                    "created_at": src.get("created_at"),
                    "updated_at": src.get("updated_at"),
                    "tags": [],
                }
                if include_tags:
                    tags = src.get("tags") or []
                    if isinstance(tags, list):
                        item["tags"] = [str(t).strip() for t in tags if str(t).strip()]
                out.append(item)
            out.sort(key=lambda x: (str(x.get("updated_at") or ""), str(x.get("file_name") or "")), reverse=True)
            return out
        except Exception as e:
            logs.error(f"ES chunk 文件列表查询失败 domain={self.domain} index={self.im.chunk_idx}: {e}", e)
            return []

    def _delete_by_query(self, index_name: str, query: Dict[str, Any]) -> int:
        try:
            if not self.client.indices.exists(index=index_name):
                return 0
            result = self.client.delete_by_query(index=index_name, body={"query": query})
            deleted = int(result.get("deleted", 0) or 0)
            try:
                self.client.indices.refresh(index=index_name)
            except Exception:
                pass
            return deleted
        except Exception as e:
            logs.error(f"ES delete_by_query 失败 index={index_name} query={query} err={e}", e)
            return 0

    def delete_all_by_doc_id(self, doc_id: str) -> Dict[str, int]:
        """
        按 doc_id 删除该文档在 ES 的 chunk/segment/qa/rule 全部记录。
        """
        normalized = str(doc_id or "").strip()
        result = {
            "chunk_deleted": 0,
            "segment_deleted": 0,
            "qa_deleted": 0,
            "rule_deleted": 0,
            "narrative_deleted": 0,
        }
        if not normalized:
            return result

        # 先拿 chunk_id -> segment_id，用于级联删除
        chunk_ids = self._collect_field_values_by_terms(
            index_name=self.im.chunk_idx,
            terms_field="doc_id",
            terms_values=[normalized],
            output_field="chunk_id",
        )

        # segment
        if chunk_ids:
            for batch in self._batch_list(chunk_ids, 200):
                result["segment_deleted"] += self._delete_by_query(
                    self.im.segment_idx,
                    {"terms": {"chunk_id": batch}},
                )

        # qa + chunk
        result["qa_deleted"] += self._delete_by_query(self.im.qa_idx, {"term": {"doc_id": normalized}})
        result["chunk_deleted"] += self._delete_by_query(self.im.chunk_idx, {"term": {"doc_id": normalized}})
        # rule(Phase 3):按 doc_id 删除该规则文档的全部条款
        result["rule_deleted"] += self._delete_by_query(self.im.rule_idx, {"term": {"doc_id": normalized}})
        # narrative(API 文档叙述章节):按 doc_id 删,否则 API 文档删除后叙述章节成永久孤儿。
        result["narrative_deleted"] += self._delete_by_query(self.im.narrative_idx, {"term": {"doc_id": normalized}})

        logs.info(
            f"ES 按 doc_id 删除完成 domain={self.domain} doc_id={normalized} "
            f"chunk={result['chunk_deleted']} segment={result['segment_deleted']} "
            f"qa={result['qa_deleted']} rule={result['rule_deleted']} "
            f"narrative={result['narrative_deleted']}"
        )
        return result

    def collect_doc_ids_by_filter(self, filters: "Filters") -> List[str]:
        """按 Filters 在 chunk 索引查出命中的 doc_id 去重列表(删除前收集,供 PG/raw 级联用)。

        遍历 chunk/qa/rule/narrative 四个索引(它们都有 doc_id 顶层字段),合并去重,
        覆盖不同 knowledge_type 的文档。segment 无 doc_id,靠 chunk_id 关联,这里不需要。
        """
        es_filter = FilterBuilder.toESFilter(filters)
        if not es_filter:
            return []
        doc_ids: List[str] = []
        for idx in (self.im.chunk_idx, self.im.qa_idx, self.im.rule_idx, self.im.narrative_idx):
            try:
                if not self.client.indices.exists(index=idx):
                    continue
                query = {"query": es_filter, "_source": ["doc_id"], "size": 10000}
                resp = self.client.search(index=idx, body=query)
                for hit in (resp.get("hits", {}) or {}).get("hits", []) or []:
                    v = ((hit or {}).get("_source", {}) or {}).get("doc_id")
                    if v is not None and str(v).strip():
                        doc_ids.append(str(v).strip())
            except Exception as e:
                logs.warn(f"collect_doc_ids_by_filter: 查 {idx} 失败: {e}")
        return list(dict.fromkeys(doc_ids))

    def upsert_segments(self, items: List["SegmentUnit"], batch_size: int = 1000) -> int:
        """Upsert segments for text-based search (no vectors)"""
        if not items:
            return 0
        
        total_inserted = 0
        
        for batch_start in range(0, len(items), batch_size):
            batch_end = min(batch_start + batch_size, len(items))
            batch_items = items[batch_start:batch_end]
            
            actions = []
            for it in batch_items:
                et = _obf_enc(it.text or "")
                es = _obf_enc(it.summary or "")
                if et is None or es is None:
                    logs.warn(f"obf 超长跳过 segment_id={it.segment_id}（混淆后超 65535，禁止静默截断）")
                    continue
                doc = {
                    "_index": self.im.segment_idx,
                    "_id": it.segment_id,
                    "_source": {
                        "segment_id": it.segment_id,
                        "chunk_id": it.chunk_id,
                        "segment_index": int(it.segment_index),
                        "metadata": it.metadata,
                        "text": et,
                        "summary": es,
                        "tags": _prepare_tags(it.tags),
                        "created_at": it.created_at,
                        "updated_at": it.updated_at,
                    }
                }
                actions.append(doc)
            
            try:
                success, failed = bulk(self.client, actions, stats_only=True)
                total_inserted += success
                if failed > 0:
                    logs.warn(f"Elasticsearch 批量写入部分失败 index={self.im.segment_idx} success={success} failed={failed}")
                logs.info(f"Elasticsearch 批量写入完成 index={self.im.segment_idx} batch={batch_start // batch_size + 1} count={success}")
            except Exception as e:
                logs.error(f"Elasticsearch 批量写入失败 index={self.im.segment_idx}：{str(e)}", e)
                raise e
        
        try:
            self.client.indices.refresh(index=self.im.segment_idx)
        except Exception as e:
            logs.warn(f"Elasticsearch 索引刷新失败 index={self.im.segment_idx}：{str(e)}")
        
        return total_inserted

    def upsert_qa(self, items: List["QAPair"], batch_size: int = 1000) -> int:
        """Upsert QA pairs for text-based search (no vectors)"""
        if not items:
            return 0
        
        total_inserted = 0
        
        for batch_start in range(0, len(items), batch_size):
            batch_end = min(batch_start + batch_size, len(items))
            batch_items = items[batch_start:batch_end]
            
            actions = []
            for it in batch_items:
                eq = _obf_enc(it.question or "")
                ea = _obf_enc(it.answer or "")
                if eq is None or ea is None:
                    logs.warn(f"obf 超长跳过 qa_id={it.qa_id}（混淆后超 65535，禁止静默截断）")
                    continue
                doc = {
                    "_index": self.im.qa_idx,
                    "_id": it.qa_id,
                    "_source": {
                        "qa_id": it.qa_id,
                        "doc_id": it.doc_id or "",
                        "chunk_id": it.chunk_id or "",
                        "question": eq,
                        "answer": ea,
                        "metadata": it.metadata,
                        "tags": _prepare_tags(it.tags),
                        "created_at": it.created_at,
                        "updated_at": it.updated_at,
                    }
                }
                actions.append(doc)
            
            try:
                success, failed = bulk(self.client, actions, stats_only=True)
                total_inserted += success
                if failed > 0:
                    logs.warn(f"Elasticsearch 批量写入部分失败 index={self.im.qa_idx} success={success} failed={failed}")
                logs.info(f"Elasticsearch 批量写入完成 index={self.im.qa_idx} batch={batch_start // batch_size + 1} count={success}")
            except Exception as e:
                logs.error(f"Elasticsearch 批量写入失败 index={self.im.qa_idx}：{str(e)}", e)
                raise e
        
        try:
            self.client.indices.refresh(index=self.im.qa_idx)
        except Exception as e:
            logs.warn(f"Elasticsearch 索引刷新失败 index={self.im.qa_idx}：{str(e)}")

        return total_inserted

    def upsert_rule_clauses(self, items: List[Dict[str, Any]], batch_size: int = 1000) -> int:
        """Phase 3:Upsert RULE 条款到 {domain}_rule_store(去向量化,无 embedding/Milvus)。

        items: List[dict],每项键:clause_id, doc_id, clause_no, chapter, section,
              chapter_path, text, metadata, tags, created_at, updated_at。
        - text 走 _obf_enc(条款正文混淆)。
        - clause_no/chapter/section/chapter_path 原样明文(结构标识符,供精确查找)。
        - _id = clause_id。
        """
        if not items:
            return 0

        total_inserted = 0
        for batch_start in range(0, len(items), batch_size):
            batch_end = min(batch_start + batch_size, len(items))
            batch_items = items[batch_start:batch_end]

            actions = []
            for it in batch_items:
                et = _obf_enc(it.get("text") or "")
                if et is None:
                    logs.warn(
                        f"obf 超长跳过 clause_id={it.get('clause_id')}（混淆后超 65535，禁止静默截断）"
                    )
                    continue
                doc = {
                    "_index": self.im.rule_idx,
                    "_id": it.get("clause_id") or "",
                    "_source": {
                        "clause_id": it.get("clause_id") or "",
                        "doc_id": it.get("doc_id") or "",
                        "clause_no": it.get("clause_no") or "",
                        "chapter": it.get("chapter") or "",
                        "section": it.get("section") or "",
                        "chapter_path": it.get("chapter_path") or "",
                        # Phase 8 文档树字段(缺省兼容旧调用:无则视为 clause 节点)
                        "node_id": it.get("node_id") or it.get("clause_id") or "",
                        "parent_id": it.get("parent_id") or "",
                        "node_type": it.get("node_type") or "clause",
                        "level": int(it.get("level") or 3),
                        "title": it.get("title") or it.get("chapter_path") or it.get("clause_no") or "",
                        "text": et,
                        "metadata": it.get("metadata") or {},
                        "tags": _prepare_tags(it.get("tags")),
                        "created_at": it.get("created_at") or "",
                        "updated_at": it.get("updated_at") or "",
                    },
                }
                actions.append(doc)

            try:
                success, failed = bulk(self.client, actions, stats_only=True)
                total_inserted += success
                if failed > 0:
                    logs.warn(
                        f"Elasticsearch 批量写入部分失败 index={self.im.rule_idx} success={success} failed={failed}"
                    )
                logs.info(
                    f"Elasticsearch 批量写入完成 index={self.im.rule_idx} batch={batch_start // batch_size + 1} count={success}"
                )
            except Exception as e:
                logs.error(f"Elasticsearch 批量写入失败 index={self.im.rule_idx}：{str(e)}", e)
                raise e

        try:
            self.client.indices.refresh(index=self.im.rule_idx)
        except Exception as e:
            logs.warn(f"Elasticsearch 索引刷新失败 index={self.im.rule_idx}：{str(e)}")

        return total_inserted

    def upsert_api_narrative(self, items: List[Dict[str, Any]], batch_size: int = 1000) -> int:
        """Phase 4:Upsert API 叙述章节到 {domain}_api_narrative_store(PageIndex 双通道)。

        items: List[dict],每项键:narrative_id, doc_id, section_path, text, metadata,
              tags, created_at, updated_at;Phase B 树字段 node_id/parent_id/node_type/
              level/title(可选,缺则不写)。text 走 _obf_enc(混淆)。_id = narrative_id。

        Bug A 防御:单块文本过长时,obf 编码会调 ES `_analyze`,超 10000 token 上限会
        BadRequestError 崩(与 ObfTooLong 的 65535 字符上限不同维度)。此处按字符预算
        (~3000,CJK ik_smart 仍 <10000 token)把长文本切成多块独立入 ES,各带 narrative_id
        后缀,既不崩也不丢数据;短文本原样单块。
        """
        if not items:
            return 0
        _NARR_BUDGET = 3000
        total_inserted = 0
        for batch_start in range(0, len(items), batch_size):
            batch = items[batch_start: batch_start + batch_size]
            actions = []
            for it in batch:
                nid = it.get("narrative_id") or ""
                base_text = it.get("text") or ""
                chunks = _split_long_text(base_text, _NARR_BUDGET) if len(base_text) > _NARR_BUDGET else [base_text]
                for k, chunk in enumerate(chunks):
                    et = _obf_enc(chunk)
                    if et is None:
                        logs.warn(f"obf 超长跳过 narrative_id={nid}#{k}")
                        continue
                    sub_id = nid if len(chunks) == 1 else f"{nid}#{k}"
                    doc = {
                        "_index": self.im.narrative_idx,
                        "_id": sub_id,
                        "_source": {
                            "narrative_id": sub_id,
                            "doc_id": it.get("doc_id") or "",
                            "section_path": it.get("section_path") or "",
                            # Phase B 树字段(同一 section_path 的多 chunk 共享;缺则空字符串)
                            "node_id": it.get("node_id") or "",
                            "parent_id": it.get("parent_id") or "",
                            "node_type": it.get("node_type") or "",
                            "level": it.get("level") if it.get("level") is not None else 0,
                            "title": it.get("title") or "",
                            "text": et,
                            "metadata": it.get("metadata") or {},
                            "tags": _prepare_tags(it.get("tags")),
                            "created_at": it.get("created_at") or "",
                            "updated_at": it.get("updated_at") or "",
                        },
                    }
                    actions.append(doc)
            try:
                success, failed = bulk(self.client, actions, stats_only=True)
                total_inserted += success
                if failed > 0:
                    logs.warn(f"Elasticsearch 批量写入部分失败 index={self.im.narrative_idx} success={success} failed={failed}")
                logs.info(f"Elasticsearch 批量写入完成 index={self.im.narrative_idx} count={success}")
            except Exception as e:
                logs.error(f"Elasticsearch 批量写入失败 index={self.im.narrative_idx}：{str(e)}", e)
                raise e
        try:
            self.client.indices.refresh(index=self.im.narrative_idx)
        except Exception as e:
            logs.warn(f"Elasticsearch 索引刷新失败 index={self.im.narrative_idx}：{str(e)}")
        return total_inserted

    def search_by_text(self, index_name: str, query_text: str, k: int = 10,
                       filters: Optional[Dict[str, Any]] = None,
                       search_fields: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """
        Perform text-based keyword search on specified index.
        
        Args:
            index_name: Name of the index to search
            query_text: Query text for keyword search
            k: Number of results to return
            filters: Optional filters to apply (Elasticsearch query DSL)
            search_fields: Fields to search in (default: ["text", "summary", "question", "answer"])
        
        Returns:
            List of matching documents with scores
        """
        if not search_fields:
            search_fields = ["text", "summary", "question", "answer"]
        
        try:
            must_clauses = []
            
            # Multi-match query for text search
            must_clauses.append({
                "multi_match": {
                    "query": query_text,
                    "fields": search_fields,
                    "type": "best_fields",
                    "operator": "or"
                }
            })
            
            # Add filters if provided
            if filters:
                must_clauses.append(filters)
            
            query = {
                "query": {
                    "bool": {
                        "must": must_clauses
                    }
                }
            }
            
            result = self.client.search(index=index_name, body=query, size=k)
            
            hits = []
            for hit in result["hits"]["hits"]:
                doc = hit["_source"]
                doc["_score"] = hit["_score"]
                doc["_id"] = hit["_id"]
                hits.append(doc)
            
            return hits
        except Exception as e:
            logs.error(f"Elasticsearch 文本搜索失败 index={index_name}：{str(e)}", e)
            return []

    def list_all_qa(self) -> List[Dict[str, Any]]:
        """
        Query and return all records from the QA index.
        """
        try:
            query = {"match_all": {}}
            result = self.client.search(index=self.im.qa_idx, body={"query": query}, size=10000)
            
            records = []
            for hit in result["hits"]["hits"]:
                doc = hit["_source"]
                doc["_id"] = hit["_id"]
                records.append(doc)
            
            logs.info(f"Elasticsearch QA 查询成功 index={self.im.qa_idx} count={len(records)}")
            return records
        except Exception as e:
            logs.error(f"Elasticsearch QA 查询失败 index={self.im.qa_idx}：{str(e)}", e)
            return []

    def _delete_by_filter_level(self, level: str, filters: Filters) -> int:
        """
        Internal helper — delete records for a single logical level (chunk/segment/qa).
        Returns numeric deleted count when available, otherwise 0.
        """
        if not filters:
            return 0

        name_map = {
            "chunk": self.im.chunk_idx,
            "segment": self.im.segment_idx,
            "qa": self.im.qa_idx,
            "rule": self.im.rule_idx,
            "narrative": self.im.narrative_idx,
        }
        idx_name = name_map.get(level)
        if not idx_name:
            logs.warn(f"_delete_by_filter_level: unknown level={level}")
            return 0

        es_filter = FilterBuilder.toESFilter(filters)
        if not es_filter:
            logs.info(f"_delete_by_filter_level: level={level} -> no filter generated, skip")
            return 0

        try:
            query = {"query": es_filter}
            result = self.client.delete_by_query(index=idx_name, body=query)
            deleted_count = result.get("deleted", 0)
            
            logs.info(f"_delete_by_filter_level: level={level} index={idx_name} deleted_count={deleted_count}")
            
            # Refresh index
            try:
                self.client.indices.refresh(index=idx_name)
            except Exception as e:
                logs.warn(f"_delete_by_filter_level: refresh failed for index={idx_name} : {e}")
            
            return deleted_count
        except Exception as e:
            logs.error(f"_delete_by_filter_level: level={level} index={idx_name} failed: {e}", e)
            return 0

    def delete_by_filter(self, filters: Filters) -> int:
        """
        Public: delete records matching Filters across all logical levels:
        chunk, segment, qa.

        Returns the sum of deleted counts where available.
        """
        if not filters:
            logs.info("delete_by_filter: no filters provided -> nothing to delete")
            return 0

        total_deleted = 0
        for level in ("chunk", "segment", "qa", "rule", "narrative"):
            try:
                total_deleted += self._delete_by_filter_level(level, filters)
            except Exception as e:
                logs.error(f"delete_by_filter: internal delete failed for level={level} : {e}", e)
                # continue with other levels

        logs.info(f"delete_by_filter: total_deleted={total_deleted}")
        return total_deleted

    def delete_by_filenames_and_tags(self, filenames: Optional[List[str]] = None, tags: Optional[List[str]] = None) -> int:
        """
        Convenience: delete records that match any of the given filenames and (optionally) tags.
        - filenames: list of filenames (with or without extension). Matches multiple extensions automatically.
        - tags: optional list of tags to AND with filename filter (i.e. filename AND tags).

        Returns the sum of deleted counts where available.
        """
        if not filenames and not tags:
            logs.info("delete_by_filenames_and_tags: no filenames or tags provided -> nothing to delete")
            return 0

        # Build combined Filters using FilterBuilder helper
        filters_built = FilterBuilder.build_filters_from_filenames_and_tags(filenames=filenames or [], tags=tags or [])

        # If neither filter nor tags present, nothing to delete
        if not getattr(filters_built, "milvus_filter", None) and not getattr(filters_built, "tags", None):
            logs.info("delete_by_filenames_and_tags: unable to construct filter -> nothing to delete")
            return 0

        logs.info(f"delete_by_filenames_and_tags: filenames={filenames} tags={tags}")
        return self.delete_by_filter(filters_built)
