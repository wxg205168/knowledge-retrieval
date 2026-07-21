# -*- coding: utf-8 -*-
"""
Agentic Recaller: generate retrieval questions via LLM for features, then call kb_recaller to recall QA pairs.

Usage:
    from services.node_adapters.rule_utils.agentic_recaller import AgenticRecaller
    recaller = AgenticRecaller(conf)
    results = recaller.recall(task_context, features, reference_text)

The implementation uses an LLM (via rag.llm_client.get_chat_openai_with_json_retry) to generate questions
and falls back to heuristics if LLM is unavailable.
"""
import json
import re
from typing import List, Optional, Any, Dict, TypedDict, Callable


import numpy as np
from scipy.signal import savgol_filter
from scipy.ndimage import gaussian_filter1d
try:
    from statsmodels.nonparametric.smoothers_lowess import lowess
    HAS_LOWESS = True
except ImportError:
    HAS_LOWESS = False

from commons.confs import Configer
from datetime import datetime
import os
import threading

class _FileLogger:
    def __init__(self, path: str = "/tmp/agentic_recaller.log"):
        self.path = path

    def _write(self, level: str, msg):
        try:
            pid = os.getpid()
            tid = threading.get_ident()
            tname = threading.current_thread().name
            timestamp = datetime.now().isoformat()
            line = f"{timestamp} [PID:{pid}] [TID:{tid}:{tname}] [{level}] {msg}\n"
            # Ensure directory exists
            folder = os.path.dirname(self.path)
            if folder and not os.path.exists(folder):
                os.makedirs(folder, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line)
        except Exception:
            # Best-effort logging; swallow any errors to avoid impacting main flow
            pass

    def info(self, msg):
        self._write("INFO", msg)

    def debug(self, msg):
        self._write("DEBUG", msg)

    def warn(self, msg):
        self._write("WARN", msg)

    def error(self, msg):
        self._write("ERROR", msg)

    def exception(self, msg, e: Exception = None):
        text = f"{msg} | exception={repr(e)}" if e is not None else str(msg)
        self._write("EXCEPTION", text)

# module-level logger instance used by this file
logs = _FileLogger("/tmp/memfs/log/agentic_recaller.log")
from rag.llm_client import get_chat_openai_with_json_retry
from rag.search.models import Filters
from rag.search.direct_executor import DirectExecutor
from rag.search.filter_builder import FilterBuilder

from langchain_core.messages import SystemMessage, HumanMessage
from .kb_recaller import KBRecaller
from .llm_filter import LLMFilter


def _extract_filename(metadata: Any) -> str:
    """
    Safely extract filename from metadata.
    """
    if not metadata:
        return ""
    if isinstance(metadata, dict):
        return str(metadata.get("filename", "") or "").strip()
    if isinstance(metadata, str):
        try:
            parsed = json.loads(metadata)
            if isinstance(parsed, dict):
                return str(parsed.get("filename", "") or "").strip()
        except Exception:
            pass
    return ""

