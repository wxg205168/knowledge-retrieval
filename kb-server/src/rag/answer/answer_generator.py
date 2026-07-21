# -*- coding: utf-8 -*-
"""
AnswerGenerator —— RAG 的 Generation 步

消费 AgenticRAGOrchestrator 已 LLM 判过相关的 kept 候选，分配引用号 [1]..[n]，
用 LLM 流式生成带行内引用的自然语言回答；生成后做纯规则忠实度审计
（无引用 / 越界引用的句子标黄），不引入二次 LLM 调用。

设计要点：
- 仅依赖 get_chat_openai（langchain ChatOpenAIEx），不可用时 enabled=False，调用方降级。
- 流式：llm.stream(messages) 逐 token → on_chunk(text)，由 answer_stream_capture 落 Redis。
- 引用号幻觉兜底：audit 只接受 1..n 内的编号，越界 / 缺失句进 unsupported_sentences。
"""
from __future__ import annotations

import re
import time
from typing import Any, Callable, Dict, List, Optional

from commons import logs
from commons.confs import Configer

try:
    from langchain_core.messages import SystemMessage, HumanMessage
    _LC_OK = True
except Exception:  # pragma: no cover
    SystemMessage = None  # type: ignore
    HumanMessage = None  # type: ignore
    _LC_OK = False


_SYSTEM_PROMPT = (
    "你是知识库问答助手。请严格依据下方【知识库证据】回答用户问题，"
    "每个陈述句末尾用 [n] 标注其引用的证据编号（n 为证据前的编号），"
    "可在一句末尾引用多个编号如 [1][3]。"
    "若证据不足以回答，直接回复「知识库中未找到相关依据」，禁止编造或引用证据外的信息。"
    "回答用中文，条理清晰，先给结论再展开依据。"
)

# 表格类系统提示：要求 LLM 据结构化证据输出 markdown pipe 表（由最终 LLM 生成，非代码模板）
# - table_testcase：| # | 场景 | 目的 | 前提 | 步骤 | 预期 |，仅出现的字段做列、固定顺序，每步一行字段重复，
#   # 列填引用编号 [n]；单元格内多行用 <br> 折行，| 转义为 \|。
# - table_api/table_mapping/table_qa：各知识类型列定义。
# - count：自然语言复述计数 + 按域 + 样本引用，不列表。
_TABLE_TESTCASE_PROMPT = (
    "你是知识库问答助手。用户要查看测试用例，请严格依据下方【知识库证据】中每个用例的结构化字段，"
    "输出 markdown pipe 表格作为答案。\n"
    "表头固定为：| # | 场景 | 目的 | 前提 | 步骤 | 预期 |（仅保留证据里实际出现的字段做列，按 场景/目的/前提/步骤/预期 顺序）。\n"
    "每个用例的每个步骤占一行，场景/目的/前提等字段在每行重复；# 列填该用例的证据编号 [n]。\n"
    "单元格内若有多行（多个子步骤/预期），用 <br> 折行写在同一单元格内，绝不换行破坏表格；"
    "单元格内的 | 转义为 \\|。\n"
    "示例：\n"
    "| # | 场景 | 目的 | 前提 | 步骤 | 预期 |\n"
    "| --- | --- | --- | --- | --- | --- |\n"
    "| [1] | 普通交易买入 | 验证买入流程 | 账户有余额 | 1. 输入委托 | 回报确认 |\n"
    "| [2] | 普通交易买入 | 验证买入流程 | 账户有余额 | 2. 撮合 | 成交 |\n"
    "若检索总数大于实际列出的条数，首句用一行说明「共 N 条，以下列出前 K 条，完整列表见证据区」。\n"
    "只能依据给定证据，不得编造用例或字段；用中文。"
)
_TABLE_API_PROMPT = (
    "你是知识库问答助手。用户要查看接口条目，请严格依据下方【知识库证据】输出 markdown pipe 表格。"
    "表头：| # | 接口类型 | 标题/说明 |（# 列填证据编号 [n]）。"
    "单元格内多行用 <br> 折行，| 转义为 \\|。只能依据证据，不得编造；用中文。"
)
_TABLE_MAPPING_PROMPT = (
    "你是知识库问答助手。用户要查看表/字段映射，请严格依据下方【知识库证据】输出 markdown pipe 表格。"
    "表头：| # | 表 | 字段 | 说明 |（# 列填证据编号 [n]）；无对应列则省略该列。"
    "单元格内多行用 <br> 折行，| 转义为 \\|。只能依据证据，不得编造；用中文。"
)
_TABLE_QA_PROMPT = (
    "你是知识库问答助手。用户要查看问答条目，请严格依据下方【知识库证据】输出 markdown pipe 表格。"
    "表头：| # | 问题 | 回答 |（# 列填证据编号 [n]）。"
    "单元格内多行用 <br> 折行，| 转义为 \\|。只能依据证据，不得编造；用中文。"
)
_COUNT_PROMPT = (
    "你是知识库问答助手。下方【知识库证据】给出一次计数检索的结果（总数 / 按域 / 样本编号）。"
    "请用一句中文如实复述该计数结果，并在句末引用样本编号 [n]；不得编造数字或样本，不得列表。"
)

