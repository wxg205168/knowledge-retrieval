#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回填存量 API 的业务接口边(Phase A):合成 INTERFACE_MSG 节点 + BUSINESS-[:uses]->INTERFACE_MSG 边。

两步:
1. 对本域每个已有 interface_field/interface_message 的 doc_id,重跑 kg_builder.derive_graph(API)
   重建 kg 节点 —— _nodes_from_api:有 interface_message 行时从报文代码建 INTERFACE_MSG(szse 形态),
   无 message 表时从 distinct interface_field.msg_type 合成(sse 形态,section heading 作报文级标识)。
   derive_graph 先 delete_kg_by_doc_id 再重建,幂等。注意:必须传入真实 messages,否则代码键节点
   会被误重建为 section heading 键。
2. 调 link_existing_interfaces_to_businesses:确定性快路径(interface_message.business 含 BUSINESS
   规范名→建边)+ LLM 兜底给尚无 uses 边的报文挑业务(业务节点须已存在,即规则先入库)。

新灌 API 由 ingest_pipeline 的 link_interfaces_to_businesses 钩子自动建边;本脚本补存量。
门控:config $.agentic_rag.kg.business.link_interface_enabled 须开。

用法(容器内,需 docker cp 进 /app/):
    python backfill_api_interface_biz.py --domain sse            # 预览
    python backfill_api_interface_biz.py --domain sse --apply    # 真写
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
        print(f"[warn] FLASK_ENV 未设,兜底用 {env_name}")
    with open(path.join(app_home, "conf", f"config-{env_name}.json"), "r", encoding="utf-8") as f:
        cfg = json.load(f)
    return Configer(cfg, DefaultConfigerInitializer(None, log_file_name="backfill_api_interface_biz"))


def _fetch_interface_fields(pg, domain):
    """从 PG 取全部 interface_field 行(含 doc_id/msg_type/field_tag/field_name/section_path)。"""
    tbl = f"{domain}_interface_field"
    try:
        with pg._conn.cursor() as cur:
            cur.execute(f"SELECT * FROM {tbl} LIMIT 50000")
            cols = [d.name for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]
    except Exception as e:
        print(f"[err] 取 {tbl} 失败: {e}")
        return []


def _fetch_interface_messages(pg, domain):
    """从 PG 取全部 interface_message 行(报文清单表;szse 有,sse 无)。derive_graph 重建节点
    必须传入真实 messages,否则会把代码键 INTERFACE_MSG 节点误重建为 section heading 键。"""
    tbl = f"{domain}_interface_message"
    try:
        with pg._conn.cursor() as cur:
            cur.execute(f"SELECT * FROM {tbl} LIMIT 50000")
            cols = [d.name for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]
    except Exception as e:
        print(f"[err] 取 {tbl} 失败(可能此域无报文清单表,正常): {e}")
        return []


def backfill(conf, domain: str, apply: bool) -> None:
    from rag.pg_store_service import PGStoreService, kg_enabled
    from rag.kg_builder import derive_graph
    from rag.kg_business_builder import link_existing_interfaces_to_businesses
    from commons import logs as _logs  # noqa: F401
    if not kg_enabled(conf):
        print("[err] kg 未启用")
        return
    biz_cfg = (conf.find_first_value("$.agentic_rag.kg") or {}).get("business") or {}
    if not biz_cfg.get("link_interface_enabled", False):
        print("[err] link_interface_enabled 未开,跳过(开启后重跑)")
        return
    if not biz_cfg.get("enabled", False):
        print("[err] kg.business.enabled 未开")
        return

    pg = PGStoreService(conf, domain=domain)
    if not (pg.available and pg.ensure_schema()):
        print(f"[err] PG 不可用 domain={domain}")
        return

    rows = _fetch_interface_fields(pg, domain)
    print(f"[scan] {domain}_interface_field 行 {len(rows)}")
    msg_rows = _fetch_interface_messages(pg, domain)
    print(f"[scan] {domain}_interface_message 行 {len(msg_rows)}")
    by_doc = {}
    for r in rows:
        did = str(r.get("doc_id") or "")
        if not did:
            continue
        by_doc.setdefault(did, []).append(r)
    msg_by_doc = {}
    for r in msg_rows:
        did = str(r.get("doc_id") or "")
        if not did:
            continue
        msg_by_doc.setdefault(did, []).append(r)
    # 并入只有 message 无 field 的 doc(若存在)
    for did, mrows in msg_by_doc.items():
        by_doc.setdefault(did, [])
    print(f"[scan] distinct doc_id {len(by_doc)} (有 message 的 {len(msg_by_doc)})")

    # 用固定时间戳(脚本不可用 Date.now)
    now_iso = "2026-07-19T00:00:00Z"
    total_nodes = 0
    for did, dfields in by_doc.items():
        dmsgs = msg_by_doc.get(did, [])
        if not apply:
            print(f"[plan] derive_graph API doc={did} msgs={len(dmsgs)} fields={len(dfields)}(dry-run)")
            continue
        try:
            n, _e = derive_graph(pg, domain, "API", (dmsgs, dfields), did, now_iso)
            total_nodes += n
        except Exception as e:
            print(f"[warn] derive_graph API doc={did} 失败: {e}")
    if not apply:
        print("[dry-run] 未重建节点;加 --apply 真写")
    else:
        print(f"[apply] derive_graph API 重建完成 nodes={total_nodes}")

    # 链接业务
    if apply:
        n_edges = link_existing_interfaces_to_businesses(pg, conf, domain, now_iso)
        print(f"[apply] link_existing_interfaces_to_businesses edges={n_edges}")
        # 校验
        try:
            with pg._conn.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) FROM {domain}_kg_node WHERE entity_type='INTERFACE_MSG'")
                nm = cur.fetchone()[0]
                cur.execute(f"SELECT COUNT(*) FROM {domain}_kg_edge WHERE rel_type='uses'")
                ue = cur.fetchone()[0]
            print(f"[verify] INTERFACE_MSG 节点={nm} uses 边={ue}")
        except Exception as e:
            print(f"[warn] 校验查询失败: {e}")
    else:
        print("[dry-run] 未建 uses 边;加 --apply 真写")


def main():
    args = sys.argv[1:]
    apply = "--apply" in args
    domain = ""
    for a in args:
        if a.startswith("--domain="):
            domain = a.split("=", 1)[1]
        elif a not in ("--apply",):
            if not a.startswith("-") and not domain:
                domain = a
    if not domain:
        print("用法: python backfill_api_interface_biz.py --domain <code> [--apply]")
        sys.exit(2)
    print(f"=== 回填 API 接口业务边 domain={domain} apply={apply} ===")
    conf = _bootstrap_conf()
    backfill(conf, domain, apply)


if __name__ == "__main__":
    main()