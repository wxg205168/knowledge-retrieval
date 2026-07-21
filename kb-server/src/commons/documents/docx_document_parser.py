import base64
import json
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from enum import Enum
from io import BytesIO
from typing import List, Union, Tuple, Dict, Optional, Any, Callable
from urllib.parse import urlparse
from PIL import ImageFile
from docx import Document
from docx.oxml.ns import qn, nsmap
from docx.text.paragraph import Paragraph
from functools import lru_cache

from docx.text.run import Run

from commons.documents import BaseSectionEntry, SectionType, TableCellEntry, HeadingSectionEntry, NormalSectionEntry, \
    TableSectionEntry, ImageSectionEntry, TParseImageEntryFunc, ColoredTextEntry
from commons.objects import short_uuid_key, uuid_key, required_object
from docx.oxml.ns import qn
from commons.optionals import PyOptional
from commons.streams import PyStream
from commons.strings import clean_string
from flask_babel import gettext as _

logger = logging.getLogger(__name__)

_MAX_HEADING_LEVEL=32

@dataclass
class LevelHeadingMgr:
    """
    Heading层级管理器，提供
    1.层级管理
    2.自动向上查找最适配的父级Heading
    3.支持跨层级
    4.支持层级数字突然变小重置层级
    """
    last_level:int=_MAX_HEADING_LEVEL-1
    level_heading_section_entry_list:List[HeadingSectionEntry]=None
    def __post_init__(self):
        self.level_heading_section_entry_list = [None] * (_MAX_HEADING_LEVEL)  # 最大支持255个层级，其索引对应于heading的level，所以第0个元素永远用不到

    def find_parent_level(self, current_level:int)->int:
        for result in range(current_level-1, -1, -1):
            if self.level_heading_section_entry_list[result]:
                return result
        return -1

    def find_parent_heading(self, current_level:int, current_is_heading_section_entry:bool=False)->Optional[HeadingSectionEntry]:
        """
        查找父标题对象
        @param current_level: 当前的级别
        @param current_is_heading_section_entry: 当前段对象是否是标题
        """
        if current_is_heading_section_entry: #如果是HeadingSectionEntry，则直接返回
            parent_level:int=self.find_parent_level(current_level)
            if parent_level<0: return None
            ret:HeadingSectionEntry = self.level_heading_section_entry_list[parent_level]
            return ret
        else:
            ret:HeadingSectionEntry=self.level_heading_section_entry_list[self.last_level]
            return ret

    def set_level_heading_section(self, heading_section_entry:HeadingSectionEntry)->'LevelHeadingMgr':
        assert heading_section_entry.level >= 0 and heading_section_entry.level <= 255
        assert isinstance(heading_section_entry, HeadingSectionEntry) and heading_section_entry.type==SectionType.HEADING, "the heading_section_entry must be a HEADING"
        self.level_heading_section_entry_list[heading_section_entry.level]=heading_section_entry
        self.last_level=heading_section_entry.level
        return self

    def need_reset_levels(self, current_level):
        return self.last_level> current_level

    def reset_levels(self, heading_section_entry:HeadingSectionEntry=None)->'LevelHeadingMgr':
        if not heading_section_entry:
            return self
        for i in range(heading_section_entry.level+1, _MAX_HEADING_LEVEL):
            self.level_heading_section_entry_list[i]=None
        levels:List[int]=[o.level for o in self.level_heading_section_entry_list if o]
        self.last_level=max(levels) if levels else _MAX_HEADING_LEVEL-1
        return self


class DocxColorExtractor:
    """从docx文档中提取颜色信息"""

    @staticmethod
    def get_run_color_info(run) -> dict:
        from docx.oxml.ns import qn
        info: dict = {}
        font = run.font
        if font.color and font.color.rgb:
            info["font_color"] = str(font.color.rgb)
        if font.color and font.color.theme_color:
            info["theme_color"] = str(font.color.theme_color)
        if font.highlight_color:
            info["highlight_color"] = str(font.highlight_color)
        rpr = run._element.find(qn("w:rPr"))
        if rpr is not None:
            shd = rpr.find(qn("w:shd"))
            if shd is not None:
                fill = shd.get(qn("w:fill"))
                if fill:
                    info["shading_fill"] = fill
        if font.strike:
            info["strike"] = True
        if font.double_strike:
            info["double_strike"] = True
        return info

    @staticmethod
    def is_special_focus_content(color_info: dict) -> bool:
        """
        是否是要特别关注的内容
        """
        if "font_color" in color_info and color_info["font_color"] != "000000":
            return True
        if "highlight_color" in color_info:
            return True
        if "shading_fill" in color_info:
            return True
        if "theme_color" in color_info:
            return True
        if color_info.get("strike"):
            return True
        if color_info.get("double_strike"):
            return True
        return False

    @staticmethod
    def get_cell_shading(cell) -> str:
        from docx.oxml.ns import qn
        tc = cell._element
        tcpr = tc.find(qn("w:tcPr"))
        if tcpr is not None:
            shd = tcpr.find(qn("w:shd"))
            if shd is not None:
                fill = shd.get(qn("w:fill"))
                if fill:
                    return fill
        return None

