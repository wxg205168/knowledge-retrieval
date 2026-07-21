import json
from dataclasses import dataclass
from typing import Union, List, Any, Dict, Set
import jsonpath as jp
from commons import logs
from flask_babel import gettext as _

@dataclass(order=True)
class DefaultConfigerInitializer:
    app: Any = None
    log_file_name: str = "default.log"

    def configerInitialize(self, settings: Dict[str, Any] = {}, log_file_name: str = None) -> None:
        logs.initialize(settings, current_app=self.app, log_name=self.log_file_name if not log_file_name else log_file_name)

    def __getstate__(self):
        result = self.__dict__.copy()
        del result['app']
        return result

    def __setstate__(self, state):
        self.__dict__.update(state)
        from commons.flask_objs import get_app
        self.app=get_app()

class Configer(dict):
    """
    配置文件类（本身就是一个 dict）
    - 单例模式：Configer() 总是返回同一个实例
    - 首次调用必须传入 settings 和 configerInitialize
    - 支持像普通 dict 一样使用，也保留了原来的 find 方法
    - 支持 pickle序列化
    """
    _instance = None
    _initialized = False

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self, settings: Dict[str, Any] = None, configerInitialize: DefaultConfigerInitializer = None, log_file_name: str = None):
        # 如果已经初始化过，直接返回（防止重复执行 __init__ 逻辑）
        if self._initialized:
            return

        # 首次初始化必须提供参数
        if settings is None or not isinstance(settings, dict) or not settings:
            raise Exception(
                _("No valid configuration information was provided during the first instantiation of Configer.")
            )

        if not configerInitialize:
            raise Exception(
                _("No initialization callback instance was provided during the first instantiation of Configer.")
            )

        # 执行初始化回调（如日志设置）
        configerInitialize.configerInitialize(settings, log_file_name)

        # 用传入的 settings 初始化自身（作为 dict）
        super().__init__(settings)

        # 标记已完成首次初始化
        self._initialized = True

    @property
    def config(self) -> 'Configer':
        if not self._initialized:
            raise Exception(_("Config has not been initialized with configuration information!"))
        return self

    def find_any(self, json_path: str) -> Union[str, float, int, object, List, Dict, None]:
        """
        根据指定 jsonpath 获取结果（返回第一个匹配或 {}）
        """
        ret = jp.jsonpath(self, json_path)
        if isinstance(ret, bool):
            return None
        return ret[0] if ret and len(ret) > 0 else {}

    def find_first_value(self, json_path: str, default: Union[str, float, int, object, bool, List, Dict, None] = None, if_list_result_only_one_element_then_return_first: bool = True) -> Union[str, float, int, object, bool, List, Dict, Set, None]:
        """
        基于 jsonpath 检索值，列表长度为1时返回首个元素
        """
        def _default_value():
            if default is None:
                logs.warn(_("Could not find configuration item based on json_path [%(json_path)s]", json_path=json_path))
            return default

        ret = self.find_any(json_path)

        if isinstance(ret, list) and len(ret) == 1 and if_list_result_only_one_element_then_return_first:
            return ret[0]

        if ret is not None and ret != {}:
            return ret

        return _default_value()

    @property
    def rootDir(self) -> str:
        assert "app_home" in self, "未设置app_home参数"
        return self.get("app_home", "")

    @property
    def app_home(self) -> str:
        assert "app_home" in self, "未设置app_home参数"
        return self.get("app_home", "")

    @app_home.setter
    def app_home(self, value: str):
        self["app_home"] = value

    # pickle 支持尝试（在 __main__ 中仍可能失败）
    def __reduce__(self):
        return (self.__class__._rebuild, (dict(self),))

    @classmethod
    def _rebuild(cls, data: dict):
        # 创建未初始化的实例（不调用 __init__）
        instance = cls.__new__(cls)
        instance._initialized = False  # 确保标记为未初始化
        instance._is_rebuilding = True  # 设置重建标记

        # 手动填充数据（此时不会触发验证）
        instance.clear()
        instance.update(data)

        # 完成重建，标记为已初始化
        instance._initialized = True
        delattr(instance, '_is_rebuilding')
        return instance


# ------------------ 测试 / 使用示例 ------------------
if __name__ == "__main__":
    import os
    from objs import app_startup
    import pickle
    from flask import Flask
    os.environ["FLASK_ENV"]="dev"
    os.environ["LOG_NAME"]="test.log"

    app:Flask
    conf:Configer
    app, conf = app_startup(lambda x: None)
    # # 模拟首次初始化
    # with open("/data/work/llm/text-2-testcase-projects/dce-agent-server/conf/config-dev.json", "r", encoding="utf-8") as f:
    #     settings = json.loads(f.read())
    #
    # initializer = DefaultConfigerInitializer()
    # conf = Configer(settings=settings, configerInitialize=initializer)

    print("第一次获取:", isinstance(conf, Configer))
    assert conf==Configer()
    print("DEBUG 值:", conf.find_any("$.DEBUG"))

    # 尝试 pickle（在 __main__ 中可能仍失败）
    try:
        t = pickle.dumps(conf)
        print("pickle 成功:", len(t), "bytes")
    except Exception as e:
        print("pickle 失败:", str(e))

    # 推荐做法：只 pickle 数据
    t_data = pickle.dumps(conf)
    print("只 pickle 数据成功，长度:", len(t_data))
    t2=pickle.loads(t_data)
    assert t2==conf
