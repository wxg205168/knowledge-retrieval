from __future__ import annotations

"""
chapter_regex_splitter.py

Chapter-aware splitter that:
- Inherits from RecursiveCharacterTextSplitter
- Supports regex separators for both "chapter" and "content" separators
- Treats chapter separators as top-level boundaries: chunk_overlap MUST NOT cross chapters.
  i.e., we first split by chapter separators, and then apply recursive splitting inside each chapter.
"""

from typing import Iterable, List, Optional
from pathlib import Path
import hashlib
import re
import json
import unicodedata
from functools import lru_cache
from commons import logs
from .llm_client import get_chat_openai
from langchain_text_splitters.base import Language
from langchain_core.messages import SystemMessage, HumanMessage

# Prefer LangChain splitters as in project conventions
try:
    from langchain.text_splitter import RecursiveCharacterTextSplitter
except Exception:
    try:
        from langchain_text_splitters import RecursiveCharacterTextSplitter  # type: ignore
    except Exception as e:  # pragma: no cover
        raise ImportError(
            "LangChain text splitters are required. Please install 'langchain' "
            "or 'langchain-text-splitters'."
        ) from e


# Module-level cache for inferred chapter separators (keyed by text hash prefix)
_SEPARATOR_CACHE: dict[str, List[str]] = {}
_SEPARATOR_CACHE_MAX = 128


def _text_hash(text: str) -> str:
    return hashlib.md5(text[:2000].encode("utf-8")).hexdigest()


