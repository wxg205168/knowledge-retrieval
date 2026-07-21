import threading
import time

__globalThreadLocalInstance=threading.local() #创建线程安全的全局threadLocal实例
__globalThreadLocalInstance.pools={}

def set_attr(name:str, val:any)->None:
    """
    向全局threadlocal写属性
    :param name:
    :param val:
    :return:
    """
    global __globalThreadLocalInstance
    if "pools" not in __globalThreadLocalInstance.__dict__:
        __globalThreadLocalInstance.pools={}
    __globalThreadLocalInstance.pools[name]=val

def get_attr(name:str)->any:
    """
    从全局threadlocal读取数据
    :param name:
    :return:
    """
    if contains(name):
        global __globalThreadLocalInstance
        return __globalThreadLocalInstance.pools[name]
    return ""

def contains(name:str)->bool:
    """
    判断全局threadlocal中是否包含某个属性
    :param name:
    :return:
    """
    global __globalThreadLocalInstance
    if "pools" not in __globalThreadLocalInstance.__dict__:
        __globalThreadLocalInstance.pools={}
    return name in __globalThreadLocalInstance.pools

class CountDownLatch:
    """
    实现了多线程同步的计数器，可以让一个或多个线程等待，直到所有现成完成计数或超时
    是java下的CountDownLatch的python实现，所有功能都相同
    """
    def __init__(self, count: int):
        if count < 0:
            raise ValueError("count must be >= 0")
        self._count = count
        self._cond = threading.Condition()

    def await_(self, timeout: float = None) -> bool:
        """
        等待计数器归零或超时，等价于java中的CountDownLatch.await ，因为await是python中的保留字，所以加了_
        """
        with self._cond:
            if self._count <= 0:
                return True
            if timeout is None:
                while self._count > 0:
                    self._cond.wait()
                return True
            else:
                end = time.monotonic() + timeout
                while self._count > 0:
                    remaining = end - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._cond.wait(remaining)
                return True

    def count_down(self, n: int = 1):
        """
        计数器减n
        """
        if n <= 0:
            return
        with self._cond:
            if self._count <= 0:
                return
            if n >= self._count:
                self._count = 0
                self._cond.notify_all()
            else:
                self._count -= n

    def get_count(self) -> int:
        with self._cond:
            return self._count

if __name__ == "__main__":
    def worker(name, sleep_sec, latch, results, lock):
        time.sleep(sleep_sec)
        data = f"{name} 的结果（耗时：{sleep_sec}s）"

        # 线程安全写入
        with lock:
            results.append(data)

        latch.count_down()
    latch = CountDownLatch(2)
    results = []
    lock = threading.Lock()   # 保证 append 线程安全

    t1 = threading.Thread(target=worker, args=("线程 A", 2, latch, results, lock))
    t2 = threading.Thread(target=worker, args=("线程 B", 1, latch, results, lock))

    t1.start()
    t2.start()

    print("主线程等待...")
    latch.await_()

    print("全部线程已结束！结果如下：")
    print(results)