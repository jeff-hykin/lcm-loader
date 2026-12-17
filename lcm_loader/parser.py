"""Parses .lcm text the way lcm-gen 1.5 does (its tokenizer, comment rules and type hash), stdlib only."""

from __future__ import annotations

from dataclasses import dataclass, field
import re

PRIMITIVES = ("int8_t", "int16_t", "int32_t", "int64_t", "byte", "float", "double", "string", "boolean")
DIMENSION_TYPES = ("int8_t", "int16_t", "int32_t", "int64_t")
CONST_TYPES = ("int8_t", "int16_t", "int32_t", "int64_t", "float", "double")
CONST, VAR = 0, 1

# lcm-gen's tokenizer; "{" and "}" are also split off so "struct Foo{" parses (lcm-gen rejects it).
_SINGLE_CHAR_TOKENS = set("();\",:'[]{}")
_OP_CHARS = set("!~<>=&|^%*+=")
_MASK = (1 << 64) - 1
_C_INTEGER = re.compile(r"[+-]?(0[xX][0-9a-fA-F]+|0[0-7]*|[1-9][0-9]*)\Z")


class LcmParseError(SyntaxError):
    pass


@dataclass
class Dimension:
    mode: int
    size: str


@dataclass
class Member:
    name: str
    type: str  # full type name: "int32_t" or "package.Type"
    dimensions: list[Dimension]
    comment: str | None = None

    @property
    def package(self) -> str:
        return "" if self.type in PRIMITIVES else self.type.rpartition(".")[0]

    @property
    def short_type(self) -> str:
        return self.type.rpartition(".")[2]


@dataclass
class Constant:
    type: str
    name: str
    value: str
    comment: str | None = None


@dataclass
class Struct:
    package: str
    name: str
    members: list[Member] = field(default_factory=list)
    constants: list[Constant] = field(default_factory=list)
    comment: str | None = None
    file_comment: str | None = None
    hash: int = 0

    @property
    def full_name(self) -> str:
        return f"{self.package}.{self.name}" if self.package else self.name

    def dependencies(self) -> list[str]:
        """Full names of the non-primitive types the members use, in order, without repeats."""
        return list(dict.fromkeys(m.type for m in self.members if m.type not in PRIMITIVES))


@dataclass
class Enum:
    package: str
    name: str
    values: list[tuple[str, int]] = field(default_factory=list)
    hash: int = 0

    @property
    def full_name(self) -> str:
        return f"{self.package}.{self.name}" if self.package else self.name

    def dependencies(self) -> list[str]:
        return []


def _signed_char(value: int) -> int:
    value &= 0xFF
    return value - 0x100 if value >= 0x80 else value


def _hash_update(value: int, char: int) -> int:
    # lcm-gen adds a C char to an int64_t, so both wrap the way C's do.
    value = (((value << 8) ^ (value >> 55)) + _signed_char(char)) & _MASK
    return value - (1 << 64) if value >> 63 else value


def _hash_string_update(value: int, string: str) -> int:
    data = string.encode()
    value = _hash_update(value, len(data))
    for char in data:
        value = _hash_update(value, char)
    return value


def struct_hash(struct: Struct) -> int:
    """lcm-gen's base hash: member names, primitive types and dimensions, not the struct's name."""
    value = 0x12345678
    for member in struct.members:
        value = _hash_string_update(value, member.name)
        if member.type in PRIMITIVES:
            value = _hash_string_update(value, member.type)
        value = _hash_update(value, len(member.dimensions))
        for dimension in member.dimensions:
            value = _hash_update(value, dimension.mode)
            value = _hash_string_update(value, dimension.size)
    return value & _MASK


def enum_hash(enum: Enum) -> int:
    return _hash_string_update(0x87654321, enum.name) & _MASK


def c_strtol(text: str) -> int:
    """C's strtol(text, NULL, 0) on the leading part of text: 0x hex, leading-0 octal, else decimal."""
    body = text.strip()
    sign = -1 if body.startswith("-") else 1
    body = body.lstrip("+-")
    if body[:2].lower() == "0x":
        digits, base = body[2:], 16
    elif body.startswith("0") and len(body) > 1:
        digits, base = body[1:], 8
    else:
        digits, base = body, 10
    valid = "0123456789abcdef"[:base]
    end = 0
    while end < len(digits) and digits[end].lower() in valid:
        end += 1
    return sign * int(digits[:end], base) if end else 0


