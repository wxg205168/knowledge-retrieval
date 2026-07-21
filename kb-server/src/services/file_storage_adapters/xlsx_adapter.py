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
class XlsxFileStorageAdapter(str, AbstractFileStorageAdapter):
    """
    excel适配器
    """
    @property
    def file_types(self) -> Set[TFileTypeEnum]:
        return {TFileTypeEnum.XLSX}

    @property
    def content_type(self) -> str:
        return "markdown"

    def parse_stream(self, streams: Union[bytes, BytesIO]) -> str:
        #删除空白行列
        stream = remove_empty_rows_columns_pandas(streams)

        #检查excel文件是否有问题
        has_issues = check_excel_issues(stream)

        if has_issues:
            print("excel文件包含空值、合并单元格、无表头或富文本中的至少一项")
            converter = Excel_to_text_complex()
            result = converter.convert_excel_to_markdown(stream,False)
        else:
            print("excel文件未检测到指定问题")
            result = excel_to_text_simple(stream)
        return result


def excel_to_text_simple(data) -> str:
    """
    将Excel表格转换为文本单元格式，包含合并单元格的拆分和填充

    参数:
    data: Excel文件数据，可以是文件路径或字节数据

    返回:
    str: 包含所有文本单元的字符串
    """
    try:

        # 使用openpyxl读取Excel以处理合并单元格
        if isinstance(data, bytes):
            wb = openpyxl.load_workbook(BytesIO(data))
        else:
            wb = openpyxl.load_workbook(data)

        sheet = wb.active

        # 处理合并单元格：先取消合并再填充
        merged_ranges = list(sheet.merged_cells.ranges)

        for merged_range in merged_ranges:
            # 获取合并区域的范围和主单元格的值
            min_col, min_row, max_col, max_row = range_boundaries(str(merged_range))
            main_cell_value = sheet.cell(row=min_row, column=min_col).value

            # 先取消合并
            sheet.unmerge_cells(str(merged_range))

            # 然后将主单元格的值填充到所有原合并单元格
            for row in range(min_row, max_row + 1):
                for col in range(min_col, max_col + 1):
                    sheet.cell(row=row, column=col).value = main_cell_value

        # 将处理后的数据保存到BytesIO，然后用pandas读取
        temp_stream = BytesIO()
        wb.save(temp_stream)
        temp_stream.seek(0)

        all_sheets = pd.read_excel(temp_stream,sheet_name=None,engine='openpyxl',dtype=str)

        # 存储所有文本单元
        text_units = ''

        for sheet_name, df in all_sheets.items():
            # 遍历每一行数据
            for index, row in df.iterrows():
                # 创建当前记录的文本单元
                text_unit = '文本主要内容：'+sheet_name+'\n'

                # 遍历每一列（表头字段）
                for column_name, cell_value in row.items():
                    # 处理空值，将NaN转换为空字符串
                    if pd.isna(cell_value):
                        cell_value = ""
                    else:
                        # 确保转换为字符串并去除前后空格
                        cell_value = str(cell_value).strip() if cell_value is not None else ""

                    # 添加列名和内容将\n替换为<br>
                    # cell_value = cell_value.replace('\r\n', '<br>').replace('\n', '<br>').replace('\r', '<br>')
                    text_unit += f"{column_name}: {cell_value}\n"

                # 添加记录分隔符（除了最后一条记录）
                if index < len(df) - 1:
                    text_unit += "-" * 50 + "\n"

                text_units += text_unit

        return text_units

    except Exception as e:
        print(f"处理文件时出错: {e}", file=sys.stderr)
        return ""

