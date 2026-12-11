PY := .venv/bin/python

.PHONY: setup reference test lint

setup:  ## create the venv and install pinned dependencies
	python3 -m venv .venv
	.venv/bin/pip install -q -r requirements.txt

reference:  ## clone jaffle-shop, copy raw CSVs as seeds, build the reference DuckDB
	./scripts/fetch_reference.sh

test:
	$(PY) -m pytest -q

lint:
	.venv/bin/ruff check pwc2dbt tests
	.venv/bin/ruff format --check pwc2dbt tests