class _Tokenizer:
    def __init__(self, text: str, path: str) -> None:
        self.text = text
        self.path = path
        self.position = 0
        self.line = 1
        self.token = ""
        self.token_line = 0
        self.is_comment = False
        self._peeked = False

    def _next_char(self) -> str:
        if self.position >= len(self.text):
            self.position += 1
            return ""
        char = self.text[self.position]
        self.position += 1
        if char == "\n":
            self.line += 1
        return char

    def _unget(self, char: str) -> None:
        self.position -= 1
        if char == "\n":
            self.line -= 1

    def error(self, message: str) -> LcmParseError:
        return LcmParseError(f"{self.path}:{self.token_line}: {message} (at {self.token!r})")

    def _extended_comment(self) -> str:
        out: list[str] = []
        finished = False
        while not finished:
            line_start = len(out)
            char = self._next_char()
            while char in (" ", "\t"):
                out.append(char)
                char = self._next_char()
            got_asterisk = False
            while char == "*":
                out.append(char)
                got_asterisk = True
                char = self._next_char()
            if got_asterisk:
                del out[line_start:]
                if char == "/":
                    break
                if char == " ":
                    char = self._next_char()
            while char not in ("", "\n"):
                last = char
                out.append(char)
                char = self._next_char()
                if last == "*" and char == "/":
                    finished = True
                    out.pop()
                    break
            if not finished:
                if char == "":
                    raise LcmParseError(f"{self.path}: end of file inside a comment")
                if line_start != len(out):
                    out.append("\n")
        return "".join(out)

    def _read(self) -> bool:
        """Reads the next token into self.token; False at end of file."""
        char = self._next_char()
        while char != "" and char.isspace():
            char = self._next_char()
        if char == "":
            return False
        self.token_line = self.line
        self.is_comment = False
        if char == "/":
            following = self._next_char()
            if following == "*":
                self.token, self.is_comment = self._extended_comment(), True
                return True
            if following == "/":
                char = self._next_char()
                while char == "/":
                    char = self._next_char()
                while char == " ":
                    char = self._next_char()
                out = []
                while char not in ("", "\n"):
                    out.append(char)
                    char = self._next_char()
                if char:
                    self._unget(char)
                self.token, self.is_comment = "".join(out), True
                return True
            if following:
                self._unget(following)
            self.token = "/"
            return True
        if char in _OP_CHARS:
            out = []
            while char in _OP_CHARS and char:
                out.append(char)
                char = self._next_char()
            if char:
                self._unget(char)
            self.token = "".join(out)
            return True
        out = []
        while True:
            out.append(char)
            if char in _SINGLE_CHAR_TOKENS:
                break
            char = self._next_char()
            if char in _SINGLE_CHAR_TOKENS or char in _OP_CHARS:
                if char:
                    self._unget(char)
                break
            if char == "" or char.isspace():
                break
        self.token = "".join(out)
        return True

    def peek(self) -> bool:
        if self._peeked:
            return True
        self._peeked = self._read()
        return self._peeked

    def next(self) -> bool:
        if self._peeked:
            self._peeked = False
            return True
        return self._read()