# 复杂excel处理
class Excel_to_text_complex:
    """
    Excel转Markdown转换器（支持文件流输入）
    支持无表头、多sheet、合并单元格、空值和富文本处理
    """

    def __init__(self):
        self.markdown_tables = ''

    def read_excel_to_grid(self, data: Union[bytes, BytesIO]) -> Dict[str, List[List[str]]]:
        """
        将Excel流解析为网格数据，处理合并单元格和空值

        参数:
        data: Excel文件流（bytes或BytesIO对象）

        返回:
        字典，key为sheet名，value为二维网格数据
        """
        stream = None
        try:
            # 处理输入流：如果是bytes，转换为BytesIO；否则直接使用
            if isinstance(data, bytes):
                stream = BytesIO(data)
            else:
                stream = data

            # 使用openpyxl从流中加载Excel，保留原始格式[2,7](@ref)
            wb = load_workbook(stream, data_only=True, rich_text=True)
            grid_data = {}

            for sheet_name in wb.sheetnames:
                sheet = wb[sheet_name]

                # 获取工作表使用的最大行和列
                max_row = sheet.max_row
                max_col = sheet.max_column

                # 创建初始网格，用空字符串填充
                grid = [['' for _ in range(max_col)] for _ in range(max_row)]

                # 先填充所有单元格的值
                for row in range(1, max_row + 1):
                    for col in range(1, max_col + 1):
                        cell = sheet.cell(row=row, column=col)
                        # 处理富文本和空值
                        if cell.value is not None:
                            if hasattr(cell, 'rich_text') and cell.rich_text:
                                # 处理富文本，提取纯文本内容
                                grid[row - 1][col - 1] = self._extract_text_from_rich_text(cell)
                            else:
                                grid[row - 1][col - 1] = str(cell.value)
                        else:
                            grid[row - 1][col - 1] = ''  # 显式处理空值

                # 处理合并单元格：将合并区域的内容复制到所有被合并的单元格
                grid = self._expand_merged_cells(sheet, grid)

                grid_data[sheet_name] = grid

            wb.close()
            return grid_data

        except Exception as e:
            print(f"读取Excel流时出错: {e}")
            return {}
        finally:
            # 只关闭内部创建的流，避免影响外部传入的流[2](@ref)
            if isinstance(data, bytes) and stream is not None:
                stream.close()

    def _extract_text_from_rich_text(self, cell) -> str:
        """
        从富文本单元格中提取纯文本内容
        """
        try:
            if hasattr(cell, 'rich_text'):
                text_parts = []
                for text_run in cell.rich_text:
                    text_parts.append(str(text_run.text))
                return ''.join(text_parts)
            else:
                return str(cell.value) if cell.value is not None else ''
        except:
            return str(cell.value) if cell.value is not None else ''

    def _expand_merged_cells(self, sheet, grid: List[List[str]]) -> List[List[str]]:
        """
        扩展合并单元格，将内容复制到被合并的所有单元格

        参数:
        sheet: openpyxl工作表对象
        grid: 当前网格数据

        返回:
        处理后的网格数据
        """
        try:
            # 获取所有合并单元格区域
            merged_ranges = list(sheet.merged_cells.ranges)

            for merged_range in merged_ranges:
                min_row, min_col, max_row, max_col = (
                    merged_range.min_row, merged_range.min_col,
                    merged_range.max_row, merged_range.max_col
                )

                # 获取合并区域左上角单元格的值
                top_left_value = grid[min_row - 1][min_col - 1]

                # 将值复制到合并区域的所有单元格
                for row in range(min_row - 1, max_row):
                    for col in range(min_col - 1, max_col):
                        grid[row][col] = top_left_value

            return grid

        except Exception as e:
            print(f"处理合并单元格时出错: {e}")
            return grid

    def grid_to_markdown(self, grid: List[List[str]], auto_headers: bool = True) -> str:
        if not grid or not grid[0]:
            return ""

        markdown_lines = []
        num_cols = len(grid[0])

        # 处理表头
        if auto_headers:
            headers = [f"列{chr(65 + i)}" for i in range(num_cols)]
            header_line = "| " + " | ".join(headers) + " |"
            # 修正分隔符行
            separator_line = "|" + "|".join([" --- " for _ in range(num_cols)]) + "|"
        else:
            headers = [str(cell) if cell is not None else "" for cell in grid[0]]
            header_line = "| " + " | ".join(headers) + " |"
            # 修正分隔符行（这是您指出错误的地方）
            separator_line = "|" + "|".join([" --- " for _ in range(num_cols)]) + "|"
            grid = grid[1:]

        markdown_lines.append(header_line)
        markdown_lines.append(separator_line)

        # 添加数据行
        for row in grid:
            if row:  # 确保行不为空
                # 处理每个单元格的值，确保不为None
                row_values = [str(cell) if cell is not None else "" for cell in row]
                row_line = "| " + " | ".join(row_values) + " |"
                markdown_lines.append(row_line.replace('\r\n', '<br>').replace('\n', '<br>').replace('\r', '<br>'))

        return "\n".join(markdown_lines)

    def convert_excel_to_markdown(self, file_stream: Union[bytes, BytesIO], auto_headers: bool = True) -> str:
        """
        主转换方法：将Excel文件流转换为Markdown表格

        参数:
        file_stream: Excel文件流（bytes或BytesIO对象）
        auto_headers: 是否自动生成表头

        返回:
        包含所有工作表Markdown内容的字符串
        """
        try:
            # 从流中读取Excel为网格数据
            grid_data = self.read_excel_to_grid(file_stream)

            if not grid_data:
                print("未读取到任何数据")
                return ""

            # 转换为Markdown格式
            markdown_results = ''
            for sheet_name, grid in grid_data.items():
                newline = "-" * 50 + "\n"
                markdown_table = self.grid_to_markdown(grid, auto_headers)
                markdown_results += markdown_table + "\n" + newline
                self.markdown_tables += markdown_table + "\n" + newline

            return markdown_results

        except Exception as e:
            print(f"转换过程中出错: {e}")
            return ""



