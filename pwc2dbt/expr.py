"""Informatica transformation-language expressions -> DuckDB SQL.

parse() builds a small AST; Translator.sql() renders it. Port references are resolved
through a callback, so the caller decides what a name means (an upstream column, an
inlined variable port, ...). Anything that cannot be translated faithfully is rendered
as `null /* TODO(converter): ... */` and recorded in Translator.issues.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

DATE_TYPES = {"date/time", "date", "timestamp"}
STRING_TYPES = {"string", "nstring", "text", "ntext", "varchar2", "varchar", "char", "nchar"}
TODO = "TODO(converter)"
WARNING = "WARNING(converter)"


class ExprError(ValueError):
    pass


# --- AST -------------------------------------------------------------------------


@dataclass(frozen=True)
class Lit:
    sql: str  # already SQL: number, quoted string, null, true/false


@dataclass(frozen=True)
class Ref:
    name: str  # port name, upper-cased (Informatica names are case-insensitive)


@dataclass(frozen=True)
class Param:
    name: str  # $$NAME


@dataclass(frozen=True)
class Call:
    name: str
    args: tuple


@dataclass(frozen=True)
class Unary:
    op: str
    operand: object


@dataclass(frozen=True)
class Binary:
    op: str
    left: object
    right: object


def walk(node):
    """Yield the node and all its descendants."""
    yield node
    match node:
        case Call(_, args):
            for arg in args:
                yield from walk(arg)
        case Unary(_, operand):
            yield from walk(operand)
        case Binary(_, left, right):
            yield from walk(left)
            yield from walk(right)


def refs(node) -> set[str]:
    """Port names referenced anywhere in the expression."""
    match node:
        case Ref(name):
            return {name}
        case Call(_, args):
            return set().union(*map(refs, args)) if args else set()
        case Unary(_, operand):
            return refs(operand)
        case Binary(_, left, right):
            return refs(left) | refs(right)
    return set()


# --- tokenizer / parser ------------------------------------------------------------

_TOKEN = re.compile(
    r"""\s+|--[^\n]*|//[^\n]*
    |(?P<num>\d+\.\d*|\.\d+|\d+)
    |(?P<str>'(?:[^']|'')*')
    |(?P<param>\$\$\w+)
    |(?P<name>[A-Za-z_]\w*)
    |(?P<op>\|\||<>|!=|\^=|<=|>=|[-+*/%=<>(),])
    """,
    re.VERBOSE,
)

# Informatica precedence, lowest first. Unary +, - and NOT bind tighter than every
# binary operator (unlike SQL, where NOT is below comparison).
_BINARY = [
    {"OR"},
    {"AND"},
    {"=", "<>", "!=", "^="},
    {"<", "<=", ">", ">="},
    {"||"},
    {"+", "-"},
    {"*", "/", "%"},
]


def _tokenize(text: str) -> list[str]:
    tokens, pos = [], 0
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m:
            raise ExprError(f"unexpected character {text[pos]!r} at {pos}")
        pos = m.end()
        if m.lastgroup:
            tok = m.group(m.lastgroup)
            tokens.append(tok.upper() if m.lastgroup in ("name", "param") else tok)
    return tokens


class _Parser:
    def __init__(self, text: str):
        self.tokens = _tokenize(text)
        self.i = 0

    def peek(self) -> str | None:
        return self.tokens[self.i] if self.i < len(self.tokens) else None

    def take(self, expected: str | None = None) -> str:
        tok = self.peek()
        if tok is None or (expected and tok != expected):
            raise ExprError(f"expected {expected or 'token'}, got {tok!r}")
        self.i += 1
        return tok

    def parse(self):
        node = self.binary(0)
        if self.peek() is not None:
            raise ExprError(f"unexpected {self.peek()!r}")
        return node

    def binary(self, level: int):
        if level == len(_BINARY):
            return self.unary()
        node = self.binary(level + 1)
        while self.peek() in _BINARY[level]:
            op = self.take()
            node = Binary(op, node, self.binary(level + 1))  # left-associative
        return node

    def unary(self):
        if self.peek() in ("-", "+", "NOT"):
            return Unary(self.take(), self.unary())
        return self.primary()

    def primary(self):
        tok = self.take()
        if tok == "(":
            node = self.binary(0)
            self.take(")")
            return node
        if tok[0].isdigit() or tok[0] == ".":
            return Lit(tok)
        if tok[0] == "'":
            return Lit(tok)
        if tok.startswith("$$"):
            return Param(tok)
        if tok in ("NULL", "TRUE", "FALSE"):
            return Lit(tok.lower())
        if tok[0].isalpha() or tok[0] == "_":
            if self.peek() == "(":
                self.take("(")
                args = []
                if self.peek() == "*":  # COUNT(*)
                    args.append(Lit(self.take()))
                elif self.peek() != ")":
                    args.append(self.binary(0))
                    while self.peek() == ",":
                        self.take(",")
                        args.append(self.binary(0))
                self.take(")")
                return Call(tok, tuple(args))
            return Ref(tok)
        raise ExprError(f"unexpected {tok!r}")


def parse(text: str):
    return _Parser(text).parse()


# --- date formats ------------------------------------------------------------------

# Longest tokens first so 'MONTH' wins over 'MON' and 'HH24' over 'HH'.
_DATE_FORMAT = [
    ("YYYY", "%Y"),
    ("MONTH", "%B"),
    ("HH24", "%H"),
    ("HH12", "%I"),
    ("MON", "%b"),
    ("YY", "%y"),
    ("RR", "%y"),
    ("MM", "%m"),
    ("DD", "%d"),
    ("DY", "%a"),
    ("HH", "%I"),
    ("MI", "%M"),
    ("SS", "%S"),
    ("AM", "%p"),
    ("PM", "%p"),
]
DEFAULT_DATE_FORMAT = "MM/DD/YYYY HH24:MI:SS"
# Only matters for parsing (TO_DATE); formatting a 2-digit year is unambiguous.
_TWO_DIGIT_YEAR = {
    "YY": "2-digit year 'YY': PowerCenter's TO_DATE puts every year in the current century"
    " (69-99 -> 2069-2099); DuckDB's %y maps 69-99 to 1969-1999",
    "RR": "2-digit year 'RR': PowerCenter's TO_DATE pivots at 50 relative to the current"
    " year; DuckDB's %y pivots at 69, so years 50-68 land in a different century",
}


def date_format(fmt: str) -> tuple[str, list[str]]:
    """Informatica date format string -> strftime format, plus caveats."""
    out, notes, i, upper = [], [], 0, fmt.upper()
    while i < len(fmt):
        for token, code in _DATE_FORMAT:
            if upper.startswith(token, i):
                out.append(code)
                if token in ("YY", "RR"):
                    notes.append(_TWO_DIGIT_YEAR[token])
                i += len(token)
                break
        else:
            if fmt[i].isalpha():
                raise ExprError(f"unsupported date format element at {fmt[i:]!r}")
            out.append("%%" if fmt[i] == "%" else fmt[i])
            i += 1
    return "".join(out), notes


# --- translator --------------------------------------------------------------------

_AGGREGATES = {"SUM", "COUNT", "MAX", "MIN", "AVG"}
_PASSTHROUGH = {
    "UPPER": "upper",
    "LOWER": "lower",
    "LTRIM": "ltrim",
    "RTRIM": "rtrim",
    "ABS": "abs",
}
# Date-part format strings (Transformation Language Reference, "Date Format Strings").
_DATE_PARTS = {
    **dict.fromkeys(("Y", "YY", "YYY", "YYYY", "RR"), "year"),
    **dict.fromkeys(("MM", "MON", "MONTH"), "month"),
    **dict.fromkeys(("D", "DD", "DDD", "DAY", "DY", "J"), "day"),
    **dict.fromkeys(("HH", "HH12", "HH24"), "hour"),
    "MI": "minute",
    **dict.fromkeys(("SS", "SSSS"), "second"),
}
_PART_SECONDS = {"day": 86400, "hour": 3600, "minute": 60, "second": 1}


@dataclass
class Translator:
    """Renders AST nodes to SQL.

    resolve:  port name -> SQL (raises KeyError for an unknown port)
    datatype: port name -> PowerCenter datatype, if known
    params:   $$NAME -> (datatype, default value)
    """

    resolve: Callable[[str], str]
    datatype: Callable[[str], str | None] = lambda _name: None
    params: dict[str, tuple[str, str]] = field(default_factory=dict)
    issues: list[str] = field(default_factory=list)

    def translate(self, text: str) -> str:
        try:
            return self.sql(parse(text))
        except ExprError as e:
            return self.todo(f"cannot parse expression ({e}): {' '.join(text.split())}")

    def todo(self, message: str) -> str:
        """Record an untranslatable construct; returns a NULL placeholder with a comment."""
        self.issues.append(f"{TODO}: {message}")
        return f"null /* {TODO}: {message.replace('*/', '* /')} */"

    def type_of(self, node) -> str | None:
        match node:
            case Ref(name):
                return self.datatype(name)
            case Param(name) if name in self.params:
                return self.params[name][0]
            case Lit(text) if text.startswith("'"):
                return "string"
            case Lit(text) if text[0].isdigit() or text[0] == ".":
                return "decimal"
            case Call("TO_DATE", _):
                return "date/time"
            case Call("TRUNC", (arg, *_)) if self.type_of(arg) in DATE_TYPES:
                return "date/time"
        return None

    def sql(self, node) -> str:
        match node:
            case Lit(text):
                return text
            case Ref(name):
                try:
                    return self.resolve(name)
                except KeyError:
                    return self.todo(f"unknown port {name}")
            case Param(name):
                return self._param(name)
            case Unary("NOT", operand):
                return f"not {self._wrap(operand)}"
            case Unary(op, operand):
                return f"{op}{self._wrap(operand)}"
            case Binary("||", left, right):
                # PowerCenter's || ignores a NULL operand but returns NULL when both are NULL;
                # concat() alone would return '' for the latter.
                a, b = self.sql(left), self.sql(right)
                return f"case when {a} is null and {b} is null then null else concat({a}, {b}) end"
            case Binary(op, left, right):
                op = "<>" if op in ("!=", "^=") else op
                return f"{self._wrap(left)} {op.lower()} {self._wrap(right)}"
            case Call(name, args):
                return self._call(name, args)
        raise ExprError(f"unknown node {node!r}")

    def _wrap(self, node) -> str:
        text = self.sql(node)
        return f"({text})" if isinstance(node, Binary | Unary) else text

    def _param(self, name: str) -> str:
        if name not in self.params:
            return self.todo(f"undeclared parameter {name}")
        datatype, default = self.params[name]
        var = name.removeprefix("$$").lower()
        if datatype in DATE_TYPES:
            try:
                iso = datetime.strptime(default, "%m/%d/%Y %H:%M:%S").isoformat(sep=" ")
            except ValueError:
                return self.todo(
                    f"parameter {name} default {default!r} is not MM/DD/YYYY HH24:MI:SS"
                )
            return f'cast(\'{{{{ var("{var}", "{iso}") }}}}\' as timestamp)'
        if datatype in ("string", "nstring", "text"):
            return f'\'{{{{ var("{var}", "{default}") }}}}\''
        return f'{{{{ var("{var}", {default or "none"}) }}}}'

    def _call(self, name: str, args: tuple) -> str:
        n = len(args)
        if name == "IIF" and n in (2, 3):
            cond, then = self.sql(args[0]), self.sql(args[1])
            if n == 2:
                return f"case when {cond} then {then} else {self._iif_default(args[1])} end"
            return f"case when {cond} then {then} else {self.sql(args[2])} end"
        if name == "ISNULL" and n == 1:
            return f"{self._wrap(args[0])} is null"
        if name in _PASSTHROUGH and (n == 1 or (n == 2 and name in ("LTRIM", "RTRIM"))):
            return f"{_PASSTHROUGH[name]}({', '.join(map(self.sql, args))})"
        if name in _AGGREGATES and n in (1, 2):
            agg = f"{name.lower()}({self.sql(args[0])})"
            return agg if n == 1 else f"{agg} filter (where {self.sql(args[1])})"
        if name == "TRUNC" and n in (1, 2):
            return self._trunc(args)
        if name == "DATE_DIFF" and n == 3:
            return self._date_diff(*args)
        if name in ("TO_DATE", "TO_CHAR") and n in (1, 2):
            return self._date_string(name, args)
        return self.todo(f"unsupported function {name}/{n}")

    def _iif_default(self, value1) -> str:
        """IIF(cond, value1) returns 0 / '' / NULL on FALSE, by value1's datatype."""
        datatype = self.type_of(value1)
        if datatype in DATE_TYPES:
            return "null"
        if datatype in STRING_TYPES:
            return "''"
        if datatype is not None:
            return "0"
        self.issues.append("IIF without a false value and unknown value type: emitted NULL")
        return "null"

    def _format_arg(self, node) -> str | None:
        """Value of a string-literal argument (formats must be literals to translate)."""
        if isinstance(node, Lit) and node.sql.startswith("'"):
            return node.sql[1:-1].replace("''", "'")
        return None

    def _trunc(self, args: tuple) -> str:
        arg_type = self.type_of(args[0])
        value = self.sql(args[0])
        if arg_type in DATE_TYPES:
            fmt = self._format_arg(args[1]) if len(args) == 2 else "DD"
            part = _DATE_PARTS.get((fmt or "").upper())
            if part is None or part == "second":
                return self.todo(f"TRUNC(date) with format {fmt!r}")
            return f"date_trunc('{part}', {value})"
        if arg_type is None:
            self.issues.append(f"TRUNC argument type unknown, assumed numeric: {value}")
        return f"trunc({', '.join([value, *map(self.sql, args[1:])])})"

    def _date_diff(self, date1, date2, fmt_node) -> str:
        fmt = (self._format_arg(fmt_node) or "").upper()
        part = _DATE_PARTS.get(fmt)
        if part not in _PART_SECONDS:
            # Months/years are fractional in PowerCenter (e.g. 19/29 of February).
            return self.todo(f"DATE_DIFF with format {fmt!r}")
        # PowerCenter: date1 - date2 as a double, fractional for partial units.
        seconds = _PART_SECONDS[part]
        return f"(epoch({self.sql(date1)}) - epoch({self.sql(date2)})) / {seconds}.0"

    def _date_string(self, name: str, args: tuple) -> str:
        value = self.sql(args[0])
        if name == "TO_CHAR" and self.type_of(args[0]) not in DATE_TYPES:
            if len(args) == 2:
                return self.todo("TO_CHAR(number, format)")
            return f"cast({value} as varchar)"
        fmt = self._format_arg(args[1]) if len(args) == 2 else DEFAULT_DATE_FORMAT
        if fmt is None:
            return self.todo(f"{name} with a non-literal format")
        try:
            strf, notes = date_format(fmt)
        except ExprError as e:
            return self.todo(f"{name}: {e}")
        self.issues.extend(notes)
        func = "strftime" if name == "TO_CHAR" else "strptime"
        return f"{func}({value}, '{strf}')"
