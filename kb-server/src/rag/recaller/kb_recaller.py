# -*- coding: utf-8 -*-
"""
KB recaller: recall QA pairs from a provided retriever, deduplicate and merge results.

Usage:
    from services.node_adapters.rule_utils.kb_recaller import KBRecaller
    recaller = KBRecaller(conf)
    # Call with questions directly
    results = recaller.recall_by_questions(["问题1", "问题2"])

The implementation uses SearchPipeline to retrieve candidate items and deduplicates them.
"""
import re
import json
from typing import List, Optional, Callable, Any, Dict
from concurrent.futures import ThreadPoolExecutor, as_completed

from commons.confs import Configer
from commons import logs
from rag.search import SearchPipeline
from rag.search.models import SearchRequest, Thresholds, Filters, VectorScoreWeights
from .loop_types import RetrievalHints


class KBRecaller:
    def __init__(self, conf: Optional[Configer] = None):
        self._conf = conf or Configer()

    def make_http_retriever(
        self,
        domain: str,
        level: str,
        mode: str = "direct",
        top_k: int = 12,
        threshold: float = 0.6,
        filters: Optional[Filters] = None,
    ) -> Callable[[str], List[Dict[str, Any]]]:
        """
        返回一个 retriever 函数，该函数接受一个 query(str) 并直接调用 SearchPipeline（代替 HTTP 远程调用）。
        返回值为检索结果的候选条目列表。任何错误情况下返回空列表。
        使用示例：
            retriever = kb_recaller.make_http_retriever()
            hits = retriever("问题文本")
        """
        conf = self._conf or Configer()
        pipeline = SearchPipeline(conf)
        flt = filters or Filters()
        
        def retriever(query: str) -> List[Dict[str, Any]]:
            try:
                req_obj = SearchRequest(
                    query=query,
                    mode=mode,  # type: ignore
                    domain=domain,
                    level=level,  # type: ignore
                    vector_score_weights=VectorScoreWeights(qa_weights=(0.5, 0.5)),
                    top_k=top_k,
                    thresholds=Thresholds(min_score=threshold),
                    rerank=False,
                    filters=flt,
                    K=50,
                    M=5,
                    N=2,
                )
                resp = pipeline.run(req_obj)
                # Extract results from response object
                if resp and hasattr(resp, 'to_dict'):
                    resp_dict = resp.to_dict()
                    if isinstance(resp_dict, dict):
                        if "results" in resp_dict and isinstance(resp_dict["results"], list):
                            return resp_dict["results"]
                        elif "chunk_results" in resp_dict and isinstance(resp_dict["chunk_results"], list):
                            return resp_dict["chunk_results"]
                        elif "segment_results" in resp_dict and isinstance(resp_dict["segment_results"], list):
                            return resp_dict["segment_results"]
                return []
            except Exception as e:
                try:
                    logs.exception(f"Direct retriever 调用失败 query_preview={str(query)[:200]} error={e}", e)
                except Exception:
                    pass
                return []
        return retriever

    def recall_by_questions(
        self,
        questions: List[str],
        domain: str,
        level: str,
        mode: str = "direct",
        top_k: int = 12,
        threshold: float = 0.6,
        filters: Optional[Filters] = None,
        max_workers: int = 5,
    ) -> List[Dict[str, Any]]:
        """
        根据问题列表进行召回，执行去重和合并。使用线程池并行处理多个问题。

        参数说明：
          - questions: 检索问题列表
          - domain: 知识库域名
          - level: 检索级别
          - mode: 检索模式（默认 "direct"）
          - top_k: 每个问题返回的候选数量（默认 12）
          - threshold: 相似度阈值（默认 0.6）
          - filters: 检索过滤条件（可选）
          - max_workers: 线程池最大工作线程数（默认 5）

        返回：
          - 去重后的结果列表，每项包含 {"title": "...", "content": "..."}
        """
        if not questions:
            return []
        # Phase 5:去向量后,Milvus 向量召回通道下线。本方法保留签名兼容调用方,内部委托
        # recall_by_es(ES BM25 + cross-encoder rerank,查询时编码不落库),返回同形 dict。
        # mode/threshold 保留参数兼容但忽略;下方原始向量检索实现已停用。
        return self.recall_by_es(
            questions=questions,
            domain=domain,
            level=level,
            es_top_k=top_k,
            filters=filters,
            max_workers=max_workers,
            rerank=True,
        )

        # ---- 以下为原 Milvus 向量召回实现,Phase 5 已停用(保留作 dead code 备查) ----
        # 创建 retriever
        retriever = self.make_http_retriever(
            domain=domain,
            level=level,
            mode=mode,
            top_k=top_k,
            threshold=threshold,
            filters=filters,
        )

        # 使用线程池并行执行检索
        all_hits: List[tuple[str, List[Dict[str, Any]]]] = []
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_question = {executor.submit(retriever, q): q for q in questions}
            
            for future in as_completed(future_to_question):
                q = future_to_question[future]
                try:
                    hits = future.result() or []
                    all_hits.append((q, hits))
                except Exception as e:
                    logs.warn(f"调用 retriever 失败 question={q}：{e}")
                    continue

        # 去重和合并结果
        merged: List[Dict[str, Any]] = []
        seen_contents = set()
        seen_titles = set()

        for q, hits in all_hits:
            for it in hits:
                item_id = None
                title = ""
                content = ""
                filename = ""

                if isinstance(it, dict):
                    # only extract id and content; prefer id for dedupe
                    item_id = it.get("id") or it.get("doc_id") or it.get("request_id")
                    raw = (it.get("content") or "").strip()
                    # If raw contains "Q: ... A: ..." style, split Q -> title, A -> content
                    m = re.search(r"Q[:：]\s*(.*?)\s*A[:：]\s*(.*)", raw, flags=re.S | re.I)
                    if m:
                        title = m.group(1).strip()
                        content = m.group(2).strip()
                    else:
                        # try common keys
                        content = (it.get("content") or it.get("answer") or it.get("text") or "").strip()
                        title = title or (it.get("summary") or it.get("question") or "")
                    # 保留来源文件名，供下游装配按文件归组（避免回退到 doc_id）
                    md = it.get("metadata")
                    if isinstance(md, dict):
                        filename = str(md.get("filename", "") or "").strip()
                    else:
                        filename = ""
                else:
                    logs.error("must be dict")

                if not content:
                    continue

                # dedupe using id when available, otherwise use normalized content
                dedupe_key = item_id if item_id else re.sub(r"\s+", " ", content).strip().lower()
                if dedupe_key in seen_contents:
                    continue
                seen_contents.add(dedupe_key)
 
                # if not title:
                #     first_line = content.splitlines()[0] if content.splitlines() else content
                #     title = first_line[:80].strip()
 
                norm_t = re.sub(r"\s+", " ", title).strip()
                if norm_t:
                    if norm_t in seen_titles:
                        logs.info(f"重复标题 title={norm_t}")
                        continue
                    seen_titles.add(norm_t)
 
                merged.append({"id": item_id, "title": title, "content": content, "filename": filename, "rank": len(merged)})
 
        try:
            def _id_sort_key(x):
                idv = str(x.get("id", "") or "")
                parts = idv.split(":")
                key_parts = []
                for p in parts:
                    if re.fullmatch(r"\d+", p):
                        key_parts.append((0, int(p)))
                    else:
                        key_parts.append((1, p))
                return tuple(key_parts)
            merged.sort(key=_id_sort_key)
        except Exception:
            merged.sort(key=lambda x: str(x.get("id", "")))
        # for m in merged:
        #     m.pop("id", None)
 
        return merged

    def recall_by_es(
        self,
        questions: List[str],
        domain: str,
        level: str,
        es_top_k: int = 10,
        filters: Optional[Filters] = None,
        max_workers: int = 5,
        rerank: bool = True,
    ) -> List[Dict[str, Any]]:
        """
        使用 ES 执行检索并返回结果。使用线程池并行处理多个问题。

        参数:
          - questions: 检索问题列表
          - domain: 知识库域名
          - level: 检索级别
          - es_top_k: ES 检索每个问题返回的候选数量
          - filters: 检索过滤条件
          - max_workers: 线程池最大工作线程数（默认 5）
          - rerank: Phase 5 起默认启用 cross-encoder 重排(查询时编码,不落库)。
            由 ESDirectExecutor 内部 RerankService 对 ES BM25 候选做 cross-encoder 重排;
            无 $.reranker 配置时 RerankService.enabled()=False → rerank 透传,降级纯 BM25,
            零配置不阻断。调用方可显式 rerank=False 跳过(如 orchestrator.rerank_enabled 关闭)。

        返回:
          - 去重后的ES检索结果列表
        """
        # Initialize ES executor
        es_executor = None
        try:
            from rag.search.es_direct_executor import ESDirectExecutor
            es_executor = ESDirectExecutor(self._conf) if self._conf else None
        except Exception as e:
            logs.warn(f"ES direct executor 初始化失败：{e}")
        
        es_results: List[Dict[str, Any]] = []
        if not es_executor:
            logs.warn("ES executor not available, skipping ES recall")
            return es_results

        if not questions:
            return es_results

        def _execute_single_query(q: str) -> List[Dict[str, Any]]:
            """执行单个查询"""
            if not q or not q.strip():
                return []
            
            try:
                # 根据 level 调用对应的 ES 检索方法
                if level == "chunk":
                    response = es_executor.execChunk(
                        query=q,
                        domain=domain,
                        top_k=es_top_k,
                        filters=filters,
                        rerank=rerank,
                    )
                elif level == "segment":
                    response = es_executor.execSegment(
                        query=q,
                        domain=domain,
                        top_k=es_top_k,
                        filters=filters,
                        rerank=rerank,
                    )
                elif level == "qa":
                    response = es_executor.execQA(
                        query=q,
                        domain=domain,
                        top_k=es_top_k,
                        filters=filters,
                        rerank=rerank,
                    )
                else:
                    logs.warn(f"unsupported level={level}")
                    return []

                # 转换 ES 结果为统一格式（与 recall_by_questions 返回格式一致）
                results = []
                if response and response.results:
                    for item in response.results:
                        item_id = getattr(item, "id", None)
                        if not item_id:
                            continue

                        # 转换为字典格式
                        item_dict = {
                            "id": item_id,
                            "title": "",
                            "content": "",
                            "filename": "",
                            # Phase 5:ES BM25 分数(或 cross-encoder rerank 后的 similarity)透传,
                            # 供下游全局合并排序。去向量后召回全走 ES,分数必须带出否则恒 0。
                            "score": float(getattr(item, "score", 0.0) or 0.0),
                        }
                        # 保留来源文件名，供下游装配按文件归组（避免回退到 doc_id）
                        md = getattr(item, "metadata", None)
                        if isinstance(md, dict):
                            item_dict["filename"] = str(md.get("filename", "") or "").strip()

                        # 根据 level 提取内容
                        # 注意：response.results 元素为 SearchItem（chunk/segment）或 QAItem（qa），
                        # 文本字段名分别为 content/summary 与 question/answer——并非 VectorHit.data.text，
                        # 取错属性会得到空串，下游 dedup `if not content: continue` 会把全部命中丢弃，
                        # 导致 agentic 关键词通道恒为 0（仅向量兜底勉强召回）。
                        if level == "qa":
                            question = getattr(item, "question", "")
                            answer = getattr(item, "answer", "")
                            item_dict["title"] = question
                            item_dict["content"] = answer
                        else:
                            # chunk/segment：SearchItem.content 为主文本，summary 为标题
                            content = getattr(item, "content", "")
                            summary = getattr(item, "summary", "")
                            item_dict["title"] = summary if summary else ""
                            item_dict["content"] = content

                        results.append(item_dict)
                return results

            except Exception as e:
                logs.exception(f"ES query failed for question={q}: {e}", e)
                return []

        try:
            logs.info(f"calling ES executor domain={domain} level={level}")
            
            # 使用线程池并行执行检索
            all_results: List[List[Dict[str, Any]]] = []
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                future_to_question = {executor.submit(_execute_single_query, q): q for q in questions}
                
                for future in as_completed(future_to_question):
                    q = future_to_question[future]
                    try:
                        results = future.result() or []
                        if results:
                            all_results.append(results)
                    except Exception as e:
                        logs.warn(f"ES query failed for question={q}: {e}")
                        continue

            # 去重合并结果
            seen_ids = set()
            seen_contents = set()
            seen_titles = set()
            
            for results in all_results:
                for item_dict in results:
                    item_id = item_dict.get("id")
                    if item_id and item_id in seen_ids:
                        continue
                    if item_id:
                        seen_ids.add(item_id)

                    title = item_dict.get("title", "")
                    content = item_dict.get("content", "")
                    
                    if not content:
                        continue

                    # dedupe using id when available, otherwise use normalized content
                    dedupe_key = item_id if item_id else re.sub(r"\s+", " ", content).strip().lower()
                    if dedupe_key in seen_contents:
                        continue
                    seen_contents.add(dedupe_key)

                    norm_t = re.sub(r"\s+", " ", title).strip()
                    if norm_t:
                        if norm_t in seen_titles:
                            logs.info(f"重复标题 title={norm_t}")
                            continue
                        seen_titles.add(norm_t)

                    es_results.append({"id": item_dict.get("id"), "title": item_dict.get("title"), "content": item_dict.get("content"), "score": float(item_dict.get("score", 0.0) or 0.0), "rank": len(es_results)})

            logs.info(f"ES results count={len(es_results)}")

        except Exception as e:
            logs.exception(f"ES recall failed: {e}", e)

        return es_results

    # ---------------- Phase 3:RULE 专用召回 ----------------

    # 条款号直达:抽 query 里的十进制条款编号(1.1 / 2.1.1 / 3.1.5)
    _RULE_CLAUSE_NUM = re.compile(r"\d+(?:\.\d+){1,3}")

    def recall_rule(
        self,
        questions: List[str],
        domain: str,
        top_k: int = 20,
        filters: Optional[Filters] = None,
        max_workers: int = 5,
        hints: Optional[RetrievalHints] = None,
    ) -> List[Dict[str, Any]]:
        """RULE 召回:条款号直达(term on clause_no)+ 章内 BM25(multi_match on text)。

        直接查 {domain}_rule_store,绕过 _parse_hits/SearchItem(那是 chunk/segment/qa
        专用,level=rule 无分支)。返回 dict 列表,每项带 clause_no/chapter_path/source_type,
        供编排器装配与 citation 透传。

        - clause_no 明文 keyword,term 精确命中,无需 obf 改写。
        - text 走 obf_analyzer,自由文本查询经 _obf_q 改写后方能命中倒排。
        - hints.chapter_expand(阶段 C):补召同章兄弟条款(term on chapter_path,明文 keyword)。
        """
        if not questions:
            return []

        try:
            from rag.search.es_search_service import ESSearchService
            from rag.obf import query_or_plain as _obf_q
        except Exception as e:
            logs.warn(f"recall_rule: 依赖初始化失败: {e}")
            return []

        try:
            ess = ESSearchService(self._conf, domain)
        except Exception as e:
            logs.warn(f"recall_rule: ESSearchService 初始化失败 domain={domain}: {e}")
            return []

        index_name = f"{domain}_rule_store"
        # filters 来自 Filters 对象;RULE 直达/BM25 均为查询型,过滤型 filters 暂不强制
        # (如需可在 must 上叠加;当前 Filters 主要服务于 chunk/segment 路径)。

        def _execute_single(q: str) -> List[Dict[str, Any]]:
            q = (q or "").strip()
            if not q:
                return []
            try:
                m = self._RULE_CLAUSE_NUM.search(q)
                if m:
                    # 条款号直达:term 精确查 clause_no(明文 keyword)
                    clause_no = m.group(0)
                    body = {"query": {"term": {"clause_no": clause_no}}, "size": int(top_k)}
                    resp = ess.client.search(index=index_name, body=body)
                else:
                    # 章内 BM25:multi_match on text(经 obf 改写)
                    oq = _obf_q(q)
                    body = {
                        "query": {"multi_match": {"query": oq, "fields": ["text"], "type": "best_fields", "operator": "or"}},
                        "size": int(top_k),
                    }
                    resp = ess.client.search(index=index_name, body=body)
                hits = (resp or {}).get("hits", {}).get("hits", []) or []
                out: List[Dict[str, Any]] = []
                for h in hits:
                    src = h.get("_source", {}) or {}
                    clause_id = str(src.get("clause_id") or h.get("_id") or "")
                    clause_no = str(src.get("clause_no") or "")
                    chapter_path = str(src.get("chapter_path") or "")
                    # text 是混淆体,需解混淆还原明文
                    try:
                        from rag.obf import decode_or_plain as _obf_dec
                        text_plain = _obf_dec(str(src.get("text") or ""))
                    except Exception:
                        text_plain = str(src.get("text") or "")
                    md = src.get("metadata") or {}
                    if isinstance(md, str):
                        try:
                            import json as _json
                            md = _json.loads(md)
                        except Exception:
                            md = {}
                    filename = ""
                    if isinstance(md, dict):
                        filename = str(md.get("filename") or "")
                    out.append({
                        "id": clause_id,
                        "title": chapter_path or clause_no,
                        "content": text_plain,
                        "filename": filename,
                        "clause_no": clause_no,
                        "chapter_path": chapter_path,
                        "source_type": "RULE",
                        # Phase 8:透传文档树字段,供 Navigator 按 parent_id 拉兄弟。
                        "node_id": str(src.get("node_id") or clause_id),
                        "parent_id": str(src.get("parent_id") or ""),
                        "node_type": str(src.get("node_type") or "clause"),
                        "level": src.get("level"),
                        # Phase 5:透传 ES _score(term 直达≈1.0,章内 BM25 为实际分),
                        # 供 /answer citations 排序。RULE 不走 cross-encoder rerank。
                        "score": float(h.get("_score") or 0.0),
                        "rank": len(out),
                    })
                return out
            except Exception as e:
                logs.warn(f"recall_rule: query={q!r} failed: {e}")
                return []

        try:
            all_results: List[List[Dict[str, Any]]] = []
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                fut_to_q = {executor.submit(_execute_single, q): q for q in questions}
                for fut in as_completed(fut_to_q):
                    q = fut_to_q[fut]
                    try:
                        r = fut.result() or []
                        if r:
                            all_results.append(r)
                    except Exception as e:
                        logs.warn(f"recall_rule: future failed q={q}: {e}")

            # 去重合并(按 id)
            seen = set()
            merged: List[Dict[str, Any]] = []
            rank = 0
            for results in all_results:
                for it in results:
                    iid = it.get("id")
                    if iid and iid in seen:
                        continue
                    if iid:
                        seen.add(iid)
                    it["rank"] = rank
                    rank += 1
                    merged.append(it)
            logs.info(f"recall_rule: domain={domain} queries={len(questions)} merged={len(merged)}")

            # 阶段 C:章节扩展(Phase 8 重写)——按 parent_id 确定性图遍历拉兄弟条款。
            # 旧行为是对 chapter_path 字符串做 term 精确等值(只有完全相等才命中,
            # 取不到真正的父/兄弟)。新行为:对 BM25 命中的 top 条款,按其 parent_id
            # 拉同父兄弟条款(含父章/父节下属全部条),补全章节上下文。零 LLM、零向量。
            # 旧数据(无 parent_id 字段)自然降级跳过,不报错。
            if hints and hints.chapter_expand:
                try:
                    from rag.obf import decode_or_plain as _obf_dec2
                    seen = {it.get("id") for it in merged if it.get("id")}
                    # 只对已有 parent_id 的命中条款展开(未回填的旧数据跳过)
                    expand_seeds = [
                        it for it in merged
                        if it.get("parent_id") and it.get("node_type") in (None, "clause")
                    ]
                    # cap 种子数,避免命中很多时遍历爆炸
                    expand_seeds = expand_seeds[: int(top_k)]
                    distinct_parents = []
                    _seen_p = set()
                    for it in expand_seeds:
                        pid = it.get("parent_id")
                        if pid and pid not in _seen_p:
                            _seen_p.add(pid)
                            distinct_parents.append(pid)
                    added = 0
                    for pid in distinct_parents:
                        # 拉同父兄弟(含自身);size 给足以覆盖一节/一章的条款
                        body = {"query": {"term": {"parent_id": pid}}, "size": int(top_k) * 2}
                        resp = ess.client.search(index=index_name, body=body)
                        hits = (resp or {}).get("hits", {}).get("hits", []) or []
                        for h in hits:
                            src = h.get("_source", {}) or {}
                            if str(src.get("node_type") or "clause") != "clause":
                                continue  # 只补条款兄弟,章/节节点无正文不入证据
                            clause_id = str(src.get("clause_id") or h.get("_id") or "")
                            if clause_id and clause_id in seen:
                                continue
                            text_plain = _obf_dec2(str(src.get("text") or ""))
                            merged.append({
                                "id": clause_id,
                                "title": str(src.get("chapter_path") or src.get("clause_no") or ""),
                                "content": text_plain,
                                "filename": "",
                                "clause_no": str(src.get("clause_no") or ""),
                                "chapter_path": str(src.get("chapter_path") or ""),
                                "source_type": "RULE",
                                "node_id": str(src.get("node_id") or clause_id),
                                "parent_id": str(src.get("parent_id") or ""),
                                "node_type": "clause",
                                "level": src.get("level"),
                                # 上下文补全条:给一个低分,排序靠后但不丢
                                "score": 0.1,
                                "rank": len(merged),
                            })
                            if clause_id:
                                seen.add(clause_id)
                            added += 1
                    logs.info(
                        f"recall_rule: chapter_expand seeds={len(expand_seeds)} "
                        f"parents={len(distinct_parents)} added={added}"
                    )
                except Exception as e:
                    logs.warn(f"recall_rule: chapter_expand(parent_id 遍历)失败: {e}")

            return merged
        except Exception as e:
            logs.exception(f"recall_rule failed: {e}", e)
            return []

    def fetch_rule_clauses_by_ids(
        self,
        domain: str,
        clause_ids: List[str],
        top_k: int = 50,
        score: float = 2.0,
    ) -> List[Dict[str, Any]]:
        """按 clause_id 批量取 {domain}_rule_store 条款,返回与 recall_rule 同形态 dict 列表。

        供业务图谱 KG-first 前置相位:图遍历拿到业务覆盖的 clause_id(=kg_node.source_ref for
        RULE_CLAUSE),批量回取条款正文(解 obf)。返回 dict 形态与 recall_rule 一致
        (id/title/content/filename/clause_no/chapter_path/source_type/node_id/parent_id/
        node_type/level/score/rank),source_type="RULE"。score 由调用方给(KG-first 用高分
        优先)。clause_ids 为空或 ES 不可用返回 []。
        """
        clause_ids = [str(c).strip() for c in (clause_ids or []) if str(c).strip()]
        if not clause_ids:
            return []
        try:
            from rag.search.es_search_service import ESSearchService
            from rag.obf import decode_or_plain as _obf_dec
        except Exception as e:
            logs.warn(f"fetch_rule_clauses_by_ids: 依赖初始化失败: {e}")
            return []
        try:
            ess = ESSearchService(self._conf, domain)
        except Exception as e:
            logs.warn(f"fetch_rule_clauses_by_ids: ESSearchService 初始化失败 domain={domain}: {e}")
            return []
        index_name = f"{domain}_rule_store"
        try:
            body = {"query": {"terms": {"clause_id": clause_ids[: int(top_k)]}}, "size": int(top_k)}
            resp = ess.client.search(index=index_name, body=body)
            hits = (resp or {}).get("hits", {}).get("hits", []) or []
            out: List[Dict[str, Any]] = []
            seen = set()
            for h in hits:
                src = h.get("_source", {}) or {}
                clause_id = str(src.get("clause_id") or h.get("_id") or "")
                if not clause_id or clause_id in seen:
                    continue
                seen.add(clause_id)
                clause_no = str(src.get("clause_no") or "")
                chapter_path = str(src.get("chapter_path") or "")
                try:
                    text_plain = _obf_dec(str(src.get("text") or ""))
                except Exception:
                    text_plain = str(src.get("text") or "")
                md = src.get("metadata") or {}
                if isinstance(md, str):
                    try:
                        import json as _json
                        md = _json.loads(md)
                    except Exception:
                        md = {}
                filename = ""
                if isinstance(md, dict):
                    filename = str(md.get("filename") or "")
                out.append({
                    "id": clause_id,
                    "title": chapter_path or clause_no,
                    "content": text_plain,
                    "filename": filename,
                    "clause_no": clause_no,
                    "chapter_path": chapter_path,
                    "source_type": "RULE",
                    "node_id": str(src.get("node_id") or clause_id),
                    "parent_id": str(src.get("parent_id") or ""),
                    "node_type": str(src.get("node_type") or "clause"),
                    "level": src.get("level"),
                    "source_id": clause_no or clause_id,
                    "score": float(score),
                    "graph_expand": True,
                    "rank": len(out),
                })
            logs.info(f"fetch_rule_clauses_by_ids: domain={domain} wanted={len(clause_ids)} got={len(out)}")
            return out
        except Exception as e:
            logs.warn(f"fetch_rule_clauses_by_ids failed domain={domain}: {e}")
            return []

    def fetch_testcases_by_ids(
        self,
        domain: str,
        case_ids: List[str],
        top_k: int = 50,
        score: float = 2.0,
    ) -> List[Dict[str, Any]]:
        """按 case_id 批量取用例全部步骤行,返回与 recall_testcase 同形态 dict 列表。

        供业务图谱 KG-first 前置相位(TESTCASE):图遍历拿到业务 tests 的 TESTCASE 邻居,其
        source_ref=case_id,本方法走 pg.recall_testcase_by_case_ids 按 case_id 取该用例全部
        步骤行(解 obf,逐行 _testcase_row_to_item),打高分(score 默认 2.0)作高优先候选,
        供 _retrieve TESTCASE 分支与 recall_testcase 并集去重(同 id 取 KG-first)。
        case_ids 为空或 PG 不可用返回 []。返回 dict 形态同 recall_testcase
        (id/title/content/case_id/scenario/source_type/source_id/chapter_path/filename/
        score/tc_fields)。
        """
        case_ids = [str(c).strip() for c in (case_ids or []) if str(c).strip()]
        if not case_ids:
            return []
        try:
            from rag.pg_store_service import PGStoreService
            pg = PGStoreService(self._conf, domain=domain)
        except Exception as e:
            logs.warn(f"fetch_testcases_by_ids: PG 初始化失败 domain={domain}: {e}")
            return []
        if not pg.available:
            return []
        try:
            out = pg.recall_testcase_by_case_ids(case_ids, top_k=int(top_k), score=float(score))
            logs.info(f"fetch_testcases_by_ids: domain={domain} wanted={len(case_ids)} got={len(out)}")
            return out
        except Exception as e:
            logs.warn(f"fetch_testcases_by_ids failed domain={domain}: {e}")
            return []

    def fetch_interfaces_by_msg_types(
        self,
        domain: str,
        msg_types: List[str],
        top_k: int = 40,
        score: float = 2.0,
    ) -> List[Dict[str, Any]]:
        """按 msg_type 批量取报文全部字段,返回与 recall_interface 同形态 dict 列表。

        供业务图谱 KG-first 前置相位(API):图遍历拿到业务 uses 的 INTERFACE_MSG 邻居,其
        source_ref=msg_type,本方法走 pg.fetch_interface_fields_for_msg_types 拉该报文全部字段
        (兼容 sse section-heading 命名空间与 szse 代码命名空间:后者经 interface_message.section_path
        桥接到 interface_field.section_path),打高分(默认 2.0)作高优先候选,标 graph_expand=True。
        msg_types 为空/PG 不可用返回 []。
        """
        msg_types = [str(m).strip() for m in (msg_types or []) if str(m).strip()]
        if not msg_types:
            return []
        try:
            from rag.pg_store_service import PGStoreService
            pg = PGStoreService(self._conf, domain=domain)
        except Exception as e:
            logs.warn(f"fetch_interfaces_by_msg_types: PG 初始化失败 domain={domain}: {e}")
            return []
        if not pg.available:
            return []
        out: List[Dict[str, Any]] = []
        try:
            rows = pg.fetch_interface_fields_for_msg_types(msg_types, top_k=int(top_k))
        except Exception as e:
            logs.warn(f"fetch_interfaces_by_msg_types: fetch 失败 domain={domain}: {e}")
            rows = []
        seen: set = set()
        for r in (rows or []):
            iid = str(r.get("id") or "")
            if iid and iid in seen:
                continue
            if iid:
                seen.add(iid)
            r = dict(r)
            r["score"] = float(score)
            r["graph_expand"] = True
            out.append(r)
        logs.info(f"fetch_interfaces_by_msg_types: domain={domain} wanted={len(msg_types)} got={len(out)}")
        return out

    # ---------------- Phase 4:四类结构化知识 PG 召回 ----------------

    def _pg_recall(
        self,
        questions: List[str],
        domain: str,
        top_k: int,
        single_fn,
        hints=None,
    ) -> List[Dict[str, Any]]:
        """通用 PG 召回骨架:per-query 调 single_fn(q, top_k, hints),按 id 去重合并。

        single_fn: Callable[[pg, q, top_k, hints], List[dict]] —— 由调用方绑定为 pg.recall_* 之一。
        hints:RetrievalHints(可选,阶段 C):must_terms/chapter_expand/msg_type/include_error_codes。
        返回与 recall_rule 同骨架的 dict 列表(带 source_type/source_id/chapter_path/score)。
        """
        if not questions:
            return []
        try:
            from rag.pg_store_service import PGStoreService
            pg = PGStoreService(self._conf, domain=domain)
        except Exception as e:
            logs.warn(f"PG recall 初始化失败 domain={domain}: {e}")
            return []
        if not pg.available:
            logs.warn(f"PG 不可用,recall 返回空 domain={domain}")
            return []

        try:
            all_results: List[List[Dict[str, Any]]] = []
            with ThreadPoolExecutor(max_workers=5) as executor:
                fut_to_q = {
                    executor.submit(single_fn, pg, (q or "").strip(), top_k, hints): q
                    for q in questions if (q or "").strip()
                }
                for fut in as_completed(fut_to_q):
                    q = fut_to_q[fut]
                    try:
                        r = fut.result() or []
                        if r:
                            all_results.append(r)
                    except Exception as e:
                        logs.warn(f"PG recall future failed q={q}: {e}")

            seen = set()
            merged: List[Dict[str, Any]] = []
            rank = 0
            for results in all_results:
                for it in results:
                    iid = it.get("id")
                    if iid and iid in seen:
                        continue
                    if iid:
                        seen.add(iid)
                    it["rank"] = rank
                    rank += 1
                    merged.append(it)
            return merged
        except Exception as e:
            logs.exception(f"PG recall failed: {e}", e)
            return []

    def recall_testcase(self, questions: List[str], domain: str, top_k: int = 20,
                        filters: Optional[Filters] = None,
                        hints: Optional["RetrievalHints"] = None) -> List[Dict[str, Any]]:
        """TESTCASE 召回：子串精确召回 + LLM 业务语义召回合并。

        - 子串通道（快、精确）：scenario/test_name ILIKE（明文标识符列）+ 自由文本解码子串计分。
          hints.must_terms 非空时收紧为 AND。
        - LLM 通道（业务语义）：把全部用例的场景标题喂给 LLM，按业务相关性挑选。
          覆盖子串因简称/近义/子类关系漏召的情况（如"普通交易"应召回"主板A股买入"等具体交易类型）。
          仅对子串未命中的用例做 LLM 挑选；LLM 不可用或失败则退化为纯子串结果。
        """
        def _fn(pg, q, k, h):
            return pg.recall_testcase(q, k, must_terms=(h.must_terms if h else []))
        merged = self._pg_recall(questions, domain, top_k, _fn, hints=hints)

        # 子串已召回足够多时跳过 LLM，省一次 LLM 调用
        if len(merged) >= top_k:
            logs.info(f"recall_testcase: domain={domain} queries={len(questions)} sub={len(merged)} (≥top_k, 跳过 LLM) merged={len(merged)}")
            return merged

        try:
            exclude_ids = {it.get("id") for it in merged if it.get("id")}
            llm_hits = self._llm_recall_testcase(questions, domain, top_k, exclude_ids)
        except Exception as e:
            logs.warn(f"recall_testcase: LLM 语义召回异常，仅返回子串结果: {e}")
            llm_hits = []

        seen = set()
        out: List[Dict[str, Any]] = []
        for it in merged + llm_hits:
            iid = it.get("id")
            if iid and iid in seen:
                continue
            if iid:
                seen.add(iid)
            out.append(it)
        logs.info(f"recall_testcase: domain={domain} queries={len(questions)} sub={len(merged)} llm={len(llm_hits)} merged={len(out)}")
        return out

    def _llm_recall_testcase(self, questions: List[str], domain: str, top_k: int,
                             exclude_ids: set) -> List[Dict[str, Any]]:
        """LLM 业务语义召回：从全部用例标题里按业务相关性挑选，取正文返回。
        只挑选 exclude_ids 之外的用例，避免与子串结果重复。"""
        try:
            from rag.pg_store_service import PGStoreService
            pg = PGStoreService(self._conf, domain=domain)
        except Exception as e:
            logs.warn(f"_llm_recall_testcase: PG 初始化失败 domain={domain}: {e}")
            return []
        if not pg.available:
            return []
        briefs = pg.list_testcase_brief()
        if not briefs:
            return []
        cand = [b for b in briefs if b.get("id") not in exclude_ids]
        if not cand:
            return []

        try:
            from rag.llm_client import get_chat_openai_with_json_retry
            from langchain_core.messages import SystemMessage, HumanMessage
            client = get_chat_openai_with_json_retry(self._conf)
        except Exception as e:
            logs.warn(f"_llm_recall_testcase: LLM 客户端不可用: {e}")
            return []
        if not client:
            return []

        guide = (
            "你是业务测试用例检索专家。给定用户查询和一批测试用例的标题（格式：场景 | 用例名 | 来源文件），"
            "判断哪些用例在业务上与查询相关。\n"
            "- 按业务语义判断，不局限于字面匹配：例如查询「普通交易」应包含「主板A股买入」「中小板股票买入」"
            "「创业板股票买入」「国债买入」等具体普通交易类型；查询「深交所」应包含场景涉及深圳证券交易所的用例；"
            "查询「竞价」应包含「集中竞价」等子类。\n"
            "- 即便标题未出现查询原词，只要业务上属于查询所问的类别/子类/实例，就判为相关。\n"
            "- 返回所有相关用例的索引，按相关度从高到低排列。\n"
            "- 输出要求：先给出简短推理，最后一行严格返回一个 JSON 数组，仅包含相关项的索引（如 [0,3,5]）。"
            "若无任何相关，返回 []。\n"
        )

        picked_ids: List[str] = []
        seen_ids: set = set()
        for q in questions:
            q = (q or "").strip()
            if not q:
                continue
            idx_map = {
                str(i): f"{b.get('scenario') or ''} | {b.get('test_name') or ''} | {b.get('source_file') or ''}"
                for i, b in enumerate(cand)
            }
            user = (
                f"用户查询：{q}\n\n"
                f"待判断用例（索引->标题）：\n{json.dumps(idx_map, ensure_ascii=False)}"
            )
            try:
                parsed = client.invoke([SystemMessage(content=guide), HumanMessage(content=user)])
            except Exception as e:
                logs.warn(f"_llm_recall_testcase: LLM invoke 失败 q={q[:60]}: {e}")
                continue
            if not isinstance(parsed, list):
                continue
            for idx in parsed:
                try:
                    i = int(str(idx).strip())
                except Exception:
                    continue
                if 0 <= i < len(cand):
                    iid = cand[i].get("id")
                    if iid and iid not in seen_ids:
                        seen_ids.add(iid)
                        picked_ids.append(iid)

        if not picked_ids:
            return []
        rows = pg.recall_testcase("", top_k, only_ids=picked_ids)
        return rows

    def recall_mapping(self, questions: List[str], domain: str, top_k: int = 20,
                       filters: Optional[Filters] = None,
                       hints: Optional["RetrievalHints"] = None) -> List[Dict[str, Any]]:
        """MAPPING 召回:db_table(table_name/cn_name)+ db_field(field_name/table_name)。"""
        def _fn(pg, q, k, h):
            return pg.recall_mapping(q, k)
        merged = self._pg_recall(questions, domain, top_k, _fn, hints=hints)
        logs.info(f"recall_mapping: domain={domain} queries={len(questions)} merged={len(merged)}")
        return merged

    def recall_interface(self, questions: List[str], domain: str, top_k: int = 20,
                         filters: Optional[Filters] = None,
                         hints: Optional["RetrievalHints"] = None) -> List[Dict[str, Any]]:
        """API 召回:PG 字段表(msg_type/field_name/field_tag)+ ES narrative 叙述兜底。
        hints.msg_type 非空时拉同报文全部字段;hints.include_error_codes 时 narrative 查询补错误码词。
        """
        merged: List[Dict[str, Any]] = []

        def _fn(pg, q, k, h):
            return pg.recall_interface(q, k, msg_type=(h.msg_type if h else ""),
                                       include_error_codes=(h.include_error_codes if h else False))
        merged = self._pg_recall(questions, domain, top_k, _fn, hints=hints)

        # 叙述章节走 ES api_narrative_store(BM25 obf),补自由文本召回
        err_terms = ["错误码", "error_code", "失败", "error", "拒绝"] if (hints and hints.include_error_codes) else []
        try:
            from rag.search.es_search_service import ESSearchService
            from rag.obf import query_or_plain as _obf_q
            ess = ESSearchService(self._conf, domain)
            index_name = f"{domain}_api_narrative_store"
            def _narr(q: str) -> List[Dict[str, Any]]:
                q = (q or "").strip()
                if not q:
                    return []
                try:
                    oq = _obf_q(q)
                    body = {
                        "query": {"multi_match": {"query": oq, "fields": ["text"], "type": "best_fields", "operator": "or"}},
                        "size": int(top_k),
                    }
                    resp = ess.client.search(index=index_name, body=body)
                    hits = (resp or {}).get("hits", {}).get("hits", []) or []
                    out = []
                    for h in hits:
                        src = h.get("_source", {}) or {}
                        from rag.obf import decode_or_plain as _obf_dec
                        text_plain = _obf_dec(str(src.get("text") or ""))
                        md = src.get("metadata") or {}
                        fn = str(md.get("filename") or "") if isinstance(md, dict) else ""
                        out.append({
                            "id": str(src.get("narrative_id") or h.get("_id") or ""),
                            "title": str(src.get("section_path") or ""),
                            "content": text_plain,
                            "msg_type": "",
                            "section_path": str(src.get("section_path") or ""),
                            "source_type": "API",
                            "source_id": str(src.get("section_path") or ""),
                            "chapter_path": str(src.get("section_path") or ""),
                            "filename": fn,
                            "node_id": str(src.get("node_id") or ""),
                            "parent_id": str(src.get("parent_id") or ""),
                            "node_type": str(src.get("node_type") or ""),
                            "level": src.get("level"),
                            "score": float(h.get("_score") or 0.0),
                        })
                    return out
                except Exception as e:
                    logs.warn(f"recall_interface narrative query={q!r} failed: {e}")
                    return []
            nar: List[Dict[str, Any]] = []
            narr_queries = list(questions) + (err_terms if err_terms else [])
            with ThreadPoolExecutor(max_workers=5) as executor:
                fut_to_q = {executor.submit(_narr, q): q for q in narr_queries if (q or "").strip()}
                for fut in as_completed(fut_to_q):
                    try:
                        r = fut.result() or []
                        if r:
                            nar.extend(r)
                    except Exception:
                        pass
            # 合并叙述(去重 by id),标 source_type=API
            seen = {it.get("id") for it in merged if it.get("id")}
            for it in nar:
                iid = it.get("id")
                if iid and iid in seen:
                    continue
                if iid:
                    seen.add(iid)
                it["source_type"] = "API"
                merged.append(it)

            # Phase B:叙述章节按 parent_id 拉兄弟 section(同章接口)补上下文。
            # 镜像 recall_rule 的 chapter_expand:对 BM25 命中的 top 叙述,按其 parent_id
            # 拉同父兄弟叶节点(同章其它接口描述),低分并入。零 LLM。旧数据(无 parent_id)降级跳过。
            # 门控:config $.agentic_rag.api.narrative_expand_enabled(默认 false,opt-in)。
            narr_expand_on = bool((self._conf.find_first_value("$.agentic_rag.api") or {}).get("narrative_expand_enabled", False))
            if narr_expand_on:
                try:
                    from rag.obf import decode_or_plain as _obf_dec2
                    expand_seeds = [
                        it for it in merged
                        if it.get("source_type") == "API" and it.get("parent_id")
                        and it.get("node_type") in ("section",)
                    ]
                    expand_seeds = expand_seeds[: int(top_k)]
                    distinct_parents = []
                    _seen_p = set()
                    for it in expand_seeds:
                        pid = it.get("parent_id")
                        if pid and pid not in _seen_p:
                            _seen_p.add(pid)
                            distinct_parents.append(pid)
                    added = 0
                    for pid in distinct_parents:
                        body = {"query": {"term": {"parent_id": pid}}, "size": int(top_k) * 2}
                        resp = ess.client.search(index=index_name, body=body)
                        shits = (resp or {}).get("hits", {}).get("hits", []) or []
                        for h in shits:
                            src = h.get("_source", {}) or {}
                            # 只补 section 叶(有正文);chapter/doc 结构节点无正文不入证据
                            if str(src.get("node_type") or "") != "section":
                                continue
                            sid = str(src.get("narrative_id") or h.get("_id") or "")
                            if sid and sid in seen:
                                continue
                            text_plain = _obf_dec2(str(src.get("text") or ""))
                            merged.append({
                                "id": sid,
                                "title": str(src.get("section_path") or ""),
                                "content": text_plain,
                                "msg_type": "",
                                "section_path": str(src.get("section_path") or ""),
                                "source_type": "API",
                                "source_id": str(src.get("section_path") or ""),
                                "chapter_path": str(src.get("section_path") or ""),
                                "filename": str((src.get("metadata") or {}).get("filename") or "") if isinstance(src.get("metadata"), dict) else "",
                                "node_id": str(src.get("node_id") or ""),
                                "parent_id": str(src.get("parent_id") or ""),
                                "node_type": "section",
                                "level": src.get("level"),
                                "score": 0.1,
                                "graph_expand": True,
                                "rank": len(merged),
                            })
                            if sid:
                                seen.add(sid)
                            added += 1
                    logs.info(f"recall_interface: narrative_expand seeds={len(expand_seeds)} parents={len(distinct_parents)} added={added}")
                except Exception as _ee:
                    logs.warn(f"recall_interface: narrative_expand(parent_id 遍历)失败: {_ee}")
        except Exception as e:
            logs.warn(f"recall_interface narrative 兜底失败 domain={domain}: {e}")

        logs.info(f"recall_interface: domain={domain} queries={len(questions)} merged={len(merged)}")
        return merged

    def recall_qa(self, questions: List[str], domain: str, top_k: int = 20,
                        filters: Optional[Filters] = None,
                        hints: Optional[RetrievalHints] = None) -> List[Dict[str, Any]]:
        """QA 召回:PG exact-match(question_hash 直达)优先,未中回退 ES qa BM25 兜底。
        hints 对 QA 无效(QA 不进多轮优化),签名保留以便 LoopController 统一传递。
        """
        merged: List[Dict[str, Any]] = []

        # 1. PG exact 优先
        def _fn(pg, q, k):
            return pg.recall_qa_exact(q, k)
        merged = self._pg_recall(questions, domain, top_k, _fn)

        # 2. PG 未中 → ES qa_store BM25 兜底
        if not merged:
            try:
                es_fallback = self.recall_by_es(
                    questions=questions, domain=domain, level="qa",
                    es_top_k=top_k, filters=filters, max_workers=5,
                    rerank=False,
                )
                for it in es_fallback:
                    it["source_type"] = "QA"
                    if not it.get("source_id"):
                        it["source_id"] = str(it.get("id") or "")
                    if "chapter_path" not in it:
                        it["chapter_path"] = ""
                    merged.append(it)
            except Exception as e:
                logs.warn(f"recall_qa ES 兜底失败 domain={domain}: {e}")

        logs.info(f"recall_qa: domain={domain} queries={len(questions)} merged={len(merged)}(pg_exact+es_fallback)")
        return merged
