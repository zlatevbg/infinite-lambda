"""Converted models vs jaffle-shop. `make check` rebuilds everything these tests read;
they are skipped if the DuckDB files do not exist, and fail if they are older than the
code or the export they were built from."""

from pathlib import Path

import diff_reference  # scripts/ is on pytest's pythonpath
import pytest

ROOT = Path(__file__).resolve().parent.parent
INPUTS = [*ROOT.glob("pwc2dbt/*.py"), *ROOT.glob("input/*.xml")]


def fresh(db: Path, *more: Path) -> None:
    newer = [p for p in (*INPUTS, *more) if p.stat().st_mtime > db.stat().st_mtime]
    if newer:
        pytest.fail(f"{db.name} is older than {newer[0].name}: run `make check`")


pytestmark = pytest.mark.skipif(
    not (diff_reference.PWC_DB.exists() and diff_reference.REF_DB.exists()),
    reason="run `make reference build` to create the DuckDB files",
)


@pytest.fixture(scope="module")
def found():
    fresh(diff_reference.PWC_DB)
    return diff_reference.mismatches(diff_reference.run())


def test_every_divergence_from_jaffle_shop_has_a_root_cause(found):
    unexplained = {k: v for k, v in found.items() if k not in diff_reference.KNOWN_DIVERGENCES}
    assert unexplained == {}


def test_every_listed_root_cause_still_reproduces(found):
    # a listed divergence that disappears means the converter (or the mapping) changed
    stale = set(diff_reference.KNOWN_DIVERGENCES) - set(found)
    assert stale == set()


@pytest.mark.skipif(
    not diff_reference.CORRECTED_DB.exists(),
    reason="run `make corrected` to build the corrected-mapping experiment",
)
def test_corrected_mapping_matches_jaffle_shop_except_documented_design_choices():
    # scripts/correct_mapping.py fixes the mapping's bugs; the converter is unchanged
    fresh(diff_reference.CORRECTED_DB, ROOT / "scripts" / "correct_mapping.py")
    found = diff_reference.mismatches(diff_reference.run(diff_reference.CORRECTED_DB))
    assert set(found) == set(diff_reference.CORRECTED_REMAINING)