def infer_chapter_separators(text: str, llm=None, max_candidates: int = 4, retry_attempts: int = 1) -> List[str]:
    """
    Infer chapter/section separator regexes from `text` using an LLM.
    Results are cached by text hash to avoid repeated LLM calls for the same document structure.

    Parameters:
    - max_candidates: maximum number of candidate separator patterns to return (default: 3)

    Behavior:
    - If `llm` is provided, call it with a prompt asking for a JSON array of regex strings (priority order).
    - If `llm` not provided , attempt to build one via get_chat_openai(None).
    - If LLM is unavailable or fails, fall back to simple heuristic patterns.
    - Return the inferred regex list.

    Note: the LLM prompt requests only a JSON array of regex strings so parsing is straightforward.
    """
    if not text:
        return []

    # Check cache first
    cache_key = _text_hash(text)
    if cache_key in _SEPARATOR_CACHE:
        return _SEPARATOR_CACHE[cache_key]

    # Try to obtain an llm model if not passed
    if llm is None :
        try:
            llm = get_chat_openai()
        except Exception:
            llm = None

    candidates: List[str] | None = []
    if llm is not None:
        # 将 prompt 拆分为 SystemMessage（系统提示）与 HumanMessage（用户输入示例）
        system_prompt = (
            "任务描述：\n"
            "你是一个文本分析助手。请分析下面的文档并推断用于表示“章节/节/条/编号”标题的常见格式。\n\n"
            "总体要求：\n"
            f"- 按优先级从高到低返回一个 JSON 数组（最多 {max_candidates} 项）。\n"
            "- 数组中每一项必须是一个字符串，表示同一层级的匹配模式集合；同一层级的多种短模式可用 '|' 连接。\n"
            "- 模式字符串应该由从行首开始的非空的字符构成。\n"
            "- 注意：不要使用正则表达式。**每一项必须使用原文（文字）形式**，直接对应文档中出现的标题标记或编号样式，例如 '#', '##', '第一章', '第一节', '1.1', '2.1.1' 等。\n"
            "- 注意：不要包含标题正文, 比如 '## 标题正文', '2.1 标题正文', '第一节 标题正文',  只保留 '##', '2.1', '第一节' 即可。\n"
            "输入（Input）：\n"
            "- 文本示例（供分析）；\n"
            "输出（Output）：\n"
            f"- 首先给出简要的分析过程, 之后严格返回一个 JSON 数组（最多 {max_candidates} 项），按优先级从高到低排列；不能包含注释或其他文本。\n"
            "- JSON 数组的每一项为字符串，表示该层级所有常见原文样式，内部用 '|' 分隔；同一层级中若有重复样式只列一次。\n\n"
            "返回格式示例：\n"
            '- 示例1: ["第一章|第二章|第三章", "第一节|第二节|第三节", "1.1|1.2|2.1|2.1.1"]\n'
            '- 示例2: ["#", "##", "###"]\n\n'
        )
        sample_text = shorten_text_by_line_with_punct(text)
        human_prompt = "文本示例：\n\n" + sample_text[:50000]
        try:
            # 调用并解析，解析失败时重试至多 3 次
            def _parse_llm_content_to_candidates(resp_text: str) -> List[str] | None:
                """
                尝试将 LLM 返回的文本解析为候选正则列表。
                返回：
                  - List[str]: 成功解析并返回列表（列表可能为空）
                  - None: 解析失败（JSON 不是数组或转换错误）
                  - 抛出异常: JSON 无法解析（上层循环应重试）
                """
                m = re.findall(r"\[\s*\".*?\"\s*(?:,\s*\".*?\"\s*)*\]|\[\s*\{[\s\S]*?\}\s*\]", resp_text, re.S)
                raw = (m[-1] if m else resp_text).strip()
                parsed = json.loads(raw)  # 解析失败时抛出异常 -> 上层重试
                if not isinstance(parsed, list):
                    logs.warn("LLM 返回的 JSON 不是数组，放弃 LLM 候选")
                    return None
                
                regex_candidates: List[str] = []
                for item in parsed:
                    if not isinstance(item, str):
                        continue
                    # item 示例 "第一章|第二章" 或 "#|##"；将每个备选项转为安全的正则
                    alts = [a.strip() for a in item.split("|") if a.strip()]
                    if not alts:
                        continue
                    try:
                        escaped_alts = [re.escape(a) for a in alts]
                        # 从行首匹配，允许可选的前导空白
                        # 确保替代项后不立即跟随非空白字符（避免 '#' 匹配 '##'）
                        pattern = r"^[\s#]*?(?:" + "|".join(escaped_alts) + r")(?:\.?)(?=\s|[^\d]|$)"
                        regex_candidates.append(pattern)
                    except Exception as conv_err:
                        logs.warn(f"转换 LLM 返回的模式为正则时出错，放弃 LLM 候选：{conv_err}")
                        return None
                
                return regex_candidates

            for attempt in range(1, retry_attempts + 1):
                try:
                    resp = llm.invoke([SystemMessage(content=system_prompt), HumanMessage(content=human_prompt)])
                except Exception as invoke_err:
                    logs.warn(f"调用 LLM 出错，尝试重试（{attempt}/{retry_attempts}）：{invoke_err}")
                    continue

                content = getattr(resp, "content", None)
                if not isinstance(content, str) or not content.strip():
                    logs.warn(f"LLM 响应为空，尝试重试（{attempt}/{retry_attempts}）")
                    continue

                try:
                    candidates = _parse_llm_content_to_candidates(content)
                    if candidates:
                        break
                    logs.warn(f"未能从 LLM 响应中解析出有效候选，尝试重试（{attempt}/{retry_attempts}）")
                except Exception as parse_err:
                    # JSON 解析失败，需要重试
                    logs.warn(f"解析 LLM 返回内容为 JSON 失败，尝试重试（{attempt}/{retry_attempts}）：{parse_err}")
                    candidates = None
        except Exception:
            candidates = None


    # If LLM failed to produce candidates, use heuristic defaults (split into prefix and suffix).
    prefix_heuristic_candidates = [
        r"^-{13,}$",
    ]
    suffix_heuristic_candidates = [
        r"^[\s#]*?(?:" + r"第[零一二三四五六七八九十百千0-9]+章" + r")(?:\.?)(?=\s|[^\d]|$)",
        r"^[\s#]*?(?:" + r"第[零一二三四五六七八九十百千0-9]+节" + r")(?:\.?)(?=\s|[^\d]|$)",

        r"^\s*?(?:" + r"#" + r")(?:\.?)(?=\s|[^\d]|$)",
        r"^\s*?(?:" + r"##" + r")(?:\.?)(?=\s|[^\d]|$)",

        r"^[\s#]*?(?:" + r"\d+(?:\.\d+)+" + r")(?:\.?)(?=\s|[^\d]|$)",
        r"^[\s#]*?(?:" + r"第[零一二三四五六七八九十]+条" + r")(?:\.?)(?=\s|[^\d]|$)",

        r"^\s*?(?:" + r"###" + r")(?:\.?)(?=\s|[^\d]|$)",
    ]
    if not candidates:
        candidates = prefix_heuristic_candidates + suffix_heuristic_candidates
    else:
        # prepend prefix heuristics (preserving their order) and append suffix heuristics,
        # while avoiding duplicates
        for hc in reversed(prefix_heuristic_candidates):
            if hc not in candidates:
                candidates.insert(0, hc)
        # for hc in suffix_heuristic_candidates:
        #     if hc not in candidates:
        #         candidates.append(hc)

    # Cache successful results
    if candidates and len(_SEPARATOR_CACHE) < _SEPARATOR_CACHE_MAX:
        _SEPARATOR_CACHE[cache_key] = candidates

    return candidates


