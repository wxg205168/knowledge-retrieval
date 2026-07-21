#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回填已入库 api_narrative_store 的 Phase B 文档树字段,并补建缺失的结构父节点(零 LLM)。

Phase B 把 api_narrative_store 从扁平 section_path 升级为层级文档树。新灌数据由
ingest_pipeline + narrative_tree.derive_narrative_node 直接产 node_id/parent_id/
node_type/level/title;但已入库的存量叙述(扁平形态:无树字段)需本脚本回填。

回填纯从现有 section_path 字符串派生(数字前缀 + ' > ' 切分),不调 LLM、不重新解析原文。
键命名与 narrative_tree.derive_narrative_node 完全一致,保证新灌与回填可互换。

默认 dry-run(只统计将回填什么),--apply 真写。

用法(容器内,需 docker cp 进 /app/):
    python backfill_api_narrative_tree.py --domain sse            # 预览
    python backfill_api_narrative_tree.py --domain sse --apply     # 真写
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
    return Configer(cfg, DefaultConfigerInitializer(None, log_file_name="backfill_api_narrative_tree"))


def backfill(conf, domain: str, apply: bool) -> None:
    from elasticsearch import Elasticsearch
    from elasticsearch.helpers import bulk
    from rag.es_store_service import _parse_es_conn
    from rag.narrative_tree import derive_narrative_node
    es_cfg = conf.find_first_value("$.es") or {}
    client = Elasticsearch(**_parse_es_conn(es_cfg))
    idx = f"{domain}_api_narrative_store"

    try:
        client.indices.get(index=idx)
    except Exception as e:
        print(f"[err] 索引 {idx} 不存在或不可达: {e}")
        return

    # 先补 mapping:存量索引缺 Phase B 字段,直接写会被动态映射成 text 致 term 查失效。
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
        print(f"[mapping] 已补 Phase B 字段映射({', '.join(tree_props.keys())})")
    except Exception as e:
        print(f"[mapping] put_mapping 提示(可忽略若字段已存在): {e}")

    # 拉全部叙述文档(narrative 量级中等,一次 size=10000;超则分页,此处保持简单)
    resp = client.search(index=idx, body={"query": {"match_all": {}}, "size": 10000})
    hits = (resp or {}).get("hits", {}).get("hits", []) or []
    print(f"[scan] {idx} 现有文档 {len(hits)} 个")

    # 1) 给存量叙述补 node_id/parent_id/node_type/level/title(部分更新,不动其它字段)
    update_actions = []
    seen_node_ids = set()        # 已有 doc 覆盖的 node_id(用于判断是否需补结构父节点)
    referenced_parents = set()    # 所有被引用的 parent_id
    src_by_node_id = {}           # node_id -> 任一 doc 的 _source(补结构节点时取 metadata/tags/时间)
    for h in hits:
        src = h.get("_source", {}) or {}
        _id = h.get("_id") or ""
        sp = str(src.get("section_path") or "")
        did = str(src.get("doc_id") or "")
        tree = derive_narrative_node(sp, did)
        nid = tree["node_id"]
        pid = tree["parent_id"]
        seen_node_ids.add(nid)
        if pid:
            referenced_parents.add(pid)
        src_by_node_id.setdefault(nid, src)
        patch = {
            "node_id": nid,
            "parent_id": pid,
            "node_type": tree["node_type"],
            "level": tree["level"],
            "title": tree["title"],
        }
        # 已是目标值则跳过(幂等)
        if (str(src.get("node_id") or "") == nid
                and str(src.get("parent_id") or "") == pid
                and str(src.get("node_type") or "") == tree["node_type"]
                and src.get("level") == tree["level"]):
            continue
        update_actions.append({"_op_type": "update", "_index": idx, "_id": _id, "doc": patch})

    # 2) 补建缺失的结构父节点(parent_id 被引用但无对应 doc)。
    #    用 parent_id 自身作 section_path 反推不了完整标题(单段数字父如 "2"),故用 parent_id
    #    去掉 "doc:{did}:narr:" 前缀的剩余作 title/section_path,node_type="chapter",无正文。
    struct_actions = []
    PREFIX = "doc:"
    for pid in sorted(referenced_parents):
        if pid in seen_node_ids:
            continue  # 已有正文 doc,无需补
        # 从 parent_id 解出 doc_id 与原始键
        rest = pid[len(PREFIX):] if pid.startswith(PREFIX) else pid
        # rest 形如 "{did}:narr:{key}"
        did = ""
        key = ""
        if ":narr:" in rest:
            did, key = rest.split(":narr:", 1)
        # 找一个同 doc 的源 doc 取 metadata/tags/时间(若无可留空)
        tmpl = src_by_node_id.get(pid)
        if tmpl is None:
            # 取同 doc_id 任一 doc 作模板
            for nid, s in src_by_node_id.items():
                if nid.startswith(f"doc:{did}:narr:"):
                    tmpl = s
                    break
        struct_actions.append({
            "_op_type": "index", "_index": idx, "_id": pid,
            "_source": {
                "narrative_id": pid, "doc_id": did,
                "section_path": key, "text": "",
                "node_id": pid, "parent_id": "", "node_type": "chapter", "level": 1,
                "title": key,
                "metadata": (tmpl or {}).get("metadata") or {},
                "tags": (tmpl or {}).get("tags") or [],
                "created_at": (tmpl or {}).get("created_at") or "",
                "updated_at": (tmpl or {}).get("updated_at") or "",
            },
        })

    print(f"[plan] 补字段 {len(update_actions)} / 补结构父节点 {len(struct_actions)}")
    total = len(update_actions) + len(struct_actions)
    if total == 0:
        print("[done] 无需回填(已为目标形态)")
        return
    if not apply:
        print("[dry-run] 未写;加 --apply 真写")
        return
    all_actions = update_actions + struct_actions
    success, failed = bulk(client, all_actions, stats_only=True, raise_on_error=False)
    print(f"[apply] 写入成功 {success} / 失败 {failed}")
    try:
        client.indices.refresh(index=idx)
    except Exception as e:
        print(f"[warn] refresh 失败: {e}")
    # 校验
    for nt in ("section", "chapter", "doc"):
        c = client.count(index=idx, body={"query": {"term": {"node_type": nt}}}).get("count", 0)
        print(f"[verify] node_type={nt}: {c}")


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
        print("用法: python backfill_api_narrative_tree.py --domain <code> [--apply]")
        sys.exit(2)
    print(f"=== 回填 api_narrative_store 文档树 domain={domain} apply={apply} ===")
    conf = _bootstrap_conf()
    backfill(conf, domain, apply)


if __name__ == "__main__":
    main()