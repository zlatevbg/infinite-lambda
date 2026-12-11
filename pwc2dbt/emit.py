"""Mapping graph -> one dbt model (SQL) per target instance.

Each transformation instance upstream of the target becomes a CTE named after it, so
the SQL can be read side by side with the mapping. Port references are resolved through
the mapping's connectors: an input port reads `<upstream cte>.<from field>`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import NamedTuple

from .expr import (
    AGGREGATES,
    DATE,
    EQUALITY,
    NUMBER,
    STRING,
    TODO,
    WARNING,
    Binary,
    Call,
    ExprError,
    Issue,
    Lit,
    Node,
    Ref,
    Translator,
    Unary,
    parse,
    refs,
    type_family,
    walk,
)
from .model import INPUT, SOURCE_INSTANCE, Folder, Mapping, Port, Table, Transformation

SOURCE_QUALIFIER = "Source Qualifier"
EXPRESSION = "Expression"
FILTER = "Filter"
SORTER = "Sorter"
AGGREGATOR = "Aggregator"
JOINER = "Joiner"
ROUTER = "Router"
CUSTOM = "Custom Transformation"
UNION_MODULE = "pmuniontrans"
YES = "YES"
GROUP_BY = "GROUPBY"
OUTPUT_GROUP = "OUTPUT"
DEFAULT_GROUP = "OUTPUT/DEFAULT"
ROW = "__rn"  # row order of a stateful Expression's input, computed once

JOIN_TYPES = {
    "Normal Join": "inner join",
    # "Master outer" keeps every detail row: detail left join master.
    "Master Outer Join": "left join",
    "Detail Outer Join": "right join",
    "Full Outer Join": "full outer join",
}
# Source Qualifier properties that change the generated query; none are translated.
SQ_OVERRIDES = ("Sql Query", "User Defined Join", "Source Filter", "Pre SQL", "Post SQL")

# DuckDB reserved keywords (duckdb_keywords() where keyword_category = 'reserved').
RESERVED = set(
    "all analyse analyze and any array as asc asymmetric both case cast check collate column"
    " constraint create default deferrable desc describe distinct do else end except false"
    " fetch for foreign from group having in initially intersect into lambda lateral leading"
    " limit not null offset on only or order pivot pivot_longer pivot_wider placing primary"
    " qualify references returning select show some summarize symmetric table then to"
    " trailing true union unique unpivot using variadic when where window with".split()
)


def ident(name: str) -> str:
    """Lower-cased SQL identifier, quoted only when it has to be."""
    name = name.lower()
    if name in RESERVED or not re.fullmatch(r"[a-z_][a-z0-9_]*", name):
        return '"' + name.replace('"', '""') + '"'
    return name


class ConversionError(Exception):
    """The export cannot be converted at all (as opposed to a TODO in one model)."""


def sql_type(datatype: str, precision: int, scale: int) -> str | None:
    """PowerCenter / Oracle column type -> DuckDB type (None if unknown)."""
    dt = datatype.lower()
    family = type_family(dt)
    if family == STRING:
        return "varchar"
    if family == DATE:
        return "timestamp"
    if dt == "number":
        # Oracle NUMBER without precision/scale: PowerCenter reads it as Double (the
        # export shows Double's default precision 15, not a NUMBER(15,0) constraint).
        return "double"
    if dt in ("number(p,s)", "decimal", "numeric"):
        return f"decimal({min(precision, 38)}, {scale})" if precision else "double"
    if dt in ("integer", "small integer", "smallint", "int"):
        return "integer"
    if dt == "bigint":
        return "bigint"
    if dt in ("double", "float", "real"):
        return "double"
    return None


@dataclass
class Model:
    name: str
    mapping: str
    target: str
    sql: str
    issues: list[Issue] = field(default_factory=list)

    @property
    def todos(self) -> int:
        return sum(i.kind == TODO for i in self.issues)


class _Counter(NamedTuple):
    """IIF(cond, v + step, init), the running-counter variable pattern."""

    cond: Node
    step: str
    init: Node


def _match_counter(node: Node | None, variable: str) -> _Counter | None:
    match node:
        case Call("IIF", (cond, Binary("+", Ref(me), Lit(step)), init)) if me == variable:
            return _Counter(cond, step, init)
    return None


class _TargetBuilder:
    def __init__(
        self, folder: Folder, mapping: Mapping, target: str, producers: dict[str, set[str]]
    ):
        self.folder = folder
        self.m = mapping
        self.target = target
        self.producers = producers  # table name -> mappings writing it
        self.issues: list[Issue] = []
        self.params = {k: (v.datatype, v.default) for k, v in mapping.variables.items()}
        self.order = self._topological(target)
        nodes = set(self.order)
        # (instance, port) -> (upstream instance, upstream field)
        self.feeds = {
            (c.to_instance, c.to_field.upper()): (c.from_instance, c.from_field)
            for c in mapping.connectors
            if c.to_instance in nodes
        }
        # ports of an instance that something in this target's graph reads
        self.needed: dict[str, set[str]] = {}
        for c in mapping.connectors:
            if c.to_instance in nodes:
                self.needed.setdefault(c.from_instance, set()).add(c.from_field.upper())
        # Sorter keys are kept in the sorter's CTE: stateful ports downstream order by them.
        # A distinct Sorter dedups on all its ports, so it keeps all of them.
        for name in nodes:
            t = mapping.transformations.get(name)
            if t is not None and t.type == SORTER:
                distinct = t.attributes.get("Distinct") == YES
                keys = {p.name.upper() for p in t.ports if p.sort_key or distinct}
                self.needed.setdefault(name, set()).update(keys)

    # --- graph helpers --------------------------------------------------------------

    def _topological(self, start: str) -> list[str]:
        order, seen = [], set()

        def visit(name: str):
            if name in seen:
                return
            seen.add(name)
            for c in self.m.inputs(name):
                visit(c.from_instance)
            order.append(name)

        visit(start)
        return order

    def cte(self, instance: str, port: str | None = None) -> str:
        t = self.m.transformations.get(instance)
        if t is not None and t.type == ROUTER and port is not None:
            return ident(f"{instance}__{t.port(port).group}")
        return ident(instance)

    def src(self, instance: str, port: str) -> str | None:
        """SQL for the value arriving at an input port, None if unconnected."""
        feed = self.feeds.get((instance, port.upper()))
        if feed is None:
            return None
        up, up_field = feed
        return f"{self.cte(up, up_field)}.{ident(up_field)}"

    def upstream(self, instance: str, ports: list[str]) -> list[str]:
        """CTEs feeding the given input ports, in first-seen order."""
        ctes = []
        for port in ports:
            feed = self.feeds.get((instance, port.upper()))
            if feed and (c := self.cte(*feed)) not in ctes:
                ctes.append(c)
        return ctes

    def single_upstream(self, instance: str, t: Transformation) -> str:
        ctes = self.upstream(instance, [p.name for p in t.ports if p.is_input])
        if len(ctes) != 1:
            self.issue(instance, f"expected one upstream step, found {ctes or 'none'}")
        return ctes[0] if ctes else "(select 1)"

    def issue(self, instance: str, message: str, kind: str = WARNING) -> None:
        issue = Issue(kind, instance, message)
        if issue not in self.issues:
            self.issues.append(issue)

    def todo(self, instance: str, message: str) -> None:
        self.issue(instance, message, TODO)

    def needed_outputs(self, instance: str, t: Transformation) -> list[Port]:
        wanted = self.needed.get(instance, set())
        return [p for p in t.ports if p.is_output and p.name.upper() in wanted]

    def inputs_env(self, instance: str, t: Transformation) -> dict[str, str]:
        # An unconnected input port is NULL in PowerCenter.
        return {p.name.upper(): self.src(instance, p.name) or "null" for p in t.ports if p.is_input}

    def translator(self, instance: str, t: Transformation, env: dict[str, str]) -> Translator:
        types = {p.name.upper(): p.datatype for p in t.ports}
        return Translator(
            resolve=env.__getitem__,
            datatype=types.get,
            params=self.params,
            on_issue=lambda kind, message: self.issue(instance, message, kind),
        )

    # --- transformations ------------------------------------------------------------

    def build(self) -> Model:
        ctes = []
        for name in self.order:
            inst = self.m.instances[name]
            if inst.type == SOURCE_INSTANCE or name == self.target:
                continue
            t = self.m.transformations[name]
            ctes.extend(self.emit(name, t))
        table = _definition(self.folder.targets, self.m.instances[self.target].ref, "target")
        final = self.target_select(table)
        header = [
            f"-- Generated by pwc2dbt from mapping {self.m.name}, target {table.name}."
            " Do not edit by hand.",
            *(f"-- {i}" for i in self.issues),
        ]
        body = ",\n\n".join(f"{name} as (\n{_indent(sql)}\n)" for name, sql in ctes)
        sql = "\n".join(header) + "\n\nwith\n\n" + body + "\n\n" + final + "\n"
        return Model(table.name.lower(), self.m.name, table.name, sql, self.issues)

    def emit(self, name: str, t: Transformation) -> list[tuple[str, str]]:
        if t.type == SOURCE_QUALIFIER:
            return [(self.cte(name), self.source_qualifier(name, t))]
        if t.type == EXPRESSION:
            return self.expression(name, t)
        if t.type in (FILTER, SORTER):
            return [(self.cte(name), self.filter_or_sorter(name, t))]
        if t.type == AGGREGATOR:
            return [(self.cte(name), self.aggregator(name, t))]
        if t.type == JOINER:
            return [(self.cte(name), self.joiner(name, t))]
        if t.type == ROUTER:
            return self.router(name, t)
        if t.type == CUSTOM and t.attributes.get("Module Identifier") == UNION_MODULE:
            return [(self.cte(name), self.union(name, t))]
        return [(self.cte(name), self.unsupported(name, t))]

    def source_qualifier(self, name: str, t: Transformation) -> str:
        inst = self.m.instances[name]
        for attr in SQ_OVERRIDES:
            if t.attributes.get(attr, "").strip():
                self.todo(name, f"Source Qualifier '{attr}' is not translated")
        if t.attributes.get("Select Distinct") == YES:
            self.todo(name, "Source Qualifier 'Select Distinct' is not translated")
        if len(inst.associated_sources) != 1:
            self.todo(name, f"reads {len(inst.associated_sources)} sources; not translated")
            return self.nulls(name)
        source_inst = self.m.instances[inst.associated_sources[0]]
        table = _definition(self.folder.sources, source_inst.ref, "source")
        cols = []
        for p in self.needed_outputs(name, t):
            feed = self.feeds.get((name, p.name.upper()))
            col = ident(feed[1]) if feed else "null"
            cols.append(
                col if feed and feed[1].upper() == p.name.upper() else f"{col} as {ident(p.name)}"
            )
        return _select(cols) + f"\nfrom {self.relation(table)}"

    def relation(self, table: Table) -> str:
        # ref() only when another mapping writes the table; a mapping reading RAW.X and
        # writing DW.X reads its own source.
        if self.producers.get(table.name, set()) - {self.m.name}:
            return f"{{{{ ref('{table.name.lower()}') }}}}"
        return f"{{{{ source('{source_name(table)}', '{table.name.lower()}') }}}}"

    def expression(self, name: str, t: Transformation) -> list[tuple[str, str]]:
        """PowerCenter evaluates variable ports top-down, once per row. Reading a variable
        that this row has not evaluated yet (itself or a later one) yields its value from
        the previous row. Two such patterns translate to window functions over the
        upstream Sorter's row order; anything else stateful is a TODO."""
        env = self.inputs_env(name, t)
        tr = self.translator(name, t, env)
        up = self.single_upstream(name, t)
        variables = [p for p in t.ports if p.is_variable]
        asts = {v.name.upper(): _parse_or_none(v.expression) for v in variables}
        self.warn_assigned_before_compared(name, t, variables, asts)

        reads_previous_row = any(
            refs(asts[v.name.upper()]) & {w.name.upper() for w in variables[i:]}
            for i, v in enumerate(variables)
        )
        order = self.order_by(name, up) if reads_previous_row else None
        lags = self._lag_columns(name, up, order, variables, asts, env) if order else {}
        counters = self._evaluate_variables(name, tr, up, order, variables, asts, env, set(lags))

        cols = []
        for p in self.needed_outputs(name, t):
            value = env[p.name.upper()] if p.is_input else tr.translate(p.expression or "null")
            cols.append(_alias(value, p.name))

        row_number = [f"row_number() over (order by {order}) as {ROW}"] if order else []
        helpers = [("rows", row_number), ("prev", list(lags.values())), ("groups", counters)]
        ctes, source = [], up
        for suffix, columns in helpers if lags or counters else []:
            # Helper steps add columns to the upstream rows and are aliased back to the
            # upstream's name, so every `upstream.column` reference keeps working.
            if columns:
                helper = ident(f"{name}__{suffix}")
                ctes.append(
                    (helper, _select([f"{up}.*", *columns]) + f"\nfrom {_from(source, up)}")
                )
                source = helper
        ctes.append((self.cte(name), _select(cols) + f"\nfrom {_from(source, up)}"))
        return ctes

    def _lag_columns(self, name, up, order, variables, asts, env) -> dict[str, str]:
        """`v_PREV = PORT`, read by an earlier variable: the earlier variable sees the
        previous row's PORT, i.e. lag(PORT). Points env at the lag column; returns
        {variable: lag column SQL}."""
        lags = {}
        for i, v in enumerate(variables):
            key, node = v.name.upper(), asts[v.name.upper()]
            read_earlier = any(key in refs(asts[w.name.upper()]) for w in variables[:i])
            if read_earlier and isinstance(node, Ref) and node.name in env:
                col = f"__prev_{v.name.lower()}"
                # on the first row the variable still holds its initial value, not NULL
                initial = _initial_value(v.datatype)
                lags[key] = (
                    f"lag({env[node.name]}, 1, {initial}) over (order by {up}.{ROW}) as {col}"
                )
                env[key] = f"{up}.{col}"
                self.issue(
                    name, f"{v.name} reads the previous row: lag({node.name}) ordered by {order}"
                )
        return lags

    def _evaluate_variables(self, name, tr, up, order, variables, asts, env, lagged) -> list[str]:
        """Variables in evaluation order; each one's SQL goes into env for later ports.
        Running counters become a window over the row order; returns their helper columns."""
        counters = []
        for i, v in enumerate(variables):
            key, node = v.name.upper(), asts[v.name.upper()]
            # not yet evaluated in this row, and not already resolved to lag()
            pending = {w.name.upper() for w in variables[i:]} - lagged
            stateful = refs(node) & pending
            if not stateful:
                env[key] = f"({tr.translate(v.expression or 'null')})"
                continue
            counter = self._counter(name, tr, up, order, v, node, pending)
            if counter is None:
                msg = f"variable port {v.name} reads the previous row's {sorted(stateful)}"
                env[key] = tr.todo(msg)
            else:
                counters.append(counter[0])
                env[key] = counter[1]
        return counters

    def order_by(self, name: str, up: str) -> str | None:
        """ORDER BY for previous-row semantics: the keys of the Sorter feeding this step."""
        feeder = next((f[0] for (inst, _), f in self.feeds.items() if inst == name), None)
        t = self.m.transformations.get(feeder) if feeder else None
        if t is None or t.type != SORTER:
            # ponytail: only a Sorter directly upstream is traced; order through passive
            # steps (Expression, Filter) would need key-port tracing across connectors.
            self.todo(name, "previous-row logic needs a Sorter directly upstream")
            return None
        nulls_low = t.attributes.get("Null Treated Low") == YES
        keys = []
        for p in t.ports:
            if p.sort_key:
                direction = "desc" if p.sort_descending else "asc"
                # NULLs sort high unless 'Null Treated Low'
                nulls = "first" if (direction == "desc") != nulls_low else "last"
                keys.append(f"{up}.{ident(p.name)} {direction} nulls {nulls}")
        return ", ".join(keys)

    def _counter(self, name, tr, up, order, v: Port, node, pending) -> tuple[str, str] | None:
        """IIF(cond, v + k, init): add k to the previous row's value while cond is TRUE,
        otherwise restart at init (evaluated on the restart row). A numeric variable starts
        at 0 before the first row. Returns (helper column, value SQL), or None."""
        pattern = _match_counter(node, v.name.upper())
        if pattern is None or order is None or type_family(v.datatype) != NUMBER:
            return None
        # cond and init may only read current-row values (or lag()-resolved variables)
        if (refs(pattern.cond) | refs(pattern.init)) & pending:
            return None
        cond, init, k = tr.sql(pattern.cond), tr.sql(pattern.init), pattern.step
        group = f"__restarts_{v.name.lower()}"
        restarts = (
            f"sum(case when coalesce({cond}, false) then 0 else 1 end)"
            f" over (order by {up}.{ROW}) as {group}"
        )
        window = f"over (partition by {up}.{group} order by {up}.{ROW})"
        n = f"row_number() {window}"
        if refs(pattern.init):
            init = f"first_value({init}) {window}"
        value = (
            f"(case when {up}.{group} = 0 then {k} * {n}"  # no restart yet: 0 + k * n
            f" else {init} + {k} * ({n} - 1) end)"
        )
        self.issue(name, f"{v.name} is a running counter: window function ordered by {order}")
        return restarts, value

    def warn_assigned_before_compared(self, name, t: Transformation, variables, asts):
        """`v_X = PORT` followed by a later port comparing v_X with PORT: v_X already holds
        this row's PORT, so the comparison is always TRUE (for non-NULL values). The
        previous-row idiom needs the comparison declared before the assignment."""
        # evaluated after a variable: later variables, then every output (whatever its position)
        outputs = [p for p in t.ports if p.is_output and not p.is_input]
        for i, v in enumerate(variables):
            node = asts[v.name.upper()]
            if not isinstance(node, Ref):
                continue
            pair = {v.name.upper(), node.name}
            for p in variables[i + 1 :] + outputs:
                later = asts.get(p.name.upper()) or _parse_or_none(p.expression)
                if any(
                    isinstance(n, Binary)
                    and n.op in EQUALITY
                    and {getattr(n.left, "name", None), getattr(n.right, "name", None)} == pair
                    for n in (walk(later) if later else ())
                ):
                    self.issue(
                        name,
                        f"{p.name} compares {v.name} with {node.name}, but {v.name} is assigned"
                        f" {node.name} earlier in the same row, so the comparison never sees the"
                        " previous row (always TRUE for non-NULL values)",
                    )

    def filter_or_sorter(self, name: str, t: Transformation) -> str:
        env = self.inputs_env(name, t)
        cols = [_alias(env[p.name.upper()], p.name) for p in self.needed_outputs(name, t)]
        distinct = t.type == SORTER and t.attributes.get("Distinct") == YES
        sql = _select(cols, distinct) + f"\nfrom {self.single_upstream(name, t)}"
        if t.type == FILTER:
            tr = self.translator(name, t, env)
            sql += f"\nwhere {tr.translate(t.attributes.get('Filter Condition', 'TRUE'))}"
        else:
            keys = ", ".join(
                f"{p.name.lower()} {'desc' if p.sort_descending else 'asc'}"
                for p in t.ports
                if p.sort_key
            )
            sql = (
                f"-- sorted by {keys}: row order only matters to stateful ports downstream\n" + sql
            )
        return sql

    def aggregator(self, name: str, t: Transformation) -> str:
        env = self.inputs_env(name, t)
        tr = self.translator(name, t, env)
        if any(p.is_variable for p in t.ports):
            self.todo(name, "aggregator variable ports are not translated")
        group_by = [p for p in t.ports if p.expression_type == GROUP_BY]
        cols = []
        for p in self.needed_outputs(name, t):
            if p.expression_type == GROUP_BY:
                value = env[p.name.upper()]
            elif p.is_input:
                # Pass-through port: PowerCenter returns the value of the last row per group.
                self.issue(name, f"{p.name} is neither grouped nor aggregated: any_value()")
                value = f"any_value({env[p.name.upper()]})"
            else:
                value = self.aggregate_output(name, t, tr, env, p, group_by)
            cols.append(_alias(value, p.name))
        sql = _select(cols) + f"\nfrom {self.single_upstream(name, t)}"
        if group_by:
            sql += "\ngroup by " + ", ".join(env[p.name.upper()] for p in group_by)
        return sql

    def aggregate_output(
        self, name: str, t: Transformation, tr: Translator, env: dict, p: Port, group_by: list[Port]
    ) -> str:
        """PowerCenter allows ungrouped ports outside aggregate functions (last row's value);
        SQL does not. Without any aggregate call they become any_value(), else a TODO."""
        node = _parse_or_none(p.expression)
        grouped = {g.name.upper() for g in group_by}
        bare = _refs_outside_aggregates(node) - grouped
        if not bare:
            return tr.translate(p.expression or "null")
        if any(isinstance(n, Call) and n.name in AGGREGATES for n in walk(node)):
            self.todo(name, f"{p.name} mixes aggregates with ungrouped {sorted(bare)}")
            return "null"
        self.issue(name, f"{p.name} reads ungrouped {sorted(bare)}: any_value()")
        wrapped = {**env, **{r: f"any_value({env[r]})" for r in bare if r in env}}
        return self.translator(name, t, wrapped).translate(p.expression)

    def joiner(self, name: str, t: Transformation) -> str:
        env = self.inputs_env(name, t)
        tr = self.translator(name, t, env)
        master = self.upstream(name, [p.name for p in t.ports if p.is_input and p.is_master])
        detail = self.upstream(name, [p.name for p in t.ports if p.is_input and not p.is_master])
        join_type = t.attributes.get("Join Type", "Normal Join")
        if len(master) != 1 or len(detail) != 1 or master == detail:
            self.todo(name, f"joiner sides master={master} detail={detail}")
        if join_type not in JOIN_TYPES:
            self.todo(name, f"join type {join_type!r}")
        cond = tr.translate(t.attributes.get("Join Condition", "TRUE"))
        cols = [_alias(env[p.name.upper()], p.name) for p in self.needed_outputs(name, t)]
        return (
            _select(cols)
            + f"\nfrom {detail[0] if detail else 'null'}"
            + f"\n{JOIN_TYPES.get(join_type, 'inner join')} {master[0] if master else 'null'}"
            + f"\n    on {cond}"
        )

    def router(self, name: str, t: Transformation) -> list[tuple[str, str]]:
        env = self.inputs_env(name, t)
        tr = self.translator(name, t, env)
        up = self.single_upstream(name, t)
        outputs = self.needed_outputs(name, t)
        groups = [g for g in t.groups if g.type.startswith(OUTPUT_GROUP)]
        conditions = {
            g.name: tr.translate(g.expression or "TRUE") for g in groups if g.type == OUTPUT_GROUP
        }
        ctes = []
        for g in groups:
            cols = [_alias(env[p.ref_field.upper()], p.name) for p in outputs if p.group == g.name]
            if not cols:
                if g.type == DEFAULT_GROUP:
                    self.issue(
                        name, "DEFAULT group is unconnected: rows matching no group are dropped"
                    )
                continue
            if g.type == DEFAULT_GROUP:
                # rows for which no group condition is TRUE (NULL counts as not TRUE)
                where = " and ".join(f"not coalesce({c}, false)" for c in conditions.values())
            else:
                where = conditions[g.name]
            ctes.append(
                (
                    ident(f"{name}__{g.name}"),
                    _select(cols) + f"\nfrom {up}\nwhere {where or 'true'}",
                )
            )
        return ctes

    def union(self, name: str, t: Transformation) -> str:
        outputs = self.needed_outputs(name, t)
        branches = []
        for g in t.groups:
            if g.type != INPUT:
                continue
            ports = [p for p in t.ports if p.group == g.name]
            by_output = {t.field_dependencies.get(p.name, "").upper(): p for p in ports}
            ups = self.upstream(name, [p.name for p in ports])
            if not ups:
                continue
            cols = []
            for out in outputs:
                p = by_output.get(out.name.upper())
                value = (self.src(name, p.name) if p else None) or "null"
                cols.append(_alias(value, out.name))
            branches.append(_select(cols) + f"\nfrom {ups[0]}")
        return "\n\nunion all\n\n".join(branches)

    def unsupported(self, name: str, t: Transformation) -> str:
        self.todo(name, f"transformation type {t.type!r} is not supported")
        return self.nulls(name)

    def nulls(self, name: str) -> str:
        """Placeholder step: NULL for every column read downstream."""
        cols = [f"null as {ident(p)}" for p in sorted(self.needed.get(name, ()))]
        return _select(cols or ["null as unsupported"])

    def target_select(self, table: Table) -> str:
        cols = []
        for f in table.fields:
            value = self.src(self.target, f.name)
            if value is None:
                self.issue(self.target, f"target field {f.name} is unconnected: NULL")
                value = "null"
            dtype = sql_type(f.datatype, f.precision, f.scale)
            if dtype is None:
                self.issue(self.target, f"unknown datatype {f.datatype} for {f.name}: not cast")
                cols.append(f"{value} as {ident(f.name)}")
            else:
                cols.append(f"cast({value} as {dtype}) as {ident(f.name)}")
        ups = self.upstream(self.target, [f.name for f in table.fields])
        if len(ups) != 1:
            self.issue(self.target, f"expected one upstream step, found {ups or 'none'}")
        return _select(cols) + f"\nfrom {ups[0] if ups else '(select 1)'}"


