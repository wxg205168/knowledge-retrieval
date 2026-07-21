import asyncio
import functools
from os import path
import json
import logging
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from logging import LogRecord, Logger
from logging.handlers import TimedRotatingFileHandler
from os import makedirs
from os.path import dirname, exists
from sys import exc_info
from typing import Union, List, Optional
from flask import Flask
from commons import threads
from commons.optionals import PyOptional


def _caller_logger():
    """
    获取调用方模块的 logger，而非固定用 current_app.logger。
    frame 0: _caller_logger 自身
    frame 1: info/debug/warn/error/exception
    frame 2: 真正的调用方模块
    """
    caller_frame = sys._getframe(2)
    module_name = caller_frame.f_globals.get('__name__', 'root')
    return logging.getLogger(module_name)

class _Formatter(logging.Formatter):
    """
    格式化输出，增加 orgid 和 userid
    """
    def __init__(self, fmt=None, datefmt=None, style="%", validate=True, *, defaults=None):
        from commons.flask_objs import get_app
        super().__init__(fmt, datefmt, style, validate, defaults=defaults)
        self.app: Flask = get_app()

    def format(self, record: LogRecord) -> str:
        ret_list:List[str]=[]
        ret: str = super().format(record)
        if threads.contains("log_id"):
            ret_list.append(f'[{threads.get_attr("log_id")}]')
        if threads.contains("request_id"):
            ret_list.append(f'{threads.get_attr("request_id")}')
        if threads.contains("session_id"):
            ret_list.append(f'[{threads.get_attr("session_id")}]')
        ret_list.append(ret)
        ret = "".join(ret_list)
        return ret


def toStr(msg: Union[None, str, bytearray, int, dict, list]) -> str:
    """
    把各种数据类型转成格式友好的字符串
    :param msg:
    :return:
    """
    if isinstance(msg, (dict, list)):
        return json.dumps(msg, ensure_ascii=False)
    else:
        return msg

def set_extra(prop_name:str, prop_val:str):
    threads.set_attr(prop_name, prop_val)
    # app=get_app()
    # gg=app.app_context().g
    # setattr(gg, prop_name, prop_val)
    # # setattr(g, prop_name, prop_val)
    print(1)

def debug(msg: Union[str, bytearray, int, dict, list]):
    _caller_logger().debug(toStr(msg))


def warn(msg: Union[str, bytearray, int, dict, list]):
    _caller_logger().warning(toStr(msg))


def info(msg: Union[str, bytearray, int, dict, list]):
    _caller_logger().info(toStr(msg))


def print_error_stacks():
    exec_info = exc_info()
    for t in exec_info:
        print(t)

def error(msg: Union[str, bytearray, int, dict, list], e: BaseException = None):
    """
    错误日志(兼容老版本日志模式)
    :param msg:
    :param Exception:
    :param e:
    :return:
    """
    _logger = _caller_logger()
    if e is None:
        _logger.error(toStr(msg))
    elif isinstance(e, BaseException):
        _logger.exception(toStr(msg), exc_info=e)
    else:
        _logger.exception(toStr(msg), exc_info=exc_info())


def exception(msg: Union[str, bytearray, int, dict, list] = "", e: BaseException = None):
    """
    记录异常堆栈信息
    :param msg:
    :param e:
    :return:
    """
    _logger = _caller_logger()
    exec_info = e if e is not None else exc_info()
    _logger.exception(toStr(msg), exc_info=exec_info)


_async_log_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="async-log")

async def async_logger_info(logger: Logger, msg: str, extra: Optional[dict] = None):
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(
        _async_log_executor,
        functools.partial(logger.info, toStr(msg), extra=extra)
    )

async def async_logger_exception(logger: Logger, msg: str, exc_info=None, extra: Optional[dict] = None):
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(
        _async_log_executor,
        functools.partial(logger.exception, toStr(msg), exc_info=exc_info, extra=extra)
    )


def __getLevelCode(level: str) -> int:
    """
    将级别字符串转成 logging 可以识别的整型常量
    :param level:
    :return:
    """
    if level == "DEBUG":
        return logging.DEBUG
    elif level == "WARN" or level == "WARNING":
        return logging.WARN
    elif level == "ERROR":
        return logging.ERROR
    elif level == "INFO":
        return logging.INFO
    elif level == "FATAL":  # CRITICAL 作为关注提醒保留字，直接定义 CRITICAL
        return logging.CRITICAL
    else:
        return 0

