"""
文档实体
"""
import base64
from abc import abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Union, List, Dict, Any, Optional, Callable
from PIL import Image
from io import BytesIO
from commons.search_mgr import FilterSectionEntry

class SectionType(Enum):
    HEADING="HEADING"
    NORMAL="NORMAL"
    TABLE="TABLE"
    IMAGE="IMAGE"


@dataclass(order=True)
class TableCellEntry:
    name:str
    value:Union[str, int]

    def to_dict(self)->Dict[str, int]:
        return {
            "n":self.name,
            "v":self.value
        }

    @abstractmethod
    def to_markdown_list(self) -> List[str]:
        pass

    @abstractmethod
    def to_dict_list(self) -> Dict[str, Union[str, int, List[Dict[str, Union[str, int]]]]]:
        pass


@dataclass(order=True)
class BaseSectionEntry:
    """
    文档片段
    """
    type:Optional[SectionType]=None
    level:int=0   #除了标题，这个层级都是0
    id:str=""     #对应的ID
    data : Union[str, List[List[TableCellEntry]], Dict]=None
    parent_id: str = ""  #父标题段的ID，一级标题是没有parent_id的
    tag: str = ""

    def verify(self):
        pass

    def to_dict(self)-> dict[Any, Any]:
        raise Exception("需要子类实现功能")

    def make_the_text_stand_out(self, text:str, focus_cb:Callable[[str], str])->'BaseSectionEntry':
        """
        让本段实体data属性中的匹配text的文字用focus_cb回调更醒目
        """
        return self

    def merge_from_section_entry(self, a_section_entry:"BaseSectionEntry")->'BaseSectionEntry':
        """
        把a_section_entry合并到当前段，要求两个段实体类型必须一致
        """
        return self

@dataclass(order=True)
class ColoredTextEntry:
    """
    有色字实体
    """
    section_entry:BaseSectionEntry # 包含有色字的文档片段
    colored_text:str # 包含有色字的文档内容
    font_color:str="" # 字体颜色
    theme_color:str="" # 主题颜色
    highlight_color:str="" # 高亮颜色
    shading_fill:str="" # 底色填充
    strike:bool=False # 单删除线
    double_strike:bool=False # 双删除线

@dataclass(order=True)
class HeadingSectionEntry(BaseSectionEntry):
    """
    标题片段
    """
    def __post_init__(self):
        self.type=SectionType.HEADING

    def verify(self):
        assert self.type==SectionType.HEADING
        assert self.level>0, ""

    @staticmethod
    def from_dict(item: Dict[str, Any]):
        assert "id" in item
        assert "level" in item
        assert "parent_id" in item
        assert "data" in item
        result: HeadingSectionEntry = HeadingSectionEntry()
        result.data = item['data']
        result.id = item['id']
        result.level = item['level']
        result.parent_id = item['parent_id']
        return result

    def to_dict(self) -> dict[Any, Any]:
        assert isinstance(self, HeadingSectionEntry)
        self.verify()
        assert isinstance(self.data, str)
        return {
            "id": self.id,
            "type": self.type.value,
            "level": self.level,
            "data": self.data,
            "parent_id": self.parent_id
        }

    def convert_2_filter_section_entry(self) -> FilterSectionEntry:
        """
        转成FilterSectionEntry
        """
        return FilterSectionEntry(self.id, self.data, self.parent_id, self.level)

    def convert_filter_section_entry_2_heading_section_entry(self):
        """
        FilterSectionEntry转成HeadingSectionEntry
        """
        return HeadingSectionEntry(type=SectionType.HEADING, level=self.level, id=self.id, data=self.data, parent_id=self.parent_id)

    def make_the_text_stand_out(self, text:str, focus_cb:Callable[[str], str])->BaseSectionEntry:
        """
        让本段实体data属性中的匹配text的文字用focus_cb回调更醒目
        """
        if not text or not self.data or not isinstance(self.data, str):
            return self
        if text in self.data:
            self.data = self.data.replace(text, focus_cb(text))
        return self

    def merge_from_section_entry(self, a_section_entry:"BaseSectionEntry")->'BaseSectionEntry':
        """
        把a_section_entry合并到当前段，要求两个段实体类型必须一致
        """
        assert isinstance(a_section_entry, HeadingSectionEntry), f"合并时类型必须一致，当前类型为{self.__class__.__name__}，入参类型为{a_section_entry.__class__.__name__}"
        assert isinstance(self.data, str) and isinstance(a_section_entry.data, str)
        if a_section_entry.data:
            self.data = f"{self.data}\n{a_section_entry.data}" if self.data else a_section_entry.data
        return self

