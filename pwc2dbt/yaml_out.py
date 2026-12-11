"""dbt property files, written by hand: the shapes are tiny and fixed, so no PyYAML."""

from __future__ import annotations

from .emit import Model, ident, produced_tables, source_name, sql_type
from .model import Folder


def _q(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def sources_yml(folder: Folder) -> str:
    """Source tables that no mapping produces, grouped by owner (Oracle schema)."""
    produced = produced_tables(folder)
    by_source: dict[str, list[str]] = {}
    for table in folder.sources.values():
        if table.name not in produced:
            by_source.setdefault(source_name(table), []).append(table.name.lower())
    lines = ["version: 2", "", "sources:"]
    for name, tables in sorted(by_source.items()):
        lines += [f"  - name: {name}", f"    schema: {name}", "    tables:"]
        lines += [f"      - name: {t}" for t in sorted(tables)]
    return "\n".join(lines) + "\n"


def models_yml(folder: Folder, models: list[Model]) -> str:
    """Columns and not_null tests for one mapping's models, from the target definitions."""
    lines = ["version: 2", "", "models:"]
    for model in models:
        table = folder.targets[model.target]
        description = f"Target {table.name} of PowerCenter mapping {model.mapping}."
        lines += [
            f"  - name: {model.name}",
            f"    description: {_q(description)}",
            "    columns:",
        ]
        for f in table.fields:
            lines.append(f"      - name: {ident(f.name)}")
            if not f.nullable:
                lines.append("        data_tests: [not_null]")
    return "\n".join(lines) + "\n"


def seeds_yml(folder: Folder) -> str:
    """Seed column types taken from the source definitions, so local seeds are typed the
    way the Oracle source tables are (e.g. a varchar2 flag stays text)."""
    produced = produced_tables(folder)
    lines = ["version: 2", "", "seeds:"]
    for table in sorted(folder.sources.values(), key=lambda t: t.name):
        if table.name in produced:
            continue
        lines += [
            f"  - name: {table.name.lower()}",
            "    config:",
            f"      schema: {source_name(table)}",
            "      column_types:",
        ]
        for f in table.fields:
            # unknown type: leave it to dbt's inference rather than writing `None`
            if (dtype := sql_type(f.datatype, f.precision, f.scale)) is not None:
                lines.append(f"        {ident(f.name)}: {dtype}")
    return "\n".join(lines) + "\n"
