# -*- coding: utf-8 -*-
"""业务知识图谱构建器(Phase 9b,入库期 LLM 抽取)。

与 kg_builder(零 LLM、确定性结构实体)平行:本模块在 RULE 文档入库时,用 LLM 从条款正文里
抽取"业务实体 + 业务关系 + 业务覆盖的条款",写入 kg_node/kg_edge 的 BUSINESS 层,供检索期
KG-first 前置相位做更全面的召回。

节点(entity_type="BUSINESS",source_type="BUSINESS"):
  - name        :业务 canonical 名(LLM 给)
  - aliases     :同义词/简称/全称/英文缩写(LLM 给,供 recognize_entities 子串匹配)
  - source_ref  :业务类型/分类串(LLM 给的 category)
  - description :业务说明(LLM 给)
  - entity_id   :规范化业务名(lower+去空白),作跨 doc 合并键

边(rel_type):
  - covers            :BUSINESS -> RULE_CLAUSE/SECTION(本 doc 的条款节点)
  - subtype_of        :BUSINESS -> BUSINESS
  - prerequisite_of   :BUSINESS -> BUSINESS
  - associated_with   :BUSINESS -> BUSINESS
  - supertype_of      :BUSINESS -> BUSINESS
  - tests             :BUSINESS -> TESTCASE(用例入库期 LLM 标注,见 link_testcases_to_businesses)
边 source="llm",doc_id=本 doc(随重灌由 delete_kg_by_doc_id 清后重建)。

【跨域原则】业务↔用例/tests 边只在【同一域】内建立,严禁跨域关联。本模块所有读写均经
域分片 PGStoreService(domain=...),kg_node/kg_edge 表名为 {domain}_kg_node/{domain}_kg_edge,
节点 id = _hash_id(domain, ...) 含域参数,故同名业务在不同域是不同节点,天然不跨域。

调用:ingest_pipeline._ingest_rule 在 derive_graph 之后调
  derive_business_graph(pg, conf, domain, items, doc_id, now_iso)
  link_existing_testcases_to_businesses(pg, conf, domain, now_iso)  # 补存量用例(用例先入库的情形)
ingest_pipeline._ingest_testcase 在 derive_graph 之后调
  link_testcases_to_businesses(pg, conf, domain, rows, doc_id, now_iso)
两种入库顺序都能建 tests 边:用例先入库则规则入库时由 link_existing_testcases_to_businesses
补建;规则先入库则用例入库时由 link_testcases_to_businesses 直接建。
items 为 _ingest_rule 构造的逐条款 dict(明文 text/clause_no/node_id/clause_id/chapter/section)。
失败非阻塞,不影响入库主流程。仅 RULE,全域覆盖。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

from commons import logs
from rag.pg_store_service import _hash_id


# 业务名规范化:lower + 去非字母数字外的空白/标点,作跨 doc 合并键(entity_id)。
# 中文不变(保留以利可读),只去空白与常见分隔符。
_NAME_NORM = re.compile(r"[\s·、,，。/／\\|｜()（）\[\]【】]+")


def _norm_name(name: str) -> str:
    s = _NAME_NORM.sub("", (name or "").strip().lower())
    return s


# case_id 规范化:去首尾空白与常见尾标点(本数据用例 case_id 常带尾冒号"深圳主板A股买入:",
# LLM 回显时常丢掉该冒号)。用于 LLM 返回的 case_id 与本 doc 真实 case_id 容错匹配。
_CASE_ID_TRIM = re.compile(r"[\s:：:、,，.。()（）\[\]【】\"'`]+$")


def _norm_case_id(cid: str) -> str:
    s = str(cid or "").strip()
    while True:
        s2 = _CASE_ID_TRIM.sub("", s)
        if s2 == s:
            return s
        s = s2


def _business_node_id(domain: str, business_name: str) -> str:
    return _hash_id(domain, "BUSINESS", _norm_name(business_name))


# 合法业务间关系
_REL_TYPES = {"subtype_of", "supertype_of", "prerequisite_of", "associated_with"}


def _business_cfg(conf) -> Dict[str, Any]:
    kg = (conf or {}).find_first_value("$.agentic_rag.kg") or {}
    biz = kg.get("business") or {}
    return biz if isinstance(biz, dict) else {}


def _extract_businesses_from_doc(conf, items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """调 LLM 从本 doc 的条款里抽取 businesses/relations/covers。失败返回 {}。

    返回形态:
      {"businesses":[{"name","aliases":[],"category","description"}],
       "relations":[{"src","dst","rel"}],
       "covers":[{"business","clause_no"}]}
    """
    from rag.llm_client import get_chat_openai_with_json_retry
    from langchain_core.messages import SystemMessage, HumanMessage

    biz_cfg = _business_cfg(conf)
    model_key = str(biz_cfg.get("model_config_key") or "llm-model-text-default")
    client = get_chat_openai_with_json_retry(conf, model_config_key=model_key,
                                            request_timeout=300, max_completion_tokens=4000)
    if client is None:
        logs.warn("[kg_business] LLM 客户端构建失败,跳过业务抽取")
        return {}

    # 压条款正文为 clause_no 索引的紧凑文本,供 LLM 引用 clause_no。
    clause_lines: List[str] = []
    total_len = 0
    max_len = 6000  # 控制单次输入(条款多时截断);超长分批见 derive_business_graph
    for it in items:
        cno = str(it.get("clause_no") or "").strip()
        if not cno:
            continue
        chapter_path = str(it.get("chapter_path") or "")
        text = str(it.get("text") or "").strip()
        line = f"[{cno}]({chapter_path}) {text}"
        if total_len + len(line) > max_len:
            # 截断该条正文,保留头部 + 提示
            remain = max(0, max_len - total_len)
            if remain > 40:
                line = line[:remain] + "…(截断)"
                clause_lines.append(line)
                total_len = max_len
            break
        clause_lines.append(line)
        total_len += len(line)
    if not clause_lines:
        return {}
    doc_text = "\n".join(clause_lines)

    guide = (
        "你是业务知识图谱抽取专家。给定一份业务规则文档的条款清单(每条形如 [条款号](章节路径) 正文),"
        "请从中识别文档涉及的【业务实体】、业务之间的【关系】,以及每个业务覆盖了哪些条款。\n\n"
        "抽取要求:\n"
        "1. businesses:文档涉及的业务(如 普通交易、大宗交易、集合竞价、清算、异常交易申报 等)。"
        "每个业务给出:\n"
        "   - name:业务的规范名称(canonical,中文优先);\n"
        "   - aliases:该业务的同义词/简称/全称/英文缩写列表(尽量全,供查询时子串匹配,如 普通交易->['普通','一般交易','normal trade']);\n"
        "   - category:业务类型/分类(如 交易、清算、风控、账户、信息披露);简短;\n"
        "   - description:一句话说明该业务做什么(<=120字)。\n"
        "2. relations:业务之间的关系。每条 {src,dst,rel},rel 取其一:subtype_of(子类型)/"
        "supertype_of(父类型)/prerequisite_of(前置依赖)/associated_with(相关)。src/dst 用 businesses.name。\n"
        "3. covers:每个业务覆盖的条款。每条 {business,clause_no},business 用 businesses.name,clause_no 必须是清单里出现的条款号。\n"
        "4. 只抽文档明确出现的业务与关系,不要编造;name/aliases 不要带条款号或章节号;推理简短。\n\n"
        "严格返回一个 JSON 对象(先一两句简短推理,再给 JSON),结构示例:\n"
        "{\n"
        "  \"businesses\": [{\"name\":\"普通交易\",\"aliases\":[\"一般交易\"],\"category\":\"交易\",\"description\":\"...\"}],\n"
        "  \"relations\": [{\"src\":\"普通交易\",\"dst\":\"集合竞价\",\"rel\":\"associated_with\"}],\n"
        "  \"covers\": [{\"business\":\"普通交易\",\"clause_no\":\"3.1.5\"}]\n"
        "}\n"
        "不得返回其他可解析的 JSON。"
    )
    user = f"条款清单:\n{doc_text}\n\n请抽取并返回上述 JSON。"

    try:
        parsed = client.invoke([SystemMessage(content=guide), HumanMessage(content=user)])
    except Exception as e:
        logs.warn(f"[kg_business] LLM invoke 失败: {e}")
        return {}
    if not isinstance(parsed, dict):
        logs.warn(f"[kg_business] LLM 未返回 JSON 对象,parsed_preview={str(parsed)[:200]}")
        return {}
    return parsed


def derive_business_graph(pg, conf, domain: str, items: List[Dict[str, Any]],
                          doc_id: str, now_iso: str) -> Tuple[int, int]:
    """构建本 doc 的 BUSINESS 节点 + covers/business-business 边并写入 kg_node/kg_edge。

    返回 (n_nodes, n_edges)。守卫:kg.enabled 且 kg.business.extract_enabled。
    非阻塞:全包 try/except。须在 derive_graph 之后调用(derive_graph 已 delete_kg_by_doc_id
    并建好结构实体节点;本函数补 business 层)。
    """
    try:
        if not items:
            return (0, 0)
        biz_cfg = _business_cfg(conf)
        if not biz_cfg.get("extract_enabled", False):
            return (0, 0)

        parsed = _extract_businesses_from_doc(conf, items)
        if not parsed:
            return (0, 0)

        # 本 doc clause_no -> (node_id, clause_id, node_type) 索引(用于 covers 边 dst)
        clause_index: Dict[str, Dict[str, str]] = {}
        section_index: Dict[str, str] = {}  # section node_id(回退用)
        for it in items:
            nt = str(it.get("node_type") or "")
            cno = str(it.get("clause_no") or "").strip()
            nid = str(it.get("node_id") or "")
            if nt == "clause" and cno and nid:
                clause_index[cno] = {"node_id": nid, "clause_id": str(it.get("clause_id") or nid)}
            elif nt == "section" and nid:
                # 章节路径作 covers 回退(section 主题词)
                chapter_path = str(it.get("chapter_path") or "")
                if chapter_path:
                    section_index[chapter_path] = nid

        businesses_raw = parsed.get("businesses") or []
        relations_raw = parsed.get("relations") or []
        covers_raw = parsed.get("covers") or []

        # 1) BUSINESS 节点
        name_to_nodeid: Dict[str, str] = {}
        nodes: List[Dict[str, Any]] = []
        for b in businesses_raw:
            if not isinstance(b, dict):
                continue
            name = str(b.get("name") or "").strip()
            if not name:
                continue
            nid = _business_node_id(domain, name)
            name_to_nodeid[name] = nid
            aliases = [str(a).strip() for a in (b.get("aliases") or []) if str(a).strip()]
            aliases = list(dict.fromkeys(aliases))  # 去重保序
            nodes.append({
                "entity_type": "BUSINESS",
                "entity_id": _norm_name(name),
                "name": name,
                "aliases": aliases,
                "source_type": "BUSINESS",
                "source_ref": str(b.get("category") or ""),
                "description": str(b.get("description") or ""),
                "doc_id": doc_id,
                "created_at": now_iso,
                "updated_at": now_iso,
            })
        if not nodes:
            return (0, 0)
        n_nodes = pg.upsert_kg_nodes(nodes)

        # 2) covers 边:BUSINESS -> 本 doc 的 RULE_CLAUSE/SECTION 节点
        edges: List[Dict[str, Any]] = []
        seen_edge: set = set()
        for c in covers_raw:
            if not isinstance(c, dict):
                continue
            bname = str(c.get("business") or "").strip()
            cno = str(c.get("clause_no") or "").strip()
            src = name_to_nodeid.get(bname)
            if not src or not cno:
                continue
            tgt = clause_index.get(cno)
            if not tgt:
                continue
            dst = _hash_id(domain, "RULE_CLAUSE", tgt["node_id"])
            k = (src, dst, "covers")
            if k in seen_edge:
                continue
            seen_edge.add(k)
            edges.append({"src_node": src, "dst_node": dst, "rel_type": "covers",
                          "weight": 1.0, "source": "llm", "doc_id": doc_id, "created_at": now_iso})

        # 3) business-business 边
        for r in relations_raw:
            if not isinstance(r, dict):
                continue
            s = str(r.get("src") or "").strip()
            d = str(r.get("dst") or "").strip()
            rel = str(r.get("rel") or "").strip()
            if rel not in _REL_TYPES:
                continue
            src = name_to_nodeid.get(s)
            dst = name_to_nodeid.get(d)
            if not src or not dst or src == dst:
                continue
            k = (src, dst, rel)
            if k in seen_edge:
                continue
            seen_edge.add(k)
            edges.append({"src_node": src, "dst_node": dst, "rel_type": rel,
                          "weight": 1.0, "source": "llm", "doc_id": doc_id, "created_at": now_iso})

        n_edges = pg.upsert_kg_edges(edges) if edges else 0

        # 清实体链接缓存,让新 BUSINESS 节点(含新 aliases)立即可识别
        try:
            from rag.kg_entity_linker import invalidate_cache
            invalidate_cache(domain)
        except Exception:
            pass

        logs.info(f"[kg_business] domain={domain} doc={doc_id} "
                  f"businesses={len(nodes)} covers+biz_edges={n_edges}")
        return (n_nodes, n_edges)
    except Exception as e:
        logs.warn(f"[kg_business] derive_business_graph 失败 domain={domain} doc={doc_id}: {e}", e)
        return (0, 0)


# 用例↔业务:testcase 节点 id = _hash_id(domain,"TESTCASE",case_id)(与 kg_builder._nodes_from_testcase 一致)
def _testcase_node_id(domain: str, case_id: str) -> str:
    return _hash_id(domain, "TESTCASE", case_id)


def _load_business_index(pg, domain: str) -> Tuple[Dict[str, str], List[Dict[str, str]]]:
    """加载本域已建 BUSINESS 节点,返回 (norm_name->node_id 映射, 紧凑业务上下文列表)。

    业务上下文供 LLM 挑选用例所属业务:每条 {name, aliases, category, description}。
    无业务节点(规则尚未入库/抽取未开)返回 ({}, [])。
    """
    biz_nodes = pg.list_kg_nodes("BUSINESS") or []
    if not biz_nodes:
        return {}, []
    name_to_nodeid: Dict[str, str] = {}
    ctx: List[Dict[str, str]] = []
    seen_norm: set = set()
    for n in biz_nodes:
        name = str(n.get("name") or "").strip()
        if not name:
            continue
        norm = _norm_name(name)
        if norm in seen_norm:
            continue
        seen_norm.add(norm)
        nid = str(n.get("id") or _business_node_id(domain, name))
        name_to_nodeid[norm] = nid
        aliases = n.get("aliases") or []
        if not isinstance(aliases, list):
            aliases = []
        aliases = [str(a).strip() for a in aliases if str(a).strip()]
        ctx.append({
            "name": name,
            "aliases": aliases,
            "category": str(n.get("source_ref") or ""),
            "description": str(n.get("description") or ""),
        })
    return name_to_nodeid, ctx


def _group_testcase_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把逐步骤 testcase rows 按 case_id 聚合,每用例输出 {case_id, scenario, test_name, steps}。

    steps 为该用例各步骤的 步骤/预期/目的/前提 合并明文(去重保序)。每用例 steps 截断控长
    (per_case_cap),不截断用例总数——用例多时由 _link_testcases_llm 分批调 LLM。返回全量用例
    清单供 LLM 判属业务(保"业务全覆盖")。
    """
    order: List[str] = []
    by_case: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        case_id = str(r.get("case_id") or "").strip()
        if not case_id:
            continue
        if case_id not in by_case:
            by_case[case_id] = {
                "case_id": case_id,
                "scenario": str(r.get("scenario") or ""),
                "test_name": str(r.get("test_name") or ""),
                "steps": [],
            }
            order.append(case_id)
        # 自由文本列在此处已是明文(入库钩子收到的 rows 是 parse 后明文)
        parts = []
        purpose = str(r.get("purpose") or "").strip()
        precondition = str(r.get("precondition") or "").strip()
        step = str(r.get("step") or "").strip()
        expected = str(r.get("expected") or "").strip()
        if purpose:
            parts.append(f"目的:{purpose}")
        if precondition:
            parts.append(f"前提:{precondition}")
        if step:
            parts.append(f"步骤:{step}")
        if expected:
            parts.append(f"预期:{expected}")
        seg = " ".join(parts)
        if seg and seg not in by_case[case_id]["steps"]:
            by_case[case_id]["steps"].append(seg)

    out: List[Dict[str, Any]] = []
    per_case_cap = 240  # 单用例 steps 摘要上限,控单批输入长度
    for cid in order:
        c = by_case[cid]
        steps_txt = " | ".join(c["steps"])
        if len(steps_txt) > per_case_cap:
            steps_txt = steps_txt[:per_case_cap] + "…"
        out.append({"case_id": cid, "scenario": c["scenario"],
                    "test_name": c["test_name"], "steps": steps_txt})
    return out


