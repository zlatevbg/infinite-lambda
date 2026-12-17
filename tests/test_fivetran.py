"""The Fivetran report: which external tables need a connector, through which run-time
connection, and what it cannot decide."""

import re
from pathlib import Path

import pytest
from test_emit import STR, Mapping

from pwc2dbt.fivetran import report
from pwc2dbt.model import parse

DEMO = Path(__file__).parent.parent / "input" / "FLOWLINE_DEMO_JAFFLESHOP.xml"


def _reader(sq, conn, subtype="Oracle", variable=""):
    return (
        f'<SESSIONEXTENSION SINSTANCENAME="{sq}" TYPE="READER">'
        f'<CONNECTIONREFERENCE CONNECTIONNAME="{conn}" CONNECTIONSUBTYPE="{subtype}"'
        f' VARIABLE="{variable}"/></SESSIONEXTENSION>'
    )


def _session(name, mapping, *readers, reusable="NO"):
    return (
        f'<SESSION NAME="{name}" MAPPINGNAME="{mapping}" REUSABLE="{reusable}">'
        + "".join(readers)
        + "</SESSION>"
    )


def _task(session, *readers, name="task"):
    """A workflow task instance running `session`; a task can be renamed in the workflow."""
    return (
        f'<TASKINSTANCE NAME="{name}" TASKNAME="{session}" TASKTYPE="Session">'
        + "".join(readers)
        + "</TASKINSTANCE>"
    )


def _report(tmp_path, *mappings, extra=""):
    """One folder with the mappings (renamed m_1, m_2, ...), their definitions and `extra`
    (sessions, workflows)."""
    xmls = [m.xml() for m in mappings]
    bodies = [
        re.search(r"<MAPPING .*</MAPPING>", x).group(0).replace('NAME="m_T"', f'NAME="m_{n}"')
        for n, x in enumerate(xmls, 1)
    ]
    definitions = {
        d for x in xmls for d in re.findall(r"<(?:SOURCE|TARGET) .*?</(?:SOURCE|TARGET)>", x)
    }
    path = tmp_path / "export.xml"
    path.write_text(
        '<POWERMART><REPOSITORY NAME="R"><FOLDER NAME="F">'
        + "".join(sorted(definitions) + bodies)
        + extra
        + "</FOLDER></REPOSITORY></POWERMART>"
    )
    (folder,) = parse(str(path))
    return report(folder)


def _connectors(text):
    """Connector heading -> {table: [schema, primary key, LOB columns, read by]}."""
    out = {}
    for block in text.split("\n## ")[1:]:
        heading, *rows = block.splitlines()
        cells = [r.strip("|").split(" | ") for r in rows if r.startswith("| ") and "---" not in r]
        if cells:
            out[heading] = {c[0].strip(): [x.strip() for x in c[1:]] for c in cells[1:]}
            assert len(out[heading]) == len(cells) - 1, f"duplicate table rows under {heading}"
    return out


def _review(text):
    return text.split("## Needs review\n")[1].split("\n## ")[0]


def _copy(src, dst):
    return Mapping().source(src, ID=STR).target(dst, ID=STR).connect(f"SQ_{src}.ID -> {dst}.ID")


def test_external_table_is_listed_under_its_run_time_connection(tmp_path):
    m = Mapping().source("RAW", ID=STR, NOTE=("clob", 0, 0)).target("T", ID=STR)
    m.connect("SQ_RAW.ID -> T.ID")
    text = _report(tmp_path, m, extra=_session("s_1", "m_1", _reader("SQ_RAW", "RAW_CONN")))

    assert _connectors(text) == {"RAW_CONN (Oracle)": {"RAW": ["RAW", "no", "NOTE", "m_1 (s_1)"]}}
    assert "Fivetran connector: Oracle. Variant" in text
    assert "Oracle service" in text  # the Oracle questions for the client
    assert _review(text).strip() == "None."


def test_table_another_mapping_writes_is_not_listed(tmp_path):
    sessions = _session("s_1", "m_1", _reader("SQ_RAW", "RAW_CONN")) + _session(
        "s_2", "m_2", _reader("SQ_STG", "STG_CONN")
    )
    text = _report(tmp_path, _copy("RAW", "STG"), _copy("STG", "T"), extra=sessions)

    assert _connectors(text) == {"RAW_CONN (Oracle)": {"RAW": ["RAW", "no", "-", "m_1 (s_1)"]}}


def test_workflow_override_beats_the_reusable_sessions_default(tmp_path):
    extra = _session("s_1", "m_1", _reader("SQ_RAW", "MART_CONN"), reusable="YES")
    extra += "<WORKFLOW NAME='wf'>" + _task("s_1", _reader("SQ_RAW", "RAW_CONN")) + "</WORKFLOW>"
    text = _report(tmp_path, _copy("RAW", "T"), extra=extra)

    assert list(_connectors(text)) == ["RAW_CONN (Oracle)"]


def test_task_overriding_one_source_qualifier_keeps_the_default_of_the_other(tmp_path):
    m = Mapping().source("A", ID=STR).source("B", ID=STR).target("T", ID=STR)
    m.connect("SQ_A.ID -> T.ID")
    defaults = _session(
        "s_1", "m_1", _reader("SQ_A", "MART_CONN"), _reader("SQ_B", "B_CONN"), reusable="YES"
    )
    extra = defaults + "<WORKFLOW NAME='wf'>" + _task("s_1", _reader("SQ_A", "A_CONN"))
    text = _report(tmp_path, m, extra=extra + "</WORKFLOW>")

    assert {h: list(t) for h, t in _connectors(text).items()} == {
        "A_CONN (Oracle)": ["A"],
        "B_CONN (Oracle)": ["B"],
    }


