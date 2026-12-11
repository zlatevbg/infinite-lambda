"""Fuzz the expression translator with well-typed Informatica expressions.

Property: the translator never raises; its output always renders as Jinja (as dbt
compiles it: a broken template fails the whole project); and it binds in DuckDB
(EXPLAIN) unless it contains a TODO, which already says the model needs a human. Only
the types are generated correctly; values (e.g. a date string matching its format) are
not, and do not matter to EXPLAIN. What EXPLAIN cannot see is wrong results: the other
tests run SQL for values.
"""

import duckdb
import jinja2
import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from pwc2dbt.expr import TODO, Translator

# deep expressions are wanted; their repr in Hypothesis' report is just large
pytestmark = pytest.mark.filterwarnings("ignore:Generating overly large repr")

COLUMNS = {"S": ("string", "varchar"), "N": ("decimal", "decimal(15, 2)")}
COLUMNS |= {"I": ("integer", "integer"), "D": ("date/time", "timestamp")}
PARAMS = {
    "$$NUM": ("decimal", "5"),
    "$$STR": ("string", "it's {{ x }}"),
    "$$DATE": ("date/time", "01/02/2024 00:00:00"),
}

con = duckdb.connect()
con.execute(f"create table t ({', '.join(f'{c} {sql}' for c, (_, sql) in COLUMNS.items())})")


def render(text: str) -> str:
    def resolve(name: str) -> str:
        if name not in COLUMNS:
            raise KeyError(name)
        return f"t.{name.lower()}"

    translator = Translator(resolve, lambda n: COLUMNS.get(n, (None,))[0], PARAMS)
    sql = translator.translate(text)
    return jinja2.Environment().from_string(sql).render(var=lambda _name, default: default)


def check(text: str) -> None:
    rendered = render(text)
    if TODO in rendered:
        return
    try:
        con.execute(f"explain select {rendered} as x from t")
    except duckdb.Error as e:
        raise AssertionError(f"{text}\n-> {rendered}\n{e}") from None


# --- generators: each returns Informatica expression text of one type ---------------


def call(name, *args):
    return st.tuples(*args).map(lambda a: f"{name}({', '.join(a)})")


def infix(left, ops, right):
    return st.tuples(left, st.sampled_from(ops), right).map(lambda t: f"({t[0]}) {t[1]} ({t[2]})")


def quoted(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


# string literals with quotes and with what Jinja, SQL comments and the parser treat specially
string_lit = st.text(alphabet="ab ,'()|*/-{}%#$", max_size=6).map(quoted)
number_lit = st.integers(0, 10**6).map(str) | st.sampled_from(["1.5", ".5", "0.0"])
date_format = st.lists(
    st.sampled_from(
        ["YYYY", "MONTH", "HH24", "HH12", "MON", "YY", "RR", "MM", "DD", "DY", "MI", "SS", "AM"]
        + ["-", "/", " ", ":", "."]
    ),
    min_size=1,
    max_size=6,
).map("".join) | st.sampled_from(["Q", "WW", "dd-mm-yyyy"])
date_part = st.sampled_from(
    ["YYYY", "Y", "RR", "MM", "MON", "DD", "D", "HH24", "HH", "MI", "SS", "Q"]
)

number = st.deferred(
    lambda: st.one_of(
        number_lit,
        st.sampled_from(["N", "I", "$$NUM", "NULL"]),
        number.map(lambda x: f"-({x})"),
        infix(number, ["+", "-", "*", "/", "%"], number),
        call("ABS", number),
        call("TRUNC", number),
        call("TRUNC", number, st.sampled_from(["0", "2", "I"])),
        call("IIF", boolean, number, number),
        call("IIF", boolean, number),
        call("DATE_DIFF", date, date, date_part.map(quoted)),
    )
)
string = st.deferred(
    lambda: st.one_of(
        string_lit,
        st.sampled_from(["S", "$$STR", "NULL"]),
        infix(string, ["||"], string),
        *(call(f, string) for f in ("UPPER", "LOWER", "LTRIM", "RTRIM")),
        call("LTRIM", string, string),
        call("IIF", boolean, string, string),
        call("IIF", boolean, string),
        call("TO_CHAR", date),
        call("TO_CHAR", date, date_format.map(quoted)),
        call("TO_CHAR", number),
    )
)
date = st.deferred(
    lambda: st.one_of(
        st.sampled_from(["D", "SYSDATE", "SESSSTARTTIME", "$$DATE"]),
        call("TO_DATE", string),
        call("TO_DATE", string, date_format.map(quoted)),
        call("TRUNC", date),
        call("TRUNC", date, date_part.map(quoted)),
        call("IIF", boolean, date, date),
        call("IIF", boolean, date),
    )
)
boolean = st.deferred(
    lambda: st.one_of(
        st.sampled_from(["TRUE", "FALSE"]),
        *(
            infix(t, ["=", "<>", "!=", "^=", "<", "<=", ">", ">="], t)
            for t in (number, string, date)
        ),
        infix(boolean, ["AND", "OR"], boolean),
        boolean.map(lambda b: f"NOT ({b})"),
        call("ISNULL", st.one_of(number, string, date)),
    )
)

# Aggregator context: aggregates over row expressions, nested one level as Informatica
# allows (e.g. MAX(COUNT(x))), combined with arithmetic.
numeric_aggregate = st.one_of(
    *(call(f, number) for f in ("SUM", "AVG", "MIN", "MAX")),
    call("COUNT", st.one_of(number, string, date)),
    st.just("COUNT(*)"),
    call("COUNT", number, boolean),
    call("SUM", number, boolean),
)
other_aggregate = st.one_of(*(call(f, t) for f in ("MIN", "MAX") for t in (string, date)))
aggregate = st.deferred(
    lambda: st.one_of(
        numeric_aggregate,
        other_aggregate,
        number_lit,
        *(call(f, numeric_aggregate) for f in ("SUM", "AVG", "MIN", "MAX", "COUNT")),
        *(call(f, other_aggregate) for f in ("MIN", "MAX", "COUNT")),
        infix(numeric_aggregate, ["+", "-", "*", "/"], numeric_aggregate),
    )
)


# what the fuzzer found, kept as fixed examples
@example("TRUNC(1.5, I)")  # DuckDB's trunc() needs a constant precision
@example("TRUNC(SYSDATE)")  # a date unknown to type_of was truncated as a number
@example("TRUNC(IIF(TRUE, D, D))")
@example("'{{ x }}' || '{% if %}'")  # a literal opening a Jinja block broke dbt's compile
@settings(max_examples=400, deadline=None)
@given(st.one_of(number, string, date, boolean))
def test_row_expression_translates_to_valid_sql(text):
    check(text)


@example("SUM(COUNT(*))")  # nested aggregates were emitted as invalid SQL
@settings(max_examples=200, deadline=None)
@given(aggregate)
def test_aggregate_expression_translates_to_valid_sql(text):
    check(text)


@example("{{{")  # quoted in a TODO comment, it broke dbt's compile
@settings(max_examples=400, deadline=None)
@given(st.text(alphabet="SNID$()',|*/-+<>=!^{}%# \n0123456789.aBdTRUNCIF", max_size=40))
def test_any_text_translates_or_is_todo_and_renders(text):
    render(text)