def _link_testcases_llm(conf, business_ctx: List[Dict[str, str]],
                        testcase_ctx: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """调 LLM 给每个用例打业务标签。返回 [{case_id, business}]。失败返回 []。

    用例多时按 char 预算分批,逐批调 LLM 后合并结果(保"业务全覆盖")。business 用
    businesses.name(canonical);LLM 必须从给定业务清单里选。case_id 原样回传。

    标注口径:只标用例【步骤/预期明确体现】的业务,且优先标【最具体】的那个业务(如步骤写
    "限价委托"标"限价委托",不标其父类"委托"/"证券交易")——父类查询经业务图谱的
    subtype_of 边多跳可达,故不需重复标父类。每用例至多标 2 个最相关业务,避免泛标。
    """
    from rag.llm_client import get_chat_openai_with_json_retry
    from langchain_core.messages import SystemMessage, HumanMessage

    biz_cfg = _business_cfg(conf)
    model_key = str(biz_cfg.get("model_config_key") or "llm-model-text-default")
    client = get_chat_openai_with_json_retry(conf, model_config_key=model_key,
                                            request_timeout=300, max_completion_tokens=4000)
    if client is None:
        logs.warn("[kg_business] LLM 客户端构建失败,跳过用例业务标注")
        return []

    # 紧凑业务清单:name(aliases)[category]:description
    biz_lines = []
    for b in business_ctx:
        al = "/".join(b.get("aliases") or []) if b.get("aliases") else ""
        head = b["name"] + (f"({al})" if al else "") + (f"[{b['category']}]" if b.get("category") else "")
        biz_lines.append(f"- {head}: {b.get('description') or ''}")
    biz_text = "\n".join(biz_lines)

    guide = (
        "你是业务测试用例标注专家。给定一份【业务清单】(业务规范名/别名/分类/说明)和一份【测试用例清单】"
        "(每条形如 case_id=... 场景=... 用例名=... 步骤摘要=...),请判断每个用例测试了哪些业务。\n\n"
        "标注要求(精度优先,严格):\n"
        "1. 只能用【业务清单】里出现的业务规范名(name)作 business;不得编造、不得用别名作 business。\n"
        "2. 只标用例【步骤/预期/前提明确体现】的业务——步骤里出现该业务或其操作,才算测试它。仅场景/用例名"
        "宽泛沾边而步骤未体现的不标。\n"
        "3. 优先标【最具体】的业务,不要标其父类/祖先:如步骤写'限价委托'就标'限价委托',不要另标'委托'"
        "'证券交易';步骤写'集合竞价'就标'集合竞价',不要另标'竞价交易'。父类查询经业务关系图可达,无需重复标。\n"
        "4. 每个用例至多标 2 个最相关业务;没有业务可标的用例不要出现在结果里。\n"
        "5. 不要因为用例都涉及'交易/委托/申报'就给所有用例都标这些通用业务——只有步骤确实专门测试该业务时才标。\n\n"
        "严格返回一个 JSON 对象(先一两句简短推理,再给 JSON),结构示例:\n"
        "{\n"
        "  \"links\": [{\"case_id\":\"深圳主板A股买入:\",\"business\":\"限价委托\"}]\n"
        "}\n"
        "不得返回其他可解析的 JSON。"
    )

    # 按字符预算分批:单批用例清单 ~12000 字符(覆盖典型文档 60-80 用例一批,保证同批一致
    # 判断;超大批次仍自动拆分)。逐批调 LLM 合并 links。
    batch_cap = 12000
    all_links: List[Dict[str, str]] = []
    batch: List[Dict[str, Any]] = []
    batch_len = 0
    flush_idx = 0

    def _flush(batch_items):
        if not batch_items:
            return []
        tc_lines = []
        for t in batch_items:
            tc_lines.append(f"- case_id={t['case_id']} 场景={t['scenario']} 用例名={t['test_name']} 步骤摘要={t['steps']}")
        tc_text = "\n".join(tc_lines)
        user = f"业务清单:\n{biz_text}\n\n用例清单:\n{tc_text}\n\n请标注并返回上述 JSON。"
        try:
            parsed = client.invoke([SystemMessage(content=guide), HumanMessage(content=user)])
        except Exception as e:
            logs.warn(f"[kg_business] 用例标注 LLM invoke 失败 batch#{flush_idx}: {e}")
            return []
        if not isinstance(parsed, dict):
            logs.warn(f"[kg_business] 用例标注 LLM 未返回 JSON 对象 batch#{flush_idx},preview={str(parsed)[:160]}")
            return []
        links = parsed.get("links") or []
        out: List[Dict[str, str]] = []
        if isinstance(links, list):
            for lk in links:
                if not isinstance(lk, dict):
                    continue
                cid = str(lk.get("case_id") or "").strip()
                biz = str(lk.get("business") or "").strip()
                if cid and biz:
                    out.append({"case_id": cid, "business": biz})
        return out

    for t in testcase_ctx:
        line_len = 60 + len(t["case_id"]) + len(t["scenario"]) + len(t["test_name"]) + len(t["steps"])
        if batch and batch_len + line_len > batch_cap:
            all_links.extend(_flush(batch))
            flush_idx += 1
            batch = []
            batch_len = 0
        batch.append(t)
        batch_len += line_len
    if batch:
        all_links.extend(_flush(batch))
        flush_idx += 1
    logs.info(f"[kg_business] 用例标注 LLM 批次数={flush_idx} links={len(all_links)}")
    return all_links


def link_testcases_to_businesses(pg, conf, domain: str, rows: List[Dict[str, Any]],
                                 doc_id: str, now_iso: str) -> int:
    """给本 doc 的用例打业务标签,建 BUSINESS -[:tests]-> TESTCASE 边并写入 kg_edge。

    在 _ingest_rule 之外的 _ingest_testcase 路径,于 derive_graph(TESTCASE) 之后调用
    (TESTCASE 节点已建好)。用 LLM 给每个用例(case_id)挑选其测试的业务,业务须来自本域已建
    的 BUSINESS 节点(规则先入库);无业务节点则跳过(规则尚未入库/抽取未开)。

    边 rel_type="tests",src=BUSINESS 节点 id,dst=TESTCASE 节点 id(=case_id),source="llm",
    doc_id=本 testcase doc(随用例重灌由 delete_kg_by_doc_id 清后重建)。
    非阻塞:全包 try/except,失败仅 logs.warn。返回写入边数。
    """
    try:
        if not rows:
            return 0
        biz_cfg = _business_cfg(conf)
        if not biz_cfg.get("link_testcase_enabled", False):
            return 0
        if not biz_cfg.get("enabled", False):
            return 0

        name_to_nodeid, business_ctx = _load_business_index(pg, domain)
        if not name_to_nodeid:
            logs.info(f"[kg_business] 用例标注跳过:本域无 BUSINESS 节点 domain={domain} doc={doc_id}")
            return 0

        # 本 doc 的 testcase case_id 集合(用于过滤 LLM 只标本 doc 用例;同时防跨 doc 误标)。
        # 用例 case_id 常带尾冒号(如"深圳主板A股买入:"),LLM 回显时可能丢掉,故建 norm->真实cid
        # 容错映射(_norm_case_id 去尾标点),用规范化键匹配,拿回真实 cid 再建边。
        doc_case_ids = {str(r.get("case_id") or "").strip() for r in rows if str(r.get("case_id") or "").strip()}
        case_norm_to_real = {_norm_case_id(cid): cid for cid in doc_case_ids}
        testcase_ctx = _group_testcase_rows(rows)
        if not testcase_ctx:
            return 0

        links = _link_testcases_llm(conf, business_ctx, testcase_ctx)
        if not links:
            logs.info(f"[kg_business] 用例标注无结果 domain={domain} doc={doc_id}")
            return 0

        edges: List[Dict[str, Any]] = []
        seen_edge: set = set()
        for lk in links:
            cid_real = case_norm_to_real.get(_norm_case_id(lk["case_id"]))
            if not cid_real:
                continue  # LLM 回的 case_id 不属本 doc(或丢冒号后也无法对上)
            biz = lk["business"]
            src = name_to_nodeid.get(_norm_name(biz))
            if not src:
                continue  # 业务名不在本域业务清单,丢弃(LLM 偶发用别名/编造);该用例下次仍会被重试
            dst = _testcase_node_id(domain, cid_real)
            if src == dst:
                continue
            k = (src, dst, "tests")
            if k in seen_edge:
                continue
            seen_edge.add(k)
            edges.append({"src_node": src, "dst_node": dst, "rel_type": "tests",
                          "weight": 1.0, "source": "llm", "doc_id": doc_id, "created_at": now_iso})

        n_edges = pg.upsert_kg_edges(edges) if edges else 0

        # 注:未匹配到业务的用例不另打"已扫描"标记。LLM 输出非确定,偶发的业务名 miss(用别名/
        # 近义而非 canonical)若被永久标记为"已处理"会让本可标注的用例永远丢失召回——召回损失
        # 优于重扫成本。故 link_existing_testcases_to_businesses 增量判定只看"有无 tests 边":
        # 已链接的跳过,未链接的(含 LLM 名 miss 与真正无可标业务)重试;规则重灌低频,重扫开销
        # 有界且可接受,且能让 LLM 在后续轮次补标。

        try:
            from rag.kg_entity_linker import invalidate_cache
            invalidate_cache(domain)
        except Exception:
            pass

        logs.info(f"[kg_business] domain={domain} doc={doc_id} "
                  f"testcases={len(testcase_ctx)} links={len(links)} tests_edges={n_edges}")
        return n_edges
    except Exception as e:
        logs.warn(f"[kg_business] link_testcases_to_businesses 失败 domain={domain} doc={doc_id}: {e}", e)
        return 0


def _find_unlinked_testcase_case_ids(pg, domain: str) -> List[str]:
    """返回本域尚无 tests 边的 TESTCASE 节点 case_id 列表(kg_node.source_ref=case_id)。

    一个用例节点若已有任一 tests 边(src 或 dst 端)则视为已链接;否则为待补链接。用于
    "用例先入库、规则后入库"情形:规则入库建好业务后,补建未链接用例的 tests 边。

    不另设"已扫描"标记:LLM 输出非确定,偶发业务名 miss 的用例仍应被后续轮次重试(可能补标),
    故只以"有无 tests 边"判定。已链接用例跳过(避免重复 LLM);未链接的(含 LLM 名 miss 与
    真正无可标业务)重试。规则重灌低频,重扫开销有界可接受。
    """
    if pg._conn is None:
        return []
    try:
        with pg._conn.cursor() as cur:
            cur.execute(
                f"SELECT tn.source_ref FROM {domain}_kg_node tn "
                f"WHERE tn.entity_type = 'TESTCASE' AND NOT EXISTS ("
                f"  SELECT 1 FROM {domain}_kg_edge e "
                f"  WHERE e.rel_type = 'tests' AND (e.src_node = tn.id OR e.dst_node = tn.id)"
                f")"
            )
            return [str(r[0]) for r in cur.fetchall() if r[0]]
    except Exception as e:
        logs.warn(f"[kg_business] 查未链接用例失败 domain={domain}: {e}")
        return []


def link_existing_testcases_to_businesses(pg, conf, domain: str, now_iso: str) -> int:
    """补建本域存量用例的 tests 边(用例先于规则入库的情形)。

    在 _ingest_rule 的 derive_business_graph 之后调用:此时本规则 doc 的业务节点已建好,
    找出本域尚无 tests 边的 TESTCASE 节点(=用例先入库时未被 link_testcases_to_businesses
    标注的用例),按 doc_id 分组逐文档调 link_testcases_to_businesses 补建。增量幂等:已链接
    用例不再重标,故规则多次重灌不会重复 LLM 标注。无业务节点/无待链接用例直接返回 0。

    非阻塞,跨域隔离(同 link_testcases_to_businesses)。返回写入边数。
    """
    try:
        biz_cfg = _business_cfg(conf)
        if not biz_cfg.get("link_testcase_enabled", False):
            return 0
        if not biz_cfg.get("enabled", False):
            return 0
        name_to_nodeid, _ = _load_business_index(pg, domain)
        if not name_to_nodeid:
            return 0  # 本域无业务节点,无可链接
        unlinked = _find_unlinked_testcase_case_ids(pg, domain)
        if not unlinked:
            return 0  # 无用例或已全部链接
        unlinked_set = set(unlinked)

        # 取本域全部用例行(解 obf 自由文本),按 doc_id 分组,只留未链接 case_id
        from rag.obf import decode_or_plain as _dec
        try:
            with pg._conn.cursor() as cur:
                cur.execute(f"SELECT * FROM {domain}_testcase LIMIT 20000")
                cols = [d.name for d in cur.description]
                rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        except Exception as e:
            logs.warn(f"[kg_business] 补链接取用例行失败 domain={domain}: {e}")
            return 0
        for r in rows:
            for c in ("step", "expected", "purpose", "precondition"):
                if c in r:
                    r[c] = _dec(str(r.get(c) or ""))
        by_doc: Dict[str, List[Dict[str, Any]]] = {}
        for r in rows:
            cid = str(r.get("case_id") or "").strip()
            if cid not in unlinked_set:
                continue
            did = str(r.get("doc_id") or "")
            if not did:
                continue
            by_doc.setdefault(did, []).append(r)
        if not by_doc:
            return 0
        total = 0
        for did, drows in by_doc.items():
            total += link_testcases_to_businesses(pg, conf, domain, drows, did, now_iso)
        logs.info(f"[kg_business] 补链接存量用例 domain={domain} "
                  f"unlinked={len(unlinked)} docs={len(by_doc)} edges={total}")
        return total
    except Exception as e:
        logs.warn(f"[kg_business] link_existing_testcases_to_businesses 失败 domain={domain}: {e}", e)
        return 0


# ---------------- 接口↔业务(Phase A) ----------------

# 接口报文节点 id:与 kg_builder._nodes_from_api 一致(entity_id=msg_type)
def _interface_msg_node_id(domain: str, msg_type: str) -> str:
    return _hash_id(domain, "INTERFACE_MSG", msg_type)


def _group_interface_field_rows(fields: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把 interface_field rows 按 msg_type 聚合,每报文输出 {msg_type, desc}。

    desc=章节+字段名样本(控长),供 LLM 判报文所属业务。msg_type 在 sse 形态下是 section
    heading(如 "2.9 执行报告消息");此路径用于 interface_message 为空的域(sse 形态),
    报文节点由 _nodes_from_api 从 field.msg_type 合成,source_ref=section heading。
    """
    by_msg: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for f in fields:
        mt = str(f.get("msg_type") or "").strip()
        if not mt:
            continue
        if mt not in by_msg:
            by_msg[mt] = {"msg_type": mt, "section_path": str(f.get("section_path") or ""),
                          "field_names": []}
            order.append(mt)
        fn = str(f.get("field_name") or "").strip()
        if fn and fn not in by_msg[mt]["field_names"]:
            by_msg[mt]["field_names"].append(fn)
    out: List[Dict[str, Any]] = []
    name_cap = 8
    name_char_cap = 200
    for mt in order:
        d = by_msg[mt]
        d["field_names"] = d["field_names"][:name_cap]
        if sum(len(x) for x in d["field_names"]) > name_char_cap:
            d["field_names"] = d["field_names"][:4]
        fn = ",".join(d["field_names"])
        out.append({"msg_type": mt, "desc": f"章节={d['section_path']} 字段={fn}".strip()})
    return out


def _group_interface_message_rows(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把 interface_message rows 按 msg_type(报文代码)聚合,每报文输出 {msg_type, desc}。

    用于 szse 形态:报文节点由 _nodes_from_api 从 interface_message 行建,source_ref=代码
    (如 "100101")。desc=报文名+业务描述+章节,供 LLM 给业务列空/无匹配的报文补挑业务。
    """
    out: List[Dict[str, Any]] = []
    seen: set = set()
    for m in messages:
        mt = str(m.get("msg_type") or "").strip()
        if not mt or mt in seen:
            continue
        seen.add(mt)
        msg_name = str(m.get("msg_name") or "").strip()
        business = str(m.get("business") or "").strip()
        sp = str(m.get("section_path") or "").strip()
        desc = f"报文名={msg_name} 业务描述={business} 章节={sp}".strip()
        out.append({"msg_type": mt, "desc": desc})
    return out


def _fetch_interface_message_rows(pg, domain: str, doc_id: str) -> List[Dict[str, Any]]:
    """取本 doc 的 interface_message 行(代码/业务/章节),确定性建边与 LLM 兜底共用。"""
    if pg._conn is None:
        return []
    try:
        with pg._conn.cursor() as cur:
            cur.execute(
                f"SELECT msg_type, msg_name, business, section_path "
                f"FROM {domain}_interface_message WHERE doc_id = %s",
                (doc_id,),
            )
            cols = [d.name for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]
    except Exception as e:
        logs.warn(f"[kg_business] 取 interface_message 失败 domain={domain} doc={doc_id}: {e}")
        return []


def _link_interfaces_deterministic(
    name_to_nodeid: Dict[str, str],
    business_ctx: List[Dict[str, str]],
    messages: List[Dict[str, Any]],
    domain: str,
    doc_id: str,
    now_iso: str,
) -> Tuple[List[Dict[str, Any]], set]:
    """确定性建边快路径:interface_message.business 非空且包含某 BUSINESS 规范名(name,不含
    alias)时,直接建 BUSINESS-[:uses]->INTERFACE_MSG(代码)边。source="biz_col" 可审计。

    匹配规则:对每个报文 business 描述,找所有规范名 name 使 _norm_name(name) 是
    _norm_name(business) 的子串。如 "现货...集中竞价交易申报" → 命中 "竞价交易"/"申报"。
    执行报告类(business 无任一规范名子串)与空 business 不在此处理,留给 LLM 兜底。

    返回 (edges, 已处理的 msg_type 集合)。name_to_nodeid 键为 _norm_name(name)。
    """
    # 规范名候选(只用 name,不含 alias,避免 "交易" 等通用 alias 过度连边)
    name_candidates: List[Tuple[str, str]] = []  # (norm_name, node_id)
    for b in business_ctx:
        nm = str(b.get("name") or "").strip()
        if not nm:
            continue
        norm = _norm_name(nm)
        if not norm:
            continue
        nid = name_to_nodeid.get(norm)
        if nid:
            name_candidates.append((norm, nid))

    edges: List[Dict[str, Any]] = []
    seen_edge: set = set()
    handled: set = set()
    for m in messages:
        mt = str(m.get("msg_type") or "").strip()
        biz_col = str(m.get("business") or "").strip()
        if not mt or not biz_col:
            continue
        biz_norm = _norm_name(biz_col)
        if not biz_norm:
            continue
        dst = _interface_msg_node_id(domain, mt)
        matched_any = False
        for norm_name, src in name_candidates:
            if norm_name and norm_name in biz_norm:
                if src == dst:
                    continue
                k = (src, dst, "uses")
                if k in seen_edge:
                    continue
                seen_edge.add(k)
                edges.append({"src_node": src, "dst_node": dst, "rel_type": "uses",
                              "weight": 1.0, "source": "biz_col", "doc_id": doc_id,
                              "created_at": now_iso})
                matched_any = True
        if matched_any:
            handled.add(mt)
    return edges, handled


def _link_interfaces_llm(conf, business_ctx: List[Dict[str, str]],
                         interface_ctx: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """调 LLM 给每个报文挑所属业务。返回 [{msg_type, business}]。失败返回 []。

    business 必须是 businesses.name(canonical);LLM 必须从给定业务清单里选。msg_type 原样回传。
    报文多时按 char 预算分批,逐批调 LLM 后合并。
    """
    from rag.llm_client import get_chat_openai_with_json_retry
    from langchain_core.messages import SystemMessage, HumanMessage

    biz_cfg = _business_cfg(conf)
    model_key = str(biz_cfg.get("model_config_key") or "llm-model-text-default")
    client = get_chat_openai_with_json_retry(conf, model_config_key=model_key,
                                            request_timeout=300, max_completion_tokens=4000)
    if client is None:
        logs.warn("[kg_business] LLM 客户端构建失败,跳过接口业务标注")
        return []

    biz_lines = []
    for b in business_ctx:
        al = "/".join(b.get("aliases") or []) if b.get("aliases") else ""
        head = b["name"] + (f"({al})" if al else "") + (f"[{b['category']}]" if b.get("category") else "")
        biz_lines.append(f"- {head}: {b.get('description') or ''}")
    biz_text = "\n".join(biz_lines)

    guide = (
        "你是证券交易业务与接口关系标注专家。给定一份【业务清单】(业务规范名/别名/分类/说明)和一份"
        "【报文清单】(每条形如 msg_type=... 章节=... 字段=...),请判断每个报文属于哪个业务。\n\n"
        "标注要求(精度优先,严格):\n"
        "1. 只能用【业务清单】里出现的业务规范名(name)作 business;不得编造、不得用别名作 business。\n"
        "2. 只在报文【名称/章节/字段】能明确体现该业务时才标——如报文名含'成交回报'可标成交相关业务,"
        "字段含'委托价格/委托数量'可标委托类业务。仅名称宽泛沾边、字段无体现的不标。\n"
        "3. 优先标【最具体】的业务,不要标其父类:如报文明确是'限价委托'就标'限价委托',不要另标'委托'"
        "'证券交易';父类查询经业务关系图可达,无需重复标。\n"
        "4. 每个报文至多标 2 个最相关业务;没有业务可标的报文不要出现在结果里。\n"
        "5. 不要因为报文都涉及'交易/申报'就给所有报文都标这些通用业务——只有字段确实专门服务该业务时才标。\n\n"
        "严格返回一个 JSON 对象(先一两句简短推理,再给 JSON),结构示例:\n"
        "{\n"
        "  \"links\": [{\"msg_type\":\"2.9 执行报告消息\",\"business\":\"成交回报\"}]\n"
        "}\n"
        "不得返回其他可解析的 JSON。"
    )

    batch_cap = 12000
    all_links: List[Dict[str, str]] = []
    batch: List[Dict[str, Any]] = []
    batch_len = 0
    flush_idx = 0

    def _flush(batch_items):
        if not batch_items:
            return []
        if_lines = []
        for it in batch_items:
            if_lines.append(f"- msg_type={it['msg_type']} {it.get('desc','')}")
        if_text = "\n".join(if_lines)
        user = f"业务清单:\n{biz_text}\n\n报文清单:\n{if_text}\n\n请标注并返回上述 JSON。"
        try:
            parsed = client.invoke([SystemMessage(content=guide), HumanMessage(content=user)])
        except Exception as e:
            logs.warn(f"[kg_business] 接口标注 LLM invoke 失败 batch#{flush_idx}: {e}")
            return []
        if not isinstance(parsed, dict):
            logs.warn(f"[kg_business] 接口标注 LLM 未返回 JSON 对象 batch#{flush_idx},preview={str(parsed)[:160]}")
            return []
        links = parsed.get("links") or []
        out: List[Dict[str, str]] = []
        if isinstance(links, list):
            for lk in links:
                if not isinstance(lk, dict):
                    continue
                mt = str(lk.get("msg_type") or "").strip()
                biz = str(lk.get("business") or "").strip()
                if mt and biz:
                    out.append({"msg_type": mt, "business": biz})
        return out

    for it in interface_ctx:
        line_len = 60 + len(it["msg_type"]) + len(it.get("desc", ""))
        if batch and batch_len + line_len > batch_cap:
            all_links.extend(_flush(batch))
            flush_idx += 1
            batch = []
            batch_len = 0
        batch.append(it)
        batch_len += line_len
    if batch:
        all_links.extend(_flush(batch))
        flush_idx += 1
    logs.info(f"[kg_business] 接口标注 LLM 批次数={flush_idx} links={len(all_links)}")
    return all_links


def link_interfaces_to_businesses(pg, conf, domain: str, messages: List[Dict[str, Any]],
                                  fields: List[Dict[str, Any]],
                                  doc_id: str, now_iso: str) -> int:
    """给本 doc 的报文挑业务,建 BUSINESS -[:uses]-> INTERFACE_MSG 边并写入 kg_edge。

    在 _ingest_structured_pg 的 API 分支,于 derive_graph(API) 之后调用(INTERFACE_MSG 节点
    已由 _nodes_from_api 合成)。两条路径,按数据形态自动选:

    1. 确定性快路径(有 interface_message 行,如 szse):business 列非空且包含某 BUSINESS
       规范名(子串匹配 name,不含 alias)→ 直接建边 source="biz_col"。零 LLM,可审计。
    2. LLM 兜底:对确定性未覆盖的报文(执行报告类/空 business,或无 interface_message 的
       sse 形态)调 LLM 挑业务,source="llm"。

    报文节点标识:有 interface_message 时 source_ref=代码(szse),否则 source_ref=field.msg_type
    即 section heading(sse)。两形态分别用 messages/fields 构建 LLM 上下文,确保 LLM 回的
    msg_type 与节点标识同命名空间。业务须来自本域已建 BUSINESS 节点;无业务节点则跳过
    (留待 link_existing_interfaces_to_businesses)。非阻塞,返回写入边数。
    """
    try:
        if not messages and not fields:
            return 0
        biz_cfg = _business_cfg(conf)
        if not biz_cfg.get("link_interface_enabled", False):
            return 0
        if not biz_cfg.get("enabled", False):
            return 0

        name_to_nodeid, business_ctx = _load_business_index(pg, domain)
        if not name_to_nodeid:
            logs.info(f"[kg_business] 接口标注跳过:本域无 BUSINESS 节点 domain={domain} doc={doc_id}")
            return 0

        # 取本 doc interface_message 行(szse 形态有;sse 形态空)。ingest 侧已传入 messages,
        # 但 link_existing 补链接路径只传 fields,故此处再查一次 PG 兜底,确保两入口都能拿到。
        msg_rows = messages if messages else _fetch_interface_message_rows(pg, domain, doc_id)

        edges: List[Dict[str, Any]] = []
        seen_edge: set = set()
        valid_msg_types: set = set()
        llm_ctx: List[Dict[str, Any]] = []

        if msg_rows:
            # 确定性快路径
            det_edges, handled = _link_interfaces_deterministic(
                name_to_nodeid, business_ctx, msg_rows, domain, doc_id, now_iso)
            for e in det_edges:
                k = (e["src_node"], e["dst_node"], "uses")
                if k not in seen_edge:
                    seen_edge.add(k)
                    edges.append(e)
            valid_msg_types = {str(m.get("msg_type") or "").strip() for m in msg_rows if str(m.get("msg_type") or "").strip()}
            # LLM 兜底:未确定性命中的报文(用 messages 构建上下文,code 命名空间)
            unhandled = [m for m in msg_rows if str(m.get("msg_type") or "").strip() not in handled]
            llm_ctx = _group_interface_message_rows(unhandled)
            if det_edges:
                logs.info(f"[kg_business] domain={domain} doc={doc_id} 确定性 uses 边={len(det_edges)} 已处理报文={len(handled)}")
        else:
            # sse 形态:无 interface_message,报文节点=field.msg_type(section heading)
            valid_msg_types = {str(f.get("msg_type") or "").strip() for f in fields if str(f.get("msg_type") or "").strip()}
            llm_ctx = _group_interface_field_rows(fields)

        # LLM 兜底
        llm_links: List[Dict[str, str]] = []
        if llm_ctx:
            llm_links = _link_interfaces_llm(conf, business_ctx, llm_ctx)
        for lk in llm_links:
            mt = str(lk.get("msg_type") or "").strip()
            if mt not in valid_msg_types:
                continue  # LLM 回的 msg_type 不属本 doc/命名空间不符
            biz = str(lk.get("business") or "").strip()
            src = name_to_nodeid.get(_norm_name(biz))
            if not src:
                continue
            dst = _interface_msg_node_id(domain, mt)
            if src == dst:
                continue
            k = (src, dst, "uses")
            if k in seen_edge:
                continue
            seen_edge.add(k)
            edges.append({"src_node": src, "dst_node": dst, "rel_type": "uses",
                          "weight": 1.0, "source": "llm", "doc_id": doc_id, "created_at": now_iso})

        n_edges = pg.upsert_kg_edges(edges) if edges else 0
        try:
            from rag.kg_entity_linker import invalidate_cache
            invalidate_cache(domain)
        except Exception:
            pass
        det_n = sum(1 for e in edges if e.get("source") == "biz_col")
        llm_n = len(edges) - det_n
        logs.info(f"[kg_business] domain={domain} doc={doc_id} "
                  f"messages={len(msg_rows)} fields={len(fields)} "
                  f"uses_edges={n_edges} (biz_col={det_n} llm={llm_n})")
        return n_edges
    except Exception as e:
        logs.warn(f"[kg_business] link_interfaces_to_businesses 失败 domain={domain} doc={doc_id}: {e}", e)
        return 0


def _find_unlinked_interface_msg_types(pg, domain: str) -> List[str]:
    """返回本域尚无 uses 边的 INTERFACE_MSG 节点 msg_type 列表(kg_node.source_ref=msg_type)。

    一个报文节点若已有任一 uses 边(dst 端)则视为已链接;否则为待补链接。用于
    "API 先入库、规则后入库"情形:规则入库建好业务后,补建未链接报文的 uses 边。
    """
    if pg._conn is None:
        return []
    try:
        with pg._conn.cursor() as cur:
            cur.execute(
                f"SELECT tn.source_ref FROM {domain}_kg_node tn "
                f"WHERE tn.entity_type = 'INTERFACE_MSG' AND NOT EXISTS ("
                f"  SELECT 1 FROM {domain}_kg_edge e "
                f"  WHERE e.rel_type = 'uses' AND e.dst_node = tn.id"
                f")"
            )
            return [str(r[0]) for r in cur.fetchall() if r[0]]
    except Exception as e:
        logs.warn(f"[kg_business] 查未链接报文失败 domain={domain}: {e}")
        return []


def link_existing_interfaces_to_businesses(pg, conf, domain: str, now_iso: str) -> int:
    """补建本域存量报文的 uses 边(API 先于规则入库的情形)。

    在 _ingest_rule 的 link_existing_testcases_to_businesses 之后调用:此时本规则 doc 的业务
    节点已建好,找出本域尚无 uses 边的 INTERFACE_MSG 节点(=API 先入库时未被标注的报文),
    按 doc_id 分组逐文档调 link_interfaces_to_businesses 补建。增量幂等:已链接报文不再重标。

    非阻塞,跨域隔离。返回写入边数。
    """
    try:
        biz_cfg = _business_cfg(conf)
        if not biz_cfg.get("link_interface_enabled", False):
            return 0
        if not biz_cfg.get("enabled", False):
            return 0
        name_to_nodeid, _ = _load_business_index(pg, domain)
        if not name_to_nodeid:
            return 0
        unlinked = _find_unlinked_interface_msg_types(pg, domain)
        if not unlinked:
            return 0
        unlinked_set = set(unlinked)

        # 双表取数:interface_message(代码命名空间,szse)+ interface_field(section heading 命名空间,sse)。
        # 两表 msg_type 不相交(szse),分别按 doc_id 分组,只留未链接 msg_type;某 doc 可能两表都有。
        msg_by_doc: Dict[str, List[Dict[str, Any]]] = {}
        try:
            with pg._conn.cursor() as cur:
                cur.execute(f"SELECT * FROM {domain}_interface_message LIMIT 50000")
                cols = [d.name for d in cur.description]
                rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        except Exception as e:
            logs.warn(f"[kg_business] 补链接取 interface_message 行失败 domain={domain}: {e}")
            rows = []
        for r in rows:
            mt = str(r.get("msg_type") or "").strip()
            if mt not in unlinked_set:
                continue
            did = str(r.get("doc_id") or "")
            if not did:
                continue
            msg_by_doc.setdefault(did, []).append(r)

        field_by_doc: Dict[str, List[Dict[str, Any]]] = {}
        try:
            with pg._conn.cursor() as cur:
                cur.execute(f"SELECT * FROM {domain}_interface_field LIMIT 50000")
                cols = [d.name for d in cur.description]
                frows = [dict(zip(cols, r)) for r in cur.fetchall()]
        except Exception as e:
            logs.warn(f"[kg_business] 补链接取接口字段行失败 domain={domain}: {e}")
            frows = []
        for r in frows:
            mt = str(r.get("msg_type") or "").strip()
            if mt not in unlinked_set:
                continue
            did = str(r.get("doc_id") or "")
            if not did:
                continue
            field_by_doc.setdefault(did, []).append(r)

        all_docs = set(msg_by_doc) | set(field_by_doc)
        if not all_docs:
            return 0
        total = 0
        for did in all_docs:
            total += link_interfaces_to_businesses(
                pg, conf, domain, msg_by_doc.get(did, []), field_by_doc.get(did, []), did, now_iso)
        logs.info(f"[kg_business] 补链接存量接口 domain={domain} "
                  f"unlinked={len(unlinked)} docs={len(all_docs)} "
                  f"(msg_docs={len(msg_by_doc)} field_docs={len(field_by_doc)}) edges={total}")
        return total
    except Exception as e:
        logs.warn(f"[kg_business] link_existing_interfaces_to_businesses 失败 domain={domain}: {e}", e)
        return 0