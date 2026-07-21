import asyncio

from commons import logs
from flask_babel import gettext as _

def singleton(cls):
    """
    单例注解，不推荐使用，推荐用下面的方法，新的方法支持继承

    class SingletonClass:
        _instance = None
        def __new__(cls, *args, **kwargs):
            if cls._instance is None:
                # 创建实例并缓存
                cls._instance = super(SingletonClass, cls).__new__(cls)
            return cls._instance

    :param cls:
    :return:
    """
    _instance = {}

    def inner(*args, **kwargs):
        if cls not in _instance:
            _instance[cls] = cls(*args, **kwargs)
        return _instance[cls]

    return inner

def aspect(before:str="", after:str=""):
    """
    环绕切片注解
    :param before: 调用前执行的方法名（参数和被调用方法顺序相同）
    :param after: 调用后执行的方法名（首个参数是被调用方法返回值，其余参数和被调用方法顺序相同）
    class MyTest1:
        @aspect(before="m1", after="m2")
        def test(self, val):  # 被调用的方法
            return val * 2

        def m1(self, val):
            print(f"m1 before", val)

        def m2(self, ret, val):  #ret参数是test方法的返回值
            print(f"m2 after test返回结果={ret}, 入参={val}")
            return ret + 1  # 执行后在切片结束后修改test方法的执行结果，并作为作中结果

        print(MyTest1().test(val=100)) 执行结果

        执行结果如下：
        m1 before 100
        m2 after test返回结果=200, 入参=100
        201

    :return:
    """
    def decorator(dectorFunc):
        # 不要忘了装饰器参数和函数参数!
        def wrapped(cls, *args, **kwargs):
            ret=None
            try:
                if before:
                    getattr(cls, before)(*args, **kwargs)
                ret=dectorFunc(cls, *args, **kwargs)
                if after:
                    ret=getattr(cls, after)(ret, *args, **kwargs)
            except BaseException as e:
                logs.exception(_("@aspect修饰方法[%(funname)s]时有错误发生：",funname=f"{cls.__class__.__name__}.{dectorFunc.__name__}"), e)
                raise e
            finally:
                return ret
        return wrapped
    return decorator


def asyncAspect(before:str="", after:str=""):
    """
    异步的环绕切片注解，适用于异步方法
    :param before: 调用前执行的方法名（参数和被调用方法顺序相同）
    :param after: 调用后执行的方法名（首个参数是被调用方法返回值，其余参数和被调用方法顺序相同）
        import asyncio
        from common.annotations import asyncAspect
        class T6Demo1:
            async def _before(self, name:str):
                print(f"before {name}")

            async def _after(self, ret, name:str):
                print(f"after {ret}, {name}")

            @asyncAspect(before="_before", after="_after")
            async def hello(self, name:str)->str:
                return f"t6demo1, hello {name}"

            def run(self):
                loop=asyncio.get_event_loop()
                ret=loop.run_until_complete(self.hello("jim"))
                print(ret)

        if __name__=="__main__":
            t6=T6Demo1()
            t6.run()

        执行结果如下：
        before jim
        after t6demo1, hello jim, jim
        t6demo1, hello jim

    :return:
    """
    def decorator(dectorFunc):
        # 不要忘了装饰器参数和函数参数!
        async def wrapped(cls, *args, **kwargs):
            ret=None
            try:
                if before:
                    m=getattr(cls, before)(*args, **kwargs)
                    if asyncio.iscoroutine(m):
                        await m
                ret=await dectorFunc(cls, *args, **kwargs)
                if after:
                    m=getattr(cls, after)(ret, *args, **kwargs)
                    if asyncio.iscoroutine(m):
                        await m
            except BaseException as e:
                logs.exception(_("An error occurred when modifying method [%(funname)s] used @aspect:",funname=f"{cls.__class__.__name__}.{dectorFunc.__name__}"), e)
                raise e
            finally:
                return ret
        return wrapped
    return decorator
