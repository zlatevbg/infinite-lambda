# Agent log

Tool: Claude Code (Opus 5.5). The full transcript is exported separately (`docs/transcript.md`).

## Prompts (verbatim, in order)

### 1. Initial prompt

> Hi Calude, I've created a new GitHub repo on /var/www/infinite-lambda
> Here's the link to a home assignment that I'd like to complete with your help: <assignment link, redacted: personal to the candidate>
> In short: it's an Informatica PowerCenter to dbt converter.
> Let's use Python for the converter since I have it installed on the host machine already.
> Please go through the requirements, download the demo XML workflow file which is based on the Jaffle Shop demo project here: https://github.com/dbt-labs/jaffle-shop
> I don't have dbt installed locally on the host - please advice what's the best approach for this: install it locally or create a small docker container to run the task?
> Please interview me and ask me clarifying questions until everything is clear and the scope is defined and then show me plan file for approval before starting the coding work.

### 2. Assignment text

The agent could not read the Ashby page (it renders client-side), so I pasted the assignment text itself.

### 3. Interview answers

Answered through the agent's multiple-choice interview (the recommended option, unless noted):

| Question | Answer |
|---|---|
| Scope | Generic converter, all 3 mappings / 16 targets |
| Stateful variable ports (the order-sequence bug) | Translate faithfully and warn; never silently fix source logic |
| Model shape | One model per target, one CTE per transformation |
| Validation | pytest unit tests + `dbt build` on DuckDB + data diff against jaffle-shop |
| Expression translation | Hand-written parser (no regex, no sqlglot) |
| Unsupported constructs | Emit with a TODO comment + warning; `--strict` fails |
| Dialect | DuckDB only |
| Agent log | Agent keeps this file up to date |
| Reference run | Clone jaffle-shop, run with `--no-version-check` |
| Output | Generated models committed into a thin hand-written dbt project |
| Seed data | Fetched by script, not committed |
| Git | Work on `main`, I review and commit each step |

### 4. Plan approval

> yes start step 1

### 5. Step 2

> seems good, commit and start step 2

### 6. Step 3

> commit and start step 3

### 7. Docs

The agent could not fetch docs.informatica.com (HTTP 403 for both the fetch tool and curl), so I pasted the Operator Precedence page and supplied the PowerCenter 10.5 Transformation Language Reference PDF locally (not committed; Informatica copyright).

### 8. Step 4

> commit and start step 4

### 9. Step 5

> commit and start step 5

### 10. Step 6

> commit and start step 6

### 11. Corrected-mapping experiment

> commit and do the corrected-mapping experiment

### 12. Step 7

> commit and start step 7

### 13. Step 7 commit

> commit step 7

### 14. External review

I pasted a review of the repository from a separate reviewer (converter bugs, nits, gaps against the assignment) and asked:

> Check this review findings and let me know what do you think

### 15. Second batch of review findings

I pasted further findings (type checks, readability refactors) and asked:

> Before doing the fixes, check these additional findings

### 16. Fixes

> go ahead, and redact the Ashby URL

### 17. Commit

> commit and keep the URL in history, it's fine

### 18. Sessions

I pasted a further review finding: sessions are ignored without a warning, although their overrides and parameter files change the result. Then:

> go ahead

### 19. Rejected rows and string precision

I pasted a finding that PowerCenter rejects one bad row where SQL fails the model, and asked the agent to update the README rather than switch to `try_*`. Then:

> Before commiting check this: String precision truncation is missing. [...] Check this against the docs before acting on it.

### 20. Cross-mapping links

While the agent worked, I pasted: tables are linked across mappings by name only; two mappings writing one table; model names clashing with an existing dbt project.

### 21. Variable ports, stateful patterns, empty aggregates

While the agent worked, I pasted: variable ports are pasted into every reader (exponential along a chain); carry-forward and running sums are not covered; an Aggregator with no group-by returns a row for no input, which PowerCenter does not. Then:

> I'll post more findings for you to check, fix whatever is really needed and I'll tell you when to commit. Here are some more findings: Make the reference test check fresh data. [...] Add a make check target that runs convert → build → diff → test, so the test can't pass on stale data.

### 22. Fuzzing and mutation testing

> To improve regressions what do you think if we fuzz the expression translator with `hypothesis`: generate random expressions and check that the output is either valid DuckDB (EXPLAIN succeeds) or contains a TODO. It must never crash and never produce invalid SQL silently. This would have caught the known nested-aggregate case and others like it. Also we can run mutation testing with `mutmut` on `expr.py` and `emit.py`. [...]

> commit this, then start with the hypothesis fuzzer

### 23. Mutation testing

> yes

(to committing the fuzzer and then running mutmut once on `expr.py` and `emit.py`)

## Where the agent got it wrong, and how it was caught

| # | What the agent did | How it was caught | Fix |
|---|---|---|---|
| 1 | Fetch script ran `dbt build` on jaffle-shop and assumed seeds load before models. jaffle-shop reads the raw tables via `source()`, so seeds are not upstream in the DAG; 6 staging models failed with "table does not exist" | Running the script | Run `dbt seed` explicitly before `dbt build` |
| 2 | Planned one shared DuckDB file for the reference and the converted project. Both need a `raw` schema (jaffle-shop hard-codes it; the XML's source owner is `RAW`), so our Oracle-typed seeds would have collided with jaffle-shop's | Agent noticed while listing the reference schemas, before it caused wrong results | Separate files: `.work/reference.duckdb` and `.work/pwc.duckdb`; the diff attaches both |
| 3 | Wrote the translator tests with `duckdb.sql(...).fetchone()` from memory. DuckDB 2.0 removed `fetchone()` on relations | 8 tests failed on the first run | `fetchall()[0][0]` |
| 4 | Implemented part of the expression semantics from search snippets and memory. Checking against the reference PDF showed four gaps: (a) `NULL \|\| NULL` must be NULL, not `''`; (b) `IIF` without value2 returns 0 / `''` / NULL by value1's type, not always NULL; (c) date-part aliases (`HH24`, `MON`, `DDD`, `Y`, ...) were missing; (d) the 2-digit-year caveat was vague. With `YY`, PowerCenter's `TO_DATE` always uses the current century; DuckDB pivots at 69 | You supplied the reference PDF; the agent checked each assumption against it | Fixed all four; added tests that use the PDF's own examples (`DATE_DIFF` = -2100 hours, `'alpha' \|\| NULL`) |
| 5 | First version of the emitter tests created every input table as `varchar`, and declared numeric source fields as strings. One test also gave a source and a target instance the same name, which a real export cannot do | 5 tests failed with DuckDB binder errors and a `KeyError`. The converter was fine; the test harness was wrong | Harness creates tables typed from the source definitions (as the seeds are); targets can have their own instance name |
| 6 | First draft of the stateful-port code had two logic bugs. (a) A variable already resolved to `lag()` still counted as "not yet evaluated", which would have rejected the correct previous-row idiom. (b) The "assigned before compared" check only looked at ports physically after the variable, but PowerCenter evaluates all output ports after all variables, whatever their position. One new test also used `%` on a string column | (a) and (b): the agent's own re-read of its diff before running anything, then checking the evaluation order in Informatica's port-order docs. The test bug: a DuckDB binder error | Fixed both; the test now uses a string condition |
| 7 | Mapped the export's Oracle `number` (precision 15, scale 0) to `decimal(15,0)`. It is an unconstrained Oracle NUMBER, which PowerCenter reads as Double; 15 is Double's default precision. `stg_orders.subtotal` and `tax_paid` were silently rounded to whole dollars, and `dbt build` was green | The agent noticed `subtotal DECIMAL(15,0)` while listing column types for the reference diff, then confirmed it in Informatica's Oracle datatype reference | `number` -> `double`; regression test added |
| 8 | In the corrected-mapping experiment, flipped the joiner's master/detail flags but kept the downstream ORDER_ID connector on the (now master) side, so the 483 recovered orders came out with a NULL key | The diff showed 483 rows only ours and 483 only in jaffle-shop: same count, keys not matching | The swap also rewires the outgoing key connector to the detail-side port |
| 9 | Shipped nine converter bugs the demo never exercises: `lag()` returned NULL on the first row instead of the variable's initial value (0 / '' / 1/1/0001); a counter restarting at a port value re-evaluated it on every row instead of the restart row; a distinct Sorter deduplicated only on the ports read downstream; `_alias` dropped the alias of `up.a - up.net` because it ended in `.net`; Aggregator expressions on ungrouped ports made invalid SQL; a numeric `$$PARAM` without default rendered `None`; an unknown source type wrote `None` into `_seeds.yml`; mapplets and shortcuts crashed with a `KeyError`; two target instances of one table produced two models with the same name | Final review: a correctness review (`/code-review`) and a test-gap review, run as separate agents. Two findings were raised by both | Fixed all nine, one regression test each; all nine tests fail on the pre-fix code. Demo output unchanged |
| 10 | Six more converter bugs, plus a false README claim. (a) `ref()` was used for any source whose name some mapping writes, so a mapping reading `RAW.CUSTOMERS` and writing `DW.CUSTOMERS` produced a model that referenced itself. (b) Source Qualifier overrides were logged as warnings while the README said TODO, and a Source Qualifier with no source crashed. (c) `\|\|` chains doubled the SQL per operand (155 KB for 12). (d) `lag()`, the running sum and `row_number()` each re-sorted by the Sorter keys, so on ties a counter could skip or repeat numbers. (e) Converting into a new project crashed (no `seeds/`), and `models/` was wiped, user models included. (f) Shortcuts were not resolved, and a second (shared) folder in the export would have overwritten `_sources.yml` | An external review, then verified by the agent. Not every finding held: the reviewer said mapplet instances have `TYPE="TRANSFORMATION"`. Real exports on GitHub show `TYPE="MAPPLET"` plus `TRANSFORMATION_TYPE="Mapplet"`; the agent checked and kept its test XML. Looking at those exports also showed how shortcuts appear (a second, shared `<FOLDER>`), which turned "raise a clear error" into resolving them | All fixed with regression tests, which fail on the pre-fix code (the tie test included). Stateful windows now share one `row_number()`. Demo output and both diffs unchanged |
| 11 | Ignored everything outside the mapping graph without a word: session overrides, the session's parameter file, and target `Pre SQL` in the mappings (the Source Qualifier check never looked at targets). In the demo, all 16 targets truncate themselves in `Pre SQL`, and the enriched session reads `$$RUN_DATE` from a parameter file | External review; the agent then profiled the demo's sessions. The review's counts overstated it: none of the 142 session instances carries an override, and "Truncate target table option" is `NO` everywhere, because the truncate is in the target's `Pre SQL` instead | Sessions and target attributes are parsed and reported (TODO when the result changes, warning for schema overrides and parameter files). The demo gains one warning and no TODOs |
| 12 | Ignored string precision. PowerCenter silently cuts a string to the precision of the port it is passed into; every string was `varchar` without a length. The same class of silent bug as #7 | Review finding; the agent checked it against the Transformation Language Reference (silent on it) and then Informatica's knowledge base (KB 625315: truncation at the next transformation's port, not within one Expression) | Truncation at receiving ports; three tests, two of which fail on the old code. No demo column is long enough to be cut |
| 13 | Linked tables across mappings by name only, so a reader of `RAW.CUSTOMERS` would get the model of a mapping writing `DW.CUSTOMERS`; a table written by two models was silently linked to one; generated model names could shadow the project's own | Review finding | Schema taken from the session's Table Name Prefix or the target's `TRUNCATE TABLE schema.table` Pre SQL and matched against the source owner (all demo links match on schema); name-only links warn; several writers is a TODO; the CLI stops on a model-name clash |
| 14 | Pasted each variable port's SQL into every reader, so `v2 = v1 + v1, v3 = v2 + v2` grew exponentially; covered only literal-step counters, not running sums or carry-forward; an Aggregator without group-by returned one row for no input | Review finding; the agent checked the empty-input case in the Transformation Guide ("returns one row for all input rows … the last row received") and Informatica forum threads | Variables computed once in helper steps; one restart-group window for counters, running sums and carry-forward with PowerCenter's NULL rules; `having count(*) > 0`. Six tests, all failing on the old code |
| 15 | The reference test read whatever DuckDB file was last built, so it could pass on stale data | Review finding | The test fails when a DuckDB file is older than the converter or the XML; `make check` rebuilds everything first |
| 16 | Four translator bugs no test or review had found: `TRUNC(x, port)` (DuckDB needs a constant precision); `TRUNC(SYSDATE)` or `TRUNC(IIF(…, date, date))` truncated as numbers, because `type_of` knew few constructs; nested aggregates emitted as invalid SQL; a string literal or TODO comment containing `{{`, `{%` or `{#` broke dbt's Jinja compile of the whole project | Hypothesis fuzzer, typed expressions checked with Jinja rendering and DuckDB `EXPLAIN` | TODO for the first and third; `type_of` covers every translated construct; literals split around `{`, TODO comments space it out. Each is a fixed example in the fuzzer, failing on the old code |

## Process outline

1. **Requirements and input analysis.** The agent profiled the XML with ad-hoc scripts: transformation types, functions used, joiner types, router groups, variable ports and session overrides. Findings:
   - The XML matches `dbt-labs/jaffle-shop`, not the `jaffle_shop_duckdb` project linked in the brief.
   - Several traps, e.g. the variable-port ordering bug.
2. **Interview.** Three rounds of multiple-choice questions to settle scope and approach (see the table above).
3. **Plan.** Written to a plan file and approved before any code.
4. **Step 1, scaffold.**
   - Set up the venv and pinned `requirements.txt`.
   - Checked that `dbt run --help` lists `--no-version-check` in dbt-core 1.12.8.
   - Fetched the reference and built jaffle-shop green on DuckDB (46 pass).
5. **Step 2, XML model.**
   - Before writing the parser, the agent checked the exact element and attribute shapes in the export. This changed the plan: Union ports are paired through `FIELDDEPENDENCY` (explicit input->output), not by position, and Router output ports carry `REF_FIELD`.
   - Wrote `pwc2dbt/model.py` (stdlib `ElementTree` -> dataclasses), with tests on a synthetic XML fixture plus sanity checks on the demo export.
6. **Step 3, expression translator.**
   - The agent tried to read Informatica's language reference for operator precedence, IIF, DATE_DIFF, date formats and `||`. docs.informatica.com returns 403 to automated fetches, so it fell back to web-search snippets of the same pages. These confirmed:
     - precedence: unary/NOT > `* / %` > `+ -` > `||` > comparisons > AND > OR, left to right;
     - IIF without value2 returns 0 / '' / NULL depending on type;
     - DATE_DIFF returns date1 - date2 as a double.
   - Not confirmed at first: the relative order of `=`/`<>` vs `<`/`>`. The pasted page and the PDF later confirmed the parser's order: `<`/`>` above `=`/`<>`.
   - Doc-verified semantics that remain as runtime assumptions (PowerCenter server settings): comparisons with NULL return NULL (the default "Treat Null In Comparison Operators As"); aggregates treat NULL as NULL, not 0; division by zero is a row error in PowerCenter but `inf` in DuckDB.
   - Wrote `pwc2dbt/expr.py`: a tokenizer, a precedence-climbing parser, then the AST rendered to DuckDB SQL. Child operations are always parenthesised, so SQL's different precedence rules (e.g. NOT) can't change the meaning.
   - Most tests execute the translated SQL in DuckDB instead of comparing strings, so they check the value, not just the text.
   - Smoke run: all 189 expressions in the demo translate; the only issue raised is the expected 2-digit-year caveat.
7. **Step 4, SQL generation.**
   - Wrote `pwc2dbt/emit.py`: one model per target, one CTE per transformation instance. Port references are resolved through connectors, and the final select casts each column to the target column type.
   - Wrote `pwc2dbt/yaml_out.py` (sources, models and seed column types derived from the XML) and the CLI.
   - Emitter tests build a tiny mapping per transformation type, run the generated SQL in DuckDB and assert on rows.
   - `dbt seed` + `dbt build` passed on the first run (6 seeds, 16 models).
   - The agent then compared row counts with jaffle-shop rather than stopping at "green". `orders` had 483 fewer rows: exactly the orders with no items. The cause is `JNR_ORDERS_ITEMS_AGG`, a Master Outer Join with orders as the *master*. Informatica's documented semantics keep all *detail* rows and drop unmatched master rows (checked against the Joiner docs via search, not memory), so the converter is faithful and the mapping loses those orders. The mapping's own `IIF(ISNULL(...), 0, ...)` guards on the item aggregates suggest its author expected orders without items to survive, i.e. master and detail were swapped.
8. **Step 5, stateful variable ports.**
   - Informatica evaluates input ports, then variable ports top-down, then output ports (Transformation Guide, "Port order"). Reading a variable before this row assigns it yields the previous row's value. Two patterns translate to window functions over the keys of the Sorter directly upstream (its NULL ordering is taken from "Null Treated Low"):
     - previous-row copy (`v_PREV = X`, read by an earlier variable) -> `lag(X)`;
     - counter (`IIF(cond, v + k, init)`) -> a running count that restarts whenever `cond` is not TRUE.
   - Other stateful patterns, or no Sorter upstream, remain TODOs.
   - Added a warning for the demo's bug: `v_X = PORT` assigned, then compared with `PORT` later in the same row, so the comparison is always TRUE.
   - Results on the demo:
     - `customer_order_number` is a global 1..61,465 counter (jaffle-shop: per customer);
     - `store_daily_kpis.unique_customers` is 0 in every row.
     - Both are faithful to the mapping as written, and both are flagged.
   - Tests cover the correct idiom (per-customer 1,2,1,2,3), the demo's buggy ordering (1..5), restart-on-false, a missing Sorter and an unsupported pattern.
9. **Step 6, reference diff.**
   - `scripts/diff_reference.py` (`make diff`) joins each converted staging/core table with jaffle-shop's on its key. It compares 60 columns by value: renamed columns are paired explicitly, timestamps are truncated to the day where the mapping does that, and booleans are compared as 0/1.
   - Every mismatch must have a root cause listed in the script; `tests/test_reference_diff.py` fails on an unexplained mismatch and on a listed one that stops reproducing.
   - 20 divergences, all traced to the mapping rather than the converter:
     - crossed dollar/cents connectors into `STG_ORDERS` and `STG_PRODUCTS` (a new trap found by the diff), which then propagate x100 into lifetime spend and order item totals;
     - core recalculates dollars from the crossed `*_CENTS` columns, dividing by 100 twice;
     - the Master Outer Join side;
     - the variable-order bug;
     - the `'Y'/'1'` perishable flag.
   - Every other compared column matches exactly. Report: `docs/reference-diff.md`.
10. **Corrected-mapping experiment.**
    - `scripts/correct_mapping.py` (`make corrected`) fixes the four mapping bugs in a copy of the XML, then converts it with the unchanged converter, builds it into `.work/corrected.duckdb` and diffs it against jaffle-shop.
    - The four fixes: uncross the connectors, swap the joiner sides, reorder the two variable ports, accept `'True'` as perishable.
    - Result (`docs/reference-diff-corrected.md`): 20 divergences become 4, all on the 483 orders without items, where the mapping deliberately writes 0 and jaffle-shop writes NULL.
    - A pytest asserts exactly that remainder. This is the evidence that the divergences come from the mapping, not the converter.
11. **Step 7, README and review.**
    - Ran three reviews in parallel as separate agents: correctness (`/code-review`), code quality, and the tests themselves (do they assert behaviour or just mock/SQL text, and what wrong data would slip through).
    - Correctness: 9 bugs, all outside what the demo exercises (mistake #9). Fixed with a regression test each.
    - Code quality: applied the cheap ones (constants for raw strings, one tree walk instead of two, small simplifications). Left the larger refactors (splitting `expression()`, merging `translate`/`translate_node`) as they would not change behaviour.
    - Tests: the new tests cover the gaps found. Not done, and recorded in the README: the reference-diff test checks which columns diverge, not by how much; intermediate ports are not cast to their declared type.
12. **External review.**
    - You pasted two batches of findings from an outside review; the agent checked each against the code before agreeing, and against real PowerCenter exports on GitHub where the claim was about the XML format (mistake #10).
    - Fixed: the six converter bugs; `SYSDATE`/`SESSSTARTTIME`; escaped parameter defaults; one datatype classifier (case-insensitive) instead of four lists.
    - Refactored, with no behaviour change (the demo's diff reports came out byte-identical): issues carry their kind instead of a text prefix, and the translator reports them through a callback, which removed two copy-forward helpers; `expression()` split into named steps; the counter pattern matched by one function; a `Node` type for the expression tree.
    - README trimmed, `--strict` described as it behaves, next steps added; the personal assignment link redacted from this log.
13. **Sessions.**
    - Profiled the demo's sessions before changing anything, and checked real exports on GitHub for where session overrides live: `ATTRIBUTE` children of `SESSTRANSFORMATIONINST`, e.g. `Sql Query` on a Source Qualifier, `Table Name Prefix` on a target, `Owner Name` on a source.
    - Sessions and target-instance attributes are now parsed. Overrides that change the result are TODOs; schema overrides and parameter files are warnings; a target `Pre SQL` that only truncates that target is accepted as dbt's full refresh.
    - Demo: one new warning (the enriched session's parameter file, on the one model using `$$RUN_DATE`), still 0 TODOs; diff reports unchanged.
14. **Row errors, string precision, cross-mapping links.**
    - Row errors: documented, not emulated. `try_*` would keep a bad row as NULL where PowerCenter drops it; a faithful rejected-rows model is listed as a next step.
    - String precision: verified in Informatica's knowledge base before changing anything, then implemented at receiving ports.
    - Links: by schema and name where the schema can be recovered, which it can for every demo target (their truncate Pre SQL names it).
    - Demo diff reports unchanged.
15. **Variables, stateful patterns, empty aggregates, fresh reference data.** All fixed with tests that fail on the old code; `make check` runs the whole chain. Demo diff reports unchanged.
16. **Fuzzer.** A typed Hypothesis generator over the translator's functions and operators, plus arbitrary text for the parser. The property was relaxed from "always binds" to "binds unless it contains a TODO" (the user's), after the fuzzer showed an untyped `null` placeholder fails inside overloaded functions; Jinja rendering stays strict, since a broken template fails the whole dbt project.
17. **Mutation testing.** mutmut on `expr.py` and `emit.py` with the deterministic tests: 77% killed. The survivors were sorted by script into message-only, string and logic changes, and the logic ones were read one by one; about 25 showed untested behaviour and got tests (no new bug: each mutant was a bug that would have shipped silently). 85% killed after. Two of the new tests first missed their mutant (`SUBSTR(a, 1, 2)` still became a TODO under the `or` mutant; the `OR` test only covered the first argument), caught by rerunning mutmut, not by trusting the tests.
