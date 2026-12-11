from pathlib import Path

import pytest

from pwc2dbt.model import parse

DEMO = Path(__file__).parent.parent / "input" / "FLOWLINE_DEMO_JAFFLESHOP.xml"

XML = """<?xml version="1.0" encoding="Windows-1252"?>
<!DOCTYPE POWERMART SYSTEM "powrmart.dtd">
<POWERMART><REPOSITORY NAME="R"><FOLDER NAME="F">
  <SOURCE NAME="RAW_T" OWNERNAME="RAW">
    <SOURCEFIELD NAME="ID" DATATYPE="varchar2" PRECISION="50" SCALE="0" NULLABLE="NOTNULL"/>
    <SOURCEFIELD NAME="AMT" DATATYPE="number(p,s)" PRECISION="10" SCALE="2" NULLABLE="NULL"/>
  </SOURCE>
  <TARGET NAME="TGT">
    <TARGETFIELD NAME="ID" DATATYPE="varchar2" PRECISION="50" SCALE="0" NULLABLE="NOTNULL"/>
  </TARGET>
  <TRANSFORMATION NAME="EXP_SHARED" TYPE="Expression" REUSABLE="YES">
    <TRANSFORMFIELD NAME="ID" PORTTYPE="INPUT/OUTPUT" DATATYPE="string" PRECISION="50" SCALE="0" EXPRESSION="ID"/>
  </TRANSFORMATION>
  <MAPPING NAME="m_T">
    <TRANSFORMATION NAME="SQ_RAW_T" TYPE="Source Qualifier">
      <TRANSFORMFIELD NAME="ID" PORTTYPE="INPUT/OUTPUT" DATATYPE="string" PRECISION="50" SCALE="0"/>
      <TABLEATTRIBUTE NAME="Source Filter" VALUE=""/>
    </TRANSFORMATION>
    <TRANSFORMATION NAME="JNR" TYPE="Joiner">
      <TRANSFORMFIELD NAME="ID" PORTTYPE="INPUT/OUTPUT" DATATYPE="string" PRECISION="50" SCALE="0"/>
      <TRANSFORMFIELD NAME="ID1" PORTTYPE="INPUT/OUTPUT/MASTER" DATATYPE="string" PRECISION="50" SCALE="0"/>
      <TRANSFORMFIELD NAME="v_X" PORTTYPE="LOCAL VARIABLE" DATATYPE="integer" PRECISION="10" SCALE="0" EXPRESSION="1"/>
    </TRANSFORMATION>
    <TRANSFORMATION NAME="RTR" TYPE="Router">
      <GROUP NAME="INPUT" TYPE="INPUT"/>
      <GROUP NAME="G_A" TYPE="OUTPUT" EXPRESSION="ID = &apos;A&apos;&#xD;&#xA;"/>
      <TRANSFORMFIELD NAME="ID" PORTTYPE="INPUT" GROUP="INPUT" DATATYPE="string" PRECISION="50" SCALE="0"/>
      <TRANSFORMFIELD NAME="ID1" PORTTYPE="OUTPUT" GROUP="G_A" REF_FIELD="ID" DATATYPE="string" PRECISION="50" SCALE="0"/>
    </TRANSFORMATION>
    <TRANSFORMATION NAME="UN" TYPE="Custom Transformation">
      <TRANSFORMFIELD NAME="ID" PORTTYPE="OUTPUT" GROUP="OUTPUT" DATATYPE="string" PRECISION="50" SCALE="0"/>
      <TRANSFORMFIELD NAME="ID2" PORTTYPE="INPUT" GROUP="A" DATATYPE="string" PRECISION="50" SCALE="0"/>
      <FIELDDEPENDENCY INPUTFIELD="ID2" OUTPUTFIELD="ID"/>
    </TRANSFORMATION>
    <TRANSFORMATION NAME="SRT" TYPE="Sorter">
      <TRANSFORMFIELD NAME="ID" PORTTYPE="INPUT/OUTPUT" DATATYPE="string" PRECISION="50" SCALE="0" ISSORTKEY="YES" SORTDIRECTION="DESCENDING"/>
    </TRANSFORMATION>
    <INSTANCE NAME="TGT" TRANSFORMATION_NAME="TGT" TYPE="TARGET"/>
    <INSTANCE NAME="RAW_T" TRANSFORMATION_NAME="RAW_T" TYPE="SOURCE"/>
    <INSTANCE NAME="RAW_T1" TRANSFORMATION_NAME="RAW_T" TYPE="SOURCE"/>
    <INSTANCE NAME="SQ_RAW_T" TRANSFORMATION_NAME="SQ_RAW_T" TYPE="TRANSFORMATION">
      <ASSOCIATED_SOURCE_INSTANCE NAME="RAW_T"/>
    </INSTANCE>
    <INSTANCE NAME="JNR" TRANSFORMATION_NAME="JNR" TYPE="TRANSFORMATION"/>
    <INSTANCE NAME="RTR" TRANSFORMATION_NAME="RTR" TYPE="TRANSFORMATION"/>
    <INSTANCE NAME="UN" TRANSFORMATION_NAME="UN" TYPE="TRANSFORMATION"/>
    <INSTANCE NAME="SRT" TRANSFORMATION_NAME="SRT" TYPE="TRANSFORMATION"/>
    <INSTANCE NAME="EXP_REUSED" TRANSFORMATION_NAME="EXP_SHARED" TYPE="TRANSFORMATION" REUSABLE="YES"/>
    <CONNECTOR FROMINSTANCE="RAW_T" FROMFIELD="ID" TOINSTANCE="SQ_RAW_T" TOFIELD="ID"/>
    <CONNECTOR FROMINSTANCE="SQ_RAW_T" FROMFIELD="ID" TOINSTANCE="TGT" TOFIELD="ID"/>
    <MAPPINGVARIABLE NAME="$$RUN_DATE" DATATYPE="date/time" DEFAULTVALUE="12/31/2025 00:00:00" ISPARAM="YES"/>
  </MAPPING>
</FOLDER></REPOSITORY></POWERMART>
"""


