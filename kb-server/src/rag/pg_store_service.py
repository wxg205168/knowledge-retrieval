# -*- coding: utf-8 -*-
"""Phase 4:PostgreSQL 结构化知识存储(TESTCASE/API/MAPPING/QA)。

仿 es_store_service.py 的 IndicesManager/ElasticsearchStoreService 分层:
  - PGConnection:从 $.postgres 读连接参数,建连接(连接级,无连接池依赖,低流量足够)。
  - PGSchemaManager(conf, domain):per-domain 建表/删表(CREATE TABLE IF NOT EXISTS),
    仿 IndicesManager.ensure_all / drop_all_indices。
  - PGStoreService(conf, domain):upsert_* + recall_* + delete_by_doc_id。

obf 分工(见 memory milvus-removed-vector-technique-ok):
  - 标识符列(scenario/test_name/table_name/cn_name/object_no/field_name/msg_type/
    field_tag/section_path/qa_id):**明文**存储 + btree 索引,SQL WHERE/LIKE 直接命中。
  - 自由文本列(step/expected/field_desc/field_comment/answer):**obf 编码**(encode_or_skip),
    读出 decode_or_plain 还原明文供 citation。不在 PG 做全文检索——自由文本模糊走 ES。
  - QA question:obf 编码 + question_hash(md5 of encoded) btree 索引,exact-match 走 hash 直达。

domain 校验 ^[a-z0-9]+$ 与 knowledge_domains 一致;表名 {domain}_{type}。
"""
from __future__ import annotations

import hashlib
import re
import threading
from typing import Any, Dict, List, Optional, Tuple

from commons import logs
from commons.confs import Configer

# psycopg 3(Phase 4)。psycopg[binary] 自包含 wheel,slim 免 libpq-dev。
try:
    import psycopg  # type: ignore
    _PSYCOPG_OK = True
except Exception as e:  # pragma: no cover
    psycopg = None  # type: ignore
    _PSYCOPG_OK = False
    logs.warn(f"[pg_store] psycopg 未安装,PG 结构化知识降级不可用: {e}")

from rag.obf import encode_or_skip as _obf_enc
from rag.obf import decode_or_plain as _obf_dec
from rag.obf import query_or_plain as _obf_q


_DOMAIN_RE = re.compile(r"^[a-z0-9]+$")

# per-domain 表定义:表后缀 -> (建表 SQL 模板, 列说明)
# 标识符列明文;自由文本列(_OBF 后缀)走 obf。question_hash 用于 QA exact-match 直达。
# id 为主键(内容哈希,幂等 upsert)。

_TABLE_DEFS: Dict[str, str] = {
    "testcase": (
        "CREATE TABLE IF NOT EXISTS {schema}.{tbl} ("
        " id TEXT PRIMARY KEY,"
        " doc_id TEXT NOT NULL,"
        " case_id TEXT,"
        " scenario TEXT,"
        " test_name TEXT,"
        " step_no TEXT,"
        " step TEXT,"
        " expected TEXT,"
        " purpose TEXT,"
        " precondition TEXT,"
        " payload JSONB,"
        " source_file TEXT,"
        " tags TEXT[],"
        " created_at TEXT,"
        " updated_at TEXT"
        ")"
    ),
    "db_table": (
        "CREATE TABLE IF NOT EXISTS {schema}.{tbl} ("
        " id TEXT PRIMARY KEY,"
        " doc_id TEXT NOT NULL,"
        " table_name TEXT,"
        " cn_name TEXT,"
        " object_no TEXT,"
        " module TEXT,"
        " source_file TEXT,"
        " tags TEXT[],"
        " created_at TEXT,"
        " updated_at TEXT"
        ")"
    ),
    "db_field": (
        "CREATE TABLE IF NOT EXISTS {schema}.{tbl} ("
        " id TEXT PRIMARY KEY,"
        " doc_id TEXT NOT NULL,"
        " table_name TEXT,"
        " field_name TEXT,"
        " field_type TEXT,"
        " nullable TEXT,"
        " field_desc TEXT,"
        " field_comment TEXT,"
        " source_file TEXT,"
        " tags TEXT[],"
        " created_at TEXT,"
        " updated_at TEXT"
        ")"
    ),
    "interface_message": (
        "CREATE TABLE IF NOT EXISTS {schema}.{tbl} ("
        " id TEXT PRIMARY KEY,"
        " doc_id TEXT NOT NULL,"
        " msg_type TEXT,"
        " msg_name TEXT,"
        " business TEXT,"
        " platform TEXT,"
        " section_path TEXT,"
        " source_file TEXT,"
        " tags TEXT[],"
        " created_at TEXT,"
        " updated_at TEXT"
        ")"
    ),
    "interface_field": (
        "CREATE TABLE IF NOT EXISTS {schema}.{tbl} ("
        " id TEXT PRIMARY KEY,"
        " doc_id TEXT NOT NULL,"
        " msg_type TEXT,"
        " field_tag TEXT,"
        " field_name TEXT,"
        " field_type TEXT,"
        " field_length TEXT,"
        " field_desc TEXT,"
        " section_path TEXT,"
        " source_file TEXT,"
        " tags TEXT[],"
        " created_at TEXT,"
        " updated_at TEXT"
        ")"
    ),
    "qa": (
        "CREATE TABLE IF NOT EXISTS {schema}.{tbl} ("
        " id TEXT PRIMARY KEY,"
        " doc_id TEXT NOT NULL,"
        " qa_id TEXT,"
        " question TEXT,"
        " question_hash TEXT,"
        " answer TEXT,"
        " source_file TEXT,"
        " tags TEXT[],"
        " created_at TEXT,"
        " updated_at TEXT"
        ")"
    ),
    # Phase 9a KG-lite:跨存储实体/关系层(只存实体引用+关系,不存全文)。
    # source_type=RULE/TESTCASE/API/MAPPING/QA;source_ref 指回原记录(clause_id→ES;
    # testcase.id→PG;msg_type→API;table_name→DB_TABLE;table_name\x1ffield_name→DB_FIELD)。
    "kg_node": (
        "CREATE TABLE IF NOT EXISTS {schema}.{tbl} ("
        " id TEXT PRIMARY KEY,"
        " doc_id TEXT NOT NULL,"
        " entity_type TEXT,"
        " entity_id TEXT,"
        " name TEXT,"
        " aliases TEXT[],"
        " source_type TEXT,"
        " source_ref TEXT,"
        " created_at TEXT,"
        " updated_at TEXT"
        ")"
    ),
    # kg_edge:跨类型关系(同类内边现有 recall 已按共享列处理,不建)。source=
    # deterministic(共享列等值)/heuristic(串匹配)。doc_id=推导出该边的文档(删 doc 连带清边)。
    "kg_edge": (
        "CREATE TABLE IF NOT EXISTS {schema}.{tbl} ("
        " id TEXT PRIMARY KEY,"
        " doc_id TEXT,"
        " src_node TEXT,"
        " dst_node TEXT,"
        " rel_type TEXT,"
        " weight REAL,"
        " source TEXT,"
        " created_at TEXT"
        ")"
    ),
}

# 六张"业务结构化"表(有 doc_id/source_file/tags 列,承载文件级来源)。
# kg_node/kg_edge 是 Phase 9a 的图谱表(只有 doc_id,无 source_file/tags),
# 不应进 list_files_pg / domain_has_structured 的文件清单与落地判定——否则
# list_files_pg 的 `SELECT source_file, tags FROM kg_node` 会因列缺失报错
# (虽被 per-table try 吞掉,但每域一条噪声且浪费一轮查询)。
_STRUCTURED_TABLES: Tuple[str, ...] = ("testcase", "db_table", "db_field",
                                       "interface_message", "interface_field", "qa")

# 标识符列 btree 索引(明文,供 ILIKE/= 快速过滤)
_INDEX_DEFS: Dict[str, List[Tuple[str, str]]] = {
    "testcase": [("scenario", "scenario"), ("test_name", "test_name")],
    "db_table": [("table_name", "table_name"), ("cn_name", "cn_name")],
    "db_field": [("table_name", "table_name"), ("field_name", "field_name")],
    "interface_message": [("msg_type", "msg_type")],
    "interface_field": [("msg_type", "msg_type"), ("field_name", "field_name"), ("field_tag", "field_tag")],
    "qa": [("question_hash", "question_hash"), ("qa_id", "qa_id")],
    "kg_node": [("entity_type", "entity_type"), ("name", "name"), ("source_type", "source_type")],
    "kg_edge": [("src_node", "src_node"), ("dst_node", "dst_node")],
}

# 存量表列演进:已存在表(CREATE TABLE IF NOT EXISTS 不会加列)用幂等 ALTER 补列。
# (suffix, col, type) 列表,ensure_all 建表后逐个 ADD COLUMN IF NOT EXISTS。
_COLUMN_ADDS: Dict[str, List[Tuple[str, str]]] = {
    "testcase": [("purpose", "TEXT"), ("precondition", "TEXT"), ("payload", "JSONB")],
    # 业务知识图谱(Phase 9b):BUSINESS 节点存业务说明,其余 entity_type 留 NULL。
    "kg_node": [("description", "TEXT")],
}


def _parse_pg_conn(conf: Configer) -> Dict[str, Any]:
    """读 $.postgres,返回连接参数。"""
    pg = (conf or {}).find_first_value("$.postgres") or {}
    return {
        "enabled": bool(pg.get("enabled", False)),
        "host": str(pg.get("host", "kb-postgres")),
        "port": int(pg.get("port", 5432)),
        "user": str(pg.get("user", "kb")),
        "password": str(pg.get("password", "kb")),
        "database": str(pg.get("database", "kb")),
        "min_conn": int(pg.get("min_conn", 1)),
        "max_conn": int(pg.get("max_conn", 10)),
    }


