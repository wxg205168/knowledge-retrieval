#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回填已入库数据的 KG-lite 图(零 LLM,镜像 backfill_rule_tree)。

对已入库的 RULE(ES rule_store)+ TESTCASE/API/MAPPING(PG 四表)重建 kg_node/kg_edge。
新灌数据由 ingest_pipeline 的 kg_builder 钩子自动建图;本脚本补存量。

建图顺序 RULE→TESTCASE→MAPPING→API,使每条跨类型边在"后入库端"运行时其 partner 已存在:
  testcase↔rule       在 TESTCASE 阶段建(rule 已存)
  testcase↔interface  在 API 阶段建(testcase 已存)
  interface_field↔db_field 在 API 阶段建(MAPPING 已存)或 MAPPING 阶段
  interface_msg↔rule  在 API 阶段建(rule 已存)

QA 无跨类型边(9a),跳过。TESTCASE 的 step/expected 在 PG 里是 obf,回填时先 decode 再喂
derive_graph(否则 testcase↔interface 串匹配失效)。

用法(容器内,需 docker cp 进 /app/):
    python backfill_kg.py --domain sse            # 预览
    python backfill_kg.py --domain sse --apply    # 真写
"""
import os, sys, json
from os import path

_HERE = path.dirname(path.abspath(__file__))


def _bootstrap_conf():
    from commons.confs import Configer, DefaultConfigerInitializer
    candidates = [_HERE, path.join(_HERE, ".."), path.join(_HERE, "..", "..")]
    app_home = None
    for c in candidates:
        c = path.abspath(c)
        if path.isdir(path.join(c, "conf")):
            app_home = c
            break
    if app_home is None:
        raise RuntimeError("找不到 conf/ 目录(脚本需放在仓库 scripts/ 或容器 /app 下)")
    env_name = os.environ.get("FLASK_ENV", "")
    if not env_name:
        cands = [f for f in os.listdir(path.join(app_home, "conf")) if f.startswith("config-") and f.endswith(".json")]
        if not cands:
            raise RuntimeError("未设 FLASK_ENV 且 conf/ 下无 config-*.json")
        env_name = cands[0][len("config-"):-len(".json")]
    with open(path.join(app_home, "conf", f"config-{env_name}.json"), "r", encoding="utf-8") as f:
        cfg = json.load(f)
    return Configer(cfg, DefaultConfigerInitializer(None, log_file_name="backfill_kg"))


def _fetch_rule_items(conf, domain):
    """从 ES rule_store 拉全部 DocNode,转 items 形(derive_graph RULE 入参)。"""
    from rag.es_store_service import ElasticsearchStoreService
    from rag.obf import decode_or_plain as _dec
    ess = ElasticsearchStoreService(conf, domain=domain)
    try:
        ess.client.indices.refresh(index=ess.rule_idx)
    except Exception:
        pass
    resp = ess.client.search(index=ess.rule_idx, body={"query": {"match_all": {}}, "size": 10000})
    hits = (resp or {}).get("hits", {}).get("hits", []) or []
    items = []
    for h in hits:
        s = h.get("_source", {}) or {}
        items.append({
            "clause_id": s.get("clause_id") or h.get("_id") or "",
            "node_id": s.get("node_id") or s.get("clause_id") or "",
            "node_type": s.get("node_type") or "clause",
            "level": s.get("level") or 3,
            "title": s.get("title") or s.get("chapter_path") or "",
            "clause_no": s.get("clause_no") or "",
            "chapter": s.get("chapter") or "",
            "section": s.get("section") or "",
            "chapter_path": s.get("chapter_path") or "",
            "text": _dec(str(s.get("text") or "")),
        })
    return items


def _fetch_pg_rows(conf, domain, suffix, decode_cols=()):
    from rag.pg_store_service import PGStoreService
    from rag.obf import decode_or_plain as _dec
    pg = PGStoreService(conf, domain=domain)
    if not pg.available:
        return []
    tbl = f"{domain}_{suffix}"
    try:
        with pg._conn.cursor() as cur:
            cur.execute(f"SELECT * FROM {tbl} LIMIT 20000")
            cols = [d.name for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    except Exception as e:
        print(f"[err] 取 {tbl} 失败: {e}")
        return []
    for r in rows:
        for c in decode_cols:
            if c in r:
                r[c] = _dec(str(r.get(c) or ""))
    return rows


def backfill(conf, domain: str, apply: bool) -> None:
    from rag.pg_store_service import PGStoreService, kg_enabled
    if not kg_enabled(conf):
        print("[err] kg 未 enabled 或 PG 不可用")
        return
    pg = PGStoreService(conf, domain=domain)
    if not pg.available or not pg.ensure_schema():
        print(f"[err] PG 不可用/建表失败 domain={domain}")
        return

    from rag.kg_builder import derive_graph
    from datetime import datetime
    now = datetime.now().isoformat()

    plan = []
    rule_items = _fetch_rule_items(conf, domain)
    plan.append(("RULE", len(rule_items), rule_items))
    tc_rows = _fetch_pg_rows(conf, domain, "testcase", decode_cols=("step", "expected"))
    plan.append(("TESTCASE", len(tc_rows), tc_rows))
    db_tables = _fetch_pg_rows(conf, domain, "db_table")
    db_fields = _fetch_pg_rows(conf, domain, "db_field")
    plan.append(("MAPPING", len(db_tables) + len(db_fields), (db_tables, db_fields)))
    im_rows = _fetch_pg_rows(conf, domain, "interface_message")
    if_rows = _fetch_pg_rows(conf, domain, "interface_field")
    plan.append(("API", len(im_rows) + len(if_rows), (im_rows, if_rows)))

    print(f"[plan] domain={domain} 待建图源记录:")
    for kt, n, _ in plan:
        print(f"    {kt:8} {n} 条")
    if not apply:
        print("[dry-run] 未写;加 --apply 真写(derive_graph 幂等 upsert)")
        return

    # 按序建图:RULE→TESTCASE→MAPPING→API
    total_n = total_e = 0
    for kt, _, records in plan:
        nn, ne = derive_graph(pg, domain, kt, records, doc_id=f"backfill:{domain}:{kt}", now_iso=now)
        total_n += nn
        total_e += ne
        print(f"[apply] {kt:8} nodes={nn} edges={ne}")
    # 校验
    edge_tbl = f"{domain}_kg_edge"
    node_tbl = f"{domain}_kg_node"
    try:
        with pg._conn.cursor() as cur:
            cur.execute(f"SELECT count(*) FROM {node_tbl}"); nn = cur.fetchone()[0]
            cur.execute(f"SELECT count(*) FROM {edge_tbl}"); ne = cur.fetchone()[0]
            cur.execute(f"SELECT rel_type, count(*) FROM {edge_tbl} GROUP BY rel_type")
            dist = dict(cur.fetchall())
        print(f"[verify] kg_node={nn} kg_edge={ne} edge分布={dist}")
    except Exception as e:
        print(f"[verify] 失败: {e}")


def main():
    args = sys.argv[1:]
    apply = "--apply" in args
    domain = ""
    for a in args:
        if a.startswith("--domain="):
            domain = a.split("=", 1)[1]
        elif a not in ("--apply",) and not a.startswith("-") and not domain:
            domain = a
    if not domain:
        print("用法: python backfill_kg.py --domain <code> [--apply]")
        sys.exit(2)
    print(f"=== 回填 KG-lite 图 domain={domain} apply={apply} ===")
    backfill(_bootstrap_conf(), domain, apply)


if __name__ == "__main__":
    main()