class AgenticRecaller:
    def __init__(self, conf: Optional[Configer] = None):
        self._conf = conf or Configer()
        # lazy init; may be None if config incomplete
        try:
            self._llm = get_chat_openai_with_json_retry(self._conf)
        except Exception:
            self._llm = None
        self._kb_recaller = KBRecaller(conf)
        self._direct_executor = DirectExecutor(conf) if conf else None
        # Initialize LLM filter
        self._llm_filter = LLMFilter(conf)

    def _generate_feature_questions(self, features: List[str], task_context: str, per_feature: int = 12) -> List[str]:
        """
        为特征列表生成检索问题（批量：所有特征合并到一次 LLM 调用）。
        """
        if not features:
            return []

        questions: List[str] = []
        client = self._llm or (get_chat_openai_with_json_retry(self._conf) if self._conf else None)

        if client and SystemMessage and HumanMessage:
            try:
                guide = (
                    "你是检索问题生成助手。\n"
                    "- 背景知识：\n"
                    "```\n" + (task_context or "(无)") + "\n```\n"
                    "- 每次接收多个 feature 输入。结合背景知识为每个 feature 从不同角度生成不超过 " + str(per_feature) + " 个检索问题。\n"
                    "- 输出格式：严格返回一个 JSON 对象，键为 feature 原文，值为该 feature 的问题数组。\n"
                    '  例如：{"feature1":["问题1","问题2"],"feature2":["问题3"]}\n'
                    "- 注意：问题文本中的双引号请用 \\\" 转义，确保 JSON 可解析。\n"
                )
                clean_features = [f.strip() for f in features if (f or "").strip()]
                if not clean_features:
                    return []
                user = f"为下列特征分别生成检索问题：\n{json.dumps(clean_features, ensure_ascii=False)}"
                parsed = client.invoke([SystemMessage(content=guide), HumanMessage(content=user)])
                if isinstance(parsed, dict):
                    for feat, qs in parsed.items():
                        if isinstance(qs, list):
                            questions.extend(str(q) for q in qs if q)
                elif isinstance(parsed, list):
                    questions.extend(str(q) for q in parsed if q)
                else:
                    logs.warn(f"LLM generate_questions 未返回可解析结果，parsed_preview={str(parsed)[:500]}")
                return questions
            except Exception as e:
                logs.warn(f"LLM 生成检索问题失败，回退到本地启发式：{e}")

        # Fallback heuristic questions per feature
        for f in features:
            f = (f or "").strip()
            if not f:
                continue
            qs = [
                f"{f} 的适用范围与条件是什么？",
                f"{f} 涉及的限制、约束或禁止性规则有哪些？",
                f"{f} 在申报/成交/有效性方面的处理流程或要求是什么？",
            ]
            for q in qs[:per_feature]:
                questions.append(q)
        return questions

    def _generate_related_questions(self, description: str, num_questions: int = 20) -> List[str]:
        """
        根据给定的描述或问题，从不同角度围绕其生成相关问题。
        - description: 可以是普通描述、问题或任意文本
        - num_questions: 要生成的问题数量（默认 12）
        返回生成的问题列表。
        """
        if not description or not description.strip():
            return []

        questions: List[str] = []
        client = self._llm or (get_chat_openai_with_json_retry(self._conf) if self._conf else None)

        if client and SystemMessage and HumanMessage:
            try:
                guide = (
                    "你是一个问题拓展助手。你的任务是围绕给定的描述或问题，从多个不同的角度生成相关问题。\n"
                    f"- 围绕用户提供内容的核心主体（忽略 “提取”“查询”“召回” 等无关谓词）, 以及关键词，分别从不同角度生成若干个相关问题, 总数不超过 {num_questions} 个。\n"
                    "- 输出：严格返回一个 JSON 数组，数组元素为字符串（例如 [\"问题1\",\"问题2\"]），不得包含其他说明。\n"
                    "- 注意：若生成的问题包含双引号，请在 JSON 字符串内对双引号进行转义（例如使用 \\\"），以保证返回的 JSON 可被解析。\n"
                )
                # 构建用户提示词：明确指示 LLM 从不同角度生成问题
                user = f"请围绕下列描述从不同角度生成相关问题：{description}"
                parsed = client.invoke([SystemMessage(content=guide), HumanMessage(content=user)])
                if isinstance(parsed, list):
                    questions.extend(parsed)
                else:
                    logs.warn(f"LLM generate_related_questions 未返回列表，parsed_preview={str(parsed)[:500]}")
            except Exception as e:
                logs.warn(f"LLM 生成相关问题失败，回退到本地启发式：{e}")

        # Fallback heuristic questions from different angles
        if not questions:
            description_text = description.strip()
            qs = [
                f"{description_text} 的定义或背景是什么？",
                f"{description_text} 的主要特点或特征是什么？",
                f"{description_text} 涉及哪些限制或约束？",
                f"{description_text} 的应用场景或适用范围是什么？",
                f"{description_text} 与其他概念有什么关系或区别？",
                f"如何处理 {description_text} 的问题？",
                f"{description_text} 的流程或步骤是什么？",
                f"{description_text} 有哪些常见的问题或异常情况？",
            ]
            for q in qs[:num_questions]:
                questions.append(q)

        questions.append(description.strip())
        return questions

    def _extract_features_from_context(self, task_context: str, reference_text: Optional[str] = None, num_features: int = 20) -> List[str]:
        """
        从 task_context（作为 LLM 的系统/guide 部分）和可选的 reference_text 中抽取关键词列表。
        - task_context: 作为系统级说明的一部分放入 guide（而非 human prompt）。
        - reference_text: 若提供，作为 guide 的补充段落存在。
        - num_features: 期望返回的关键词数量（默认 20）
        返回提取到的关键词列表（或空列表）。
        """
        llm_client = self._llm or (get_chat_openai_with_json_retry(self._conf) if self._conf else None)
        # Build guide with task_context in system message as requested
        guide = (
            "你是信息抽取专家，负责从参考文本中识别并提炼具有代表性的关键词。\n"
            f"背景：\n```\n{task_context or '(无)'}\n```\n"
            "任务：\n"
            "- 请结合上述背景，从参考文本中抽取若干关键词。\n"
            "- 要求：\n"
            "  1. 每个关键词应为名词或名词短语；\n"
            "  2. 具有代表性，能概括参考文本中的核心概念或实体；\n"
            f"  3. 数量：请尽量返回约 {num_features} 个（可多可少，但不宜过多）。\n"
            "- 输出格式：请进行必要的推理和说明，且最后一行严格返回一个 JSON 数组，数组元素为字符串，例如 [\"要素A\",\"要素B\"]；不得包含其他可解析的 JSON 内容或额外说明。\n"
        )
        
        human_prompt = ""
        if reference_text:
            human_prompt = f"参考文本：\n{reference_text}\n\n" 
        
        if llm_client and SystemMessage and HumanMessage:
            try:
                parsed = llm_client.invoke([SystemMessage(content=guide), HumanMessage(content=human_prompt)])
                if not isinstance(parsed, list):
                    logs.warn(f"LLM 抽取 features 未返回列表，parsed_preview={str(parsed)[:200]}")
                    return []
                else:
                    return parsed
            except Exception as e:
                logs.warn(f"LLM 抽取 features 失败，回退到启发式：{e}")

        return []

    def _merge_and_extract_features(
        self,
        input_features: List[str],
        task_context: str,
        reference_text: Optional[str],
        num_features: int,
    ) -> List[str]:
        """
        合并输入特征和从上下文中提取的特征。
        
        参数:
          - input_features: 调用方传入的特征列表
          - task_context: 任务背景/上下文
          - reference_text: 可选参考文本
          - num_features: 期望提取的特征数量
        
        返回:
          - 合并后的特征列表
        """
        # 使用独立方法从 task_context + reference_text 中抽取特征（LLM 或启发式）
        extracted: List[str] = []
        if task_context and (reference_text and reference_text.strip()):
            extracted = self._extract_features_from_context(task_context or "", reference_text, num_features=num_features)

        # 合并调用方传入的 features（优先保留原顺序）与 LLM/启发式抽取的 features（去重）
        merged_feats: List[str] = []
        seen_f = set()
        for f in input_features:
            if not f:
                continue
            k = f.strip()
            if k and k not in seen_f:
                merged_feats.append(k)
                seen_f.add(k)
        for f in extracted:
            k = f.strip()
            if k and k not in seen_f:
                merged_feats.append(k)
                seen_f.add(k)

        logs.info(f"input_features={json.dumps(input_features, ensure_ascii=False, indent=2, default=str)} extracted={json.dumps(extracted, ensure_ascii=False, indent=2, default=str)} merged_features={json.dumps(merged_feats, ensure_ascii=False, indent=2, default=str)}")
        return merged_feats

    def _generate_questions(
        self,
        features: List[str],
        task_context: str,
        per_feature: int,
    ) -> List[str]:
        """
        根据特征和任务上下文生成检索问题。
        
        参数:
          - features: 特征列表
          - task_context: 任务背景/上下文
          - per_feature: 每个特征生成的问题数量
        
        返回:
          - 生成的问题列表
        """
        if features:
            # 如果有特征列表，为每个特征生成问题
            questions = self._generate_feature_questions(features, task_context=task_context, per_feature=per_feature)
            logs.info(f"generated_questions={json.dumps(questions, ensure_ascii=False, indent=2, default=str)}")
        elif task_context:
            # 如果没有特征但有任务上下文，围绕上下文生成相关问题
            questions = self._generate_related_questions(task_context, 50)
            logs.info(f"generated_questions={json.dumps(questions, ensure_ascii=False, indent=2, default=str)}")
        else:
            # 既没有特征也没有上下文，无法生成问题
            logs.info("no features and no task_context -> returning []")
            return []
        
        if not questions:
            logs.info("questions empty -> returning []")
            return []
        
        return questions

    def _merge_recall_results(
        self,
        vector_results: List[Dict[str, Any]],
        es_results: List[Dict[str, Any]],
        rrf_k: int = 60,
    ) -> List[Dict[str, Any]]:
        """
        使用 RRF (Reciprocal Rank Fusion) 合并两路召回结果。

        RRF_SCORE(d) = Σ 1/(k + rank_i(d))
        同一个 id 在两个来源都出现时，两个 RRF 分数相加。

        参数:
          - vector_results: 向量检索结果（每项含 "rank" 字段或按列表位置）
          - es_results: ES 检索结果（每项含 "rank" 字段或按列表位置）
          - rrf_k: RRF 常数（默认 60）

        返回:
          - 按 RRF 分数降序排列的合并结果
        """
        scores: Dict[str, float] = {}
        seen: Dict[str, Dict[str, Any]] = {}

        def _norm_key(item: Dict[str, Any]) -> str:
            item_id = item.get("id")
            if item_id:
                return str(item_id)
            content = item.get("content", "")
            return re.sub(r"\s+", " ", content).strip().lower()

        for rank, it in enumerate(vector_results):
            content = it.get("content", "")
            if not content:
                continue
            key = _norm_key(it)
            scores[key] = scores.get(key, 0.0) + 1.0 / (rrf_k + rank)
            if key not in seen:
                seen[key] = it

        for rank, it in enumerate(es_results):
            content = it.get("content", "")
            if not content:
                continue
            key = _norm_key(it)
            scores[key] = scores.get(key, 0.0) + 1.0 / (rrf_k + rank)
            if key not in seen:
                seen[key] = it

        sorted_keys = sorted(scores.keys(), key=lambda k: scores[k], reverse=True)
        merged = [seen[k] for k in sorted_keys]

        logs.info(f"RRF merged results count={len(merged)} (vector={len(vector_results)} + es={len(es_results)})")
        return merged

    def recall(
        self,
        task_context: str,
        features: Optional[List[str]],
        domain: str,
        level: str,
        cfg: Optional[Configer] = None,
        reference_text: Optional[str] = None,
        filters: Optional[Filters] = None,
        top_k: Optional[int] = 12,
        threshold: float = 0.6,
        num_features: Optional[int] = 6,
        per_feature: Optional[int] = 6,

    ) -> List[Dict[str, Any]]:
        """
        召回流程（Agentic）：
          0. 可选：使用 reference_text（参考文本）与 task_context 结合，调用 LLM 抽取若干关键词作为补充的 features（若有）
          1. 为 features 生成检索问题列表（使用 LLM）
          2. 调用 kb_recaller 进行实际的检索和去重合并

        参数说明：
          - task_context: 任务背景/上下文（用于 LLM 生成检索问题）
          - features: 输入的特征列表（可选）
          - domain: 知识库域名
          - level: 检索级别
          - reference_text: 可选参考文本（字符串），与 task_context 一起作为 LLM 抽取关键词的上下文
          - filters: 检索过滤条件（传递给 kb_recaller）
          - 如果调用方传入 features，则保留并与 LLM 抽取的关键词合并（以调用方传入的为优先顺序）
        """
        # 合并特征
        input_features = list(features or [])
        merged_features = self._merge_and_extract_features(
            input_features, task_context, reference_text, num_features, "recall"
        )

        # 生成检索问题
        questions = self._generate_questions(merged_features, task_context, per_feature, "recall")
        if not questions:
            return []

        # 调用 kb_recaller 进行检索和合并
        cfg = cfg or self._conf
        logs.info(f"recall: calling_kb_recaller domain={domain} level={level} filter_expr={FilterBuilder.toExpr(filters, level)}")
        return self._kb_recaller.recall_by_questions(questions, domain=domain, level=level, top_k= top_k, threshold= threshold, filters=filters)

    def hybrid_recall(
        self,
        task_context: str,
        features: Optional[List[str]],
        domain: str,
        level: str,
        cfg: Optional[Configer] = None,
        reference_text: Optional[str] = None,
        filters: Optional[Filters] = None,
        top_k: Optional[int] = 10,
        threshold: float = 0.6,
        num_features: Optional[int] = 6,
        per_feature: Optional[int] = 6,
        es_top_k: Optional[int] = 10,
    ) -> List[Dict[str, Any]]:
        """
        混合召回流程（Hybrid Recall）：
          0. 可选：使用 reference_text（参考文本）与 task_context 结合，调用 LLM 抽取若干关键词作为补充的 features（若有）
          1. 为 features 生成检索问题列表（使用 LLM）
          2. 调用 kb_recaller 进行向量检索（Milvus）
          3. 调用 ES executor 进行关键词检索
          4. 合并去重两路召回结果

        参数说明：
          - task_context: 任务背景/上下文（用于 LLM 生成检索问题）
          - features: 输入的特征列表（可选）
          - domain: 知识库域名
          - level: 检索级别
          - reference_text: 可选参考文本（字符串），与 task_context 一起作为 LLM 抽取关键词的上下文
          - filters: 检索过滤条件（传递给 kb_recaller 和 ES）
          - top_k: 向量检索每个问题返回的候选数量（默认 10）
          - threshold: 向量检索相似度阈值（默认 0.6）
          - num_features: LLM 抽取特征数量（默认 6）
          - per_feature: 每个特征生成的问题数量（默认 6）
          - es_top_k: ES 检索每个问题返回的候选数量（默认 10）
        """
        # 合并特征
        input_features = list(features or [])
        merged_features = self._merge_and_extract_features(
            input_features, task_context, reference_text, num_features
        )

        # 生成检索问题
        questions = self._generate_questions(merged_features, task_context, per_feature)
        if not questions:
            return []

        # 路径1: 调用 kb_recaller 进行向量检索和合并
        cfg = cfg or self._conf
        logs.info(f"hybrid_recall: calling_kb_recaller domain={domain} level={level} filter_expr={FilterBuilder.toExpr(filters, level)}")
        vector_results = self._kb_recaller.recall_by_questions(questions, domain=domain, level=level, top_k=top_k, threshold=threshold, filters=filters)
        logs.info(f"hybrid_recall: vector_results count={len(vector_results)}")

        # 路径2: 调用 ES executor 进行关键词检索
        es_results = self._kb_recaller.recall_by_es(
            questions=questions,
            domain=domain,
            level=level,
            es_top_k=es_top_k,
            filters=filters,
        )

        # 路径3: 合并去重两路召回结果
        return self._merge_recall_results(vector_results, es_results)


    def recall_with_llmfilter(
        self,
        task_context: str,
        domain: str,
        level: str,
        cfg: Optional[Configer] = None,
        filters: Optional[Filters] = None,
        top_k: Optional[int] = 10,
        threshold: float = 0.6,
        smoothing_threshold: float = 3,
        extra_filter_rule: Optional[str] = None,
        max_filter_candidates: Optional[int] = 40,
        query_expand: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        使用 LLM 过滤的召回流程（不支持 reference_text 和 features 参数）。
        内部调用 recall 方法进行实际的检索和合并，然后使用 LLM 根据 task_context 过滤结果。

        参数说明：
          - task_context: 任务背景/上下文（用于 LLM 生成检索问题和过滤结果）
          - domain: 知识库域名
          - level: 检索级别
          - cfg: 配置对象（可选）
          - filters: 检索过滤条件（可选）
          - extra_filter_rule: 可选的优先保留规则文本（字符串）。在执行基于 content 的最终过滤时会被追加到 LLM 的提示词中；满足该规则的条目应被直接保留（优先级最高）。
        
        返回：
          - 经过 LLM 过滤后的结果列表
        """
        # 默认走快速路径：工作流通常已经给出明确 query/filter_expr，避免额外的 LLM
        # 特征抽取、问题扩展和几十次检索。需要深度扩展时可显式 query_expand=true。
        if query_expand:
            results = self.hybrid_recall(
                task_context=task_context,
                features=None,
                domain=domain,
                level=level,
                cfg=cfg,
                reference_text=task_context,
                filters=filters,
                top_k=top_k,
                threshold=threshold,
            )
        else:
            question = (task_context or "").strip()
            questions = [question] if question else []
            vector_results = self._kb_recaller.recall_by_questions(
                questions,
                domain=domain,
                level=level,
                top_k=top_k,
                threshold=threshold,
                filters=filters,
                max_workers=1,
            )
            logs.info(f"recall_with_llmfilter fast_path: vector_results count={len(vector_results)}")
            es_results = self._kb_recaller.recall_by_es(
                questions=questions,
                domain=domain,
                level=level,
                es_top_k=min(int(top_k or 10), 10),
                filters=filters,
                max_workers=1,
            )
            results = self._merge_recall_results(vector_results, es_results)
        logs.info(f"recall_with_llmfilter: initial_results count={len(results)}")
        if not results:
            return []

        if max_filter_candidates is not None:
            max_candidates = max(1, int(max_filter_candidates))
            if len(results) > max_candidates:
                logs.info(
                    f"recall_with_llmfilter: trim initial_results from {len(results)} to {max_candidates} before LLM filter"
                )
                results = results[:max_candidates]

        # 提取、过滤、匹配结果（一次 LLM 调用，合并 extra_filter_rule）
        def extract_with_title(item: Dict[str, Any]) -> str:
            title = item.get("title", "") or ""
            content = item.get("content") or ""
            combined = f"title: {title}\ncontent: {content}" if title and content else (title or content or "")
            return combined.strip()

        # 构建合并的 guide（包含 extra_filter_rule 以避免二次过滤）
        merged_guide = None
        if extra_filter_rule:
            merged_guide = (
                "你是信息相关性判断专家，擅长根据给定背景判断文本与背景的相关性。\n\n"
                "- 背景信息：\n"
                "```\n" + (task_context or "(无)") + "\n```\n\n"
                "- 优先规则（请严格按照下列规则判断；满足则直接保留该条目，无需进行相关性判定；违反则直接过滤该条目）：\n"
                + extra_filter_rule + "\n\n"
                '- 判断规则：判断每条内容是否与背景信息相关, 保留高度相关的内容。\n'
                '- 输入格式：一个 JSON 对象，键为字符串索引（如 "0"），值为对应内容。示例：{"0":"第0条内容...","1":"第1条内容..."}\n'
                f'- 输出要求：先给出简短的推理过程，最后一行严格返回一个 JSON 数组，仅包含相关项的索引（必须是输入的 JSON 对象的 key；可用字符串或数字形式），例如 [0,1] 或 [\"0\",\"1\"]。\n'
                f'- 边界条件：若全部内容都相关，返回全部索引组成的数组；若无任何内容相关，返回空数组 []。\n'
            )

        filtered_results = self._llm_filter.filter_results(
            results, task_context, extract_content_fn=extract_with_title, guide_override=merged_guide
        )

        logs.info(f"recall_with_llmfilter: filtered_results={json.dumps(filtered_results, ensure_ascii=False, indent=2, default=str)}")
        # 提取 chunk id 并分析分布
        chunk_id_map = {}  # chunk_id -> count
        
        for item in filtered_results:
            item_id = item.get("id", "")
            if not item_id:
                continue
            
            # 解析 id 以提取 chunk_id
            chunk_id_base = self._extract_chunk_id(item_id)
            if chunk_id_base:
                chunk_id_map[chunk_id_base] = chunk_id_map.get(chunk_id_base, 0) + 1
        
        logs.info(f"recall_with_llmfilter: chunk_id_map={json.dumps(chunk_id_map, ensure_ascii=False, indent=2, default=str)}")
        # 根据分布补全 chunk ids
        completed_chunk_ids = self._complete_chunk_ids(chunk_id_map, smoothing_threshold=smoothing_threshold)
        logs.info(f"recall_with_llmfilter: completed_chunk_ids={json.dumps(list(completed_chunk_ids), ensure_ascii=False, indent=2, default=str)}")
        
        # 使用 direct_executor 的 execByExpr 方法根据补全的 chunk_ids 进行查询
        if completed_chunk_ids and self._direct_executor:
            try:
                # 构建 chunk_id 过滤表达式
                chunk_ids_list = list(completed_chunk_ids)
                # 构造 Milvus 表达式，例如 "chunk_id in ['id1', 'id2', 'id3']"
                chunk_ids_str = ", ".join([f"'{cid}'" for cid in chunk_ids_list])
                expr = f"chunk_id in [{chunk_ids_str}]"
                
                # 调用 execByExpr 进行查询
                response = self._direct_executor.execByExpr(
                    domain=domain,
                    level="chunk",
                    expr=expr,
                    top_k=None,  # 不限制数量
                )
                
                if response and response.results:
                    logs.info(f"recall_with_llmfilter: execByExpr_results={json.dumps([{'id': getattr(i,'id',''),'collection':getattr(i,'collection',''),'score':getattr(i,'score',0),'metadata':getattr(i,'metadata',{})} for i in response.results], ensure_ascii=False, indent=2, default=str)}")
                    # 使用通用转换函数将 response.results 转为字典列表
                    results_list = self._convert_response_to_dict(response.results, "chunk")
                    processed = self._process_and_format_results(results_list, domain, "chunk")
                    return processed
            except Exception as e:
                logs.warn(f"使用 execByExpr 补召失败：{e}，返回过滤结果")
        
        logs.info(f"recall_with_llmfilter: returning_filtered_results={json.dumps(filtered_results, ensure_ascii=False, indent=2, default=str)}")
        # 处理过滤结果，检查表格完整性并迭代补召
        return self._process_and_format_results(filtered_results, domain, level)

    def _extract_chunk_id(self, item_id: str) -> Optional[str]:
        """
        从 id 中提取 chunk_id。
        id 形式可能为：
          - doc:xxx:8:3:1 或 doc:xxx:8:3 或 doc:xxx:8
          - qa: doc:xxx:8:3
        chunk_id 始终是 doc:xxx:8 这一部分
        """
        if not item_id:
            return None
        
        # 移除前缀（如 "qa: "）
        item_id = item_id.strip()
        if item_id.startswith("qa:"):
            item_id = item_id[3:].strip()
        
        parts = item_id.split(":")
        if len(parts) >= 3 and parts[0] == "doc":
            # 返回 doc:xxx:chunk_index 三个部分
            return ":".join(parts[:3])
        return None

    def _complete_chunk_ids(self, chunk_id_map: Dict[str, int], smoothing_threshold: float = 3) -> set:
        """
        使用 LOWESS 平滑曲线拟合补全 chunk_ids。
        
        原理：
        利用平滑曲线拟合对「chunk_id→命中句子数」的离散数据做平滑，得到每个 chunk 的平滑分数；
        相邻 chunk 的命中分数具有连续性，未召回 chunk（原始命中数 = 0）若平滑分数≥阈值，
        则判定为应补召 chunk。
        
        参数：
          - chunk_id_map: chunk_id 到命中句子数的映射
          - smoothing_threshold: 平滑分数阈值（默认 0.6）
        
        返回：
          - 补全后的 chunk_id 集合
        """
        completed_ids = set()
        
        if not chunk_id_map:
            return completed_ids
        
        # 第一步：按 chunk_id 格式：doc:xxxx:idx
        grouped = {}  # xxxx -> {idx: count, ...}
        for chunk_id, count in chunk_id_map.items():
            parts = chunk_id.rsplit(":", 1)
            if len(parts) == 2:
                try:
                    idx = int(parts[1])
                    base = parts[0]  # doc:xxxx
                    if base not in grouped:
                        grouped[base] = {}
                    grouped[base][idx] = count
                except ValueError:
                    pass
        
        if not grouped:
            return set(chunk_id_map.keys())
        
        # 对每个文件组补齐空洞
        filled_map = {}  # 补齐后的 chunk_id_map
        for base, idx_map in grouped.items():
            if not idx_map:
                continue
            min_idx = max(0, min(idx_map.keys()) - 2)  # 下限扩展2个，但不小于0
            max_idx = max(idx_map.keys()) + 2  # 上限扩展2个
            for idx in range(min_idx, max_idx + 1):
                chunk_id = f"{base}:{idx:04d}"
                filled_map[chunk_id] = idx_map.get(idx, 0)
        
        # 第二步：按补齐后的 chunk_id 排序
        sorted_chunk_ids = sorted(filled_map.keys())
        
        if len(sorted_chunk_ids) < 2:
            # 如果只有一个或零个 chunk，直接返回原有命中的 chunk
            return set(chunk_id_map.keys())
        
        # 提取命中数作为 y 轴
        hit_counts = np.array([filled_map[cid] for cid in sorted_chunk_ids], dtype=float)
        x_indices = np.arange(len(sorted_chunk_ids))
        
        # 第三步：使用 LOWESS 或 Savitzky-Golay 滤波进行平滑
        logs.info(f"_complete_chunk_ids: calling _smooth_curve with x_indices={x_indices.tolist()} hit_counts={hit_counts.tolist()}")
        smoothed_scores = self._smooth_curve(x_indices, hit_counts)
        logs.info(f"_complete_chunk_ids: _smooth_curve returned smoothed_scores={smoothed_scores.tolist()}")
        
        # 第四步：计算动态阈值（平均值 * 0.9）
        avg_smoothed_score = float(np.mean(smoothed_scores))
        dynamic_threshold = avg_smoothed_score * 0.9
        dynamic_threshold = max(dynamic_threshold, smoothing_threshold)
        logs.info(f"_complete_chunk_ids: avg_smoothed_score={avg_smoothed_score} dynamic_threshold={dynamic_threshold} original_smoothing_threshold={smoothing_threshold}")
        
        # 第五步：筛选补召 chunk
        # 使用动态阈值而非固定阈值
        for i, chunk_id in enumerate(sorted_chunk_ids):
            original_count = chunk_id_map.get(chunk_id, 0)
            smoothed_score = smoothed_scores[i]
            
            # 添加所有原有命中的 chunk
            # if original_count > 0:
            #     completed_ids.add(chunk_id)
            # # 添加平滑分数满足阈值的 chunk（即使原始命中数为 0）
            # elif smoothed_score >= dynamic_threshold:
            #     completed_ids.add(chunk_id)
            if smoothed_score >= dynamic_threshold:
                completed_ids.add(chunk_id)
        
        return sorted(completed_ids)

    def _smooth_curve(self, x: np.ndarray, y: np.ndarray) -> np.ndarray:
        """
        使用 LOWESS、Gaussian 或 Savitzky-Golay 滤波进行曲线平滑。
        优先级：LOWESS > Gaussian > Savitzky-Golay
        """
        if HAS_LOWESS and len(x) >= 3:
            try:
                # 使用 LOWESS 进行平滑
                smoothed = lowess(y, x, frac=0.3, it=3)
                return smoothed[:, 1]
            except Exception as e:
                logs.warn(f"LOWESS 平滑失败：{e}，使用 Gaussian 滤波")
        
        # 备选方案1：Gaussian 滤波
        if len(x) >= 3:
            try:
                # sigma = 1.2
                # 步骤1：计算数据的噪声标准差（用差分，因为趋势的差分接近0，噪声的差分保留）
                noise_std = np.std(np.diff(y))
                # 步骤2：sigma=噪声标准差×2（经验系数，平衡降噪和特征）
                sigma = noise_std * 1
                # 步骤3：限制范围
                sigma = np.clip(sigma, 0.5, 1.2)
                
                logs.info(f"_smooth_curve: noise_std={noise_std:.2f} calculated_sigma={sigma:.2f}")
                return gaussian_filter1d(y, sigma=sigma)
            except Exception as e:
                logs.warn(f"Gaussian 滤波失败：{e}，使用 Savitzky-Golay 滤波")
        
        # 备选方案2：Savitzky-Golay 滤波
        if len(x) >= 5:
            try:
                window_length = min(3, len(x) if len(x) % 2 == 1 else len(x) - 1)
                return savgol_filter(y, window_length, 2)
            except Exception as e:
                logs.warn(f"Savitzky-Golay 滤波失败：{e}，返回原始数据")
        # 如果所有平滑方法都失败，返回原始数据
        return y

    def _process_and_format_results(self, results: List[Dict[str, Any]], domain: str, level: str) -> List[Dict[str, Any]]:
        """
        处理结果，检查表格完整性并迭代补召。按文件和chunk合并。
        results: 中的元素代表 chunk
        """
        if not results or not self._direct_executor:
            return results
        
        # 按文件和chunk_id分组
        # {
        #     "doc:abc": {
        #         0: [ {"id":"doc:abc:0000","content":"..."} , {"id":"doc:abc:0000","content":"..."} ],
        #         1: [ {"id":"doc:abc:0001","content":"..."} ]
        #     },
        #     ......
        # }
        chunk_groups = {}
        for item in results:
            chunk_id = self._extract_chunk_id(item.get("id", ""))
            if chunk_id:
                parts = chunk_id.rsplit(":", 1)
                if len(parts) == 2:
                    try:
                        doc_id = parts[0]
                        chunk_idx = int(parts[1])
                        if doc_id not in chunk_groups:
                            chunk_groups[doc_id] = {}
                        if chunk_idx not in chunk_groups[doc_id]:
                            chunk_groups[doc_id][chunk_idx] = []
                        chunk_groups[doc_id][chunk_idx].append(item)
                    except ValueError:
                        pass
        
        logs.info(f"_process_and_format_results: chunk_groups={json.dumps(chunk_groups, ensure_ascii=False, indent=2, default=str)}")
        # 处理每个文件
        processed = []
        for doc_id, chunk_map in chunk_groups.items():
            indices = sorted(chunk_map.keys())
            logs.info(f"_process_and_format_results: processing doc_id={doc_id} indices={indices} chunk_map_keys={sorted(list(chunk_map.keys()))}")
            # 迭代补召直到表格完整, chunk_map 代表了同一个文档中被召回的不同部分, indices 可以从 chunk_map 中得到
            final_indices = self._iteratively_complete_table(doc_id, chunk_map, domain, level)
            # 按连续段合并内容
            segments = self._get_consecutive_segments(final_indices)
            for segment in segments:
                content = self._merge_chunk_contents(chunk_map, segment)
                if content:
                    chunk_filename = ""
                    seg_score = 0.0
                    for idx in segment:
                        for item in chunk_map.get(idx, []):
                            if not chunk_filename:
                                chunk_filename = item.get("filename") or ""
                            try:
                                s = float(item.get("score") or 0.0)
                            except Exception:
                                s = 0.0
                            if s > seg_score:
                                seg_score = s
                    processed.append({
                        "filename": chunk_filename or doc_id,
                        "chunk_ids": [f"{doc_id}:{idx:04d}" for idx in segment],
                        "content": content,
                        # Phase 5:透传召回分(ES BM25 或 cross-encoder rerank 后的 similarity),
                        # 供 /answer 全局 citations 按分排序。连续段取成员最大分代表。
                        "score": seg_score,
                    })
        
        logs.info(f"_process_and_format_results: processed={json.dumps(processed, ensure_ascii=False, indent=2, default=str)}")
        return processed

    def _iteratively_complete_table(self, doc_id: str, chunk_map: Dict[int, List[Dict]], domain: str, level: str) -> List[int]:
        """
        迭代补召直到表格完整, chunk_map 代表了同一个文档中被召回的不同部分, indices 可以从 chunk_map 中得到, 可以说是多余的
        """
        current_indices = sorted(chunk_map.keys())
        
        for iter_count in range(10):  # 最多迭代5次
            # 检查所有连续segment中首/尾是否为 Markdown 表格行（若是则可能需要补全）
            incomplete_directions = None
            segments =  self._get_consecutive_segments(current_indices)
            logs.info(f"_iteratively_complete_table: segments={json.dumps(segments, ensure_ascii=False, indent=2, default=str)}")
            fetched_any = False
            for segment in segments:
                content = self._merge_chunk_contents(chunk_map, segment)
                incomplete_directions = self._table_edges_need_completion(content)
                if incomplete_directions:
                    logs.info(
                        f"_iteratively_complete_table: doc_id={doc_id} segment_start={segment[0] if segment else None} "
                        f"segment_end={segment[-1] if segment else None} incomplete_directions={incomplete_directions} iteration={iter_count+1}"
                    )
                else:
                    logs.info(f"_iteratively_complete_table: doc_id={doc_id} segment_start={segment[0] if segment else None} segment_end={segment[-1] if segment else None} no_incomplete_edges")
                    continue
            
            
                # 根据不完整端选择补召方向：'last' -> 向后补召，'first' -> 向前补召；两端均不完整则尝试两端
                max_idx = max(segment) if segment else 0
                min_idx = min(segment) if segment else 0


                fetched_any = False
                for dir in incomplete_directions:
                    if dir == "last":
                        cand_idx = max_idx + 1
                    else:  # backward
                        if min_idx <= 0:
                            continue
                        cand_idx = min_idx - 1

                    if cand_idx in current_indices:
                        continue

                    cand_chunk_id = f"{doc_id}:{cand_idx:04d}"
                    try:
                        expr = f"chunk_id == '{cand_chunk_id}'"
                        response = self._direct_executor.execByExpr(domain=domain, level=level, expr=expr, top_k=1)
                        if response and response.results:
                            items = self._convert_response_to_dict(response.results, level)
                            # 抽成方法判断是否接受该候选 chunk（严格匹配 markdown 行）
                            if items and self._accept_fetched_chunk(items, dir):
                                chunk_map[cand_idx] = items
                                if cand_idx not in current_indices:
                                    current_indices.append(cand_idx)
                                fetched_any = True
                                logs.info(
                                    f"_iteratively_complete_table: fetched_chunk doc_id={doc_id} dir={dir} idx={cand_idx} "
                                    f"chunk_id={cand_chunk_id}"
                                )
                            else:
                                logs.info(
                                    f"_iteratively_complete_table: rejected_fetched_chunk doc_id={doc_id} dir={dir} idx={cand_idx} "
                                    f"chunk_id={cand_chunk_id} reason='markdown_table_line_not_found'"
                                )
                        # if response empty, continue to next direction
                    except Exception as e:
                        logs.warn(f"补召chunk失败（dir={dir} idx={cand_idx}）：{e}")
                        # don't break here; try other directions

            if not fetched_any:
                # 未能在任何方向补召到新 chunk，停止迭代
                logs.info(f"_iteratively_complete_table: no new chunks fetched after iterations={iter_count+1} for doc_id={doc_id} attempted_directions={incomplete_directions}")
                break
        
        return sorted(current_indices)

    def _convert_response_to_dict(self, response_results: List, level: str) -> List[Dict[str, Any]]:
        """将response结果转换为字典"""
        results_list = []
        for item in response_results:
            result_dict = {
                "id": getattr(item, "id", ""),
                "collection": getattr(item, "collection", ""),
                "score": getattr(item, "score", 0.0),
                "filename": _extract_filename(getattr(item, "metadata", {})),
            }
            if level == "qa":
                result_dict["question"] = getattr(item, "question", "")
                result_dict["answer"] = getattr(item, "answer", "")
                result_dict["content"] = getattr(item, "answer", "")
            else:
                result_dict["content"] = getattr(item, "content", "") or getattr(item, "text", "")
            results_list.append(result_dict)
        return results_list

    def _table_edges_need_completion(self, content: str) -> List[str]:
        """
        判断 segment 的首尾是否为 Markdown 表格行（用于推断是否需要补全）。
        返回包含 "first" 和/或 "last" 的列表，表示对应端为 Markdown 表格行，可能需要补召更多 chunk。

        规则：若首/尾行以 '|' 开头并以 '|' 结尾，且包含至少两个 '|'，则视为 Markdown 表格行。
        """
        if not content or "|" not in content:
            return []

        lines = [ln for ln in content.splitlines() if ln.strip() != ""]
        if not lines:
            return []

        first = lines[0].strip()
        last = lines[-1].strip()

        def _is_markdown_table_line(line: str) -> bool:
            s = line.strip()
            return s.startswith("|") and s.endswith("|") and s.count("|") >= 2

        edges: List[str] = []
        if _is_markdown_table_line(first):
            edges.append("first")
        if _is_markdown_table_line(last):
            edges.append("last")

        if edges:
            try:
                logs.info(
                    f"_table_edges_need_completion: edges_need_completion={edges} "
                    f"first_preview={first[:200]} last_preview={last[:200]}"
                )
            except Exception:
                pass
        return edges

    def _get_consecutive_segments(self, indices: List[int]) -> List[List[int]]:
        """
        将索引列表分段，只返回连续的索引段。
        例如 [1,2,3,5,6,8] -> [[1,2,3], [5,6], [8]]
        """
        if not indices:
            return []
        
        indices = sorted(indices)
        segments = []
        current_segment = [indices[0]]
        
        for i in range(1, len(indices)):
            if indices[i] == indices[i-1] + 1:
                current_segment.append(indices[i])
            else:
                segments.append(current_segment)
                current_segment = [indices[i]]
        
        segments.append(current_segment)
        return segments

    def _merge_chunk_contents(self, chunk_map: Dict[int, List[Dict]], indices: List[int]) -> str:
        """
        合并指定indices的chunk内容。
        indices 应该是连续的，返回合并后的单个文本字符串。
        """
        contents = []
        for idx in indices:
            if idx in chunk_map:
                for item in chunk_map[idx]:
                    content = item.get("content") or item.get("answer") or ""
                    if content.strip():
                        contents.append(content.strip())
        return "\n\n".join(contents)

    def _accept_fetched_chunk(self, items: List[Dict[str, Any]], direction: str) -> bool:
        """
        判断候选 fetched items 是否满足严格的 Markdown 表格行要求：
          - direction == "last": 要求候选 chunk 的首个非空行为完整的 Markdown 表格行（以 '|' 开头并以 '|' 结尾）
          - direction == "first": 要求候选 chunk 的最后一个非空行为完整的 Markdown 表格行
        若任一 item 满足要求则接受该候选 chunk。
        """
        try:
            for it in items:
                content = (it.get("content") or "").strip()
                if not content:
                    continue
                non_empty_lines = [ln for ln in content.splitlines() if ln.strip() != ""]
                if not non_empty_lines:
                    continue
                if direction == "last":
                    first_line = non_empty_lines[0].strip()
                    if first_line.startswith("|") and first_line.endswith("|"):
                        return True
                elif direction == "first":
                    last_line = non_empty_lines[-1].strip()
                    if last_line.startswith("|") and last_line.endswith("|"):
                        return True
                else:
                    # 未指定方向时默认接受
                    return True
        except Exception:
            return False
        return False

    def recall_with_sliding_window_filter(
        self,
        task_context: str,
        domain: str,
        filters: Optional[Filters] = None,
        extra_filter_rule: Optional[str] = None,
        cfg: Optional[Configer] = None,
        window_size: int = 3,
        step_size: int = 1,
    ) -> List[Dict[str, Any]]:
        """
        使用滑动窗口过滤的召回方法（保留 task_context 但使用 extra_filter_rule 作为过滤规则）。
        
        处理流程:
        1. 通过 execByExpr 召回原始文档分片 (chunk level, 不限制数量)
        2. 使用滑动窗口对召回内容进行过滤和修改
           - 窗口大小为 window_size (默认3)
           - 每次移动 step_size (默认1)
           - 对窗口内容进行过滤，删除分片中不相关内容或部分修改（保留元数据）
        3. 将过滤后的内容进行合并
        
        参数说明:
          - task_context: 保留但不使用（仅为兼容）
          - domain: 知识库域名
          - filters: 检索过滤条件 (Filters)，将被转换为表达式用于 execByExpr
          - extra_filter_rule: 可选的优先保留规则文本（用于构建 LLM 提示）
          - cfg: 配置对象 (可选)
          - window_size: 滑动窗口大小 (默认3)
          - step_size: 滑动窗口步长 (默认1)
        
        返回:
          - 经过滑动窗口过滤和合并后的结果列表
        """
        if not self._direct_executor:
            logs.error("recall_with_sliding_window_filter: _direct_executor is None")
            return []

        # 第1步: 召回原始文档分片(Phase 5:去向量,改走 ESDirectExecutor.execByExpr + ES DSL 过滤)
        try:
            from rag.search.es_direct_executor import ESDirectExecutor
            es_expr = FilterBuilder.toESFilter(filters)
            es_ex = ESDirectExecutor(self._conf)
            response = es_ex.execByExpr(
                domain=domain,
                level="chunk",
                expr=es_expr,
                top_k=None,  # 不限制数量
            )
            
            if not response or not response.results:
                logs.info("recall_with_sliding_window_filter: no results from execByExpr")
                return []
            
            # 转换为字典列表
            chunks = self._convert_response_to_dict(response.results, "chunk")
            logs.info(f"recall_with_sliding_window_filter: recalled {len(chunks)} chunks")
            
        except Exception as e:
            logs.error(f"recall_with_sliding_window_filter: execByExpr failed: {e}")
            return []
        
        if not chunks:
            return []
        
        # # 第2步: 使用滑动窗口过滤（传递 extra_filter_rule 到内部过滤，不传递 task_context）
        # filtered_chunks = self._sliding_window_filter(chunks, extra_filter_rule=extra_filter_rule, window_size=window_size, step_size=step_size)
        # logs.info(f"recall_with_sliding_window_filter: filtered {len(filtered_chunks)} chunks from {len(chunks)}")
        
        # # 第3步: 合并过滤后的内容
        # merged_results = self._merge_filtered_chunks(filtered_chunks)
        # logs.info(f"recall_with_sliding_window_filter: merged into {len(merged_results)} results")
        
        # return merged_results
        
        # 按文件合并；若提供 extra_filter_rule，则按文件分别过滤，避免跨文件内容相互干扰。
        groups = {}
        for c in chunks:
            filename = c.get("filename") or c.get("id") or ""
            content_text = c.get("content") or c.get("answer") or ""
            if not content_text:
                continue
            content_text = content_text.strip()
            if not content_text:
                continue
            groups.setdefault(filename, []).append(content_text)

        results = []
        for fn, parts in groups.items():
            merged_text = "\n\n".join(parts).strip()
            if not merged_text:
                continue

            if extra_filter_rule:
                filtered_text = merged_text
                # try:
                #     filtered_text = self.filter_text(merged_text, filter_rule=extra_filter_rule)
                # except Exception as e:
                #     logs.warn(
                #         f"recall_with_sliding_window_filter: per-file filtering failed for filename={fn}: {e}, returning merged text"
                #     )
                #     filtered_text = merged_text
            else:
                filtered_text = merged_text

            if filtered_text:
                results.append({
                    "filename": fn or "",
                    "content": filtered_text,
                })

        logs.info(
            f"recall_with_sliding_window_filter: grouped_and_filtered_results={json.dumps(results, ensure_ascii=False, indent=2, default=str)}"
        )
        return results
    
    def _sliding_window_filter(
        self,
        chunks: List[Dict[str, Any]],
        extra_filter_rule: Optional[str] = None,
        window_size: int = 3,
        step_size: int = 1,
    ) -> List[Dict[str, Any]]:
        """
        对分片列表使用滑动窗口进行过滤和内容修改。
        
        参数:
          - chunks: 原始分片列表
          - extra_filter_rule: 可选的优先保留规则文本，传递给 _filter_and_modify_window 用作 LLM 提示
          - window_size: 窗口大小
          - step_size: 步长
        
        返回:
          - 过滤和修改后的分片列表
        """
        if not chunks or window_size <= 0 or step_size <= 0:
            return chunks
        
        # 按 chunk_id 排序以保证顺序
        sorted_chunks = sorted(chunks, key=lambda x: x.get("id", ""))
        filtered_chunks = []
        processed_indices = set()  # 记录已处理的索引
        
        # 滑动窗口迭代（每次移动 step_size）
        for start_idx in range(0, len(sorted_chunks), step_size):
            end_idx = min(start_idx + window_size, len(sorted_chunks))
            window_chunks = sorted_chunks[start_idx:end_idx]
            
            if not window_chunks:
                break
            
            logs.info(f"_sliding_window_filter: processing window [{start_idx}:{end_idx}]")
            
            # 对窗口内的分片进行过滤和修改，传递 extra_filter_rule
            if extra_filter_rule:
                filtered_window = self._llm_filter.filter_and_modify_window(window_chunks, extra_filter_rule=extra_filter_rule)
            else:
                # 如果没有 extra_filter_rule，直接保留窗口内容
                filtered_window = window_chunks
            
            # 将过滤结果添加到最终列表 (避免重复添加)
            for idx, chunk in enumerate(filtered_window):
                absolute_idx = start_idx + idx
                if absolute_idx not in processed_indices:
                    filtered_chunks.append(chunk)
                    processed_indices.add(absolute_idx)
        
        return filtered_chunks
    
    
    def _merge_filtered_chunks(self, chunks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        合并过滤后的分片。
        按文档和连续的 chunk_id 分组合并。
        
        参数:
          - chunks: 过滤后的分片列表
        
        返回:
          - 合并后的结果列表
        """
        if not chunks:
            return []
        
        # 按文档分组
        doc_groups = {}  # doc_id -> {chunk_idx: chunk_dict}
        for chunk in chunks:
            chunk_id = self._extract_chunk_id(chunk.get("id", ""))
            if not chunk_id:
                continue
            
            parts = chunk_id.rsplit(":", 1)
            if len(parts) == 2:
                try:
                    doc_id = parts[0]
                    chunk_idx = int(parts[1])
                    if doc_id not in doc_groups:
                        doc_groups[doc_id] = {}
                    doc_groups[doc_id][chunk_idx] = chunk
                except ValueError:
                    pass
        
        # 合并每个文档的连续分片
        merged_results = []
        for doc_id, chunk_map in doc_groups.items():
            indices = sorted(chunk_map.keys())
            segments = self._get_consecutive_segments(indices)
            
            for segment in segments:
                # 合并segment内的内容
                contents = []
                chunk_ids = []
                filename = ""
                
                for idx in segment:
                    chunk = chunk_map[idx]
                    content = chunk.get("content", "")
                    if content.strip():
                        contents.append(content.strip())
                    chunk_ids.append(f"{doc_id}:{idx:04d}")
                    if not filename:
                        filename = chunk.get("filename", "")
                
                if contents:
                    merged_results.append({
                        "filename": filename or doc_id,
                        "chunk_ids": chunk_ids,
                        "content": "\n\n".join(contents),
                    })
        return merged_results

    def filter_text(
        self,
        text: str,
        filter_rule: Optional[str] = None,
    ) -> str:
        if not text or not text.strip():
            return ""
        
        # multi_round_filter_and_modify_window 返回可能是 list[dict] ；
        # 如果返回的是 dict 列表，提取其中的 content 并合并为字符串返回；
        # 若返回的是其他形式的列表（非 dict 列表），视为不被支持并直接抛错。
        res = self._llm_filter.multi_round_filter_and_modify_window(text, extra_filter_rule=filter_rule)
        if isinstance(res, list):
            if all(isinstance(r, dict) for r in res):
                contents = [str(r.get("content", "")).strip() for r in res if r and r.get("content")]
                return "\n\n".join(contents).strip()
            # 明确抛出异常以提示上层调用者处理不支持的返回格式
            raise ValueError("LLMFilter.multi_round_filter_and_modify_window returned unsupported list format")
        # 非列表则直接字符串化返回
        return str(res).strip()
        


