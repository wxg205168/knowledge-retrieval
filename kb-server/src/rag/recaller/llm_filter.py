# -*- coding: utf-8 -*-
"""
LLM-based filtering utilities for RAG recall results.

This module provides LLM-powered filtering methods to refine recall results
based on task context and custom rules.
"""
import json
import re
from typing import List, Optional, Any, Dict, TypedDict, Callable
from difflib import SequenceMatcher

from commons.confs import Configer
from rag.llm_client import get_chat_openai_with_json_retry, get_chat_openai, parse_json_from_text
from langchain_core.messages import SystemMessage, HumanMessage
from rag.chapter_regex_splitter import ChapterRegexSplitter, shorten_text_by_line_with_punct

# Import logger from parent module
try:
    from .agentic_recaller import logs
except ImportError:
    # Fallback if circular import occurs
    from .agentic_recaller import _FileLogger
    logs = _FileLogger("/tmp/memfs/log/agentic_recaller.log")


def _extract_filter_keywords(rule: str) -> List[str]:
    """
    从过滤规则文本中抽取高区分度标识符关键词，用于本地预筛章节 chunk。

    只抽含字母的字母数字串（如 cpxx0201MMDD、IS101、CPXX0201MMDD），跳过纯数字/版本号
    （如 1.68、4.11）和过短串。返回小写去重列表。

    纯中文或无可识别标识符的规则返回空列表（上层据此回退全量 LLM 过滤，保持原行为）。
    """
    if not rule:
        return []
    raw = re.findall(r"[A-Za-z0-9_\-]{4,}", rule)
    kws: List[str] = []
    seen = set()
    for t in raw:
        if not re.search(r"[A-Za-z]", t):  # 跳过纯数字/版本号
            continue
        # 去掉常见文件扩展名，使匹配更宽松（cpxx0201MMDD.txt -> cpxx0201MMDD）
        core = re.sub(r"\.(txt|docx?|pdf|csv|json|md|xlsx?)$", "", t, flags=re.I)
        if len(core) < 4:
            continue
        low = core.lower()
        if low not in seen:
            seen.add(low)
            kws.append(low)
    return kws


class FilterResultForLLMFilter(TypedDict, total=False):
    """Type definition for filter result items."""
    title: str
    content: str