def _dsn(pg: Dict[str, Any]) -> str:
    return (
        f"host={pg['host']} port={pg['port']} dbname={pg['database']} "
        f"user={pg['user']} password={pg['password']} connect_timeout=5"
    )


# 线程本地连接缓存(按 dsn)。gevent monkey.patch_all 后 threading.local 为 greenlet 级,
# 每个 worker 线程/请求 greenlet 拿到独立连接 → _upsert_rows 的 autocommit 翻转不再跨线程
# 竞态(原先模块级单连接被多线程共享,A 的 commit 可能提交 B 的半截写入)。免 psycopg-pool 依赖。
_CONN_LOCAL = threading.local()


def _get_connection(conf: Configer) -> Optional["psycopg.Connection"]:
    """取(或建并缓存到当前线程/绿色程)一个 psycopg 连接。失败返回 None。

    每个线程/greenlet 独享连接,_upsert_rows 的 autocommit 翻转不会与其它线程交错。
    """
    if not _PSYCOPG_OK:
        return None
    pg = _parse_pg_conn(conf)
    if not pg["enabled"]:
        return None
    dsn = _dsn(pg)
    cache = getattr(_CONN_LOCAL, "cache", None)
    if cache is None:
        cache = {}
        _CONN_LOCAL.cache = cache
    conn = cache.get(dsn)
    if conn is not None:
        try:
            # 轻量探活;失败则丢弃重建
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
            return conn
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            cache.pop(dsn, None)
    try:
        conn = psycopg.connect(dsn, autocommit=True)
        cache[dsn] = conn
        logs.info(f"[pg_store] PG 连接已建立(线程本地) host={pg['host']} db={pg['database']}")
        return conn
    except Exception as e:
        logs.warn(f"[pg_store] PG 连接失败(结构化知识降级): {e}")
        return None


def pg_enabled(conf: Configer) -> bool:
    """PG 是否可用($.postgres.enabled=true 且连接可建)。供 ingest/recall 判降级。"""
    if not _PSYCOPG_OK:
        return False
    pg = _parse_pg_conn(conf)
    if not pg["enabled"]:
        return False
    return _get_connection(conf) is not None


def kg_enabled(conf: Configer) -> bool:
    """KG-lite 是否启用($.agentic_rag.kg.enabled,默认 true)+ PG 可用。
    入库建图与检索图扩展均以此为守卫;关掉则图层完全旁路,主链路不受影响。
    """
    if not pg_enabled(conf):
        return False
    kg = (conf or {}).find_first_value("$.agentic_rag.kg") or {}
    return bool(kg.get("enabled", True))


def _validate_domain(domain: str) -> str:
    d = str(domain or "").strip().lower()
    if not _DOMAIN_RE.match(d):
        raise ValueError(f"非法 domain={domain!r}(需 ^[a-z0-9]+$)")
    return d


def _hash_id(*parts: str) -> str:
    """内容哈希 id,幂等 upsert 主键。"""
    h = hashlib.sha256("|".join(str(p) for p in parts).encode("utf-8")).digest()[:16].hex()
    return h


def _md5(s: str) -> str:
    return hashlib.md5((s or "").encode("utf-8")).hexdigest()


# 问题词/停用词与分隔符:用于把自然语言问句切成可做 ILIKE 子串的检索词。
# 结构化标识符列是明文中文/英文,ILIKE %整句% 会因整句非子串而全部 miss;
# 切词后 OR 匹配各检索词,语义近似 ES BM25 的 token OR(见 memory agentic-keyword-channel-attr-mismatch)。
_QA_SPLIT = re.compile(
    r"[?？!！,，。;；:、\s/\\|()\[\]（）【】《》""'\"']+"
    r"|有哪些|有没有|是不是|是什么|什么样|怎么样的|怎样|如何|能否|可以|是否"
    r"|请问|麻烦|帮我|我想|看一下|查看|查询|列出|列举|告诉我|哪些|什么|多少|几个"
    r"|测试用例|用例|场景|步骤|预期|规则|条款|规定|字段|说明|描述"
    r"|的吗|的呢|吧|啊|嘛|的|了|与|和|及|以及|或者|还是"
)


_CJK_RUN = re.compile(r"[一-鿿]+")


def _extract_terms(q: str, min_len: int = 2, max_terms: int = 12) -> List[str]:
    """把自然语言问句切成检索词(供 ILIKE OR 匹配)。

    策略:先按问题词/标点切分去停用词,再对**长中文串**做 2-gram 滑窗细分
    (整段长中文 ILIKE 命中率极低,滑窗后 "融资"/"信用"/"账户"/"资金" 等子词可命中)。
    短串(≤4 字符)与非中文(uftfundreal 等)整段保留。去重,最多 max_terms 个。
    例:"限价融资买入有哪些测试用例" → ["限价","价融","融资","资买","买入","测试"]
        "融资融券信用账户资金不足导致委托失败的测试场景有哪些"
        → ["融资","资融","融券","券信","信用","用账","账户","户资","资金","金不","不足","足导"]
    """
    q = (q or "").strip()
    if not q:
        return []
    parts = _QA_SPLIT.split(q)
    terms: List[str] = []
    seen: set = set()

    def _add(t: str) -> None:
        if t in seen or len(terms) >= max_terms:
            return
        seen.add(t)
        terms.append(t)

    for p in parts:
        p = p.strip()
        if len(p) < min_len:
            continue
        # 长纯中文串(≥3)：整词 + 2-gram 滑窗并存。
        # 整词命中精确（如"深交所"命中文件名"…深交所-普通交易…"），
        # 2-gram 提升近义/简称召回（如"普通交易"→"普通"命中正文"普通委托"）。
        if len(p) >= 3 and _CJK_RUN.fullmatch(p):
            _add(p)
            for i in range(len(p) - 1):
                _add(p[i : i + 2])
        else:
            _add(p)
    return terms


def _build_or_ilike(columns: List[str], terms: List[str]) -> Tuple[str, List[str]]:
    """构造 (scenario ILIKE %t1% OR test_name ILIKE %t1% OR ...) 子句 + 参数。

    返回 (clause_sql, params)。terms 为空时返回 ("FALSE", [])。
    """
    if not terms:
        return "FALSE", []
    clauses: List[str] = []
    params: List[str] = []
    for col in columns:
        for t in terms:
            clauses.append(f"{col} ILIKE %s")
            params.append(f"%{t}%")
    return " OR ".join(clauses), params


def _build_and_ilike(columns: List[str], must_terms: List[str]) -> Tuple[str, List[str]]:
    """构造 AND 收紧子句:每个 must_term 必须命中**任一**列。
    即 ((col1 ILIKE %t1% OR col2 ILIKE %t1%) AND (col1 ILIKE %t2% OR col2 ILIKE %t2%) ...)。
    用于 Loop Engineer 阶段 C:TESTCASE 收紧(必须同时命中多个维度词)。
    must_terms 为空 → 返回 ("FALSE", [])。
    """
    if not must_terms:
        return "FALSE", []
    blocks: List[str] = []
    params: List[str] = []
    for t in must_terms:
        col_clauses = [f"{col} ILIKE %s" for col in columns]
        blocks.append("(" + " OR ".join(col_clauses) + ")")
        params.extend([f"%{t}%"] * len(columns))
    return " AND ".join(blocks), params


def _ensure_obf_for_decode(conf: Configer) -> None:
    """幂等确保 obf 码表已装载(读路径 decode_or_plain 依赖)。
    已 init → 直接返回。否则尝试完整 bootstrap(含 IK 断言,需 ES);ES/IK 不可用时
    退化为 `init(vocab_path)`(StubTokenizer)——仅够解码,不用于 encode/query_or_plain。
    任何异常都只告警不抛,避免阻塞 PG 读路径(最坏 decode 原样穿过)。
    """
    try:
        from rag.obf import is_initialized
        if is_initialized():
            return
        obf_cfg = (conf.find_first_value("$.obf") if conf is not None else None) or {}
        vp = obf_cfg.get("vocab_path")
        if not vp:
            return  # 混淆休眠(明文),decode 原样穿过即正确
        try:
            from rag.obf_bootstrap import bootstrap
            bootstrap(conf)
            return
        except Exception as e:
            logs.warn(f"[pg_store] obf 完整 bootstrap 失败,退化为仅解码 init: {e}")
        # 退化:仅装码表供 decode(StubTokenizer 仅填结构),置 decode_only=True
        # 使 encode_or_skip/query_or_plain 走明文穿透,避免用 Stub 分词产出与 ik_smart
        # 进程不一致的错码污染 ES 索引。
        from rag.obf import init
        init(vp, decode_only=True)
    except Exception as e:
        logs.warn(f"[pg_store] _ensure_obf_for_decode 失败,decode 将原样穿过: {e}")