def shorten_text_by_line_with_punct(
    text: str, max_line_length: int = 100, skip_markdown_table: bool = True
) -> str:
    """按行缩减：超长行在 max_line_length 后找最近标点截断（含标点），找不到则硬截断。
    max_line_length 以显示宽度计数：ASCII 字符=1，东亚字符（宽/全角）=2。"""
    if not text:
        return ""
    punct = "，。！？；、：, .!?;:。！？；、："  # 包含中文和常见 ASCII 标点（重复项无害）
    punct_chars = sorted(set(punct))
    punct_class = "[" + re.escape("".join(punct_chars)) + "]"

    def _display_len(s: str) -> int:
        return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in s)

    out_lines: List[str] = []
    for line in text.splitlines():
        # 可选跳过 Markdown 表格行
        if skip_markdown_table:
            stripped = line.strip()
            if stripped.startswith("|") and stripped.endswith("|") and stripped.count("|") >= 3:
                continue

        if _display_len(line) <= max_line_length:
            out_lines.append(line)
            continue

        # 找到达到或超过 display 长度 max_line_length 的字符索引 pos
        disp = 0
        pos = 0
        for i, ch in enumerate(line):
            disp += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
            pos = i + 1
            if disp >= max_line_length:
                break

        tail = line[pos:]
        m = re.search(punct_class, tail)
        if m:
            cut_pos = pos + m.start() + 1  # 包含该标点
            out_lines.append(line[:cut_pos])
        else:
            out_lines.append(line[:pos])

    # 如果按显示宽度计算总长度超过阈值，则按规则逐步删除行以压缩：
    # 规则：按字符计（使用 _display_len），若总长度超过 20000，
    # 则“隔三行去掉一行”（即在可删除行中每 4 个保留 3 个、丢弃第 4 个）。
    # 以 '#' 开头的行不被删除且不计入“隔三行”计数。重复该过程，直到总长度 <= 20000 或无法再删除为止。
    MAX_TOTAL_DISPLAY = 10000

    def _total_display_len_from_lines(lines: List[str]) -> int:
        return sum(_display_len(ln) + 1 for ln in lines)  # +1 计入换行符的显示长度

    result_lines = out_lines
    if _total_display_len_from_lines(result_lines) > MAX_TOTAL_DISPLAY:
        # 迭代压缩
        while True:
            new_lines: List[str] = []
            removable_counter = 0  # 仅计数非 '#' 开头的行（可被删除的行）
            removed_any = False
            for ln in result_lines:
                stripped = ln.lstrip()
                # 保护以 '#' 开头、以 '第' 开头、以阿拉伯数字或中文数字开头的行（这些通常是章节/条目标题）
                if re.match(r"^(?:#|第|\d|[零一二三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖拾])", stripped):
                    new_lines.append(ln)
                else:
                    # 在非受保护行中，隔两行删除一行（即在可删除行中每 3 个保留 2 个、丢弃第 3 个）
                    if removable_counter % 3 == 2:
                        removed_any = True
                        # skip this line (delete)
                    else:
                        new_lines.append(ln)
                    removable_counter += 1
            # 若本轮未删除任何行，无法继续压缩，跳出以避免死循环
            if not removed_any:
                break
            result_lines = new_lines
            if _total_display_len_from_lines(result_lines) <= MAX_TOTAL_DISPLAY:
                break

    return "\n".join(result_lines)

