from abc import abstractmethod, ABC
from io import BytesIO
from typing import Any, Union, Generic, TypeVar, Set
from commons.documents import TParseImageEntryFunc
from services import TFileTypeEnum

class AbstractFileStorageAdapter(ABC):
    """
    抽象的适配器
    """
    _parse_image_func: TParseImageEntryFunc = None
    @property
    def parse_image_func(self)->TParseImageEntryFunc:
        return self._parse_image_func

    @parse_image_func.setter
    def parse_image_func(self, val:TParseImageEntryFunc):
        self._parse_image_func=val

    @property
    @abstractmethod
    def file_types(self)->Set[TFileTypeEnum]:
        """
        返回此adapter支持的文件类型，即输入文件类型
        """
        pass

    @property
    @abstractmethod
    def content_type(self)->str:
        """
        转换后的内容类型，即输出类型
        """
        pass

    @abstractmethod
    def parse_stream(self, stream:Union[bytes, BytesIO])->Any:
        pass

def create_file_storage_adapter(file_type:str):
    """
    根据文件类型创建适配器
    :param file_type: 文件类型
    :return: 适配器实例
    """
    if file_type.lower() == TFileTypeEnum.DOCX.value:
        from .docx_adapter import DocxFileStorageAdapter
        return DocxFileStorageAdapter()
    else:
        raise ValueError(f"Unsupported file type: {file_type}")