'''
    判断excel文件流是否有空值、是否有合并单元格、是否无表头、是否有富文本，只要其中一项满足，返回true，均没有返回false
    '''

def check_excel_issues(file_bytes: bytes) -> bool:
    """
    检查Excel文件流中是否存在指定问题

    参数:
        file_bytes (bytes): Excel文件的字节数据

    返回:
        bool: 如果存在空值、合并单元格、无表头或富文本中的任意一项，返回True；否则返回False
    """
    try:
        if isinstance(file_bytes, bytes):
            stream = BytesIO(file_bytes)
        else:
            stream = file_bytes
        # 将字节数据转换为文件流并加载工作簿
        workbook = load_workbook(filename=stream, rich_text=True)
        sheet = workbook.active

        # 1. 检查合并单元格 只有横合并的情况下检测不通过
        has_horizontal_merges = check_vertical_merges_only(stream)
        if has_horizontal_merges:
            return True

        # 2. 检查表头情况（第一行空值超过50%或数据类型不一致）
        if sheet.max_row > 0:
            header_row = sheet[1]
            if len(header_row) > 0:
                empty_count = 0
                previous_type = None
                has_mixed_types = False

                for cell in header_row:
                    # 检查空单元格
                    if cell.value is None or (isinstance(cell.value, str) and cell.value.strip() == ''):
                        empty_count += 1

                    # 检查数据类型一致性
                    current_type = type(cell.value).__name__ if cell.value is not None else 'None'
                    if previous_type and current_type != previous_type:
                        has_mixed_types = True
                    previous_type = current_type

                # 如果空单元格超过50%或数据类型不一致，认为可能无表头
                if empty_count / len(header_row) > 0.5 or has_mixed_types:
                    return True

        # 3. 检查富文本内容
        # for row in sheet.iter_rows():
        #     for cell in row:
        #         if cell.value is not None and isinstance(cell.value, CellRichText):
        #             return True

        # 4. 检查空值（只检查前100行）
        empty_cell_count = 0
        total_cell_count = 0

        for row in sheet.iter_rows():
            for cell in row:
                total_cell_count += 1
                if cell.value is None or (isinstance(cell.value, str) and cell.value.strip() == ''):
                    empty_cell_count += 1

        # 在只有竖合并单元格的情况下，如果空值比例超过10%，立即返回True
        if has_horizontal_merges and empty_cell_count / total_cell_count > 0.1:
            return True

        # 如果所有检查都通过，返回False
        return False

    except Exception as e:
        print(f"处理文件时出错: {str(e)}")
        # 如果处理过程中出现任何错误，也返回True（认为文件有问题）
        return True


