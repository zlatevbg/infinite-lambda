import duckdb
import jinja2
import pytest

from pwc2dbt.expr import (
    TODO,
    WARNING,
    Binary,
    ExprError,
    Issue,
    Ref,
    Translator,
    Unary,
    date_format,
    parse,
    refs,
)

TYPES = {
    "ORDERED_AT": "date/time",
    "LAST_ORDERED_AT": "date/time",
    "PRICE": "decimal",
    "TYPE": "string",
}
PARAMS = {"$$RUN_DATE": ("date/time", "12/31/2025 00:00:00")}


def resolve(name: str) -> str:
    if name == "MISSING":
        raise KeyError(name)
    return name.lower()


def tr() -> Translator:
    return Translator(resolve=resolve, datatype=TYPES.get, params=PARAMS)


def sql(text: str) -> str:
    return tr().translate(text)


def run(sql_text: str):
    """Evaluate a translated scalar expression in DuckDB."""
    return duckdb.sql(f"select {sql_text}").fetchall()[0][0]


# --- parsing / precedence --------------------------------------------------------


def test_arithmetic_precedence_and_left_associativity():
    # documented example: 8 + 5 - 2 * 8 = -3
    assert run(sql("8 + 5 - 2 * 8")) == -3
    assert run(sql("8 + (5 - 2) * 8")) == 32
    assert run(sql("10 - 4 - 3")) == 3


def test_not_binds_tighter_than_comparison():
    # Informatica: NOT A = B  ==  (NOT A) = B, unlike SQL's NOT (A = B)
    assert parse("NOT A = B") == Binary("=", Unary("NOT", Ref("A")), Ref("B"))


def test_and_binds_tighter_than_or():
    assert run(sql("1 = 1 OR 1 = 0 AND 1 = 0")) is True


def test_names_are_case_insensitive_and_comments_ignored():
    assert parse("price -- trailing comment") == Ref("PRICE")


def test_refs_collects_all_ports():
    assert refs(parse("IIF(ISNULL(A), B, C + $$RUN_DATE)")) == {"A", "B", "C"}


def test_count_star():
    assert sql("COUNT(*)") == "count(*)"


@pytest.mark.parametrize("bad", ["IIF(A, B", "A +", "A B", "'unterminated"])
def test_malformed_expressions_raise(bad):
    with pytest.raises(ExprError):
        parse(bad)


def test_malformed_expression_becomes_todo():
    t = tr()
    out = t.translate("IIF(A, B")
    assert out.startswith("null /* TODO(converter): cannot parse expression")
    assert [i.kind for i in t.issues] == [TODO]


# --- functions ---------------------------------------------------------------------


def test_nested_iif():
    expr = "IIF(X <= 30, 3, IIF(X <= 90, 2, 1))"
    t = Translator(resolve=lambda n: "x", params=PARAMS)
    out = t.translate(expr)
    for x, expected in [(10, 3), (60, 2), (200, 1)]:
        assert duckdb.sql(f"select {out} from (select {x} as x)").fetchall()[0][0] == expected


@pytest.mark.parametrize(
    "value1, expected",
    [("'Y'", ""), ("PRICE", 0), ("ORDERED_AT", None)],
)
def test_iif_without_false_value_defaults_by_value1_type(value1, expected):
    # documented: 0 for numeric, '' for string, NULL for date/time
    out = sql(f"IIF(1 = 0, {value1})")
    for port in ("price", "ordered_at"):
        out = out.replace(port, f"null::{'decimal' if port == 'price' else 'timestamp'}")
    assert run(out) == expected


def test_iif_without_false_value_of_unknown_type_is_flagged():
    t = tr()
    assert t.translate("IIF(A = 1, B)") == "case when a = 1 then b else null end"
    assert [i.kind for i in t.issues] == [WARNING]


def test_string_literals_with_commas_and_quotes_survive():
    assert run(sql("IIF(1 = 1, 'a, b', 'it''s')")) == "a, b"
    assert run(sql("IIF(1 = 0, 'a, b', 'it''s')")) == "it's"


def test_isnull_and_trim_upper():
    out = sql("IIF(UPPER(LTRIM(RTRIM(TYPE))) = 'JAFFLE', 1, 0)")
    assert out == "case when upper(ltrim(rtrim(type))) = 'JAFFLE' then 1 else 0 end"
    assert run(sql("ISNULL(NULL)")) is True


def test_not_equal_variants():
    assert sql("A != B") == sql("A ^= B") == "a <> b"