def infer_format_and_get_separators(
    text: str, llm=None, retry_attempts: int = 3
) -> Optional[List[str]]:
    """
    Infer whether `text` is Markdown, HTML, or other using an LLM (with a simple heuristic
    fallback). If Markdown or HTML is detected, return the separators list provided by
    RecursiveCharacterTextSplitter.get_separators_for_language(Language.MARKDOWN/HTML).

    Returns:
        - list[str]: separators (as returned by langchain splitter) when markdown/html detected
        - None: when unknown or not markdown/html
    """
    if not text:
        return None

    # Try to obtain an llm model if not passed
    if llm is None :
        try:
            llm = get_chat_openai()
        except Exception:
            llm = None

    response: str | None = None
    if llm is not None:
        prompt = (
            "任务：\n"
            "请判断下列文本的格式（仅在最后一行严格返回一个词）：\"markdown\"、\"html\" 或 \"other\"。"
            " 不要添加其他说明或格式化。下面是文本示例：\n\n"
            f"{text[:1000]}"
        )
        try:
            for attempt in range(1, retry_attempts + 1):
                resp = llm.invoke(prompt)
                content = getattr(resp, "content", None)
                if not isinstance(content, str) or not content.strip():
                    logs.warn(f"LLM 响应为空，尝试重试（{attempt}/{retry_attempts}）")
                    if attempt >= retry_attempts:
                        response = None
                        break
                    continue
                response = content.strip().lower()
                break
        except Exception:
            response = None

    detected: Optional[str] = None
    if response:
        # try to extract one of the target tokens
        if "markdown" in response:
            detected = "markdown"
        elif "html" in response:
            detected = "html"
        elif "other" in response:
            detected = "other"

    # Heuristic fallback if LLM unavailable or did not decide
    if not detected:
        try:
            if re.search(r"<(html|body|div|p|h[1-6])\b", text, flags=re.I):
                detected = "html"
            elif re.search(r"^\s{0,3}#{1,6}\s+", text, flags=re.M):
                detected = "markdown"
            else:
                detected = "other"
        except Exception:
            detected = "other"

    if detected == "markdown":
        try:
            return RecursiveCharacterTextSplitter.get_separators_for_language(
                Language.MARKDOWN
            )[:-4]
        except Exception as err:
            logs.warn(f"获取 Markdown 分隔符失败：{err}")
            return None
    if detected == "html":
        try:
            return RecursiveCharacterTextSplitter.get_separators_for_language(
                Language.HTML
            )
        except Exception as err:
            logs.warn(f"获取 HTML 分隔符失败：{err}")
            return None

    return None


def infer_separators(
    text: str, llm=None, max_candidates: int = 3
) -> List[str]:
    """
    Wrapper that first tries format-based separators (Markdown/HTML) via
    `infer_format_and_get_separators`. If that yields nothing, falls back to
    `infer_chapter_separators`.

    Always returns a list (possibly empty) of separator patterns.
    """
    if not text:
        return []

    # Prefer chapter-aware separators first; fall back to format-based (Markdown/HTML) separators.
    try:
        candidates = infer_chapter_separators(text, llm=llm, max_candidates=max_candidates)
        if candidates:
            return candidates
    except Exception as err:
        logs.warn(f"infer_chapter_separators failed: {err}")
 
    try:
        seps = infer_format_and_get_separators(text, llm=llm)
        if seps:
            return seps
    except Exception as err:
        logs.warn(f"infer_format_and_get_separators failed: {err}")
 
    return []