@pytest.fixture
def mapping(tmp_path):
    path = tmp_path / "m.xml"
    path.write_text(XML, encoding="cp1252")
    (folder,) = parse(str(path))
    return folder, folder.mappings[0]


def test_source_and_target_definitions(mapping):
    folder, _ = mapping
    src = folder.sources["RAW_T"]
    assert src.owner == "RAW"
    assert [(f.name, f.datatype, f.precision, f.scale, f.nullable) for f in src.fields] == [
        ("ID", "varchar2", 50, 0, False),
        ("AMT", "number(p,s)", 10, 2, True),
    ]
    assert [f.name for f in folder.targets["TGT"].fields] == ["ID"]


def test_port_type_flags(mapping):
    _, m = mapping
    jnr = m.transformations["JNR"]
    detail, master, var = jnr.ports
    assert (detail.is_input, detail.is_output, detail.is_master) == (True, True, False)
    assert (master.is_input, master.is_output, master.is_master) == (True, True, True)
    assert (var.is_variable, var.is_input, var.is_output) == (True, False, False)


def test_instance_aliases_point_at_their_object(mapping):
    _, m = mapping
    assert m.instances["RAW_T1"].ref == "RAW_T"
    assert m.instances["SQ_RAW_T"].associated_sources == ["RAW_T"]


def test_reusable_transformation_resolved_from_folder(mapping):
    _, m = mapping
    assert m.transformations["EXP_REUSED"].name == "EXP_SHARED"


def test_router_groups_and_ref_fields(mapping):
    _, m = mapping
    rtr = m.transformations["RTR"]
    assert [(g.name, g.type) for g in rtr.groups] == [("INPUT", "INPUT"), ("G_A", "OUTPUT")]
    assert rtr.groups[1].expression.strip() == "ID = 'A'"
    out = rtr.port("ID1")
    assert (out.group, out.ref_field) == ("G_A", "ID")


def test_union_field_dependencies(mapping):
    _, m = mapping
    assert m.transformations["UN"].field_dependencies == {"ID2": "ID"}


def test_sort_keys(mapping):
    _, m = mapping
    p = m.transformations["SRT"].port("ID")
    assert (p.sort_key, p.sort_descending) == (True, True)


def test_connectors_and_navigation(mapping):
    _, m = mapping
    assert [c.from_instance for c in m.inputs("TGT")] == ["SQ_RAW_T"]
    assert [c.to_instance for c in m.outputs("RAW_T")] == ["SQ_RAW_T"]
    assert [t.name for t in m.targets()] == ["TGT"]


def test_mapping_variables(mapping):
    _, m = mapping
    v = m.variables["$$RUN_DATE"]
    assert (v.datatype, v.default) == ("date/time", "12/31/2025 00:00:00")


def test_demo_export_parses():
    (folder,) = parse(str(DEMO))
    assert {m.name for m in folder.mappings} == {
        "m_FL_JS_STAGING_FULL",
        "m_FL_JS_MARTS_CORE",
        "m_FL_JS_MARTS_ENRICHED",
    }
    assert sum(len(m.targets()) for m in folder.mappings) == 16
    core = next(m for m in folder.mappings if m.name == "m_FL_JS_MARTS_CORE")
    assert core.instances["STG_ORDERS2"].ref == "STG_ORDERS"
    # every connector endpoint is a known instance
    for m in folder.mappings:
        for c in m.connectors:
            assert c.from_instance in m.instances and c.to_instance in m.instances
