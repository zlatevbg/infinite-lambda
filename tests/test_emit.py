"""Per-transformation behaviour: build a tiny mapping, generate the model, run it in DuckDB
against small tables and check the rows (not the SQL text)."""

import re

import duckdb
import pytest

from pwc2dbt.emit import build_models, sql_type
from pwc2dbt.model import parse

STR = ("varchar2", 50, 0)
NUM = ("number(p,s)", 12, 2)


def _port(name, porttype="INPUT/OUTPUT", dt="string", expr=None, **extra):
    attrs = {"NAME": name, "PORTTYPE": porttype, "DATATYPE": dt, "PRECISION": "20", "SCALE": "2"}
    if expr is not None:
        attrs["EXPRESSION"] = expr
    attrs.update(extra)
    return "<TRANSFORMFIELD " + " ".join(f'{k}="{_esc(v)}"' for k, v in attrs.items()) + "/>"


def _esc(v):
    return (
        str(v)
        .replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _table(tag, name, fields):
    field_tag = "SOURCEFIELD" if tag == "SOURCE" else "TARGETFIELD"
    rows = "".join(
        f'<{field_tag} NAME="{f}" DATATYPE="{dt}" PRECISION="{p}" SCALE="{s}" NULLABLE="NULL"/>'
        for f, (dt, p, s) in fields.items()
    )
    return f'<{tag} NAME="{name}" OWNERNAME="RAW">{rows}</{tag}>'


class Mapping:
    """Builder for a one-mapping export. Every source gets a Source Qualifier SQ_<name>
    with the same ports; connectors are written 'FROM.FIELD -> TO.FIELD'."""

    def __init__(self):
        self.sources, self.targets, self.trans, self.conns = {}, {}, [], []
        self.target_instances = {}  # instance name -> target table

    def source(self, name, **fields):
        self.sources[name] = fields
        ports = "".join(_port(f) for f in fields)
        self.trans.append(
            f'<TRANSFORMATION NAME="SQ_{name}" TYPE="Source Qualifier">{ports}</TRANSFORMATION>'
        )
        self.conns += [f"{name}.{f} -> SQ_{name}.{f}" for f in fields]
        return self

    def target(self, name, instance=None, **fields):
        self.targets[name] = fields
        self.target_instances[instance or name] = name
        return self

    def t(self, name, type_, ports, attrs=None, groups="", deps=None):
        a = "".join(
            f'<TABLEATTRIBUTE NAME="{k}" VALUE="{_esc(v)}"/>' for k, v in (attrs or {}).items()
        )
        d = "".join(
            f'<FIELDDEPENDENCY INPUTFIELD="{i}" OUTPUTFIELD="{o}"/>'
            for i, o in (deps or {}).items()
        )
        self.trans.append(
            f'<TRANSFORMATION NAME="{name}" TYPE="{type_}">{"".join(ports)}{a}{groups}{d}</TRANSFORMATION>'
        )
        return self

    def connect(self, *specs):
        self.conns += specs
        return self

    def xml(self):
        inst = [
            f'<INSTANCE NAME="{n}" TRANSFORMATION_NAME="{n}" TYPE="SOURCE"/>' for n in self.sources
        ]
        inst += [
            f'<INSTANCE NAME="{i}" TRANSFORMATION_NAME="{n}" TYPE="TARGET"/>'
            for i, n in self.target_instances.items()
        ]
        for t in self.trans:
            n = re.search(r'NAME="([^"]+)"', t).group(1)
            assoc = f'<ASSOCIATED_SOURCE_INSTANCE NAME="{n[3:]}"/>' if n.startswith("SQ_") else ""
            inst.append(
                f'<INSTANCE NAME="{n}" TRANSFORMATION_NAME="{n}" TYPE="TRANSFORMATION">{assoc}</INSTANCE>'
            )
        conns = []
        for spec in self.conns:
            (fi, ff), (ti, tf) = (s.strip().split(".") for s in spec.split("->"))
            conns.append(
                f'<CONNECTOR FROMINSTANCE="{fi}" FROMFIELD="{ff}" TOINSTANCE="{ti}" TOFIELD="{tf}"/>'
            )
        return (
            '<POWERMART><REPOSITORY NAME="R"><FOLDER NAME="F">'
            + "".join(_table("SOURCE", n, f) for n, f in self.sources.items())
            + "".join(_table("TARGET", n, f) for n, f in self.targets.items())
            + '<MAPPING NAME="m_T">'
            + "".join(self.trans + inst + conns)
            + "</MAPPING></FOLDER></REPOSITORY></POWERMART>"
        )


def generate(tmp_path, mapping):
    path = tmp_path / "m.xml"
    path.write_text(mapping.xml())
    (folder,) = parse(str(path))
    return {m.name: m for m in build_models(folder)}


def run(mapping, model, **tables):
    """Execute a generated model against in-memory tables {name: rows}, typed from the
    mapping's source definitions (as the seeds are)."""
    con = duckdb.connect()
    for name, rows in tables.items():
        fields = mapping.sources[name.upper()]
        cols = [f"{f.lower()} {sql_type(*t)}" for f, t in fields.items()]
        con.execute(f"create table {name} ({', '.join(cols)})")
        if rows:
            con.executemany(f"insert into {name} values ({', '.join('?' * len(cols))})", rows)
    sql = re.sub(r"\{\{ (?:source\('\w+', |ref\()'(\w+)'\) \}\}", r"\1", model.sql)
    return sorted(con.sql(sql).fetchall(), key=repr)


# --- tests -------------------------------------------------------------------------


def test_expression_renames_computes_and_casts_to_target_type(tmp_path):
    m = (
        Mapping()
        .source("RAW_P", SKU=STR, PRICE=NUM)
        .target("P", PRODUCT_ID=STR, PRICE=NUM)
        .t(
            "EXP",
            "Expression",
            [
                _port("SKU", "INPUT"),
                _port("PRICE_IN", "INPUT", "decimal"),
                _port("PRODUCT_ID", "OUTPUT", expr="SKU"),
                _port("v_P", "LOCAL VARIABLE", "decimal", expr="PRICE_IN / 3"),
                _port("PRICE", "OUTPUT", "decimal", expr="v_P"),
            ],
        )
        .connect("SQ_RAW_P.SKU -> EXP.SKU", "SQ_RAW_P.PRICE -> EXP.PRICE_IN")
        .connect("EXP.PRODUCT_ID -> P.PRODUCT_ID", "EXP.PRICE -> P.PRICE")
    )
    model = generate(tmp_path, m)["p"]
    rows = run(m, model, raw_p=[("A", "100")])
    assert [(r[0], str(r[1])) for r in rows] == [("A", "33.33")]  # NUMBER(12,2) rounding
    assert model.issues == []


def test_filter_drops_rows_where_condition_is_false_or_null(tmp_path):
    m = (
        Mapping()
        .source("RAW", ID=STR)
        .target("T", ID=STR)
        .t("FIL", "Filter", [_port("ID")], {"Filter Condition": "NOT ISNULL(ID) AND ID <> 'x'"})
        .connect("SQ_RAW.ID -> FIL.ID", "FIL.ID -> T.ID")
    )
    rows = run(m, generate(tmp_path, m)["t"], raw=[("a",), ("x",), (None,)])
    assert rows == [("a",)]


def _join_mapping(join_type):
    return (
        Mapping()
        .source("D", K=STR, DV=STR)
        .source("M", K=STR, MV=STR)
        .target("T", DV=STR, MV=STR)
        .t(
            "JNR",
            "Joiner",
            [
                _port("K"),
                _port("DV"),
                _port("K1", "INPUT/OUTPUT/MASTER"),
                _port("MV", "INPUT/OUTPUT/MASTER"),
            ],
            {"Join Type": join_type, "Join Condition": "K = K1"},
        )
        .connect("SQ_D.K -> JNR.K", "SQ_D.DV -> JNR.DV", "SQ_M.K -> JNR.K1", "SQ_M.MV -> JNR.MV")
        .connect("JNR.DV -> T.DV", "JNR.MV -> T.MV")
    )


JOIN_DATA = {
    "d": [("1", "d1"), ("2", "d2")],
    "m": [("1", "m1"), ("3", "m3")],
}


@pytest.mark.parametrize(
    "join_type, expected",
    [
        ("Normal Join", [("d1", "m1")]),
        # master outer: all detail rows, unmatched master rows dropped
        ("Master Outer Join", [("d1", "m1"), ("d2", None)]),
        ("Detail Outer Join", [("d1", "m1"), (None, "m3")]),
        ("Full Outer Join", [("d1", "m1"), ("d2", None), (None, "m3")]),
    ],
)
def test_joiner_types_follow_master_detail_semantics(tmp_path, join_type, expected):
    m = _join_mapping(join_type)
    rows = run(m, generate(tmp_path, m)["t"], **JOIN_DATA)
    assert rows == sorted(expected, key=repr)


def test_aggregator_groups_and_flags_pass_through_ports(tmp_path):
    m = (
        Mapping()
        .source("RAW", G=STR, V=NUM, X=STR)
        .target("T", G=STR, TOTAL=NUM, N=NUM, X=STR)
        .t(
            "AGG",
            "Aggregator",
            [
                _port("G", expr="G", EXPRESSIONTYPE="GROUPBY"),
                _port("V", "INPUT", "decimal"),
                _port("X", expr="X"),
                _port("TOTAL", "OUTPUT", "decimal", expr="SUM(V)"),
                _port("N", "OUTPUT", "decimal", expr="COUNT(V, V > 1)"),
            ],
        )
        .connect("SQ_RAW.G -> AGG.G", "SQ_RAW.V -> AGG.V", "SQ_RAW.X -> AGG.X")
        .connect("AGG.G -> T.G", "AGG.TOTAL -> T.TOTAL", "AGG.N -> T.N", "AGG.X -> T.X")
    )
    model = generate(tmp_path, m)["t"]
    rows = run(m, model, raw=[("a", "1", "p"), ("a", "2", "p"), ("b", "5", "q")])
    assert [(g, float(t), float(n), x) for g, t, n, x in rows] == [
        ("a", 3, 1, "p"),
        ("b", 5, 1, "q"),
    ]
    assert any("X is neither grouped nor aggregated" in i for i in model.issues)


def _router_mapping(connect_default):
    groups = (
        '<GROUP NAME="INPUT" TYPE="INPUT"/>'
        '<GROUP NAME="BIG" TYPE="OUTPUT" EXPRESSION="V &gt;= 10"/>'
        '<GROUP NAME="ODD" TYPE="OUTPUT" EXPRESSION="V % 2 = 1"/>'
        '<GROUP NAME="DEFAULT1" TYPE="OUTPUT/DEFAULT"/>'
    )
    ports = [
        _port("V", "INPUT", "integer", GROUP="INPUT"),
        _port("V1", "OUTPUT", "integer", GROUP="BIG", REF_FIELD="V"),
        _port("V2", "OUTPUT", "integer", GROUP="ODD", REF_FIELD="V"),
        _port("V3", "OUTPUT", "integer", GROUP="DEFAULT1", REF_FIELD="V"),
    ]
    union_ports = [_port("V", "OUTPUT", "integer", GROUP="OUTPUT")] + [
        _port(f"V_{g}", "INPUT", "integer", GROUP=g) for g in ("A", "B", "C")
    ]
    union_groups = '<GROUP NAME="OUTPUT" TYPE="OUTPUT"/>' + "".join(
        f'<GROUP NAME="{g}" TYPE="INPUT"/>' for g in ("A", "B", "C")
    )
    m = (
        Mapping()
        .source("RAW", V=NUM)
        .target("T", V=NUM)
        .t("RTR", "Router", ports, groups=groups)
        .t(
            "UN",
            "Custom Transformation",
            union_ports,
            {"Module Identifier": "pmuniontrans"},
            groups=union_groups,
            deps={"V_A": "V", "V_B": "V", "V_C": "V"},
        )
        .connect("SQ_RAW.V -> RTR.V", "RTR.V1 -> UN.V_A", "RTR.V2 -> UN.V_B", "UN.V -> T.V")
    )
    if connect_default:
        m.connect("RTR.V3 -> UN.V_C")
    return m


def test_router_groups_are_not_exclusive_and_union_all_keeps_duplicates(tmp_path):
    m = _router_mapping(connect_default=True)
    model = generate(tmp_path, m)["t"]
    rows = run(m, model, raw=[("11",), ("4",), ("3",), (None,)])
    # 11 is BIG and ODD -> twice; 3 is ODD; 4 and NULL match no group -> DEFAULT
    assert [r[0] if r[0] is None else int(r[0]) for r in rows] == sorted(
        [11, 11, 3, 4, None], key=repr
    )
    assert model.issues == []


def test_unconnected_router_default_drops_rows_with_a_warning(tmp_path):
    m = _router_mapping(connect_default=False)
    model = generate(tmp_path, m)["t"]
    rows = run(m, model, raw=[("4",), (None,)])
    assert rows == []
    assert any("DEFAULT group is unconnected" in i for i in model.issues)


def test_sorter_distinct(tmp_path):
    m = (
        Mapping()
        .source("RAW", ID=STR)
        .target("T", ID=STR)
        .t("SRT", "Sorter", [_port("ID", ISSORTKEY="YES")], {"Distinct": "YES"})
        .connect("SQ_RAW.ID -> SRT.ID", "SRT.ID -> T.ID")
    )
    assert run(m, generate(tmp_path, m)["t"], raw=[("a",), ("a",)]) == [("a",)]


def test_source_that_another_mapping_writes_becomes_ref(tmp_path):
    # STG is both read here and written by this folder (instance STG_OUT)
    m = Mapping().source("STG", ID=STR).target("STG", "STG_OUT", ID=STR).target("T", ID=STR)
    m.connect("SQ_STG.ID -> T.ID")
    sql = generate(tmp_path, m)["t"].sql
    assert "{{ ref('stg') }}" in sql and "source(" not in sql


def test_unconnected_target_field_is_null_with_warning(tmp_path):
    m = Mapping().source("RAW", ID=STR).target("T", ID=STR, EXTRA=STR).connect("SQ_RAW.ID -> T.ID")
    model = generate(tmp_path, m)["t"]
    assert run(m, model, raw=[("a",)]) == [("a", None)]
    assert any("target field EXTRA is unconnected" in i for i in model.issues)


def test_unsupported_transformation_is_todo_but_still_runs(tmp_path):
    m = (
        Mapping()
        .source("RAW", ID=STR)
        .target("T", ID=STR)
        .t("LKP", "Lookup Procedure", [_port("ID")])
        .connect("SQ_RAW.ID -> LKP.ID", "LKP.ID -> T.ID")
    )
    model = generate(tmp_path, m)["t"]
    assert run(m, model, raw=[("a",)]) == [(None,)]
    assert any(
        "TODO(converter): LKP: transformation type 'Lookup Procedure'" in i for i in model.issues
    )


# --- stateful variable ports ------------------------------------------------------

ORDERS = [  # (customer, order) - deliberately unsorted
    ("b", "3"),
    ("a", "2"),
    ("a", "1"),
    ("b", "4"),
    ("b", "5"),
]


def _sequence_mapping(variables, with_sorter=True):
    """SQ -> [SRT by C, O] -> EXP(variables) -> T(C, O, SEQ)."""
    exp_ports = [_port("C", "INPUT/OUTPUT"), _port("O", "INPUT/OUTPUT")]
    exp_ports += [_port(n, "LOCAL VARIABLE", dt, expr=e) for n, dt, e in variables]
    exp_ports.append(_port("SEQ", "OUTPUT", "integer", expr="v_SEQ"))
    m = (
        Mapping()
        .source("RAW", C=STR, O=STR)
        .target("T", C=STR, O=STR, SEQ=NUM)
        .t("EXP", "Expression", exp_ports)
        .connect("EXP.C -> T.C", "EXP.O -> T.O", "EXP.SEQ -> T.SEQ")
    )
    if with_sorter:
        keys = [_port(p, ISSORTKEY="YES") for p in ("C", "O")]
        m.t("SRT", "Sorter", keys)
        m.connect("SQ_RAW.C -> SRT.C", "SQ_RAW.O -> SRT.O", "SRT.C -> EXP.C", "SRT.O -> EXP.O")
    else:
        m.connect("SQ_RAW.C -> EXP.C", "SQ_RAW.O -> EXP.O")
    return m


def _seq(m, model):
    return [(c, o, int(s)) for c, o, s in run(m, model, raw=ORDERS)]


def test_previous_row_idiom_gives_a_per_key_sequence(tmp_path):
    # comparison declared BEFORE the assignment: v_PREV still holds the previous row
    m = _sequence_mapping(
        [
            ("v_SEQ", "integer", "IIF(v_PREV = C, v_SEQ + 1, 1)"),
            ("v_PREV", "string", "C"),
        ]
    )
    model = generate(tmp_path, m)["t"]
    assert _seq(m, model) == [
        ("a", "1", 1),
        ("a", "2", 2),
        ("b", "3", 1),
        ("b", "4", 2),
        ("b", "5", 3),
    ]
    assert not any("assigned C earlier" in i for i in model.issues)


def test_assignment_before_comparison_is_a_global_counter_and_warned(tmp_path):
    # the demo mapping's ordering: v_PREV is overwritten before it is compared
    m = _sequence_mapping(
        [
            ("v_PREV", "string", "C"),
            ("v_SEQ", "integer", "IIF(v_PREV = C, v_SEQ + 1, 1)"),
        ]
    )
    model = generate(tmp_path, m)["t"]
    assert _seq(m, model) == [
        ("a", "1", 1),
        ("a", "2", 2),
        ("b", "3", 3),
        ("b", "4", 4),
        ("b", "5", 5),
    ]
    assert any("v_SEQ compares v_PREV with C" in i for i in model.issues)


def test_counter_restarts_at_init_when_condition_is_false(tmp_path):
    # count up on customer b rows, restart at 10 otherwise; numeric variables start at 0
    m = _sequence_mapping([("v_SEQ", "integer", "IIF(C = 'b', v_SEQ + 1, 10)")])
    model = generate(tmp_path, m)["t"]
    # sorted: a1 a2 b3 b4 b5 -> 10 (restart), 10 (restart), 11, 12, 13
    assert [s for _, _, s in _seq(m, model)] == [10, 10, 11, 12, 13]


def test_previous_row_logic_without_a_sorter_is_todo(tmp_path):
    m = _sequence_mapping([("v_SEQ", "integer", "IIF(1 = 1, v_SEQ + 1, 1)")], with_sorter=False)
    model = generate(tmp_path, m)["t"]
    assert any("needs a Sorter directly upstream" in i for i in model.issues)


def test_unrecognised_stateful_pattern_is_todo(tmp_path):
    m = _sequence_mapping([("v_SEQ", "integer", "v_SEQ * 2")])
    model = generate(tmp_path, m)["t"]
    assert any(i.startswith("TODO(converter): EXP: variable port v_SEQ") for i in model.issues)


def test_oracle_number_without_precision_is_double_not_integer():
    # PowerCenter exports a bare Oracle NUMBER as datatype "number", precision 15:
    # that is Double's display precision, not NUMBER(15,0).
    assert sql_type("number", 15, 0) == "double"
    assert sql_type("number(p,s)", 12, 2) == "decimal(12, 2)"