def initialize(settings: dict = None, log_name:str= "default.log", **kwargs):
    """
    初始化 logger，使用之前一定要先初始化，全局只要初始化一次就可以
    :return:
    配置例子
    "logger": { # 日志
        "level": "WARN",
        "default-logger-fmt": "[%(name)s][%(levelname)s]%(process)d/%(thread)d/%(asctime)s:%(message)s",
        "log-dir": "/tmp/memfs/log/",
        "logger-levels": {
            'seleniumwire.proxy.handler': "WARN",
            'selenium.webdriver.remote.remote_connection': "WARN",
            'urllib3.connectionpool': "WARN",
        },
    },
    """
    if not settings:
        t: str = 'WARN'
        defaultLogFmt: str = "[%(name)s][%(levelname)s]%(process)d/%(thread)d/%(asctime)s:%(message)s"
        fileFmt: str = "/tmp/log/default.log"
        levels = {}
    else:
        assert "logger" in settings
        assert "level" in settings["logger"]
        assert "default-logger-fmt" in settings["logger"]
        assert "log-dir" in settings["logger"]
        assert "logger-levels" in settings["logger"]
        t: str = settings["logger"]["level"]
        defaultLogFmt: str = settings["logger"]["default-logger-fmt"]
        log_dir: str = settings["logger"]["log-dir"]
        fileFmt:str=  path.join(log_dir, path.basename(log_name))
        levels = settings["logger"].get("logger-levels", {})

    file: str = fileFmt
    folder: str = dirname(file)
    makedirs(folder, exist_ok=True)
    fmt=_Formatter(fmt=defaultLogFmt)
    rootFileHandler: TimedRotatingFileHandler = TimedRotatingFileHandler(file, when="MIDNIGHT", interval=1, backupCount=15, encoding="utf-8")
    rootFileHandler.setFormatter(fmt)

    rootConsoleHandle = logging.StreamHandler()
    rootConsoleHandle.setFormatter(fmt)

    logging.root.setLevel(__getLevelCode(t))
    logging.root.handlers.clear()
    logging.root.addHandler(rootConsoleHandle)
    logging.root.addHandler(rootFileHandler)

    for clazz in levels:
        level = levels[clazz]
        logging.getLogger(clazz).setLevel(__getLevelCode(level))

    # initialize_flask_logger(kwargs.current_app], settings)
    def __bind_logger_handers_and_levels(_app):
        level: str = settings["logger"]["level"]
        # current_app.logger.handlers = logging.root.handlers
        _app.logger.handlers = [rootConsoleHandle, rootFileHandler]
        _app.logger.setLevel(__getLevelCode(level))

    PyOptional.of_nullable(kwargs["current_app"] if "current_app" in kwargs and kwargs["current_app"] else None).if_present(__bind_logger_handers_and_levels)
    # assert "current_app" in kwargs,  _("Not in the Flask context, unable to initialize logger")
    # level: str = settings["logger"]["level"]
    # # current_app.logger.handlers = logging.root.handlers
    # kwargs["current_app"].logger.handlers = [rootConsoleHandle, rootFileHandler]
    # kwargs["current_app"].logger.setLevel(__getLevelCode(level))


# ================= 测试 =================
if __name__ == "__main__":
    import sys as _sys
    # 测试环境：直接配置 root logger，避免 initialize() 中 logging.root= 替换带来的问题
    _FMT = "[%(name)s][%(levelname)s]%(asctime)s:%(message)s"
    _console = logging.StreamHandler(_sys.stdout)
    _console.setFormatter(_Formatter(fmt=_FMT))
    logging.root.setLevel(logging.DEBUG)
    logging.root.handlers.clear()
    logging.root.addHandler(_console)

    def _p(*args, **kwargs):
        print(*args, **kwargs, flush=True)

    _p("=== 测试1: 直接从当前模块调用（期望 name=__main__）===")
    debug("debug from __main__")
    info("info from __main__")
    warn("warn from __main__")
    error("error from __main__")
    error("error with exception from __main__", Exception("test error"))
    exception("exception from __main__")

    _p()
    _p("=== 测试2: 从嵌套函数调用（期望 name=__main__）===")
    def nested():
        info("info from nested function (same module)")
    nested()

    _p()
    _p("=== 测试3: 从lambda调用（期望 name=__main__）===")
    def lambda_wrapper():
        fn = lambda: info("info from lambda (inside function)")
        fn()
    lambda_wrapper()

    _p()
    _p("=== 测试4: 模拟其他模块 exec（期望 name=my_test_module）===")
    exec("from commons.logs import info, debug, warn, error, exception; info('info from my_test_module'); debug('debug from my_test_module')",
         {"__name__": "my_test_module", "Exception": Exception})
    exec("error('error from my_test_module'); error('error with exc from my_test_module', Exception('test'))",
         {"__name__": "my_test_module", "error": error, "Exception": Exception})

    _p()
    _p("=== 测试5: 多层调用链（期望 name=__main__）===")
    def level3():
        info("info from level3")
    def level2():
        level3()
    def level1():
        level2()
    level1()

    _p()
    _p("=== 测试6: 深埋lambda多层链（期望 name=__main__）===")
    def deep_lambda():
        def inner():
            fn = lambda: info("info from deep lambda (level3)")
            fn()
        inner()
    deep_lambda()

    _p()
    _p("done")