def test_aggregate_with_filter_condition():
    assert sql("SUM(PRICE, PRICE > 0)") == "sum(price) filter (where price > 0)"


def test_concat_ignores_single_null_but_both_null_is_null():
    # documented: 'alpha' || NULL = 'alpha'; NULL || NULL = NULL
    assert run(sql("'a' || NULL")) == "a"
    assert run(sql("NULL || 'b'")) == "b"
    assert run(sql("NULL || NULL")) is None


def test_trunc_dispatches_on_argument_type():
    assert sql("TRUNC(ORDERED_AT)") == "date_trunc('day', ordered_at)"
    assert sql("TRUNC(ORDERED_AT, 'MM')") == "date_trunc('month', ordered_at)"
    assert sql("TRUNC(ORDERED_AT, 'MON')") == "date_trunc('month', ordered_at)"
    assert sql("TRUNC(ORDERED_AT, 'Y')") == "date_trunc('year', ordered_at)"
    assert sql("TRUNC(PRICE, 2)") == "trunc(price, 2)"


def test_trunc_of_unknown_type_is_flagged():
    t = tr()
    t.translate("TRUNC(SOMETHING)")
    assert any("TRUNC argument type unknown" in i.message for i in t.issues)


def test_date_diff_is_date1_minus_date2_in_fractional_days():
    t = Translator(resolve=lambda n: "timestamp '2024-09-01 12:00:00'", params=PARAMS)
    out = t.translate("DATE_DIFF($$RUN_DATE, LAST_ORDERED_AT, 'DD')")
    # dbt would render the var() default; substitute it for the test
    out = out.replace('{{ var("run_date", "2025-12-31 00:00:00") }}', "2025-12-31 00:00:00")
    assert run(out) == pytest.approx(485.5)


def test_date_diff_documented_example_and_format_aliases():
    # documented: DATE_DIFF(Jan 1 1997 00:00, Mar 29 1997 12:00, 'HH') = -2100
    t = Translator(
        resolve=lambda n: {
            "A": "timestamp '1997-01-01 00:00:00'",
            "B": "timestamp '1997-03-29 12:00:00'",
        }[n]
    )
    for fmt in ("HH", "HH12", "HH24"):
        assert run(t.translate(f"DATE_DIFF(A, B, '{fmt}')")) == -2100


def test_date_diff_months_is_todo():
    assert "TODO(converter)" in sql("DATE_DIFF(ORDERED_AT, LAST_ORDERED_AT, 'MM')")


def test_run_date_parameter_becomes_dbt_var_with_xml_default():
    assert sql("$$RUN_DATE") == (
        'cast(\'{{ var("run_date", "2025-12-31 00:00:00") }}\' as timestamp)'
    )


def test_undeclared_parameter_is_todo():
    assert "TODO(converter): undeclared parameter $$NOPE" in sql("$$NOPE")


def test_to_char_to_date_round_trip_truncates_to_day():
    t = tr()
    out = t.translate("TO_DATE(TO_CHAR(ORDERED_AT, 'DD-MM-YY'), 'DD-MM-YY')")
    assert out == "strptime(strftime(ordered_at, '%d-%m-%y'), '%d-%m-%y')"
    assert any("2-digit year" in i.message for i in t.issues)
    value = run(out.replace("ordered_at", "timestamp '2024-09-01 15:01:00'"))
    assert str(value) == "2024-09-01 00:00:00"


def test_to_date_default_format():
    assert sql("TO_DATE('12/31/2025 00:00:00')") == (
        "strptime('12/31/2025 00:00:00', '%m/%d/%Y %H:%M:%S')"
    )


def test_to_char_of_number_is_cast():
    assert sql("TO_CHAR(PRICE)") == "cast(price as varchar)"


def test_date_format_tokens():
    assert date_format("YYYY-MM-DD HH24:MI:SS")[0] == "%Y-%m-%d %H:%M:%S"
    assert date_format("DD MONTH YYYY")[0] == "%d %B %Y"
    with pytest.raises(ExprError):
        date_format("Q")


# --- unsupported -------------------------------------------------------------------


def test_unknown_function_is_todo_naming_it():
    t = tr()
    out = t.translate("LOOKUP(A, B)")
    assert out == "null /* TODO(converter): unsupported function LOOKUP/2 */"
    assert t.issues == [Issue(TODO, "", "unsupported function LOOKUP/2")]


def test_unknown_port_is_todo():
    assert "TODO(converter): unknown port MISSING" in sql("MISSING + 1")