@dataclass(order=True)
class NormalSectionEntry(BaseSectionEntry):
    """
    普通文本片段
    """
    def __post_init__(self):
        self.type=SectionType.NORMAL

    def verify(self):
        assert self.type==SectionType.NORMAL
        assert self.level==0

    @staticmethod
    def from_dict(item: Dict[str, Any]):
        assert isinstance(item, Dict)
        assert "id" in item
        assert "level" in item
        assert "parent_id" in item
        assert "data" in item
        result: NormalSectionEntry = NormalSectionEntry()
        result.id = item['id']
        result.level = item['level']
        result.parent_id = item['parent_id']
        result.data = item['data']
        return result

    def to_dict(self) -> dict[Any, Any]:
        assert isinstance(self, NormalSectionEntry)
        assert self.data
        assert isinstance(self.data, str)
        return {
            "id": self.id,
            "type": self.type.value,
            "level": self.level,
            "data": self.data,
            "parent_id": self.parent_id
        }

    def make_the_text_stand_out(self, text:str, focus_cb:Callable[[str], str])->BaseSectionEntry:
        """
        让本段实体data属性中的匹配text的文字用focus_cb回调更醒目
        """
        if not text or not self.data or not isinstance(self.data, str):
            return self
        if text in self.data:
            self.data = self.data.replace(text, focus_cb(text))
        return self

    def merge_from_section_entry(self, a_section_entry:"BaseSectionEntry")->'BaseSectionEntry':
        """
        把a_section_entry合并到当前段，要求两个段实体类型必须一致
        """
        assert isinstance(a_section_entry, NormalSectionEntry), f"合并时类型必须一致，当前类型为{self.__class__.__name__}，入参类型为{a_section_entry.__class__.__name__}"
        assert isinstance(self.data, str) and isinstance(a_section_entry.data, str)
        if a_section_entry.data:
            self.data = f"{self.data}\n{a_section_entry.data}" if self.data else a_section_entry.data
        return self

@dataclass(order=True)
class TableSectionEntry(BaseSectionEntry):
    """
    表格文档片段
    """
    name:str=""
    def __post_init__(self):
        self.type=SectionType.TABLE

    def verify(self):
        assert self.type==SectionType.TABLE
        assert self.level==0
        assert not self.parent_id or self.name, "表格片段必须有名字，需要通过向上查找最近的Heading来解决"
        assert self.data and isinstance(self.data, List) # type: ignore

    @staticmethod
    def from_dict(item: Dict[str, Any]):
        assert isinstance(item, Dict)
        assert "id" in item
        assert "level" in item
        assert "parent_id" in item
        assert "name" in item
        assert "data" in item
        assert 'table-columns' in item['data']
        assert 'table-rows' in item['data']
        result: TableSectionEntry = TableSectionEntry()
        result.id = item['id']
        result.level = item['level']
        result.parent_id = item['parent_id']
        result.name = item['name']
        result.data = []
        for row in item['data']['table-rows']:
            row_items: List[TableCellEntry] = []
            for i in range(len(row)):
                name: str = item['data']['table-columns'][i]
                value: str = row[i]
                cell_entry: TableCellEntry = TableCellEntry(name, value)
                row_items.append(cell_entry)
            result.data.append(row_items)
        return result

    def to_dict(self) -> dict[Any, Any]:
        """
        生成一个数据量较小的表格
        "table-columns":["header1", "header2"],
        "table-rows":[
            ["1", "2"],
            ["3", "4"]
        ]
        这种格式更自然一些
        """
        assert isinstance(self, TableSectionEntry)
        assert isinstance(self.data, List)
        if not self.data:
            return {}

        assert isinstance(self.data[0], List)
        assert isinstance(self.data[0][0], TableCellEntry)

        return {
            "id": self.id,
            "name": self.name,
            "type": self.type.value,
            "level": self.level,
            "data": {
                "table-columns":[item.name for item in self.data[0]],
                "table-rows":[[item.value for item in entry_list] for entry_list in self.data]
            },
            "parent_id":self.parent_id
        }

    def make_the_text_stand_out(self, text:str, focus_cb:Callable[[str], str])->BaseSectionEntry:
        """
        让本段实体data属性中的匹配text的文字用focus_cb回调更醒目
        """
        if not text or not self.data or not isinstance(self.data, List):
            return self
        for row in self.data:
            if not isinstance(row, List):
                continue
            for cell in row:
                if not isinstance(cell, TableCellEntry):
                    continue
                if isinstance(cell.value, str):
                    cell_value = cell.value
                else:
                    cell_value = str(cell.value)
                if text in cell_value:
                    replaced = cell_value.replace(text, focus_cb(text))
                    cell.value = replaced
        return self

    def merge_from_section_entry(self, a_section_entry:"BaseSectionEntry")->'BaseSectionEntry':
        """
        把a_section_entry合并到当前段，要求两个段实体类型必须一致
        """
        assert isinstance(a_section_entry, TableSectionEntry), f"合并时类型必须一致，当前类型为{self.__class__.__name__}，入参类型为{a_section_entry.__class__.__name__}"
        assert isinstance(self.data, List) and isinstance(a_section_entry.data, List)
        self_headers: List[str] = [cell.name for cell in self.data[0]] if self.data else []
        other_headers: List[str] = [cell.name for cell in a_section_entry.data[0]] if a_section_entry.data else []
        if self_headers == other_headers:
            for row in a_section_entry.data:
                self.data.append([TableCellEntry(cell.name, cell.value) for cell in row])
        else:
            all_headers: List[str] = list(dict.fromkeys(self_headers + other_headers))
            merged_data: List[List[TableCellEntry]] = []
            for row in self.data:
                row_map: Dict[str, Union[str, int]] = {cell.name: cell.value for cell in row}
                merged_data.append([TableCellEntry(h, row_map.get(h, "")) for h in all_headers])
            for row in a_section_entry.data:
                row_map: Dict[str, Union[str, int]] = {cell.name: cell.value for cell in row}
                merged_data.append([TableCellEntry(h, row_map.get(h, "")) for h in all_headers])
            self.data = merged_data
        return self

