#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回填已入库 rule_store 的 Phase 8 文档树字段,并补建章/节节点(零 LLM)。

Phase 8 把 rule_store 从扁平条款升级为章/节/条三级文档树。新灌数据由
parse_rule_nodes 直接产节点;但已入库的存量条款(Phase 3 形态:无
node_id/parent_id/level/node_type/title,且无章/节节点)需本脚本回填。

回填纯从现有条款字段(doc_id/chapter/section/clause_no/chapter_path)推导,
不调 LLM、不重新解析原文。键命名与 ingest_pipeline._compose_ids 完全一致,
保证新灌与回填可互换。

默认 dry-run(只统计将回填什么),--apply 真写。

用法(容器内,需 docker cp 进 /app/):
    python backfill_rule_tree.py --domain sse            # 预览
    python backfill_rule_tree.py --domain sse --apply     # 真写
"""
import os
import sys
import json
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
    return Configer(cfg, DefaultConfigerInitializer(None, log_file_name="backfill_rule_tree"))


def backfill(conf, domain: str, apply: bool) -> None:
    from elasticsearch import Elasticsearch
    from elasticsearch.helpers import bulk
    from rag.es_store_service import _parse_es_conn
    es_cfg = conf.find_first_value("$.es") or {}
    client = Elasticsearch(**_parse_es_conn(es_cfg))
    idx = f"{domain}_rule_store"

    # 确认索引在
    try:
        client.indices.get(index=idx)
    except Exception as e:
        print(f"[err] 索引 {idx} 不存在或不可达: {e}")
        return

    # 先补 mapping:存量索引缺 Phase 8 字段,直接写会被动态映射成 text 致 term 查失效。
    # put_mapping 只增字段,不破坏已有数据。字段已存在则跳过(幂等)。
    tree_props = {
        "node_id": {"type": "keyword"},
        "parent_id": {"type": "keyword"},
        "node_type": {"type": "keyword"},
        "level": {"type": "integer"},
        "title": {"type": "keyword", "ignore_above": 512},
    }
    try:
        client.indices.put_mapping(index=idx, properties=tree_props)
        print(f"[mapping] 已补 Phase 8 字段映射({', '.join(tree_props.keys())})")
    except Exception as e:
        # 字段已存在且类型一致时 ES 返回 200;类型冲突才报错——此处容忍并继续
        print(f"[mapping] put_mapping 提示(可忽略若字段已存在): {e}")

    # 拉全部条款文档(rule_store 量级小,一次 size=10000 够)
    resp = client.search(index=idx, body={"query": {"match_all": {}}, "size": 10000})
    hits = (resp or {}).get("hits", {}).get("hits", []) or []
    print(f"[scan] {idx} 现有文档 {len(hits)} 个")

    clauses = []          # 仅条款节点(已存在)
    chapters = {}          # (doc_id, chapter) -> 任一条款的 src(取 metadata/tags/时间)
    sections = {}          # (doc_id, chapter, section) -> src
    for h in hits:
        src = h.get("_source", {}) or {}
        nt = str(src.get("node_type") or "")
        # 跳过已回填的章/节节点(幂等:重跑不重复处理)
        if nt in ("chapter", "section"):
            continue
        if not src.get("clause_no"):
            continue
        clauses.append(src)
        ch = str(src.get("chapter") or "")
        sec = str(src.get("section") or "")
        did = str(src.get("doc_id") or "")
        if ch:
            chapters.setdefault((did, ch), src)
        if ch and sec:
            sections.setdefault((did, ch, sec), src)

    # 1) 给存量条款补 node_id/parent_id/level/node_type/title(部分更新,不动其它字段)
    update_actions = []
    for src in clauses:
        _id = src.get("clause_id") or ""
        did = str(src.get("doc_id") or "")
        ch = str(src.get("chapter") or "")
        sec = str(src.get("section") or "")
        cno = str(src.get("clause_no") or "")
        if sec:
            parent_id = f"doc:{did}:rule:sec::{ch}::{sec}"
        elif ch:
            parent_id = f"doc:{did}:rule:ch::{ch}"
        else:
            parent_id = ""
        node_id = _id  # 条款 node_id = clause_id(与 ingest 一致)
        patch = {
            "node_id": node_id,
            "parent_id": parent_id,
            "node_type": "clause",
            "level": 3,
            "title": str(src.get("chapter_path") or cno),
        }
        # 已是目标值则跳过(幂等)
        if (str(src.get("node_id") or "") == node_id
                and str(src.get("parent_id") or "") == parent_id
                and str(src.get("node_type") or "") == "clause"
                and src.get("level") == 3):
            continue
        update_actions.append({"_op_type": "update", "_index": idx, "_id": _id, "doc": patch})

    # 2) 补建章节点
    chapter_actions = []
    for (did, ch), src in chapters.items():
        _id = f"doc:{did}:rule:ch::{ch}"
        chapter_actions.append({
            "_op_type": "index", "_index": idx, "_id": _id,
            "_source": {
                "clause_id": _id, "doc_id": did, "clause_no": "",
                "chapter": ch, "section": "", "chapter_path": ch,
                "node_id": _id, "parent_id": "", "node_type": "chapter", "level": 1,
                "title": ch, "text": "",
                "metadata": src.get("metadata") or {},
                "tags": src.get("tags") or [],
                "created_at": src.get("created_at") or "",
                "updated_at": src.get("updated_at") or "",
            },
        })

    # 3) 补建节节点
    section_actions = []
    for (did, ch, sec), src in sections.items():
        _id = f"doc:{did}:rule:sec::{ch}::{sec}"
        parent_id = f"doc:{did}:rule:ch::{ch}"
        section_actions.append({
            "_op_type": "index", "_index": idx, "_id": _id,
            "_source": {
                "clause_id": _id, "doc_id": did, "clause_no": "",
                "chapter": ch, "section": sec, "chapter_path": f"{ch} > {sec}",
                "node_id": _id, "parent_id": parent_id, "node_type": "section", "level": 2,
                "title": sec, "text": "",
                "metadata": src.get("metadata") or {},
                "tags": src.get("tags") or [],
                "created_at": src.get("created_at") or "",
                "updated_at": src.get("updated_at") or "",
            },
        })

    print(f"[plan] 条款补字段 {len(update_actions)} / 新建章节点 {len(chapter_actions)} / 新建节节点 {len(section_actions)}")
    total = len(update_actions) + len(chapter_actions) + len(section_actions)
    if total == 0:
        print("[done] 无需回填(已为目标形态)")
        return
    if not apply:
        print("[dry-run] 未写;加 --apply 真写")
        return
    all_actions = update_actions + chapter_actions + section_actions
    success, failed = bulk(client, all_actions, stats_only=True, raise_on_error=False)
    print(f"[apply] 写入成功 {success} / 失败 {failed}")
    try:
        client.indices.refresh(index=idx)
    except Exception as e:
        print(f"[warn] refresh 失败: {e}")
    # 校验
    cchk = client.count(index=idx, body={"query": {"term": {"node_type": "clause"}}}).get("count", 0)
    chchk = client.count(index=idx, body={"query": {"term": {"node_type": "chapter"}}}).get("count", 0)
    sechk = client.count(index=idx, body={"query": {"term": {"node_type": "section"}}}).get("count", 0)
    print(f"[verify] node_type: clause={cchk} chapter={chchk} section={sechk}")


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
        print("用法: python backfill_rule_tree.py --domain <code> [--apply]")
        sys.exit(2)
    print(f"=== 回填 rule_store 文档树 domain={domain} apply={apply} ===")
    conf = _bootstrap_conf()
    backfill(conf, domain, apply)


if __name__ == "__main__":
    main()