from dataclasses import dataclass
from io import BytesIO
from typing import Union, Set

from xmindparser import xmind_to_dict

from services import TFileTypeEnum
from . import AbstractFileStorageAdapter


def dict_to_markdown_basic(data, level=1):
    """
    基础递归转换函数

    Args:
        data: 嵌套字典数据
        level: 当前标题级别（从1开始）

    Returns:
        Markdown 格式字符串
    """
    if not data or 'title' not in data:
        return ""

    markdown = ""
    title = data.get('title', '').strip()

    # 添加当前标题
    if title:
        markdown += "#" * level + " " + title + "\n"

    # 处理子主题
    if 'topics' in data and data['topics']:
        for topic in data['topics']:
            markdown += dict_to_markdown_basic(topic, level + 1)

    return markdown

@dataclass
class XmindFileStorageAdapter(str, AbstractFileStorageAdapter):
    """
    excel适配器
    """
    @property
    def file_types(self) -> Set[TFileTypeEnum]:
        return {TFileTypeEnum.XMIND}

    @property
    def content_type(self) -> str:
        return "markdown"



    def parse_stream(self, stream: Union[bytes, BytesIO]) -> str:

        if isinstance(stream, bytes):
            data = BytesIO(stream)
        else:
            data = stream

        dics = xmind_to_dict(data)

        md_dic = ''
        for dic in dics:
            md = dict_to_markdown_basic(dic['topic'])
            md_dic += md
        return md_dic
