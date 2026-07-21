# -*- coding: utf-8 -*-
"""KG-lite 图构建器(Phase 9a,零 LLM)。

从各 knowledge_type 的已解析结构化记录里抽 canonical 实体入 kg_node,并用启发式串匹配
建**跨类型**关系入 kg_edge(同类内边现有 recall 已按共享列处理,不建)。

跨类型边规则(边两端为不同 knowledge_type,边在任一端入库时建,与入库顺序无关):
  - testcase verifies rule_chapter/section   :用例名(scenario+test_name)含规则章/节主题
  - testcase invokes interface_msg           :用例 step+expected 含接口 msg_name
  - interface_field maps_to db_field         :规范化 field_name 等值(deterministic)
  - interface_msg applies_to rule_chapter    :接口 business/platform 含规则章主题

边 source='heuristic'(串匹配)除 field 等值为 'deterministic'。边精度在 verify_phase9a
里人审估计,低于阈值则 conf 关 result_enabled 旁路图扩展进最终答案。

调用:入库钩子在 parse 后、upsert 前调 derive_graph(pg, domain, kt, records, doc_id, now_iso)。
records 为各类型解析产出的 dict 列表(明文,obf 在 upsert 内做)。失败非阻塞。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

from commons import logs
from rag.pg_store_service import _hash_id, _extract_terms


# 规则章/节名前缀剥离:取可匹配的主题词("第一章 总则"→"总则")
_CHAPTER_PREFIX = re.compile(r"^第[零一二三四五六七八九十百千0-9]+[章节]\s*")


def _topic(name: str) -> str:
    """剥掉 第X章/第X节 前缀,留主题词。"""
    return _CHAPTER_PREFIX.sub("", (name or "")).strip()


def _norm_code(s: str) -> str:
    """字段名/代码归一:lower + 去非字母数字,供等值匹配。"""
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _matchable(s: str) -> bool:
    """主题词是否值得匹配(≥2 CJK 字符 或 ≥2 字母数字,避免单字噪声)。"""
    s = (s or "").strip()
    if len(s) < 2:
        return False
    return True


def _node_id(domain: str, entity_type: str, entity_id: str) -> str:
    """与 upsert_kg_nodes 主键一致的 node id,供边引用。"""
    return _hash_id(domain, entity_type, entity_id)


# ---------------- 节点抽取(每类型) ----------------

def _nodes_from_rule(items: List[Dict[str, Any]], doc_id: str, now: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for it in items:
        nt = str(it.get("node_type") or "")
        if nt not in ("chapter", "section", "clause"):
            continue
        entity_type = {"chapter": "RULE_CHAPTER", "section": "RULE_SECTION", "clause": "RULE_CLAUSE"}[nt]
        node_id = str(it.get("node_id") or "")
        if not node_id:
            continue
        if nt == "clause":
            name = str(it.get("clause_no") or "")
            aliases = [str(it.get("chapter_path") or ""), str(it.get("chapter") or ""), str(it.get("section") or "")]
        else:
            name = str(it.get("title") or "")
            aliases = [_topic(name)]  # 裸主题词用于跨类型匹配
        out.append({
            "entity_type": entity_type, "entity_id": node_id, "name": name,
            "aliases": [a for a in aliases if a], "source_type": "RULE",
            "source_ref": str(it.get("clause_id") or node_id),  # 章节无 clause_id 时回 node_id
            "doc_id": doc_id, "created_at": now, "updated_at": now,
        })
    return out


def _nodes_from_testcase(rows: List[Dict[str, Any]], doc_id: str, now: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen = set()
    for r in rows:
        case_id = str(r.get("case_id") or "")
        if not case_id or case_id in seen:
            continue
        seen.add(case_id)
        name = str(r.get("test_name") or case_id)
        out.append({
            "entity_type": "TESTCASE", "entity_id": case_id, "name": name,
            "aliases": [str(r.get("scenario") or "")], "source_type": "TESTCASE",
            "source_ref": case_id, "doc_id": doc_id, "created_at": now, "updated_at": now,
        })
    return out


def _nodes_from_api(messages: List[Dict[str, Any]], fields: List[Dict[str, Any]], doc_id: str, now: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen_msg = set()
    for m in messages:
        msg_type = str(m.get("msg_type") or "")
        if not msg_type or msg_type in seen_msg:
            continue
        seen_msg.add(msg_type)
        out.append({
            "entity_type": "INTERFACE_MSG", "entity_id": msg_type, "name": str(m.get("msg_name") or msg_type),
            "aliases": [str(m.get("business") or ""), str(m.get("platform") or "")],
            "source_type": "API", "source_ref": msg_type, "doc_id": doc_id, "created_at": now, "updated_at": now,
        })
    # Phase A:sse 等 API 文档无报文清单表(interface_message 为空),字段行挂在 section
    # heading 下,其 msg_type = section heading(如 "2.9 执行报告消息")。此处从 distinct
    # field.msg_type 合成 INTERFACE_MSG 节点(供 BUSINESS-[:uses]->INTERFACE_MSG 边挂靠),
    # 与 message 行来源去重。source_ref=msg_type,recall_interface 可据此拉同报文全部字段。
    field_msg_ctx: Dict[str, str] = {}   # msg_type -> section_path(作 name 兜底)
    for f in fields:
        msg_type = str(f.get("msg_type") or "")
        if msg_type and msg_type not in seen_msg:
            field_msg_ctx.setdefault(msg_type, str(f.get("section_path") or msg_type))
    for msg_type, ctx in field_msg_ctx.items():
        seen_msg.add(msg_type)
        out.append({
            "entity_type": "INTERFACE_MSG", "entity_id": msg_type, "name": msg_type,
            "aliases": [ctx] if ctx and ctx != msg_type else [],
            "source_type": "API", "source_ref": msg_type, "doc_id": doc_id, "created_at": now, "updated_at": now,
        })
    for f in fields:
        msg_type = str(f.get("msg_type") or "")
        field_tag = str(f.get("field_tag") or "")
        field_name = str(f.get("field_name") or "")
        if not field_name:
            continue
        eid = f"{msg_type}:{field_tag}:{field_name}"
        out.append({
            "entity_type": "INTERFACE_FIELD", "entity_id": eid, "name": field_name,
            "aliases": [field_tag], "source_type": "API",
            "source_ref": msg_type,  # 扩展时落到所属报文
            "doc_id": doc_id, "created_at": now, "updated_at": now,
        })
    return out


def _nodes_from_mapping(db_tables: List[Dict[str, Any]], db_fields: List[Dict[str, Any]], doc_id: str, now: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen_t = set()
    for t in db_tables:
        tn = str(t.get("table_name") or "")
        if not tn or tn in seen_t:
            continue
        seen_t.add(tn)
        out.append({
            "entity_type": "DB_TABLE", "entity_id": tn, "name": str(t.get("cn_name") or tn),
            "aliases": [tn], "source_type": "MAPPING", "source_ref": tn,
            "doc_id": doc_id, "created_at": now, "updated_at": now,
        })
    for f in db_fields:
        tn = str(f.get("table_name") or "")
        fn = str(f.get("field_name") or "")
        if not fn:
            continue
        out.append({
            "entity_type": "DB_FIELD", "entity_id": f"{tn}:{fn}", "name": fn,
            "aliases": [tn], "source_type": "MAPPING", "source_ref": f"{tn}\x1f{fn}",
            "doc_id": doc_id, "created_at": now, "updated_at": now,
        })
    return out


# ---------------- 跨类型边(启发式) ----------------

def _index_by_type(nodes: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    idx: Dict[str, List[Dict[str, Any]]] = {}
    for n in nodes:
        idx.setdefault(n["entity_type"], []).append(n)
    return idx


def _edges_testcase_rule(tc_nodes: List[Dict[str, Any]], rule_nodes: List[Dict[str, Any]],
                         doc_id: str, now: str) -> List[Dict[str, Any]]:
    """testcase verifies rule_chapter/section:用例名含规则章/节主题词。"""
    edges: List[Dict[str, Any]] = []
    rule_targets = [n for n in rule_nodes if n["entity_type"] in ("RULE_CHAPTER", "RULE_SECTION")]
    # 主题词→node id 索引(用 name 与 aliases 里的裸主题)
    topic_index: List[Tuple[str, str]] = []  # (topic, node_id)
    for n in rule_targets:
        cands = [n["name"]] + list(n.get("aliases") or [])
        for c in cands:
            t = _topic(c) or c
            if _matchable(t):
                topic_index.append((t, _node_id_of(n)))
    for tc in tc_nodes:
        text = " ".join([tc["name"]] + list(tc.get("aliases") or []))
        for t, nid in topic_index:
            if t and t in text:
                edges.append(_edge(_node_id_of(tc), nid, "verifies", doc_id, now))
                break  # 一个用例与一章一条边即可
    return edges


def _edges_testcase_interface(tc_nodes: List[Dict[str, Any]], msg_nodes: List[Dict[str, Any]],
                              testcase_records: List[Dict[str, Any]], doc_id: str, now: str) -> List[Dict[str, Any]]:
    """testcase invokes interface_msg:用例 step+expected 含接口 msg_name。"""
    edges: List[Dict[str, Any]] = []
    # 按 case_id 聚合 step+expected 明文(testcase_records 是原始解析行,明文)
    case_text: Dict[str, str] = {}
    for r in testcase_records:
        cid = str(r.get("case_id") or "")
        if not cid:
            continue
        case_text[cid] = (case_text.get(cid, "") + " " + str(r.get("step") or "") + " " + str(r.get("expected") or ""))
    for tc in tc_nodes:
        cid = tc["entity_id"]
        text = case_text.get(cid, "")
        if not text:
            continue
        for m in msg_nodes:
            if m["entity_type"] != "INTERFACE_MSG":
                continue
            mname = m["name"]
            if _matchable(mname) and mname in text:
                edges.append(_edge(_node_id_of(tc), _node_id_of(m), "invokes", doc_id, now))
                break
    return edges


def _edges_interface_db(ifield_nodes: List[Dict[str, Any]], dbfield_nodes: List[Dict[str, Any]],
                        doc_id: str, now: str) -> List[Dict[str, Any]]:
    """interface_field maps_to db_field:规范化 field_name 等值(deterministic)。"""
    edges: List[Dict[str, Any]] = []
    by_norm: Dict[str, str] = {}
    for f in dbfield_nodes:
        n = _norm_code(f["name"])
        if n and n not in by_norm:
            by_norm[n] = _node_id_of(f)
    for f in ifield_nodes:
        n = _norm_code(f["name"])
        if n and n in by_norm:
            edges.append(_edge(_node_id_of(f), by_norm[n], "maps_to", doc_id, now, source="deterministic"))
    return edges


def _edges_interface_rule(msg_nodes: List[Dict[str, Any]], rule_nodes: List[Dict[str, Any]],
                          doc_id: str, now: str) -> List[Dict[str, Any]]:
    """interface_msg applies_to rule_chapter:接口 business/platform 含规则章主题词。"""
    edges: List[Dict[str, Any]] = []
    topics: List[Tuple[str, str]] = []
    for n in rule_nodes:
        if n["entity_type"] != "RULE_CHAPTER":
            continue
        for c in [n["name"]] + list(n.get("aliases") or []):
            t = _topic(c) or c
            if _matchable(t):
                topics.append((t, _node_id_of(n)))
    for m in msg_nodes:
        if m["entity_type"] != "INTERFACE_MSG":
            continue
        biz = " ".join([m["name"]] + list(m.get("aliases") or []))
        for t, nid in topics:
            if t and (t in biz or biz.strip() in t):
                edges.append(_edge(_node_id_of(m), nid, "applies_to", doc_id, now))
                break
    return edges


def _node_id_of(node: Dict[str, Any]) -> str:
    # node dict 在入库前没有 id 字段;按 domain/类型/entity_id 复算。domain 存在外部传,这里用闭包注入更繁,
    # 故 derive_graph 内统一用 _node_id(domain, ...) 构造,边函数收的 node 已带 _nid(见 derive_graph)。
    return node.get("_nid") or node.get("id") or ""


def _edge(src: str, dst: str, rel: str, doc_id: str, now: str, source: str = "heuristic") -> Dict[str, Any]:
    return {"src_node": src, "dst_node": dst, "rel_type": rel, "weight": 1.0,
            "source": source, "doc_id": doc_id, "created_at": now}


# ---------------- 入口 ----------------

def derive_graph(pg, domain: str, kt: str, records, doc_id: str, now_iso: str) -> Tuple[int, int]:
    """构建本批 records 的节点 + 跨类型边并写入 kg_node/kg_edge。返回 (n_nodes, n_edges)。

    records 形态按 kt:
      RULE     : items 列表(含 node_type/clause_no/title/chapter/section/chapter_path/node_id/clause_id)
      TESTCASE : rows(明文 case_id/scenario/test_name/step/expected)
      API      : (messages, fields) 二元组
      MAPPING  : (db_tables, db_fields) 二元组
      QA      : 不处理(9a 无 QA 跨类型边)
    """
    try:
        kt = (kt or "").upper()
        now = now_iso
        # 0) 重灌防 stale:先清本 doc 在 KG 两表的旧节点/边,再重建。
        #    否则内容变更后不再成立的边(如用例改步骤不再引用某报文)会残留累积。
        #    跨 doc 边(doc_id=建边端文档)随该端重灌自然重建;另一端节点删后,
        #    引用它的边在 query_neighbors 的 kg_node JOIN 里被自然丢弃,无脏邻居。
        try:
            pg.delete_kg_by_doc_id(doc_id)
        except Exception as e:
            logs.warn(f"[kg_builder] 清旧 KG 失败(忽略,继续重建) doc={doc_id}: {e}")
        # 1) 抽本批节点
        nodes: List[Dict[str, Any]] = []
        testcase_rows = None
        if kt == "RULE":
            nodes = _nodes_from_rule(records or [], doc_id, now)
        elif kt == "TESTCASE":
            testcase_rows = records or []
            nodes = _nodes_from_testcase(testcase_rows, doc_id, now)
        elif kt == "API":
            messages, fields = records or ([], [])
            nodes = _nodes_from_api(messages, fields, doc_id, now)
        elif kt == "MAPPING":
            db_tables, db_fields = records or ([], [])
            nodes = _nodes_from_mapping(db_tables, db_fields, doc_id, now)
        else:
            return (0, 0)

        if not nodes:
            return (0, 0)
        # 给每个 node 挂上 _nid(边引用用)
        for n in nodes:
            n["_nid"] = _node_id(domain, n["entity_type"], n["entity_id"])
        n_written = pg.upsert_kg_nodes(nodes)

        # 2) 建跨类型边:查存量 partner 节点,启发式匹配
        edges: List[Dict[str, Any]] = []
        if kt in ("TESTCASE", "RULE"):
            rule_nodes = pg.list_kg_nodes("RULE_CHAPTER") + pg.list_kg_nodes("RULE_SECTION")
            if kt == "TESTCASE":
                tc_nodes = [n for n in nodes if n["entity_type"] == "TESTCASE"]
                edges += _edges_testcase_rule(tc_nodes, rule_nodes, doc_id, now)
            else:
                tc_nodes = pg.list_kg_nodes("TESTCASE")
                edges += _edges_testcase_rule(tc_nodes, [n for n in nodes if n["entity_type"] in ("RULE_CHAPTER", "RULE_SECTION")], doc_id, now)
        if kt in ("TESTCASE", "API"):
            msg_nodes = pg.list_kg_nodes("INTERFACE_MSG") if kt == "TESTCASE" else [n for n in nodes if n["entity_type"] == "INTERFACE_MSG"]
            if kt == "TESTCASE":
                tc_nodes = [n for n in nodes if n["entity_type"] == "TESTCASE"]
                edges += _edges_testcase_interface(tc_nodes, msg_nodes, testcase_rows or [], doc_id, now)
            else:
                tc_nodes = pg.list_kg_nodes("TESTCASE")
                edges += _edges_testcase_interface(tc_nodes, [n for n in nodes if n["entity_type"] == "INTERFACE_MSG"], [], doc_id, now)
        if kt in ("API", "MAPPING"):
            if kt == "API":
                ifield = [n for n in nodes if n["entity_type"] == "INTERFACE_FIELD"]
                dbfield = pg.list_kg_nodes("DB_FIELD")
            else:
                ifield = pg.list_kg_nodes("INTERFACE_FIELD")
                dbfield = [n for n in nodes if n["entity_type"] == "DB_FIELD"]
            edges += _edges_interface_db(ifield, dbfield, doc_id, now)
        if kt in ("API", "RULE"):
            if kt == "API":
                msg_nodes = [n for n in nodes if n["entity_type"] == "INTERFACE_MSG"]
                rule_nodes = pg.list_kg_nodes("RULE_CHAPTER")
            else:
                msg_nodes = pg.list_kg_nodes("INTERFACE_MSG")
                rule_nodes = [n for n in nodes if n["entity_type"] == "RULE_CHAPTER"]
            edges += _edges_interface_rule(msg_nodes, rule_nodes, doc_id, now)

        # 去重(同 src/dst/rel)
        seen = set()
        uniq = []
        for e in edges:
            k = (e["src_node"], e["dst_node"], e["rel_type"])
            if k in seen or not e["src_node"] or not e["dst_node"]:
                continue
            seen.add(k)
            uniq.append(e)
        e_written = pg.upsert_kg_edges(uniq) if uniq else 0
        logs.info(f"[kg_builder] kt={kt} domain={domain} doc={doc_id} nodes={n_written} edges={e_written}")
        return (n_written, e_written)
    except Exception as e:
        logs.warn(f"[kg_builder] derive_graph 失败 kt={kt} domain={domain} doc={doc_id}: {e}", e)
        return (0, 0)