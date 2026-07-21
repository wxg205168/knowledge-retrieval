"""
KB slim 启动入口（参照 plugin-server/src/objs/__init__.py 的 app_startup 精简）。

只做 KB 必需的事：加载 .env → 读 config-<env>.json → 初始化日志/Redis → 动态注册 api/async_tasks。
显式不连 mongo、不建 celery、不接 coze / agent_platform adapter；embedding/reranker 由 rag 内部按
$.embedding/$.reranker 自管。
"""
import importlib
import json
import os
import re
from os import path
from os.path import exists
from typing import Tuple, Callable

from dotenv import load_dotenv
from flask import Flask
from flask_babel import Babel
from flask_cors import CORS

from commons.confs import Configer, DefaultConfigerInitializer
from commons.flask_objs import get_app


def dynamic_import_modules(package_name: str):
    """导入 package_name 目录下所有非 __init__ 的 .py 模块，触发路由/runner 注册。"""
    src_dir = path.dirname(__file__)  # /app/src
    auto_import_dir = path.join(src_dir, package_name)
    py_files = [
        path.splitext(f)[0]
        for f in os.listdir(auto_import_dir)
        if f.lower().endswith(".py") and f.lower() != "__init__.py"
    ]
    for file_name in py_files:
        module_name = f"{package_name}.{file_name}"
        module = importlib.import_module(module_name)
        print(f"dynamic load {package_name}：{(module.__doc__.strip() if module.__doc__ else 'non __doc__')} {module_name}")


def app_startup(cb_func: Callable[[Flask], None] = None) -> Tuple[Flask, "Configer"]:
    app_home = path.dirname(path.dirname(__file__))  # /app
    app: Flask = get_app()
    try:
        CORS(app, resources={r"/*": {"origins": "*"}})
    except Exception as e:
        print(str(e))

    load_dotenv(path.join(app_home, ".env"))
    assert "FLASK_ENV" in os.environ, "未定义环境变量FLASK_ENV"
    env_name: str = os.environ.get("FLASK_ENV", "")
    assert env_name, "未设置FLASK_ENV环境变量的值"
    if not re.match(r"^[a-zA-Z0-9_-]+$", env_name):
        raise ValueError(f"不合法的 FLASK_ENV 格式: '{env_name}'。仅允许字母、数字、下划线或连字符。")
    conf_file = path.join(app_home, "conf", f"config-{env_name}.json")
    assert exists(conf_file), f"配置文件不存在: {conf_file}"
    with open(conf_file, "r", encoding="utf-8") as f:
        log_file_name: str = os.environ["LOG_NAME"]
        conf: Configer = Configer(json.load(f), DefaultConfigerInitializer(app, log_file_name=log_file_name))
    app.config.update(conf.config)
    conf.app_home = app_home

    if cb_func:
        cb_func(app)
    app.config["BABEL_DEFAULT_LOCALE"] = "en_US"
    app.config["BABEL_DEFAULT_TIMEZONE"] = "UTC"
    app.config["MAX_CONTENT_LENGTH"] = 64 * 1024 * 1024
    app.config["BABEL_TRANSLATION_DIRECTORIES"] = "translations"
    babel = Babel(app)  # noqa: F841

    assert os.getenv("FLASK_ENV"), "The FLASK_ENV variable is not set, the value must be one of development/production"
    app.config["RESTX_MASK_SWAGGER"] = False
    assert app.config.get("lang") in ["zh_CN", "en_US"], "Agent server language must be one of zh_CN or en_US"

    # Redis：入库票据状态 + 可选 LLM-IO 日志（KB 唯一需要的持久/缓存层）
    from commons.redis_builder import RedisBuilder, StrRedisBuilder
    RedisBuilder(conf.find_first_value("$.redis"))  # type: ignore
    StrRedisBuilder(conf.find_first_value("$.redis"))  # type: ignore

    dynamic_import_modules("api")
    dynamic_import_modules("async_tasks")

    print("done")
    return app, conf


application, conf = app_startup()