class PGSchemaManager:
    """per-domain 建表/删表(仿 IndicesManager)。"""

    def __init__(self, conf: Configer, domain: Optional[str] = None) -> None:
        self.conf = conf
        self.domain = _validate_domain(domain or "")
        self._conn = _get_connection(conf)

    @property
    def available(self) -> bool:
        return self._conn is not None

    def _table(self, suffix: str) -> str:
        return f"{self.domain}_{suffix}"

    @property
    def table_names(self) -> List[str]:
        """该域全部 per-domain 表名(创建/删除清单)。"""
        return [self._table(s) for s in _TABLE_DEFS.keys()]

    def ensure_all(self) -> bool:
        """建 6 张 per-domain 表 + 标识符列索引。返回是否成功。"""
        if self._conn is None:
            logs.warn(f"[pg_schema] PG 不可用,跳过建表 domain={self.domain}")
            return False
        try:
            with self._conn.cursor() as cur:
                for suffix, ddl in _TABLE_DEFS.items():
                    cur.execute(ddl.format(schema="public", tbl=self._table(suffix)))
                # 列演进:对已存在表幂等补列(CREATE IF NOT EXISTS 不会加列)
                for suffix, adds in _COLUMN_ADDS.items():
                    tbl = self._table(suffix)
                    for col, coltype in adds:
                        cur.execute(
                            f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS {col} {coltype}"
                        )
                for suffix, idxs in _INDEX_DEFS.items():
                    tbl = self._table(suffix)
                    for col, idxname in idxs:
                        cur.execute(
                            f"CREATE INDEX IF NOT EXISTS {tbl}_{idxname}_idx ON {tbl} ({col})"
                        )
            logs.info(f"[pg_schema] PG 建表/索引完成 domain={self.domain}")
            return True
        except Exception as e:
            logs.error(f"[pg_schema] PG 建表失败 domain={self.domain}: {e}", e)
            return False

    def drop_all_tables(self) -> Dict[str, Any]:
        result = {"domain": self.domain, "pg_tables_dropped": [], "pg_tables_failed": []}
        if self._conn is None:
            return result
        for suffix in _TABLE_DEFS.keys():
            tbl = self._table(suffix)
            try:
                with self._conn.cursor() as cur:
                    cur.execute(f"DROP TABLE IF EXISTS {tbl} CASCADE")
                result["pg_tables_dropped"].append(tbl)
                logs.info(f"[pg_schema] PG 表已删除 {tbl}")
            except Exception as e:
                result["pg_tables_failed"].append(tbl)
                logs.error(f"[pg_schema] PG 表删除失败 {tbl}: {e}", e)
        return result


