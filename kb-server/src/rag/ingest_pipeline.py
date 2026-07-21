from __future__ import annotations

import time
import threading
from commons import logs
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple, Set

from commons.confs import Configer

from .id_service import IdService
from .models import (
    DocumentMeta,
    ChunkUnit,
    SegmentUnit,
    QAPair,
    StatsResult,
)
from .parser_service import FileParseService, ParsedTextUnit
from .chunking_service import ChunkingService
from .summarization_service import SummarizationService
from .embedding_service import EmbeddingService
from .qa_generation_service import QAGenerationService
from .vector_store_service import VectorStoreService
from rag.es_store_service import ElasticsearchStoreService
from .raw_store import RawFileStore, _guess_mime


_TICKET_DOC_MAP_LOCK = threading.Lock()
_TICKET_DOC_MAP: Dict[str, Set[str]] = {}
_TICKET_DOC_TS: Dict[str, float] = {}
_TICKET_DOC_MAP_MAX_TICKETS = 2048
_TICKET_DOC_MAP_TTL_SECONDS = 12 * 60 * 60


def _cleanup_ticket_doc_map(now_ts: float) -> None:
    expired = [k for k, ts in _TICKET_DOC_TS.items() if now_ts - ts > _TICKET_DOC_MAP_TTL_SECONDS]
    for k in expired:
        _TICKET_DOC_MAP.pop(k, None)
        _TICKET_DOC_TS.pop(k, None)

    if len(_TICKET_DOC_MAP) > _TICKET_DOC_MAP_MAX_TICKETS:
        for ticket, _ in sorted(_TICKET_DOC_TS.items(), key=lambda kv: kv[1])[: len(_TICKET_DOC_MAP) - _TICKET_DOC_MAP_MAX_TICKETS]:
            _TICKET_DOC_MAP.pop(ticket, None)
            _TICKET_DOC_TS.pop(ticket, None)


def _try_mark_ticket_doc_seen(ticket: str, doc_id: str) -> bool:
    """
    在进程内做同 ticket 的 doc_id 去重。
    返回 True 表示首次见到；False 表示已存在（应跳过）。
    """
    t = str(ticket or "").strip()
    d = str(doc_id or "").strip()
    if not t or not d:
        return True

    now_ts = time.time()
    with _TICKET_DOC_MAP_LOCK:
        _cleanup_ticket_doc_map(now_ts)
        bucket = _TICKET_DOC_MAP.setdefault(t, set())
        _TICKET_DOC_TS[t] = now_ts
        if d in bucket:
            return False
        bucket.add(d)
        return True


@dataclass
class IngestOptions:
    tags: Optional[List[str]] = None  # default []
    extra_metadata: Optional[Dict] = None  # page/title/lang...
    domain: Optional[str] = None  # collection domain for {domain}_*_store
    # Phase 3:知识类型标记(入库路由依据)。RULE → 走零 LLM 章条解析 + 条款级 ES 入库(跳过向量化);
    # TESTCASE/API/MAPPING/QA → 走 PG 结构化表精确/LIKE;不传 → 默认 chunk + ES BM25(仅内部直调可达,
    # /knowledge/add 入口已强制必填合法 knowledge_type,见 KnowledgeType.ALL)。
    knowledge_type: Optional[str] = None


