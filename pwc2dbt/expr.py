"""Informatica transformation-language expressions -> DuckDB SQL.

parse() builds a small AST; Translator.sql() renders it. Port references are resolved
through a callback, so the caller decides what a name means (an upstream column, an
inlined variable port, ...). Anything that cannot be translated faithfully is rendered
as `null /* TODO(converter): ... */` and reported through Translator.on_issue.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

TODO = "TODO(converter)"
WARNING = "WARNING(converter)"

STRING, NUMBER, DATE = "string", "number", "date"
# PowerCenter transformation datatypes and the Oracle types of source/target definitions.
_FAMILIES = {
    **dict.fromkeys(
        ("string", "nstring", "text", "ntext", "varchar2", "nvarchar2", "varchar", "char", "nchar"),
        STRING,
    ),
    **dict.fromkeys(
        ("decimal", "double", "integer", "bigint", "small integer", "smallint", "int", "real")
        + ("float", "number", "number(p,s)", "numeric"),
        NUMBER,
    ),
    **dict.fromkeys(("date/time", "date", "timestamp"), DATE),
}


def type_family(datatype: str | None) -> str | None:
    """STRING, NUMBER or DATE for a datatype (any letter case); None if unknown."""
    return _FAMILIES.get((datatype or "").lower())


@dataclass(frozen=True)
class Issue:
    kind: str  # TODO (not translated) or WARNING (translated, but check it)
    instance: str  # transformation instance; empty when raised outside a mapping
    message: str

    def __str__(self) -> str:
        where = f"{self.instance}: " if self.instance else ""
        return f"{self.kind}: {where}{self.message}"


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


Node = Lit | Ref | Param | Call | Unary | Binary
EQUALITY = {"=", "<>", "!=", "^="}


def walk(node: Node | None):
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


def refs(node: Node | None) -> set[str]:
    """Port names referenced anywhere in the expression."""
    return {n.name for n in walk(node) if isinstance(n, Ref)}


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
    EQUALITY,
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
        if tok[0].isdigit() or tok[0] in ".'":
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


def parse(text: str) -> Node:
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

AGGREGATES = {"SUM", "COUNT", "MAX", "MIN", "AVG"}
_PASSTHROUGH = {"UPPER", "LOWER", "LTRIM", "RTRIM", "ABS"}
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
# Built-in variables: the session's start time in PowerCenter, the query's in DuckDB.
_BUILTINS = {"SYSDATE": "current_timestamp", "SESSSTARTTIME": "current_timestamp"}


@dataclass
class Translator:
    """Renders AST nodes to SQL.

    resolve:  port name -> SQL (raises KeyError for an unknown port)
    datatype: port name -> PowerCenter datatype, if known
    params:   $$NAME -> (datatype, default value)
    on_issue: called with (kind, message); by default issues are collected in .issues
    """

    resolve: Callable[[str], str]
    datatype: Callable[[str], str | None] = lambda _name: None
    params: dict[str, tuple[str, str]] = field(default_factory=dict)
    on_issue: Callable[[str, str], None] | None = None
    issues: list[Issue] = field(default_factory=list)

    def report(self, kind: str, message: str) -> None:
        if self.on_issue is None:
            self.issues.append(Issue(kind, "", message))
        else:
            self.on_issue(kind, message)

    def warn(self, message: str) -> None:
        self.report(WARNING, message)

    def translate(self, text: str) -> str:
        try:
            return self.sql(parse(text))
        except ExprError as e:
            return self.todo(f"cannot parse expression ({e}): {' '.join(text.split())}")

    def todo(self, message: str) -> str:
        """Record an untranslatable construct; returns a NULL placeholder with a comment."""
        self.report(TODO, message)
        # a comment closer would end the comment; a Jinja opener breaks dbt's compile
        safe = message.replace("*/", "* /").replace("{", "{ ")
        return f"null /* {TODO}: {safe} */"

    def type_of(self, node: Node) -> str | None:
        """STRING / NUMBER / DATE of an expression, when it can be told."""
        match node:
            case Ref(name) if name in _BUILTINS:
                return DATE
            case Ref(name):
                return type_family(self.datatype(name))
            case Param(name) if name in self.params:
                return type_family(self.params[name][0])
            case Lit(text) if text.startswith("'"):
                return STRING
            case Lit():
                return NUMBER if _is_number(node) else None
            case Unary("-" | "+"):
                return NUMBER
            case Binary("||"):
                return STRING
            case Binary("+" | "-" | "*" | "/" | "%"):
                return NUMBER
            case Call("TO_DATE", _):
                return DATE
            case Call("TO_CHAR", _) | Call("UPPER" | "LOWER" | "LTRIM" | "RTRIM", _):
                return STRING
            case Call("SUM" | "AVG" | "COUNT" | "DATE_DIFF" | "ABS", _):
                return NUMBER
            case Call("TRUNC" | "MIN" | "MAX", (arg, *_)):
                return self.type_of(arg) or (NUMBER if node.name == "TRUNC" else None)
            case Call("IIF", (_, *values)):
                return next((f for v in values if (f := self.type_of(v))), None)
        return None

    def sql(self, node: Node) -> str:
        match node:
            case Lit(text) if "{" in text:
                # dbt renders the model with Jinja: never let a literal open {{, {% or {#
                return "(" + text.replace("{", "{' || '") + ")"
            case Lit(text):
                return text
            case Ref(name) if name in _BUILTINS:
                return _BUILTINS[name]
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
            case Binary("||"):
                # PowerCenter's || ignores NULL operands but returns NULL when all are NULL;
                # concat() alone would return ''. A chain is flattened so each operand is
                # written twice, not once per nesting level.
                parts = [self.sql(n) for n in _concat_operands(node)]
                all_null = " and ".join(f"{p} is null" for p in parts)
                return f"case when {all_null} then null else concat({', '.join(parts)}) end"
            case Binary(op, left, right):
                op = "<>" if op in EQUALITY - {"="} else op
                return f"{self._wrap(left)} {op.lower()} {self._wrap(right)}"
            case Call(name, args):
                return self._call(name, args)
        raise AssertionError(f"unknown node {node!r}")

    def _wrap(self, node: Node) -> str:
        text = self.sql(node)
        return f"({text})" if isinstance(node, Binary | Unary) else text

    def _param(self, name: str) -> str:
        if name not in self.params:
            return self.todo(f"undeclared parameter {name}")
        datatype, default = self.params[name]
        var = name.removeprefix("$$").lower()
        family = type_family(datatype)
        if family == DATE:
            try:
                iso = datetime.strptime(default, "%m/%d/%Y %H:%M:%S").isoformat(sep=" ")
            except ValueError:
                return self.todo(
                    f"parameter {name} default {default!r} is not MM/DD/YYYY HH24:MI:SS"
                )
            return f'cast(\'{{{{ var("{var}", "{iso}") }}}}\' as timestamp)'
        if family == STRING:
            # the default is a Jinja string literal inside a SQL string literal
            quoted = default.replace("\\", "\\\\").replace('"', '\\"').replace("'", "''")
            return f'\'{{{{ var("{var}", "{quoted}") }}}}\''
        if not re.fullmatch(r"[-+]?(\d+\.?\d*|\.\d+)", default):
            if default:
                return self.todo(f"parameter {name} default {default!r} is not a number")
            default = "null"
        return f'{{{{ var("{var}", "{default}") }}}}'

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
            return f"{name.lower()}({', '.join(map(self.sql, args))})"
        if name in AGGREGATES and n in (1, 2):
            if any(isinstance(c, Call) and c.name in AGGREGATES for a in args for c in walk(a)):
                # PowerCenter aggregates per group, then the outer function over the groups
                return self.todo(f"nested aggregate in {name}")
            agg = f"{name.lower()}({self.sql(args[0])})"
            return agg if n == 1 else f"{agg} filter (where {self.sql(args[1])})"
        if name == "TRUNC" and n in (1, 2):
            return self._trunc(args)
        if name == "DATE_DIFF" and n == 3:
            return self._date_diff(*args)
        if name in ("TO_DATE", "TO_CHAR") and n in (1, 2):
            return self._date_string(name, args)
        return self.todo(f"unsupported function {name}/{n}")

    def _iif_default(self, value1: Node) -> str:
        """IIF(cond, value1) returns 0 / '' / NULL on FALSE, by value1's datatype."""
        family = self.type_of(value1)
        if family is None:
            self.warn("IIF without a false value and unknown value type: emitted NULL")
        return {STRING: "''", NUMBER: "0"}.get(family, "null")

    @staticmethod
    def _format_arg(node: Node) -> str | None:
        """Value of a string-literal argument (formats must be literals to translate)."""
        if isinstance(node, Lit) and node.sql.startswith("'"):
            return node.sql[1:-1].replace("''", "'")
        return None

    def _trunc(self, args: tuple) -> str:
        arg_type = self.type_of(args[0])
        value = self.sql(args[0])
        if arg_type == DATE:
            fmt = self._format_arg(args[1]) if len(args) == 2 else "DD"
            part = _DATE_PARTS.get((fmt or "").upper())
            if part is None or part == "second":
                return self.todo(f"TRUNC(date) with format {fmt!r}")
            return f"date_trunc('{part}', {value})"
        if len(args) == 2 and not _is_number(args[1]):
            return self.todo("TRUNC(number, precision) with a non-literal precision")
        if arg_type is None:
            self.warn(f"TRUNC argument type unknown, assumed numeric: {value}")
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
        if name == "TO_CHAR" and self.type_of(args[0]) != DATE:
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
        for note in notes:
            self.warn(note)
        func = "strftime" if name == "TO_CHAR" else "strptime"
        return f"{func}({value}, '{strf}')"


def _is_number(node: Node) -> bool:
    match node:
        case Lit(text):
            return text[0].isdigit() or text[0] == "."
        case Unary("-" | "+", operand):
            return _is_number(operand)
    return False


def _concat_operands(node: Node) -> list[Node]:
    if isinstance(node, Binary) and node.op == "||":
        return _concat_operands(node.left) + _concat_operands(node.right)
    return [node]
