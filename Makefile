PYTHON ?= python3
PY := .venv/bin/python

.PHONY: setup reference convert build diff corrected test lint check mutation

setup:  ## create the venv and install pinned dependencies
	$(PYTHON) -m venv .venv
	.venv/bin/pip install -q -r requirements.txt

reference:  ## clone jaffle-shop, copy raw CSVs as seeds, build the reference DuckDB
	./scripts/fetch_reference.sh

.work/reference.duckdb:
	./scripts/fetch_reference.sh

convert:  ## regenerate dbt_project/models from the PowerCenter export
	$(PY) -m pwc2dbt input/FLOWLINE_DEMO_JAFFLESHOP.xml --project dbt_project

# Seeds are read through source(), so they are not upstream of the models in the DAG:
# load them first.
build:  ## load seeds and build the converted project into .work/pwc.duckdb
	cd dbt_project && ../.venv/bin/dbt seed --profiles-dir . && ../.venv/bin/dbt build --profiles-dir .

diff:  ## compare the converted models with jaffle-shop -> docs/reference-diff.md
	$(PY) scripts/diff_reference.py

corrected:  ## fix the mapping's bugs in a copy of the XML, convert, build, diff
	$(PY) scripts/correct_mapping.py
	$(PY) scripts/diff_reference.py --corrected

test:
	$(PY) -m pytest -q

lint:
	.venv/bin/ruff check pwc2dbt tests scripts
	.venv/bin/ruff format --check pwc2dbt tests scripts

# Everything the reference tests read, rebuilt from the current code, then all tests.
check: .work/reference.duckdb convert build diff corrected test lint  ## the full verification

# One-off measure of test strength (about 4 minutes on 12 cores); config in setup.cfg.
mutation:  ## mutation-test expr.py and emit.py against the deterministic tests
	rm -rf .work/mutants
	.venv/bin/mutmut run --max-children $$(nproc)
	.venv/bin/mutmut results | awk '{print $$NF}' | sort | uniq -c
