import io
import os
import sys
from dataclasses import dataclass
from io import BytesIO
from typing import Union, Set

import openpyxl
import pandas as pd
from docx import Document as DocxDocument
from openpyxl.cell.rich_text import CellRichText
from openpyxl.reader.excel import load_workbook
from openpyxl.utils import range_boundaries

from . import AbstractFileStorageAdapter
from commons.documents.docx_document_parser import DocxDocumentParser
from services import TFileTypeEnum
from typing import List, Optional, Dict

@dataclass
class TxtFileStorageAdapter(str, AbstractFileStorageAdapter):
    """
    excel适配器
    """
    @property
    def file_types(self) -> Set[TFileTypeEnum]:
        return {TFileTypeEnum.TXT}

    @property
    def content_type(self) -> str:
        return "markdown"

    def parse_stream(self, stream: Union[bytes, BytesIO]) -> str:
        result = (stream or b"").decode("utf-8", errors="replace")
        return result

