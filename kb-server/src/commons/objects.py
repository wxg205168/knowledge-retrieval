import importlib
import uuid
import inspect
import copy
from typing import Union, Dict, Set, Any, TypeVar, List, Type, Generic, Optional
from flask_babel import gettext as _
try:
    from mongoengine.context_managers import no_dereference
except ImportError:
    # KB 项目不依赖 mongoengine；no_dereference 仅在 is_mongo 分支使用，
    # 而 KB 对象均为普通 python/dataclass/pydantic，恒走 _no_op_context 分支，
    # 故此处给一个等价的无副作用上下文管理器兜底。
    from contextlib import contextmanager

    @contextmanager
    def no_dereference(_cls=None):
        yield

T = TypeVar('T')

def create_instance_by_class_name(module_name: str, class_name: str, *args, **kwargs):
    """
    根据类名字符串动态实例化一个类
    :param module_name: 模块名字符串
    :param class_name: 类名字符串
    :param args: 构造函数的位置参数
    :param kwargs: 构造函数的关键字参数
    :return: 类的实例
    """
    # 导入模块
    module = importlib.import_module(module_name)
    # 获取类
    cls = getattr(module, class_name)
    # 实例化类
    instance = cls(*args, **kwargs)
    return instance

def uuid_key() -> str:
    return str(uuid.uuid4()).replace("-", "")

def short_uuid_key() -> str:
    """
    生成22位短uuid
    """
    original_uuid = uuid.uuid4().int
    base62_chars = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"

    def to_base62(num):
        if num == 0:
            return base62_chars[0]
        base62 = []
        while num:
            num, rem = divmod(num, 62)
            base62.append(base62_chars[rem])
        return ''.join(reversed(base62))

    short_uuid = to_base62(original_uuid)
    return short_uuid

def get_value(item: Union[object, Dict], prop_name: str, default: Any = None) -> Any:
    try:
        # 如果是字典，安全地获取键
        if isinstance(item, dict):
            return item.get(prop_name, default)
        # 如果是对象，确保属性存在且可以安全访问
        if hasattr(item, prop_name):
            return getattr(item, prop_name)
        return default
    except (TypeError, AttributeError, KeyError):
        assert False, _("The item parameter type [%(type_name)s] passed during get_value is not of type dict or BaseMessage", type_name=type(item))

def required_object(obj: T, assert_message: str = "the object passed in cannot be empty") -> T:
    assert obj is not None, assert_message
    return obj

def get_parent_classes(cls, include_current_cls: bool = False) -> List[Type]:
    """
    获取指定类的所有父类名称（包括自身），按继承层级顺序返回。
    """
    # 使用 inspect.getmro() 获取类的继承结构
    mro = inspect.getmro(cls)
    # 第一个是自身，最后一个通常是 object
    result: List[Type] = [base for base in mro[1:] if base is not object]
    result.reverse()
    if include_current_cls and mro not in result:
        result.append(mro[0])
    return result


class _no_op_context:
    def __enter__(self): return self

    def __exit__(self, exc_type, exc_val, exc_tb): pass


class _ObjectCopier:
    def __init__(self, max_level: int = 5):
        self.max_level = max_level
        self.immutable_types = (int, float, str, bool, tuple, bytes, type(None))

    def copy(self, obj: Any, current_level: int = 1) -> Any:
        if isinstance(obj, self.immutable_types):
            return obj

        if current_level >= self.max_level:
            try:
                return copy.copy(obj)
            except Exception:
                return obj

        try:
            # 针对 MongoEngine 对象的深拷贝保护
            is_mongo = hasattr(obj, '_fields') or hasattr(obj, '_data')
            with no_dereference(obj.__class__) if is_mongo else _no_op_context():
                return copy.deepcopy(obj)
        except Exception:
            return copy.copy(obj)