def _parse_or_none(text: str | None):
    if not text:
        return None
    try:
        return parse(text)
    except ExprError:
        return None  # the translator reports it where the expression is rendered


def _initial_value(datatype: str) -> str:
    """A variable port's value before the first row (Transformation Guide, variable
    initialization): 0 for numbers, '' for strings, 1/1/0001 for dates."""
    return {STRING: "''", DATE: "timestamp '0001-01-01'"}.get(type_family(datatype), "0")


def _definition(tables: dict[str, Table], name: str, kind: str) -> Table:
    if name not in tables:
        raise ConversionError(
            f"{kind} definition {name!r} is not in the export"
            " (a shortcut to a folder that was not exported?)"
        )
    return tables[name]


def _refs_outside_aggregates(node: Node | None) -> set[str]:
    match node:
        case Ref(name):
            return {name}
        case Call(name, _) if name in AGGREGATES:
            return set()
        case Call(_, args):
            return set().union(*map(_refs_outside_aggregates, args))
        case Unary(_, operand):
            return _refs_outside_aggregates(operand)
        case Binary(_, left, right):
            return _refs_outside_aggregates(left) | _refs_outside_aggregates(right)
    return set()


def _from(source: str, alias: str) -> str:
    return source if source == alias else f"{source} as {alias}"


