# -*- coding: utf-8 -*-
"""
Query Rewrite Agent
===================

当首次召回质量不足时，把原问题改写成若干等价/多角度的替代检索问题，
用于在重试轮中扩大召回。独立实现，不复用 AgenticRecaller 的私有方法，
避免影响 legacy `/plugin/rag/recall` 链路。

LLM 不可用时返回空列表，调用方据此回退为仅用原问题重试（不阻断主流程）。
"""
from __future__ import annotations

import json
from typing import List, Optional

from commons import logs
from commons.confs import Configer

try:
    from langchain_core.messages import SystemMessage, HumanMessage
    _LC_OK = True
except Exception:
    SystemMessage = None  # type: ignore
    HumanMessage = None  # type: ignore
    _LC_OK = False


class QueryRewriter:
    """问题改写智能体：基于 LLM 生成多角度替代检索问题。"""

    def __init__(self, conf: Optional[Configer] = None, config_key: str = "agentic_rag.rewriter"):
        self._conf = conf or Configer()
        cfg = self._conf.find_first_value(f"$.{config_key}") or {}
        self._num = int(cfg.get("num_alternatives", 3))
        self._enabled = bool(cfg.get("enabled", True))
        self._llm = None
        if self._enabled and _LC_OK:
            try:
                from rag.llm_client import get_chat_openai_with_json_retry
                self._llm = get_chat_openai_with_json_retry(self._conf)
            except Exception as e:
                logs.warn(f"QueryRewriter: LLM 客户端构建失败，改写将返回空：{e}")
                self._llm = None

    def rewrite(self, query: str, num: Optional[int] = None) -> List[str]:
        """
        生成替代检索问题列表（不含原问题）。

        失败/无 LLM 时返回空列表。调用方应自行保留原问题参与重试召回。
        """
        q = (query or "").strip()
        if not q or self._llm is None:
            return []
        n = int(num or self._num)

        guide = (
            "你是检索问题改写助手。给定一个知识库检索问题，请从不同角度生成不超过 "
            f"{n} 个等价的替代检索问题，用于在证券业务规则知识库中召回更多相关内容。\n"
            "- 保留原问题核心意图，变换表述、视角或拆解子问题；\n"
            '- 严格返回一个 JSON 字符串数组，例如 ["改写问题1","改写问题2"]，不要包含其它说明。\n'
            "- 问题文本中的双引号请用 \\\" 转义，确保 JSON 可解析。"
        )
        user = f"原问题：{q}"
        try:
            parsed = self._llm.invoke([SystemMessage(content=guide), HumanMessage(content=user)])
        except Exception as e:
            logs.warn(f"QueryRewriter: LLM 改写失败：{e}")
            return []

        if isinstance(parsed, list):
            alts = [str(x).strip() for x in parsed if str(x).strip()]
            # 去掉与原问题完全相同的项
            alts = [a for a in alts if a != q]
            logs.info(f"QueryRewriter: query={q!r} -> {len(alts)} alternatives")
            return alts[:n]
        logs.warn(f"QueryRewriter: LLM 返回非数组，parsed_preview={str(parsed)[:200]}")
        return []