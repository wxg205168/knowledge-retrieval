from __future__ import annotations

import time
from commons import logs
from typing import Any, Dict, List, Optional

import requests
from commons.confs import Configer


class EmbeddingService:
    """
    HTTP embedding client using config.embedding {url, model}.

    - Batch support with simple rate limiting
    - Dimension check using config.milvus.dim (default 4096)
    - Returns List[List[float]] in the same order as inputs
    """

    def __init__(
        self,
        conf: Configer,
        batch_size: int = 2,
        tpm_wait_sec_every_request: float = 0.0,
        timeout_sec: float = 60.0,
    ) -> None:
        self.conf = conf
        emb_cfg: Dict[str, Any] = conf.find_first_value("$.embedding") or {}
        self.url: str = emb_cfg.get("url") or ""
        self.model: str = emb_cfg.get("model") or ""
        self.api_key: str = emb_cfg.get("api_key") or ""
        if not self.url:
            raise ValueError("embedding.url must be configured")
        if not self.api_key:
            raise ValueError("embedding.api_key must be configured")

        milvus_cfg: Dict[str, Any] = conf.find_first_value("$.milvus") or {}
        self.expected_dim: int = int(milvus_cfg.get("dim", 4096))

        self.batch_size = int(batch_size)
        self.timeout_sec = float(timeout_sec)
        # allow override by config if provided
        self.tpm_wait_sec_every_request = float(
            emb_cfg.get("tpm_wait_sec_every_request", tpm_wait_sec_every_request)
        )
        # logs.info(f"EmbeddingService 初始化 url={self.url} 模型={self.model} 向量维度={self.expected_dim} 批大小={self.batch_size} 超时秒={self.timeout_sec} 每次请求等待秒={self.tpm_wait_sec_every_request}")

    def embed_texts(self, texts: List[str]) -> List[List[float]]:
        """
        Embed a list of texts. Preserves input order.
        """
        logs.info(f"开始向量化，文本数量={len(texts)} 批大小={self.batch_size}")
        if not texts:
            return []
        results: List[List[float]] = []
        for i in range(0, len(texts), self.batch_size):
            batch = texts[i : i + self.batch_size]
            batch_embeds = self._request_embeddings(batch)
            results.extend(batch_embeds)
            if self.tpm_wait_sec_every_request > 0:
                time.sleep(self.tpm_wait_sec_every_request)
        return results

    def embed_texts_concurrent(self, text_groups: List[List[str]], max_workers: int = 4) -> List[List[List[float]]]:
        """
        Embed multiple independent text groups in parallel.
        Each group is embedded sequentially (batched), but groups run concurrently.

        Args:
            text_groups: List of text lists, each to be embedded independently.
            max_workers: Thread pool size (default 4, capped to [1,16]).

        Returns:
            List of embedding lists, one per input group, in the same order.
        """
        if not text_groups:
            return []
        from concurrent.futures import ThreadPoolExecutor, as_completed

        workers = min(16, max(1, max_workers))
        results: List[Optional[List[List[float]]]] = [None] * len(text_groups)

        def _embed_group(idx: int, texts: List[str]):
            return idx, self.embed_texts(texts)

        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = [ex.submit(_embed_group, i, g) for i, g in enumerate(text_groups) if g]
            for fut in as_completed(futures):
                idx, vecs = fut.result()
                results[idx] = vecs

        # Fill None for empty groups
        return [r if r is not None else [] for r in results]

    def embed_pairs(self, questions: List[str], answers: List[str]) -> Dict[str, List[List[float]]]:
        """
        Convenience for QA embedding. Lengths should match.
        """
        if len(questions) != len(answers):
            raise ValueError("questions and answers must have the same length")
        q_embeds = self.embed_texts(questions)
        a_embeds = self.embed_texts(answers)
        return {"question": q_embeds, "answer": a_embeds}

    def _request_embeddings(self, inputs: List[str]) -> List[List[float]]:
        """
        POST to embedding endpoint. Compatible with OpenAI-like /v1/embeddings responses:
        { "data": [ {"embedding":[...]} , ... ] }
        """
        try:
            payload = {"input": inputs}
            if self.model:
                payload["model"] = self.model
            if self.expected_dim:
                payload["dimensions"] = self.expected_dim
            headers = {"Content-Type": "application/json"}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"
            t0 = time.time()
            resp = requests.post(self.url, json=payload, headers=headers, timeout=self.timeout_sec)
            resp.raise_for_status()
            took_ms = int((time.time() - t0) * 1000)
            data = resp.json() or {}
            arr = data.get("data") or []
            logs.info(f"向量化 HTTP 成功 status={resp.status_code} 耗时ms={took_ms} 输入条数={len(inputs)} 返回条数={len(arr)}")
            # Extract and validate dimension
            out: List[List[float]] = []
            for item in arr:
                emb = item.get("embedding")
                if not isinstance(emb, list) or not emb:
                    raise ValueError("无效的向量结果项")
                if self.expected_dim and len(emb) != self.expected_dim:
                    raise ValueError(f"向量维度不匹配: 实际 {len(emb)}, 期望 {self.expected_dim}")
                out.append([float(x) for x in emb])
            if len(out) != len(inputs):
                raise ValueError(f"向量数量不匹配: 实际 {len(out)}, 期望 {len(inputs)}")
            return out
        except Exception as e:
            logs.error(f"发生错误：{str(e)}", e)
            raise
# Adapter to expose project EmbeddingService to LangChain-style callers
class EmbeddingsAdapter:
    """
    Minimal LangChain Embeddings adapter wrapping our EmbeddingService to satisfy VectorStore.
    Adapter that exposes embed_documents(texts) and embed_query(text)
    backed by the project's EmbeddingService.
    """

    def __init__(self, svc: EmbeddingService):
        self.svc = svc

    def embed_documents(self, texts: List[str]) -> List[List[float]]:
        return self.svc.embed_texts(texts)

    def embed_query(self, text: str) -> List[float]:
        arr = self.svc.embed_texts([text]) if text else []
        return arr[0] if arr else []
