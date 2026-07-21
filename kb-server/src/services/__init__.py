from enum import Enum


class TFileTypeEnum(str, Enum):
    """
    文件存储类型，每个类型都对应一个适配器提供解析能力
    """
    DOCX = "docx"
    PDF = "pdf"
    XLSX = "xlsx"
    PPTX = "pptx"
    TXT = "txt"
    XMIND = "xmind"