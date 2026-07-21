# -*- coding: utf-8 -*-
"""一次性回填：旧归档元数据缺 knowledge_type，按 doc_id 从 PG/ES 反查后写回 Redis raw:meta。

映射：
  PG testcase       → TESTCASE
  PG db_table/db_field → MAPPING
  PG interface_message/interface_field → API
  PG qa             → QA
  ES rule_store     → RULE
  ES qa_store       → QA
  ES api_narrative_store → API
  其余（如仅 chunk_store） → 不写（无法确定，保持空）

仅在 raw_store 启用时生效；只回填 knowledge_type 为空的条目。
"""
import sys
sys.path.insert(0, "/app/src")

import json
import os
from commons.confs import Configer, DefaultConfigerInitializer
from commons.redis_builder import RedisBuilder, StrRedisBuilder  # noqa: F401
from rag.raw_store import RawFileStore
from rag.pg_store_service import PGStoreService
from rag.es_store_service import ElasticsearchStoreService

# 引导 Configer 单例（与 app.py 一致：读 /app/conf/config-{FLASK_ENV}.json）
env = os.environ.get("FLASK_ENV", "dev")
with open(f"/app/conf/config-{env}.json", "r", encoding="utf-8") as f:
    Configer(json.load(f), DefaultConfigerInitializer(None, log_file_name=os.environ.get("LOG_NAME", "kb-server")))
conf = Configer()
# 预建 Redis 单例（raw_store._redis 用无参 StrRedisBuilder().instance 取单例，须先以 settings 初始化）
RedisBuilder(conf.find_first_value("$.redis"))  # type: ignore[name-defined]
StrRedisBuilder(conf.find_first_value("$.redis"))  # type: ignore[name-defined]

if not RawFileStore.enabled(conf):
    print("raw_store 未启用，退出")
    sys.exit(0)

store = RawFileStore(conf)

# domain → (PG 表后缀 → kt, ES 索引属性 → kt) 的反查缓存
pg_map = [
    ("testcase", "TESTCASE"),
    ("db_table", "MAPPING"),
    ("db_field", "MAPPING"),
    ("interface_message", "API"),
    ("interface_field", "API"),
    ("qa", "QA"),
]


def resolve_pg(pg: PGStoreService, doc_id: str) -> str:
    if not pg.available:
        return ""
    try:
        with pg._conn.cursor() as cur:  # noqa: SLF001
            for suffix, kt in pg_map:
                tbl = f"{pg.domain}_{suffix}"
                cur.execute(f"SELECT 1 FROM {tbl} WHERE doc_id = %s LIMIT 1", (doc_id,))
                if cur.fetchone():
                    return kt
    except Exception as e:
        print(f"  PG 查询失败: {e}")
    return ""


def resolve_es(ess: ElasticsearchStoreService, doc_id: str) -> str:
    try:
        if ess.im.rule_idx and ess.client.indices.exists(index=ess.im.rule_idx):
            if ess.client.count(index=ess.im.rule_idx, body={"query": {"term": {"doc_id": doc_id}}})["count"]:
                return "RULE"
        if ess.im.qa_idx and ess.client.indices.exists(index=ess.im.qa_idx):
            if ess.client.count(index=ess.im.qa_idx, body={"query": {"term": {"doc_id": doc_id}}})["count"]:
                return "QA"
        if ess.im.narrative_idx and ess.client.indices.exists(index=ess.im.narrative_idx):
            if ess.client.count(index=ess.im.narrative_idx, body={"query": {"term": {"doc_id": doc_id}}})["count"]:
                return "API"
    except Exception as e:
        print(f"  ES 查询失败: {e}")
    return ""


items = store.list()
print(f"归档总数: {len(items)}")
done = 0
for it in items:
    domain = it["domain"]
    doc_id = it["doc_id"]
    cur_kt = (it.get("knowledge_type") or "").strip().upper()
    if cur_kt:
        print(f"  跳过(已有) {domain}/{doc_id} kt={cur_kt}")
        continue
    kt = ""
    try:
        pg = PGStoreService(conf, domain=domain)
        kt = resolve_pg(pg, doc_id)
    except Exception as e:
        print(f"  PG 构造失败 {domain}: {e}")
    if not kt:
        try:
            ess = ElasticsearchStoreService(conf, domain=domain, ensure=False)
            kt = resolve_es(ess, doc_id)
        except Exception as e:
            print(f"  ES 构造失败 {domain}: {e}")
    if not kt:
        print(f"  无法确定 {domain}/{doc_id}（可能仅 chunk_store，保持空）")
        continue
    ok = store.set_knowledge_type(domain, doc_id, kt)
    print(f"  回填 {domain}/{doc_id} → kt={kt}  {'OK' if ok else 'FAIL'}")
    if ok:
        done += 1

print(f"完成，回填 {done} 条")