_ANSWER_FORM_PROMPT = {
    "prose": _SYSTEM_PROMPT,
    "table_testcase": _TABLE_TESTCASE_PROMPT,
    "table_api": _TABLE_API_PROMPT,
    "table_mapping": _TABLE_MAPPING_PROMPT,
    "table_qa": _TABLE_QA_PROMPT,
    "count": _COUNT_PROMPT,
}


# 直答系统提示：不依赖任何外部知识库证据，由大模型直接处理用户问题
_DIRECT_SYSTEM_PROMPT = (
    "你是通用智能助手。请直接回答用户问题，用中文，条理清晰，先给结论再展开。"
    "本回答不依赖任何外部知识库证据，按你的通用知识作答；"
    "若涉及时效性、内部规则或需精确引用的场景，请提示用户以知识库检索结果为准。"
)


def _build_context(citations: List[Dict[str, Any]]) -> str:
    """组装 [n] {domain} {filename}\\n{content} 形式的证据块。"""
    parts: List[str] = []
    for c in citations:
        n = c.get("n")
        # 展示边界用中文显示名(domain_name),内部键仍用 code(domain)
        domain = c.get("domain_name") or c.get("domain") or ""
        fname = c.get("filename") or ""
        content = (c.get("content") or "").strip()
        if not content:
            continue
        head = f"[{n}]"
        if fname or domain:
            head += f" {domain} {fname}".rstrip()
        parts.append(f"{head}\n{content}")
    return "\n\n".join(parts)


def _tc_fields_block(c: Dict[str, Any]) -> str:
    """testcase 结构化字段块：[n] 场景:… / 目的:… / 前提:… / 步骤:… / 预期:…。
    供 table_testcase 意图让 LLM 据结构化字段建表，降低从 raw content 抽取的幻觉。"""
    n = c.get("n")
    labels = ["场景", "目的", "前提", "步骤", "预期"]
    tcf = c.get("tc_fields") or []
    fmap = {str(f.get("label") or ""): str(f.get("value") or "") for f in tcf if isinstance(f, dict)}
    if not fmap:
        # 无结构化字段：退回 raw content
        return f"[{n}]\n{(c.get('content') or '').strip()}"
    segs = [f"[{n}]"]
    for lab in labels:
        v = fmap.get(lab, "")
        if v:
            segs.append(f"{lab}: {v}")
    return "\n".join(segs)


def _build_testcase_context(citations: List[Dict[str, Any]]) -> str:
    """testcase 意图上下文：每条用例输出结构化字段块（按 case_id 聚合到一起，便于 LLM 建多步表）。"""
    parts: List[str] = []
    for c in citations:
        block = _tc_fields_block(c)
        if block:
            parts.append(block)
    return "\n\n".join(parts)


