from dataclasses import dataclass
from io import BytesIO
from typing import Union, Any, TypeVar, List, Generic, Callable, IO, Optional, Set
from docx import Document as DocxDocument
from . import AbstractFileStorageAdapter
from commons.documents import BaseSectionEntry
from commons.documents.docx_document_parser import DocxDocumentParser, TParseImageEntryFunc
from services import TFileTypeEnum

@dataclass
class DocxFileStorageAdapter(str, AbstractFileStorageAdapter):
    """
    docx适配器
    """
    @property
    def file_types(self) -> Set[TFileTypeEnum]:
        return {TFileTypeEnum.DOCX}

    @property
    def content_type(self) -> str:
        return "markdown"

    def parse_stream(self, stream: Union[bytes, BytesIO]) -> str:
        data:Optional[BytesIO]
        if isinstance(stream, bytes):
            data=BytesIO(stream)
        elif isinstance(stream, BytesIO):
            data=stream
        else:
            raise Exception("执行文件解析时发现传入的stream类型非bytes/BytesIO类型")
        docx_document:DocxDocument=DocxDocument(data)
        doc_parser=DocxDocumentParser()
        doc_parser.remove_strike_chars=True # 移除双下划线
        doc_parser.parse_image_section_entry_for_to_markdown_func=self.parse_image_func or None
        ret=doc_parser.parse_document(docx_document)
        if not ret:
            return ""
        result:str="\n".join(DocxDocumentParser().to_markdown(doc_parser.get_content_list()))
        return result
