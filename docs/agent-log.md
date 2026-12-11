# Agent log

Tool: Claude Code (Opus 5.5). The full transcript is exported separately (`docs/transcript.md`).

## Prompts (verbatim, in order)

### 1. Initial prompt

> Hi Calude, I've created a new GitHub repo on /var/www/infinite-lambda
> Here's the link to a home assignment that I'd like to complete with your help: https://you.ashbyhq.com/Infinite%20Lambda/assignment/41a7a034-6aa0-423e-b4b5-35be99067205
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

## Where the agent got it wrong, and how it was caught

| # | What the agent did | How it was caught | Fix |
|---|---|---|---|
| 1 | Fetch script ran `dbt build` on jaffle-shop and assumed seeds load before models. jaffle-shop reads the raw tables via `source()`, so seeds are not upstream in the DAG; 6 staging models failed with "table does not exist" | Running the script | Run `dbt seed` explicitly before `dbt build` |
| 2 | Planned one shared DuckDB file for the reference and the converted project. Both need a `raw` schema (jaffle-shop hard-codes it; the XML's source owner is `RAW`), so our Oracle-typed seeds would have collided with jaffle-shop's | Agent noticed while listing the reference schemas, before it caused wrong results | Separate files: `.work/reference.duckdb` and `.work/pwc.duckdb`; the diff attaches both |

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
