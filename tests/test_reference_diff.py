"""Converted models vs jaffle-shop. Needs `make reference build` first; skipped otherwise."""

import diff_reference  # scripts/ is on pytest's pythonpath
import pytest

pytestmark = pytest.mark.skipif(
    not (diff_reference.PWC_DB.exists() and diff_reference.REF_DB.exists()),
    reason="run `make reference build` to create the DuckDB files",
)


@pytest.fixture(scope="module")
def found():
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
    found = diff_reference.mismatches(diff_reference.run(diff_reference.CORRECTED_DB))
    assert set(found) == set(diff_reference.CORRECTED_REMAINING)
