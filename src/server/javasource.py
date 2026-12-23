"""
Structure of a decompiled Java file, read from its text.

The headless backend only has jadx's .java output. This module finds the classes,
nested classes, methods and fields in it, so lookups can work on declarations
instead of on lines that happen to look like them. It understands the regular
subset of Java that jadx prints; it is not a compiler and does not resolve types.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Optional, Tuple

_OPAQUE_RX = re.compile(
    r"""//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'""", re.DOTALL)
_NOT_NEWLINE_RX = re.compile(r"[^\n]")
_BRACKET_RX = re.compile(r"[{}()]")
_TOKEN_RX = re.compile(r"[{}();=]")
_ENUM_TOKEN_RX = re.compile(r"[{(,;]")
_ANNOTATION_RX = re.compile(r"\s*@(?!interface\b)[\w$.]+\s*")
_INLINE_ANNOTATION_RX = re.compile(r"@[\w$.]+\s*(?:\([^()]*\))?\s*")
_TYPE_DECL_RX = re.compile(r"(?:^|[\s@])(class|interface|enum|record)\s+([\w$]+)")
_IDENT_RX = re.compile(r"[\w$]+")
_DESCRIPTOR_TYPE_RX = re.compile(r"(\[*)(?:([VZBCSIJFD])|L([^;()]+);)")
_DESCRIPTOR_RX = re.compile(
    r"\(((?:\[*(?:[ZBCSIJFD]|L[^;()]+;))*)\)(\[*(?:[VZBCSIJFD]|L[^;()]+;))?")
_PRIMITIVES = {"V": "void", "Z": "boolean", "B": "byte", "C": "char", "S": "short",
               "I": "int", "J": "long", "F": "float", "D": "double"}


@dataclass
class Member:
    name: str
    declaration: str
    start: int      # first character of the declaration, after annotations
    name_at: int
    end: int


@dataclass
class Method(Member):
    params: Tuple[str, ...] = ()
    returns: str = ""           # empty for constructors
    type_vars: Tuple[str, ...] = ()

    @property
    def is_constructor(self) -> bool:
        return not self.returns


@dataclass
class JavaType:
    name: str                   # simple name
    full_name: str
    header: str
    start: int
    name_at: int
    end: int
    type_vars: Tuple[str, ...] = ()
    methods: List[Method] = field(default_factory=list)
    fields: List[Member] = field(default_factory=list)
    inner: List["JavaType"] = field(default_factory=list)

    def walk(self) -> Iterator["JavaType"]:
        yield self
        for child in self.inner:
            yield from child.walk()


def _blank(match: "re.Match[str]") -> str:
    return _NOT_NEWLINE_RX.sub(" ", match.group())


def mask(source: str) -> str:
    """Blank out comments and literals, keeping every offset and line the same."""
    return _OPAQUE_RX.sub(_blank, source)


def comments(source: str) -> Iterator["re.Match[str]"]:
    """Yield a match for each comment; '//' inside a string is not one."""
    return (m for m in _OPAQUE_RX.finditer(source) if m.group()[0] == "/")


_ESCAPE_RX = re.compile(r"\\(?:u+([0-9a-fA-F]{4})|([0-7]{1,3})|(.))", re.DOTALL)
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "s": " "}


def _unescape(match: "re.Match[str]") -> str:
    if match.group(1):
        return chr(int(match.group(1), 16))
    if match.group(2):
        return chr(int(match.group(2), 8))
    return _ESCAPES.get(match.group(3), match.group(3))


def string_literals(source: str) -> Iterator[Tuple[int, str]]:
    """Yield (offset, value) for each string in the code, with escapes resolved."""
    for match in _OPAQUE_RX.finditer(source):
        text = match.group()
        if text[0] == '"':
            yield match.start(), _ESCAPE_RX.sub(_unescape, text[1:-1])


def _bracket_pairs(text: str) -> Dict[int, int]:
    pairs: Dict[int, int] = {}
    stack: List[int] = []
    for match in _BRACKET_RX.finditer(text):
        char, at = match.group(), match.start()
        if char in "{(":
            stack.append(at)
        elif stack and text[stack[-1]] == ("{" if char == "}" else "("):
            pairs[stack.pop()] = at
    return pairs


def split_top_level(text: str) -> List[str]:
    """Split on commas that are not inside <>, (), [] or {}."""
    parts, depth, start = [], 0, 0
    for i, char in enumerate(text):
        if char in "<([{":
            depth += 1
        elif char in ">)]}":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return [p.strip() for p in parts if p.strip()]


