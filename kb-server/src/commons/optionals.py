import itertools
from typing import Generic, TypeVar, Callable, Optional as TypingOptional, Iterator

T = TypeVar('T')
U = TypeVar('U')


class PyOptional(Generic[T]):
    def __init__(self, value: TypingOptional[T] = None):
        self._value: TypingOptional[T] = value

    @staticmethod
    def empty() -> 'PyOptional[T]':
        """返回一个空的 PyOptional"""
        return PyOptional()

    def __str__(self):
        return self._value if self._value else "无"

    @staticmethod
    def of(value: T) -> 'PyOptional[T]':
        """返回一个包含非空值的 PyOptional，如果值为 None 则抛出 ValueError"""
        if value is None:
            raise ValueError("PyOptional.of() cannot be called with None")
        return PyOptional(value)

    @staticmethod
    def of_nullable(value: TypingOptional[T]) -> 'PyOptional[T]':
        """返回一个包含值的 PyOptional，值可以为 None"""
        return PyOptional(value)

    def is_present(self) -> bool:
        """如果包含值，返回 True，否则返回 False"""
        return self._value is not None

    def get(self) -> T:
        """返回值，如果值为 None 则抛出 ValueError"""
        if self._value is None:
            raise ValueError("No value present")
        return self._value

    def or_else(self, other: T) -> T:
        """如果有值则返回值，否则返回 other"""
        return self._value if self._value is not None else other

    def or_else_get(self, supplier: Callable[[], T]) -> T:
        """如果有值则返回值，否则通过 supplier 函数返回值"""
        return self._value if self._value is not None else supplier()

    def or_else_throw(self, exception_supplier: Callable[[], Exception]) -> T:
        """如果有值则返回值，否则抛出通过 exception_supplier 提供的异常"""
        if self._value is None:
            raise exception_supplier()
        return self._value

    def map(self, func: Callable[[T], U]) -> 'PyOptional[U]':
        """如果有值则应用给定函数并返回新的 PyOptional，否则返回空的 PyOptional"""
        if self._value is None:
            return PyOptional.empty()
        return PyOptional.of_nullable(func(self._value))

    def flat_map(self, func: Callable[[T], 'PyOptional[U]']) -> 'PyOptional[U]':
        """类似 map，但 func 返回的是 PyOptional"""
        if self._value is None:
            return PyOptional.empty()
        return func(self._value)

    def filter(self, predicate: Callable[[T], bool]) -> 'PyOptional[T]':
        """如果有值并且满足 predicate，则返回当前 PyOptional，否则返回空的 PyOptional"""
        if self._value is None or not predicate(self._value):
            return PyOptional.empty()
        return self

    def if_present(self, func: Callable[[T], None]) -> None:
        """如果有值，则应用给定函数"""
        if self._value is not None:
            func(self._value)

    def if_present_or_else(self, func: Callable[[T], None], empty_action: Callable[[], None]) -> None:
        """如果有值则执行 func，否则执行 empty_action"""
        if self._value is not None:
            func(self._value)
        else:
            empty_action()

    def or_(self, other_optional: 'PyOptional[T]') -> 'PyOptional[T]':
        """如果当前 PyOptional 有值则返回当前，否则返回 other_optional"""
        return self if self._value is not None else other_optional

    def stream(self) -> Iterator[T]:
        """如果有值则返回包含该值的生成器，否则返回空生成器"""
        if self._value is not None:
            yield self._value

# 使用示例与之前相同，可以继续使用


if __name__=="__main__":
    # 创建一个包含值的 PyOptional
    opt_with_value: PyOptional[str] = PyOptional.of("Hello, World!")
    print(opt_with_value.is_present())  # True
    print(opt_with_value.get())  # Hello, World!

    # 使用 map 转换值
    opt_upper: PyOptional[str] = opt_with_value.map(str.upper)
    print(opt_upper.get())  # HELLO, WORLD!

    op_map1:str=PyOptional.of(1).map(str).or_else("")


    # 使用 flat_map 链接多个 PyOptional
    opt_flat: PyOptional[str] = opt_with_value.flat_map(lambda v: PyOptional.of(v + " from flat_map"))
    print(opt_flat.get())  # Hello, World! from flat_map

    list1=[[1,2,3],[4,5,6]]
    PyOptional.of(list1).flat_map(lambda v:list(itertools.chain(*v)))

    # 使用 filter 过滤值
    opt_filtered: PyOptional[str] = opt_with_value.filter(lambda v: "Hello" in v)
    print(opt_filtered.is_present())  # True

    # 过滤不匹配的情况
    opt_filtered_empty: PyOptional[str] = opt_with_value.filter(lambda v: "Bye" in v)
    print(opt_filtered_empty.is_present())  # False

    # 使用 if_present 执行某些操作
    opt_with_value.if_present(print)  # 打印 Hello, World!
    opt_with_value.if_present(lambda x: print(x))

    # 创建一个空的 PyOptional
    opt_empty: PyOptional[str] = PyOptional.empty()
    print(opt_empty.is_present())  # False
    print(opt_empty.or_else("Default Value"))  # Default Value

    # 使用 of_nullable
    opt_nullable: PyOptional[str] = PyOptional.of_nullable(None)
    print(opt_nullable.or_else("Default Value"))  # Default Value

    # 使用 or_else_get
    print(opt_empty.or_else_get(lambda: "Generated Value"))  # Generated Value

    # 使用 or_else_throw
    try:
        opt_empty.or_else_throw(lambda: ValueError("No value present"))
    except ValueError as e:
        print(e)  # No value present

    # 使用 if_present_or_else
    opt_with_value.if_present_or_else(print, lambda: print("No value present"))  # 打印 Hello, World!
    opt_empty.if_present_or_else(print, lambda: print("No value present"))  # 打印 No value present

    # 使用 or_
    opt_other: PyOptional[str] = PyOptional.of("Another value")
    opt_or: PyOptional[str] = opt_empty.or_(opt_other)
    print(opt_or.get())  # Another value

    # 使用 stream
    opt_stream: Iterator[str] = opt_with_value.stream()
    for value in opt_stream:
        print(value)  # 打印 Hello, World!

    empty_stream: Iterator[str] = opt_empty.stream()
    print(list(empty_stream))  # 打印 []
