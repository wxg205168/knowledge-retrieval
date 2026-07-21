from __future__ import annotations

from typing import List, Dict, Optional, Tuple
import re
from commons import logs
from commons.confs import Configer

from .id_service import IdService
from .models import ChunkUnit, SegmentUnit
from .chapter_regex_splitter import ChapterRegexSplitter, infer_separators


# Prefer LangChain splitters as requested; fall back alias for newer packages
try:
    # Older/standard import path
    from langchain.text_splitter import (
        MarkdownTextSplitter,
        RecursiveCharacterTextSplitter,
        CharacterTextSplitter,
    )
except Exception:
    # Newer splitters package (if environment uses langchain-text-splitters)
    try:
        from langchain_text_splitters import (  # type: ignore
            MarkdownTextSplitter,
            RecursiveCharacterTextSplitter,
            CharacterTextSplitter,
        )
    except Exception as e:  # pragma: no cover
        raise ImportError(
            "LangChain text splitters are required. Please install 'langchain' "
            "or 'langchain-text-splitters'."
        ) from e


class ChunkingService:
    """
    Chunking powered by LangChain splitters.
    - Chunk: MarkdownTextSplitter with chunk_size=1000, overlap=100
    - Segment: RecursiveCharacterTextSplitter with chunk_size=200, overlap=50
    """

    def __init__(
        self,
        chunk_size: int = 2000,
        chunk_overlap: int = 100,
        segment_size: int = 300,
        segment_overlap: int = 60,
        conf: Optional[Configer] = None,
    ) -> None:
        if not (chunk_size > 0 and 0 <= chunk_overlap < chunk_size):
            raise ValueError("Invalid chunk_size/chunk_overlap")
        if not (segment_size > 0 and 0 <= segment_overlap < segment_size):
            raise ValueError("Invalid segment_size/segment_overlap")

        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap
        self.segment_size = segment_size
        self.segment_overlap = segment_overlap
        self.conf = conf

        logs.info(f"切分器初始化：chunk={self.chunk_size}/{self.chunk_overlap} segment={self.segment_size}/{self.segment_overlap}")

        # self._chunk_splitter = MarkdownTextSplitter(
        #     chunk_size=self.chunk_size, chunk_overlap=self.chunk_overlap
        # )
        # self._segment_splitter = RecursiveCharacterTextSplitter(
        #     chunk_size=self.segment_size, chunk_overlap=self.segment_overlap
        # )
        # Initialize splitters once
        inner_separators = [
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
            # "",
        ]
        self._chunk_splitter = ChapterRegexSplitter(
            chapter_separators=[],
            is_chapter_regex=True,
            chapter_keep_separator=True,
            separators=inner_separators,
            is_separator_regex=True,
            keep_separator="end",
            chunk_size=self.chunk_size,
            chunk_overlap=self.chunk_overlap,
        )
        self._segment_splitter = ChapterRegexSplitter(
            chapter_separators=[],
            is_chapter_regex=True,
            chapter_keep_separator=True,
            separators=inner_separators,
            is_separator_regex=True,
            keep_separator="end",
            chunk_size=self.segment_size,
            chunk_overlap=self.segment_overlap,
        )

    def split_all(
        self,
        doc_id: str,
        text: str,
        base_metadata: Optional[Dict] = None,
        tags: Optional[List[str]] = None,
        id_service: Optional[IdService] = None,
    ) -> Tuple[List[ChunkUnit], List[SegmentUnit]]:
        """
        Perform hierarchical split and materialize to dataclasses:
        - Returns (chunks, segments)
        - Summary/vector fields remain None; filled in later pipeline stages
        """
        logs.info(f"开始切分：doc_id={doc_id} 文本长度={len(text or '')}")
        if not id_service:
            id_service = IdService()

        md: Dict = dict(base_metadata or {})
        tag_list: List[str] = list(tags or [])
        text = text or ""

        seps = infer_separators(text)
        logs.info(f"infer_separators -> seps={seps!r}")
        # 1) Chunk layer via Markdown splitter
        self._chunk_splitter._chapter_separators = seps
        chunk_texts: List[str] = self._chunk_splitter.split_text(text)
        chunks: List[ChunkUnit] = []
        for c_idx, c_txt in enumerate(chunk_texts):
            chunk_id = id_service.make_chunk_id(doc_id, c_idx)
            chunks.append(
                ChunkUnit(
                    chunk_id=chunk_id,
                    doc_id=doc_id,
                    chunk_index=c_idx,
                    metadata=md,
                    text=c_txt,
                    summary=None,
                    vector=None,
                    tags=tag_list,
                )
            )

        # 2) Segment layer within each chunk via Recursive splitter
        self._segment_splitter._chapter_separators = seps
        segments: List[SegmentUnit] = []
        for ch in chunks:
            seg_texts = self._segment_splitter.split_text(ch.text or "")
            for s_idx, s_txt in enumerate(seg_texts):
                seg_id = id_service.make_segment_id(ch.chunk_id, s_idx)
                segments.append(
                    SegmentUnit(
                        segment_id=seg_id,
                        chunk_id=ch.chunk_id,
                        segment_index=s_idx,
                        metadata=md,
                        text=s_txt,
                        summary=None,
                        vector=None,
                        tags=tag_list,
                    )
                )

        logs.info(f"切分完成：块数={len(chunks)} 段数={len(segments)} doc_id={doc_id}")
        return chunks, segments