"""
gunicorn 入口。

历史背景:曾因 pymilvus(gRPC 客户端)在 gevent worker 下阻塞,需先
`grpc.experimental.gevent.init_gevent()` 再 `gevent.monkey.patch_all()`。
Phase 5 去 Milvus 后已无 gRPC 客户端,grpc init 不再需要;保留 gevent
monkey.patch_all 以让 gunicorn gevent worker 下的 ES / Redis / HTTP 调用
走协程并发(顺序仍要求在所有其它导入之前完成 patch)。
"""
import sys

if sys.gettrace() is None:  # 调试器在跑时跳过,避免 patch 掉调试钩子
    from gevent import monkey
    monkey.patch_all()

from src.app import application  # noqa: E402

# gunicorn 找的是 `application`
app = application