def test_runs_through_the_same_connection_count_once(tmp_path):
    extra = _session("s_1", "m_1", _reader("SQ_RAW", "MART_CONN"), reusable="YES")
    extra += (
        "<WORKFLOW NAME='wf1'>" + _task("s_1", _reader("SQ_RAW", "RAW_CONN")) + "</WORKFLOW>"
        "<WORKFLOW NAME='wf2'>" + _task("s_1", _reader("SQ_RAW", "RAW_CONN")) + "</WORKFLOW>"
    )
    text = _report(tmp_path, _copy("RAW", "T"), extra=extra)

    assert list(_connectors(text)) == ["RAW_CONN (Oracle)"]
    assert _review(text).strip() == "None."


def test_reusable_session_without_override_keeps_its_own_connection(tmp_path):
    extra = _session("s_1", "m_1", _reader("SQ_RAW", "RAW_CONN"), reusable="YES")
    extra += "<WORKFLOW NAME='wf'>" + _task("s_1") + "</WORKFLOW>"
    text = _report(tmp_path, _copy("RAW", "T"), extra=extra)

    assert list(_connectors(text)) == ["RAW_CONN (Oracle)"]


def test_runs_through_different_connections_list_the_table_under_each_and_flag_it(tmp_path):
    extra = _session("s_1", "m_1", _reader("SQ_RAW", "MART_CONN"), reusable="YES")
    extra += (
        "<WORKFLOW NAME='wf1'>" + _task("s_1", _reader("SQ_RAW", "A_CONN")) + "</WORKFLOW>"
        "<WORKFLOW NAME='wf2'>" + _task("s_1", _reader("SQ_RAW", "B_CONN")) + "</WORKFLOW>"
    )
    text = _report(tmp_path, _copy("RAW", "T"), extra=extra)

    assert list(_connectors(text)) == ["A_CONN (Oracle)", "B_CONN (Oracle)"]
    assert "RAW: read through 2 connections (A_CONN, B_CONN)" in _review(text)


def test_table_read_by_two_mappings_is_listed_once(tmp_path):
    sessions = _session("s_1", "m_1", _reader("SQ_RAW", "RAW_CONN")) + _session(
        "s_2", "m_2", _reader("SQ_RAW", "RAW_CONN")
    )
    text = _report(tmp_path, _copy("RAW", "T"), _copy("RAW", "U"), extra=sessions)

    (tables,) = _connectors(text).values()
    assert tables == {"RAW": ["RAW", "no", "-", "m_1 (s_1), m_2 (s_2)"]}
    assert _review(text).strip() == "None."  # one connection, not RAW_CONN twice


def test_unknown_connection_subtype_needs_review(tmp_path):
    extra = _session("s_1", "m_1", _reader("SQ_RAW", "SQL_CONN", subtype="Microsoft SQL Server"))
    text = _report(tmp_path, _copy("RAW", "T"), extra=extra)

    assert "Fivetran connector: needs review: no Fivetran mapping for 'Microsoft SQL Server'." in (
        text
    )
    assert "connection SQL_CONN: needs review" in _review(text)
    assert "Oracle service" not in text  # Oracle questions only for Oracle connectors


@pytest.mark.parametrize(
    "name, variable", [("$DBConnection_Src", ""), ("SRC_CONN", "$DBConnection_Src")]
)
def test_connection_from_a_variable_needs_review(tmp_path, name, variable):
    reader = _reader("SQ_RAW", name, variable=variable)
    text = _report(tmp_path, _copy("RAW", "T"), extra=_session("s_1", "m_1", reader))

    assert f"connection {name}: needs review: the connection is set at run time" in _review(text)


def test_table_without_a_session_needs_review(tmp_path):
    text = _report(tmp_path, _copy("RAW", "T"))

    assert _connectors(text) == {}
    assert "RAW: connection unknown for m_1 (no session)" in _review(text)


def test_session_without_a_reader_connection_needs_review(tmp_path):
    text = _report(tmp_path, _copy("RAW", "T"), extra=_session("s_1", "m_1"))

    assert "RAW: connection unknown for m_1 (s_1, no reader connection)" in _review(text)


def test_one_read_with_an_unknown_connection_needs_review_even_if_another_is_known(tmp_path):
    extra = _session("s_1", "m_1", _reader("SQ_RAW", "RAW_CONN"))
    text = _report(tmp_path, _copy("RAW", "T"), _copy("RAW", "U"), extra=extra)

    assert list(_connectors(text)) == ["RAW_CONN (Oracle)"]
    assert "RAW: connection unknown for m_2 (no session)" in _review(text)


def test_demo_needs_one_oracle_connector_for_the_six_raw_tables():
    (folder,) = parse(str(DEMO))
    text = report(folder)

    connectors = _connectors(text)
    assert list(connectors) == ["RAW_Jaffleshop (Oracle)"]  # not the session default MART_
    tables = connectors["RAW_Jaffleshop (Oracle)"]
    assert sorted(tables) == [
        f"RAW_{t}" for t in ("CUSTOMERS", "ITEMS", "ORDERS", "PRODUCTS", "STORES", "SUPPLIES")
    ]
    assert [t for t, row in tables.items() if row[1] == "no"] == ["RAW_SUPPLIES"]  # no PK
    assert _review(text).strip() == "None."
