from io import BytesIO
from typing import Union, Set, Optional

from . import AbstractFileStorageAdapter
from services import TFileTypeEnum


class PDFFileStorageAdapter(AbstractFileStorageAdapter):
    """
    PDF 适配器：先用 pdf2docx 转成 docx 字节，再走 word 解析流程（DocxFileStorageAdapter）。
    """
    @property
    def file_types(self) -> Set[TFileTypeEnum]:
        return {TFileTypeEnum.PDF}

    @property
    def content_type(self) -> str:
        return "markdown"

    def parse_stream(self, stream: Union[bytes, BytesIO], fname: str = None) -> str:
        if isinstance(stream, bytes):
            data = stream
        elif isinstance(stream, BytesIO):
            data = stream.read()
        else:
            raise Exception("执行文件解析时发现传入的stream类型非bytes/BytesIO类型")

        docx_bytes = self._convert_pdf_to_docx_bytes(data)
        from .docx_adapter import DocxFileStorageAdapter
        return DocxFileStorageAdapter().parse_stream(docx_bytes)

    @staticmethod
    def _convert_pdf_to_docx_bytes(pdf_bytes: bytes) -> bytes:
        """用 pdf2docx 将 PDF 字节转为 docx 字节。"""
        import logging
        from pdf2docx import Converter

        logging.getLogger("pdf2docx").setLevel(logging.WARNING)
        out_stream = BytesIO()
        cv = Converter(stream=pdf_bytes)
        try:
            cv.convert(out_stream)
        finally:
            cv.close()
        return out_stream.getvalue()