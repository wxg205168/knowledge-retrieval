from __future__ import annotations

from dataclasses import dataclass, asdict
from io import BytesIO
import re
from typing import List, Dict, Any, Optional

from commons import logs



@dataclass
class ParsedTextUnit:
    """
    Standardized parsed text unit + basic metadata (page/title/filename/lang... if available).
    For now, adapters return a single Markdown string; we wrap it as one unit.
    """
    text: str
    metadata: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class FileParseService:
    """
    Parse binary files (pdf/docx/...) into normalized text units (markdown string for now).
    - PDF: via PDFFileStorageAdapter (pdf2docx 转 docx 后走 word 流程)
    - DOCX: via DocxFileStorageAdapter
    """

    def __init__(self) -> None:
        # 延迟加载, 原因是这些类是位于 agent-server, plugin-server 中没有, plugin-server 中也不需要, 不会调用
        from services.file_storage_adapters.pdf_adapter import PDFFileStorageAdapter
        from services.file_storage_adapters.docx_adapter import DocxFileStorageAdapter
        from services.file_storage_adapters.xlsx_adapter import XlsxFileStorageAdapter
        from services.file_storage_adapters.pptx_adapter import PptxFileStorageAdapter
        from services.file_storage_adapters.xmind_adapter import XmindFileStorageAdapter

        self._pdf = PDFFileStorageAdapter()
        self._docx = DocxFileStorageAdapter()
        self._xlsx = XlsxFileStorageAdapter()
        self._pptx = PptxFileStorageAdapter()
        self._xmind = XmindFileStorageAdapter()

    def parse(self, file_bytes: bytes, filename: str, extra_meta: Optional[Dict[str, Any]] = None) -> List[ParsedTextUnit]:
        """
        Returns a list of ParsedTextUnit (currently 1 item, full markdown text).
        """
        if not isinstance(file_bytes, (bytes, bytearray)):
            raise TypeError("file_bytes must be bytes")

        logs.info(f"开始解析文件 filename={filename} 字节数={len(file_bytes or b'')}")
        ext = (filename.rsplit(".", 1)[-1] if "." in filename else "").lower()
        logs.info(f"检测到文件扩展名 ext={ext}")
        text: str

        # 延迟加载, 原因是这些类是位于 agent-server, plugin-server 中没有, plugin-server 中也不需要, 不会调用
        from services import TFileTypeEnum

        if ext == TFileTypeEnum.PDF.value:
            text = self._pdf.parse_stream(file_bytes, fname=filename)  # markdown str
            content_type = self._pdf.content_type
            logs.info(f"PDF 解析成功：文本长度={len(text or '')}")
        elif ext == TFileTypeEnum.DOCX.value:
            text = self._docx.parse_stream(BytesIO(file_bytes))  # markdown str
            content_type = self._docx.content_type
            logs.info(f"DOCX 解析成功：文本长度={len(text or '')}")
        elif ext in ("md", "markdown"):
            # 以 UTF-8 优先解析 Markdown；遇到无法解析的字符以替换方式保留最大信息
            text = (file_bytes or b"").decode("utf-8", errors="replace")
            content_type = "text/markdown"
            logs.info(f"Markdown 解析成功：文本长度={len(text or '')}")
        elif ext in ("txt", "text"):
            # 以 UTF-8 优先解析纯文本；遇到无法解析的字符以替换方式保留最大信息
            text = (file_bytes or b"").decode("utf-8", errors="replace")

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

            content_type = "text/plain"
            logs.info(f"TXT 解析成功：文本长度={len(text or '')}")
        elif ext in ("jsonl"):
            # 以 UTF-8 优先解析纯文本；遇到无法解析的字符以替换方式保留最大信息
            text = (file_bytes or b"").decode("utf-8", errors="replace")
            content_type = "text/jsonl"
            logs.info(f"jsonl 解析成功：文本长度={len(text or '')}")
        elif ext == TFileTypeEnum.XLSX.value:
            text = self._xlsx.parse_stream(file_bytes or b"")  # markdown str
            content_type = self._xlsx.content_type
            logs.info(f"excel 解析成功：文本长度={len(text or '')}")
        elif ext == TFileTypeEnum.PPTX.value:
            text = self._pptx.parse_stream(BytesIO(file_bytes))  # markdown str
            content_type = self._pptx.content_type
            logs.info(f"pptx 解析成功：文本长度={len(text or '')}")
        elif ext == TFileTypeEnum.XMIND.value:
            text = self._xmind.parse_stream(file_bytes or b"")  # markdown str
            content_type = self._xmind.content_type
            logs.info(f"xmind 解析成功：文本长度={len(text or '')}")
        else:
            logs.error(f"不支持的文件扩展名：{ext}，filename={filename}", ValueError(ext))
            raise ValueError(f"Unsupported file extension: {ext}")

        md: Dict[str, Any] = {
            "filename": filename,
            "content_type": content_type,
            "length": len(text or ""),
        }
        if extra_meta:
            md.update(extra_meta)

        logs.info(f"解析完成：文本长度={len(text or '')} 生成单元=1")
        return [ParsedTextUnit(text=text or "", metadata=md)]

