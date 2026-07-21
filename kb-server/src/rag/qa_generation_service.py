from __future__ import annotations

import re
import uuid
from typing import List, Optional, Tuple, Any
import json
from commons import logs

from .models import QAPair, ChunkUnit
from commons.confs import Configer
from .llm_client import get_chat_openai, fix_json_string
from .id_service import IdService
try:
    from langchain_core.messages import SystemMessage, HumanMessage
except Exception:
    SystemMessage = None
    HumanMessage = None


class QAGenerationService:
    """
    Lightweight QA generator via LLM with heuristic fallback.
    - Input: chunk.text
    - Output: 0~N QAPair per chunk
    - Quality control: simple dedup by normalized question
    """

    def __init__(
        self,
        conf: Optional[Configer] = None,
        id_service: Optional[IdService] = None,
    ) -> None:
        self._conf = conf
        # id service for constructing stable ids for generated QA
        self.id_service = id_service or IdService()
        # 尽量在初始化时构建；若 conf 缺失则懒加载失败后退回启发式
        self._llm = get_chat_openai(conf) if conf else None
        logs.info(
            f"问答生成服务初始化：LLM可用={bool(self._llm)}"
        )

    def generate(self, chunks: List[ChunkUnit], max_workers: int = 4) -> List[QAPair]:
        logs.info(f"开始问答生成：输入块数={len(chunks or [])} max_workers={max_workers}")
        qa_list: List[QAPair] = []
        chunks_list = chunks or []
        if not chunks_list:
            logs.info("问答生成完成：输入为空，返回空列表")
            return qa_list

        from concurrent.futures import ThreadPoolExecutor, as_completed

        def _process_chunk(ch: ChunkUnit):
            try:
                cand = self._gen_candidates_via_llm(ch) or self._gen_candidates_from_chunk(ch)
                seen = set()
                out: List[QAPair] = []
                for qa_index, (q, a) in enumerate(cand):
                    key = self._norm(q)
                    if not key or key in seen:
                        continue
                    seen.add(key)
                    out.append(
                        QAPair(
                            qa_id=self.id_service.make_qa_id(ch.chunk_id, qa_index),
                            doc_id=ch.doc_id,
                            chunk_id=ch.chunk_id,
                            question=q,
                            answer=a,
                            question_vector=None,
                            answer_vector=None,
                            metadata={"filename":ch.metadata["filename"], "source": "heuristic"},
                            tags=list(ch.tags or []),
                        )
                    )
                return out
            except Exception as e:
                logs.error(f"处理 chunk 生成问答失败 chunk={getattr(ch, 'chunk_id', None)} 错误={e}", e)
                return []

        workers = min(32, max(1, max_workers))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = [ex.submit(_process_chunk, ch) for ch in chunks_list]
            for fut in as_completed(futures):
                try:
                    chunk_qas = fut.result()
                    if chunk_qas:
                        qa_list.extend(chunk_qas)
                except Exception as e:
                    logs.error(f"并行问答生成任务异常：{e}", e)

        logs.info(f"问答生成完成：总问答数={len(qa_list)}")
        return qa_list

    def generate_qa(self, jsonl:str, doc_id:str, ) -> List[QAPair]:
        logs.info(f"开始转换问答对文本：")
        qa_list: List[QAPair] = []
        data_list = self._parse_qa_payload(jsonl)
        seen = set()
        for item in data_list:
            if not isinstance(item, dict):
                logs.warn(f"跳过非对象格式的问答项：type={type(item).__name__}")
                continue
            q = item.get('instruction')
            a = item.get('output')
            key = self._norm(q)
            if not key or key in seen:
                continue
            seen.add(key)
            qa_list.append(
                QAPair(
                    qa_id=str(uuid.uuid4()),
                    doc_id=doc_id,
                    chunk_id=None,
                    question=q,
                    answer=a,
                    question_vector=None,
                    answer_vector=None,
                    metadata={"source": "heuristic"},
                    tags=None,
                )
            )
        logs.info(f"问答对文本转化完成：总问答数={len(qa_list)}")
        return qa_list

    # ---- helpers

    @staticmethod
    def _parse_qa_payload(payload: str) -> List[dict]:
        """
        兼容以下输入格式：
        - JSON 数组: [{...}, {...}]
        - 单个 JSON 对象: {...}
        - JSONL: 一行一个 JSON 对象
        """
        if not isinstance(payload, str) or not payload.strip():
            return []

        raw = payload.strip()

        try:
            parsed = json.loads(fix_json_string(raw))
            if isinstance(parsed, list):
                return parsed
            if isinstance(parsed, dict):
                return [parsed]
        except Exception:
            pass

        data_list: List[dict] = []
        for line in raw.splitlines():
            line = line.strip().rstrip(",")
            if not line:
                continue
            parsed = json.loads(fix_json_string(line))
            if isinstance(parsed, list):
                data_list.extend(parsed)
            elif isinstance(parsed, dict):
                data_list.append(parsed)
            else:
                logs.warn(f"跳过无法识别的 JSONL 记录：type={type(parsed).__name__}")
        return data_list

    def _gen_candidates_via_llm(self, ch: ChunkUnit) -> List[Tuple[str, str]]:
        """
        Use LLM to generate QA pairs. Returns [] on failure.
        Output contract expected from LLM:
        - Strict JSON array of objects: [{"q": str, "a": str}, ...]
        - No extra narration.
        This outer method keeps chunk-specific error logging and delegates the
        actual LLM call and parsing to an inner method that accepts text.

        If the chunk text is large (>1000 chars) and an LLM is available,
        ask the LLM to semantically split the text into ~max_chunk-sized
        segments (default ~800) and generate QA for each segment, preserving
        the original fallback behavior.
        """
        try:
            if not self._llm and self._conf:
                # attempt lazy init once
                self._llm = get_chat_openai(self._conf)
            if not self._llm:
                return []

            text = (ch.text or "").strip()
            if not text:
                return []

            # For large texts, try semantic splitting via LLM, fallback to heuristic split
            if len(text) > 1000:
                segments: List[str] = []
                if self._llm:
                    try:
                        segments = self._split_text_via_llm(text, max_chunk=800)
                    except Exception as split_err:
                        logs.warn(f"LLM 分段失败，退回启发式分段：{split_err}")
                        segments = []

                if not segments:
                    # fallback: accumulate sentences into ~800-char segments
                    sents = self._split_sentences(text)
                    segs: List[str] = []
                    cur: List[str] = []
                    cur_len = 0
                    for s in sents:
                        slen = len(s)
                        if cur_len + slen + 1 > 800 and cur:
                            segs.append(" ".join(cur).strip())
                            cur = [s]
                            cur_len = slen
                        else:
                            cur.append(s)
                            cur_len += slen + 1
                    if cur:
                        segs.append(" ".join(cur).strip())
                    segments = segs

                results: List[Tuple[str, str]] = []
                for seg in segments:
                    try:
                        results.extend(self._gen_candidates_via_llm_text(seg))
                    except Exception as inner_err:
                        logs.warn(f"分段生成解析失败，继续下段（错误：{inner_err}）")
                        continue
                return results

            try:
                return self._gen_candidates_via_llm_text(text)
            except Exception as inner_err:
                logs.warn(f"LLM 调用或解析失败：{inner_err}")
                return []
        except Exception as e:
            logs.error(f"LLM 生成问答失败 chunk={ch.chunk_id} 错误={e}", e)
            return []

    def _gen_candidates_via_llm_text(self, text: str) -> List[Tuple[str, str]]:
        """
        Inner helper: accepts plain text and performs LLM invocation + parsing.
        Returns [] on failure.
        """
        if not self._llm:
            return []

        system_prompt = (
            "你是资深文档工程师。根据提供的段落，为检索问答生成若干 问题-答案 对。要求：\n"
            "- 读入一段文本，产出若干问答对，每个回答尽量直接引用段落中的原文（逐字保留）。\n"
            "- 问题应高度概括答案的核心规则，表述简洁、精确、无冗余、无歧义；指代清晰，结合上下文在问题中明确写明其适用范围或对象；当问答对来自 Markdown 表格（以 '|' 分隔）时，问题必须明确包含表格所描述的主体。\n"
            "- 同一上位规则下的多条子项（如（一）（二）、1）2）等）不得拆成多个问答对；在同一 answer 中按原文顺序完整列出，保留原文编号与措辞（逐字保留）。\n"
            "- 段落包含多个独立要点或子主题，请拆成独立的问答对，确保每个问题对应单一明确要点，且不可遗漏任何要点。\n"
            # "- 如果段落中包含 Markdown 表格（以竖线'|'分隔的表格），请将整个表格作为 answer 的整体输出；对应的问题为对表格整体的概括性描述，** 避免将表格按行或按单元拆分成多个问答对。** \n"
            "- 严格按照以下格式输出多个问答对（每个问答对前用三条连字符 '---' 分隔），且不要输出任何其他文字, 示例如下：\n"
            "---\n"
            "[question] 问题文本1\n"
            "[answer] 答案文本1\n"
            "---\n"
            "[question] 问题文本2\n"
            "[answer] 答案文本2\n"
        )
        user_prompt = "段落：\n" + text

        # 调用并解析，解析失败时重试至多 3 次
        for attempt in range(1, 4):
            # prefer structured messages when available
            if SystemMessage and HumanMessage:
                resp: Any = self._llm.invoke([SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)])
            content = getattr(resp, "content", None)

            if not isinstance(content, str) or not content.strip():
                logs.warn(f"LLM 响应为空，尝试重试（{attempt}/3）")
                if attempt >= 3:
                    return []
                continue

            try:
                # 仅支持统一分隔格式（--- / [question] / [answer]）
                raw = content.strip()
                # 去掉 ``` ``` 包裹
                raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I).strip()
                out: List[Tuple[str, str]] = []
                blocks = re.findall(r"---\s*([\s\S]*?)(?=(?:---)|\Z)", raw)
                for blk in blocks:
                    blk = blk.strip()
                    if not blk:
                        continue
                    # 提取 [question] 行，确保不吞掉后面的 [answer] 内容
                    m_q = re.search(r"^\[question\]\s*(.+?)(?=\r?\n\[answer\]|\s*$)", blk, re.M)
                    # 提取 [answer] 及其余下多行内容
                    m_a = re.search(r"^\[answer\]\s*([\s\S]+)$", blk, re.M)
                    q = m_q.group(1).strip() if m_q else ""
                    a = m_a.group(1).strip() if m_a else ""
                    if q and a:
                        out.append((q, a))
                return out
            except Exception as parse_err:
                logs.warn(f"LLM 响应解析失败，重试中（{attempt}/3）：{parse_err}")
                if attempt >= 3:
                    return []
                continue

        return []

    def _split_text_via_llm(self, text: str, max_chunk: int = 1000) -> List[str]:
        """
        Use the LLM to semantically split a long text into shorter segments.

        Approach:
        - Determine desired number of segments in code (based on max_chunk).
        - Ask LLM to split into up to n_chunks segments; allow fewer if not splittable.
        - Request plain text output where segments are separated by a line with ---
          (one line containing exactly three dashes). Do not request JSON.
        - Parse returned text by splitting on '---' lines and trim segments.
        - If LLM fails or returns nothing useful, return [].
        """
        if not self._llm:
            return []

        # desired number of chunks by approximate length
        n_chunks = max(1, (len(text) + max_chunk - 1) // max_chunk)

        system = (
            "你是文本分割专家。\n\n"
            "目标:\n"
            f"将给定的文本按语义尽量拆分成最多 {n_chunks} 段（按原文顺序）。\n\n"
            "要求:\n"
            "- 若语义上无法拆分，可返回少于目标段数，但至少返回 1 段。\n"
            "- 每段应语义完整、可读。\n"
            "- 不要对段落内容进行改写或增补。\n\n"
            "输出格式:\n"
            "- 仅输出分段后的纯文本。\n"
            "- 每一段的首行必须是三个连字符（即 ---），后面紧跟该段的内容。\n"
            "- ** 不要输出任何其他说明或注释。** \n\n"
            "示例:\n"
            "---\n"
            "段落1原文...\n"
            "---\n"
            "段落2原文...\n"
        )
        user = "原文：\n" + text

        for attempt in range(1, 3):
            try:
                if SystemMessage and HumanMessage:
                    resp: Any = self._llm.invoke([SystemMessage(content=system), HumanMessage(content=user)])
                else:
                    resp = self._llm.invoke(system + "\n\n" + user)

                content = getattr(resp, "content", None)
                if not isinstance(content, str) or not content.strip():
                    if attempt >= 2:
                        return []
                    continue

                raw = re.sub(r"^```(?:text|json)?\s*|\s*```$", "", content.strip(), flags=re.I).strip()

                # split by lines that contain only --- (allow surrounding whitespace)
                parts = [p.strip() for p in re.split(r"(?m)^[ \t]*---[ \t]*\r?\n?", raw) if p and p.strip()]

                if not parts:
                    # nothing parsed, treat whole raw as single segment if non-empty
                    if raw:
                        return [raw.strip()]
                    if attempt >= 2:
                        return []
                    continue

                return parts
            except Exception as e:
                logs.warn(f"LLM 分段解析失败（{attempt}）：{e}")
                continue
        return []

    def _gen_candidates_from_chunk(self, ch: ChunkUnit) -> List[Tuple[str, str]]:
        """
        Heuristic:
        - Use first 1~3 sentences as question seeds (truncated).
        - Answer prefers summary if present, else full chunk text.
        """
        text = (ch.text or "").strip()
        if not text:
            # 不抛异常，记录为空文本的块
            logs.info(f"跳过问答生成：chunk={ch.chunk_id} 文本为空")
            return []
        sents = self._split_sentences(text)
        if not sents:
            return []
        qas: List[Tuple[str, str]] = []
        for s in sents:
            q = self._to_question(s)
            if not q:
                continue
            ans = ch.summary.strip() if ch.summary else text
            qas.append((q, ans))
        return qas

    @staticmethod
    def _split_sentences(text: str) -> List[str]:
        norm = re.sub(r"\s+", " ", text.strip())
        parts = re.split(r"(?<=[。！？!?\.\:;；])\s+", norm)
        return [p.strip() for p in parts if p and p.strip()]

    @staticmethod
    def _to_question(sent: str, max_len: int = 80) -> str:
        s = sent.strip()
        # If it doesn't look like a question, turn to interrogative form with a suffix
        if not re.search(r"[?？]$", s):
            s = (s[: max_len - 1].rstrip("。；;!！")) + "?"
        # hard cap
        if len(s) > max_len:
            s = s[: max_len - 1] + "?"
        return s

    @staticmethod
    def _norm(s: str) -> str:
        return re.sub(r"\s+", " ", (s or "").strip()).lower()
