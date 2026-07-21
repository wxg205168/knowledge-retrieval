from dataclasses import dataclass
from typing import Union, Set


from . import AbstractFileStorageAdapter
from services import TFileTypeEnum
from typing import Optional
import os
import re
from io import BytesIO
from typing import List, Union
from pptx import Presentation
from pptx.table import Table

@dataclass
class PptxFileStorageAdapter(str, AbstractFileStorageAdapter):
    """
    pptx适配器
    """
    @property
    def file_types(self) -> Set[TFileTypeEnum]:
        return {TFileTypeEnum.PPTX}

    @property
    def content_type(self) -> str:
        return "markdown"

    def parse_stream(self, stream: Union[bytes, BytesIO]) -> str:
        data:Optional[BytesIO]
        if isinstance(stream, bytes):
            data = BytesIO(stream)
        elif isinstance(stream, BytesIO):
            data = stream
        else:
            raise Exception("执行文件解析时发现传入的stream类型非bytes/BytesIO类型")

        converter = PptxToMarkdownConverter()
        result = converter.convert_pptx_to_markdown(data, "示例演示文稿.pptx")

        return result


class PptxToMarkdownConverter:
    """
    PPTX 转 Markdown 转换器（支持文件流输入）
    支持幻灯片、文本、表格和基本格式转换
    """

    def __init__(self):
        self.markdown_lines = []
        self.slide_count = 0

    def convert_pptx_to_markdown(self, pptx_stream: Union[bytes, BytesIO], filename: str = None) -> str:
        """
        将 PPTX 文件流转换为 Markdown 格式

        参数:
            pptx_stream: PPTX 文件流（bytes 或 BytesIO 对象）
            filename: 文件名（可选，用于生成标题）

        返回:
            Markdown 格式的字符串
        """
        try:
            # 处理输入流：如果是bytes，转换为BytesIO；否则直接使用
            if isinstance(pptx_stream, bytes):
                file_stream = BytesIO(pptx_stream)
            else:
                file_stream = pptx_stream

            # 从文件流读取 PowerPoint 文档
            prs = Presentation(file_stream)
            self.markdown_lines = []
            self.slide_count = 0

            # 添加文档标题
            if filename:
                doc_title = os.path.splitext(os.path.basename(filename))[0]
            else:
                doc_title = "PPTX文档"
            self.markdown_lines.append(f"# {doc_title}\n")

            # 处理每个幻灯片
            for i, slide in enumerate(prs.slides):
                self._process_slide(slide, i + 1)

            markdown_content = '\n'.join(self.markdown_lines)

            # 关闭流（如果是内部创建的）
            if isinstance(pptx_stream, bytes):
                file_stream.close()

            return markdown_content

        except Exception as e:
            print(f"转换过程中发生错误: {e}")
            return ""

    def _process_slide(self, slide, slide_number: int):
        """处理单个幻灯片"""
        self.slide_count += 1

        # 添加幻灯片标题
        slide_title = f"幻灯片 {slide_number}"
        if slide.shapes.title and slide.shapes.title.text.strip():
            slide_title = slide.shapes.title.text.strip()

        self.markdown_lines.append(f"## {slide_title}\n")

        # 处理幻灯片中的所有形状
        for shape in slide.shapes:
            self._process_shape(shape)

        # 添加幻灯片分隔符
        self.markdown_lines.append("\n---\n")

    def _process_shape(self, shape):
        """处理幻灯片中的形状"""
        try:
            # 判断形状类型并相应处理
            if hasattr(shape, 'has_text_frame') and shape.has_text_frame:
                # 处理文本框
                self._process_text_frame(shape.text_frame)

            elif hasattr(shape, 'has_table') and shape.has_table:
                # 处理表格
                self._process_table(shape.table)

            elif hasattr(shape, 'shape_type'):
                # 处理组合形状（递归处理子形状）
                if hasattr(shape, 'shapes'):
                    for sub_shape in shape.shapes:
                        self._process_shape(sub_shape)

        except Exception as e:
            print(f"处理形状时出错: {e}")

    def _process_text_frame(self, text_frame):
        """处理文本框内容"""
        try:
            # 提取所有段落文本
            paragraphs = []
            for paragraph in text_frame.paragraphs:
                paragraph_text = self._extract_paragraph_text(paragraph)
                if paragraph_text.strip():
                    paragraphs.append(paragraph_text)

            # 合并段落并添加到输出
            if paragraphs:
                text_content = '\n\n'.join(paragraphs)
                self.markdown_lines.append(text_content + "\n")

        except Exception as e:
            print(f"处理文本框时出错: {e}")

    def _extract_paragraph_text(self, paragraph) -> str:
        """提取段落文本，处理基本格式"""
        try:
            paragraph_text = ""

            # 处理段落级别（用于列表）
            level = paragraph.level if hasattr(paragraph, 'level') else 0
            indent = "  " * level  # 用于缩进列表

            for run in paragraph.runs:
                run_text = run.text
                if not run_text.strip():
                    continue

                # 处理文本格式
                formatted_text = run_text

                # 处理粗体
                if hasattr(run.font, 'bold') and run.font.bold:
                    formatted_text = f"**{formatted_text}**"

                # 处理斜体
                if hasattr(run.font, 'italic') and run.font.italic:
                    formatted_text = f"*{formatted_text}*"

                # 处理下划线
                if hasattr(run.font, 'underline') and run.font.underline:
                    formatted_text = f"<u>{formatted_text}</u>"

                paragraph_text += formatted_text

            # 根据段落级别和内容判断是否为列表项
            if paragraph_text.strip():
                # 简单的列表检测逻辑
                if paragraph_text.strip().startswith(('•', '-', '◦', '▪')):
                    paragraph_text = f"{indent}- {paragraph_text.lstrip('•-◦▪ ')}"
                elif re.match(r'^\d+\.', paragraph_text.strip()):
                    # 数字列表
                    paragraph_text = f"{indent}1. {paragraph_text.strip()}"

            return paragraph_text

        except Exception as e:
            print(f"提取段落文本时出错: {e}")
            return paragraph.text if hasattr(paragraph, 'text') else ""

    def _process_table(self, table: Table):
        """处理表格转换"""
        try:
            if not hasattr(table, 'rows') or not table.rows or len(table.rows) == 0:
                return

            table_data = []

            # 提取表格数据
            for i, row in enumerate(table.rows):
                row_data = []
                for cell in row.cells:
                    cell_text = self._clean_cell_text(cell.text)
                    row_data.append(cell_text)
                table_data.append(row_data)

            if not table_data:
                return

            # 生成 Markdown 表格
            markdown_table = self._generate_markdown_table(table_data)
            self.markdown_lines.append(markdown_table + "\n")

        except Exception as e:
            print(f"处理表格时出错: {e}")

    def _clean_cell_text(self, text: str) -> str:
        """清理单元格文本"""
        try:
            # 移除多余的空格和换行符
            cleaned = re.sub(r'\s+', ' ', text.strip())

            # 转义 Markdown 特殊字符
            cleaned = re.sub(r'([*_`|\\])', r'\\\1', cleaned)

            return cleaned
        except:
            return text if text else ""

    def _generate_markdown_table(self, table_data: List[List[str]]) -> str:
        """生成标准 Markdown 表格"""
        if not table_data or len(table_data) == 0:
            return ""

        # 确定最大列数
        max_cols = max(len(row) for row in table_data) if table_data else 0
        if max_cols == 0:
            return ""

        markdown_lines = []

        # 处理表头（使用第一行作为表头）
        headers = table_data[0]
        # 确保表头列数与最大列数一致
        if len(headers) < max_cols:
            headers.extend([''] * (max_cols - len(headers)))
        elif len(headers) > max_cols:
            headers = headers[:max_cols]

        # 表头行
        header_line = f"| {' | '.join(headers)} |"
        markdown_lines.append(header_line)

        # 分隔线
        separator_line = f"| {' | '.join(['---'] * max_cols)} |"
        markdown_lines.append(separator_line)

        # 数据行（从第二行开始）
        for row in table_data[1:]:
            # 确保每行的列数与最大列数一致
            if len(row) < max_cols:
                row.extend([''] * (max_cols - len(row)))
            elif len(row) > max_cols:
                row = row[:max_cols]

            row_line = f"| {' | '.join(row)} |"
            markdown_lines.append(row_line)

        return '\n'.join(markdown_lines)