def rendered(text: str, params: dict, types: dict | None = None):
    """Translate, render the dbt var() defaults with Jinja, and evaluate in DuckDB."""
    t = Translator(resolve=resolve, datatype=(types or {}).get, params=params)
    return run(jinja2.Template(t.translate(text)).render(var=lambda name, default: default))


def test_numeric_parameter_without_default_renders_as_null():
    assert rendered("$$LIMIT + 1", {"$$LIMIT": ("integer", "")}) is None


def test_string_parameter_default_with_quotes_survives_jinja_and_sql():
    value = """it's "x" \\ y"""
    assert rendered("$$NAME", {"$$NAME": ("ntext", value)}) == value


def test_concatenation_chain_keeps_null_semantics_and_grows_linearly():
    assert run(sql("'a' || NULL || 'c'")) == "ac"
    assert run(sql("NULL || NULL || NULL")) is None
    twelve = " || ".join(f"P{i}" for i in range(12))
    # nested pairwise CASEs doubled per operand: 155 KB for 12 operands
    assert len(sql(twelve)) < 1000


def test_datatype_family_ignores_letter_case():
    # IIF without a false value returns '' for a string port, whatever case the type has
    t = Translator(resolve={"S": "'x'"}.__getitem__, datatype={"S": "String"}.get)
    assert run(t.translate("IIF(FALSE, S)")) == ""


def test_session_time_variables_are_the_current_timestamp():
    assert sql("SYSDATE") == "current_timestamp"
    assert sql("SESSSTARTTIME") == "current_timestamp"


def test_literal_with_jinja_delimiters_keeps_its_value_after_dbt_renders_it():
    text = "'{{ a }} {% b %} {# c #}'"
    rendered = jinja2.Environment().from_string(sql(text)).render()
    assert run(rendered) == "{{ a }} {% b %} {# c #}"


# --- gaps found by mutation testing ------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("IIF(1 = 1 OR 1 = 0, 1, 0)", 1),
        ("IIF(1 = 0, FALSE, 1 = 0 OR 1 = 1)", True),
        ("(1 = 0 OR 1 = 1) AND 1 = 1", True),
    ],
)
def test_or_inside_function_arguments_and_parentheses(text, expected):
    assert run(sql(text)) == expected


@pytest.mark.parametrize(
    "text",
    [
        "DECODE(TYPE, 'a', 'DD')",  # three arguments ending in a date part: not DATE_DIFF
        "MAX(COUNT(PRICE))",  # nested aggregate
        "UPPER(TYPE, TYPE)",
        "TO_CHAR(PRICE, '99')",
        "TRUNC(ORDERED_AT, 'SS')",
    ],
)
def test_unsupported_call_shapes_are_todo(text):
    t = tr()
    t.translate(text)
    assert [i.kind for i in t.issues] == [TODO]


def test_aggregate_of_a_scalar_function_is_not_a_nested_aggregate():
    t = tr()
    assert t.translate("SUM(ABS(PRICE))") == "sum(abs(price))"
    assert t.issues == []


def test_trim_characters_and_negative_trunc_precision():
    assert run(sql("LTRIM('xxab', 'x')")) == "ab"
    assert run(sql("TRUNC(1234.5, -2)")) == 1200


@pytest.mark.parametrize(
    "value1, default",
    [
        *((v, "''") for v in ("UPPER(TYPE)", "TO_CHAR(PRICE)", "TYPE || 'x'")),
        *((v, "0") for v in ("PRICE + 1", "-PRICE", "ABS(PRICE)", "TRUNC(PRICE)", "1.5")),
        ("IIF(1 = 1, UPPER(TYPE), PRICE)", "''"),  # the first branch whose type is known
        ("IIF(1 = 1, A, PRICE)", "0"),
        # dates default to NULL, known: no warning
        *((v, "null") for v in ("SYSDATE", "TRUNC(ORDERED_AT)", "TO_DATE(TYPE)", "$$RUN_DATE")),
    ],
)
def test_iif_without_false_value_defaults_by_the_type_of_any_expression(value1, default):
    t = tr()
    assert t.translate(f"IIF(1 = 0, {value1})").endswith(f" else {default} end")
    assert t.issues == []


def test_refs_reach_through_unary_operators():
    assert refs(parse("-A + NOT B")) == {"A", "B"}


def test_percent_in_a_date_format_is_literal():
    assert date_format("YYYY%") == ("%Y%%", [])


def test_issue_text_names_the_instance_when_known():
    assert str(Issue(TODO, "EXP", "x")) == "TODO(converter): EXP: x"
    assert str(Issue(TODO, "", "x")) == "TODO(converter): x"
