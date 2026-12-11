# pwc2dbt: Informatica PowerCenter mapping → dbt

`pwc2dbt` converts a PowerCenter mapping export (XML) into a dbt project for DuckDB. It produces one model per target table and one CTE per transformation. It is generic: nothing about the jaffle-shop demo is hard-coded. All three mappings in [the demo export](input/FLOWLINE_DEMO_JAFFLESHOP.xml) (from `infinitelambda/flowline-pwc-demo`) convert to 16 models that build green. The converted staging and core tables were then diffed column by column against [`dbt-labs/jaffle-shop`](https://github.com/dbt-labs/jaffle-shop).

## How to run

Requires Python 3.14 with `venv`, `git` and `make`. dbt runs from the venv; no Docker or warehouse is needed.

```bash
make setup      # .venv + pinned dbt-core 1.12.8, dbt-duckdb 1.11.1, pytest, ruff
make convert    # XML -> dbt_project/models/** + dbt_project/conversion_report.md
make reference  # clone jaffle-shop (pinned SHA), copy its raw CSVs as seeds, build it -> .work/reference.duckdb
make build      # dbt seed + dbt build of the converted project -> .work/pwc.duckdb
make diff       # converted vs jaffle-shop -> docs/reference-diff.md
make corrected  # fix the mapping's bugs in a copy of the XML, convert, build, diff -> docs/reference-diff-corrected.md
make test       # pytest (the diff tests are skipped until reference/build/corrected have run)
make lint
```

To convert any other export, run `.venv/bin/python -m pwc2dbt <export.xml> --project <dbt project dir> [--strict]`. Without `--strict`, anything the converter can't translate is emitted as `null /* TODO(converter): ... */` and listed in `conversion_report.md`. With `--strict`, the conversion fails instead.

- **dbt version:** jaffle-shop requires dbt ≥ 2.0, so `make reference` runs it on 1.12.8 with `--no-version-check`. It builds cleanly.
- **Seeds:** the raw CSVs are fetched by the script and not committed.
- **Generated output:** the generated models and `conversion_report.md` *are* committed, so the output can be reviewed without running anything.

## Layout

| Path | What |
|---|---|
| `pwc2dbt/model.py` | XML → dataclasses (sources, targets, transformations, ports, connectors, instances) |
| `pwc2dbt/expr.py` | Informatica expression language: tokenizer, precedence-climbing parser, translation of the AST to DuckDB SQL |
| `pwc2dbt/emit.py` | One model per target: walks the connectors upstream from the target, one CTE per instance; stateful variable ports → window functions |
| `pwc2dbt/yaml_out.py` | `_sources.yml`, per-mapping model YAML (`not_null` tests from the targets), seed column types |
| `dbt_project/` | Thin hand-written dbt project; `models/` is generated |
| `scripts/` | Reference fetch, reference diff, corrected-mapping experiment |
| `docs/` | Diff reports, [agent log](docs/agent-log.md) (prompts, agent mistakes, process) |

## What is handled

- **Transformations:** Source Qualifier (single source), Expression, Filter, Sorter (including distinct and NULL ordering), Aggregator, Joiner (normal, master outer, detail outer, full outer), Router (one CTE per group, including DEFAULT), and Union (a Custom Transformation `pmuniontrans`, with ports paired through `FIELDDEPENDENCY`).
- **Naming:** reusable instances are aliased (`TRANSFORMATION_NAME`), and Router output ports are followed through `REF_FIELD` to their input port.
- **Ports:** inputs, outputs, variables and their evaluation order: input ports, then variable ports top-down, then outputs. Unconnected output ports take their default value.
- **Stateful variable ports:** these read the previous row's value. Two patterns are translated over the keys of the Sorter directly upstream (honouring "Null Treated Low"):
  - a previous-row copy becomes `lag()`;
  - a counter, `IIF(cond, v + k, init)`, becomes a running count that restarts when `cond` is not true.
- **Expressions:** Informatica operator precedence; `||` NULL semantics; `IIF` (including its type-dependent default when value2 is omitted); `ISNULL`; arithmetic and comparisons; `UPPER` / `LOWER` / `LTRIM` / `RTRIM` / `ABS`; aggregate functions; `TRUNC` on dates and numbers; `DATE_DIFF`; `TO_DATE` / `TO_CHAR` with the format-string mapping; mapping parameters such as `$$RUN_DATE`, which becomes the dbt var `run_date`.
- **Aggregator expressions on ungrouped ports:** PowerCenter returns the last row's value; these become `any_value()` with a warning, or a TODO when mixed with an aggregate function.
- **Target types:** every target column is cast to its target datatype. A bare Oracle `NUMBER` becomes `double`, `NUMBER(p,s)` becomes `decimal(p,s)`.

## Assumptions

- **NULL handling** follows PowerCenter's default server settings: comparisons with NULL return NULL, and aggregates ignore NULLs (they are not treated as 0).
- **Two-digit years:** PowerCenter's `TO_DATE` with `YY` puts every year in the current century, while DuckDB's `%y` pivots at 69. The converter emits DuckDB's behaviour and raises a warning. Years in the demo data are unaffected.
- **Division by zero** is a row error in PowerCenter but `inf`/NULL in DuckDB. The converter does not translate it.
- **One folder per export**, a single target database (DuckDB) and full refresh. Every model is materialized as `table`, and the `sources` point at the seeds in schema `raw`.
- **Faithful translation:** the converter never fixes the mapping's logic. Suspicious logic it can detect becomes a `WARNING(converter)` in the SQL and in the report.

## What is not handled

These are reported as a TODO, or fail under `--strict`:
- Lookup, Normalizer, Sequence Generator, Update Strategy, Stored Procedure, Java, Transaction Control and any other custom transformation;
- Source Qualifier SQL override, user-defined join, source filter, pre/post SQL and `Select Distinct`;
- a Source Qualifier with more than one source;
- mapplets and shortcuts (emitted as a NULL-producing placeholder step);
- functions outside the list above, e.g. `DECODE`, `SUBSTR`, `INSTR`, `ROUND`, `LPAD`, `ADD_TO_DATE`;
- stateful variable patterns other than the two above, or with no Sorter directly upstream.

Not modelled at all: sessions and workflows (including session-level overrides, connection settings and pushdown), mapplets, incremental loads and target load order, and update strategies such as upsert or delete. The ordering of rows into a stateful Expression is only traced through a Sorter *directly* upstream.

## Where the output is most likely wrong

1. **Stateful variable ports.** In PowerCenter, the previous row is whatever arrived last, which depends on partitioning and on every transformation between the Sorter and the Expression. The converter assumes the Sorter's order holds and that there is a single partition. With ties in the sort keys, `lag()` and the counter can pick a different "previous" row than a PowerCenter session would.
2. **Type edge cases.** Intermediate ports are not cast to their declared type; only target columns are. An integer Expression port computing `V / 2` keeps its fraction where PowerCenter would convert it before an Aggregator sums it. Other edge cases include precision and rounding of `decimal` vs PowerCenter's Decimal (28 digits), Double vs high-precision mode, implicit string ↔ number ↔ date conversions in comparisons, and two-digit years.
3. **Server-setting-dependent semantics.** If a session sets "Treat Null In Comparison Operators As" or "Aggregate treat nulls as zero", the output differs.
4. **Anything the report lists as TODO.** It isn't the case for the demo (0 TODOs), but it will be for most real exports.

## The demo mapping's own bugs, and how they were proven

The converted models build green, but `make diff` shows 20 divergences from jaffle-shop on 60 compared columns. Every divergence has a root cause recorded in `scripts/diff_reference.py`, and a test fails on any unexplained divergence. All of them trace to the mapping, not the converter. The converter flags the ones it can detect:

| # | Bug in the mapping | Effect |
|---|---|---|
| 1 | Dollar and cents connectors into `STG_ORDERS` and `STG_PRODUCTS` are crossed | Staging money columns are swapped; lifetime spend, item subtotals and prices come out ×100 |
| 2 | Core recalculates dollars as `*_CENTS / 100` from those crossed columns | `orders.subtotal`/`tax_paid`/`order_total` are divided by 100 twice |
| 3 | `JNR_ORDERS_ITEMS_AGG` is a Master Outer Join with *orders* as master | The 483 orders without items are dropped |
| 4 | `v_PREV_CUSTOMER_ID = CUSTOMER_ID` is assigned *before* it is compared | `customer_order_number` is a global counter instead of a per-customer one (flagged) |
| 5 | The same pattern in `EXP_MARK_FIRST_CUSTOMER` | `store_daily_kpis.unique_customers` is 0 everywhere (flagged) |
| 6 | `IS_PERISHABLE = IIF(PERISHABLE = 'Y' OR PERISHABLE = '1', 1, 0)`, but the data holds `True`/`False` | Always 0 |

Other things worth knowing, which don't show up as diffs on this data:
- the Router DEFAULT groups are unconnected, so rows matching no group (including NULLs) are dropped (flagged);
- `TO_DATE(…, 'YY')` (flagged);
- `JNR_SUPPLIES_PRODUCTS` is an inner join, so supplies for unknown products would be dropped;
- the core sort keys are day-truncated, so the order of a customer's orders within one day falls back to `ORDER_ID`.

**Proof** (`make corrected`): `scripts/correct_mapping.py` makes four edits to a copy of the XML: it uncrosses the connectors (#1, which also fixes #2), swaps the joiner sides (#3), reorders the two variable ports (#4) and accepts `'True'` as perishable (#6). #5 is left alone, since `store_daily_kpis` has no jaffle-shop counterpart. It then converts the copy with the *unchanged* converter and diffs again. The 20 divergences drop to 4. All 4 are on those 483 orders, where the mapping deliberately writes 0 for missing item totals and jaffle-shop writes NULL. A test asserts exactly this remainder. See [docs/reference-diff.md](docs/reference-diff.md) and [docs/reference-diff-corrected.md](docs/reference-diff-corrected.md).

> The XML corresponds to `dbt-labs/jaffle-shop` (columns, `ordered_at`, supplies), not to `jaffle_shop_duckdb`, so that is the reference used.

Limit of the reference check: the diff test asserts *which* columns diverge, not by how much. A new bug in a column that already diverges would pass it; the counts in `docs/reference-diff.md` show it on review. The test also reads the DuckDB files as last built, so run `make convert build diff` before `make test`.

## Tests

`make test` runs these suites:

| Suite | What it checks |
|---|---|
| `test_model.py` | The XML parser, on a synthetic fixture |
| `test_expr.py` | The expression translator. Most tests *execute* the translated SQL in DuckDB and assert on the value, using the PDF reference's own examples where it has them. |
| `test_emit.py` | One small mapping per transformation type, built in code, converted, run in DuckDB, with assertions on the rows. Covers the four join types, router/union, sorter distinct, the stateful patterns (the correct idiom gives a per-key sequence; the demo's ordering gives a global counter plus a warning), and that TODOs are produced. |
| `test_reference_diff.py` | Every divergence from jaffle-shop has a listed root cause, and every listed one still reproduces. The corrected mapping leaves only the 0-vs-NULL difference. |

## Where the coding agent got it wrong

The agent (Claude Code, Opus 5.5) made 9 mistakes that were caught. They are listed in full, with how each was caught, in [docs/agent-log.md](docs/agent-log.md#where-the-agent-got-it-wrong-and-how-it-was-caught). The ones that mattered most:

- **Silent data corruption with a green build.** The agent mapped the export's bare Oracle `number` (shown as precision 15, scale 0) to `decimal(15,0)`. That rounded `subtotal` and `tax_paid` to whole dollars. It was caught only because the agent listed column types while setting up the reference diff, then confirmed in Informatica's datatype reference that a bare NUMBER is read as Double.
- **Semantics from memory.** Four expression-language details (`NULL || NULL`, `IIF`'s default, date-part aliases, two-digit years) were wrong until checked against the Transformation Language Reference PDF.
- **A join-side fix that nulled the key.** The corrected-mapping experiment's first master/detail swap left the downstream `ORDER_ID` on the wrong side. It was caught by the diff: 483 rows only ours and 483 only in jaffle-shop.

- **Bugs only an independent review found.** A correctness review and a test review, run as separate agents at the end, found 9 real converter bugs that the demo never exercises. Among them: the first row of a previous-row variable read NULL instead of the variable's initial value; a distinct Sorter deduplicated on too few columns; a mapplet crashed the converter. Each fix has a regression test, and every one of those tests fails on the pre-fix code.

The general lesson: "`dbt build` is green" proved very little. Each real bug was found by comparing data against an independent reference, or by checking a claim against the vendor documentation.

## Prompts and process

[docs/agent-log.md](docs/agent-log.md) has every prompt given to the agent verbatim, starting with the initial one, and the step-by-step process outline. The exported conversation is in `docs/transcript.md`.

In short, the process was:
1. Profile the XML.
2. Interview to settle scope.
3. Write a plan and get it approved.
4. Build in reviewed steps: scaffold, XML model, expression translator, SQL generation, stateful ports, reference diff, corrected-mapping proof, README and review. Each step was committed only after the user reviewed it.
