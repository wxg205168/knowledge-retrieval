#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""临时:探查 bse 用例内容(解码 obf 自由文本列),找 经手费/佣金 相关。"""
import json, re, sys
from os import path
from collections import Counter
from commons.confs import Configer, DefaultConfigerInitializer
from rag.pg_store_service import PGStoreService
from rag.obf import decode_or_plain as dec

domain = sys.argv[1] if len(sys.argv) > 1 else "bse"
kw = sys.argv[2] if len(sys.argv) > 2 else "经手费|佣金|费用|手续费|收费"
conf = Configer(json.load(open("/app/conf/config-dev.json")), DefaultConfigerInitializer(None, log_file_name="probe"))
pg = PGStoreService(conf, domain=domain)
with pg._conn.cursor() as cur:
    cur.execute(f"select case_id,scenario,test_name,step,expected,purpose from {domain}_testcase")
    cols = [d.name for d in cur.description]
    rows = [dict(zip(cols, r)) for r in cur.fetchall()]
print(f"total rows: {len(rows)}  distinct cases: {len(set(r.get('case_id') for r in rows))}")
pat = re.compile(kw)
hits = []
for r in rows:
    blob = " ".join([
        dec(str(r.get("step") or "")), dec(str(r.get("expected") or "")),
        dec(str(r.get("purpose") or "")), str(r.get("case_id") or ""),
        str(r.get("scenario") or ""), str(r.get("test_name") or ""),
    ])
    if pat.search(blob):
        hits.append((r.get("case_id"), r.get("scenario"), r.get("test_name"),
                     dec(str(r.get("step") or ""))[:50]))
print(f"命中 {kw} 的行数: {len(hits)}")
for h in hits[:20]:
    print(" ", h)
print("--- scenario 分布 ---")
print(dict(Counter(r.get("scenario") for r in rows)))
print("--- test_name 分布 ---")
print(dict(Counter(r.get("test_name") for r in rows)))