@dataclass(order=True)
class ImageSectionEntry(BaseSectionEntry):
    """
    普通文本片段
    """
    name:str=""
    def __post_init__(self):
        self.type=SectionType.IMAGE

    def verify(self):
        assert self.type==SectionType.IMAGE
        assert self.level==0
        assert not self.parent_id or self.name, "图片片段必须有名字，需要通过向上查找最近的Heading来解决"
        assert "content_type" in self.data, f"{self.__class__.__name__} must hav content_type property!"
        assert "b64_data" in self.data, f"{self.__class__.__name__} must hav b64_data property!"

    @property
    def ext(self) -> str:
        self.verify()
        return self.data['content_type'].split('/')[1]

    @property
    def b64_data(self) -> str:
        self.verify()
        return self.data['b64_data']

    @property
    def image_data(self)->Image:
        result:Image = Image.open(BytesIO(base64.b64decode(self.b64_data.encode('utf-8'))))
        return result

    # @image_data.setter
    # def image_data(self, value:Image):
    #     # 获取图像格式（例如 "JPEG", "PNG", "GIF" 等）
    #     image_format:str=required_object(value).format
    #     if image_format is None:
    #         raise ValueError("Unable to obtain the image format, please confirm whether the image is correct")
    #     self.data['content_type'] =F"image/{image_format.lower()}"
    #     # 将 Image 对象转换为 Base64 编码
    #     buffered = BytesIO()
    #     value.save(buffered, format=image_format)  # 使用自动检测的格式保存
    #     #paragraph_content.append(base64.b64encode(image_part.blob).decode('utf-8'))
    #     self.data['b64_data'] = base64.b64encode(buffered.getvalue()).decode("utf-8")

    @staticmethod
    def from_dict(item: Dict[str, Any]):
        assert isinstance(item, Dict)
        assert "id" in item
        assert "level" in item
        assert "parent_id" in item
        assert "name" in item
        assert "data" in item
        assert "content_type" in item['data']
        assert "b64_data" in item['data']
        result: ImageSectionEntry = ImageSectionEntry()
        result.id = item['id']
        result.level = item['level']
        result.parent_id = item['parent_id']
        result.name=item["name"]
        data: Dict[str, str] = item.get("data", {"content_type": "", "b64_data": ""})
        result.data = {
            "content_type": data.get("content_type", ""),
            "b64_data": data.get("b64_data", "")
        }
        return result

    def to_dict(self) -> dict[Any, Any]:
        """
        转换图片到dict
        """
        assert isinstance(self, ImageSectionEntry)
        assert self.data
        assert isinstance(self.data, Dict)
        assert "content_type" in self.data
        assert isinstance(self.data["content_type"], str)
        assert "b64_data" in self.data
        assert isinstance(self.data["b64_data"], str)
        return {
            "id": self.id,
            "type": self.type.value,
            "level": self.level,
            "name": self.name,
            "data": {
                "content_type": self.data["content_type"],
                "b64_data": self.data["b64_data"]
            },
            "parent_id": self.parent_id
        }

    @property
    def content_type(self)->str:
        return self.data['content_type']

TParseImageEntryFunc=Callable[[Any], Optional[str]]