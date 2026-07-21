#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Phase 8 端到端验证:重灌规则样本 → 验章/节/条节点 + parent_id 兄弟遍历。

容器内运行(挂载的新代码)。需先把样本文件拷到 /tmp/rule_sample.txt。
"""
import os, sys, json
sys.path.insert(0, "/app/src")
from commons.confs import Configer, DefaultConfigerInitializer
with open("/app/conf/config-dev.json") as f:
    cfg = json.load(f)
conf = Configer(cfg, DefaultConfigerInitializer(None, log_file_name="phase8_verify"))

from rag.ingest_pipeline import IngestPipeline, IngestOptions
from rag.recaller.kb_recaller import KBRecaller
from rag.recaller.loop_types import RetrievalHints
from elasticsearch import Elasticsearch
from rag.es_store_service import _parse_es_conn

DOMAIN = "sse"
SAMPLE = "/tmp/rule_sample.txt"

# 0) 读样本
with open(SAMPLE, "rb") as f:
    file_bytes = f.read()
print(f"[0] 样本大小 {len(file_bytes)} bytes")

# 1) 先清空 sse_rule_store 旧数据,确保干净(只删 rule_store)
es = Elasticsearch(**_parse_es_conn(conf.find_first_value("$.es") or {}))
try:
    es.indices.delete(index=f"{DOMAIN}_rule_store")
    print(f"[1] 已删旧 {DOMAIN}_rule_store")
except Exception as e:
    print(f"[1] 旧索引不存在或删失败(忽略): {str(e)[:80]}")

# 2) 解析器直验(不落库)
from rag.rule_chapter_parser import parse_rule_nodes
all_text = file_bytes.decode("utf-8", errors="ignore")
nodes = parse_rule_nodes(all_text)
from collections import Counter
ctype = Counter(n.node_type for n in nodes)
print(f"[2] parse_rule_nodes: 总节点 {len(nodes)} 分布={dict(ctype)}")
clause_nodes = [n for n in nodes if n.node_type == "clause"]
if clause_nodes:
    c = clause_nodes[0]
    print(f"    样例条款 {c.clause_no}: parent_key={c.parent_key!r} chapter_path={c.chapter_path!r}")
ch_nodes = [n for n in nodes if n.node_type == "chapter"]
if ch_nodes:
    print(f"    样例章节点: title={ch_nodes[0].title!r} node_key={ch_nodes[0].node_key!r}")

# 3) 入库(走真实 IngestPipeline)
pipe = IngestPipeline(conf)
opts = IngestOptions(domain=DOMAIN, knowledge_type="RULE", tags=["phase8_verify"])
stats, doc_id = pipe.ingest_file(file_bytes, os.path.basename(SAMPLE), opts)
print(f"[3] ingest_file: doc_id={doc_id} counts={stats.counts} errors={stats.error_counts}")

# 4) 验 ES 节点
idx = f"{DOMAIN}_rule_store"
es.indices.refresh(index=idx)
def cnt(q):
    return es.count(index=idx, body={"query": q}).get("count", 0)
print(f"[4] {idx}: clause={cnt({'term':{'node_type':'clause'}})} "
      f"chapter={cnt({'term':{'node_type':'chapter'}})} "
      f"section={cnt({'term':{'node_type':'section'}})}")
# 抽一条条款验字段
r = es.search(index=idx, body={"query": {"term": {"node_type": "clause"}}, "size": 1})
src = r["hits"]["hits"][0]["_source"]
print(f"    样例条款字段: clause_no={src.get('clause_no')!r} node_id={src.get('node_id')!r} "
      f"parent_id={src.get('parent_id')!r} level={src.get('level')}")
# 验 parent_id 指向真实存在的节点
pid = src.get("parent_id")
if pid:
    pr = es.search(index=idx, body={"query": {"term": {"node_id": pid}}, "size": 1})
    ph = pr["hits"]["hits"]
    print(f"    parent_id 命中节点: {ph[0]['_source'].get('node_type')} title={ph[0]['_source'].get('title')!r}" if ph else "    parent_id 未命中任何节点!!")

# 5) recall_rule + chapter_expand 验证 parent_id 兄弟遍历
rec = KBRecaller(conf)
# 先不带 hint,拿基线
base = rec.recall_rule(["回转交易"], DOMAIN, top_k=5)
print(f"[5a] 无 hint 基线召回 {len(base)} 条: {[b.get('clause_no') for b in base]}")
# 带 chapter_expand hint
hinted = rec.recall_rule(["回转交易"], DOMAIN, top_k=5, hints=RetrievalHints(chapter_expand="need_context"))
sibs = sorted([h.get("clause_no") for h in hinted])
print(f"[5b] 带 chapter_expand 召回 {len(hinted)} 条: {sibs}")
extra = set(h.get("clause_no") for h in hinted) - set(b.get("clause_no") for b in base)
print(f"[5c] 兄弟扩展补全条: {sorted(extra)}")
print("=== Phase 8 验证完成 ===")