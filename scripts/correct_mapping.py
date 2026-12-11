"""Experiment: fix the demo mapping's own bugs, convert the fixed copy, and diff it
against jaffle-shop. If the columns those bugs broke then match, the divergences in
docs/reference-diff.md come from the mapping, not from the converter.

The converter is not changed; only a copy of the XML is edited (.work/corrected/).
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE_XML = ROOT / "input" / "FLOWLINE_DEMO_JAFFLESHOP.xml"
WORK = ROOT / ".work" / "corrected"
PROJECT = WORK / "dbt_project"
CORRECTED_DB = ROOT / ".work" / "corrected.duckdb"

# Each fix: what is wrong in the export, and the edit that corrects it.
FIXES = [
    "STG_ORDERS / STG_PRODUCTS: uncross the dollar <-> cents connectors",
    "JNR_ORDERS_ITEMS_AGG: make the orders side the detail (preserved) side",
    "EXP_CUSTOMER_ORDER_NUM: evaluate v_ORDER_SEQUENCE before v_PREV_CUSTOMER_ID is reassigned",
    "EXP_SUPPLIES: accept 'True' as perishable (the data's encoding)",
]


def _transformations(root, name):
    return [t for t in root.iter("TRANSFORMATION") if t.get("NAME") == name]


def swap_join_sides(mapping: ET.Element, jnr: ET.Element) -> None:
    """Swap master and detail, so a Master Outer Join preserves the other input. The join
    key passed downstream must then come from the preserved (detail) side, or rows without
    a match would carry a NULL key."""
    ports = {p.get("NAME"): p for p in jnr.findall("TRANSFORMFIELD")}
    for p in ports.values():
        kinds = p.get("PORTTYPE").split("/")
        if "INPUT" in kinds:
            kinds = [k for k in kinds if k != "MASTER"] if "MASTER" in kinds else [*kinds, "MASTER"]
            p.set("PORTTYPE", "/".join(kinds))
    cond = next(a for a in jnr.findall("TABLEATTRIBUTE") if a.get("NAME") == "Join Condition")
    keys = [k.strip() for k in cond.get("VALUE").split("=")]
    master_key = next(k for k in keys if "MASTER" in ports[k].get("PORTTYPE"))
    detail_key = next(k for k in keys if k != master_key)
    out = [
        c
        for c in mapping.findall("CONNECTOR")
        if c.get("FROMINSTANCE") == jnr.get("NAME") and c.get("FROMFIELD") == master_key
    ]
    if out:
        kinds = ports[detail_key].get("PORTTYPE").split("/")
        if "OUTPUT" not in kinds:
            ports[detail_key].set("PORTTYPE", "/".join(["INPUT", "OUTPUT", *kinds[1:]]))
        for c in out:
            c.set("FROMFIELD", detail_key)


def correct(root: ET.Element) -> None:
    for mapping in root.iter("MAPPING"):
        for c in mapping.findall("CONNECTOR"):
            # The crossed connectors feed a field its dollar/cents twin; the source port
            # already has the target field's name.
            if c.get("TOINSTANCE") in ("STG_ORDERS", "STG_PRODUCTS"):
                c.set("TOFIELD", c.get("FROMFIELD"))

    for mapping in root.iter("MAPPING"):
        for jnr in mapping.findall("TRANSFORMATION[@NAME='JNR_ORDERS_ITEMS_AGG']"):
            swap_join_sides(mapping, jnr)

    for exp in _transformations(root, "EXP_CUSTOMER_ORDER_NUM"):
        ports = exp.findall("TRANSFORMFIELD")
        prev = next(p for p in ports if p.get("NAME") == "v_PREV_CUSTOMER_ID")
        seq = next(p for p in ports if p.get("NAME") == "v_ORDER_SEQUENCE")
        exp.remove(prev)
        exp.insert(list(exp).index(seq) + 1, prev)

    for exp in _transformations(root, "EXP_SUPPLIES"):
        for p in exp.findall("TRANSFORMFIELD"):
            if p.get("NAME") == "IS_PERISHABLE":
                p.set(
                    "EXPRESSION",
                    "IIF(PERISHABLE = 'Y' OR PERISHABLE = '1' OR PERISHABLE = 'True', 1, 0)",
                )


def main() -> int:
    shutil.rmtree(WORK, ignore_errors=True)
    WORK.mkdir(parents=True)
    tree = ET.parse(SOURCE_XML)
    correct(tree.getroot())
    xml = WORK / "corrected.xml"
    tree.write(xml, encoding="utf-8", xml_declaration=True)

    # Same thin project, own DuckDB file.
    shutil.copytree(
        ROOT / "dbt_project",
        PROJECT,
        ignore=shutil.ignore_patterns("target", "logs", "models", "conversion_report.md"),
    )
    profile = PROJECT / "profiles.yml"
    profile.write_text(profile.read_text().replace("../.work/pwc.duckdb", str(CORRECTED_DB)))
    CORRECTED_DB.unlink(missing_ok=True)

    python, dbt = sys.executable, str(ROOT / ".venv" / "bin" / "dbt")
    steps = [
        [python, "-m", "pwc2dbt", str(xml), "--project", str(PROJECT)],
        [dbt, "seed", "--profiles-dir", ".", "--quiet"],
        [dbt, "build", "--profiles-dir", ".", "--quiet"],
    ]
    for step in steps:
        subprocess.run(step, check=True, cwd=ROOT if step[0] == python else PROJECT)
    print("applied:", *FIXES, sep="\n  - ")
    return 0


if __name__ == "__main__":
    sys.exit(main())
