from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Tuple

from commons.confs import Configer
from commons import logs
from rag.embedding_service import EmbeddingService, EmbeddingsAdapter
from rag.search.filter_builder import FilterBuilder
from rag.search.models import Filters
from rag.obf import encode_or_skip as _obf_enc
from rag.obf_bootstrap import bootstrap as _obf_bootstrap

# PyMilvus
try:
    from pymilvus import (
        connections,
        utility,
        FieldSchema,
        CollectionSchema,
        DataType,
        Collection,
    )
except Exception as e:  # pragma: no cover
    raise ImportError("pymilvus is required. Please `pip install pymilvus`") from e


# LangChain Milvus (support both community and split packages)
def _import_langchain_milvus():
    try:
        # Newer community path
        from langchain_community.vectorstores import Milvus  # type: ignore
        return Milvus
    except Exception:
        try:
            # Standalone integration package
            from langchain_milvus import Milvus  # type: ignore
            return Milvus
        except Exception as e:  # pragma: no cover
            raise ImportError(
                "LangChain Milvus vectorstore is required. Install 'langchain_community' "
                "or 'langchain-milvus'."
            ) from e


MilvusVectorStore = _import_langchain_milvus()


def _parse_milvus_conn(conf: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """
    Returns alias and connect kwargs for pymilvus.connections.connect(...)
    Accepts conf like:
      { "url": "http://host:port", "user":"...", "password":"...", "db_name":"..." }
    """
    alias = "default"
    url = (conf or {}).get("url", "")
    user = (conf or {}).get("user", "")
    password = (conf or {}).get("password", "")
    db_name = (conf or {}).get("db_name", "")

    kwargs: Dict[str, Any] = {}
    if url.startswith("http://") or url.startswith("https://"):
        # Strip scheme
        no_schema = url.split("://", 1)[1]
        host, port = no_schema.split(":")
        kwargs.update({"host": host, "port": port})
    elif ":" in url:
        host, port = url.split(":")
        kwargs.update({"host": host, "port": port})
    elif url:
        kwargs.update({"host": url, "port": "19530"})  # default grpc port
    else:
        kwargs.update({"host": "127.0.0.1", "port": "19530"})

    if user:
        kwargs["user"] = user
    if password:
        kwargs["password"] = password
    if db_name:
        kwargs["db_name"] = db_name
    return alias, kwargs


def _prepare_tags(tags: Optional[List[str]], max_len_per_tag: int = 1024) -> List[str]:
    """
    Prepare tags as an array of trimmed strings.
    Each tag is truncated to max_len_per_tag to avoid overly long elements.
    Returns an empty list when input is falsy.
    """
    result: List[str] = []
    for t in (tags or []):
        if t is None:
            continue
        s = str(t).strip()
        if not s:
            continue
        if len(s) > max_len_per_tag:
            s = s[: max_len_per_tag - 3] + "..."
        result.append(s)
    return result


class CollectionsManager:
    """
    Ensure 3 collections exist with HNSW + COSINE index, using PyMilvus.

    Domain-aware naming (per mydoc/impl-design.md):
      {domain}_chunk_store / {domain}_segment_store / {domain}_qa_store

    Practical constraints:
      - Milvus doesn't support nullable; we store empty '' or zero vectors when missing.
      - tags stored as Array[VarChar].
      - metadata stored as JSON string.
    """

    def __init__(self, conf: Configer, domain: Optional[str] = None) -> None:
        self.conf = conf
        self.milvus_cfg: Dict[str, Any] = conf.find_first_value("$.milvus") or {}
        # Spec requires COSINE; allow override by config but default to COSINE
        self.metric = self.milvus_cfg.get("metric_type", "COSINE")
        self.index_type = self.milvus_cfg.get("index_type", "HNSW")
        self.dim = int(self.milvus_cfg.get("dim", 4096))

        alias, kwargs = _parse_milvus_conn(self.milvus_cfg)
        # idempotent connect
        try:
            if alias not in connections.list_connections():  # type: ignore
                connections.connect(alias=alias, **kwargs)
        except Exception:
            connections.connect(alias=alias, **kwargs)

        self.domain: str = (domain or "").strip()
        # domain-based collection names
        self.chunk_col = f"{self.domain}_chunk_store"
        self.segment_col = f"{self.domain}_segment_store"
        self.qa_col = f"{self.domain}_qa_store"
        # logs.info(f"Milvus 集合初始化完成 domain={self.domain} chunk={self.chunk_col} segment={self.segment_col} qa={self.qa_col}")

    def ensure_all(self) -> None:
        self.ensure_chunk_collection()
        self.ensure_segment_collection()
        self.ensure_qa_collection()

    def list_collections(self) -> List[str]:
        return utility.list_collections()  # type: ignore

    # ---- schema helpers

    def _ensure_vector_index(self, col: Collection, field_name: str) -> None:
        try:
            col.create_index(
                field_name,
                {
                    "index_type": self.index_type,
                    "metric_type": self.metric,
                    "params": {"M": 8, "efConstruction": 64},
                },
            )
        except Exception as e:
            logs.error(f"Milvus 索引创建失败（可能已存在） field={field_name} index_type={self.index_type} metric={self.metric}：{str(e)}", e)

    def _ensure_json_index(self, col: Collection, field_name: str, json_path: str) -> None:
        """
        Create a JSON index on the specified field.
        
        Used for metadata field with INVERTED index type targeting specified JSON paths.
        
        Args:
            col: The Milvus collection
            field_name: The field name to create index on
            json_path: List of JSON paths to index (default: ["filename"])
        
        Errors are logged but not raised to keep idempotency across Milvus versions.
        """
        try:
            index_param = {
                "index_type": "INVERTED",
                "params": {"json_path": json_path, "json_cast_type": "VARCHAR"},
            }
            col.create_index(field_name, index_param)
            logs.info(f"Milvus JSON索引创建成功 field={field_name} json_path={json_path}")
        except Exception as e:
            logs.error(f"Milvus JSON索引创建失败 field={field_name} json_path={json_path}：{str(e)}", e)
            raise e

    def _ensure_scalar_index(self, col: Collection, field_name: str, index_type: Optional[str] = None) -> None:
        """
        Best-effort scalar index creation for explicitly provided fields.

        If index_type is provided (e.g. "TRIE", "INVERTED"), we attempt to create the index with that
        parameter. If index_type is None or creation with the provided type fails, we fall back to a
        plain col.create_index(field_name) call which lets the server choose a default valid index.

        Errors are logged but not raised to keep idempotency across Milvus versions.
        """
        try:
            if index_type:
                # For explicit scalar index types (e.g. "TRIE", "INVERTED")
                col.create_index(field_name, {"index_type": index_type})
            else:
                # Let Milvus decide default index type for the scalar field
                col.create_index(field_name)
        except Exception as e:
            logs.error(f"Milvus 标量索引创建失败（可能已存在或不被支持） field={field_name} index_type={index_type}：{str(e)}", e)
            raise e

    def _ensure_collection(
        self,
        name: str,
        fields: List[FieldSchema],
        vector_fields: List[str],
        scalar_index_fields: Optional[Dict[str, str]] = None,
    ) -> Collection:
        """
        scalar_index_fields: optional mapping field_name -> index_type (e.g. {"tags":"TRIE"})
        """
        if not utility.has_collection(name):  # type: ignore
            schema = CollectionSchema(fields=fields, description=name)
            col = Collection(name=name, schema=schema)
            # Ensure vector indexes
            for vf in vector_fields:
                self._ensure_vector_index(col, vf)
 
            # Ensure scalar indexes for fields explicitly provided via parameter (with index type)
            if scalar_index_fields:
                for sf, idx_type in scalar_index_fields.items():
                    if sf:
                        self._ensure_scalar_index(col, sf, index_type=idx_type )
 
            self._ensure_json_index(col, "metadata", json_path='metadata["filename"]')
        else:
            col = Collection(name=name)
 
        # 创建/索引后，如果未加载则加载到内存
        try:
            col.load()
        except Exception as e:
            logs.error(f"Milvus 集合加载失败 name={name}：{str(e)}", e)
        return col

    # ---- concrete collections

    def ensure_chunk_collection(self) -> Collection:
        fields = [
            FieldSchema(name="pk", dtype=DataType.INT64, is_primary=True, auto_id=True),
            FieldSchema(name="chunk_id", dtype=DataType.VARCHAR, max_length=256),
            FieldSchema(name="doc_id", dtype=DataType.VARCHAR, max_length=256),
            FieldSchema(name="chunk_index", dtype=DataType.INT64),
            FieldSchema(name="metadata", dtype=DataType.JSON),
            FieldSchema(name="text", dtype=DataType.VARCHAR, max_length=65535),
            FieldSchema(name="summary", dtype=DataType.VARCHAR, max_length=65535),
            FieldSchema(name="vector", dtype=DataType.FLOAT_VECTOR, dim=self.dim),
            FieldSchema(name="summary_vector", dtype=DataType.FLOAT_VECTOR, dim=self.dim),
            FieldSchema(name="tags",dtype=DataType.ARRAY, element_type=DataType.VARCHAR, max_length=1024, max_capacity=100),
            FieldSchema(name="created_at", dtype=DataType.VARCHAR, max_length=64),
            FieldSchema(name="updated_at", dtype=DataType.VARCHAR, max_length=64),
        ]
        return self._ensure_collection(
            self.chunk_col,
            fields,
            ["vector", "summary_vector"],
            scalar_index_fields = {
                "chunk_id": "INVERTED",
                "tags": "INVERTED",
            },
        )

    def ensure_segment_collection(self) -> Collection:
        fields = [
            FieldSchema(name="pk", dtype=DataType.INT64, is_primary=True, auto_id=True),
            FieldSchema(name="segment_id", dtype=DataType.VARCHAR, max_length=256),
            FieldSchema(name="chunk_id", dtype=DataType.VARCHAR, max_length=256),
            FieldSchema(name="segment_index", dtype=DataType.INT64),
            FieldSchema(name="metadata", dtype=DataType.JSON),
            FieldSchema(name="text", dtype=DataType.VARCHAR, max_length=65535),
            FieldSchema(name="summary", dtype=DataType.VARCHAR, max_length=65535),
            FieldSchema(name="vector", dtype=DataType.FLOAT_VECTOR, dim=self.dim),
            FieldSchema(name="summary_vector", dtype=DataType.FLOAT_VECTOR, dim=self.dim),
            FieldSchema(name="tags",dtype=DataType.ARRAY, element_type=DataType.VARCHAR, max_length=1024, max_capacity=100),
            FieldSchema(name="created_at", dtype=DataType.VARCHAR, max_length=64),
            FieldSchema(name="updated_at", dtype=DataType.VARCHAR, max_length=64),
        ]
        return self._ensure_collection(
            self.segment_col,
            fields,
            ["vector", "summary_vector"],
            scalar_index_fields = {
                "segment_id": "INVERTED",
                "tags": "INVERTED",
            },
        )

    def ensure_qa_collection(self) -> Collection:
        fields = [
            FieldSchema(name="pk", dtype=DataType.INT64, is_primary=True, auto_id=True),
            FieldSchema(name="qa_id", dtype=DataType.VARCHAR, max_length=256),
            FieldSchema(name="doc_id", dtype=DataType.VARCHAR, max_length=256),
            FieldSchema(name="chunk_id", dtype=DataType.VARCHAR, max_length=256),
            FieldSchema(name="question", dtype=DataType.VARCHAR, max_length=65535),
            FieldSchema(name="answer", dtype=DataType.VARCHAR, max_length=65535),
            FieldSchema(name="question_vector", dtype=DataType.FLOAT_VECTOR, dim=self.dim),
            FieldSchema(name="answer_vector", dtype=DataType.FLOAT_VECTOR, dim=self.dim),
            FieldSchema(name="metadata", dtype=DataType.JSON),
            FieldSchema(name="tags",dtype=DataType.ARRAY, element_type=DataType.VARCHAR, max_length=1024, max_capacity=100),
            FieldSchema(name="created_at", dtype=DataType.VARCHAR, max_length=64),
            FieldSchema(name="updated_at", dtype=DataType.VARCHAR, max_length=64),
        ]
        return self._ensure_collection(
            self.qa_col,
            fields,
            ["question_vector", "answer_vector"],
            scalar_index_fields = {
                "qa_id": "INVERTED",
                "tags": "INVERTED",
            },
        )

    def drop_all_collections(self) -> Dict[str, Any]:
        """
        Drop all collections associated with this domain.
        
        Returns:
            dict: Information about the deletion operation
        """
        result = {
            "domain": self.domain,
            "collections_dropped": [],
            "collections_failed": [],
        }
        
        collections_to_drop = [
            self.chunk_col,
            self.segment_col,
            self.qa_col
        ]
        
        logs.info(f"开始删除域集合 domain={self.domain} collections={collections_to_drop}")
        
        for col_name in collections_to_drop:
            try:
                if utility.has_collection(col_name):  # type: ignore
                    utility.drop_collection(col_name)  # type: ignore
                    result["collections_dropped"].append(col_name)
                    logs.info(f"Milvus 集合已删除 collection={col_name}")
                else:
                    logs.info(f"Milvus 集合不存在，跳过 collection={col_name}")
            except Exception as e:
                result["collections_failed"].append(col_name)
                logs.error(f"Milvus 集合删除失败 collection={col_name}: {e}", e)
        
        logs.info(f"域集合删除完成 domain={self.domain} dropped={len(result['collections_dropped'])} failed={len(result['collections_failed'])}")
        
        return result


class VectorStoreService:
    """
    Upsert helpers + LangChain VectorStore accessor.
    Domain-aware via CollectionsManager.
    """

    def __init__(self, conf: Configer, cm: Optional[CollectionsManager] = None, domain: Optional[str] = None) -> None:
        self.conf = conf
        self.cm = cm or CollectionsManager(conf, domain=domain)
        self.domain = self.cm.domain
        self.cm.ensure_all()
        self.dim = int((conf.find_first_value("$.milvus") or {}).get("dim", 4096))
        # 启动期幂等触发 obf 接线（IK 断言 + 码表 init；未配置 $.obf 则休眠明文）
        _obf_bootstrap(conf)

    # ---- Upsert helpers (PyMilvus)

    def _zeros(self) -> List[float]:
        return [0.0] * self.dim

    @staticmethod
    def _quote_expr_value(value: str) -> str:
        return str(value).replace("\\", "\\\\").replace('"', '\\"')

    @staticmethod
    def _batch_list(items: List[str], batch_size: int) -> List[List[str]]:
        if batch_size <= 0:
            batch_size = 100
        return [items[i:i + batch_size] for i in range(0, len(items), batch_size)]

    def _safe_delete_with_expr(self, col: Collection, expr: str, flush: bool = False) -> int:
        try:
            result = col.delete(expr)  # type: ignore
            deleted_count = 0
            for attr in ("deleted_count", "delete_count", "num_deleted", "count", "deleted_rows"):
                if hasattr(result, attr):
                    try:
                        deleted_count = int(getattr(result, attr))
                        break
                    except Exception:
                        pass
            if flush:
                try:
                    col.flush()
                except Exception:
                    pass
            return deleted_count
        except Exception as e:
            logs.error(f"Milvus delete 失败 expr={expr}: {e}", e)
            return 0

    def find_first_chunk_ticket_by_doc_id(self, doc_id: str) -> Tuple[bool, str]:
        """
        在 chunk 层按 doc_id 查找首条记录，并返回 metadata.ticket。
        """
        normalized = str(doc_id or "").strip()
        if not normalized:
            return False, ""

        try:
            col = Collection(self.cm.chunk_col)
            escaped = self._quote_expr_value(normalized)
            rows = col.query(
                expr=f'doc_id == "{escaped}"',
                output_fields=["metadata"],
                limit=1,
            )  # type: ignore
            if not rows:
                return False, ""

            metadata = (rows[0] or {}).get("metadata")
            if isinstance(metadata, dict):
                return True, str(metadata.get("ticket") or "").strip()
            if isinstance(metadata, str):
                try:
                    parsed = json.loads(metadata)
                    if isinstance(parsed, dict):
                        return True, str(parsed.get("ticket") or "").strip()
                except Exception:
                    return True, ""
            return True, ""
        except Exception as e:
            logs.error(f"按 doc_id 查询 chunk ticket 失败 domain={self.domain} doc_id={normalized}: {e}", e)
            return False, ""

    def delete_all_by_doc_id(self, doc_id: str) -> Dict[str, int]:
        """
        按 doc_id 删除该文档在 chunk/segment/qa 的所有记录。
        """
        normalized = str(doc_id or "").strip()
        result = {
            "chunk_deleted": 0,
            "segment_deleted": 0,
            "qa_deleted": 0,
        }
        if not normalized:
            return result

        escaped_doc_id = self._quote_expr_value(normalized)

        try:
            chunk_col = Collection(self.cm.chunk_col)
            segment_col = Collection(self.cm.segment_col)
            qa_col = Collection(self.cm.qa_col)

            # 先拿 chunk_id 列表用于级联清理 segment
            chunk_rows = chunk_col.query(
                expr=f'doc_id == "{escaped_doc_id}"',
                output_fields=["chunk_id"],
            )  # type: ignore
            chunk_ids = [str((r or {}).get("chunk_id") or "").strip() for r in (chunk_rows or [])]
            chunk_ids = [c for c in chunk_ids if c]

            # 删除 segment
            if chunk_ids:
                for batch in self._batch_list(chunk_ids, 200):
                    quoted = ",".join([f'"{self._quote_expr_value(x)}"' for x in batch])
                    result["segment_deleted"] += self._safe_delete_with_expr(
                        segment_col,
                        expr=f"chunk_id in [{quoted}]",
                    )

            # 删除 qa / chunk
            result["qa_deleted"] += self._safe_delete_with_expr(
                qa_col,
                expr=f'doc_id == "{escaped_doc_id}"',
            )
            result["chunk_deleted"] += self._safe_delete_with_expr(
                chunk_col,
                expr=f'doc_id == "{escaped_doc_id}"',
            )

            # 最后统一 flush
            for col in (chunk_col, segment_col, qa_col):
                try:
                    col.flush()
                except Exception:
                    pass

            logs.info(
                f"按 doc_id 删除完成 domain={self.domain} doc_id={normalized} "
                f"chunk={result['chunk_deleted']} segment={result['segment_deleted']} "
                f"qa={result['qa_deleted']}"
            )
            return result
        except Exception as e:
            logs.error(f"按 doc_id 删除失败 domain={self.domain} doc_id={normalized}: {e}", e)
            return result

    def upsert_chunks(self, items: List["ChunkUnit"], batch_size: int = 1000) -> int:
        col = Collection(self.cm.chunk_col)
        if not items:
            return 0
        
        total_inserted = 0
        
        for batch_start in range(0, len(items), batch_size):
            batch_end = min(batch_start + batch_size, len(items))
            batch_items = items[batch_start:batch_end]
            
            rows = {
                "chunk_id": [],
                "doc_id": [],
                "chunk_index": [],
                "metadata": [],
                "text": [],
                "summary": [],
                "vector": [],
                "summary_vector": [],
                "tags": [],
                "created_at": [],
                "updated_at": [],
            }
            for it in batch_items:
                et = _obf_enc(it.text or "")
                es = _obf_enc(it.summary or "")
                if et is None or es is None:
                    logs.warn(f"obf 超长跳过 chunk_id={it.chunk_id}（混淆后超 65535，禁止静默截断）")
                    continue
                rows["chunk_id"].append(it.chunk_id)
                rows["doc_id"].append(it.doc_id)
                rows["chunk_index"].append(int(it.chunk_index))
                rows["metadata"].append(it.metadata)
                rows["text"].append(et)
                rows["summary"].append(es)
                vector = list(it.vector) if it.vector else self._zeros()
                rows["vector"].append(vector)
                rows["summary_vector"].append(list(it.summary_vector) if getattr(it, "summary_vector", None) else vector)
                # tags stored as array of strings
                rows["tags"].append(_prepare_tags(it.tags))
                rows["created_at"].append(it.created_at)
                rows["updated_at"].append(it.updated_at)
            # 使用列式写入，字段顺序需与 schema 一致（排除 auto_id 主键）
            data = [
                rows["chunk_id"],
                rows["doc_id"],
                rows["chunk_index"],
                rows["metadata"],
                rows["text"],
                rows["summary"],
                rows["vector"],
                rows["summary_vector"],
                rows["tags"],
                rows["created_at"],
                rows["updated_at"],
            ]
            mr = col.insert(data)
            batch_count = mr.insert_count  # type: ignore
            total_inserted += batch_count
            logs.info(f"Milvus 批量写入完成 collection={self.cm.chunk_col} batch={batch_start // batch_size + 1} count={batch_count}")
        
        col.flush()
        return total_inserted

    def upsert_segments(self, items: List["SegmentUnit"], batch_size: int = 1000) -> int:
        col = Collection(self.cm.segment_col)
        if not items:
            return 0
        
        total_inserted = 0
        
        for batch_start in range(0, len(items), batch_size):
            batch_end = min(batch_start + batch_size, len(items))
            batch_items = items[batch_start:batch_end]
            
            rows = {
                "segment_id": [],
                "chunk_id": [],
                "segment_index": [],
                "metadata": [],
                "text": [],
                "summary": [],
                "vector": [],
                "summary_vector": [],
                "tags": [],
                "created_at": [],
                "updated_at": [],
            }
            for it in batch_items:
                et = _obf_enc(it.text or "")
                es = _obf_enc(it.summary or "")
                if et is None or es is None:
                    logs.warn(f"obf 超长跳过 segment_id={it.segment_id}（混淆后超 65535，禁止静默截断）")
                    continue
                rows["segment_id"].append(it.segment_id)
                rows["chunk_id"].append(it.chunk_id)
                rows["segment_index"].append(int(it.segment_index))
                rows["metadata"].append(it.metadata)
                rows["text"].append(et)
                rows["summary"].append(es)
                vector = list(it.vector) if it.vector else self._zeros()
                rows["vector"].append(vector)
                rows["summary_vector"].append(list(it.summary_vector) if getattr(it, "summary_vector", None) else vector)
                rows["tags"].append(_prepare_tags(it.tags))
                rows["created_at"].append(it.created_at)
                rows["updated_at"].append(it.updated_at)
            data = [
                rows["segment_id"],
                rows["chunk_id"],
                rows["segment_index"],
                rows["metadata"],
                rows["text"],
                rows["summary"],
                rows["vector"],
                rows["summary_vector"],
                rows["tags"],
                rows["created_at"],
                rows["updated_at"],
            ]
            mr = col.insert(data)
            batch_count = mr.insert_count  # type: ignore
            total_inserted += batch_count
            logs.info(f"Milvus 批量写入完成 collection={self.cm.segment_col} batch={batch_start // batch_size + 1} count={batch_count}")
        
        col.flush()
        return total_inserted

    def upsert_qa(self, items: List["QAPair"], batch_size: int = 1000) -> int:
        col = Collection(self.cm.qa_col)
        if not items:
            return 0
        
        total_inserted = 0
        
        for batch_start in range(0, len(items), batch_size):
            batch_end = min(batch_start + batch_size, len(items))
            batch_items = items[batch_start:batch_end]
            
            rows = {
                "qa_id": [],
                "doc_id": [],
                "chunk_id": [],
                "question": [],
                "answer": [],
                "question_vector": [],
                "answer_vector": [],
                "metadata": [],
                "tags": [],
                "created_at": [],
                "updated_at": [],
            }
            for it in batch_items:
                eq = _obf_enc(it.question or "")
                ea = _obf_enc(it.answer or "")
                if eq is None or ea is None:
                    logs.warn(f"obf 超长跳过 qa_id={it.qa_id}（混淆后超 65535，禁止静默截断）")
                    continue
                rows["qa_id"].append(it.qa_id)
                rows["doc_id"].append(it.doc_id or "")
                rows["chunk_id"].append(it.chunk_id or "")
                rows["question"].append(eq)
                rows["answer"].append(ea)
                rows["question_vector"].append(list(it.question_vector) if it.question_vector else self._zeros())
                rows["answer_vector"].append(list(it.answer_vector) if it.answer_vector else self._zeros())
                rows["metadata"].append(it.metadata)
                rows["tags"].append(_prepare_tags(it.tags))
                rows["created_at"].append(it.created_at)
                rows["updated_at"].append(it.updated_at)
            data = [
                rows["qa_id"],
                rows["doc_id"],
                rows["chunk_id"],
                rows["question"],
                rows["answer"],
                rows["question_vector"],
                rows["answer_vector"],
                rows["metadata"],
                rows["tags"],
                rows["created_at"],
                rows["updated_at"],
            ]
            mr = col.insert(data)
            batch_count = mr.insert_count  # type: ignore
            total_inserted += batch_count
            logs.info(f"Milvus 批量写入完成 collection={self.cm.qa_col} batch={batch_start // batch_size + 1} count={batch_count}")
        
        col.flush()
        return total_inserted

    def get_vectorstore(self, collection_name: str, embed_service: EmbeddingService):
        """
        Return a LangChain Milvus VectorStore instance bound to given collection.
        Useful for retrieval/search phases.
        """
        emb = EmbeddingsAdapter(embed_service)
        milvus_cfg: Dict[str, Any] = self.conf.find_first_value("$.milvus") or {}
        alias, kwargs = _parse_milvus_conn(milvus_cfg)

        # langchain community milvus supports 'connection_args' or 'host/port'
        host = kwargs.get("host", "127.0.0.1")
        port = kwargs.get("port", "19530")

        try:
            # community API
            vs = MilvusVectorStore(
                embedding_function=emb,
                collection_name=collection_name,
                connection_args={"host": host, "port": port},
                consistency_level="Strong",
            )
        except TypeError:
            # alt signature (langchain-milvus)
            vs = MilvusVectorStore(
                embedding_function=emb,
                collection_name=collection_name,
                connection_args={"host": host, "port": port},
            )
        return vs

    def get_vectorstore_by_type(self, level: str, embed_service: "EmbeddingService"):
        """
        Convenience to open vector store by logical type name: chunk/segment/qa.
        """
        name_map = {
            "chunk": self.cm.chunk_col,
            "segment": self.cm.segment_col,
            "qa": self.cm.qa_col,
        }
        level = (level or "").strip().lower()
        if level not in name_map:
            raise ValueError(f"unknown level: {level}")
        return self.get_vectorstore(name_map[level], embed_service)

    @staticmethod
    def _extract_file_name_from_metadata(metadata: Any) -> str:
        if isinstance(metadata, dict):
            return str(metadata.get("filename") or metadata.get("file_name") or "").strip()
        if isinstance(metadata, str):
            raw = metadata.strip()
            if not raw:
                return ""
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return str(parsed.get("filename") or parsed.get("file_name") or "").strip()
            except Exception:
                return ""
        return ""

    @staticmethod
    def _iter_query_rows(col: Collection, output_fields: List[str], batch_size: int = 1000):
        """
        优先使用 query_iterator 分批遍历；若不支持则回退为单次 query。
        """
        try:
            if hasattr(col, "query_iterator"):
                iterator = col.query_iterator(
                    batch_size=batch_size,
                    expr="pk >= 0",
                    output_fields=output_fields,
                )
                try:
                    while True:
                        rows = iterator.next()
                        if not rows:
                            break
                        for row in rows:
                            yield row
                    return
                finally:
                    if hasattr(iterator, "close"):
                        iterator.close()
        except Exception:
            pass

        rows = col.query(expr="pk >= 0", output_fields=output_fields)  # type: ignore
        for row in rows or []:
            yield row

    def list_files_from_chunk_layer(self, batch_size: int = 1000, include_tags: bool = False) -> List[Dict[str, Any]]:
        """
        从当前 domain 的 Milvus chunk 层遍历并聚合文件列表。

        返回每条记录包含：doc_id, file_name, chunk_count, created_at, updated_at。
        include_tags=True 时额外返回 tags（聚合为该文件所有 chunk 的标签去重并集）。
        """
        try:
            if not utility.has_collection(self.cm.chunk_col):  # type: ignore
                logs.info(f"chunk collection 不存在 domain={self.domain} collection={self.cm.chunk_col}")
                return []

            col = Collection(self.cm.chunk_col)
            output_fields = ["doc_id", "metadata", "created_at", "updated_at"]
            if include_tags:
                output_fields.append("tags")

            file_map: Dict[str, Dict[str, Any]] = {}

            def _to_number(value: Any):
                if value is None:
                    return None
                if isinstance(value, (int, float)):
                    return float(value)
                text = str(value).strip()
                if not text:
                    return None
                try:
                    return float(text)
                except Exception:
                    return None

            def _is_less(a: Any, b: Any) -> bool:
                na = _to_number(a)
                nb = _to_number(b)
                if na is not None and nb is not None:
                    return na < nb
                return str(a) < str(b)

            def _is_greater(a: Any, b: Any) -> bool:
                na = _to_number(a)
                nb = _to_number(b)
                if na is not None and nb is not None:
                    return na > nb
                return str(a) > str(b)

            for row in self._iter_query_rows(col, output_fields=output_fields, batch_size=batch_size):
                doc_id = str(row.get("doc_id") or "").strip()
                file_name = self._extract_file_name_from_metadata(row.get("metadata"))
                created_at = row.get("created_at")
                updated_at = row.get("updated_at")
                if not file_name:
                    file_name = doc_id or ""
                if not file_name and not doc_id:
                    continue

                key = doc_id or file_name
                if key not in file_map:
                    file_map[key] = {
                        "doc_id": doc_id,
                        "file_name": file_name,
                        "chunk_count": 0,
                        "created_at": created_at,
                        "updated_at": updated_at,
                        "tags": [],
                    }

                item = file_map[key]
                item["chunk_count"] = int(item.get("chunk_count") or 0) + 1

                if include_tags:
                    row_tags = row.get("tags")
                    if row_tags:
                        try:
                            existing = item.get("tags") or []
                            for t in row_tags:
                                ts = str(t).strip()
                                if ts and ts not in existing:
                                    existing.append(ts)
                            item["tags"] = existing
                        except Exception:
                            pass

                old_created_at = item.get("created_at")
                if old_created_at is None or (created_at is not None and _is_less(created_at, old_created_at)):
                    item["created_at"] = created_at

                old_updated_at = item.get("updated_at")
                if old_updated_at is None or (updated_at is not None and _is_greater(updated_at, old_updated_at)):
                    item["updated_at"] = updated_at

            return sorted(
                list(file_map.values()),
                key=lambda x: (
                        -(_to_number(x.get("updated_at")) or 0),
                    str(x.get("file_name") or ""),
                ),
            )
        except Exception as e:
            logs.error(f"Milvus chunk 文件列表查询失败 domain={self.domain} collection={self.cm.chunk_col}: {str(e)}", e)
            return []


    def list_all_qa(self) -> List[Dict[str, Any]]:
        """
        Query and return all records from the QA collection as a list of dicts.
        Metadata JSON strings are parsed into Python objects when possible.
        """
        col = Collection(self.cm.qa_col)
        try:
            output_fields = [
                "qa_id",
                "doc_id",
                "chunk_id",
                "question",
                "answer",
                "question_vector",
                "answer_vector",
                "metadata",
                "tags",
                "created_at",
                "updated_at",
            ]
            # Use a broad expression to fetch all rows; pk is the auto_id primary key.
            expr = "pk >= 0"
            rows = col.query(expr, output_fields=output_fields)  # type: ignore
            result: List[Dict[str, Any]] = []
            for r in rows:
                raw_meta = r.get("metadata", "") or ""
                try:
                    parsed_meta = json.loads(raw_meta) if raw_meta else {}
                except Exception:
                    parsed_meta = raw_meta
                result.append(
                    {
                        "qa_id": r.get("qa_id"),
                        "doc_id": r.get("doc_id"),
                        "chunk_id": r.get("chunk_id"),
                        "question": r.get("question"),
                        "answer": r.get("answer"),
                        "question_vector": r.get("question_vector"),
                        "answer_vector": r.get("answer_vector"),
                        "metadata": parsed_meta,
                        "tags": r.get("tags"),
                        "created_at": r.get("created_at"),
                        "updated_at": r.get("updated_at"),
                    }
                )
            return result
        except Exception as e:
            logs.error(f"Milvus QA 查询失败 collection={self.cm.qa_col}：{str(e)}", e)
            return []
        
    def _delete_by_filter_level(self, level: str, filters: Filters) -> int:
        """
        Internal helper — delete records for a single logical level (chunk/segment/qa).
        Returns numeric deleted count when available, otherwise 0.
        """
        if not filters:
            return 0

        name_map = {
            "chunk": self.cm.chunk_col,
            "segment": self.cm.segment_col,
            "qa": self.cm.qa_col,
        }
        col_name = name_map.get(level)
        if not col_name:
            logs.warn(f"_delete_by_filter_level: unknown level={level}")
            return 0

        expr = FilterBuilder.toExpr(filters, level)
        if not expr:
            logs.info(f"_delete_by_filter_level: level={level} -> no expression generated, skip")
            return 0

        try:
            col = Collection(col_name)
            result = col.delete(expr)  # type: ignore
            # Try extracting deleted count from result if driver provides it
            deleted_count = None
            for attr in ("deleted_count", "delete_count", "num_deleted", "count", "deleted_rows"):
                if hasattr(result, attr):
                    try:
                        deleted_count = int(getattr(result, attr))
                        break
                    except Exception:
                        pass

            if deleted_count is None:
                logs.info(f"_delete_by_filter_level: level={level} expr={expr} deleted_count=unknown result={str(result)}")
                deleted_count = 0
            else:
                logs.info(f"_delete_by_filter_level: level={level} expr={expr} deleted_count={deleted_count}")

            try:
                col.flush()
            except Exception as e:
                logs.warn(f"_delete_by_filter_level: flush failed for collection={col_name} : {e}")

            return deleted_count
        except Exception as e:
            logs.error(f"_delete_by_filter_level: level={level} expr={expr} failed: {e}", e)
            return 0

    def delete_by_filter(self, filters: Filters) -> int:
        """
        Public: delete records matching Filters across all logical levels:
        chunk, segment, qa.

        Returns the sum of deleted counts where available.
        """
        if not filters:
            logs.info("delete_by_filter: no filters provided -> nothing to delete")
            return 0

        total_deleted = 0
        for level in ("chunk", "segment", "qa"):
            try:
                total_deleted += self._delete_by_filter_level(level, filters)
            except Exception as e:
                logs.error(f"delete_by_filter: internal delete failed for level={level} : {e}", e)
                # continue with other levels

        logs.info(f"delete_by_filter: total_deleted={total_deleted}")
        return total_deleted

    def delete_by_filenames_and_tags(self, filenames: Optional[List[str]] = None, tags: Optional[List[str]] = None) -> int:
        """
        Convenience: delete records that match any of the given filenames and (optionally) tags.
        - filenames: list of filenames (with or without extension). Matches multiple extensions automatically.
        - tags: optional list of tags to AND with filename filter (i.e. filename AND tags).

        This builds a Filters instance (using FilterBuilder.build_filename_filter) and delegates to
        delete_by_filter across all logical collections.
        Returns the sum of deleted counts where available.
        """
        if not filenames and not tags:
            logs.info("delete_by_filenames_and_tags: no filenames or tags provided -> nothing to delete")
            return 0

        # Build combined Filters (filename + tags) using FilterBuilder helper
        filters_built = FilterBuilder.build_filters_from_filenames_and_tags(filenames=filenames or [], tags=tags or [])


        # If neither milvus_filter nor tags present, nothing to delete
        if not getattr(filters_built, "milvus_filter", None) and not getattr(filters_built, "tags", None):
            logs.info("delete_by_filenames_and_tags: unable to construct filter -> nothing to delete")
            return 0

        logs.info(f"delete_by_filenames_and_tags: filenames={filenames} tags={tags}")
        return self.delete_by_filter(filters_built)