class _Parser:
    def __init__(self, text: str, path: str) -> None:
        self.t = _Tokenizer(text, path)
        self.package = ""
        self.comment_doc: str | None = None
        self.file_comment: str | None = None
        self.types: list[Struct | Enum] = []

    def consume_comments(self, store: bool) -> None:
        if store:
            self.comment_doc = None
        while self.t.peek() and self.t.is_comment:
            self.t.next()
            if store:
                self.comment_doc = self.t.token if self.comment_doc is None else f"{self.comment_doc}\n{self.t.token}"

    def try_consume(self, token: str) -> bool:
        self.consume_comments(False)
        if not self.t.peek():
            raise self.t.error(f"end of file while looking for {token}")
        if not self.t.is_comment and self.t.token == token:
            self.t.next()
            return True
        return False

    def require(self, token: str) -> None:
        self.consume_comments(False)
        if not self.t.next() or self.t.token != token:
            raise self.t.error(f"expected {token!r}")

    def next_token(self, description: str) -> str:
        self.consume_comments(False)
        if not self.t.next():
            raise self.t.error(f"end of file, expected {description}")
        return self.t.token

    def full_type_name(self, name: str) -> str:
        if "." in name or name in PRIMITIVES or not self.package:
            return name
        return f"{self.package}.{name}"

    def parse(self) -> list[Struct | Enum]:
        while True:
            self.consume_comments(True)
            if not self.t.next():
                return self.types
            if self.t.token == "package":
                self.file_comment, self.comment_doc = self.comment_doc, None
                self.package = self.next_token("package name")
                self.require(";")
            elif self.t.token == "struct":
                self.parse_struct()
            elif self.t.token == "enum":
                self.parse_enum()
            else:
                raise self.t.error("missing struct token")

    def check_new_type(self, full_name: str) -> None:
        if any(t.full_name == full_name for t in self.types):
            raise self.t.error(f"duplicate type {full_name}")

    def parse_struct(self) -> None:
        name = self.next_token("struct name")
        struct = Struct(self.package, name, comment=self.comment_doc, file_comment=self.file_comment)
        self.check_new_type(struct.full_name)
        self.file_comment = self.comment_doc = None
        self.require("{")
        while True:
            self.consume_comments(True)
            if self.try_consume("}"):
                break
            self.parse_member(struct)
        struct.hash = struct_hash(struct)
        self.types.append(struct)

    def taken(self, struct: Struct, name: str) -> bool:
        return any(m.name == name for m in struct.members) or any(c.name == name for c in struct.constants)

    def parse_const(self, struct: Struct) -> None:
        const_type = self.next_token("type identifier")
        if const_type not in CONST_TYPES:
            raise self.t.error("invalid type for const")
        while True:
            name = self.next_token("name identifier")
            if self.taken(struct, name):
                raise self.t.error(f"duplicate member name {name!r}")
            self.require("=")
            value = self.next_token("constant value")
            if const_type in ("float", "double"):
                try:
                    float(value)
                except ValueError:
                    raise self.t.error(f"expected a floating point value for {name}") from None
            elif not _C_INTEGER.match(value):
                raise self.t.error(f"expected an integer value for {name}")
            struct.constants.append(Constant(const_type, name, value, self.comment_doc))
            self.comment_doc = None
            if not self.try_consume(","):
                break
        self.require(";")

    def parse_member(self, struct: Struct) -> None:
        if self.try_consume("struct") or self.try_consume("enum"):
            raise self.t.error("nested types are not supported")
        if self.try_consume("const"):
            self.parse_const(struct)
            return
        type_token = self.next_token("type identifier")
        if not (type_token[0].isalpha() or type_token[0] == "_"):
            raise self.t.error("invalid type name")
        member_type = self.full_type_name(type_token)
        while True:
            name = self.next_token("name identifier")
            if not (name[0].isalpha() or name[0] == "_"):
                raise self.t.error("invalid member name")
            if self.taken(struct, name):
                raise self.t.error(f"duplicate member name {name!r}")
            member = Member(name, member_type, [], self.comment_doc)
            self.comment_doc = None
            struct.members.append(member)
            while self.try_consume("["):
                size = self.next_token("array size")
                if size[0].isdigit():
                    if c_strtol(size) <= 0:
                        raise self.t.error("constant array size must be > 0")
                    member.dimensions.append(Dimension(CONST, size))
                else:
                    constant = next((c for c in struct.constants if c.name == size), None)
                    if constant is not None:
                        if constant.type not in DIMENSION_TYPES:
                            raise self.t.error(f"array dimension {size!r} must be an integer type")
                        member.dimensions.append(Dimension(CONST, constant.value))
                    else:
                        sizer = next((m for m in struct.members[:-1] if m.name == size), None)
                        if sizer is None:
                            raise self.t.error(f"unknown array size {size!r}: declare it before the array")
                        if sizer.dimensions or sizer.type not in DIMENSION_TYPES:
                            raise self.t.error(f"array dimension {size!r} must be an integer, not an array")
                        member.dimensions.append(Dimension(VAR, size))
                self.require("]")
            if not self.try_consume(","):
                break
        self.require(";")

    def parse_enum(self) -> None:
        name = self.next_token("enum name")
        enum = Enum(self.package, name)
        self.check_new_type(enum.full_name)
        self.require("{")
        while not self.try_consume("}"):
            value_name = self.next_token("enum value name")
            if self.try_consume("="):
                value = c_strtol(self.next_token("enum value"))
            else:
                value = max([0] + [v for _, v in enum.values]) + 1
            if any(v == value or n == value_name for n, v in enum.values):
                raise self.t.error(f"duplicate enum value {value_name}")
            enum.values.append((value_name, value))
            self.try_consume(",")
            self.try_consume(";")
        enum.hash = enum_hash(enum)
        self.types.append(enum)


def parse(text: str, path: str = "<string>") -> list[Struct | Enum]:
    """The structs and enums one .lcm file defines, in order."""
    return _Parser(text, path).parse()
