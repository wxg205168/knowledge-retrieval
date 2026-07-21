#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回填存量用例的业务标签边(BUSINESS -[:tests]-> TESTCASE),Phase 9b。

新灌用例由 ingest_pipeline 的 link_testcases_to_businesses 钩子自动建边;本脚本补存量
(规则已入库、用例先于本特性入库的情形)。按 doc_id 分组逐文档调用 link_testcases_to_businesses,
业务节点须已存在(规则先入库),否则该 doc 跳过。

用法(容器内,需 docker cp 进 /app/):
    python backfill_kg_business_testcase.py --domain szse            # 预览
    python backfill_kg_business_testcase.py --domain szse --apply    # 真写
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
    return Configer(cfg, DefaultConfigerInitializer(None, log_file_name="backfill_kg_biz_tc"))


def _fetch_testcase_rows(pg, domain):
    """从 PG 取全部用例行(解 obf 自由文本列),返回明文 rows(同 parse_testcase 形态)。"""
    from rag.obf import decode_or_plain as _dec
    tbl = f"{domain}_testcase"
    try:
        with pg._conn.cursor() as cur:
            cur.execute(f"SELECT * FROM {tbl} LIMIT 20000")
            cols = [d.name for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    except Exception as e:
        print(f"[err] 取 {tbl} 失败: {e}")
        return []
    for r in rows:
        for c in ("step", "expected", "purpose", "precondition"):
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

    # 业务节点须已存在
    biz_nodes = pg.list_kg_nodes("BUSINESS") or []
    if not biz_nodes:
        print(f"[err] domain={domain} 无 BUSINESS 节点;请先入库规则文档(业务抽取)再回填用例")
        return
    print(f"[plan] domain={domain} BUSINESS 节点={len(biz_nodes)}")

    rows = _fetch_testcase_rows(pg, domain)
    if not rows:
        print(f"[plan] domain={domain} 无用例行")
        return
    by_doc = {}
    for r in rows:
        did = str(r.get("doc_id") or "")
        if not did:
            continue
        by_doc.setdefault(did, []).append(r)
    print(f"[plan] domain={domain} 用例行={len(rows)} docs={len(by_doc)}")
    if not apply:
        print("[dry-run] 未写;加 --apply 真写(增量幂等:只补尚无 tests 边的用例)")
        return

    # 增量幂等:只补本域尚无 tests 边的存量用例(用例先于规则入库的情形)。
    from rag.kg_business_builder import link_existing_testcases_to_businesses
    from datetime import datetime
    now = datetime.now().isoformat()
    total_edges = link_existing_testcases_to_businesses(pg, conf, domain, now)
    print(f"[done] domain={domain} 新增 tests_edges={total_edges}")

    # 校验
    try:
        with pg._conn.cursor() as cur:
            cur.execute(f"SELECT count(*) FROM {domain}_kg_edge WHERE rel_type='tests'")
            ne = cur.fetchone()[0]
            cur.execute(
                f"SELECT n.name, count(e.id) FROM {domain}_kg_edge e "
                f"JOIN {domain}_kg_node n ON n.id=e.src_node "
                f"WHERE e.rel_type='tests' GROUP BY n.name ORDER BY 2 DESC LIMIT 10")
            dist = cur.fetchall()
        print(f"[verify] tests 边总数={ne}")
        print(f"[verify] 业务->用例数 top10: {dist}")
    except Exception as e:
        print(f"[verify] 失败: {e}")


def main():
    domain = None
    apply = False
    for a in sys.argv[1:]:
        if a.startswith("--domain="):
            domain = a.split("=", 1)[1]
        elif a == "--apply":
            apply = True
    if not domain:
        print("用法: python backfill_kg_business_testcase.py --domain <code> [--apply]")
        sys.exit(1)
    backfill(_bootstrap_conf(), domain, apply)


if __name__ == "__main__":
    main()