# -*- coding: utf-8 -*-
"""
Reranker helper class extracted from rag_resource.py to centralize rerank API calls.
"""
import time
import logging
from typing import List, Optional, Any, Dict
import requests


class RerankerConfig:
    def __init__(self, endpoint: str, timeout: float = 5.0, api_key: Optional[str] = None, max_retries: int = 2, model: Optional[str] = None):
        self.rerank_endpoint = endpoint
        self.rerank_timeout = timeout
        self.rerank_api_key = api_key
        self.rerank_max_retries = max_retries
        # Phase 5:qwen3-rerank 等 compatible-api 端点要求请求体带 model 字段；
        # 留空时发通用 {query, documents} 体（兼容自托管/OpenAI-like rerank 端点）。
        self.rerank_model = model


class Reranker:
    """
    Encapsulates calling an external rerank service with retries and response parsing.

    Usage:
        cfg = RerankerConfig(endpoint, timeout, api_key, max_retries)
        r = Reranker(cfg)
        scores = r.rerank(query, documents)
    """

    def __init__(self, config: RerankerConfig):
        self.config = config

    def _parse_response(self, resp_json: Any) -> Optional[List[Dict[str, Any]]]:
        """
        Normalize various reranker response shapes into a list of dicts:
        [{ 'index': int, 'text': str|None, 'relevance_score': float|None }, ...]
        """
        def _extract_item(item: Any, fallback_index: int) -> Dict[str, Any]:
            if isinstance(item, dict):
                idx = item.get("index", fallback_index)
                # document can be a dict or str depending on provider
                doc = item.get("document")
                text = item.get("text")
                if text is None:
                    if isinstance(doc, dict):
                        text = doc.get("text") or doc.get("content") or doc.get("page_content")
                    elif isinstance(doc, str):
                        text = doc
                score = (
                    item.get("relevance_score")
                    or item.get("score")
                    or item.get("rerank_score")
                    or item.get("similarity")
                )
            elif isinstance(item, (int, float)):
                idx = fallback_index
                text = None
                score = float(item)
            else:
                idx = fallback_index
                text = None
                score = None

            try:
                score = float(score) if score is not None else None
            except Exception:
                score = None

            try:
                idx = int(idx) if idx is not None else fallback_index
            except Exception:
                idx = fallback_index

            return {"index": idx, "text": text, "relevance_score": score}

        if isinstance(resp_json, dict):
            # Dashscope 风格:{"output": {"results": [ {index, relevance_score}, ... ]}}
            if "output" in resp_json and isinstance(resp_json["output"], dict) \
                    and "results" in resp_json["output"] and isinstance(resp_json["output"]["results"], list):
                return [_extract_item(item, i) for i, item in enumerate(resp_json["output"]["results"])]
            # Preferred OpenAI-like: {"results": [ {index, document:{text}, relevance_score}, ... ]}
            if "results" in resp_json and isinstance(resp_json["results"], list):
                return [_extract_item(item, i) for i, item in enumerate(resp_json["results"])]

            # Some providers: {"data": [ {index?, text?, score?}, ... ]}
            if "data" in resp_json and isinstance(resp_json["data"], list):
                return [_extract_item(item, i) for i, item in enumerate(resp_json["data"])]

            # Score-only array: {"scores": [0.8, 0.7, ...]}
            if "scores" in resp_json and isinstance(resp_json["scores"], list):
                return [_extract_item(s, i) for i, s in enumerate(resp_json["scores"])]

        # Plain list responses: [ {index,text,score?} | number, ... ]
        if isinstance(resp_json, list):
            return [_extract_item(item, i) for i, item in enumerate(resp_json)]

        return None

    def rerank(self, query: str, documents: List[str]) -> Optional[List[Dict[str, Any]]]:
        """
        Call the rerank endpoint with retries and exponential backoff.
        Returns a list of dicts (index, text, relevance_score) or None if unsuccessful.
        """
        parsed_items: Optional[List[Dict[str, Any]]] = None
        for attempt in range(self.config.rerank_max_retries + 1):
            try:
                headers = {"Content-Type": "application/json"}
                if getattr(self.config, "rerank_api_key", None):
                    headers["Authorization"] = f"Bearer {self.config.rerank_api_key}"
                # 请求体：配了 model 走 qwen3-rerank compatible-api 扁平结构
                # {model, query, documents, top_n?}；否则发通用 {query, documents}。
                payload: Dict[str, Any] = {"query": query, "documents": documents}
                if getattr(self.config, "rerank_model", None):
                    payload["model"] = self.config.rerank_model
                response = requests.post(
                    self.config.rerank_endpoint,
                    json=payload,
                    headers=headers,
                    timeout=self.config.rerank_timeout,
                )
                response.raise_for_status()
                resp_json = response.json()

                parsed_items = self._parse_response(resp_json)

                if parsed_items:
                    normalized: List[Dict[str, Any]] = []
                    for i, item in enumerate(parsed_items):
                        idx = item.get("index", i)
                        text = item.get("text")
                        score = item.get("relevance_score")
                        # Fill text from original documents when missing
                        try:
                            idx_int = int(idx)
                        except Exception:
                            idx_int = i
                        if text is None and 0 <= idx_int < len(documents):
                            text = documents[idx_int]
                        try:
                            score = float(score) if score is not None else None
                        except Exception:
                            score = None
                        normalized.append({"index": idx_int, "text": text, "relevance_score": score})

                    # At least one valid score is required to consider success
                    if any(it["relevance_score"] is not None for it in normalized):
                        return normalized

            except requests.exceptions.RequestException as e:
                logging.debug(f"Rerank attempt {attempt+1} request failed: {e}")

            if attempt < self.config.rerank_max_retries:
                delay = self.config.rerank_timeout * (2 ** attempt)
                time.sleep(min(delay, self.config.rerank_timeout * 4))

        return None