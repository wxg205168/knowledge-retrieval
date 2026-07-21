from collections import defaultdict
from functools import reduce
from itertools import chain
from typing import TypeVar, Generic, List, Callable, Iterable, Any, Optional, Set, Dict

from commons.optionals import PyOptional


T = TypeVar('T')  # 输入元素类型
R = TypeVar('R')  # 输出元素类型
K = TypeVar('K')  # 字典中的键类型
V = TypeVar('V')  # 字典中的值类型


class PyStream(Generic[T]):
    def __init__(self, iterable: Iterable[T]):
        self._iterable: List[T] = list(iterable or [])

    # 中间操作
    def filter(self, predicate: Callable[[T], bool]) -> 'PyStream[T]':
        self._iterable = list(filter(predicate, self._iterable) or [])
        return self

    def map(self, func: Callable[[T], R]) -> 'PyStream[R]':
        self._iterable = list(map(func, self._iterable))
        return self

    def flat_map(self, func: Callable[[T], Iterable[R]]) -> 'PyStream[R]':
        self._iterable = list(chain.from_iterable(map(func, self._iterable)))
        return self

    def sorted(self, key: Optional[Callable[[T], Any]] = None, reverse: bool = False) -> 'PyStream[T]':
        self._iterable = sorted(self._iterable, key=key, reverse=reverse)
        return self

    def limit(self, max_size: int) -> 'PyStream[T]':
        self._iterable = self._iterable[:max_size]
        return self

    def peek(self, action: Callable[[T], Any]) -> 'PyStream[T]':
        self._iterable = [action(x) or x for x in self._iterable]
        return self

    # 新增方法
    def first(self) -> PyOptional[T]:
        if self._iterable:
            return PyOptional.of_nullable(self._iterable[0])
        return PyOptional.empty()

    def last(self) -> PyOptional[T]:
        if self._iterable:
            return PyOptional.of_nullable(self._iterable[-1])
        return PyOptional.empty()

    def get(self, index: int) -> PyOptional[T]:
        if index < 0 or index >= len(self._iterable):
            return PyOptional.empty()
        return PyOptional.of(self._iterable[index])

    def is_empty(self) -> bool:
        return not bool(self._iterable)

    def size(self) -> int:
        return len(self._iterable)

    def get_list(self) -> List[T]:
        return self._iterable

    # 终止操作
    def any_match(self, predicate: Callable[[T], bool]) -> bool:
        return any(map(predicate, self._iterable))

    def all_match(self, predicate: Callable[[T], bool]) -> bool:
        return all(map(predicate, self._iterable))

    def none_match(self, predicate: Callable[[T], bool]) -> bool:
        return not any(map(predicate, self._iterable))

    def count(self) -> int:
        return len(self._iterable)

    def reduce(self, func: Callable[[T, T], T], initializer: Optional[T] = None) -> Optional[T]:
        if initializer is not None:
            return reduce(func, self._iterable, initializer)
        return reduce(func, self._iterable)

    # 收集操作
    def to_list(self) -> List[T]:
        return list(self._iterable)

    def to_set(self) -> Set[T]:
        return set(self._iterable)

    def to_map(self, key_func: Callable[[T], K], value_func: Callable[[T], V]) -> Dict[K, V]:
        return {key_func(item): value_func(item) for item in self._iterable}

    def grouping_by(self, key_func: Callable[[T], K]) -> Dict[K, List[T]]:
        result = defaultdict(list)
        for item in self._iterable:
            result[key_func(item)].append(item)
        return dict(result)

    # 重用流
    def reuse(self) -> 'PyStream[T]':
        self._iterable = list(self._iterable)
        return self


if __name__=="__main__":
    if __name__ == "__main__":
        pylist = PyStream([1, 2, 3, 4, 5])

        # filter 示例
        print("filter示例:", pylist.filter(lambda x: x % 2 == 0).get_list())  # 输出: [2, 4]

        # map 示例
        pylist = PyStream([1, 2, 3, 4, 5])
        print("map示例:", pylist.map(lambda x: x * 2).get_list())  # 输出: [2, 4, 6, 8, 10]

        # flatMap 示例
        pylist = PyStream([[1, 2], [3, 4], [5]])
        print("flatMap示例:", pylist.flat_map(lambda x: x).get_list())  # 输出: [1, 2, 3, 4, 5]

        # sorted 示例
        pylist = PyStream([5, 3, 1, 4, 2])
        print("sorted示例:", pylist.sorted().get_list())  # 输出: [1, 2, 3, 4, 5]

        # limit 示例
        pylist = PyStream([1, 2, 3, 4, 5])
        print("limit示例:", pylist.limit(3).get_list())  # 输出: [1, 2, 3]

        # peek 示例
        pylist = PyStream([1, 2, 3, 4, 5])
        pylist.peek(lambda x: print(f"Peek value: {x}"))  # 输出: Peek value: 1, Peek value: 2, ..., Peek value: 5

        # first 示例
        pylist = PyStream([1, 2, 3])
        print("first示例:", pylist.first().get())  # 输出: 1

        # last 示例
        print("last示例:", pylist.last().get())  # 输出: 3

        # get 示例
        print("get示例:", pylist.get(1).get())  # 输出: 2

        # is_empty 示例
        print("is_empty示例:", pylist.is_empty())  # 输出: False

        # size 示例
        print("size示例:", pylist.size())  # 输出: 3

        # any_match 示例
        print("any_match示例:", pylist.any_match(lambda x: x > 2))  # 输出: True

        # all_match 示例
        print("all_match示例:", pylist.all_match(lambda x: x > 0))  # 输出: True

        # none_match 示例
        print("none_match示例:", pylist.none_match(lambda x: x < 0))  # 输出: True

        # count 示例
        print("count示例:", pylist.count())  # 输出: 3

        # reduce 示例
        print("reduce示例:", pylist.reduce(lambda x, y: x + y))  # 输出: 6

        # to_list 示例
        print("to_list示例:", pylist.to_list())  # 输出: [1, 2, 3]

        # to_set 示例
        print("to_set示例:", PyStream([1, 2, 2, 3]).to_set())  # 输出: {1, 2, 3}

        # to_map 示例
        pylist = PyStream([1, 2, 3])
        print("to_map示例:", pylist.to_map(lambda x: x, lambda x: x * x))  # 输出: {1: 1, 2: 4, 3: 9}

        # grouping_by 示例
        pylist = PyStream([1, 2, 3, 4, 5, 6])
        print("grouping_by示例:", pylist.grouping_by(lambda x: x % 2))  # 输出: {1: [1, 3, 5], 0: [2, 4, 6]}

        # reuse 示例
        print("reuse示例:", pylist.reuse().get_list())  # 输出: [1, 2, 3, 4, 5, 6]