def _type_vars(text: str) -> Tuple[str, ...]:
    """Names declared by a leading <T, U extends X>."""
    if not text.startswith("<"):
        return ()
    depth = 0
    for i, char in enumerate(text):
        depth += (char == "<") - (char == ">")
        if depth == 0:
            return tuple(p.split()[0] for p in split_top_level(text[1:i]))
    return ()


def _erase(type_name: str) -> str:
    """Drop generic arguments and spaces, and write varargs as an array."""
    out, depth = [], 0
    for char in type_name:
        if char == "<":
            depth += 1
        elif char == ">":
            depth -= 1
        elif depth == 0 and not char.isspace():
            out.append(char)
    return "".join(out).replace("...", "[]").replace("$", ".")


def _param_type(param: str) -> str:
    param = re.sub(r"^(?:final\s+)+", "", _INLINE_ANNOTATION_RX.sub("", param).strip())
    match = re.match(r"(.*[\s>\].])[\w$]+$", param, re.DOTALL)
    return _erase(match.group(1) if match else param)


class _Parser:
    def __init__(self, source: str, package: str):
        self.text = mask(source)
        self.pairs = _bracket_pairs(self.text)
        self.package = package

    def _skip_annotations(self, at: int, end: int) -> int:
        while (match := _ANNOTATION_RX.match(self.text, at, end)):
            at = match.end()
            if at < end and self.text[at] == "(":
                at = self.pairs.get(at, at) + 1
        while at < end and self.text[at].isspace():
            at += 1
        return at

    def _enum_constants(self, owner: JavaType, at: int, end: int) -> int:
        """Record the constants and return where the ordinary members start."""
        named = False
        while True:
            if not named:
                at = self._skip_annotations(at, end)
                match = _IDENT_RX.match(self.text, at, end)
                if match:
                    owner.fields.append(Member(match.group(), match.group(), at, at, match.end()))
                named = True
            token = _ENUM_TOKEN_RX.search(self.text, at, end)
            if token is None:
                return end
            at = token.end()
            if token.group() == ";":
                return at
            if token.group() == ",":
                named = False
            else:
                at = self.pairs.get(token.start(), token.start()) + 1

    def members(self, owner: JavaType, at: int, end: int) -> None:
        if re.search(r"(?:^|\s)enum\s", owner.header):
            at = self._enum_constants(owner, at, end)
        while at < end:
            at = start = self._skip_annotations(at, end)
            paren = assign = None
            while True:
                token = _TOKEN_RX.search(self.text, at, end)
                if token is None:
                    return
                char, pos = token.group(), token.start()
                at = pos + 1
                if char == "(":
                    if paren is None and assign is None:
                        paren = pos
                    at = self.pairs.get(pos, pos) + 1
                elif char == "=":
                    assign = pos if assign is None else assign
                elif char == ";":
                    self._statement(owner, start, pos, paren, assign, pos + 1)
                    break
                elif char == "{":
                    close = self.pairs.get(pos, end)
                    at = close + 1
                    if assign is not None or self.text[start:pos].rstrip().endswith(" default"):
                        continue        # an initializer; the statement ends at its ';'
                    self._block(owner, start, pos, paren, close)
                    break

    def _block(self, owner: JavaType, start: int, brace: int, paren: Optional[int], close: int) -> None:
        header = self.text[start:brace]
        match = _TYPE_DECL_RX.search(header)
        if match and (paren is None or match.group(1) == "record"):
            name = match.group(2)
            prefix = owner.full_name or self.package
            child = JavaType(name, f"{prefix}.{name}" if prefix else name, " ".join(header.split()),
                             start, start + match.start(2), close + 1,
                             _type_vars(header[match.end():].lstrip()))
            owner.inner.append(child)
            self.members(child, brace + 1, close)
        elif paren is not None:
            self._method(owner, start, brace, paren, close + 1)

    def _statement(self, owner: JavaType, start: int, stop: int, paren: Optional[int],
                   assign: Optional[int], end: int) -> None:
        if paren is not None:
            self._method(owner, start, stop, paren, end)
            return
        left = self.text[start:stop if assign is None else assign]
        match = re.search(r"[\s>\]]([\w$]+)[\s\[\]]*$", left)
        if match:
            owner.fields.append(Member(match.group(1), " ".join(left.split()),
                                       start, start + match.start(1), end))

    def _method(self, owner: JavaType, start: int, stop: int, paren: int, end: int) -> None:
        match = re.search(r"([\w$]+)\s*$", self.text[start:paren])
        if not match:
            return
        name = match.group(1)
        before = self.text[start:start + match.start(1)]
        before = re.sub(r"^(?:(?:public|protected|private|static|final|abstract|synchronized|native"
                        r"|default|strictfp)\s+)+", "", _INLINE_ANNOTATION_RX.sub("", before))
        type_vars = _type_vars(before)
        returns = _erase(before)
        if not returns and name != owner.name:
            return
        close = self.pairs.get(paren, stop)
        params = tuple(_param_type(p) for p in split_top_level(self.text[paren + 1:close]))
        owner.methods.append(Method(name, " ".join(self.text[start:stop].split()), start,
                                    start + match.start(1), end, params, returns, type_vars))