class IngestPipeline:
    """
    Implements Steps 1–8 from impl-design.md for a single file.
    Flow:
      Parse → Chunk → Summarize → Embed → Upsert → GenerateQA(+Embed+Upsert) → Stats
    """

    def __init__(
        self,
        conf: Configer,
        id_service: Optional[IdService] = None,
        file_parse: Optional[FileParseService] = None,
        chunking: Optional[ChunkingService] = None,
        summarizer: Optional[SummarizationService] = None,
        embedder: Optional[EmbeddingService] = None,
        vector_store: Optional[VectorStoreService] = None,
        es_store: Optional["ElasticsearchStoreService"] = None,
        qa_gen: Optional[QAGenerationService] = None,
    ) -> None:
        self.conf = conf
        self.id_service = id_service or IdService()
        self.file_parse = file_parse or FileParseService()
        self.chunking = chunking or ChunkingService(conf=conf)
        self.summarizer = summarizer or SummarizationService(conf=conf)
        # Phase 5:embedder 不再用于入库(去向量化)。保留构造以兼容签名;但 $.embedding
        # 未配置时 EmbeddingService 会抛错,故仅在显式传入或配置存在时构造,否则置 None。
        if embedder is not None:
            self.embedder = embedder
        elif conf.find_first_value("$.embedding"):
            try:
                self.embedder = EmbeddingService(conf)
            except Exception as e:
                logs.warn(f"EmbeddingService 初始化失败(去向量化后不再使用,忽略):{e}")
                self.embedder = None
        else:
            self.embedder = None
        self.vector_store = vector_store  # Phase 5:不再用于入库/查询(保留构造兼容)
        self.es_store = es_store  # domain-specific ElasticsearchStoreService will be created per request
        self.qa_gen = qa_gen or QAGenerationService(conf)

        th = int(self.conf.find_first_value("$.knowledge_add.parallel_workers") or 4)
        self._max_workers = max(1, min(32, th))

        # 原始文件归档（混淆保存到 MinIO）。$.raw_store.enabled 关 → None，跳过归档。
        # init 失败（如 seed 缺失 / MinIO 不可达）按强一致策略抛错，阻断入库；可通过 enabled=false 关闭。
        self._raw_store = None
        if RawFileStore.enabled(conf):
            self._raw_store = RawFileStore(conf)

    # Public API
    def ingest_file(self, file_bytes: bytes, filename: str, options: Optional[IngestOptions] = None) -> Tuple[StatsResult, str]:
        """
        Process a single file and return (StatsResult, doc_id)
        """
        start = time.time()
        opts = options or IngestOptions()
        tags = list(opts.tags or [])
        extra_meta = dict(opts.extra_metadata or {})
        domain = (opts.domain or extra_meta.get("domain") or extra_meta.get("collection") or "").strip()
        if not domain:
            raise ValueError("domain 不能为空")
        vss = self.vector_store  # Phase 5:去向量,vss 不再用于入库/查询(仅保留构造兼容)

        # Initialize ES store service if available
        ess = None
        try:
            ess = self.es_store or ElasticsearchStoreService(self.conf, domain=domain)
            logs.info(f"ES存储服务已初始化 域={domain}")
        except Exception as e:
            logs.warn(f"ES存储服务初始化失败: {e}")
            ess = None
        
        logs.info(f"开始入库流程 文件名={filename} 大小={len(file_bytes or b'')} 域={domain} 标签={tags}")

        # Phase 4:doc_id 由内容哈希决定(跨存储一致),先于解析计算。
        doc_id = self.id_service.new_doc_id(prefix="doc", content=file_bytes)

        # Phase 4:四类结构化知识走 PG(精确/LIKE),ETL 直接从 file_bytes 抽行/表,
        # 不经 parser_service 扁平文本化(xls/docx/json 等结构化源若走通用解析会报错或失真)。
        # 入库分流在 doc_id 计算 + dedup 之后、generic parse 之前短路。
        kt = (opts.knowledge_type or extra_meta.get("knowledge_type") or "").strip().upper()

        current_ticket = str(extra_meta.get("ticket") or "").strip()
        if current_ticket and not _try_mark_ticket_doc_seen(current_ticket, doc_id):
            elapsed_ms = int((time.time() - start) * 1000)
            logs.info(f"检测到同批次重复文件，跳过 doc_id={doc_id} ticket={current_ticket}")
            stats = StatsResult(
                counts={
                    "ch": 0,
                    "seg": 0,
                    # "sent": 0,
                    "qa": 0,
                },
                error_counts=0,
                elapsed_ms=elapsed_ms,
                doc_id=doc_id,
                dedup_action="skipped",
            )
            return stats, doc_id

        # Phase 5:dedup 改走 ES(按 doc_id term 查 chunk_store 首条 ticket)。
        # 旧实现 vss.find_first_chunk_ticket_by_doc_id 依赖 Milvus,容器拆除后不可达。
        existed, old_ticket = (False, "")
        if ess is not None:
            existed, old_ticket = ess.find_first_chunk_ticket_by_doc_id(doc_id)
        dedup_action = "new"
        if existed:
            # 内容完全相同（同 doc_id）已存在：保留已有文件、跳过本次入库，不自动删除旧数据。
            # 如需清除已有文件，由用户在页面手动删除（deleteKnowledge）后再重传。
            elapsed_ms = int((time.time() - start) * 1000)
            if old_ticket == current_ticket:
                logs.info(f"检测到同 ticket 重复导入，跳过 doc_id={doc_id} ticket={current_ticket}")
            else:
                logs.info(
                    f"检测到重复文件（内容已存在，ticket 不同），保留已有数据跳过 "
                    f"doc_id={doc_id} old_ticket={old_ticket} new_ticket={current_ticket}"
                )
            stats = StatsResult(
                counts={
                    "ch": 0,
                    "seg": 0,
                    # "sent": 0,
                    "qa": 0,
                },
                error_counts=0,
                elapsed_ms=elapsed_ms,
                doc_id=doc_id,
                dedup_action="skipped",
            )
            return stats, doc_id

        # 原始文件归档（混淆保存）：dedup 检查之后。强一致——失败即抛错，整文件入库失败。
        # 走到这里均为全新 doc_id，归档为新文件。结构化与非结构化均归档。
        if self._raw_store:
            self._raw_store.save(domain, doc_id, file_bytes, filename, _guess_mime(filename or ""), knowledge_type=kt)

        # Phase 4:四类结构化知识短路——ETL 直接解析 file_bytes,跳过通用 parse + chunk 链路。
        # QA 双写(ES qa_store 不动 + PG qa 表);API 双写(PG 字段表 + ES narrative 叙述)。
        if kt in ("TESTCASE", "MAPPING", "API", "QA"):
            from rag.pg_store_service import pg_enabled
            if pg_enabled(self.conf):
                return self._ingest_structured_pg(kt, file_bytes, doc_id, domain, filename, tags, extra_meta, start)
            logs.warn(f"knowledge_type={kt} 但 PG 不可用,降级到默认 chunk ES 链路 doc_id={doc_id}")

        # 2) 接收与解析(非结构化路径)
        parsed_units: List[ParsedTextUnit] = self.file_parse.parse(file_bytes, filename, extra_meta)

        logs.info(f"解析完成 单元数={len(parsed_units)} 文档ID={doc_id} 域={domain}")

        # Phase 3 / Phase 8:RULE 专用入库——零 LLM 章条解析 + 章节条三级 ES,跳过向量化。
        # 仅当显式标 knowledge_type=RULE 且解析出节点时走此路;解析为空则落回老 chunk 链路。
        if kt == "RULE":
            from .rule_chapter_parser import parse_rule_nodes
            all_text_for_rule = "".join(u.text for u in parsed_units)
            nodes = parse_rule_nodes(all_text_for_rule)
            if nodes:
                return self._ingest_rule(doc_id, domain, filename, nodes, tags, extra_meta, start)
            logs.warn(f"knowledge_type=RULE 但解析节点为空,落回默认 chunk 链路 doc_id={doc_id}")

        # Phase 4:结构化类型(TESTCASE/MAPPING/API/QA)已在上方 parse 之前短路(走 PG);
        # PG 不可用时也已在那处降级落回本通用 chunk 链路。此处仅非结构化/RULE-空条款路径。

        all_chunks: List[ChunkUnit] = []
        all_segments: List[SegmentUnit] = []
        all_qas: List[QAPair] = []
        error_count = 0


        #拼接文本内容
        all_text = ''
        for unit in parsed_units:
            all_text += unit.text
        # 如果是问答对的jsonl文件或者文本内容为特定问答对，不需要切割，直接入库处理
        ext = (filename.rsplit(".", 1)[-1] if "." in filename else "").lower()
        substrings = ["instruction","input","output"]
        if ext not in ("jsonl") and not all(sub in all_text for sub in substrings):
            try:
                for unit in parsed_units:
                    # 3) 切分
                    chunks, segments = self.chunking.split_all(
                        doc_id=doc_id,
                        text=unit.text or "",
                        base_metadata=unit.metadata or {},
                        tags=tags,
                        id_service=self.id_service,
                    )
                    ticket = extra_meta.get("ticket") or ""
                    if ticket:
                        for item in chunks:
                            item.metadata["ticket"] = ticket
                        for item in segments:
                            item.metadata["ticket"] = ticket
                    all_chunks.extend(chunks)
                    all_segments.extend(segments)
            except Exception as e:
                error_count += 1
                logs.error(f"发生错误：{str(e)}", e)

            logs.info(f"切分完成：块数={len(all_chunks)} 段数={len(all_segments)} 文档ID={doc_id}")
            # 4) LLM 生成摘要 (chunk + segment), 失败则置空
            try:
                if all_chunks:
                    # chunk 摘要长度上限 200
                    chunk_summaries = self.summarizer.summarize_texts_batched(
                        [c.text for c in all_chunks], max_len=300, batch_size=5
                    )
                    for c, s in zip(all_chunks, chunk_summaries):
                        c.summary = s or None
                if all_segments:
                    # segment 摘要长度上限 100
                    seg_summaries = self.summarizer.summarize_texts_batched(
                        [s.text for s in all_segments], max_len=100, batch_size=5
                    )
                    for s, sv in zip(all_segments, seg_summaries):
                        s.summary = sv or None
            except Exception as e:
                error_count += 1
                logs.error(f"发生错误：{str(e)}", e)

            # 5) 向量化——Phase 5 已移除(chunk/segment 文本落 ES,BM25 召回 + cross-encoder rerank 补语义)。
            # 保留 summarizer 摘要(写 ES summary 字段,BM25 可搜);不再产生 vector / summary_vector。

            # 6) 落库（chunk/segment，ES-only）
            try:
                # Insert into Elasticsearch (text store)
                if ess:
                    try:
                        if all_chunks:
                            ess.upsert_chunks(all_chunks)
                        if all_segments:
                            ess.upsert_segments(all_segments)
                    except Exception as es_err:
                        logs.error(f"ES入库失败: {es_err}")
            except Exception as e:
                error_count += 1
                logs.error(f"发生错误：{str(e)}", e)

            # 7) 问答对抽取与写入（ES-only，无向量化）
            try:
                if all_chunks:
                    qas = self.qa_gen.generate(all_chunks, max_workers=self._max_workers)  # 0~N
                    if qas:
                        ticket = extra_meta.get("ticket") or ""
                        if ticket:
                            for q in qas:
                                q.metadata["ticket"] = ticket

                        # Insert into Elasticsearch (qa_store；question/answer text 走 obf)
                        if ess:
                            try:
                                ess.upsert_qa(qas)
                            except Exception as es_err:
                                logs.error(f"ES QA入库失败: {es_err}")

                        all_qas.extend(qas)
            except Exception as e:
                error_count += 1
                logs.error(f"发生错误：{str(e)}", e)
        else:
            all_qas: List[QAPair] = []
            qas = self.qa_gen.generate_qa(all_text,doc_id)  # 0~N
            if qas:
                ticket = extra_meta.get("ticket") or ""
                if ticket:
                    for q in qas:
                        q.metadata["ticket"] = ticket

                # Insert into Elasticsearch (qa_store；无向量化)
                if ess:
                    try:
                        ess.upsert_qa(qas)
                    except Exception as es_err:
                        logs.error(f"ES QA入库失败: {es_err}")

                all_qas.extend(qas)

        elapsed_ms = int((time.time() - start) * 1000)
        stats = StatsResult(
            counts={
                "ch": len(all_chunks),
                "seg": len(all_segments),
                "qa": len(all_qas),
            },
            error_counts=error_count,
            elapsed_ms=elapsed_ms,
            doc_id=doc_id,
            dedup_action=dedup_action,
        )
        logs.info(f"流程完成 文档ID={doc_id} 域={domain} 统计={stats.counts} 错误数={stats.error_counts} 耗时ms={stats.elapsed_ms}")
        return stats, doc_id

    # ---------------- Phase 3:RULE 专用入库 ----------------

    def _ingest_rule(
        self,
        doc_id: str,
        domain: str,
        filename: str,
        nodes: List[Any],
        tags: List[str],
        extra_meta: Dict[str, Any],
        start: float,
    ) -> Tuple[StatsResult, str]:
        """RULE 文档树入库:章/节/条三级 DocNode 直接落 {domain}_rule_store。

        不调 summarizer / embedder / vector_store(Milvus) / qa_gen —— 去向量化。
        - 条款节点 clause_id 形如 `doc:{doc_id}:rule:{clause_no}`(保持向后兼容的 ES _id)
        - 章/节节点 clause_id(=node_id)形如 `doc:{doc_id}:rule:ch::{chapter}` /
          `doc:{doc_id}:rule:sec::{chapter}::{section}`
        - parent_id 指向同级父节点 node_id,供 PageIndex Navigator 按 parent_id 遍历。
        """

        def _compose_ids(node) -> tuple:
            """拼 doc_id 成全局 node_id/parent_id。条款保持旧 _id 形态以兼容存量。"""
            if node.node_type == "clause":
                node_id = f"doc:{doc_id}:rule:{node.clause_no}"
            else:
                node_id = f"doc:{doc_id}:rule:{node.node_key}"
            parent_id = f"doc:{doc_id}:rule:{node.parent_key}" if node.parent_key else ""
            return node_id, parent_id

        from .models import StatsResult as _StatsResult
        from datetime import datetime
        now_iso = datetime.now().isoformat()

        ess = None
        try:
            ess = self.es_store or ElasticsearchStoreService(self.conf, domain=domain)
        except Exception as e:
            logs.error(f"RULE 入库:ES 存储服务初始化失败 doc_id={doc_id}: {e}", e)
            elapsed_ms = int((time.time() - start) * 1000)
            return _StatsResult(
                counts={"rule": 0, "ch": 0, "seg": 0, "qa": 0},
                error_counts=1,
                elapsed_ms=elapsed_ms,
                doc_id=doc_id,
                dedup_action="new",
            ), doc_id

        base_md = {"filename": filename, "domain": domain}
        ticket = extra_meta.get("ticket") or ""
        if ticket:
            base_md["ticket"] = ticket

        items: List[Dict[str, Any]] = []
        clause_count = 0
        for n in nodes:
            node_id, parent_id = _compose_ids(n)
            if n.node_type == "clause":
                clause_count += 1
            items.append({
                "clause_id": node_id,        # ES _id(条款=旧形态,章/节=ch::/sec:: 前缀)
                "node_id": node_id,
                "parent_id": parent_id,
                "node_type": n.node_type,
                "level": n.level,
                "title": n.title,
                "doc_id": doc_id,
                "clause_no": n.clause_no,
                "chapter": n.chapter,
                "section": n.section,
                "chapter_path": n.chapter_path,
                "text": n.text,
                "metadata": dict(base_md),
                "tags": list(tags or []),
                "created_at": now_iso,
                "updated_at": now_iso,
            })

        inserted = 0
        try:
            inserted = ess.upsert_rule_clauses(items)
        except Exception as e:
            logs.error(f"RULE 入库:upsert_rule_clauses 失败 doc_id={doc_id}: {e}", e)

        # Phase 9a:零-LLM 建 KG 节点(章/节/条)+ 跨类型边(testcase↔rule, interface_msg↔rule)。失败非阻塞。
        try:
            from rag.pg_store_service import kg_enabled, PGStoreService
            if kg_enabled(self.conf):
                _kg_pg = PGStoreService(self.conf, domain=domain)
                if _kg_pg.available and _kg_pg.ensure_schema():
                    from rag.kg_builder import derive_graph
                    derive_graph(_kg_pg, domain, "RULE", items, doc_id, now_iso)
                    # Phase 9b:业务知识图谱(LLM 抽取业务实体+关系+covers)。须在 derive_graph
                    # 之后(后者已 delete_kg_by_doc_id 并建好结构实体)。仅 RULE,全域覆盖。失败非阻塞。
                    from rag.kg_business_builder import (
                        derive_business_graph, link_existing_testcases_to_businesses,
                        link_existing_interfaces_to_businesses,
                    )
                    derive_business_graph(_kg_pg, self.conf, domain, items, doc_id, now_iso)
                    # 用例先于规则入库的情形:此时业务刚建好,补建本域尚无 tests 边的存量用例。
                    # 用例在规则之后入库的则由 _ingest_testcase 的 link_testcases_to_businesses
                    # 直接建。增量幂等(已链接用例不重标)。跨域隔离(读写均走域分片表)。失败非阻塞。
                    link_existing_testcases_to_businesses(_kg_pg, self.conf, domain, now_iso)
                    # Phase A:接口先于规则入库的情形:补建本域尚无 uses 边的存量报文。
                    # API 在规则之后入库的则由下方 API 分支的 link_interfaces_to_businesses
                    # 直接建。增量幂等(已链接报文不重标)。跨域隔离。失败非阻塞。
                    link_existing_interfaces_to_businesses(_kg_pg, self.conf, domain, now_iso)
        except Exception as _e:
            logs.warn(f"[kg] RULE 建图失败(忽略) doc={doc_id}: {_e}")

        elapsed_ms = int((time.time() - start) * 1000)
        counts = {"rule": inserted, "ch": 0, "seg": 0, "qa": 0}
        logs.info(
            f"RULE 流程完成 文档ID={doc_id} 域={domain} 节点数={len(items)}(条款{clause_count}/章{sum(1 for n in nodes if n.node_type=='chapter')}/节{sum(1 for n in nodes if n.node_type=='section')}) "
            f"入库={inserted} 耗时ms={elapsed_ms}(去向量化,无 embedding/Milvus/QA-gen)"
        )
        stats = _StatsResult(
            counts=counts,
            error_counts=0 if inserted == len(items) else 1,
            elapsed_ms=elapsed_ms,
            doc_id=doc_id,
            dedup_action="new",
        )
        return stats, doc_id

    # ---------------- Phase 4:四类结构化知识 PG 入库 ----------------

    def _ingest_structured_pg(
        self,
        kt: str,
        file_bytes: bytes,
        doc_id: str,
        domain: str,
        filename: str,
        tags: List[str],
        extra_meta: Dict[str, Any],
        start: float,
    ) -> Tuple["StatsResult", str]:
        """TESTCASE/API/MAPPING/QA → PG 结构化表(精确/LIKE 匹配后端)。

        - QA 双写:PG qa 表 + ES qa_store(ES 兜底保留)。
        - API 双写:PG interface_message/field + ES api_narrative_store(叙述章节)。
        - PG 不可用已在调用前 pg_enabled() 判定;此处假定可用。
        幂等:upsert ON CONFLICT(id) DO UPDATE,重导不产生重复行。
        """
        from datetime import datetime
        from .models import StatsResult as _StatsResult, QAPair
        from rag.pg_store_service import PGStoreService
        from rag.structured_etl import parse_testcase, parse_mapping, parse_api, parse_qa
        now_iso = datetime.now().isoformat()
        sf = filename
        counts: Dict[str, int] = {"ch": 0, "seg": 0, "qa": 0}
        error_count = 0

        pg = PGStoreService(self.conf, domain=domain)
        if not pg.available or not pg.ensure_schema():
            logs.error(f"PG 入库:PG 不可用/建表失败 domain={domain} doc_id={doc_id}")
            elapsed_ms = int((time.time() - start) * 1000)
            return _StatsResult(counts=counts, error_counts=1, elapsed_ms=elapsed_ms,
                                doc_id=doc_id, dedup_action="new"), doc_id

        # ES 服务(供 QA/API 双写)
        ess = None
        try:
            ess = ElasticsearchStoreService(self.conf, domain=domain)
        except Exception as e:
            logs.warn(f"PG 入库:ES 服务初始化失败(双写降级): {e}")
            ess = None

        _parse_err = None  # 解析期异常(0-行兜底判断用)
        try:
            if kt == "TESTCASE":
                rows = parse_testcase(file_bytes, filename, source_file=sf, conf=self.conf)
                for r in rows:
                    r.setdefault("doc_id", doc_id)
                    r.setdefault("tags", tags)
                    r.setdefault("created_at", now_iso)
                    r.setdefault("updated_at", now_iso)
                inserted = pg.upsert_testcase(rows)
                counts["testcase"] = inserted
                # Phase 9a:零-LLM 建 KG 节点 + 跨类型边(失败非阻塞)
                try:
                    from rag.pg_store_service import kg_enabled
                    if kg_enabled(self.conf):
                        from rag.kg_builder import derive_graph
                        derive_graph(pg, domain, "TESTCASE", rows, doc_id, now_iso)
                        # Phase 9b:业务图谱——给本 doc 用例打业务标签,建 BUSINESS-[:tests]->TESTCASE 边。
                        # 须在 derive_graph 之后(TESTCASE 节点已建);业务节点须已存在(规则先入库),否则跳过。
                        # 失败非阻塞,不影响入库主流程。
                        from rag.kg_business_builder import link_testcases_to_businesses
                        link_testcases_to_businesses(pg, self.conf, domain, rows, doc_id, now_iso)
                except Exception as _e:
                    logs.warn(f"[kg] TESTCASE 建图失败(忽略) doc={doc_id}: {_e}")

            elif kt == "MAPPING":
                db_tables, db_fields = parse_mapping(file_bytes, filename, source_file=sf)
                for r in db_tables:
                    r.setdefault("doc_id", doc_id); r.setdefault("tags", tags)
                    r.setdefault("created_at", now_iso); r.setdefault("updated_at", now_iso)
                for r in db_fields:
                    r.setdefault("doc_id", doc_id); r.setdefault("tags", tags)
                    r.setdefault("created_at", now_iso); r.setdefault("updated_at", now_iso)
                counts["db_table"] = pg.upsert_db_tables(db_tables)
                counts["db_field"] = pg.upsert_db_fields(db_fields)
                # Phase 9a:KG 建图(MAPPING:db_field↔db_table 同类内边现有 recall 已用,此处建 interface_field↔db_field 跨边)
                try:
                    from rag.pg_store_service import kg_enabled
                    if kg_enabled(self.conf):
                        from rag.kg_builder import derive_graph
                        derive_graph(pg, domain, "MAPPING", (db_tables, db_fields), doc_id, now_iso)
                except Exception as _e:
                    logs.warn(f"[kg] MAPPING 建图失败(忽略) doc={doc_id}: {_e}")

            elif kt == "API":
                messages, fields, narrative = parse_api(file_bytes, filename, source_file=sf)
                for r in messages:
                    r.setdefault("doc_id", doc_id); r.setdefault("tags", tags)
                    r.setdefault("created_at", now_iso); r.setdefault("updated_at", now_iso)
                for r in fields:
                    r.setdefault("doc_id", doc_id); r.setdefault("tags", tags)
                    r.setdefault("created_at", now_iso); r.setdefault("updated_at", now_iso)
                counts["interface_message"] = pg.upsert_interface_messages(messages)
                counts["interface_field"] = pg.upsert_interface_fields(fields)
                # 叙述章节双写 ES(PageIndex)
                if ess and narrative:
                    import hashlib
                    from rag.narrative_tree import derive_narrative_node
                    nitems = []
                    for n in narrative:
                        nid = "nar:" + hashlib.sha256(
                            (n.get("section_path", "") + "|" + (n.get("text") or "")).encode("utf-8")
                        ).digest()[:16].hex()
                        # Phase B:派生层级树字段(section_path 数字前缀 + ' > ' 切分,零 LLM)
                        tree = derive_narrative_node(n.get("section_path", ""), doc_id)
                        nitems.append({
                            "narrative_id": nid, "doc_id": doc_id,
                            "section_path": n.get("section_path", ""),
                            "text": n.get("text", ""),
                            "node_id": tree["node_id"],
                            "parent_id": tree["parent_id"],
                            "node_type": tree["node_type"],
                            "level": tree["level"],
                            "title": tree["title"],
                            "metadata": {"filename": sf, "domain": domain},
                            "tags": list(tags or []),
                            "created_at": now_iso, "updated_at": now_iso,
                        })
                    try:
                        counts["narrative"] = ess.upsert_api_narrative(nitems)
                    except Exception as e:
                        # Bug B:narrative ES 写入失败不能吞——否则文件标成功但叙述章节全丢。
                        # 计错并记日志;若 PG 结构化也 0 行,下方 0-行兜底会升级为抛错(文件失败)。
                        error_count += 1
                        logs.error(f"PG 入库:API narrative ES 写入失败(已计错): {e}", e)
                # Phase 9a:KG 建图(API:interface_field↔db_field + testcase↔interface + interface_msg↔rule)
                try:
                    from rag.pg_store_service import kg_enabled
                    if kg_enabled(self.conf):
                        from rag.kg_builder import derive_graph
                        derive_graph(pg, domain, "API", (messages, fields), doc_id, now_iso)
                        # Phase A:LLM 给报文挑业务,建 BUSINESS-[:uses]->INTERFACE_MSG 边。
                        # 须在 derive_graph 之后(INTERFACE_MSG 节点已由 _nodes_from_api 合成)。
                        # 规则尚未入库则本域无 BUSINESS 节点,跳过(留待规则入库时
                        # link_existing_interfaces_to_businesses 补建)。失败非阻塞。
                        from rag.kg_business_builder import link_interfaces_to_businesses
                        link_interfaces_to_businesses(pg, self.conf, domain, messages, fields, doc_id, now_iso)
                except Exception as _e:
                    logs.warn(f"[kg] API 建图失败(忽略) doc={doc_id}: {_e}")

            elif kt == "QA":
                rows = parse_qa(file_bytes, filename, source_file=sf)
                for r in rows:
                    r.setdefault("doc_id", doc_id); r.setdefault("tags", tags)
                    r.setdefault("created_at", now_iso); r.setdefault("updated_at", now_iso)
                counts["qa"] = pg.upsert_qa(rows)
                # QA 双写 ES qa_store(兜底,PG exact 未中时回退 ES BM25)
                if ess and rows:
                    qa_pairs = [
                        QAPair(
                            qa_id=r.get("qa_id", ""), doc_id=doc_id, chunk_id="",
                            question=r.get("question", ""), answer=r.get("answer", ""),
                            question_vector=None, answer_vector=None,
                            metadata={"filename": sf, "source": "qa_etl"},
                            tags=list(tags or []),
                            created_at=now_iso, updated_at=now_iso,
                        )
                        for r in rows if r.get("question")
                    ]
                    try:
                        ess.upsert_qa(qa_pairs)
                    except Exception as e:
                        logs.error(f"PG 入库:QA ES 双写失败: {e}", e)
        except Exception as e:
            error_count += 1
            logs.error(f"PG 入库失败 kt={kt} doc_id={doc_id}: {e}", e)
            # 记住解析期异常:若结构化行一行都没抽出(format 不匹配 / 空内容 / 打不开),
            # 下方 0-行兜底会重新抛出,让 _ingest_one 把文件标 FILE_STATUS_NOT_IMPORTED,
            # 不再静默 0 行标成功。narrative ES 写失败等部分成功不在此列(counts 非空)。
            _parse_err = e

        # 0-行兜底(P1-F):结构化类型必须产出行,否则整文件失败,不静默标成功。
        # 旧逻辑只在 error_count>0 时判失败 → 解析器静默返 [] (不抛错)会溜过去标成功。
        # 现改为按类型判"是否有结构化产出",无产出即失败(无论是否抛过错):
        #   TESTCASE → counts["testcase"]≥1
        #   QA       → counts["qa"]≥1
        #   MAPPING  → counts["db_table"]+counts["db_field"]≥1(必须结构化)
        #   API      → interface_message+interface_field≥1 或 narrative≥1(叙述章节也算产出)
        _has_output = False
        if kt == "TESTCASE":
            _has_output = int(counts.get("testcase", 0)) >= 1
        elif kt == "QA":
            _has_output = int(counts.get("qa", 0)) >= 1
        elif kt == "MAPPING":
            _has_output = (int(counts.get("db_table", 0)) + int(counts.get("db_field", 0))) >= 1
        elif kt == "API":
            _has_output = ((int(counts.get("interface_message", 0)) + int(counts.get("interface_field", 0))) >= 1
                           or int(counts.get("narrative", 0)) >= 1)
        if not _has_output:
            raise ValueError(
                f"PG 入库:0 行结构化产出(格式不匹配/空内容/解析器静默返空) kt={kt} doc_id={doc_id}: {_parse_err}"
            )

        elapsed_ms = int((time.time() - start) * 1000)
        logs.info(f"PG 流程完成 kt={kt} 文档ID={doc_id} 域={domain} counts={counts} 耗时ms={elapsed_ms}")
        return _StatsResult(
            counts=counts,
            error_counts=error_count,
            elapsed_ms=elapsed_ms,
            doc_id=doc_id,
            dedup_action="new",
        ), doc_id