def check_vertical_merges_only(file_bytes:bytes):
    """
    检查Excel文件中是否只有垂直合并单元格，没有水平合并单元格

    Args:
        file_path: Excel文件路径

    Returns:
        bool: True表示只有垂直合并单元格，False表示存在水平合并单元格
        dict: 包含详细信息的字典
    """
    try:
        # 加载工作簿
        if isinstance(file_bytes, bytes):
            stream = BytesIO(file_bytes)
        else:
            stream = file_bytes
        workbook = load_workbook(filename=stream, rich_text=True)

        # 初始化结果
        result = {
            'has_horizontal_merges': False,
            'has_vertical_merges': False,
            'horizontal_merges': [],
            'vertical_merges': [],
            'mixed_merges': []
        }

        # 遍历所有工作表
        for sheet_name in workbook.sheetnames:
            worksheet = workbook[sheet_name]

            # 检查合并单元格
            for merged_range in worksheet.merged_cells.ranges:
                # 获取合并区域的起始和结束行列
                min_row, min_col, max_row, max_col = (
                    merged_range.min_row,
                    merged_range.min_col,
                    merged_range.max_row,
                    merged_range.max_col
                )

                # 判断合并类型
                is_horizontal = min_row == max_row and min_col < max_col  # 水平合并
                is_vertical = min_col == max_col and min_row < max_row  # 垂直合并
                is_mixed = min_row < max_row and min_col < max_col  # 混合合并

                # 记录合并信息
                merge_info = {
                    'sheet': sheet_name,
                    'range': merged_range.coord,
                    'min_row': min_row,
                    'min_col': min_col,
                    'max_row': max_row,
                    'max_col': max_col,
                    'type': 'horizontal' if is_horizontal else 'vertical' if is_vertical else 'mixed'
                }

                if is_horizontal:
                    result['has_horizontal_merges'] = True
                    result['horizontal_merges'].append(merge_info)
                elif is_vertical:
                    result['has_vertical_merges'] = True
                    result['vertical_merges'].append(merge_info)
                elif is_mixed:
                    result['has_horizontal_merges'] = True  # 混合合并包含水平成分
                    result['mixed_merges'].append(merge_info)

        # 判断结果
        only_vertical = result['has_horizontal_merges']

        return only_vertical
    except Exception as e:
        print(f"处理文件时出错: {str(e)}")
        return False, {'error': str(e)}

def remove_empty_rows_columns_pandas(excel_io: io.IOBase) -> io.IOBase:
    """
    使用pandas删除Excel文件中所有完全空白的行和列

    参数:
    excel_io: 包含Excel文件的二进制IO流

    返回:
    修改后的Excel文件IO流
    """
    if isinstance(excel_io, bytes):
        stream = BytesIO(excel_io)
    else:
        stream = excel_io

    stream.seek(0)

    # 读取所有sheet
    excel_file = pd.ExcelFile(stream)

    with pd.ExcelWriter(io.BytesIO(), engine='openpyxl') as writer:
        for sheet_name in excel_file.sheet_names:
            # 读取sheet
            df = excel_file.parse(sheet_name=sheet_name, header=None)

            if not df.empty:
                # 删除全为NaN的行
                df_cleaned = df.dropna(how='all')

                # 删除全为NaN的列
                df_cleaned = df_cleaned.dropna(axis=1, how='all')

                # 保存到新的Excel
                df_cleaned.to_excel(
                    writer,
                    sheet_name=sheet_name,
                    index=False,
                    header=False
                )
            else:
                # 如果sheet完全为空，创建一个空的DataFrame
                pd.DataFrame().to_excel(
                    writer,
                    sheet_name=sheet_name,
                    index=False,
                    header=False
                )

    output_io = io.BytesIO()
    writer.book.save(output_io)
    output_io.seek(0)

    return output_io