#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Phase 9a KG-lite 端到端验证:多类型重灌 → 节点/边计数 + 边精度人审 + 图扩展 A/B。

容器内运行(挂载新代码)。需先把 5 个样本 docker cp 到 /app/(脚本自带样本名,放 /tmp/)。
"""
import os, sys, json
sys.path.insert(0, "/app/src")
from commons.confs import Configer, DefaultConfigerInitializer
with open("/app/conf/config-dev.json") as f:
    cfg = json.load(f)
conf = Configer(cfg, DefaultConfigerInitializer(None, log_file_name="phase9a_verify"))

from rag.ingest_pipeline import IngestPipeline, IngestOptions
from rag.pg_store_service import PGStoreService, kg_enabled
from rag.recaller.agentic_rag_orchestrator import AgenticRAGOrchestrator

DOMAIN = "sse"
SAMPLES = [
    ("RULE", "上海证券交易所交易规则（2023年修订）.txt"),
    ("TESTCASE", "上交所融资融券用例.xlsx"),
    ("MAPPING", "UF2.0最新表结构.xls"),
    ("API", "深圳证券交易所Binary交易数据接口规范（Ver1.31）.docx"),
    ("QA", "原始需求业务问答对拆解_深交所-非交易-发行类.json"),
]
SAMPLE_DIR = "/tmp"

print(f"[0] kg_enabled={kg_enabled(conf)}")
pipe = IngestPipeline(conf)

# 1) 多类型重灌(走真实 IngestPipeline,触发 kg_builder 钩子)
for kt, fn in SAMPLES:
    p = os.path.join(SAMPLE_DIR, fn)
    if not os.path.exists(p):
        print(f"[1] 跳过缺失样本 {fn}")
        continue
    with open(p, "rb") as f:
        bts = f.read()
    opts = IngestOptions(domain=DOMAIN, knowledge_type=kt, tags=["phase9a_verify"])
    try:
        stats, doc_id = pipe.ingest_file(bts, fn, opts)
        print(f"[1] {kt:8} {fn[:40]:40} counts={stats.counts} errors={stats.error_counts}")
    except Exception as e:
        print(f"[1] {kt} 入库失败 {fn}: {e}")

# 2) kg_node / kg_edge 计数 + 分布
pg = PGStoreService(conf, domain=DOMAIN)
if not pg.available:
    print("[2] PG 不可用,中止")
    sys.exit(1)
pg.ensure_schema()

def cnt(sql, params=None):
    with pg._conn.cursor() as cur:
        cur.execute(sql, params or ())
        return cur.fetchone()[0]

node_tbl = f"{DOMAIN}_kg_node"
edge_tbl = f"{DOMAIN}_kg_edge"
nn = cnt(f"SELECT count(*) FROM {node_tbl}")
ne = cnt(f"SELECT count(*) FROM {edge_tbl}")
print(f"[2] kg_node={nn} kg_edge={ne}")
if nn:
    with pg._conn.cursor() as cur:
        cur.execute(f"SELECT entity_type, count(*) FROM {node_tbl} GROUP BY entity_type ORDER BY 2 DESC")
        print(f"    node 分布: {dict(cur.fetchall())}")
if ne:
    with pg._conn.cursor() as cur:
        cur.execute(f"SELECT rel_type, source, count(*) FROM {edge_tbl} GROUP BY rel_type, source ORDER BY 3 DESC")
        rows = cur.fetchall()
        print(f"    edge 分布(rel/source/cnt): {rows}")

# 3) 抽 20 条启发式边人审精度
if ne:
    sql = (f"SELECT e.rel_type, e.source, sn.entity_type, sn.name, dn.entity_type, dn.name "
           f"FROM {edge_tbl} e JOIN {node_tbl} sn ON sn.id=e.src_node "
           f"JOIN {node_tbl} dn ON dn.id=e.dst_node LIMIT 20")
    with pg._conn.cursor() as cur:
        cur.execute(sql)
        rows = cur.fetchall()
    print(f"[3] 抽样 {len(rows)} 条边(src_type:src_name --rel--> dst_type:dst_name):")
    for rt, src, st, sn, dt, dn in rows:
        print(f"    [{src:11}] {st}:{sn!r:30} --{rt}--> {dt}:{dn!r}")
    print("    >>> 人审:统计上面合理边占比(精度),<70% 建议 result_enabled=false + 进 9b")

# 4) 实体识别 + 邻居
from rag.kg_entity_linker import recognize_entities
Q = "融资融券信用账户强制平仓 相关测试用例和接口"
eids = recognize_entities(pg, DOMAIN, Q)
print(f"[4] query={Q!r} 识别实体 {len(eids)} 个: {eids[:8]}")
if eids:
    nbs = pg.query_neighbors(eids, max_hops=2, top_k=10)
    print(f"    邻居 {len(nbs)} 个: " + ", ".join(f"{n.get('entity_type')}:{n.get('name')!r}" for n in nbs[:12]))

# 5) A/B:图扩展 on/off 对比 citations
def run_with(result_enabled: bool):
    cfg["agentic_rag"]["kg"]["result_enabled"] = result_enabled
    o = AgenticRAGOrchestrator(conf)
    return o.run(Q, DOMAIN, level="qa", top_k=8, knowledge_types=["RULE", "TESTCASE", "API"])

print("[5a] 图扩展 OFF citations:")
off = run_with(False)
for c in off[:10]:
    print(f"    {c.get('source_type'):8} {c.get('source_id'):30} score={c.get('score'):.2f}")
print(f"[5b] 图扩展 ON citations({len(off)} vs ...):")
on = run_with(True)
for c in on[:12]:
    print(f"    {c.get('source_type'):8} {c.get('source_id'):30} score={c.get('score'):.2f}")
extra = [c for c in on if c not in off]
print(f"[5c] 图扩展补入 {len(extra)} 条(跨类型邻居)")
print("=== Phase 9a 验证完成 ===")