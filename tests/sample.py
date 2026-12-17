"""Fills any lcm-gen-style class with deterministic values, and flattens one to plain data; shared by the tests and the lcm-gen subprocess."""

import itertools

_counter = itertools.count(1)


def fill(cls, resolve, depth=0):
    obj = cls()
    sizers = {size for dims in cls.__dimensions__ if dims for size in dims if isinstance(size, str)}
    for name, type_name, dims in zip(cls.__slots__, cls.__typenames__, cls.__dimensions__):
        if name in sizers:
            setattr(obj, name, 2 if depth < 2 else 0)
            continue
        setattr(obj, name, _value(obj, type_name, list(dims or []), resolve, depth))
    return obj


def _value(obj, type_name, dims, resolve, depth):
    if dims:
        size = dims[0] if isinstance(dims[0], int) else getattr(obj, dims[0])
        if type_name == "byte" and len(dims) == 1:
            return bytes((next(_counter) * 37) % 256 for _ in range(size))
        return [_value(obj, type_name, dims[1:], resolve, depth) for _ in range(size)]
    n = next(_counter)
    if type_name == "byte":
        return n % 256
    if type_name == "boolean":
        return n % 2 == 0
    if type_name == "int8_t":
        return n % 200 - 100
    if type_name in ("int16_t", "int32_t"):
        return -n * 7
    if type_name == "int64_t":
        return n * 10_000_000_007
    if type_name in ("float", "double"):
        return n + 0.25
    if type_name == "string":
        return f"s{n} é"
    return fill(resolve(type_name), resolve, depth + 1)


def plain(value):
    if hasattr(value, "__slots__") and hasattr(value, "__typenames__"):
        return {name: plain(getattr(value, name)) for name in value.__slots__}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, bytes):
        return list(value)
    return value