class AnswerGenerator:
    def __init__(self, conf: Optional[Configer] = None, config_key: str = "answer") -> None:
        self._conf = conf or Configer()
        cfg = self._conf.find_first_value(f"$.{config_key}") or {}
        self._enabled = bool(cfg.get("enabled", True))
        self._max_context_chunks = int(cfg.get("max_context_chunks", 8))
        self._temperature = float(cfg.get("generation_temperature", 0.3))
        self._llm = None
        if self._enabled and _LC_OK:
            try:
                from rag.llm_client import get_chat_openai
                self._llm = get_chat_openai(
                    self._conf,
                    model_config_key="llm-model-text-default",
                    request_timeout=120,
                    max_completion_tokens=2048,
                )
                if self._llm is not None:
                    # 生成回答倾向略高温度以更自然，但仍偏低保忠实
                    try:
                        self._llm.temperature = self._temperature
                    except Exception:
                        pass
            except Exception as e:
                logs.warn(f"AnswerGenerator: LLM 客户端构建失败：{e}")
                self._llm = None
        if self._llm is None:
            self._enabled = False

    @property
    def enabled(self) -> bool:
        return self._enabled

    def generate_stream(
        self,
        query: str,
        citations: List[Dict[str, Any]],
        on_chunk: Callable[[str], None],
        answer_form: str = "prose",
        retrieval_total: Optional[int] = None,
        max_context_chunks: Optional[int] = None,
        context_note: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        流式生成回答（最终大模型处理环节）。输入 = 用户问题 + 检索结果(citations)。
        answer_form 决定输出形态：prose / table_testcase / table_api / table_mapping / table_qa / count。
        retrieval_total 为检索总数；大于实际送入条数时，提示 LLM 在首句声明"共 N 条，列出前 K 条"。
        context_note 为附加上下文说明（如计数意图的"共 N 条/按域"），原样追加到证据后。
        max_context_chunks 覆盖默认截断上限（列举意图传入更大值）。
        on_chunk 对每个 token 片段回调一次。返回 {answer_full, generation_ms, valid_count, error?}。
        """
        t0 = time.time()
        if not self._enabled or self._llm is None:
            return {"answer_full": "", "generation_ms": 0, "error": "answer generation 未启用（LLM 不可用）"}
        q = (query or "").strip()
        if not q:
            return {"answer_full": "", "generation_ms": 0, "error": "query 为空"}

        form = answer_form if answer_form in _ANSWER_FORM_PROMPT else "prose"
        cap = int(max_context_chunks) if max_context_chunks else self._max_context_chunks
        # 截断上下文（citations 已按分数/给定顺序排序）
        ctx_items = citations[:cap]
        if not ctx_items:
            return {"answer_full": "知识库中未找到相关依据。", "generation_ms": 0}

        # testcase 表格意图：用结构化字段块建表，降低从 raw content 抽取的幻觉
        if form == "table_testcase":
            context = _build_testcase_context(ctx_items)
        else:
            context = _build_context(ctx_items)
        valid_count = len(ctx_items)

        # 大列表：retrieval_total > 实际列出条数 → 提示首句声明
        total_note = ""
        if retrieval_total is not None and int(retrieval_total) > valid_count:
            total_note = f"\n\n【补充说明】本次检索共 {int(retrieval_total)} 条，实际下方证据仅列出前 {valid_count} 条。请在答案首句声明「共 {int(retrieval_total)} 条，以下列出前 {valid_count} 条，完整列表见证据区」。"
        if context_note:
            total_note = f"{total_note}\n\n{context_note}"

        sys_prompt = _ANSWER_FORM_PROMPT[form]
        messages = [
            SystemMessage(content=sys_prompt),
            HumanMessage(content=f"【知识库证据】\n{context}{total_note}\n\n【用户问题】\n{q}"),
        ]

        # 表格意图放宽输出上限，容纳更多表行；prose/count 维持默认
        if form.startswith("table_"):
            try:
                self._llm.max_completion_tokens = 4096
            except Exception:
                pass
        else:
            try:
                self._llm.max_completion_tokens = 2048
            except Exception:
                pass

        answer_parts: List[str] = []
        try:
            for chunk in self._llm.stream(messages):
                text = getattr(chunk, "content", None)
                if not text:
                    continue
                answer_parts.append(text)
                try:
                    on_chunk(text)
                except Exception:
                    # 回调失败不影响生成
                    pass
        except Exception as e:
            logs.error(f"AnswerGenerator 流式生成失败：{e}", e)
            return {
                "answer_full": "".join(answer_parts),
                "generation_ms": int((time.time() - t0) * 1000),
                "error": str(e),
                "valid_count": valid_count,
                "answer_form": form,
            }

        answer_full = "".join(answer_parts)
        return {
            "answer_full": answer_full,
            "generation_ms": int((time.time() - t0) * 1000),
            "valid_count": valid_count,
            "answer_form": form,
        }

    def generate_direct_stream(
        self,
        query: str,
        on_chunk: Callable[[str], None],
    ) -> Dict[str, Any]:
        """
        大模型直答：不检索知识库，由 LLM 直接处理用户问题并流式输出。
        on_chunk 对每个 token 片段回调一次。返回 {answer_full, generation_ms, error?}。
        """
        t0 = time.time()
        if not self._enabled or self._llm is None:
            return {"answer_full": "", "generation_ms": 0, "error": "answer generation 未启用（LLM 不可用）"}
        q = (query or "").strip()
        if not q:
            return {"answer_full": "", "generation_ms": 0, "error": "query 为空"}

        messages = [
            SystemMessage(content=_DIRECT_SYSTEM_PROMPT),
            HumanMessage(content=q),
        ]

        answer_parts: List[str] = []
        try:
            for chunk in self._llm.stream(messages):
                text = getattr(chunk, "content", None)
                if not text:
                    continue
                answer_parts.append(text)
                try:
                    on_chunk(text)
                except Exception:
                    pass
        except Exception as e:
            logs.error(f"AnswerGenerator 直答流式生成失败：{e}", e)
            return {
                "answer_full": "".join(answer_parts),
                "generation_ms": int((time.time() - t0) * 1000),
                "error": str(e),
            }

        return {
            "answer_full": "".join(answer_parts),
            "generation_ms": int((time.time() - t0) * 1000),
        }

    @staticmethod
    def audit_faithfulness(answer_full: str, valid_count: int) -> Dict[str, Any]:
        """
        纯规则忠实度审计：按句拆分，每句应至少含一个 1..valid_count 内的 [n] 引用。
        无引用 / 越界引用的句子 → unsupported_sentences。
        """
        if not answer_full:
            return {"unsupported_count": 0, "unsupported_sentences": [], "cited_indices": []}
        # 抽出所有 [n] 编号
        cited = [int(m) for m in re.findall(r"\[(\d+)\]", answer_full)]
        cited_set = sorted(set(cited))
        valid = [i for i in cited_set if 1 <= i <= valid_count]
        out_of_range = [i for i in cited_set if i < 1 or i > valid_count]

        # 按句拆分（中文句号 / 换行 / 分号）；保留分隔符
        sentences = [s.strip() for s in re.split(r"(?<=[。；!?\n])", answer_full) if s and s.strip()]
        unsupported: List[str] = []
        for s in sentences:
            nums = [int(m) for m in re.findall(r"\[(\d+)\]", s)]
            in_range = [n for n in nums if 1 <= n <= valid_count]
            # 跳过非陈述句（纯引导/过渡，如"综上"、"知识库中未找到相关依据"）
            if not nums and re.fullmatch(r"[\s、，,。；·•\-—]+|.{0,6}", s):
                continue
            if not in_range:
                unsupported.append(s)
        return {
            "unsupported_count": len(unsupported),
            "unsupported_sentences": unsupported,
            "cited_indices": valid,
            "out_of_range_indices": out_of_range,
            "valid_count": valid_count,
        }