class PropertiesUtils(Generic[T]):
    """
    属性处理工具
    1. 支持@dataclass定义的对象，普通的python类创建的对象，mongoengine Document EmbeddedDocument, pydantic 的BaseModel衍生类
    2. 支持源对象到目标对象的属性合并
    """
    _ATTR_CACHE = {}

    def __init__(self, skip_attrs: Optional[List[str]] = None, max_level: int = 3):
        self.skip_attrs = set(skip_attrs) if skip_attrs else set()
        self.max_level = max_level
        self._copier = _ObjectCopier(max_level=max_level)

    def merge_properties(self, source: T, target: T, _current_level: int = 1) -> T:
        if type(source) is not type(target):
            raise TypeError(f"Type mismatch: {type(source)} != {type(target)}")

        if _current_level > self.max_level:
            return self._copier.copy(source, _current_level)

        # 确定是否需要 MongoEngine 的脱敏环境
        is_mongo = hasattr(source, '_fields') or hasattr(source, '_data')
        context = no_dereference(source.__class__) if is_mongo else _no_op_context()

        with context:
            source_attrs = self._get_cached_attributes(source)
            # 只有最外层需要生成新对象，内层由具体合并函数负责
            result = copy.copy(target) if _current_level == 1 else target

            for attr_name in source_attrs:
                if attr_name.startswith('_') or attr_name in self.skip_attrs:
                    continue

                source_val = self._get_safe_value(source, attr_name)
                if source_val is None:
                    continue

                if not hasattr(target, attr_name):
                    setattr(result, attr_name, self._copier.copy(source_val, _current_level + 1))
                    continue

                target_val = self._get_safe_value(target, attr_name)
                merged_val = self._merge_values(source_val, target_val, _current_level + 1)

                try:
                    setattr(result, attr_name, merged_val)
                except Exception:
                    pass

            return result

    def _get_safe_value(self, obj: Any, attr_name: str) -> Any:
        try:
            if hasattr(obj, '_data') and attr_name in obj._data:
                return obj._data[attr_name]
            return getattr(obj, attr_name, None)
        except Exception:
            return None

    def _get_cached_attributes(self, obj: Any) -> set:
        cls = type(obj)
        if cls not in self._ATTR_CACHE:
            attrs = set()
            if hasattr(obj, '_fields'):
                attrs.update(obj._fields.keys())
            if hasattr(obj, '__dataclass_fields__'):
                attrs.update(obj.__dataclass_fields__.keys())
            # 兼容 Pydantic v1/v2
            pydantic_fields = getattr(obj, 'model_fields', getattr(obj, '__fields__', {}))
            if pydantic_fields:
                attrs.update(pydantic_fields.keys())
            if hasattr(obj, '__dict__'):
                attrs.update(obj.__dict__.keys())
            for base in cls.__mro__:
                if '__annotations__' in base.__dict__:
                    attrs.update(base.__annotations__.keys())
            self._ATTR_CACHE[cls] = attrs
        return self._ATTR_CACHE[cls]

    def _merge_values(self, source_val: Any, target_val: Any, current_level: int) -> Any:
        if current_level > self.max_level:
            return self._copier.copy(source_val, current_level)

        if source_val is None: return self._copier.copy(target_val, current_level)
        if target_val is None: return self._copier.copy(source_val, current_level)

        if type(source_val) is not type(target_val):
            # 容器类型特殊处理（如 BaseList vs list）
            if not (isinstance(source_val, (list, dict, set)) and isinstance(target_val, (list, dict, set))):
                return self._copier.copy(source_val, current_level)

        if isinstance(source_val, list):
            return self._merge_lists(source_val, target_val, current_level)
        if isinstance(source_val, dict):
            return self._merge_dicts(source_val, target_val, current_level)
        if isinstance(source_val, set):
            # 修复点：确保返回的是合并后的新副本，不影响原对象
            return self._copier.copy(target_val | source_val, current_level)

        if self._is_custom_object(source_val):
            return self.merge_properties(source_val, target_val, current_level)

        return self._copier.copy(source_val, current_level)

    def _merge_lists(self, source_list: list, target_list: list, current_level: int) -> list:
        # 复制 target_list 基础
        merged = list(target_list)

        def get_comparable(item):
            try:
                if hasattr(item, 'id'): return str(item.id)
                # 针对 DBRef 对象
                if hasattr(item, 'collection') and hasattr(item, 'id'):
                    return f"{item.collection}_{item.id}"
                hash(item)
                return item
            except TypeError:
                return repr(item)

        seen = {get_comparable(i) for i in merged}
        for item in source_list:
            comp = get_comparable(item)
            if comp not in seen:
                merged.append(self._copier.copy(item, current_level))
        return merged

    def _merge_dicts(self, source_dict: dict, target_dict: dict, current_level: int) -> dict:
        # 浅拷贝字典基础
        res = target_dict.copy()
        for k, v in source_dict.items():
            if k in res:
                res[k] = self._merge_values(v, res[k], current_level)
            else:
                res[k] = self._copier.copy(v, current_level)
        return res

    def _is_custom_object(self, obj: Any) -> bool:
        # 排除常见内置类型，剩余的视为需要递归合并的自定义对象
        return not isinstance(obj, (str, int, float, bool, list, dict, set, tuple, bytes, type(None)))