_inner_separators = [
    "\n\n",
    "。",
    "\n",
    "！",
    "？",
    "；",
    re.escape("!"),
    re.escape("?"),
    # ".",
    r'(?<!\d)\.(?!\d)',
    ";",
    "，",
    ",",
    r"\s+",
    "",
]

class ChapterRegexSplitter(RecursiveCharacterTextSplitter):
    """
    Chapter-aware RecursiveCharacterTextSplitter.

    Parameters
    - chapter_separators: list of separators used to split top-level chapters.
        Each item may be a literal string or a regex fragment depending on is_chapter_regex.
        If None -> automatically infers separators from text using LLM during split_text().
        If empty list [] -> falls back to normal RecursiveCharacterTextSplitter behavior.
    - is_chapter_regex: whether chapter_separators entries are regex patterns.
    - chapter_keep_separator: whether to keep the chapter separator with the chapter text.
        (behaves similarly to RecursiveCharacterTextSplitter.keep_separator)
    - All other kwargs are forwarded to RecursiveCharacterTextSplitter (chunk_size, chunk_overlap,
      separators/content separators, is_separator_regex for content separators, keep_separator, etc.)

    Behavior:
    1. If chapter_separators is None -> automatically infers separators from the input text using infer_separators().
    2. If chapter_separators provided (non-empty) -> first split text into chapters using those separators.
       The split respects chapter_keep_separator and is_chapter_regex.
    3. For each chapter:
       - If the chapter length <= chunk_size -> returned as-is (no overlap effect across chapters).
       - Else -> recursively split inside the chapter using the parent class logic (content separators,
         chunk_overlap applies only within the chapter).
    """

    def __init__(
        self,
        chapter_separators: Optional[List[str]] = None,
        is_chapter_regex: bool = True,
        chapter_keep_separator: bool = True,
        # RecursiveCharacterTextSplitter kwargs:
        separators: Optional[List[str]] = _inner_separators,
        is_separator_regex: bool = True,
        keep_separator: bool | str = "end",
        **kwargs,
    ) -> None:
        super().__init__(separators=separators, is_separator_regex=is_separator_regex, keep_separator=keep_separator, **kwargs)
        self._chapter_separators = chapter_separators
        self._is_chapter_regex = is_chapter_regex
        self._chapter_keep_separator = chapter_keep_separator

    def _split_by_chapters(self, text: str) -> List[str]:
        """
        Recursively split text into chapter blocks using chapter_separators with priority.
        Behavior mirrors RecursiveCharacterTextSplitter's recursive separator selection:
        - Try separators in order; pick the first that matches anywhere in `text`.
        - Use that separator to split `text` (keeping separator according to chapter_keep_separator).
        - For each split piece longer than chunk_size, recurse with the remaining lower-priority separators.
        - This ensures chapter separators are prioritized and applied recursively, similar to RCTS.
        """
        if not self._chapter_separators:
            return [text]

        def _split_recursive(t: str, separators: List[str]) -> List[str]:
            final_chunks: List[str] = []
            # Determine separator to use (by priority order)
            separator = separators[-1]
            new_separators: List[str] = []
            for i, _s in enumerate(separators):
                if not _s:
                    separator = _s
                    break
                sep_pattern = _s if self._is_chapter_regex else re.escape(_s)
                if re.search(sep_pattern, t, flags=re.MULTILINE):
                    separator = _s
                    new_separators = separators[i + 1 :]
                    break

            sep_pattern = separator if self._is_chapter_regex else re.escape(separator)
            # Split with/without keeping separator
            if separator:
                if self._chapter_keep_separator:
                    parts = re.split(f"({sep_pattern})", t, flags=re.MULTILINE)
                    blocks: List[str] = []
                    leading = parts[0] if parts else ""
                    if leading:
                        blocks.append(leading)
                    i = 1
                    while i < len(parts):
                        sep = parts[i]
                        following = parts[i + 1] if i + 1 < len(parts) else ""
                        blocks.append(sep + following)
                        i += 2
                    splits = [b for b in blocks if b]
                else:
                    splits = [s for s in re.split(sep_pattern, t, flags=re.MULTILINE) if s]
            else:
                # empty separator => treat as no-op (character-level not applicable for chapter-level)
                splits = [t]

            # Now apply merging / recursive splitting similar to RCTS
            merge_sep = "" if self._chapter_keep_separator else separator
            good_splits: List[str] = []
            for s in splits:
                if self._length_function(s) < self._chunk_size:
                    good_splits.append(s)
                else:
                    if good_splits:
                        merged = self._merge_splits_with_nooverlap(good_splits, merge_sep)
                        final_chunks.extend(merged)
                        good_splits = []
                    if not new_separators:
                        final_chunks.append(s)
                    else:
                        other = _split_recursive(s, new_separators)
                        final_chunks.extend(other)
            if good_splits:
                merged = self._merge_splits_with_nooverlap(good_splits, merge_sep)
                final_chunks.extend(merged)
            return final_chunks

        return _split_recursive(text, list(self._chapter_separators))

    def split_text(self, text: str) -> List[str]:
        """
        Top-level split:
        - Split by chapters (if configured)
        - For each chapter, if length <= chunk_size -> keep
                          else -> apply recursive splitting (content separators) within chapter only
        """
        if not text:
            return []
        
        if self._chapter_separators is None:
            infer_seps = infer_separators(text=text)
            self._chapter_separators = infer_seps
            logs.info(f"自动推断的章节分隔符: {infer_seps}")

        # If no chapter separators configured, fallback to normal behavior
        if not self._chapter_separators:
            return super().split_text(text)

        final_chunks: List[str] = []
        chapters = self._split_by_chapters(text)

        for chap in chapters:
            # If chapter is short enough, return as single chunk (no cross-chapter overlap)
            if self._length_function(chap) <= self._chunk_size:
                final_chunks.append(chap)
                continue

            # For long chapters, reuse RecursiveCharacterTextSplitter's internal logic.
            # Use _split_text to apply separators recursion with overlap restricted to within chapter.
            # _split_text expects separators list (we pass self._separators).
            try:
                parts = self._split_text(chap, self._separators)
            except Exception:
                # As a safety fallback, call super().split_text on the chapter
                parts = super().split_text(chap)

            final_chunks.extend(parts)

        # final_chunks = self._merge_splits_with_nooverlap(final_chunks, "\n")
        return final_chunks


    def _merge_splits_with_nooverlap(self, splits: Iterable[str], separator: str) -> list[str]:
        # We now want to combine these smaller pieces into medium size
        # chunks to send to the LLM.
        separator_len = self._length_function(separator)

        docs = []
        current_doc: list[str] = []
        total = 0
        for d in splits:
            len_ = self._length_function(d)
            if (
                total + len_ + (separator_len if len(current_doc) > 0 else 0)
                > self._chunk_size
            ):
                if total > self._chunk_size:
                    logs.warn(
                        "Created a chunk of size %d, which is longer than the "
                        "specified %d",
                        total,
                        self._chunk_size,
                    )
                if len(current_doc) > 0:
                    doc = self._join_docs(current_doc, separator)
                    if doc is not None:
                        docs.append(doc)
                current_doc = []
                total = 0
            current_doc.append(d)
            total += len_ + (separator_len if len(current_doc) > 1 else 0)
        doc = self._join_docs(current_doc, separator)
        if doc is not None:
            docs.append(doc)
        return docs