def _alias(value: str, port: str) -> str:
    col = ident(port)
    bare_column = re.fullmatch(r"[\w\"]+\." + re.escape(col), value)
    return value if bare_column else f"{value} as {col}"


def _select(cols: list[str], distinct: bool = False) -> str:
    head = "select distinct" if distinct else "select"
    return head + "\n" + ",\n".join(f"    {c}" for c in cols)


def _indent(sql: str) -> str:
    return "\n".join(f"    {line}" if line else line for line in sql.splitlines())


def source_name(table: Table) -> str:
    return (table.owner or "src").lower()


def producers(folder: Folder) -> dict[str, set[str]]:
    """Table name -> names of the mappings that write it."""
    out: dict[str, set[str]] = {}
    for m in folder.mappings:
        for t in m.targets():
            table = _definition(folder.targets, t.ref, "target")
            out.setdefault(table.name, set()).add(m.name)
    return out


def ref_only_tables(folder: Folder) -> set[str]:
    """Source tables that every reading mapping reads through ref(): no source() needed."""
    writers = producers(folder)
    readers: dict[str, set[str]] = {}
    for m in folder.mappings:
        for i in m.instances.values():
            if i.type == SOURCE_INSTANCE:
                table = _definition(folder.sources, i.ref, "source")
                readers.setdefault(table.name, set()).add(m.name)
    return {
        table
        for table, mappings in readers.items()
        if all(writers.get(table, set()) - {m} for m in mappings)
    }


def build_models(folder: Folder) -> list[Model]:
    writers = producers(folder)
    models, seen = [], set()
    for m in folder.mappings:
        for t in m.targets():
            model = _TargetBuilder(folder, m, t.name, writers).build()
            if model.name in seen:  # the same table loaded by two target instances
                model.name = f"{model.name}__{t.name.lower()}"
                model.issues.append(
                    Issue(
                        WARNING,
                        t.name,
                        f"table {model.target} is loaded by more than one target instance;"
                        f" this flow is model {model.name}",
                    )
                )
            seen.add(model.name)
            models.append(model)
    return models
