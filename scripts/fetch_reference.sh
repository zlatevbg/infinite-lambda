#!/usr/bin/env bash
# Clone dbt-labs/jaffle-shop at a pinned commit, copy its raw CSVs as seeds for our
# project, and build it into its own DuckDB file (.work/reference.duckdb, schemas raw + reference).
set -euo pipefail

JAFFLE_REPO=https://github.com/dbt-labs/jaffle-shop.git
JAFFLE_SHA=5beb145b00f5465ec759cfcdd9745e858818cf95
ROOT=$(cd "$(dirname "$0")/.." && pwd)
WORK=$ROOT/.work
REF=$WORK/jaffle-shop
DBT=$ROOT/.venv/bin/dbt

mkdir -p "$WORK"
if [ ! -d "$REF/.git" ]; then
  git clone -q "$JAFFLE_REPO" "$REF"
fi
git -C "$REF" checkout -q "$JAFFLE_SHA"

mkdir -p "$ROOT/dbt_project/seeds"
cp "$REF"/seeds/jaffle-data/raw_*.csv "$ROOT/dbt_project/seeds/"

# jaffle-shop declares require-dbt-version >=2.0.0 (dbt Fusion); it runs on dbt-core 1.x
# with the version check disabled.
mkdir -p "$WORK/reference_profile"
cat > "$WORK/reference_profile/profiles.yml" <<YML
default:
  target: dev
  outputs:
    dev:
      type: duckdb
      path: $WORK/reference.duckdb
      schema: reference
YML

cd "$REF"
"$DBT" deps --profiles-dir "$WORK/reference_profile" --no-version-check
# Seeds are not upstream of the models in jaffle-shop's DAG (models read them as sources),
# so `build` alone would run models before seeds exist.
"$DBT" seed --profiles-dir "$WORK/reference_profile" --no-version-check \
  --vars '{load_source_data: true}'
"$DBT" build --profiles-dir "$WORK/reference_profile" --no-version-check \
  --vars '{load_source_data: true}' --exclude 'resource_type:unit_test'