class PGStoreService:
    """结构化知识 upsert/recall。持有 PGSchemaManager + 共享连接。"""

    def __init__(self, conf: Configer, domain: Optional[str] = None) -> None:
        self.conf = conf
        self.domain = _validate_domain(domain or "")
        self._conn = _get_connection(conf)
        # recall/count 读路径要对自由文本列 decode_or_plain,须确保 obf 码表已装载。
        # 正常启动期 ES/vector store 接线会 bootstrap(含 IK 断言),但 /answer 计数短路
        # 与 PG-only 召回可能先于任何 ES 调用进本进程 → _cb 仍 None → decode 原样穿过(乱码)。
        # 这里幂等补一次:已 init 则 noop;否则尝试完整 bootstrap,失败则退化为
        # init(decode_only=True)(仅装逆码表够解码,encode/query_or_plain 走明文不产错码)。
        _ensure_obf_for_decode(conf)

    @property
    def available(self) -> bool:
        return self._conn is not None

    def ensure_schema(self) -> bool:
        """调用方入库前确保表存在(幂等)。"""
        if self._conn is None:
            return False
        return PGSchemaManager(self.conf, self.domain).ensure_all()

    # ---------------- upsert ----------------

    def _upsert_rows(self, table_suffix: str, columns: List[str], rows: List[Tuple[Any, ...]]) -> int:
        if self._conn is None or not rows:
            return 0
        tbl = f"{self.domain}_{table_suffix}"
        cols_sql = ", ".join(columns)
        # ON CONFLICT(id) DO UPDATE:幂等重导
        set_cols = [c for c in columns if c != "id"]
        set_sql = ", ".join(f"{c}=EXCLUDED.{c}" for c in set_cols) if set_cols else "doc_id=EXCLUDED.doc_id"
        sql = f"INSERT INTO {tbl} ({cols_sql}) VALUES ({', '.join(['%s']*len(columns))}) ON CONFLICT (id) DO UPDATE SET {set_sql}"
        inserted = 0
        try:
            # 单事务批量提交
            self._conn.autocommit = False
            try:
                with self._conn.cursor() as cur:
                    cur.executemany(sql, rows)
                self._conn.commit()
                inserted = len(rows)
            except Exception:
                self._conn.rollback()
                raise
            finally:
                self._conn.autocommit = True
        except Exception as e:
            logs.error(f"[pg_store] upsert 失败 table={tbl} rows={len(rows)}: {e}", e)
        return inserted

    def upsert_testcase(self, rows: List[Dict[str, Any]]) -> int:
        from psycopg.types.json import Jsonb
        out_rows = []
        for r in rows:
            doc_id = str(r.get("doc_id") or "")
            case_id = str(r.get("case_id") or "")
            rid = _hash_id(doc_id, case_id, str(r.get("step_no") or ""))
            step = _obf_enc(str(r.get("step") or ""))
            expected = _obf_enc(str(r.get("expected") or ""))
            # obf 超长降级为空(不丢整行):payload 已保留 step/expected 明文原文,固定列
            # 留空不影响 recall(payload 文本并入 haystack)+ count(不计 expected)。原先 continue
            # 会把刚算好的 payload 一并丢掉,架空 hybrid 兜底。
            if step is None:
                logs.warn(f"[pg_store] testcase step obf 超长,降级为空(payload 保留原文) case_id={case_id}")
                step = ""
            if expected is None:
                logs.warn(f"[pg_store] testcase expected obf 超长,降级为空(payload 保留原文) case_id={case_id}")
                expected = ""
            # purpose/precondition 为辅述列:obf 编码,超长降级为空(不丢整行)。
            purpose = _obf_enc(str(r.get("purpose") or ""))
            precondition = _obf_enc(str(r.get("precondition") or ""))
            purpose = purpose if purpose is not None else ""
            precondition = precondition if precondition is not None else ""
            # payload:整行所有列 {表头: 单元格原文},全明文(放宽 obf,用户决策)。
            # 固定列投影仍 obf(向后兼容现有 recall/decode);payload 兜底未识别列 + 明文保全。
            payload = r.get("payload")
            payload_jsonb = Jsonb(payload) if isinstance(payload, dict) and payload else None
            out_rows.append((
                rid, doc_id, case_id,
                str(r.get("scenario") or ""),
                str(r.get("test_name") or ""),
                str(r.get("step_no") or ""),
                step, expected,
                purpose, precondition,
                payload_jsonb,
                str(r.get("source_file") or ""),
                list(r.get("tags") or []),
                str(r.get("created_at") or ""),
                str(r.get("updated_at") or ""),
            ))
        return self._upsert_rows("testcase", [
            "id", "doc_id", "case_id", "scenario", "test_name", "step_no",
            "step", "expected", "purpose", "precondition", "payload",
            "source_file", "tags", "created_at", "updated_at",
        ], out_rows)

    def upsert_db_tables(self, rows: List[Dict[str, Any]]) -> int:
        out_rows = []
        for r in rows:
            doc_id = str(r.get("doc_id") or "")
            table_name = str(r.get("table_name") or "")
            rid = _hash_id(doc_id, table_name)
            out_rows.append((
                rid, doc_id, table_name,
                str(r.get("cn_name") or ""),
                str(r.get("object_no") or ""),
                str(r.get("module") or ""),
                str(r.get("source_file") or ""),
                list(r.get("tags") or []),
                str(r.get("created_at") or ""),
                str(r.get("updated_at") or ""),
            ))
        return self._upsert_rows("db_table", [
            "id", "doc_id", "table_name", "cn_name", "object_no", "module",
            "source_file", "tags", "created_at", "updated_at",
        ], out_rows)

    def upsert_db_fields(self, rows: List[Dict[str, Any]]) -> int:
        out_rows = []
        for r in rows:
            doc_id = str(r.get("doc_id") or "")
            table_name = str(r.get("table_name") or "")
            field_name = str(r.get("field_name") or "")
            rid = _hash_id(doc_id, table_name, field_name)
            field_desc = _obf_enc(str(r.get("field_desc") or ""))
            field_comment = _obf_enc(str(r.get("field_comment") or ""))
            if field_desc is None or field_comment is None:
                logs.warn(f"[pg_store] db_field obf 超长跳过 {table_name}.{field_name}")
                continue
            out_rows.append((
                rid, doc_id, table_name, field_name,
                str(r.get("field_type") or ""),
                str(r.get("nullable") or ""),
                field_desc, field_comment,
                str(r.get("source_file") or ""),
                list(r.get("tags") or []),
                str(r.get("created_at") or ""),
                str(r.get("updated_at") or ""),
            ))
        return self._upsert_rows("db_field", [
            "id", "doc_id", "table_name", "field_name", "field_type", "nullable",
            "field_desc", "field_comment", "source_file", "tags", "created_at", "updated_at",
        ], out_rows)

    def upsert_interface_messages(self, rows: List[Dict[str, Any]]) -> int:
        out_rows = []
        for r in rows:
            doc_id = str(r.get("doc_id") or "")
            msg_type = str(r.get("msg_type") or "")
            rid = _hash_id(doc_id, "im", msg_type)
            out_rows.append((
                rid, doc_id, msg_type,
                str(r.get("msg_name") or ""),
                str(r.get("business") or ""),
                str(r.get("platform") or ""),
                str(r.get("section_path") or ""),
                str(r.get("source_file") or ""),
                list(r.get("tags") or []),
                str(r.get("created_at") or ""),
                str(r.get("updated_at") or ""),
            ))
        return self._upsert_rows("interface_message", [
            "id", "doc_id", "msg_type", "msg_name", "business", "platform",
            "section_path", "source_file", "tags", "created_at", "updated_at",
        ], out_rows)

    def upsert_interface_fields(self, rows: List[Dict[str, Any]]) -> int:
        out_rows = []
        for r in rows:
            doc_id = str(r.get("doc_id") or "")
            msg_type = str(r.get("msg_type") or "")
            field_tag = str(r.get("field_tag") or "")
            field_name = str(r.get("field_name") or "")
            rid = _hash_id(doc_id, "if", msg_type, field_tag, field_name)
            field_desc = _obf_enc(str(r.get("field_desc") or ""))
            if field_desc is None:
                logs.warn(f"[pg_store] interface_field obf 超长跳过 {msg_type}.{field_name}")
                continue
            out_rows.append((
                rid, doc_id, msg_type, field_tag, field_name,
                str(r.get("field_type") or ""),
                str(r.get("field_length") or ""),
                field_desc,
                str(r.get("section_path") or ""),
                str(r.get("source_file") or ""),
                list(r.get("tags") or []),
                str(r.get("created_at") or ""),
                str(r.get("updated_at") or ""),
            ))
        return self._upsert_rows("interface_field", [
            "id", "doc_id", "msg_type", "field_tag", "field_name", "field_type",
            "field_length", "field_desc", "section_path", "source_file", "tags",
            "created_at", "updated_at",
        ], out_rows)

    def upsert_qa(self, rows: List[Dict[str, Any]]) -> int:
        out_rows = []
        for r in rows:
            doc_id = str(r.get("doc_id") or "")
            qa_id = str(r.get("qa_id") or "")
            qenc = _obf_enc(str(r.get("question") or ""))
            aenc = _obf_enc(str(r.get("answer") or ""))
            if qenc is None or aenc is None:
                logs.warn(f"[pg_store] qa obf 超长跳过 qa_id={qa_id}")
                continue
            rid = _hash_id(doc_id, qa_id)
            out_rows.append((
                rid, doc_id, qa_id, qenc, _md5(qenc), aenc,
                str(r.get("source_file") or ""),
                list(r.get("tags") or []),
                str(r.get("created_at") or ""),
                str(r.get("updated_at") or ""),
            ))
        return self._upsert_rows("qa", [
            "id", "doc_id", "qa_id", "question", "question_hash", "answer",
            "source_file", "tags", "created_at", "updated_at",
        ], out_rows)

    # ---------------- 文件清单聚合(供统一文件列表) ----------------

    def domain_has_structured(self) -> bool:
        """本域是否已有任一结构化表落有数据(行数>0)。

        供读端点判定 domain 是否“已落地”——TESTCASE/MAPPING 类文件只入 PG、不建任何
        ES 索引,exists_all()(仅查 ES)对这类域恒返 False 会误判为未落地。本方法补 PG 侧判定。
        """
        if self._conn is None:
            return False
        for suffix in _STRUCTURED_TABLES:
            tbl = f"{self.domain}_{suffix}"
            try:
                with self._conn.cursor() as cur:
                    cur.execute(f"SELECT 1 FROM {tbl} LIMIT 1")
                    if cur.fetchone() is not None:
                        return True
            except Exception:
                # 表不存在或其它:跳过,继续探下一张
                continue
        return False

    def list_files_pg(self) -> List[Dict[str, Any]]:
        """本域六张结构化表按 doc_id 聚合文件清单(跨表去重)。

        每张表 DISTINCT ON (doc_id) 取首行(source_file/tags/created_at/updated_at),
        再按 doc_id 合并六表(API 文件同时落 interface_message/interface_field,QA 同时落
        ES qa_store + PG qa——同 doc_id 只保留一条)。返回 [{doc_id, file_name, created_at,
        updated_at, tags}],供 list_files_unified 与 ES 层合并,补 TESTCASE/MAPPING 等
        PG-only 文件(它们在 ES 无对应索引,纯扫 ES 永远漏掉)。

        仅扫 _STRUCTURED_TABLES(六张业务表);kg_node/kg_edge 无 source_file/tags 列,
        不在文件清单来源之列(见 _STRUCTURED_TABLES 注释)。
        """
        out: Dict[str, Dict[str, Any]] = {}
        if self._conn is None:
            return []
        for suffix in _STRUCTURED_TABLES:
            tbl = f"{self.domain}_{suffix}"
            try:
                with self._conn.cursor() as cur:
                    # DISTINCT ON 需 ORDER BY 前缀含 doc_id;取每组最早 created_at 那行
                    cur.execute(
                        f"SELECT DISTINCT ON (doc_id) doc_id, source_file, tags, created_at, updated_at "
                        f"FROM {tbl} WHERE doc_id IS NOT NULL AND doc_id <> '' "
                        f"ORDER BY doc_id, created_at"
                    )
                    cols = [d.name for d in cur.description]
                    for row in cur.fetchall():
                        r = dict(zip(cols, row))
                        did = str(r.get("doc_id") or "").strip()
                        if not did:
                            continue
                        fn = str(r.get("source_file") or "").strip()
                        tg = r.get("tags")
                        if isinstance(tg, (list, tuple)):
                            tags = [str(t).strip() for t in tg if str(t).strip()]
                        else:
                            tags = []
                        ca = str(r.get("created_at") or "").strip()
                        ua = str(r.get("updated_at") or "").strip()
                        e = out.get(did)
                        if e is None:
                            out[did] = {"doc_id": did, "file_name": fn, "tags": tags,
                                        "created_at": ca, "updated_at": ua}
                            continue
                        if not e["file_name"] and fn:
                            e["file_name"] = fn
                        if not e["tags"] and tags:
                            e["tags"] = tags
                        if ca and (not e["created_at"] or ca < e["created_at"]):
                            e["created_at"] = ca
                        if ua and (not e["updated_at"] or ua > e["updated_at"]):
                            e["updated_at"] = ua
            except Exception as e:
                logs.warn(f"[pg_store] list_files_pg 失败 {tbl}: {e}")
        return list(out.values())

    # ---------------- KG-lite (Phase 9a) ----------------

    def upsert_kg_nodes(self, rows: List[Dict[str, Any]]) -> int:
        out_rows = []
        for r in rows:
            entity_type = str(r.get("entity_type") or "")
            entity_id = str(r.get("entity_id") or "")
            rid = _hash_id(self.domain, entity_type, entity_id)
            out_rows.append((
                rid, str(r.get("doc_id") or ""), entity_type, entity_id,
                str(r.get("name") or ""),
                list(r.get("aliases") or []),
                str(r.get("source_type") or ""),
                str(r.get("source_ref") or ""),
                str(r.get("created_at") or ""),
                str(r.get("updated_at") or ""),
                str(r.get("description") or ""),
            ))
        return self._upsert_rows("kg_node", [
            "id", "doc_id", "entity_type", "entity_id", "name", "aliases",
            "source_type", "source_ref", "created_at", "updated_at", "description",
        ], out_rows)

    def upsert_kg_edges(self, rows: List[Dict[str, Any]]) -> int:
        out_rows = []
        for r in rows:
            src = str(r.get("src_node") or "")
            dst = str(r.get("dst_node") or "")
            rel = str(r.get("rel_type") or "")
            rid = _hash_id(self.domain, src, dst, rel)
            out_rows.append((
                rid, str(r.get("doc_id") or ""), src, dst, rel,
                float(r.get("weight") or 1.0),
                str(r.get("source") or "heuristic"),
                str(r.get("created_at") or ""),
            ))
        return self._upsert_rows("kg_edge", [
            "id", "doc_id", "src_node", "dst_node", "rel_type", "weight", "source", "created_at",
        ], out_rows)

    def list_kg_nodes(self, entity_type: Optional[str] = None) -> List[Dict[str, Any]]:
        """列 kg_node(可按 entity_type 过滤)。供 kg_builder 查 canonical 名做跨 doc 边匹配,
        以及 kg_entity_linker 加载 gazetteer。量级小,size 上限 20000。"""
        if self._conn is None:
            return []
        tbl = f"{self.domain}_kg_node"
        try:
            with self._conn.cursor() as cur:
                if entity_type:
                    cur.execute(f"SELECT * FROM {tbl} WHERE entity_type = %s LIMIT 20000", (entity_type,))
                else:
                    cur.execute(f"SELECT * FROM {tbl} LIMIT 20000")
                cols = [d.name for d in cur.description]
                return [dict(zip(cols, row)) for row in cur.fetchall()]
        except Exception as e:
            logs.warn(f"[pg_store] list_kg_nodes 失败: {e}")
            return []

    def query_neighbors(self, node_ids: List[str], max_hops: int = 2,
                        top_k: int = 10) -> List[Dict[str, Any]]:
        """从给定 kg_node id 出发,递归 CTE 走 max_hops 跳,回邻居节点(含其 source_type/source_ref)。
        供检索期图扩展回取跨类型原记录。

        **无向遍历**:边按无向处理(seed 作 src 或 dst 都能走),因为检索扩展要的是"所有关联实体",
        与边方向无关。否则 rule/db_field 这类永远是 dst 的节点锚定时前向走 0 邻居,正中
        "找规则→看用例/接口"用例却拿不到跨类型邻居。hop=0 为 seed 自身,最终结果排除。
        """
        if self._conn is None or not node_ids:
            return []
        edge_tbl = f"{self.domain}_kg_edge"
        node_tbl = f"{self.domain}_kg_node"
        # 无向递归:每跳从 cur 出发,匹配 cur 在 src 或 dst 任一端的边,走到对端。
        # hop<max_hops 限深防环;最终 GROUP BY 取最短 hop,自然去重。
        sql = (
            "WITH RECURSIVE nb(cur, hop) AS ("
            " SELECT id, 0 FROM {node} WHERE id = ANY(%s)"  # seed 自身 hop=0
            " UNION"
            " SELECT CASE WHEN e.src_node = n.cur THEN e.dst_node ELSE e.src_node END, n.hop+1"
            " FROM nb n JOIN {edge} e ON (e.src_node = n.cur OR e.dst_node = n.cur)"
            " WHERE n.hop < %s AND e.src_node <> e.dst_node"
            ") SELECT n.id, n.entity_type, n.entity_id, n.name, n.source_type, n.source_ref, min(nb.hop) hop"
            " FROM nb JOIN {node} n ON n.id = nb.cur"
            " WHERE nb.hop >= 1"  # 排除 seed 自身
            " GROUP BY n.id, n.entity_type, n.entity_id, n.name, n.source_type, n.source_ref"
            " ORDER BY hop LIMIT %s"
        ).format(edge=edge_tbl, node=node_tbl)
        try:
            with self._conn.cursor() as cur:
                cur.execute(sql, (list(node_ids), int(max_hops), int(top_k)))
                cols = [d.name for d in cur.description]
                return [dict(zip(cols, row)) for row in cur.fetchall()]
        except Exception as e:
            logs.warn(f"[pg_store] query_neighbors 失败: {e}")
            return []

    def fetch_source_records(self, source_type: str, source_refs: List[str]) -> List[Dict[str, Any]]:
        """按图扩展邻居的 (source_type, source_ref) 回取原记录(RULE 走 ES,此处只处理 PG 三类)。
        TESTCASE→按 id;INTERFACE_MESSAGE→按 msg_type;DB_TABLE→按 table_name;
        DB_FIELD→source_ref 形如 table_name\x1ffield_name。MAPPING 的 db_field/db_table 同理。"""
        if self._conn is None or not source_refs:
            return []
        try:
            with self._conn.cursor() as cur:
                if source_type == "TESTCASE":
                    # source_ref = case_id;取该用例全部步骤(整体作为上下文)
                    cur.execute(f"SELECT * FROM {self.domain}_testcase WHERE case_id = ANY(%s)", (list(source_refs),))
                elif source_type == "API":
                    # 报文级:source_ref = msg_type
                    cur.execute(f"SELECT * FROM {self.domain}_interface_message WHERE msg_type = ANY(%s)", (list(source_refs),))
                elif source_type == "MAPPING":
                    # 既可能是 table_name 也可能是 table_name\x1ffield_name
                    tables = [r for r in source_refs if "\x1f" not in r]
                    fields = [r for r in source_refs if "\x1f" in r]
                    rows: List[Dict[str, Any]] = []
                    if tables:
                        cur.execute(f"SELECT * FROM {self.domain}_db_table WHERE table_name = ANY(%s)", (tables,))
                        cols = [d.name for d in cur.description]
                        rows += [dict(zip(cols, row)) for row in cur.fetchall()]
                    if fields:
                        ft = [r.split("\x1f", 1)[0] for r in fields]
                        fn = [r.split("\x1f", 1)[1] for r in fields]
                        cur.execute(
                            f"SELECT * FROM {self.domain}_db_field WHERE table_name = ANY(%s) AND field_name = ANY(%s)",
                            (ft, fn),
                        )
                        cols = [d.name for d in cur.description]
                        rows += [dict(zip(cols, row)) for row in cur.fetchall()]
                    return rows
                else:
                    return []
                cols = [d.name for d in cur.description]
                return [dict(zip(cols, row)) for row in cur.fetchall()]
        except Exception as e:
            logs.warn(f"[pg_store] fetch_source_records 失败 source_type={source_type}: {e}")
            return []

    # ---------------- delete ----------------

    def delete_by_doc_id(self, doc_id: str) -> Dict[str, int]:
        res = {s: 0 for s in _TABLE_DEFS.keys()}
        if self._conn is None or not doc_id:
            return res
        for suffix in _TABLE_DEFS.keys():
            tbl = f"{self.domain}_{suffix}"
            try:
                with self._conn.cursor() as cur:
                    cur.execute(f"DELETE FROM {tbl} WHERE doc_id = %s", (doc_id,))
                    res[suffix] = cur.rowcount or 0
            except Exception as e:
                logs.warn(f"[pg_store] delete 失败 {tbl} doc_id={doc_id}: {e}")
        logs.info(f"[pg_store] delete_by_doc_id domain={self.domain} doc_id={doc_id} {res}")
        return res

    def delete_kg_by_doc_id(self, doc_id: str) -> int:
        """删本域 kg_node + kg_edge 中 doc_id 命中的行(重灌前清 stale,防边残留累积)。
        只清 KG 两表,不动结构化四表(那些由各自 upsert 幂等覆盖)。删边先于删节点,
        顺序对 doc_id 级删无意义,但保持"边先"习惯。返回删行总数。"""
        if self._conn is None or not doc_id:
            return 0
        n = 0
        for suffix in ("kg_edge", "kg_node"):
            tbl = f"{self.domain}_{suffix}"
            try:
                with self._conn.cursor() as cur:
                    cur.execute(f"DELETE FROM {tbl} WHERE doc_id = %s", (doc_id,))
                    n += cur.rowcount or 0
            except Exception as e:
                logs.warn(f"[pg_store] delete_kg 失败 {tbl} doc_id={doc_id}: {e}")
        return n

    # ---------------- recall ----------------

    def _query(self, sql: str, params: Tuple[Any, ...], top_k: int) -> List[Dict[str, Any]]:
        if self._conn is None:
            return []
        try:
            with self._conn.cursor() as cur:
                cur.execute(sql + f" LIMIT {int(top_k)}", params)
                cols = [d.name for d in cur.description]
                rows = cur.fetchall()
                return [dict(zip(cols, row)) for row in rows]
        except Exception as e:
            logs.warn(f"[pg_store] recall query 失败 sql={sql}: {e}")
            return []

    def recall_testcase(self, q: str, top_k: int = 20,
                        must_terms: Optional[List[str]] = None,
                        only_ids: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """全表扫描 + 解码自由文本,跨 scenario/test_name/step/expected/purpose/precondition 计分。

        自由文本列(step/expected/purpose/precondition)是 obf 编码,不能 ILIKE;testcase 表
        量级小(单域百级),直接 SELECT * 后 Python 解码再子串匹配。score = 命中检索词数
        (在 6 列拼成的明文 haystack 上计,越多越相关)。

        must_terms(阶段 C):非空时收紧——每个 must_term 必须命中任一列(AND);否则计 0 分丢弃。
        无 must_terms 时按 OR 计分(命中任一检索词即得分),score≥1 才保留。

        only_ids:非空时跳过子串计分,直接按给定 id 取行并解码输出(供 LLM 业务语义召回挑选后取正文)。
        """
        if only_ids:
            rows = self._query(
                f"SELECT * FROM {self.domain}_testcase WHERE id = ANY(%s)", (list(only_ids),), 10000
            )
            if not rows:
                return []
            # 保持 only_ids 顺序（LLM 已按相关度排序）
            order = {iid: i for i, iid in enumerate(only_ids)}
            rows = [r for r in rows if r.get("id") in order]
            rows.sort(key=lambda r: order.get(r.get("id"), 1 << 30))
            out = []
            for r in rows:
                out.append(self._testcase_row_to_item(r, float(1.0)))
            return out[:top_k]

        terms = _extract_terms(q)
        if not terms and not must_terms:
            return []
        all_terms = list(must_terms or []) + [t for t in terms if t not in (must_terms or [])]
        must = list(must_terms or [])

        rows = self._query(f"SELECT * FROM {self.domain}_testcase", (), 10000)
        if not rows:
            return []

        scored: List[Tuple[int, Dict[str, Any]]] = []
        for r in rows:
            scenario = str(r.get("scenario") or "")
            test_name = str(r.get("test_name") or "")
            step = _obf_dec(r.get("step") or "")
            expected = _obf_dec(r.get("expected") or "")
            purpose = _obf_dec(r.get("purpose") or "")
            precondition = _obf_dec(r.get("precondition") or "")
            # payload(全明文 JSONB)兜底未识别列:并入 haystack,让未映射的列也能被搜到。
            payload = r.get("payload")
            payload_txt = ""
            if isinstance(payload, dict):
                payload_txt = " ".join(str(v) for v in payload.values() if v is not None)
            hay = f"{scenario} {test_name} {step} {expected} {purpose} {precondition} {payload_txt}"
            # must_terms 收紧:每个 must_term 必须命中,否则丢弃
            if must and not all(t in hay for t in must):
                continue
            hit = sum(1 for t in all_terms if t in hay)
            if hit <= 0:
                continue
            scored.append((hit, r))
        scored.sort(key=lambda x: (-x[0], str(x[1].get("scenario") or ""), str(x[1].get("test_name") or "")))

        out = []
        for hit, r in scored[:top_k]:
            out.append(self._testcase_row_to_item(r, float(hit)))
        return out

    def _testcase_row_to_item(self, r: Dict[str, Any], score: float) -> Dict[str, Any]:
        step = _obf_dec(r.get("step") or "")
        expected = _obf_dec(r.get("expected") or "")
        purpose = _obf_dec(r.get("purpose") or "")
        precondition = _obf_dec(r.get("precondition") or "")
        scenario = str(r.get("scenario") or "")
        # 辅述列(purpose/precondition)非空时并入 content(加法,旧记录无则同原格式)
        parts = []
        if purpose:
            parts.append(f"目的: {purpose}")
        if precondition:
            parts.append(f"前提: {precondition}")
        parts.append(f"步骤: {step}")
        parts.append(f"预期: {expected}")
        content = "\n".join(parts).strip()
        # 结构化字段：供前端按表格展示（仅含非空项，固定顺序）。content 仍为可读明文，
        # 供 LLM 证据/摘要/snippet 使用，表格展示仅取 tc_fields，互不影响。
        tc_fields: List[Dict[str, str]] = []
        if scenario:
            tc_fields.append({"label": "场景", "value": scenario})
        if purpose:
            tc_fields.append({"label": "目的", "value": purpose})
        if precondition:
            tc_fields.append({"label": "前提", "value": precondition})
        if step:
            tc_fields.append({"label": "步骤", "value": step})
        if expected:
            tc_fields.append({"label": "预期", "value": expected})
        return {
            "id": r.get("id"),
            "title": str(r.get("test_name") or scenario or ""),
            "content": content,
            "case_id": str(r.get("case_id") or ""),
            "scenario": scenario,
            "source_type": "TESTCASE",
            "source_id": str(r.get("case_id") or ""),
            "chapter_path": scenario,
            "filename": str(r.get("source_file") or ""),
            "score": score,
            "tc_fields": tc_fields,
        }

    def list_testcase_brief(self) -> List[Dict[str, Any]]:
        """返回全部用例的明文标题摘要（id/scenario/test_name/source_file），供 LLM 业务语义召回挑选。
        只取标识符列（明文），不解码自由文本，开销低。
        """
        rows = self._query(
            f"SELECT id, scenario, test_name, source_file FROM {self.domain}_testcase", (), 10000
        )
        if not rows:
            return []
        return [
            {
                "id": r.get("id"),
                "scenario": str(r.get("scenario") or ""),
                "test_name": str(r.get("test_name") or ""),
                "source_file": str(r.get("source_file") or ""),
            }
            for r in rows
        ]

    def recall_testcase_by_case_ids(self, case_ids: List[str], top_k: int = 50,
                                    score: float = 2.0) -> List[Dict[str, Any]]:
        """按 case_id 批量取用例的全部步骤行(解码自由文本),返回与 recall_testcase 同形态 dict。

        供业务图谱 KG-first 前置相位(TESTCASE):图遍历拿到业务 tests 的 TESTCASE 邻居,其
        source_ref=case_id(kg_node TESTCASE 按 case_id 建节点,一个用例一个节点);本方法按
        case_id 取该用例所有步骤行(一个 case_id 对应 1..N 步行,共享 case_id),逐行经
        _testcase_row_to_item 构造,打调用方给定 score(KG-first 用高分优先)。case_ids 为空
        或无行返回 []。注意:与 recall_testcase(only_ids=...) 不同——only_ids 按 row PK id 取
        单行,这里按 case_id 取该用例全部步骤行。
        """
        case_ids = [str(c).strip() for c in (case_ids or []) if str(c).strip()]
        if not case_ids:
            return []
        rows = self._query(
            f"SELECT * FROM {self.domain}_testcase WHERE case_id = ANY(%s)",
            (case_ids,), 10000,
        )
        if not rows:
            return []
        # 保持 case_ids 顺序(LLM/图遍历已按相关度排序),同 case 的多步骤行相邻
        order = {cid: i for i, cid in enumerate(case_ids)}
        rows.sort(key=lambda r: (order.get(str(r.get("case_id") or ""), 1 << 30),
                                 str(r.get("step_no") or "")))
        out: List[Dict[str, Any]] = []
        for r in rows[: int(top_k)]:
            it = self._testcase_row_to_item(r, float(score))
            it["graph_expand"] = True
            out.append(it)
        return out

    # ---- 计数意图:结构化精确计数(Plan A)----
    # 用例/接口/映射/问答的"统计...数量"类问句,RAG 召回+LLM 计数结构上不可准确(LLM 只看
    # max_context_chunks 截断后的证据),这里直接对 PG 结构化表做精确计数 + 抽样引用。
    # 计数语义:抽出"过滤词",在行的可读明文(scenario/test_name/step 等,自由文本解码)上匹配,
    # 命中所有"有区分力的"过滤词(剔除 0 命中词与全命中词)即算 1 条;无 must 词时计总数。
    _COUNT_WORDS = re.compile(
        r"统计|共有|总数|计数|多少|几个|几条|条数|数量|列出|列举|查看|查询|告诉我|请问"
    )
    _COUNT_STOP = re.compile(
        r"测试用例|用例|场景|步骤|预期|接口|报文|字段|表|规则|条款|说明|描述|的|了|等|和|与|及|中|里"
        r"|深交所|上交所|交易所|sse|szse|请|帮|我|看|一下|下|这|那|有|哪些|什么|呢|吧|啊|嘛"
    )

    def _count_filter_terms(self, q: str) -> List[str]:
        """从计数问句抽有区分力的过滤词。
        剥离计数词/停用词/域名后,对剩余长中文串做 2-gram 滑窗(与 _extract_terms 一致),
        保留产生 0<命中<全量 行的词(剔除无命中词与全命中模板词)。
        """
        s = self._COUNT_WORDS.sub(" ", q or "")
        # 范围/过滤分隔:若存在,只取分隔词之后(过滤部分),范围(suite)丢弃
        m = re.search(r"关于|有关", s)
        if m:
            s = s[m.end():]
        s = self._COUNT_STOP.sub(" ", s)
        terms: List[str] = []
        seen: set = set()
        for p in re.split(r"[\s,，。、;；:：()（）【】《》\"']+", s):
            p = p.strip()
            if len(p) < 2:
                continue
            if len(p) > 4 and _CJK_RUN.fullmatch(p):
                for i in range(len(p) - 1):
                    g = p[i:i + 2]
                    if g not in seen:
                        seen.add(g)
                        terms.append(g)
            else:
                if p not in seen:
                    seen.add(p)
                    terms.append(p)
        return terms

    @staticmethod
    def _count_select_terms(terms: List[str], row_counts: Dict[str, int], total: int) -> List[str]:
        """剔除 0 命中词(非过滤,如 suite 名)与全命中词(模板词,如"普通/委托"),
        再剔除"离群稀有 2-gram"(如"卖出|委托"越界拼出的"出委",仅命中 2-3 行)——
        它们是滑窗噪声,会与高频真词 AND 后过度收紧。判定:行命中数 < max(最高频词命中*0.3, 2) 视为离群剔除。
        保留有区分力且非离群的词供 AND 计数。"""
        # 第一轮:剔 0 命中与全命中
        base = []
        for t in terms:
            rc = row_counts.get(t, 0)
            if 0 < rc < total:
                base.append(t)
        if not base:
            return []
        # 第二轮:剔离群稀有词(噪声 2-gram)
        max_rc = max(row_counts.get(t, 0) for t in base)
        thr = max(max_rc * 0.3, 2)
        kept = [t for t in base if row_counts.get(t, 0) >= thr]
        if not kept:
            kept = [max(base, key=lambda t: row_counts.get(t, 0))]  # 全离群则留最高频那个
        return kept

    def count_testcase(self, q: str) -> Dict[str, Any]:
        """统计满足过滤词的测试用例条数(精确计数,非召回 top_k)。
        返回 {count, total, matched_terms, sample:[recall_testcase 形态的引用...]}。
        """
        rows = self._query(f"SELECT * FROM {self.domain}_testcase", (), 10000)
        total = len(rows)
        if total == 0:
            return {"count": 0, "total": 0, "matched_terms": [], "sample": []}
        terms = self._count_filter_terms(q)
        # 计每个 term 的行命中数(scenario+test_name+step 明文;不含 expected,避免预期文本
        # 提及概念导致的误计——如买入用例 expected 里出现"卖出"比对)
        row_counts: Dict[str, int] = {t: 0 for t in terms}
        decoded: List[Tuple[Dict[str, Any], str]] = []
        for r in rows:
            scenario = str(r.get("scenario") or "")
            test_name = str(r.get("test_name") or "")
            step = _obf_dec(r.get("step") or "")
            hay = f"{scenario} {test_name} {step}"
            decoded.append((r, hay))
            for t in terms:
                if t in hay:
                    row_counts[t] += 1
        sel = self._count_select_terms(terms, row_counts, total)
        # 计数:命中所有有区分力词(AND);无区分力词(全部 0 或全命中)→ 计总数(无过滤)
        matched_rows: List[Dict[str, Any]] = []
        if sel:
            for r, hay in decoded:
                if all(t in hay for t in sel):
                    matched_rows.append(r)
            # AND 结果为空(词间互斥)→ 回退 OR(命中任一区分力词),避免误报 0
            if not matched_rows:
                for r, hay in decoded:
                    if any(t in hay for t in sel):
                        matched_rows.append(r)
        else:
            matched_rows = list(rows)
        count = len(matched_rows)
        sample = self._testcase_sample_citations(matched_rows, sel, limit=8)
        return {"count": count, "total": total, "matched_terms": sel, "sample": sample}

    def _testcase_sample_citations(self, rows: List[Dict[str, Any]],
                                    matched_terms: List[str], limit: int = 8) -> List[Dict[str, Any]]:
        out = []
        for r in rows[:limit]:
            step = _obf_dec(r.get("step") or "")
            expected = _obf_dec(r.get("expected") or "")
            purpose = _obf_dec(r.get("purpose") or "")
            precondition = _obf_dec(r.get("precondition") or "")
            parts = []
            if purpose:
                parts.append(f"目的: {purpose}")
            if precondition:
                parts.append(f"前提: {precondition}")
            parts.append(f"步骤: {step}")
            parts.append(f"预期: {expected}")
            out.append({
                "id": r.get("id"),
                "title": str(r.get("test_name") or r.get("scenario") or ""),
                "content": "\n".join(parts).strip(),
                "case_id": str(r.get("case_id") or ""),
                "scenario": str(r.get("scenario") or ""),
                "source_type": "TESTCASE",
                "source_id": str(r.get("case_id") or ""),
                "chapter_path": str(r.get("scenario") or ""),
                "filename": str(r.get("source_file") or ""),
                "score": float(len(matched_terms) or 1.0),
            })
        return out

    def count_interface(self, q: str) -> Dict[str, Any]:
        """统计接口报文/字段条数(明文标识符列 msg_type/field_name/msg_name ILIKE OR 计数)。"""
        terms = _extract_terms(q)
        total_msg = total_field = 0
        matched_ids: set = set()
        sample: List[Dict[str, Any]] = []
        if terms:
            fw, fp = _build_or_ilike(["msg_type", "field_name", "field_tag"], terms)
            for r in self._query(
                f"SELECT * FROM {self.domain}_interface_field WHERE {fw}", fp, 10000,
            ):
                matched_ids.add(("F", r.get("id")))
            mw, mp = _build_or_ilike(["msg_type", "msg_name"], terms)
            msg_rows = self._query(
                f"SELECT * FROM {self.domain}_interface_message WHERE {mw}", mp, 10000,
            )
            for r in msg_rows:
                matched_ids.add(("M", r.get("id")))
        else:
            msg_rows = self._query(f"SELECT * FROM {self.domain}_interface_message", (), 10000)
            for r in msg_rows:
                matched_ids.add(("M", r.get("id")))
        # 抽样引用
        for r in (msg_rows or [])[:8]:
            sample.append({
                "title": str(r.get("msg_name") or r.get("msg_type") or ""),
                "content": f"{r.get('msg_type')} {r.get('msg_name')} 业务:{r.get('business')} 平台:{r.get('platform')}".strip(),
                "source_type": "API",
                "source_id": str(r.get("msg_type") or ""),
                "chapter_path": str(r.get("section_path") or ""),
                "filename": str(r.get("source_file") or ""),
                "score": 1.0,
            })
        return {"count": len(matched_ids), "total": total_msg + total_field,
                "matched_terms": terms, "sample": sample}

    def count_mapping(self, q: str) -> Dict[str, Any]:
        """统计数据库表/字段条数(明文 table_name/cn_name/field_name ILIKE OR 计数)。"""
        terms = _extract_terms(q)
        matched: List[Dict[str, Any]] = []
        if terms:
            tw, tp = _build_or_ilike(["table_name", "cn_name"], terms)
            matched += self._query(f"SELECT * FROM {self.domain}_db_table WHERE {tw}", tp, 10000)
            fw, fp = _build_or_ilike(["field_name", "table_name"], terms)
            matched += self._query(f"SELECT * FROM {self.domain}_db_field WHERE {fw}", fp, 10000)
        else:
            matched += self._query(f"SELECT * FROM {self.domain}_db_table", (), 10000)
        sample = []
        for r in matched[:8]:
            is_field = "field_name" in r
            sample.append({
                "title": f"{r.get('table_name')}.{r.get('field_name')}" if is_field else str(r.get("cn_name") or r.get("table_name") or ""),
                "content": (f"{r.get('table_name')}.{r.get('field_name')} {r.get('field_type')}" if is_field
                            else f"表: {r.get('table_name')}({r.get('cn_name')}) 模块: {r.get('module')}"),
                "source_type": "MAPPING",
                "source_id": f"{r.get('table_name')}:{r.get('field_name')}" if is_field else str(r.get("table_name") or ""),
                "chapter_path": str(r.get("table_name") or ""),
                "filename": str(r.get("source_file") or ""),
                "score": 1.0,
            })
        return {"count": len(matched), "total": len(matched), "matched_terms": terms, "sample": sample}

    def count_qa(self, q: str) -> Dict[str, Any]:
        """统计问答条数。question/answer 列均 obf 编码,匹配前须 decode 否则中文 2-gram
        永非 obf 体子串 → 带过滤词的 QA 计数恒 0。QA 量级小可全扫。"""
        terms = _extract_terms(q)
        rows = self._query(f"SELECT * FROM {self.domain}_qa", (), 10000)
        matched = []
        if terms:
            for r in rows:
                ques = _obf_dec(r.get("question") or "")
                if any(t in ques for t in terms):
                    matched.append(r)
        else:
            matched = list(rows)
        sample = []
        for r in matched[:8]:
            sample.append({
                "title": _obf_dec(r.get("question") or "")[:60],
                "content": f"Q: {_obf_dec(r.get('question') or '')}\nA: {_obf_dec(r.get('answer') or '')}",
                "source_type": "QA",
                "source_id": str(r.get("qa_id") or ""),
                "chapter_path": "",
                "filename": str(r.get("source_file") or ""),
                "score": 1.0,
            })
        return {"count": len(matched), "total": len(rows), "matched_terms": terms, "sample": sample}

    def recall_mapping(self, q: str, top_k: int = 20) -> List[Dict[str, Any]]:
        """db_table(table_name/cn_name)+ db_field(field_name/table_name)命中合并。
        检索词 OR 匹配(近似 BM25 token 语义)。score = 命中检索词数。"""
        terms = _extract_terms(q)
        if not terms:
            return []
        out = []
        # db_table
        tw, tp = _build_or_ilike(["table_name", "cn_name"], terms)
        for r in self._query(
            f"SELECT * FROM {self.domain}_db_table WHERE {tw}", tp, top_k * 2,
        ):
            hay = f"{r.get('table_name') or ''} {r.get('cn_name') or ''}"
            hit = sum(1 for t in terms if t in hay)
            out.append({
                "id": r.get("id"),
                "title": str(r.get("cn_name") or r.get("table_name") or ""),
                "content": f"表: {r.get('table_name')}({r.get('cn_name')}) 模块: {r.get('module')} 对象号: {r.get('object_no')}",
                "table_name": str(r.get("table_name") or ""),
                "module": str(r.get("module") or ""),
                "source_type": "MAPPING",
                "source_id": str(r.get("table_name") or ""),
                "chapter_path": str(r.get("module") or ""),
                "filename": str(r.get("source_file") or ""),
                "score": float(hit),
            })
        # db_field
        fw, fp = _build_or_ilike(["field_name", "table_name"], terms)
        for r in self._query(
            f"SELECT * FROM {self.domain}_db_field WHERE {fw}", fp, top_k * 2,
        ):
            hay = f"{r.get('field_name') or ''} {r.get('table_name') or ''}"
            hit = sum(1 for t in terms if t in hay)
            field_desc = _obf_dec(r.get("field_desc") or "")
            field_comment = _obf_dec(r.get("field_comment") or "")
            content = f"{r.get('table_name')}.{r.get('field_name')} {r.get('field_type')} {field_desc} {field_comment}".strip()
            out.append({
                "id": r.get("id"),
                "title": f"{r.get('table_name')}.{r.get('field_name')}",
                "content": content,
                "table_name": str(r.get("table_name") or ""),
                "field_name": str(r.get("field_name") or ""),
                "module": "",
                "source_type": "MAPPING",
                "source_id": f"{r.get('table_name')}:{r.get('field_name')}",
                "chapter_path": str(r.get("table_name") or ""),
                "filename": str(r.get("source_file") or ""),
                "score": float(hit) - 0.1,  # 字段命中略低于表命中
            })
        out.sort(key=lambda x: -x.get("score", 0.0))
        return out[:top_k]

    def recall_interface(self, q: str, top_k: int = 20,
                         msg_type: str = "",
                         include_error_codes: bool = False) -> List[Dict[str, Any]]:
        """interface_field(msg_type/field_name/field_tag)+ interface_message(msg_type/msg_name)命中。
        检索词 OR 匹配(近似 BM25 token 语义)。score = 命中检索词数。

        msg_type(阶段 C):非空时拉同报文全部字段(WHERE msg_type = %s),补全同报文上下文。
        include_error_codes:True 时额外用错误码相关词查 field_name(错误码字段)。
        """
        terms = _extract_terms(q)
        out = []
        # interface_field
        if msg_type:
            # 同报文深化:拉该 msg_type 全部字段(无视 terms)
            for r in self._query(
                f"SELECT * FROM {self.domain}_interface_field WHERE msg_type = %s",
                (msg_type,), top_k * 2,
            ):
                field_desc = _obf_dec(r.get("field_desc") or "")
                content = f"{r.get('msg_type')} {r.get('field_tag')} {r.get('field_name')} {field_desc}".strip()
                out.append({
                    "id": r.get("id"),
                    "title": f"{r.get('msg_type')}.{r.get('field_name')}",
                    "content": content,
                    "msg_type": str(r.get("msg_type") or ""),
                    "field_tag": str(r.get("field_tag") or ""),
                    "section_path": str(r.get("section_path") or ""),
                    "source_type": "API",
                    "source_id": f"{r.get('msg_type')}:{r.get('field_tag') or r.get('field_name')}",
                    "chapter_path": str(r.get("section_path") or ""),
                    "filename": str(r.get("source_file") or ""),
                    "score": 1.0,  # 同报文深化:固定高分(上下文补全)
                })
        if terms:
            fw, fp = _build_or_ilike(["msg_type", "field_name", "field_tag"], terms)
            for r in self._query(
                f"SELECT * FROM {self.domain}_interface_field WHERE {fw}", fp, top_k * 2,
            ):
                hay = f"{r.get('msg_type') or ''} {r.get('field_name') or ''} {r.get('field_tag') or ''}"
                hit = sum(1 for t in terms if t in hay)
                field_desc = _obf_dec(r.get("field_desc") or "")
                content = f"{r.get('msg_type')} {r.get('field_tag')} {r.get('field_name')} {field_desc}".strip()
                out.append({
                    "id": r.get("id"),
                    "title": f"{r.get('msg_type')}.{r.get('field_name')}",
                    "content": content,
                    "msg_type": str(r.get("msg_type") or ""),
                    "field_tag": str(r.get("field_tag") or ""),
                    "section_path": str(r.get("section_path") or ""),
                    "source_type": "API",
                    "source_id": f"{r.get('msg_type')}:{r.get('field_tag') or r.get('field_name')}",
                    "chapter_path": str(r.get("section_path") or ""),
                    "filename": str(r.get("source_file") or ""),
                    "score": float(hit),
                })
        if include_error_codes:
            # 错误码补全:查 field_name 含错误码相关词的字段
            ec_terms = ["error", "错误码", "errcode", "error_code", "拒绝", "失败"]
            ew, ep = _build_or_ilike(["field_name", "field_tag"], ec_terms)
            for r in self._query(
                f"SELECT * FROM {self.domain}_interface_field WHERE {ew}", ep, top_k * 2,
            ):
                field_desc = _obf_dec(r.get("field_desc") or "")
                content = f"{r.get('msg_type')} {r.get('field_tag')} {r.get('field_name')} {field_desc}".strip()
                out.append({
                    "id": r.get("id"),
                    "title": f"{r.get('msg_type')}.{r.get('field_name')}",
                    "content": content,
                    "msg_type": str(r.get("msg_type") or ""),
                    "field_tag": str(r.get("field_tag") or ""),
                    "section_path": str(r.get("section_path") or ""),
                    "source_type": "API",
                    "source_id": f"{r.get('msg_type')}:{r.get('field_tag') or r.get('field_name')}",
                    "chapter_path": str(r.get("section_path") or ""),
                    "filename": str(r.get("source_file") or ""),
                    "score": 0.8,
                })
        # interface_message
        if terms:
            mw, mp = _build_or_ilike(["msg_type", "msg_name"], terms)
            for r in self._query(
                f"SELECT * FROM {self.domain}_interface_message WHERE {mw}", mp, top_k * 2,
            ):
                hay = f"{r.get('msg_type') or ''} {r.get('msg_name') or ''}"
                hit = sum(1 for t in terms if t in hay)
                out.append({
                    "id": r.get("id"),
                    "title": str(r.get("msg_name") or r.get("msg_type") or ""),
                    "content": f"报文: {r.get('msg_type')} {r.get('msg_name')} 业务: {r.get('business')}",
                    "msg_type": str(r.get("msg_type") or ""),
                    "section_path": str(r.get("section_path") or ""),
                    "source_type": "API",
                    "source_id": str(r.get("msg_type") or ""),
                    "chapter_path": str(r.get("section_path") or ""),
                    "filename": str(r.get("source_file") or ""),
                    "score": float(hit) - 0.1,
                })
        # 去重 by id(同报文深化与 terms 查询可能重叠),保留高分
        seen = {}
        for it in out:
            iid = it.get("id")
            if iid is None:
                continue
            if iid not in seen or it["score"] > seen[iid]["score"]:
                seen[iid] = it
        merged = list(seen.values())
        merged.sort(key=lambda x: -x.get("score", 0.0))
        return merged[:top_k]

    def fetch_interface_fields_for_msg_types(self, msg_types: List[str],
                                             top_k: int = 40) -> List[Dict[str, Any]]:
        """按 msg_type 批量取报文全部字段(供 KG-first 业务→报文→字段两跳导航)。

        兼容两命名空间:
          - sse 形态:INTERFACE_MSG.source_ref = field.msg_type(section heading)→ WHERE msg_type=mt 直查。
          - szse 形态:INTERFACE_MSG.source_ref = 报文代码(interface_message.msg_type),field.msg_type
            是另一套 section heading,两表经 section_path 桥接 → 先查 interface_message.section_path
            得代码,再 WHERE field.section_path=该 拉字段。
        返回与 recall_interface 同形态 dict(score=1.0),按 PG 行 id 去重。msg_types 为空返回 []。
        """
        msg_types = [str(m).strip() for m in (msg_types or []) if str(m).strip()]
        if not msg_types:
            return []
        out: List[Dict[str, Any]] = []
        seen: set = set()

        def _emit(r):
            field_desc = _obf_dec(r.get("field_desc") or "")
            content = f"{r.get('msg_type')} {r.get('field_tag')} {r.get('field_name')} {field_desc}".strip()
            iid = r.get("id")
            if iid and iid in seen:
                return
            if iid:
                seen.add(iid)
            out.append({
                "id": iid,
                "title": f"{r.get('msg_type')}.{r.get('field_name')}",
                "content": content,
                "msg_type": str(r.get("msg_type") or ""),
                "field_tag": str(r.get("field_tag") or ""),
                "section_path": str(r.get("section_path") or ""),
                "source_type": "API",
                "source_id": f"{r.get('msg_type')}:{r.get('field_tag') or r.get('field_name')}",
                "chapter_path": str(r.get("section_path") or ""),
                "filename": str(r.get("source_file") or ""),
                "score": 1.0,
            })

        for mt in msg_types:
            # 1) 直查:field.msg_type=mt(sse 形态)
            try:
                for r in self._query(
                    f"SELECT * FROM {self.domain}_interface_field WHERE msg_type = %s",
                    (mt,), top_k * 2,
                ):
                    _emit(r)
            except Exception as e:
                logs.warn(f"fetch_interface_fields_for_msg_types: field.msg_type={mt!r} 失败: {e}")
            # 2) 桥接:mt 是报文代码(szse)→ interface_message.section_path → field.section_path
            try:
                for r in self._query(
                    f"SELECT f.* FROM {self.domain}_interface_field f "
                    f"WHERE f.section_path IN ("
                    f"  SELECT m.section_path FROM {self.domain}_interface_message m "
                    f"  WHERE m.msg_type = %s AND m.section_path <> ''"
                    f")",
                    (mt,), top_k * 2,
                ):
                    _emit(r)
            except Exception as e:
                logs.warn(f"fetch_interface_fields_for_msg_types: bridge msg_type={mt!r} 失败: {e}")
        return out

    def recall_qa_exact(self, q: str, top_k: int = 5) -> List[Dict[str, Any]]:
        """QA exact-match:question_hash = md5(encode_or_skip 存储形)。查询用 query_or_plain
        产生同形(obf_query 与 obf 对在册 token 同码;未 init 时均明文)。命中直达。"""
        qenc = _obf_q(q)
        h = _md5(qenc)
        rows = self._query(
            f"SELECT * FROM {self.domain}_qa WHERE question_hash = %s ORDER BY qa_id",
            (h,), top_k,
        )
        out = []
        for r in rows:
            question = _obf_dec(r.get("question") or "")
            answer = _obf_dec(r.get("answer") or "")
            out.append({
                "id": r.get("id"),
                "title": question,
                "content": answer,
                "qa_id": str(r.get("qa_id") or ""),
                "source_type": "QA",
                "source_id": str(r.get("qa_id") or ""),
                "chapter_path": "",
                "filename": str(r.get("source_file") or ""),
                "score": 1.0,
            })
        return out

    def list_structured(self, ktype: str, limit: int = 5000) -> List[Dict[str, Any]]:
        """列举型意图短路:按知识类型返回整表(不评分、不按检索词过滤),供"返回/列出全部"
        类查询拿到完整结果,绕过 recall_* 的 term 评分与 top_k 截断。score=1.0(无相关度意义)。

        - TESTCASE:全表解码,逐行 _testcase_row_to_item(每个 step 一条 citation)。
        - API:interface_message 全表 + interface_field 全表(报文清单 + 字段清单)。
        - MAPPING:db_table 全表 + db_field 全表(表清单 + 字段清单)。
        - QA:全表解码 question/answer。

        limit 为整表行数上限(默认 list_top_k 量级,5000 覆盖单域最大表)。
        """
        ktype = str(ktype or "").upper()
        out: List[Dict[str, Any]] = []
        if ktype == "TESTCASE":
            for r in self._query(f"SELECT * FROM {self.domain}_testcase", (), limit):
                out.append(self._testcase_row_to_item(r, 1.0))
            return out
        if ktype == "API":
            for r in self._query(f"SELECT * FROM {self.domain}_interface_message", (), limit):
                out.append({
                    "id": r.get("id"),
                    "title": str(r.get("msg_name") or r.get("msg_type") or ""),
                    "content": f"报文: {r.get('msg_type')} {r.get('msg_name')} 业务: {r.get('business')}".strip(),
                    "msg_type": str(r.get("msg_type") or ""),
                    "section_path": str(r.get("section_path") or ""),
                    "source_type": "API",
                    "source_id": str(r.get("msg_type") or ""),
                    "chapter_path": str(r.get("section_path") or ""),
                    "filename": str(r.get("source_file") or ""),
                    "score": 1.0,
                })
            for r in self._query(f"SELECT * FROM {self.domain}_interface_field", (), limit):
                field_desc = _obf_dec(r.get("field_desc") or "")
                out.append({
                    "id": r.get("id"),
                    "title": f"{r.get('msg_type')}.{r.get('field_name')}",
                    "content": f"{r.get('msg_type')} {r.get('field_tag')} {r.get('field_name')} {field_desc}".strip(),
                    "msg_type": str(r.get("msg_type") or ""),
                    "field_tag": str(r.get("field_tag") or ""),
                    "section_path": str(r.get("section_path") or ""),
                    "source_type": "API",
                    "source_id": f"{r.get('msg_type')}:{r.get('field_tag') or r.get('field_name')}",
                    "chapter_path": str(r.get("section_path") or ""),
                    "filename": str(r.get("source_file") or ""),
                    "score": 1.0,
                })
            return out
        if ktype == "MAPPING":
            for r in self._query(f"SELECT * FROM {self.domain}_db_table", (), limit):
                out.append({
                    "id": r.get("id"),
                    "title": str(r.get("cn_name") or r.get("table_name") or ""),
                    "content": f"表: {r.get('table_name')}({r.get('cn_name')}) 模块: {r.get('module')} 对象号: {r.get('object_no')}",
                    "table_name": str(r.get("table_name") or ""),
                    "module": str(r.get("module") or ""),
                    "source_type": "MAPPING",
                    "source_id": str(r.get("table_name") or ""),
                    "chapter_path": str(r.get("module") or ""),
                    "filename": str(r.get("source_file") or ""),
                    "score": 1.0,
                })
            for r in self._query(f"SELECT * FROM {self.domain}_db_field", (), limit):
                field_desc = _obf_dec(r.get("field_desc") or "")
                field_comment = _obf_dec(r.get("field_comment") or "")
                out.append({
                    "id": r.get("id"),
                    "title": f"{r.get('table_name')}.{r.get('field_name')}",
                    "content": f"{r.get('table_name')}.{r.get('field_name')} {r.get('field_type')} {field_desc} {field_comment}".strip(),
                    "table_name": str(r.get("table_name") or ""),
                    "field_name": str(r.get("field_name") or ""),
                    "source_type": "MAPPING",
                    "source_id": f"{r.get('table_name')}:{r.get('field_name')}",
                    "chapter_path": str(r.get("table_name") or ""),
                    "filename": str(r.get("source_file") or ""),
                    "score": 1.0,
                })
            return out
        if ktype == "QA":
            for r in self._query(f"SELECT * FROM {self.domain}_qa", (), limit):
                question = _obf_dec(r.get("question") or "")
                answer = _obf_dec(r.get("answer") or "")
                out.append({
                    "id": r.get("id"),
                    "title": question,
                    "content": answer,
                    "qa_id": str(r.get("qa_id") or ""),
                    "source_type": "QA",
                    "source_id": str(r.get("qa_id") or ""),
                    "chapter_path": "",
                    "filename": str(r.get("source_file") or ""),
                    "score": 1.0,
                })
            return out
        return out