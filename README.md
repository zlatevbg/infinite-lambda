# pwc2dbt: Informatica PowerCenter mapping → dbt

`pwc2dbt` converts a PowerCenter mapping export (XML) into dbt models for DuckDB: one model per target table, one CTE per transformation. Nothing about the jaffle-shop demo is hard-coded. All three mappings in [the demo export](input/FLOWLINE_DEMO_JAFFLESHOP.xml) (from `infinitelambda/flowline-pwc-demo`) convert to 16 models that build green, and the converted staging and core tables were diffed column by column against [`dbt-labs/jaffle-shop`](https://github.com/dbt-labs/jaffle-shop).

## How to run

Needs `python3` with `venv` (tested on 3.14; `make setup PYTHON=python3.x` to pick one), `git` and `make`. dbt runs from the venv; no Docker or warehouse.

```bash
make setup      # .venv + pinned dbt-core 1.12.8, dbt-duckdb 1.11.1, pytest, ruff
make convert    # XML -> dbt_project/models/pwc2dbt/ + dbt_project/conversion_report.md
make reference  # clone jaffle-shop (pinned SHA), copy its raw CSVs as seeds, build it -> .work/reference.duckdb
make build      # dbt seed + dbt build of the converted project -> .work/pwc.duckdb
make diff       # converted vs jaffle-shop -> docs/reference-diff.md
make corrected  # fix the mapping's bugs in a copy of the XML, convert, build, diff -> docs/reference-diff-corrected.md
make test       # pytest; the diff tests read the DuckDB files above: skipped until they exist, failing when older than the code
make check      # all of the above, rebuilt from the current code, then lint
make lint
```

For another export: `.venv/bin/python -m pwc2dbt <export.xml> --project <dbt project dir> [--strict]`.
- It writes only `models/pwc2dbt/` (replaced on every run), `seeds/_pwc2dbt_seeds.yml`, `conversion_report.md` and `fivetran_connectors.md` (the Fivetran connectors the external sources need, by run-time connection), so it can point at an existing dbt project.
- Anything it can't translate becomes `null /* TODO(converter): ... */` and is listed in `conversion_report.md`. `--strict` still writes everything, then exits with 1 if there is any TODO or warning.
- An export whose definitions it cannot find (e.g. a shortcut to a folder that wasn't exported) stops with an error and exit code 2.

The generated models and report are committed, so the output can be read without running anything. The seed CSVs are fetched, not committed. jaffle-shop requires dbt ≥ 2.0; `make reference` runs it on 1.12.8 with `--no-version-check`, and it builds cleanly.

Code: `pwc2dbt/model.py` (XML → dataclasses), `expr.py` (expression parser and translator), `emit.py` (one model per target), `yaml_out.py` (sources, model and seed YAML). Scripts for the reference check are in `scripts/`; reports and the [agent log](docs/agent-log.md) in `docs/`.

## What is handled

- **Transformations:** Source Qualifier (one source), Expression, Filter, Sorter (including distinct and NULL ordering), Aggregator, Joiner (all four join types), Router (one CTE per group, including DEFAULT), Union (`pmuniontrans`, ports paired through `FIELDDEPENDENCY`).
- **Ports** in PowerCenter's evaluation order (inputs, variables top-down, outputs); each variable is computed once, as a column, and read by later ports. **Stateful variable ports**, which read the previous row: a previous-row copy becomes `lag()`; `IIF(cond, v + step, init)` and `IIF(cond, init, v + step)` (counters, running sums, and carry-forward without a step) become windows over restart groups, keeping PowerCenter's NULLs (a NULL step makes the sum NULL until the next restart; an assigned NULL is carried). All over the row order of the Sorter directly upstream.
- **Expressions:** Informatica precedence, NULL semantics of `||` and `IIF`, `ISNULL`, string and aggregate functions, `TRUNC`, `DATE_DIFF`, `TO_DATE`/`TO_CHAR` format strings, `SYSDATE`, and `$$PARAMETERS` as dbt vars.
- **Shortcuts** to sources, targets and transformations, when the shared folder is in the same export (PowerCenter adds it when exporting with dependencies).
- **Target types:** every target column is cast to its declared type. A bare Oracle `NUMBER` becomes `double`.
- **Sessions** are read for what changes the result, not translated. A session's overrides of an instance's SQL query, filter, join, pre/post SQL or table name, and a load mode other than plain inserts, are TODOs. A schema or owner override is a warning (dbt chooses the schema). A target's `Pre SQL` that only truncates that target is accepted: it is the full refresh a dbt table model already does (all 16 demo targets have one). A session parameter file is a warning on every model that uses `$$` parameters, since its values replace the defaults at run time; the demo's enriched session has one.

## Assumptions

- PowerCenter's default server settings: comparisons with NULL return NULL, and aggregates ignore NULLs.
- An Aggregator without group-by ports outputs no row for no input (it outputs the last row received), where SQL returns one row of NULLs.
- Two-digit years follow DuckDB (pivot at 69), not PowerCenter (current century); flagged as a warning.
- Division by zero is a row error in PowerCenter but `inf`/NULL in DuckDB; not translated.
- **A failing row fails the model.** PowerCenter rejects a row whose expression or target conversion fails (e.g. `TO_DATE('2024-13-45', …)`, an overflowing cast) and carries on; the demo's sessions have *Stop on errors* = 0. The SQL fails the whole model instead. That is deliberate: `try_*` functions would keep the row with a NULL, silently, where PowerCenter drops it.
- **Strings are cut to the precision of the port they are passed into**, as PowerCenter does silently (not within one transformation, and not at a target, where the database decides).
- **Tables are linked across mappings by schema and name.** Target definitions carry no schema, so it is taken from a session's `Table Name Prefix` or a `TRUNCATE TABLE schema.table` Pre SQL; without either, the link is by name only, with a warning. A table that several models write (PowerCenter appends them) is a TODO for its readers.
- One folder with mappings per export, DuckDB, full refresh, every model a `table`. Generated model names must not clash with the project's own: the converter stops if they do.
- **Faithful translation:** the converter never fixes the mapping's logic. Suspicious logic it can detect becomes a `WARNING(converter)` in the SQL and the report.

## What is not handled

Reported as TODO: Lookup, Normalizer, Sequence Generator, Update Strategy and other transformation types; mapplets; Source Qualifier overrides (SQL query, user-defined join, source filter, pre/post SQL, Select Distinct) and multi-source Source Qualifiers; functions outside the list above (e.g. `DECODE`, `SUBSTR`, `ROUND`, `ADD_TO_DATE`); aggregate expressions that mix aggregates with ungrouped ports; nested aggregates such as `MAX(COUNT(x))`; `TRUNC(number, precision)` with a non-literal precision; other stateful patterns, or ones without a Sorter directly upstream.

A TODO is a `null` placeholder, which can still fail to bind where it feeds an overloaded function (e.g. `date_trunc`). Not modelled at all: workflows, connections, pushdown, target load order and the contents of parameter files.

## Where the output is most likely wrong

1. **Stateful variable ports.** The converter assumes the Sorter's order reaches the Expression intact, in a single partition. Rows tied on the sort keys get one consistent order in the SQL, but not necessarily the one a PowerCenter session would see.
2. **Types.** Intermediate ports are not cast to their declared type, only target columns: an integer port computing `V / 2` keeps its fraction where PowerCenter converts it before an Aggregator sums it. With the session's "Enable high precision" off (as in the demo), PowerCenter computes Decimal ports as Double, about 15 significant digits; the SQL keeps exact decimals. Also implicit string/number/date conversions in comparisons.
3. **Session settings** that change NULL semantics ("Treat Null In Comparison Operators As", "Aggregate treat nulls as zero").
4. **Everything in the report marked TODO.** The demo has none; most real exports will.

## The demo mapping's own bugs, and how they were proven

The converted models build green, but `make diff` shows 20 divergences from jaffle-shop on 60 compared columns. Each has a root cause recorded in `scripts/diff_reference.py`, and a test fails on any unexplained one. All trace to the mapping, not the converter:

| # | Bug in the mapping | Effect |
|---|---|---|
| 1 | Dollar and cents connectors into `STG_ORDERS` and `STG_PRODUCTS` are crossed | Staging money columns swapped; lifetime spend, item subtotals and prices ×100 |
| 2 | Core recalculates dollars as `*_CENTS / 100` from those crossed columns | `orders.subtotal`/`tax_paid`/`order_total` divided by 100 twice |
| 3 | `JNR_ORDERS_ITEMS_AGG` is a Master Outer Join with *orders* as master | The 483 orders without items are dropped |
| 4 | `v_PREV_CUSTOMER_ID = CUSTOMER_ID` is assigned *before* it is compared | `customer_order_number` is a global counter, not per customer (flagged) |
| 5 | The same pattern in `EXP_MARK_FIRST_CUSTOMER` | `store_daily_kpis.unique_customers` is 0 everywhere (flagged) |
| 6 | `IIF(PERISHABLE = 'Y' OR PERISHABLE = '1', 1, 0)`, but the data holds `True`/`False` | `is_perishable` always 0 |

Not visible in this data: the Router DEFAULT groups are unconnected, so rows matching no group are dropped (flagged); `TO_DATE(…, 'YY')` (flagged); `JNR_SUPPLIES_PRODUCTS` is an inner join; the core sort keys are day-truncated.

**Proof** (`make corrected`): `scripts/correct_mapping.py` edits a copy of the XML (uncrosses the connectors, which fixes #1 and #2; swaps the joiner sides; reorders the two variable ports; accepts `'True'`), converts it with the *unchanged* converter and diffs again. The 20 divergences drop to 4, all on the 483 orders without items, where the mapping deliberately writes 0 and jaffle-shop NULL. A test asserts exactly that remainder. #5 has no jaffle-shop counterpart.

Limits of this check: it asserts *which* columns diverge, not by how much (the counts in `docs/reference-diff.md` show that on review), and it reads the DuckDB files as built: it fails when they are older than the converter or the XML, and `make check` rebuilds them first. The XML matches `dbt-labs/jaffle-shop`, not `jaffle_shop_duckdb`, so that is the reference.

## Tests

`make test`: the parser (`test_model.py`); the expression translator, whose tests mostly *run* the translated SQL in DuckDB and assert on values (`test_expr.py`); one small mapping per transformation type, converted and run in DuckDB with assertions on the rows (`test_emit.py`); the command line (`test_cli.py`); the reference diff (`test_reference_diff.py`); and a fuzzer (`test_fuzz_expr.py`, Hypothesis): random well-typed Informatica expressions, row-level and in an Aggregator, must translate without raising, render as Jinja as dbt compiles them, and bind in DuckDB (`EXPLAIN`) unless they contain a TODO. It found four bugs, kept as fixed examples. Test strength is measured with mutation testing (`make mutation`, mutmut on `expr.py` and `emit.py`): 85% of 2,247 mutants are killed. The first run killed 77%; the survivors pointed at untested behaviour (e.g. `OR` inside function arguments, `DECODE(a, b, 'DD')` mistaken for `DATE_DIFF` if an `and` became `or`, the `sql_type` mappings, descending sort keys), now covered by 30 tests. Of the 328 left, 123 change only warning text or the letter case of a string, and the rest are equivalent (e.g. one more helper CTE) or hit only through the fuzzer, which the mutation run leaves out. Every bug fixed after a review has a regression test that fails on the code before the fix.

## Where the coding agent got it wrong

The agent (Claude Code, Opus 5.5) made 16 mistakes that were caught; all are in the [agent log](docs/agent-log.md#where-the-agent-got-it-wrong-and-how-it-was-caught) with how each was caught. The ones that mattered most:

- **Silent data corruption with a green build.** It mapped the bare Oracle `number` (exported as precision 15, scale 0) to `decimal(15,0)`, which rounded `subtotal` and `tax_paid` to whole dollars. Caught while listing column types for the reference diff, then confirmed in Informatica's datatype reference.
- **Semantics from memory.** Four expression-language details (`NULL || NULL`, `IIF`'s default, date-part aliases, two-digit years) were wrong until checked against the Transformation Language Reference.
- **Bugs only independent reviews found.** Reviews run as separate agents, and then an external review, found 21 converter bugs the demo never exercises (and a fuzzer four more), e.g. a model that `ref()`-ed itself when a mapping reads and writes tables with the same name, counters that skipped numbers on tied sort keys, and a README claim (Source Qualifier overrides "reported as TODO") that the code did not honour.

The lesson: a green `dbt build` proved very little. Each real bug was found by diffing data against an independent reference, by checking a claim against vendor documentation, or by a review that didn't share the author's assumptions.

## Prompts and process

[docs/agent-log.md](docs/agent-log.md) has every prompt, starting with the initial one, and the step-by-step process. The exported conversation is in `docs/transcript.md`.

In short: profile the XML → interview to settle scope → approved plan → reviewed steps (scaffold, XML model, expression translator, SQL generation, stateful ports, reference diff, corrected-mapping proof, README and reviews), each committed only after review.

## Next steps

- **Row order through passive transformations.** Stateful ports currently need a Sorter directly upstream; tracing the order through Expressions and Filters would cover far more real mappings than new counter patterns.
- **Rejected rows.** An opt-in mode wrapping fallible expressions in `try_*`, filtering failed rows out and writing them to a companion `<model>__rejected` model, PowerCenter's reject file.
- **Other warehouses.** The hand-written parser fits Informatica's language; using sqlglot as the output layer would add Snowflake/BigQuery dialects and formatting.