class LLMFilter:
    """LLM-based filtering for recall results."""
    
    def __init__(self, conf: Optional[Configer] = None):
        """
        Initialize LLM filter.
        
        Args:
            conf: Configuration object
        """
        self._conf = conf or Configer()
        # lazy init; may be None if config incomplete
        try:
            self._llm = get_chat_openai_with_json_retry(self._conf)
        except Exception:
            self._llm = None
    
    def filter_results(
        self,
        results: List[FilterResultForLLMFilter],
        task_context: str,
        extract_content_fn: Optional[Callable[[FilterResultForLLMFilter], str]] = None,
        guide_override: Optional[str] = None
    ) -> List[FilterResultForLLMFilter]:
        """
        提取结果中的内容，使用 LLM 进行过滤，然后与原结果进行匹配。
        
        参数：
          - results: 原始搜索结果列表
          - task_context: 任务背景/上下文
          - extract_content_fn: 可选的回调函数，签名为 (item: Dict) -> str，用于从 item 中提取内容。
                               若未提供，则使用默认逻辑：content > question > answer
          - guide_override: 可选自定义 LLM guide 字符串；若不为 None，则传递给 filter_contents_by_llm 用以替换默认构建的 guide。
         
        返回：
          - 过滤后匹配的结果列表
        """
        # 默认的内容提取回调
        if extract_content_fn is None:
            extract_content_fn = lambda item: item.get("content") or item.get("question") or item.get("answer") or ""
        
        # 提取所有 content/answer
        contents = []
        for item in results:
            content = extract_content_fn(item)
            if content.strip():
                contents.append(content.strip())

        logs.info(f"filter_results: contents={json.dumps(contents, ensure_ascii=False, indent=2, default=str)}")
        if not contents:
            return []

        # 使用 LLM 进行过滤（可通过 guide_override 定制）
        filtered_contents = self.filter_contents_by_llm(contents, task_context, guide_override=guide_override)
        
        # 将过滤后的结果与原结果进行匹配（使用 difflib 进行模糊匹配）
        filtered_results = []
        similarity_threshold = 0.9  # 相似度阈值
        for item in results:
            content = extract_content_fn(item)
            content = content.strip()
            if not content:
                continue
            
            # 检查是否有相似的内容在过滤结果中
            for filtered_content in filtered_contents:
                similarity = SequenceMatcher(None, content, filtered_content).ratio()
                if similarity >= similarity_threshold:
                    filtered_results.append(item)
                    break
        
        logs.info(f"filter_results: filtered {len(filtered_results)} items from {len(results)} results")
        return filtered_results

    def filter_contents_by_llm(
        self,
        contents: List[str],
        task_context: str,
        guide_override: Optional[str] = None
    ) -> set:
        """
        使用 LLM 根据任务背景过滤内容列表。

        参数：
          - contents: 待过滤的内容列表
          - task_context: 任务背景/上下文
          - guide_override: 可选自定义 LLM guide字符串；若不为 None，则使用该字符串替代函数内默认构造的 guide。
            默认值 None 表示沿用基于 task_context 的默认 guide 文本。

        返回：
          - 与背景相关的内容集合
        """
        client = self._llm or (get_chat_openai_with_json_retry(self._conf) if self._conf else None)
        if not client or not SystemMessage or not HumanMessage:
            # 如果没有 LLM 客户端，返回全部内容
            return set(contents)
        
        filtered_contents = set()
        batch_size = 10
        for i in range(0, len(contents), batch_size):
            batch = contents[i:i + batch_size]
            # 构建绝对索引映射（键为字符串形式的绝对索引）
            batch_map = {str(idx): c for idx, c in enumerate(batch)}
            logs.info(f"filter_contents_by_llm: batch_map={json.dumps(batch_map, ensure_ascii=False, indent=2, default=str)}")
            try:
                # 计算至少需要过滤掉的数量：batch_map 大小的 1/3
                # min_filter_count = max(1, len(batch_map) // 4)
                min_filter_count = len(batch_map) // 4
                max_keep_count = len(batch_map) - min_filter_count
                
                if guide_override is not None:
                    guide = guide_override
                else:
                    guide = (
                        "你是信息相关性判断专家，擅长根据给定背景判断文本与背景的相关性。\n"
                        "- 背景信息：\n"
                        "```\n" + (task_context or "(无)") + "\n```\n\n"
                        '- 任务：判断每条内容是否与背景信息相关。\n'
                        '- 输入为一个 JSON 对象，键为字符串索引（如 "0"），值为对应内容。示例输入：{"0":"第0条内容...","1":"第1条内容..."}\n'
                        f'- 输出要求：先给出简短的推理过程，最后一行严格返回一个 JSON 数组，仅包含相关项的索引（必须是输入的 JSON 对象的 key；可用字符串或数字形式），例如 [0,1] 或 [\"0\",\"1\"]。按相关性, 返回的索引个数不超过 {max_keep_count} 个（即至少过滤掉 {min_filter_count} 个）。\n'
                        f'- 边界条件：返回最多 {max_keep_count} 个最相关的索引；若无任何内容相关，返回空数组 []。\n'
                    )
                user = f"待判断的内容（索引->内容）：\n{json.dumps(batch_map, ensure_ascii=False, indent=2)}"
                parsed = client.invoke([SystemMessage(content=guide), HumanMessage(content=user)])
                
                if isinstance(parsed, list):
                    logs.info(f"filter_contents_by_llm: parsed_indices={json.dumps(parsed, ensure_ascii=False, indent=2, default=str)}")
                    for idx_item in parsed:
                        try:
                            idx = int(str(idx_item).strip())
                            # 检查索引有效性并根据索引添加原始内容
                            if 0 <= idx < len(batch):
                                filtered_contents.add(batch[idx])
                            else:
                                logs.warn(f"LLM 返回索引超出范围：{idx}")
                        except Exception:
                            logs.warn(f"无法解析索引：{idx_item}")
                else:
                    logs.warn(f"LLM 过滤结果未返回列表，parsed_preview={str(parsed)[:500]}")
            except Exception as e:
                logs.warn(f"LLM 过滤结果失败：{e}")
                # 过滤该 batch 失败：保留该 batch 原始内容继续处理
                filtered_contents.update(batch)
                continue
        
        return filtered_contents

    def filter_results_with_extra_rule(
        self,
        processed: List[Dict[str, Any]],
        task_context: str,
        extra_filter_rule: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        为 processed 构建提示词（包含可选的 extra_filter_rule），并调用 filter_results 返回最终过滤结果。
        
        参数：
          - processed: 待过滤的结果列表
          - task_context: 任务背景/上下文
          - extra_filter_rule: 可选的优先保留规则文本
        
        返回：
          - 过滤后的结果列表
        """
        guide = (
            "你是信息相关性判断专家，擅长根据给定背景判断文本与背景的相关性。\n\n"
            "- 背景信息：\n"
            "```\n" + (task_context or "(无)") + "\n```\n\n"
        )
        if extra_filter_rule:
            guide += (
                "- 优先规则（请严格按照下列规则判断；满足则直接保留该条目，无需进行相关性判定；违反则直接过滤该条目）：\n"
                + (extra_filter_rule or "(empty)") + "\n\n"
            )
        guide += (
            '- 判断规则：判断每条内容是否与背景信息相关, 保留高度相关的内容。\n'
            '- 输入格式：一个 JSON 对象，键为字符串索引（如 "0"），值为对应内容。示例：{"0":"第0条内容...","1":"第1条内容..."}\n'
            f'- 输出要求：先给出简短的推理过程，最后一行严格返回一个 JSON 数组，仅包含相关项的索引（必须是输入的 JSON 对象的 key；可用字符串或数字形式），例如 [0,1] 或 [\"0\",\"1\"]。\n'
            f'- 边界条件：若全部内容都相关，返回全部索引组成的数组；若无任何内容相关，返回空数组 []。\n'
        )
        return self.filter_results(
            processed,
            task_context,
            extract_content_fn=lambda i: (f"filename: {i.get('filename')};" if i.get("filename") else "") + i.get("content") or "",
            guide_override=guide
        )
    
    def filter_and_modify_window(
        self,
        window_chunks: List[FilterResultForLLMFilter],
        extra_filter_rule: str,
    ) -> List[Dict[str, Any]]:
        """
        对窗口内的分片进行过滤和内容修改。
        
        参考 filter_results_with_extra_rule 的实现，但针对窗口过滤场景进行调整。
        
        参数:
          - window_chunks: 窗口内的分片列表
          - extra_filter_rule: 优先保留规则文本（会追加到 LLM 提示）
        
        返回:
          - 过滤和修改后的分片列表
        """
        if not window_chunks:
            return []
        
        # 构建提示词（基于规则的过滤判断）
        guide = (
            "你是信息过滤专家，擅长根据给定规则判断文本是否符合要求。\n\n"
            f"- 过滤规则（请严格按照下列规则判断；满足则直接保留该条目；违反则直接过滤该条目）：\n{extra_filter_rule}\n\n"
            "- 额外注意事项（仅作判断参考，不改变输入格式）：\n"
            "  - 若规则需要基于章节来判断，请参考片段中出现的章节名称来判断，而不是用片段正文进行推理判断。\n"
            "  - 判断时请结合相邻片段，推断该片段所属章节或位置，并据此综合判断是否符合规则。\n\n"
            '- 输入格式：一个 JSON 对象，键为字符串索引（如 "0"），值为对应内容。示例：{"0":"第0条内容...","1":"第1条内容..."}\n'
            '- 输出要求：先给出推理过程，最后一行严格返回一个 JSON 数组，仅包含符合规则的索引（字符串或数字），例如 [0,1] 或 [\"0\",\"1\"]。\n'
            '- 边界条件：若全部内容都符合规则，返回全部索引组成的数组；若无任何内容符合规则，返回空数组 []。\n'
        )
        
        # 使用 filter_results 进行过滤（参考 filter_results_with_extra_rule 的调用方式）
        filtered = self.filter_results(
            window_chunks,
            task_context="",  # 不使用 task_context
            extract_content_fn=lambda i: (f"filename: {i.get('filename')};" if i.get("filename") else "") + i.get("content") or "",
            guide_override=guide
        )
        
        return filtered

    def multi_round_filter_and_modify_window(
        self,
        text: str,
        extra_filter_rule: str,
        max_rounds: int = 1000,
    ) -> List[Dict[str, Any]]:
        """
        基于 multi_round_chat 的多轮窗口过滤与修改（使用 ChatOpenAIEx.multi_round_chat）。

        参数：
          - text: 原始文本（方法内部使用 ChapterRegexSplitter 切成片段）
          - extra_filter_rule: 额外优先保留规则文本（追加到 system prompt）
          - max_rounds: 最大轮次（默认 3）

        返回：保留的原始片段列表（每项为 dict，包含 "content" 字段）
        """
        if not text:
            return []

        # 仅替换未被转义的字面量\n；对于原始\\n保持不变
        replaceable_newline_count = len(re.findall(r"(?<!\\)\\n", text or ""))
        if replaceable_newline_count > 20:
            text = re.sub(r"(?<!\\)\\n", "\n", text or "")
            logs.info(
                f"TXT 后处理：可替换字面量\\n数量={replaceable_newline_count}，超过阈值20，已替换为真实换行"
            )
        else:
            logs.info(
                f"TXT 后处理：可替换字面量\\n数量={replaceable_newline_count}，未超过阈值20，不进行替换"
            )

        # 切分为片段（使用 ChapterRegexSplitter）
        try:
            # separators 显式置为, 只按章节拆分
            splitter = ChapterRegexSplitter(separators=["^\\s*#+"], chunk_size = 4000)
            chunks = splitter.split_text(text)
        except Exception as e:
            logs.warn(f"切分文本失败，回退为整段作为单个片段：{e}")
            chunks = [text]

        # 本地预筛：从规则中抽取标识符关键词，只对命中候选 chunk 跑 LLM（批量单次调用），
        # 大幅减少 LLM 轮次（200s -> 约1次调用）。无关键词或未命中则回退全量 multi_round（保持原行为）。
        keywords = _extract_filter_keywords(extra_filter_rule)
        if keywords:
            candidates = [c for c in chunks if any(kw in c.lower() for kw in keywords)]
            if candidates:
                logs.info(
                    f"multi_round_filter_and_modify_window: 预筛 {len(chunks)} chunks -> "
                    f"{len(candidates)} 候选(关键词={keywords}), 批量单次LLM过滤"
                )
                return self.filter_and_modify_batch(candidates, extra_filter_rule)
            logs.info(
                f"multi_round_filter_and_modify_window: 关键词={keywords} 未命中任何chunk, 回退全量multi_round"
            )
        else:
            logs.info(
                "multi_round_filter_and_modify_window: 规则无可识别标识符, 跳过预筛, 回退全量multi_round"
            )

        client = get_chat_openai(self._conf)
        if not client:
            # 无 LLM 客户端时，返回所有切分片段（保守策略）
            return [{"content": c} for c in chunks]

        simple_text = shorten_text_by_line_with_punct(text, 50)
        # system_prompt 包含规则与注意事项（每次输入为单个片段，输出采用特定行格式）
        def system_prompt():
            guide = (
                "你是信息过滤专家，擅长根据给定规则判断文本是否符合要求，并可以对保留的条目做必要的裁剪。\n\n"
                f"- 过滤规则：\n{extra_filter_rule}\n\n"
                "- 输入为整体文档的顺序切片片段（每次输入为一个片段的内容字符串）。\n"
                "- 输出要求：可先给出简要的分析过程, 在最后两行严格使用下列格式返回：\n"
                "[keep]:true 或 [keep]:false\n"
                "[content]:若 keep 为 true，请在[content]:提供裁剪后的保留内容；若 keep 为 false，省略该行。\n"
                "- 关于裁剪和章节完整性：\n"
                "  1. 切片可能切断章节或段落，若仅片段内部分内容符合规则，请裁剪, **注意裁剪只可在片段首尾进行裁剪**；\n"
                "  2. 裁剪时需结合对话历史进行判断，要保证章节的完整性。\n\n"
                # f"- 文档精简版（用于帮助判断文档结构/主题，供参考）：\n```\n{simple_text}\n```\n"
            )
            return guide

        # user_prompt_generator: 每轮返回对应的 chunk 文本（按顺序），超出范围返回 None 停止
        chunk_index = 0
        def user_prompt_generator(round_num: int, previous_response: Optional[str], context: dict) -> Optional[str]:
            nonlocal chunk_index
            if 0 <= chunk_index < len(chunks):
                c = chunks[chunk_index]
                chunk_index += 1
                return c
            return None

        def result_integrator(responses: list, context: dict):
            """
            解析多轮响应并合并所有被标记为 keep 的片段内容，返回单个合并文本。
            按 system_prompt 要求，单轮响应末尾应包含格式化行：
            [keep]:true/false
            [content]:...（当 keep 为 true 时）
            本集成器会遍历所有轮次响应，按轮次顺序收集 content 并合并为一个整体文本返回。
            返回格式：List[Dict]，单项为 {"content": "<combined_text>"}
            """
            if not responses:
                return []
            collected: List[str] = []
            for resp in responses:
                try:
                    response_text = resp[2] if len(resp) > 2 else str(resp)
                except Exception:
                    response_text = str(resp)
                if not response_text:
                    continue
                
                # 解析响应文本，查找 [keep] 和 [content] 标记
                keep = False
                content_part = None
                
                # 查找 [keep] 标记
                keep_match = re.search(r'\[keep\]\s*:\s*(true|false)', response_text, re.IGNORECASE)
                if keep_match:
                    keep = keep_match.group(1).lower() == "true"
                
                # 查找 [content] 标记，并提取其后的所有内容（包括换行）
                if keep:
                    # 匹配 [content]: 后的内容，直到字符串结束
                    content_match = re.search(r'\[content\]\s*:\s*(.*)', response_text, re.IGNORECASE | re.DOTALL)
                    if content_match:
                        # 提取 [content]: 后的所有内容（包括多行）
                        content_part = content_match.group(1).strip()
                    
                    if content_part:
                        collected.append(content_part)
                    else:
                        logs.warn("multi_round_filter_and_modify_window: 标记为 keep 但未找到 content，已跳过该轮响应。")
            
            combined = "\n\n".join(collected).strip()
            return [{"content":combined}]

        # 调用 multi_round_chat（由 ChatOpenAIEx 提供）
        try:
            return client.multi_round_chat(
                system_prompt=system_prompt,
                user_prompt_generator=user_prompt_generator,
                result_integrator=result_integrator,
                stop_condition=None,
                max_rounds=max_rounds,
            )
        except Exception as e:
            logs.warn(f"multi_round_filter_and_modify_window 调用失败：{e}")
            return [{"content": ch} for ch in chunks]

    def filter_and_modify_batch(
        self,
        chunks: List[str],
        extra_filter_rule: str,
        batch_size: int = 8,
    ) -> List[Dict[str, Any]]:
        """
        对预筛出的候选 chunk 批量做一次 LLM 过滤+裁剪（每批 ≤ batch_size 个 chunk 打成一次调用）。

        相比 multi_round 逐 chunk 一轮，把候选打成单次 JSON 调用，大幅减少 LLM 轮次；
        LLM 一次看到全部候选章节上下文，更利于章节完整性裁剪。

        参数：
          - chunks: 预筛后的候选片段文本列表
          - extra_filter_rule: 优先保留规则文本
          - batch_size: 每次 LLM 调用处理的片段数上限

        返回：保留并裁剪后的片段列表（每项为 {"content": ...}）
        """
        if not chunks:
            return []

        client = get_chat_openai_with_json_retry(self._conf)
        if not client:
            logs.warn("filter_and_modify_batch: 无 LLM 客户端, 返回候选原文")
            return [{"content": c} for c in chunks]

        kept: List[Dict[str, Any]] = []
        for i in range(0, len(chunks), batch_size):
            batch = chunks[i:i + batch_size]
            batch_map = {str(idx): c for idx, c in enumerate(batch)}
            guide = (
                "你是信息过滤专家，擅长根据给定规则判断文本是否符合要求，并可以对保留的条目做必要的裁剪。\n\n"
                f"- 过滤规则：\n{extra_filter_rule}\n\n"
                "- 输入为文档片段集合（JSON 对象，键为字符串索引，值为片段内容）。\n"
                "- 输出要求：严格返回一个 JSON 对象，键为需要保留的片段索引，值为该片段裁剪后的保留内容。\n"
                "  - 仅可在片段首尾裁剪以保持章节完整性；若整段符合规则可原样保留。\n"
                "- 边界条件：不符合规则的片段不要包含其索引；若全部不符合返回空对象 {}。\n"
                '- 示例输出：{"0":"裁剪后的内容...","2":"裁剪后的内容..."}\n'
            )
            user = f"待判断的片段（索引->内容）：\n{json.dumps(batch_map, ensure_ascii=False, indent=2)}"
            try:
                parsed = client.invoke([SystemMessage(content=guide), HumanMessage(content=user)])
                if isinstance(parsed, dict):
                    for idx_str, content in parsed.items():
                        try:
                            idx = int(str(idx_str).strip())
                        except Exception:
                            continue
                        if 0 <= idx < len(batch):
                            c = str(content).strip() if content else ""
                            # LLM 返回空内容时保留对应原文（避免丢失命中片段）
                            kept.append({"content": c if c else batch[idx]})
                        else:
                            logs.warn(f"filter_and_modify_batch: 索引超出范围 {idx_str}")
                elif isinstance(parsed, list):
                    # LLM 退化为索引列表（未给裁剪内容），保留对应原文
                    for idx_item in parsed:
                        try:
                            idx = int(str(idx_item).strip())
                        except Exception:
                            continue
                        if 0 <= idx < len(batch):
                            kept.append({"content": batch[idx]})
                else:
                    logs.warn(f"filter_and_modify_batch: 意外返回类型 {type(parsed)}, 保留该批原文")
                    kept.extend({"content": c} for c in batch)
            except Exception as e:
                logs.warn(f"filter_and_modify_batch: 批次失败 {e}, 保留该批原文")
                kept.extend({"content": c} for c in batch)

        logs.info(f"filter_and_modify_batch: 候选 {len(chunks)} 片段 -> 保留 {len(kept)} 片段")
        return kept