class WithNumberDocxReader:
    """
    解析docx文档的项目符号和编号
    """
    ideographTraditional = "甲乙丙丁戊己庚辛壬癸"
    ideographZodiac = "子丑寅卯辰巳午未申酉戌亥"

    def __init__(self, docx:Document, gap_text="\t"):
        self.parts = []
        self.docx = docx
        nsmap.update(self.docx.element.nsmap)
        self.numId2style = self.get_style_data()
        self.gap_text = gap_text
        self.cnt = {}
        self.cache = {}
        self.result = []

    # @property
    # def texts(self):
    #     if self.result:
    #         return self.result.copy()
    #     self.clear()
    #     for paragraph in self.paragraphs:
    #         txt:str=paragraph.text.strip()
    #         number_text = self.get_number_text(paragraph)
    #         line = number_text + txt
    #         if not line:
    #             continue
    #         self.result.append(line)
    #     return self.result.copy()

    def clear(self):
        self.result.clear()
        self.cnt.clear()
        self.cache.clear()

    @property
    @lru_cache
    def paragraphs(self):
        body = self.docx.element.body
        result = []
        for p in body.xpath('w:p | w:sdt/w:sdtContent/w:p | w:p//v:textbox//w:p'):
            result.append(Paragraph(p, body))
        return result

    # @property
    # def images(self):
    #     if self.parts:
    #         return self.parts.copy()
    #     related_parts = self.docx.part.related_parts
    #     for i, paragraph in enumerate(self.paragraphs, 1):
    #         for run in paragraph.runs:
    #             for drawing in run.element.drawing_lst:
    #                 rid = drawing.xpath(".//a:blip/@r:embed")
    #                 if not rid or rid[0] not in related_parts:
    #                     continue
    #                 part = related_parts[rid[0]]
    #                 if isinstance(part, ImagePart):
    #                     self.parts.append((i, part.partname, part.blob))
    #     return self.parts

    def get_style_data(self):
        try:
            numbering_part = self.docx.part.numbering_part._element
            abstractId2numId = {num.abstractNumId.val: num.numId for num in numbering_part.num_lst}
            numId2style = {}
            for abstractNumIdTag in numbering_part.findall(qn("w:abstractNum")):
                abstractNumId = abstractNumIdTag.get(qn("w:abstractNumId"))
                numId = abstractId2numId[int(abstractNumId)]
                for lvlTag in abstractNumIdTag.findall(qn("w:lvl")):
                    ilvl = lvlTag.get(qn("w:ilvl"))
                    style = {tag.tag[tag.tag.rfind("}") + 1:]: tag.get(qn("w:val"))
                             for tag in lvlTag.xpath("./*[@w:val]", namespaces=nsmap)}
                    if "numFmt" not in style:
                        numFmtVal = lvlTag.xpath("./mc:AlternateContent/mc:Fallback/w:numFmt/@w:val",
                                                 namespaces=nsmap)
                        if numFmtVal and numFmtVal[0] == "decimal":
                            numFmt_format = lvlTag.xpath("./mc:AlternateContent/mc:Choice/w:numFmt/@w:format",
                                                         namespaces=nsmap)
                            if numFmt_format:
                                style["numFmt"] = "decimal" + numFmt_format[0].split(",")[0]
                    if style.get("numFmt") == "decimalZero":
                        style["numFmt"] = "decimal01"
                    numId2style[(numId, int(ilvl))] = style
            return numId2style
        except Exception as e:
            logging.warning(_("Error reading auto-numbering") + e.__class__.__name__)

    @staticmethod
    def int2upperLetter(num):
        result = []
        while num > 0:
            num -= 1
            remainder = num % 26
            result.append(chr(remainder + ord('A')))
            num //= 26
        return "".join(reversed(result))

    @staticmethod
    def int2upperRoman(num):
        t = [
            (1000, 'M'), (900, 'CM'), (500, 'D'),
            (400, 'CD'), (100, 'C'), (90, 'XC'),
            (50, 'L'), (40, 'XL'), (10, 'X'),
            (9, 'IX'), (5, 'V'), (4, 'IV'), (1, 'I')
        ]
        roman_num = ''
        i = 0
        while num > 0:
            val, syb = t[i]
            for _ in range(num // val):
                roman_num += syb
                num -= val
            i += 1
        return roman_num

    @staticmethod
    def int2cardinalText(num):
        if not isinstance(num, int) or num < 0 or num > 999999999:
            raise ValueError(
                "Invalid number: must be a positive integer within four digits")
        base = ["Zero", "One", "Two", "Three", "Four", "Five", "Six",
                "Seven", "Eight", "Nine", "Ten", "Eleven", "Twelve", "Thirteen", "Fourteen",
                "Fifteen", "Sixteen", "Seventeen", "Eighteen", "Nineteen"]
        tens = ["", "", "Twenty", "Thirty", "Fourty",
                "Fifty", "Sixty", "Seventy", "Eighty", "Ninety"]
        thousands = ["", "Thousand", "Million", "Billion"]

        def two_digits(n):
            if n < 20:
                return base[n]
            ten, unit = divmod(n, 10)
            if unit == 0:
                return f"{tens[ten]}"
            else:
                return f"{tens[ten]}-{base[unit]}"

        def three_digits(n):
            hundred, rest = divmod(n, 100)
            if hundred == 0:
                return two_digits(rest)
            result = f"{base[hundred]} hundred "
            if rest > 0:
                result += two_digits(rest)
            return result.strip()

        if num < 99:
            return two_digits(num)
        chunks = []
        while num > 0:
            num, remainder = divmod(num, 1000)
            chunks.append(remainder)
        words = []
        for i in range(len(chunks) - 1, -1, -1):
            if chunks[i] == 0:
                continue
            chunk_word = three_digits(chunks[i])
            if thousands[i]:
                chunk_word += f" {thousands[i]}"
            words.append(chunk_word)
        words = " ".join(words).lower()
        return words[0].upper() + words[1:]

    @staticmethod
    def int2ordinalText(num):
        if not isinstance(num, int) or num < 0 or num > 999999:
            raise ValueError(
                "Invalid number: must be a positive integer within four digits")
        base = ["Zero", "One", "Two", "Three", "Four", "Five", "Six",
                "Seven", "Eight", "Nine", "Ten", "Eleven", "Twelve", "Thirteen", "Fourteen",
                "Fifteen", "Sixteen", "Seventeen", "Eighteen", "Nineteen"]
        baseth = ['Zeroth', 'First', 'Second', 'Third', 'Fourth', 'Fifth', 'Sixth', 'Seventh',
                  'Eighth', 'Ninth', 'Tenth', 'Eleventh', 'Twelfth', 'Thirteenth', 'Fourteenth',
                  'Fifteenth', 'Sixteenth', 'Seventeenth', 'Eighteenth', 'Nineteenth', 'Twentieth']
        tens = ["", "", "Twenty", "Thirty", "Fourty",
                "Fifty", "Sixty", "Seventy", "Eighty", "Ninety"]
        tensth = ["", "", "Twentieth", "Thirtieth", "Fortieth",
                  "Fiftieth", "Sixtieth", "Seventieth", "Eightieth", "Ninetieth"]

        def two_digits(n):
            if n <= 20:
                return baseth[n]
            ten, unit = divmod(n, 10)
            result = tensth[ten]
            if unit != 0:
                result = f"{tens[ten]}-{baseth[unit]}"
            return result

        thousand, num = divmod(num, 1000)
        result = []
        if thousand > 0:
            if num == 0:
                return f"{WithNumberDocxReader.int2cardinalText(thousand)} thousandth"
            result.append(f"{WithNumberDocxReader.int2cardinalText(thousand)} thousand")
        hundred, num = divmod(num, 100)
        if hundred > 0:
            if num == 0:
                result.append(f"{base[hundred]} hundredth")
                return " ".join(result)
            result.append(f"{base[hundred]} hundred")
        result.append(two_digits(num))
        result = " ".join(result).lower()
        return result[0].upper() + result[1:]

    @staticmethod
    def int2Chinese(num, ch_num, units):
        if not (0 <= num <= 99999999):
            raise ValueError(_("Only positive integers less than one hundred million are supported"))

        def int2Chinese_in(num, ch_num, units):
            if not (0 <= num <= 9999):
                raise ValueError(_("Only positive integers less than ten thousand are supported"))
            result = [ch_num[int(i)] + unit for i, unit in zip(reversed(str(num).zfill(4)), units)]
            result = "".join(reversed(result))
            zero_char = ch_num[0]
            result = re.sub(f"(?:{zero_char}[{units}])+", zero_char, result)
            result = result.rstrip(units[0])
            if result != zero_char:
                result = result.rstrip(zero_char)
            if result.lstrip(zero_char).startswith("一十"):#本身就是转中文不用翻译
                result = result.replace("一", "")
            return result

        if num < 10000:
            result = int2Chinese_in(num, ch_num, units)
        else:
            left = num // 10000
            right = num % 10000
            result = int2Chinese_in(left, ch_num, units) + "万" + int2Chinese_in(right, ch_num, units)
        if result != ch_num[0]:
            result = result.strip(ch_num[0])
        return result

    @staticmethod
    def int2ChineseCounting(num):
        return WithNumberDocxReader.int2Chinese(num, ch_num='〇一二三四五六七八九', units='个十百千')

    @staticmethod
    def int2ChineseLegalSimplified(num):
        return WithNumberDocxReader.int2Chinese(num, ch_num='零壹贰叁肆伍陆柒捌玖', units='个拾佰仟')

    def get_number_text(self, paragraph):
        if self.numId2style is None:
            return ""
        pr = paragraph._element.pPr
        if pr is None:
            return ""
        numpr = pr.numPr
        if numpr is None or numpr.numId.val == 0:
            return ""
        numId = numpr.numId.val
        ilvl = numpr.ilvl.val
        try:
            style = self.numId2style[(numId, ilvl)]
            numFmt: str = style.get("numFmt")
            lvlText = style.get("lvlText")
            isTxbxContent = paragraph._element.getparent().tag.endswith("txbxContent")
            for a, b, c in list(self.cnt.keys()):
                if a == numId and c == isTxbxContent and b > ilvl:
                    del self.cnt[(a, b, c)]
            pos_key = (numId, ilvl, isTxbxContent)
            if pos_key in self.cnt:
                self.cnt[pos_key] += 1
            else:
                self.cnt[pos_key] = int(style["start"])
            pos = self.cnt[pos_key]
            num_text = str(pos)
            if numFmt.startswith('decimal'):
                num_text = num_text.zfill(numFmt.count("0") + 1)
            elif numFmt == 'upperRoman':
                num_text = self.int2upperRoman(pos)
            elif numFmt == 'lowerRoman':
                num_text = self.int2upperRoman(pos).lower()
            elif numFmt == 'upperLetter':
                num_text = self.int2upperLetter(pos)
            elif numFmt == 'lowerLetter':
                num_text = self.int2upperLetter(pos).lower()
            elif numFmt == 'ordinal':
                num_text = f"{pos}{'th' if 11 <= pos <= 13 else {1: 'st', 2: 'nd', 3: 'rd'}.get(pos % 10, 'th')}"
            elif numFmt == 'cardinalText':
                num_text = self.int2cardinalText(pos)
            elif numFmt == 'ordinalText':
                num_text = self.int2ordinalText(pos)
            elif numFmt == 'ideographTraditional':
                if 1 <= pos <= 10:
                    num_text = self.ideographTraditional[pos - 1]
            elif numFmt == 'ideographZodiac':
                if 1 <= pos <= 12:
                    num_text = self.ideographZodiac[pos - 1]
            elif numFmt == 'chineseCounting':
                num_text = self.int2ChineseCounting(pos)
            elif numFmt == 'chineseLegalSimplified':
                num_text = self.int2ChineseLegalSimplified(pos)
            elif numFmt == 'decimalEnclosedCircleChinese':
                pass
            self.cache[pos_key] = num_text
            for i in range(0, ilvl + 1):
                lvlText = lvlText.replace(f'%{i + 1}', self.cache.get((numId, i, isTxbxContent), ""))
            suff_text = {"space": " ", "nothing": ""}.get(style.get("suff"), self.gap_text)
            lvlText += suff_text
        except Exception as e:
            print(str(e))
            return ""
        return lvlText


class TToMarkdownSectionType(Enum):
    """
    markdown格式的段类型，用于在to_markdown后时识别不同分段的类型
    """
    MARKDOWN_HEADING="MARKDOWN_HEADING",
    MARKDOWN_IMAGE_MERMAID="MARKDOWN_IMAGE_MERMAID",
    MARKDOWN_IMAGE = "MARKDOWN_IMAGE",
    MARKDOWN_NORMAL = "MARKDOWN_NORMAL",
    MARKDOWN_TABLE = "MARKDOWN_TABLE",

@dataclass(order=True)
class TToMarkdownIdMapperEntry:
    original_id:str
    new_id:str
    md_section_type: TToMarkdownSectionType
    section_entry:BaseSectionEntry=None
    flow_chart_text:str="" # 流程图节后的文本内容

@dataclass(order=True)
class SectionEntryToMarkdownIDGenerator:
    """
    段实体在to_markdown时使用的ID生成器
    1. 保持一个计数器，不断+1，注意，加一是实例级别的，不支持并发
    """
    _countdown:int=0
    prefix:str="ID"
    _mapper_list:List[TToMarkdownIdMapperEntry]=field(default_factory=list)

    def new_id(self)->str:
        self._countdown += 1
        return f"{self.prefix}_{self._countdown}"

    def add_id_mapper_entry(self, original_id:str, new_id:str, md_section_type:TToMarkdownSectionType, flow_chart_text:str="", section_entry:BaseSectionEntry=None)-> 'SectionEntryToMarkdownIDGenerator':
        entry:TToMarkdownIdMapperEntry=TToMarkdownIdMapperEntry(new_id=new_id, original_id=original_id, md_section_type=md_section_type, flow_chart_text=flow_chart_text, section_entry=section_entry)
        self._mapper_list.append(entry)
        return self

    def find_to_markdown_id_mapper_entry_by_new_id(self, new_id:str)->PyOptional[TToMarkdownIdMapperEntry]:
        result:PyOptional[TToMarkdownIdMapperEntry]=PyStream[TToMarkdownIdMapperEntry](self._mapper_list).filter(lambda o:o.new_id==new_id).first()
        return result

    def find_to_markdown_id_mapper_entry_by_original_id(self, original_id:str)->PyOptional[TToMarkdownIdMapperEntry]:
        result:PyOptional[TToMarkdownIdMapperEntry]=PyStream[TToMarkdownIdMapperEntry](self._mapper_list).filter(lambda o:o.original_id==original_id).first()
        return result

    def get_mapper_list(self)->List[TToMarkdownIdMapperEntry]:
        return self._mapper_list

TToMarkdownIDMapperFunc=Callable[[List[List[TToMarkdownIdMapperEntry]]], str]

@dataclass(order=True)
class ParagraphEntry:
    """
    段落实体，在判断一行中有图有字时，需要用此类来区分并在程序中拆解成多个SectionEntry
    """
    content:str
    is_picture:bool

@dataclass(order=True)
class DocxDocumentParser:
    """
    docx文档解析器
    1. 支持docx格式
    2. 支持输出markdown和json格式
    fixme 对于业务规则，to_markdown的时候要支持对表格做特殊处理，要把表格逐行的转换成规则条目，如果是头文字+表格，要在扁平化表格之前对每行规则条目之前加入头文字，变成头文字+行1\n头文字+行2的样子
    """
    _section_list: List[BaseSectionEntry] = field(default_factory=list)
    id_number_reader: WithNumberDocxReader = None
    table_header_line:int = 0
    remove_strike_chars:bool=False # 移除掉删除线
    parse_image_section_entry_for_to_markdown_func: TParseImageEntryFunc = None
    markdown_id_generator: SectionEntryToMarkdownIDGenerator = field(default_factory=SectionEntryToMarkdownIDGenerator)  # 用于to_markdown场景的id生成器
    image_max_width_or_height:int=480 # 限制图片的最大宽度或最大高度，超过此阈值就自动缩小，这样做是为了避免图像过大导致大模型token数超限。注意：不同的大模型token限制数也不一样
    _colored_entry_list:List[ColoredTextEntry]=field(default_factory=list)

    @property
    def colored_entry_list(self)->List[ColoredTextEntry]:
        return [o for o in self._colored_entry_list or [] if self.is_valid_str(o.colored_text)]

    def is_valid_str(self, text:str)->bool:
        """
        是否是有效内容，排除掉只有一个标点和空格的字符串
        """
        if len(text)>3: # 超过3个字符就认为是有效的
            return True
        ret:bool=bool(len(text.replace(",", "").replace(".", "").replace("，", "").replace("。", ""))>0)
        return ret

    @staticmethod
    def _is_valid_url(url: str) -> bool:
        """Check if the url is valid."""
        parsed = urlparse(url)
        return bool(parsed.netloc) and bool(parsed.scheme)

    def _table_to_section_entry(self, table)->List[List[TableCellEntry]]:
        result:List[List[TableCellEntry]] = []
        image_map={}
        # calculate the total number of columns
        total_cols = self._get_max_cell_count(table)

        row_header = table.rows[0]
        headers = self._parse_row(row_header, image_map, total_cols)
        for row in table.rows[1:]:
            table_cell_entry_list:List[TableCellEntry]=[]
            row_cells = self._parse_row(row, image_map, total_cols)
            for i in range(len(headers)):
                cell_entry:TableCellEntry=TableCellEntry(headers[i], row_cells[i])
                table_cell_entry_list.append(cell_entry)
            result.append(table_cell_entry_list)
        return result

    def _get_max_cell_count(self, table) -> int:
        max_cells = 0
        for row in table.rows:
            try:
                cell_count = len(row.cells)
                if cell_count > max_cells:
                    max_cells = cell_count
            except Exception as e:
                print(f"Error accessing cells in a row: {e}")
                continue
        return max_cells

    def _parse_row(self, row, image_map, total_cols):
        # Initialize a row, all of which are empty by default
        row_cells = [""] * total_cols
        col_index = 0
        try:
            for cell in row.cells:
                # make sure the col_index is not out of range
                while col_index < total_cols and row_cells[col_index] != "":
                    col_index += 1
                # if col_index is out of range the loop is jumped
                if col_index >= total_cols:
                    break
                cell_content = self._parse_cell(cell, image_map).strip()
                cell_colspan = cell.grid_span if cell.grid_span else 1
                for i in range(cell_colspan):
                    if col_index + i < total_cols:
                        row_cells[col_index + i] = cell_content if i == 0 else ""
                col_index += cell_colspan
        except ValueError as e:
            logger.error(e)
        return row_cells

    def _parse_cell(self, cell, image_map):
        cell_content = []
        for paragraph in cell.paragraphs:
            parsed_paragraph = self._parse_cell_paragraph(paragraph, image_map)
            if parsed_paragraph:
                cell_content.append(parsed_paragraph)
        unique_content = list(dict.fromkeys(cell_content))
        return " ".join(unique_content)

    def _parse_cell_paragraph(self, paragraph, image_map):
        paragraph_content = []
        for run in paragraph.runs:
            if self.remove_strike_chars and (run.font.strike or run.font.double_strike):
                run.text = ""

            if run.element.xpath('.//a:blip'):
                for blip in run.element.xpath('.//a:blip'):
                    image_id = blip.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed")
                    image_part = paragraph.part.rels[image_id].target_part

                    if image_part in image_map:
                        image_link = image_map[image_part]
                        paragraph_content.append(image_link)
            else:
                paragraph_content.append(run.text)
        return "".join(paragraph_content).strip()

    def _find_nearly_heading_section_entry(self)->Optional[HeadingSectionEntry]:
        #for i in range(len(self._section_list)-1,-1,-1):
        for section_entry in reversed(self._section_list):
            if section_entry.type==SectionType.HEADING:
                return section_entry # type: ignore
        return None

    def _extract_colored_entries_from_paragraph(self, para: Paragraph, section_entry: BaseSectionEntry, level_heading_mgr: LevelHeadingMgr) -> List[ColoredTextEntry]:
        result: List[ColoredTextEntry] = []
        for run in para.runs:
            color_info = DocxColorExtractor.get_run_color_info(run)
            if not DocxColorExtractor.is_special_focus_content(color_info):
                continue
            colored_entry = ColoredTextEntry(section_entry=section_entry, colored_text=run.text,
                                 font_color=color_info.get("font_color", ""),
                                 theme_color=color_info.get("theme_color", ""),
                                 highlight_color=color_info.get("highlight_color", ""),
                                 shading_fill=color_info.get("shading_fill", ""),
                                 strike=color_info.get("strike", False),
                                 double_strike=color_info.get("double_strike", False))
            result.append(colored_entry)
        return result

    def _extract_colored_entries_from_table(self, table, section_entry: TableSectionEntry) -> List[ColoredTextEntry]:
        result: List[ColoredTextEntry] = []
        for row in table.rows:
            for cell in row.cells:
                cell_shading = DocxColorExtractor.get_cell_shading(cell)
                for p in cell.paragraphs:
                    for run in p.runs:
                        if not run.text.strip():
                            continue
                        color_info = DocxColorExtractor.get_run_color_info(run)
                        if cell_shading:
                            color_info["cell_shading"] = cell_shading
                        if not DocxColorExtractor.is_special_focus_content(color_info):
                            continue
                        colored_entry = ColoredTextEntry(section_entry=section_entry, colored_text=run.text,
                                             font_color=color_info.get("font_color", ""),
                                             theme_color=color_info.get("theme_color", ""),
                                             highlight_color=color_info.get("highlight_color", ""),
                                             shading_fill=color_info.get("shading_fill", cell_shading),
                                             strike=color_info.get("strike", False),
                                             double_strike=color_info.get("double_strike", False))
                        result.append(colored_entry)
        return result

    def index_of_by_section_id(self, section_id:str)->int:
        for result in range(len(self._section_list)):
            section:BaseSectionEntry=self._section_list[result]
            if section.id==section_id:
                return result
        return -1

    def parse_document(self, doc: Document, with_color:bool=False) -> int:
        """
        解析docx文档，生成标题列表和逐行的markdown文档
        @param doc: 文档对象
        @param with_color: 是否要识别颜色
        """
        def create_normal_section_entry(para:Paragraph, text:Optional[str], level_heading_mgr:LevelHeadingMgr)->NormalSectionEntry:
            id_number: str = self.id_number_reader.get_number_text(para)
            result: NormalSectionEntry = NormalSectionEntry()
            result.id = uuid_key()
            result.data = f"{id_number}{text if text else para.text.strip()}"
            result.type = SectionType.NORMAL
            parent_section_entry: HeadingSectionEntry = level_heading_mgr.find_parent_heading(level_heading_mgr.last_level, current_is_heading_section_entry=False)
            result.parent_id = parent_section_entry.id if parent_section_entry else ""
            return result

        self.id_number_reader=WithNumberDocxReader(doc, "")
        self._section_list.clear()
        if with_color:
            self._colored_entry_list.clear()
        image_folder = ""
        image_map = {}
        hyperlinks_url = None
        url_pattern = re.compile(r'http://[^\s+]+//|https://[^\s+]+')
        for para in doc.paragraphs:
            for run in para.runs:
                if self.remove_strike_chars and (run.font.strike or run.font.double_strike):
                    run.text=""
                if run.text and hyperlinks_url:
                    result = f'  [{run.text}]({hyperlinks_url})  '
                    run.text = result
                    hyperlinks_url = None
                if 'HYPERLINK' in run.element.xml:
                    try:
                        xml = ET.XML(run.element.xml)
                        x_child = [c for c in xml.iter() if c is not None]
                        for x in x_child:
                            if x_child is None:
                                continue
                            if x.tag.endswith('instrText'):
                                for i in url_pattern.findall(x.text):
                                    hyperlinks_url = str(i)
                    except Exception as e:
                        logger.error(e)

        def _parse_paragraph_list(paragraph:Paragraph)->List[ParagraphEntry]:
            nonlocal para_type,img_type
            result:List[ParagraphEntry] = []
            for run in paragraph.runs:
                if self.remove_strike_chars and (run.font.strike or run.font.double_strike):
                    run.text=""

                if hasattr(run.element, 'tag') and isinstance(element.tag, str) and run.element.tag.endswith('r'):
                    drawing_elements = run.element.findall('.//{http://schemas.openxmlformats.org/wordprocessingml/2006/main}drawing')
                    for drawing in drawing_elements:
                        blip_elements = drawing.findall('.//{http://schemas.openxmlformats.org/drawingml/2006/main}blip')
                        for blip in blip_elements:
                            embed_id = blip.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed')
                            if embed_id:
                                image_part = doc.part.related_parts.get(embed_id)
                                # if image_part in image_map:
                                #     paragraph_content.append(image_map[image_part])
                                para_type = SectionType.IMAGE
                                img_type = image_part.content_type
                                result.append(ParagraphEntry(content=base64.b64encode(image_part.blob).decode('utf-8'), is_picture=True))
                if run.text.strip():
                    result.append(ParagraphEntry(content=run.text.strip(), is_picture=False))
            return result

        level_heading_mgr:LevelHeadingMgr=LevelHeadingMgr()  #标题层级和最末标题段映射
        paragraphs = doc.paragraphs.copy()
        tables = doc.tables.copy()
        # 对于图文同一行的混排场景下，解析图片会报错，对于这个问题增加一步预处理，即
        # 1. 一次遍历所有段落，提取出出所有的para，加入一个列表，当遇到混排对象后就自动拆分成两个para
        # 2. 二次遍历预处理过的para列表，按照现有逻辑继续处理
        for element in doc.element.body:
            if hasattr(element, 'tag'):
                if isinstance(element.tag, str) and element.tag.endswith('p'):  # paragraph
                    para:Paragraph = paragraphs.pop(0)
                    para_type = None
                    img_type = None
                    parsed_paragraph_entry_list:List[ParagraphEntry] = _parse_paragraph_list(para)
                    if not parsed_paragraph_entry_list:
                        continue
                    if para.text and para.style.name.startswith("Heading "):
                        section_entry: HeadingSectionEntry = HeadingSectionEntry()
                        section_entry.id=uuid_key()
                        section_entry.data = para.text.strip()
                        heading_level: int = int("".join(re.split(r'Heading\s*(\d+)(?:_\d+)?', para.style.name)))
                        section_entry.type=SectionType.HEADING
                        section_entry.level=heading_level
                        if level_heading_mgr.need_reset_levels(heading_level):
                            level_heading_mgr.reset_levels(section_entry)
                        parent_section_entry:HeadingSectionEntry= level_heading_mgr.find_parent_heading(heading_level, current_is_heading_section_entry=True)
                        section_entry.parent_id = parent_section_entry.id if parent_section_entry else ""
                        level_heading_mgr.set_level_heading_section(section_entry)
                        self._section_list.append(section_entry)
                        if with_color:
                            colored_entries = self._extract_colored_entries_from_paragraph(para, section_entry, level_heading_mgr)
                            self._colored_entry_list.extend(colored_entries)
                    elif para_type == SectionType.IMAGE:
                        def _resize_image(im: ImageFile.ImageFile):
                            if (im.size[0]>self.image_max_width_or_height) or (im.size[0] > self.image_max_width_or_height):
                                im.thumbnail((self.image_max_width_or_height, self.image_max_width_or_height), Image.Resampling.LANCZOS)
                            im.save(bio, format=img_type.split("/")[1]) #type: ignore
                            im_data = base64.b64encode(bio.getvalue()).decode('utf-8')
                        from PIL import Image
                        parsed_paragraph_entry:ParagraphEntry
                        for parsed_paragraph_entry in parsed_paragraph_entry_list:
                            if parsed_paragraph_entry.is_picture: # 图片
                                section_entry: ImageSectionEntry = ImageSectionEntry()
                                section_entry.id = uuid_key()
                                im:ImageFile.ImageFile = Image.open(BytesIO(base64.b64decode(parsed_paragraph_entry.content.encode('utf-8'))))
                                bio = BytesIO()
                                assert img_type, f"在处理文档中的图片时发现图片[({im.size[0], im.size[1]})]类型:img_type无效"
                                if "emf" in img_type or "wmf" in img_type:
                                    print("EMF格式的图片不支持转换为Markdown")
                                    im_data="" # fixme 暂时不支持wmf格式（image/x-emf）
                                else:
                                    # 如果图片超过最大尺寸限制就按比例缩小图片
                                    if (im.size[0]>self.image_max_width_or_height) or (im.size[0] > self.image_max_width_or_height):
                                        im.thumbnail((self.image_max_width_or_height, self.image_max_width_or_height), Image.Resampling.LANCZOS)
                                    im.save(bio, format=img_type.split("/")[1]) #type: ignore
                                    im_data = base64.b64encode(bio.getvalue()).decode('utf-8')
                                section_entry.data = {
                                    "content_type":img_type,
                                    "b64_data":im_data
                                }
                                section_entry.type = SectionType.IMAGE
                                nearly_heading_section_entry: HeadingSectionEntry = self._find_nearly_heading_section_entry()
                                section_entry.name = nearly_heading_section_entry.data if nearly_heading_section_entry else ""
                                parent_section_entry:HeadingSectionEntry= level_heading_mgr.find_parent_heading(level_heading_mgr.last_level, current_is_heading_section_entry=False)
                                section_entry.parent_id = parent_section_entry.id if parent_section_entry else ""
                                self._section_list.append(section_entry)
                            else: #非图片
                                section_entry: NormalSectionEntry = create_normal_section_entry(para=para, text=parsed_paragraph_entry.content, level_heading_mgr=level_heading_mgr)
                                self._section_list.append(section_entry)
                    else:
                        section_entry:NormalSectionEntry=create_normal_section_entry(para=para, text=None, level_heading_mgr=level_heading_mgr)
                        self._section_list.append(section_entry)
                        if with_color:
                            colored_entries = self._extract_colored_entries_from_paragraph(para, section_entry, level_heading_mgr)
                            self._colored_entry_list.extend(colored_entries)
                elif isinstance(element.tag, str) and element.tag.endswith('tbl'):  # table
                    section_entry: TableSectionEntry = TableSectionEntry()
                    section_entry.id = uuid_key()
                    section_entry.type=SectionType.TABLE
                    nearly_heading_section_entry:HeadingSectionEntry=self._find_nearly_heading_section_entry()
                    section_entry.name=nearly_heading_section_entry.data if nearly_heading_section_entry else ""
                    table = tables.pop(0)
                    table_cell_list:List[List[TableCellEntry]]=self._table_to_section_entry(table)
                    section_entry.data=table_cell_list
                    parent_section_entry: HeadingSectionEntry = level_heading_mgr.find_parent_heading(level_heading_mgr.last_level, current_is_heading_section_entry=False)
                    section_entry.parent_id = parent_section_entry.id if parent_section_entry else ""
                    self._section_list.append(section_entry)
                    if with_color:
                        colored_entries = self._extract_colored_entries_from_table(table, section_entry)
                        self._colored_entry_list.extend(colored_entries)
        return len(self._section_list)

    def get_heading_list(self)->List[BaseSectionEntry]:
        result: List[BaseSectionEntry] = []
        result.extend([item for item in self._section_list if item.type==SectionType.HEADING])
        return result

    def get_content_list(self)->List[BaseSectionEntry]:
        result: List[BaseSectionEntry] = []
        result.extend(self._section_list)
        return result

    def clean_value(self, val:str, empty_value_fill_char:str="")->str:
        t=clean_string(val)
        return t if t else empty_value_fill_char

    def _convert_section_table_entry_to_markdown(self, section_entry:BaseSectionEntry, with_id:bool=False, empty_value_fill_char:str="-", row_count:int=-1)->List[str]:
        assert isinstance(section_entry.data, List)
        if not section_entry.data:
            return []
        assert isinstance(section_entry.data[0], List)
        assert isinstance(section_entry.data[0][0], TableCellEntry)

        result = []
        result.append("")
        s_new_id:str=""
        if with_id:
            new_id:str=self.markdown_id_generator.new_id()
            s_new_id=f"<!-- ID: {new_id} -->"
            self.markdown_id_generator.add_id_mapper_entry(original_id=section_entry.id, new_id=new_id, md_section_type=TToMarkdownSectionType.MARKDOWN_TABLE, section_entry=section_entry)
            # result.append(s_new_id)
        cell_entry_list: List[List[TableCellEntry]] = section_entry.data  # type: ignore
        headers: List[str] = [item.name for item in section_entry.data[0]]
        result.append("| " + " | ".join(headers) + " |")
        result.append("| " + " | ".join(["---"] * len(headers)) + " |")
        i:int=0
        for row in cell_entry_list:
            row_cells: List[str] = [self.clean_value(item.value, empty_value_fill_char) for item in row]
            result.append("| " + " | ".join(row_cells) + " |")
            i+=1
            if row_count>0 and i >= row_count:
                break
        if result and s_new_id:
            result[len(result)-1]+=s_new_id
            result.append("")
        return result

    def _convert_section_image_entry_to_markdown(self, section_entry:BaseSectionEntry, with_id:bool=False, image_placeholder:str="[Image PlaceHolder]")->List[str]:
        assert isinstance(section_entry, ImageSectionEntry)
        if not section_entry.data:
            return []
        assert isinstance(section_entry.data, dict)
        result:List[str]=[]
        # 触发事件，转换流程图
        """
    original_id:str
    new_id:str
    md_section_type: TToMarkdownSectionType
        """
        flow_chart_text:Optional[str]=self.parse_image_section_entry_for_to_markdown_func(section_entry) if self.parse_image_section_entry_for_to_markdown_func else None
        s_new_id: str = ""
        new_id: str = ""
        if not flow_chart_text:
            if with_id:
                # result.append("")
                new_id: str = self.markdown_id_generator.new_id()
                s_new_id=f"<!-- ID: {new_id} -->"
                self.markdown_id_generator.add_id_mapper_entry(original_id=section_entry.id, new_id=new_id, md_section_type=TToMarkdownSectionType.MARKDOWN_IMAGE, section_entry=section_entry)
                #result.append(s_new_id)
            if image_placeholder: result.append(image_placeholder+s_new_id)
            if s_new_id: result.append("")
            return result
        if with_id:
            # result.append("")
            new_id: str = self.markdown_id_generator.new_id()
            s_new_id = f"<!-- ID: {new_id} -->"
            self.markdown_id_generator.add_id_mapper_entry(original_id=section_entry.id, new_id=new_id, md_section_type=TToMarkdownSectionType.MARKDOWN_IMAGE_MERMAID, section_entry=section_entry, flow_chart_text=flow_chart_text)
            # result.append(s_new_id)
        result.append("<pre><code>")
        result.append(flow_chart_text)
        result.append("</code></pre>"+s_new_id)
        if s_new_id: result.append("")
        return result

    def _convert_section_heading_entry_to_markdown(self, section_entry:BaseSectionEntry, hash_count:int, with_id:bool=False, empty_value_fill_char:str="-")->List[str]:
        section_entry.verify()
        assert isinstance(section_entry.data, str)
        if hash_count<=0:
            level=section_entry.level
        else:
            level=hash_count
        result:List[str]=[]
        s_new_id:str=""
        if with_id:
            # result.append("")
            new_id: str = self.markdown_id_generator.new_id()
            s_new_id=f"<!-- ID: {new_id} -->"
            self.markdown_id_generator.add_id_mapper_entry(original_id=section_entry.id, new_id=new_id, md_section_type=TToMarkdownSectionType.MARKDOWN_HEADING, section_entry=section_entry)
            # result.append(s_new_id)
        result.append(f'{"#" * level} {self.clean_value(section_entry.data, empty_value_fill_char)}'+s_new_id)
        if s_new_id: result.append("")
        return result
        #return [f'\n{"#" * level} {new_id} {self.clean_value(section_entry.data, empty_value_fill_char)}']

    def _convert_section_normal_entry_to_markdown(self, section_entry:BaseSectionEntry, with_id:bool=False, empty_value_fill_char:str="-")->List[str]:
        assert section_entry.data
        assert isinstance(section_entry.data, str)
        result:List[str]=[]
        s_new_id:str=""
        if with_id:
            # result.append("")
            new_id: str = self.markdown_id_generator.new_id()
            s_new_id=f"<!-- ID: {new_id} -->"
            self.markdown_id_generator.add_id_mapper_entry(original_id=section_entry.id, new_id=new_id, md_section_type=TToMarkdownSectionType.MARKDOWN_NORMAL, section_entry=section_entry)
            # result.append(s_new_id)
        result.append(self.clean_value(section_entry.data, empty_value_fill_char)+s_new_id)
        #txt:str=f"{section_entry.id+' ' if with_id else ' '}{self.clean_value(section_entry.data, empty_value_fill_char)}"
        if s_new_id: result.append("")
        return result

    def to_markdown(self, section_entry_list:List[BaseSectionEntry], hash_count:int=0, with_id:Optional[Union[bool,List[SectionType]]]=False, empty_value_fill_char:str= "-", table_max_row_count:int=-1, max_line_count:int=-1, image_placeholder:str= "[Image PlaceHolder]")->List[str]:
        """
        把段列表转换成markdown
        1. with_id开启后为了便于大模型理解，通过self.markdown_id_generator将以uuid表示的section_entry.id转换成了简化理解的id_xxxx格式，如果需要原始的section_entry.id可以访问self.markdown_id_generator来转换回uuid格式的section_entry.id
        """
        heading_with_id: bool=False
        normal_with_id: bool=False
        if isinstance(with_id, bool):
            heading_with_id = with_id
            normal_with_id = with_id
        elif isinstance(with_id, list):
            heading_with_id = SectionType.HEADING in with_id
            normal_with_id = SectionType.NORMAL in with_id

        result:List[str]=[]
        heading_id_counter_for_normal_section_entry_max_lines_mapper:Dict[str, int]={"":0}
        for section_entry in section_entry_list:
            if section_entry.type==SectionType.HEADING:
                temp_list:List[str]=self._convert_section_heading_entry_to_markdown(section_entry, hash_count, with_id=heading_with_id, empty_value_fill_char=empty_value_fill_char)
                result.extend(temp_list)
                heading_id_counter_for_normal_section_entry_max_lines_mapper[section_entry.id]=0
            elif section_entry.type==SectionType.NORMAL:
                temp_list:List[str]=self._convert_section_normal_entry_to_markdown(section_entry, with_id=normal_with_id, empty_value_fill_char=empty_value_fill_char)
                if section_entry.parent_id not in heading_id_counter_for_normal_section_entry_max_lines_mapper:
                    heading_id_counter_for_normal_section_entry_max_lines_mapper[section_entry.parent_id]=0
                if max_line_count>0 and heading_id_counter_for_normal_section_entry_max_lines_mapper[section_entry.parent_id] >= max_line_count:
                    continue # 如果同parent_id的正常文本段，如果超过max_line_count限制，就跳过
                heading_id_counter_for_normal_section_entry_max_lines_mapper[section_entry.parent_id]+=1
                result.extend(temp_list)
            elif section_entry.type==SectionType.TABLE:
                temp_list:List[str]=self._convert_section_table_entry_to_markdown(section_entry, with_id=normal_with_id, empty_value_fill_char=empty_value_fill_char, row_count=table_max_row_count)
                result.extend(temp_list)
            elif section_entry.type == SectionType.IMAGE:
                temp_list:List[str]=self._convert_section_image_entry_to_markdown(section_entry, with_id=normal_with_id, image_placeholder=image_placeholder)
                result.extend(temp_list)
            else:
                raise Exception(f"{_('发现了一个错误的类型')}[{section_entry.type}]")
        return result

    def get_to_markdown_id_mapper_list(self)->List[TToMarkdownIdMapperEntry]:
        return self.markdown_id_generator.get_mapper_list()

    def _parse_id_mapper_list_from_markdown_text(self, text:str)->List[str]:
        """
        从markdown文档中提取ID映射列表
        <!-- ID: ID_5 -->
        <!-- ID: ID_6 -->
        提取成
        ["ID_5", "ID_6"]
        """
        #result: List[str] = re.findall(r'<!--\s+ID:\s+(ID_\d+)\s+-->', text)
        result: List[str] = re.findall(r'<!--\s*ID:\s*(ID_\d+)\s*-->', text)
        return result

    def parse_id_mapper_list_from_markdown_text(self, text:str)->List[TToMarkdownIdMapperEntry]:
        """
        从markdown文档中提取ID映射列表
        <!-- ID: ID_5 -->
        <!-- ID: ID_6 -->
        提取成
        ["ID_5", "ID_6"]
        """
        markdown_id_list:List[str] = self._parse_id_mapper_list_from_markdown_text(text)
        result:List[TToMarkdownIdMapperEntry]=[o for o in self.markdown_id_generator.get_mapper_list() if o.new_id in markdown_id_list]
        return result

    @staticmethod
    def get_section_entry_list_recursive(section_entry_list:List[BaseSectionEntry], parent_id_list:List[str], include_section_type_list:List[SectionType])->List[BaseSectionEntry]:
        a_output_list:List[BaseSectionEntry] = []
        def _get_section_entry_list_recursive(a_parent_id:str)->None:
            temp_list:List[BaseSectionEntry]=[item for item in section_entry_list if item.parent_id==a_parent_id]
            for item in temp_list:
                if item.type not in include_section_type_list:
                    continue
                a_output_list.append(item)
                if item.type==SectionType.HEADING:
                    _get_section_entry_list_recursive(item.id)
        for parent_id in parent_id_list:
            _get_section_entry_list_recursive(parent_id)
        return a_output_list

    def to_table_section_entry_list_markdown(self, section_entry_list:List[BaseSectionEntry], hash_count:int, with_id:bool=False, row_count:int=-1)->List[str]:
        """
        把表格段转换成markdown
        @param section_entry:
        @param hash_count:
        @param with_id: 是否包含段id，会把id作为表格的标题
        @param row_count: 保留的行数，-1表示输出所有
        """
        result:List[str]=[]
        for section_entry in section_entry_list:
            assert section_entry.type == SectionType.TABLE, _("A non-%(typename)s type section was found when executing to_table_section_entry_list_markdown",typename = SectionType.TABLE.value)
            if with_id:
                result.append(f"{'#'*hash_count} {section_entry.id}")
            temp_list:List[str]=self._convert_section_table_entry_to_markdown(section_entry, empty_value_fill_char="-", row_count=row_count)
            result.extend(temp_list)
            result.append("")
        return result

    def parse_table_section_list(self, section_entry_list:List[BaseSectionEntry], top_n:int, with_header:bool)->List[BaseSectionEntry]:
        def _extract_top_n_row(section_entry: BaseSectionEntry, top_n: int) -> TableSectionEntry:
            """
            传入多个表格短实体，从中提取前3行
            """
            assert isinstance(section_entry, TableSectionEntry), _("_extract_top_n_row execution found that section_entry is not of type TableSectionEntry")
            result = TableSectionEntry()
            result.level = section_entry.level
            result.type = section_entry.type
            result.id = section_entry.id
            result.data = section_entry.data[:top_n]
            return result

        result:List[BaseSectionEntry]= []
        for section_entry in section_entry_list:
            if section_entry.type==SectionType.TABLE:
                if with_header:
                    temp_list=[item for item in section_entry_list if item.id==section_entry.parent_id]
                    assert not temp_list or len(temp_list)==1, _("A table was found with [%(num)s] parents, it should have 0 or 1 parent",num = len(temp_list))
                    result.extend(temp_list) #插入表格的标题段
                result.append(_extract_top_n_row(section_entry, top_n)) #插入表格段
        return result

    def to_dict_list(self, section_entry_list:List[BaseSectionEntry], include_image_section_entry:bool=False)->List[Dict[str, any]]:
        """
        把段列表转换成json
        """
        result:List[Dict[str, any]]=[]
        for section_entry in section_entry_list:
            if section_entry is None: continue
            assert section_entry.type in [SectionType.HEADING, SectionType.NORMAL, SectionType.IMAGE, SectionType.TABLE], f"{_('An error type has been found')}[{section_entry.type}]"
            temp_list:Dict[str, Any]= section_entry.to_dict()
            result.append(temp_list)
        return result

    def gen_image_context_markdown(self,image_section_entry:ImageSectionEntry, section_list:Optional[List[BaseSectionEntry]] = None) -> str:
        result:List[str]=[]
        if not section_list:
            section_list = self._section_list
        heading_section_entry = self.get_section_entry_by_id(image_section_entry.parent_id,section_list)
        assert heading_section_entry
        result.extend(self._convert_section_heading_entry_to_markdown(heading_section_entry,hash_count=-1,empty_value_fill_char=' '))
        children = self.get_children_by_heading_id(heading_section_entry.id,SectionType.NORMAL,section_list)
        for child in children:
            result.extend(self._convert_section_normal_entry_to_markdown(child,empty_value_fill_char=' '))
        return '\n'.join(result)

    def get_section_entry_by_id(self,id:str, section_list:Optional[List[BaseSectionEntry]] = None) -> Optional[BaseSectionEntry]:
        if not section_list:
            section_list = self._section_list
        t_list:List[BaseSectionEntry]=[entry for entry in section_list if entry.id == id]
        ret: BaseSectionEntry = PyStream[Optional[BaseSectionEntry]](t_list).first().or_else(None)
        return ret

    def get_children_by_heading_id(self,heading_id:str,filter_type:Optional[SectionType] = None, section_list:Optional[List[BaseSectionEntry]] = None) -> List[BaseSectionEntry]:
        if not section_list:
            section_list = self._section_list
        children:List[BaseSectionEntry]=[]
        for entry in section_list:
            if entry.parent_id == heading_id:
                if filter_type:
                    if entry.type == filter_type:
                        children.append(entry)
                else:
                    children.append(entry)
        return children

    def write_markdown_file(self, file_name:str)->int:
        assert self._section_list
        temp_list:List[str]=self.to_markdown(self._section_list)
        with open(file_name, 'w', encoding="utf-8") as f:
            text:str="\n".join(temp_list)
            f.write(text)
        return len(text)

    def write_json_file(self, file_name:str)->int:
        assert self._section_list
        temp_list:List[Dict[str, any]]=self.to_dict_list(self._section_list)
        text: str = json.dumps(temp_list, ensure_ascii=False, indent=4)
        with open(file_name, 'w', encoding="utf-8") as f:
            f.write(text)
        return len(text)

    @staticmethod
    def load_from_dict(section_list:List[Dict[str, Any]])->List[BaseSectionEntry]:
        result:List[BaseSectionEntry] = []
        for item in section_list:
            if not item: continue
            a_type:SectionType=SectionType(item['type'])
            assert a_type, _("Failed to convert [%(type)s] to the corresponding SectionType",type = item['type'])

            if a_type==SectionType.HEADING:
                entry:HeadingSectionEntry=HeadingSectionEntry.from_dict(item)
            elif a_type==SectionType.TABLE:
                entry: TableSectionEntry = TableSectionEntry.from_dict(item)
            elif a_type==SectionType.NORMAL:
                entry: NormalSectionEntry = NormalSectionEntry.from_dict(item)
            elif a_type==SectionType.IMAGE:
                entry:ImageSectionEntry=ImageSectionEntry.from_dict(item)
            else:
                assert False, _("This code will never execute!")
            required_object(entry).verify()
            result.append(entry)
        return result

    def find_parent_section_entry(self, section_entry_list:List[BaseSectionEntry], section_entry_or_id:Union[str, BaseSectionEntry])->PyOptional[BaseSectionEntry]:
        """
        传入一个section_entry，检索其父BaseSectionEntry对象
        """
        if isinstance(section_entry_or_id, str):
            section_entry=PyStream[Optional[BaseSectionEntry]](section_entry_list).filter(lambda o: o.id == section_entry_or_id).first().or_else(None)
        elif isinstance(section_entry_or_id, BaseSectionEntry):
            section_entry=section_entry_or_id
        else:
            raise Exception(f"传入的section_entry_or_id必须是str/BaseSectionEntry之一")
        if section_entry is None:
            return PyOptional[BaseSectionEntry]()
        ret_section_entry_list: List[BaseSectionEntry] = [o for o in section_entry_list if o.id==section_entry.parent_id and o.type == SectionType.HEADING]
        return PyStream[BaseSectionEntry](ret_section_entry_list).first()

    def recursive_parent_heading_section_entry_list(self, section_entry: BaseSectionEntry, section_entry_list: List[BaseSectionEntry] = None) -> List[HeadingSectionEntry]:
        """
        递归获取父段实体列表，从下向上找所有HeadingSectionEntry
        """
        if not section_entry.parent_id:
            return []
        if section_entry_list is None:
            section_entry_list = self._section_list
        if not section_entry_list:
            return []
        result: List[HeadingSectionEntry] = []
        current: Optional[BaseSectionEntry] = section_entry
        while current and current.parent_id:
            parent = self.find_parent_section_entry(section_entry_list, current.id)
            if parent.is_present():
                parent_entry:BaseSectionEntry = parent.get()
                if parent_entry and parent_entry.type == SectionType.HEADING:
                    parent_heading: HeadingSectionEntry = parent_entry #type: ignore
                    result.append(parent_heading)
                    current = parent_heading
                else:
                    break
            else:
                break
        result.reverse()
        return result

    def recursive_children_section_entry_list(self, section_entry_list:List[BaseSectionEntry], root_id_list:Union[List[str], str])->List[BaseSectionEntry]:
        """
        从 section_entry_list 中递归查找指定 id 的所有子节点，保留原顺序。
        :param section_entry_list: 树状结构的 BaseSectionEntry 列表
        :param id: 指定的节点 id
        :return: 指定节点及其子节点的列表
        """
        out_list:List[BaseSectionEntry]=[]
        if isinstance(root_id_list, str):
            root_id_list=[root_id_list]
        def recursive_search_children(parent_id_list: List[str], out_list:List[BaseSectionEntry]):
            def _set_v(o: BaseSectionEntry):
                if o not in out_list:
                    out_list.append(o)

            for section_entry in [o for o in section_entry_list if o.id in parent_id_list]:
                _set_v(section_entry)

            children = [entry for entry in section_entry_list if entry.parent_id in parent_id_list]
            for child in children:
                recursive_search_children([child.id], out_list)
        recursive_search_children(root_id_list, out_list)
        return out_list

    def split_table_by_separate_rows(self, table_section_entry: TableSectionEntry)->List[TableSectionEntry]:
        """
        根据孤立的行拆分表格
        孤立行：只有首列有内容，其余列都是-的行
        处理逻辑
        1. 按照孤立行拆成多个表格并赋名（子表格的名字就是孤立行首列的值）
        2. 清理掉没有数据的子表格
        3. 首个无名的子表格要赋予原始表格的名字
        4. 返回子表格列表
        """
        def is_separate_row(row:List[TableCellEntry])->bool:
            ret:bool=len(row)>1 and row[0].value and all(cell.value=='-' or not cell.value for cell in row[1:])
            return ret
        def _create_empty_table_section_entry()->TableSectionEntry:
            ret=TableSectionEntry(SectionType.TABLE)
            ret.data=[]
            return ret
        ret_list:List[TableSectionEntry]=[_create_empty_table_section_entry()]
        row: List[TableCellEntry]
        for row in table_section_entry.data:
            is_sep:bool=is_separate_row(row)
            if is_sep:
                ret_list.append(_create_empty_table_section_entry())
                ret_list[-1].name=row[0].value
                continue
            ret_list[-1].data.append(row)

        for i in range(len(ret_list)-1, -1, -1):
            item=ret_list[i]
            if not item.data: del ret_list[i]

        if not ret_list:
            return ret_list
        if not ret_list[0].name:
            ret_list[0].name=table_section_entry.name
        return ret_list

    def table_set_group_name(self, group_name: str, table_section_entry: TableSectionEntry)->List[TableSectionEntry]:
        """
        多个符合条件的界面元素表格
        表格标题为正文字段非标题字段
        """
        def _create_empty_table_section_entry()->TableSectionEntry:
            ret=TableSectionEntry(SectionType.TABLE)
            ret.data=[]
            return ret

        ret_list:List[TableSectionEntry]=[_create_empty_table_section_entry()]
        row: List[TableCellEntry]
        for row in table_section_entry.data:
            ret_list[0].data.append(row)

        if not ret_list:
            return ret_list
        if not ret_list[0].name:
            ret_list[0].name= group_name
        return ret_list
