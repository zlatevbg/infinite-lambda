"""Compare the converted models (.work/pwc.duckdb) with dbt-labs/jaffle-shop
(.work/reference.duckdb) on the columns both sides have, and write docs/reference-diff.md.

Every mismatch must appear in KNOWN_DIVERGENCES with its root cause; tests/test_reference_diff.py
fails on an unexplained mismatch and on a listed divergence that no longer happens.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parent.parent
PWC_DB = ROOT / ".work" / "pwc.duckdb"
CORRECTED_DB = ROOT / ".work" / "corrected.duckdb"  # scripts/correct_mapping.py
REF_DB = ROOT / ".work" / "reference.duckdb"
REPORT = ROOT / "docs" / "reference-diff.md"
CORRECTED_REPORT = ROOT / "docs" / "reference-diff-corrected.md"


def day(col: str) -> str:
    return f"date_trunc('day', {col})"


def flag(col: str) -> str:
    return f"{col}::integer"


# table -> (key columns, {our column: jaffle-shop expression})
STG_PRODUCTS = (
    ["product_id"],
    {
        "product_name": "product_name",
        "product_type": "product_type",
        "product_price": "product_price",
        "product_description": "product_description",
        "is_food_item": flag("is_food_item"),
        "is_drink_item": flag("is_drink_item"),
    },
)
STG_SUPPLIES = (
    ["supply_id", "product_id"],  # supply_id alone is not unique in jaffle-shop
    {
        "supply_name": "supply_name",
        "supply_cost": "supply_cost",
        "is_perishable": flag("is_perishable_supply"),
    },
)
TABLES = {
    "stg_customers": (["customer_id"], {"customer_name": "customer_name"}),
    "stg_locations": (
        ["location_id"],
        {"location_name": "location_name", "opened_date": "opened_date", "tax_rate": "tax_rate"},
    ),
    "stg_orders": (
        ["order_id"],
        {
            "customer_id": "customer_id",
            "location_id": "location_id",
            "ordered_at_day": day("ordered_at"),
            "subtotal_cents": "subtotal_cents",
            "tax_paid_cents": "tax_paid_cents",
            "order_total_cents": "order_total_cents",
            "subtotal": "subtotal",
            "tax_paid": "tax_paid",
            "order_total": "order_total",
        },
    ),
    "stg_order_items": (["order_item_id"], {"order_id": "order_id", "product_id": "product_id"}),
    "stg_products": STG_PRODUCTS,
    "stg_supplies": STG_SUPPLIES,
    "customers": (
        ["customer_id"],
        {
            "customer_name": "customer_name",
            "lifetime_orders": "count_lifetime_orders",
            "first_order_date": day("first_ordered_at"),
            "last_order_date": day("last_ordered_at"),
            "lifetime_spend_pretax": "lifetime_spend_pretax",
            "lifetime_tax_paid": "lifetime_tax_paid",
            "lifetime_spend": "lifetime_spend",
            "customer_type": "customer_type",
        },
    ),
    "orders": (
        ["order_id"],
        {
            "customer_id": "customer_id",
            "location_id": "location_id",
            "ordered_at_day": day("ordered_at"),
            "subtotal": "subtotal",
            "tax_paid": "tax_paid",
            "order_total": "order_total",
            "order_items_subtotal": "order_items_subtotal",
            "order_cost": "order_cost",
            "has_food_items": flag("is_food_order"),
            "has_drink_items": flag("is_drink_order"),
            "customer_order_number": "customer_order_number",
        },
    ),
    "order_items": (
        ["order_item_id"],
        {
            "order_id": "order_id",
            "product_id": "product_id",
            "ordered_at_day": day("ordered_at"),
            "product_name": "product_name",
            "product_price": "product_price",
            "is_food_item": flag("is_food_item"),
            "is_drink_item": flag("is_drink_item"),
            "supply_cost_per_product": "supply_cost",
        },
    ),
    "products": STG_PRODUCTS,
    "supplies": STG_SUPPLIES,
}

# (table, column or "rows") -> root cause. Filled in from investigation, not to make
# the diff pass: each entry names the mapping step responsible.
_CROSSED_ORDERS = (
    "Crossed connectors in m_FL_JS_STAGING_FULL: SRT_ORDERS.SUBTOTAL/TAX_PAID/ORDER_TOTAL"
    " (dollars) feed STG_ORDERS.*_CENTS and SRT_ORDERS.*_CENTS feed the dollar columns."
)
_CROSSED_PRICE = (
    "Crossed connectors in m_FL_JS_STAGING_FULL: EXP_PRODUCTS.PRODUCT_PRICE (dollars) feeds"
    " STG_PRODUCTS.PRODUCT_PRICE_CENTS and PRODUCT_PRICE_CENTS feeds PRODUCT_PRICE"
)
_RECALC = (
    "EXP_ORDERS_CALC (m_FL_JS_MARTS_CORE) recomputes it as STG_ORDERS.*_CENTS / 100, but"
    " those columns hold dollars because of the crossed staging connectors, so the value is"
    " divided by 100 twice (and tax rounds to 0.00 in NUMBER(12,2))."
)
_PERISHABLE = (
    "EXP_SUPPLIES computes IIF(PERISHABLE = 'Y' OR PERISHABLE = '1', 1, 0); jaffle-shop's"
    " raw data holds 'True'/'False', so the flag is always 0."
)
KNOWN_DIVERGENCES: dict[tuple[str, str], str] = {
    **{
        ("stg_orders", c): _CROSSED_ORDERS
        for c in (
            "subtotal_cents",
            "tax_paid_cents",
            "order_total_cents",
            "subtotal",
            "tax_paid",
            "order_total",
        )
    },
    ("stg_products", "product_price"): _CROSSED_PRICE + ".",
    ("products", "product_price"): _CROSSED_PRICE + "; PRODUCTS reads STG_PRODUCTS.",
    ("order_items", "product_price"): _CROSSED_PRICE + "; ORDER_ITEMS reads STG_PRODUCTS.",
    ("stg_supplies", "is_perishable"): _PERISHABLE,
    ("supplies", "is_perishable"): _PERISHABLE + " SUPPLIES reads STG_SUPPLIES.",
    **{
        ("customers", c): (
            "AGG_ORDERS_BY_CUSTOMER sums STG_ORDERS.ORDER_TOTAL/SUBTOTAL/TAX_PAID, which hold"
            " cents because of the crossed staging connectors (x100)."
        )
        for c in ("lifetime_spend", "lifetime_spend_pretax", "lifetime_tax_paid")
    },
    ("orders", "rows"): (
        "JNR_ORDERS_ITEMS_AGG is a Master Outer Join with STG_ORDERS as the *master*: it keeps"
        " every detail row (order-item aggregates) and drops the 483 orders that have no items."
        " jaffle-shop left-joins items onto orders. The mapping null-guards the item totals, so"
        " its author likely meant orders to be the preserved (detail) side."
    ),
    **{("orders", c): _RECALC for c in ("subtotal", "tax_paid", "order_total")},
    ("orders", "order_items_subtotal"): (
        "AGG_ITEMS_BY_ORDER sums STG_PRODUCTS.PRODUCT_PRICE, which holds cents because of the"
        " crossed staging connectors (x100)."
    ),
    ("orders", "customer_order_number"): (
        "EXP_CUSTOMER_ORDER_NUM assigns v_PREV_CUSTOMER_ID = CUSTOMER_ID before comparing them,"
        " so the per-customer reset never fires: a global running number over"
        " (CUSTOMER_ID, ORDERED_AT_DAY, ORDER_ID). jaffle-shop numbers orders per customer."
    ),
}

# What still differs after scripts/correct_mapping.py fixes the mapping's bugs.
CORRECTED_REMAINING: dict[tuple[str, str], str] = {
    ("orders", c): (
        "Design difference, not a bug: for the 483 orders without items EXP_ORDERS_CALC"
        " replaces the missing item totals with 0 (IIF(ISNULL(x), 0, x)); jaffle-shop leaves NULL."
    )
    for c in ("order_items_subtotal", "order_cost", "has_food_items", "has_drink_items")
}


@dataclass
class ColumnDiff:
    column: str
    reference: str
    mismatches: int
    example: tuple | None


@dataclass
class TableDiff:
    table: str
    ours: int
    reference: int
    only_ours: int
    only_reference: int
    columns: list[ColumnDiff]


def _equal(con, table: str, col: str, ref_sql: str) -> str:
    """NULL-safe equality; numbers compared at cent precision (types differ by side)."""
    numeric = con.sql(
        f"select data_type from information_schema.columns where table_schema = 'main'"
        f" and table_name = '{table}' and column_name = '{col}'"
    ).fetchall()[0][0]
    if numeric.startswith(("DECIMAL", "DOUBLE", "INTEGER", "BIGINT", "HUGEINT", "FLOAT")):
        return f"round(o.{col}::double, 2) is not distinct from round(({ref_sql})::double, 2)"
    return f"o.{col} is not distinct from {ref_sql}"


def diff_table(con, table: str) -> TableDiff:
    keys, columns = TABLES[table]
    on = " and ".join(f"o.{k} = r.{k}" for k in keys)
    ours = f"main.{table}"
    ref = f"ref.reference.{table}"
    count = lambda sql: con.sql(sql).fetchall()[0][0]  # noqa: E731
    result = TableDiff(
        table=table,
        ours=count(f"select count(*) from {ours}"),
        reference=count(f"select count(*) from {ref}"),
        only_ours=count(f"select count(*) from {ours} o anti join {ref} r on {on}"),
        only_reference=count(f"select count(*) from {ref} r anti join {ours} o on {on}"),
        columns=[],
    )
    for col, ref_expr in columns.items():
        ref_sql = _qualify(ref_expr)
        cond = _equal(con, table, col, ref_sql)
        rows = con.sql(
            f"select {', '.join('o.' + k for k in keys)}, o.{col}, {ref_sql}"
            f" from {ours} o join {ref} r on {on} where not ({cond})"
            f" order by {', '.join('o.' + k for k in keys)}"
        ).fetchall()
        result.columns.append(ColumnDiff(col, ref_expr, len(rows), rows[0] if rows else None))
    return result


def _qualify(expr: str) -> str:
    """Prefix the jaffle-shop column inside day()/flag() helpers with the alias r."""
    if expr.startswith("date_trunc('day', "):
        return expr.replace("date_trunc('day', ", "date_trunc('day', r.")
    return "r." + expr  # plain column, or column::integer


def run(db: Path = PWC_DB) -> list[TableDiff]:
    con = duckdb.connect(str(db), read_only=True)
    con.execute(f"attach '{REF_DB}' as ref (read_only)")
    return [diff_table(con, t) for t in TABLES]


def mismatches(diffs: list[TableDiff]) -> dict[tuple[str, str], str]:
    """(table, column|'rows') -> short description, for every divergence found."""
    found = {}
    for d in diffs:
        if d.only_ours or d.only_reference:
            found[(d.table, "rows")] = (
                f"{d.ours} vs {d.reference} rows ({d.only_ours} only ours,"
                f" {d.only_reference} only in jaffle-shop)"
            )
        for c in d.columns:
            if c.mismatches:
                found[(d.table, c.column)] = f"{c.mismatches} rows differ, e.g. {c.example}"
    return found


def write_report(diffs, known, path=REPORT, title="Converted models vs dbt-labs/jaffle-shop"):
    lines = [
        f"# {title}",
        "",
        "Generated by `scripts/diff_reference.py` (`make diff`). Rows are matched on the key"
        " columns; numbers are compared at cent precision; jaffle-shop booleans as 0/1;"
        " timestamps truncated to the day where the mapping does that.",
        "",
        "| Table | Rows (ours / jaffle) | Only ours | Only jaffle | Columns compared"
        " | Columns differing |",
        "|---|---|---|---|---|---|",
    ]
    for d in diffs:
        differing = [c.column for c in d.columns if c.mismatches]
        lines.append(
            f"| {d.table} | {d.ours} / {d.reference} | {d.only_ours} | {d.only_reference}"
            f" | {len(d.columns)} | {', '.join(differing) or '-'} |"
        )
    lines += ["", "## Divergences and root causes", ""]
    found = mismatches(diffs)
    for key, what in found.items():
        reason = known.get(key, "**UNEXPLAINED**")
        lines.append(f"- `{key[0]}.{key[1]}`: {what}. {reason}")
    if not found:
        lines.append("None.")
    path.write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    corrected = "--corrected" in sys.argv
    known = CORRECTED_REMAINING if corrected else KNOWN_DIVERGENCES
    diffs = run(CORRECTED_DB if corrected else PWC_DB)
    if corrected:
        write_report(
            diffs,
            known,
            CORRECTED_REPORT,
            "Corrected mapping vs dbt-labs/jaffle-shop (scripts/correct_mapping.py)",
        )
    else:
        write_report(diffs, known)
    found = mismatches(diffs)
    unexplained = [k for k in found if k not in known]
    for k in found:
        print(("UNEXPLAINED " if k in unexplained else "known       ") + f"{k}: {found[k]}")
    sys.exit(1 if unexplained else 0)
