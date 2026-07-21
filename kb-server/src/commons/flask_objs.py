import json
import os
from flask import Flask
import asyncio
from flask_restx import Api
# 抓取未被 Gevent 污染的原生底层线程模块
from gevent.monkey import get_original

OriginalThread = get_original('threading', 'Thread')

__app = None
_global_loop = None
_loop_pid = None

def _run_native_loop(loop: asyncio.AbstractEventLoop):
    """在这个纯净的原生物理 OS 线程中，运行属于它自己的事件循环"""
    asyncio.set_event_loop(loop)
    loop.run_forever()

def get_global_loop() -> asyncio.AbstractEventLoop:
    """
    生产级：带 PID 校验的单例事件循环获取器。
    确保每个 Gunicorn Worker 进程都有一个真正的原生后台物理线程。
    """
    from commons import logs
    global _global_loop, _loop_pid
    current_pid = os.getpid()

    # 懒加载 & 防 Fork 死锁机制
    if _global_loop is None or _loop_pid != current_pid:
        logs.debug(f"[埋点] get_global_loop 创建新loop: pid={current_pid}, old_pid={_loop_pid}, old_loop={_global_loop is not None}")
        _global_loop = asyncio.new_event_loop()

        # 绝对不能用 gevent.spawn！必须用原生物理线程
        t = OriginalThread(target=_run_native_loop, args=(_global_loop,), daemon=True)
        t.start()

        _loop_pid = current_pid
        logs.debug(f"[埋点] get_global_loop 创建完成: pid={current_pid}, thread_ident={t.ident}")
    return _global_loop

def get_app():
    global __app
    if __app is None:
        def gevent_ensure_sync(func):
            """拦截 Flask 3.x 默认的 asgiref 转换，改用安全的跨线程通信"""
            if not asyncio.iscoroutinefunction(func):
                return func

            def inner(*args, **kwargs):
                g_loop = get_global_loop()
                future = asyncio.run_coroutine_threadsafe(func(*args, **kwargs), g_loop)

                import time
                from gevent import sleep as gevent_sleep
                start_time = time.time()
                # 避免直接 future.result() 造成锁冲突，采用 gevent 友好的轮询
                while not future.done():
                    if time.time() - start_time > 15.0:
                        future.cancel()
                        raise RuntimeError("Async route timeout")
                    gevent_sleep(0.01)
                return future.result()

            return inner

        __app = Flask(__name__)
        __app.ensure_sync = gevent_ensure_sync
    return __app

class ServerApi(Api):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # 强制 RESTX 使用 Flask 的 JSON provider
        self.representations = {
            'application/json': self.output_json
        }

    def output_json(self, data, code, headers=None):
        """
        覆盖掉默认的json处理，修复返回中文变unicode的问题
        """
        # 注意：ensure_ascii=False 是正确的，能有效避免中文被转码
        dumped = json.dumps(data, ensure_ascii=False)
        resp = get_app().response_class(dumped, code, headers)
        return resp