def parse(source: str, package: str = "") -> List[JavaType]:
    """Return the top-level types of a file, with their members and nested types."""
    parser = _Parser(source, package)
    root = JavaType("", "", "", 0, 0, len(source))
    parser.members(root, 0, len(source))
    return root.inner


def line_starts(source: str) -> List[int]:
    return [0] + [m.end() for m in re.finditer("\n", source)]


def line_of(starts: List[int], offset: int) -> int:
    return bisect_right(starts, offset)


def enclosing(types: List[JavaType], offset: int) -> Tuple[Optional[JavaType], Optional[Method]]:
    """The innermost type, and its method, that contain an offset."""
    owner = None
    candidates = types
    while (found := next((t for t in candidates if t.start <= offset < t.end), None)):
        owner, candidates = found, found.inner
    if owner is None:
        return None, None
    return owner, next((m for m in owner.methods if m.start <= offset < m.end), None)


# ── signatures ────────────────────────────────────────────────────────────

def _descriptor_types(text: str) -> List[str]:
    return [(_PRIMITIVES[p] if p else name.replace("/", ".").replace("$", ".")) + "[]" * len(dims)
            for dims, p, name in _DESCRIPTOR_TYPE_RX.findall(text)]


def parse_signature(signature: str) -> Optional[Tuple[List[str], Optional[str]]]:
    """Read '(I)V', 'name(I)V', '(int, String)' or '(int,String)void' as (parameter types, return type)."""
    at = signature.find("(")
    if at < 0 or ")" not in signature[at:]:
        return None
    text = signature[at:].strip()
    match = _DESCRIPTOR_RX.fullmatch(text)
    if match:
        returns = _descriptor_types(match.group(2) or "")
        return _descriptor_types(match.group(1)), returns[0] if returns else None
    # Written with type names, optionally followed by the return type as get_callees prints it.
    inner, _, returns = text[1:].rpartition(")")
    returns = returns.strip()
    if ")" in inner or returns and not re.fullmatch(r"[\w$.<>?, ]+(?:\[\])*", returns):
        return None
    params = split_top_level(inner)
    return [_param_type(p) if re.search(r"[\w>\]]\s+[\w$]+$", p) else _erase(p)
            for p in params], _erase(returns) or None


def _same_type(written: str, wanted: str, type_vars: Tuple[str, ...]) -> bool:
    written_base, wanted_base = written.replace("[]", ""), wanted.replace("[]", "")
    if written.count("[]") != wanted.count("[]"):
        return False
    if written_base in type_vars:
        return wanted_base not in _PRIMITIVES.values()
    # A name may be written short on either side: String and java.lang.String.
    return (written_base == wanted_base or written_base.endswith("." + wanted_base)
            or wanted_base.endswith("." + written_base))


def matches_signature(method: Method, wanted: Tuple[List[str], Optional[str]],
                      class_vars: Tuple[str, ...] = ()) -> bool:
    params, returns = wanted
    type_vars = method.type_vars + class_vars
    if len(params) != len(method.params):
        return False
    if returns and not _same_type(method.returns or "void", returns, type_vars):
        return False
    return all(_same_type(a, b, type_vars) for a, b in zip(method.params, params, strict=True))


def signature_matches(signature: str, wanted: Tuple[List[str], Optional[str]]) -> bool:
    """The same check for a '(int,java.lang.String)void' signature from the call graph."""
    params, _, returns = signature[1:].rpartition(")")
    types = tuple(_erase(p) for p in split_top_level(params))
    return matches_signature(Method("", "", 0, 0, 0, types, _erase(returns)), wanted)
