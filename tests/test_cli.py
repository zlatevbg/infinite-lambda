"""The command line: what it writes into a dbt project, and what it refuses."""

from test_emit import STR, Mapping, _table

from pwc2dbt.__main__ import main


def _export(tmp_path, xml):
    path = tmp_path / "export.xml"
    path.write_text(xml)
    return str(path)


def _simple():
    return Mapping().source("RAW", ID=STR).target("T", ID=STR).connect("SQ_RAW.ID -> T.ID")


def test_converts_into_a_new_project_and_keeps_the_users_own_models(tmp_path):
    project = tmp_path / "project"
    own = project / "models" / "mine.sql"
    own.parent.mkdir(parents=True)
    own.write_text("select 1")

    assert main([_export(tmp_path, _simple().xml()), "--project", str(project)]) == 0

    assert own.read_text() == "select 1"
    generated = project / "models" / "pwc2dbt"
    assert (generated / "m_t" / "t.sql").exists()
    assert "name: raw" in (generated / "_sources.yml").read_text()
    assert (project / "seeds" / "_pwc2dbt_seeds.yml").exists()


def _with_shortcut_source(xml, shared_folder):
    """Move RAW's definition into a shared folder and read it through a shortcut."""
    raw = _table("SOURCE", "RAW", {"ID": STR})
    shortcut = (
        f'<SHORTCUT NAME="Shortcut_to_RAW" FOLDERNAME="{shared_folder}" REFOBJECTNAME="RAW"'
        ' OBJECTTYPE="SOURCE" OBJECTSUBTYPE="Source Definition"/>'
    )
    xml = xml.replace(raw, shortcut)
    xml = xml.replace(
        '<INSTANCE NAME="RAW" TRANSFORMATION_NAME="RAW"',
        '<INSTANCE NAME="RAW" TRANSFORMATION_NAME="Shortcut_to_RAW"',
    )
    return xml.replace("</FOLDER>", f'</FOLDER><FOLDER NAME="SHARED">{raw}</FOLDER>', 1)


def test_shortcut_to_a_source_in_an_exported_shared_folder_is_resolved(tmp_path):
    project = tmp_path / "project"
    xml = _with_shortcut_source(_simple().xml(), "SHARED")

    assert main([_export(tmp_path, xml), "--project", str(project)]) == 0

    sql = (project / "models" / "pwc2dbt" / "m_t" / "t.sql").read_text()
    assert "{{ source('raw', 'raw') }}" in sql
    # the shared folder has no mappings and must not replace the sources file
    assert "name: raw" in (project / "models" / "pwc2dbt" / "_sources.yml").read_text()


def test_shortcut_to_a_folder_that_was_not_exported_is_a_clear_error(tmp_path, capsys):
    xml = _with_shortcut_source(_simple().xml(), "NOT_EXPORTED")

    assert main([_export(tmp_path, xml), "--project", str(tmp_path / "p")]) == 2

    assert "source definition 'Shortcut_to_RAW' is not in the export" in capsys.readouterr().err


def test_refuses_to_shadow_a_model_the_project_already_has(tmp_path, capsys):
    project = tmp_path / "project"
    theirs = project / "models" / "marts" / "t.sql"
    theirs.parent.mkdir(parents=True)
    theirs.write_text("select 1")

    assert main([_export(tmp_path, _simple().xml()), "--project", str(project)]) == 2

    assert "already has models named t" in capsys.readouterr().err
    assert not (project / "models" / "pwc2dbt").exists()
