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
    Node,
    Ref,
    Translator,
    Unary,
    parse,
    refs,
    type_family,
    walk,
)
from .model import (
    INPUT,
    SOURCE_INSTANCE,
    Folder,
    Mapping,
    Port,
    Session,
    Table,
    Transformation,
)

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
# Instance properties a session (or a target instance in the mapping) can override.
RESULT_OVERRIDES = {
    *SQ_OVERRIDES,
    "Select Distinct",
    "Source Table Name",
    "Target Table Name",
    "Update Override",
}
SCHEMA_OVERRIDES = {"Owner Name", "Table Name Prefix"}  # where, not what: a dbt schema concern
PARAMETER_FILE = "Parameter Filename"
INSERT_ROWS = "Insert"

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


class _Running(NamedTuple):
    """IIF(cond, v [+ step], init) or IIF(cond, init, v [+ step]): keep (adding step) on
    one branch, restart at init on the other. Covers counters (step 1), running sums
    (step a port) and carry-forward (no step)."""

    cond: Node
    step: Node | None
    init: Node
    keeps_on_true: bool


def _match_running(node: Node | None, variable: str) -> _Running | None:
    def kept(n: Node) -> tuple[bool, Node | None]:
        match n:
            case Ref(me) if me == variable:
                return True, None
            case Binary("+", Ref(me), step) | Binary("+", step, Ref(me)) if me == variable:
                return True, step
        return False, None

    match node:
        case Call("IIF", (cond, then, other)):
            for keep, init, on_true in ((then, other, True), (other, then, False)):
                ok, step = kept(keep)
                if ok:
                    return _Running(cond, step, init, on_true)
    return None


class _TargetBuilder:
    def __init__(
        self,
        folder: Folder,
        mapping: Mapping,
        target: str,
        writers: dict[str, list[Written]],
        sessions: list[Session],
    ):
        self.folder = folder
        self.m = mapping
        self.sessions = sessions
        self.target = target
        self.writers = writers  # table name -> the models writing it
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
        value = f"{self.cte(up, up_field)}.{ident(up_field)}"
        width = self.truncation(instance, port, up, up_field)
        return value if width is None else f"left({value}, {width})"

    def truncation(self, instance: str, port: str, up: str, up_field: str) -> int | None:
        """PowerCenter silently truncates a string to the precision of the port it is
        passed into (not within one transformation, and not at a target, where the
        database decides). Returns the width to cut to, or None when nothing can be cut:
        the upstream port is no wider and only passes its input through."""
        receiving = _port_named(self.m.transformations.get(instance), port)
        sending = _port_named(self.m.transformations.get(up), up_field)
        if receiving is None or sending is None or not receiving.precision:
            return None
        if type_family(receiving.datatype) != STRING:
            return None
        node = _parse_or_none(sending.expression)
        computed = not sending.is_input and node != Ref(sending.name.upper())
        if sending.precision > receiving.precision or computed:
            return receiving.precision
        return None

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
        self.runtime_settings(table)
        body = ",\n\n".join(f"{name} as (\n{_indent(sql)}\n)" for name, sql in ctes)
        if "{{ var(" in body + final:
            for s in self.sessions:
                if s.attributes.get(PARAMETER_FILE):
                    self.issue(
                        s.name,
                        f"$$ parameter values come from {s.attributes[PARAMETER_FILE]} at run"
                        " time; this model uses the mapping's defaults (dbt vars)",
                    )
        header = [
            f"-- Generated by pwc2dbt from mapping {self.m.name}, target {table.name}."
            " Do not edit by hand.",
            *(f"-- {i}" for i in self.issues),
        ]
        sql = "\n".join(header) + "\n\nwith\n\n" + body + "\n\n" + final + "\n"
        return Model(table.name.lower(), self.m.name, table.name, sql, self.issues)

    def runtime_settings(self, table: Table) -> None:
        """Target properties set in the mapping, and the session's overrides and load mode:
        anything that changes the result but is not part of the transformation graph."""
        target = self.m.instances[self.target]
        self.overrides(self.target, target.attributes, table.name, "the mapping")
        for s in self.sessions:
            for instance, attrs in s.overrides.items():
                if instance in self.order:
                    target_name = table.name if instance == self.target else None
                    self.overrides(instance, attrs, target_name, f"session {s.name}")
            rows = s.attributes.get("Treat source rows as", INSERT_ROWS)
            if rows != INSERT_ROWS:
                self.todo(s.name, f"rows are treated as {rows!r}; only inserts are translated")
            if s.attributes.get("Incremental Aggregation") == YES:
                self.todo(s.name, "incremental aggregation is not translated")

    def overrides(self, instance: str, attrs: dict, target: str | None, where: str) -> None:
        for attr, value in attrs.items():
            if attr in SCHEMA_OVERRIDES:
                self.issue(instance, f"{where} sets {attr} {value!r}: dbt picks the schema")
            elif attr in RESULT_OVERRIDES and not (
                (attr == "Select Distinct" and value != YES)
                or (attr == "Pre SQL" and target and _truncates(value, target))
            ):
                self.todo(instance, f"{where} sets {attr} {value!r}; not translated")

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
        return _select(cols) + f"\nfrom {self.relation(name, table)}"

    def relation(self, name: str, table: Table) -> str:
        """ref() to the model another mapping writes this table with, else source()."""
        writers = _writers_of(self.writers, self.m.name, table)
        if not writers:
            return f"{{{{ source('{source_name(table)}', '{table.name.lower()}') }}}}"
        first = writers[0]
        if len(writers) > 1:
            models = ", ".join(w.model for w in writers)
            self.todo(
                name,
                f"{table.name} is written by {len(writers)} models ({models}); PowerCenter"
                f" appends them all, this reads only {first.model}",
            )
        elif not (first.schema and table.owner):
            self.issue(name, f"{table.name} is linked to model {first.model} by table name only")
        return f"{{{{ ref('{first.model}') }}}}"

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
        levels, counters = self._evaluate_variables(
            name, tr, up, order, variables, asts, env, set(lags)
        )

        cols = []
        for p in self.needed_outputs(name, t):
            value = env[p.name.upper()] if p.is_input else tr.translate(p.expression or "null")
            cols.append(_alias(value, p.name))

        stateful = bool(lags or counters)
        row_number = [f"row_number() over (order by {order}) as {ROW}"] if stateful else []
        helpers = [
            ("rows", row_number),
            ("prev", list(lags.values())),
            *((f"vars{i or ''}", level) for i, level in enumerate(levels)),
            ("groups", counters),
        ]
        ctes, source = [], up
        for suffix, columns in helpers:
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

    def _evaluate_variables(
        self, name, tr, up, order, variables, asts, env, lagged
    ) -> tuple[list[list[str]], list[str]]:
        """Variables in evaluation order. Each one is computed once, as a column of a helper
        step, and later ports read the column: pasting its SQL into every reader would
        grow exponentially along a chain (v2 = v1 + v1, v3 = v2 + v2). A variable reading
        one computed in the current step starts the next step. Running values are windows
        over the row order, evaluated in the final select, and so are variables reading
        them. Returns (columns per helper step, running-value helper columns)."""
        levels: list[list[str]] = [[]]
        in_level: set[str] = set()
        windowed: set[str] = set()  # variables whose SQL is a window function
        running = []
        for i, v in enumerate(variables):
            key, node = v.name.upper(), asts[v.name.upper()]
            # not yet evaluated in this row, and not already resolved to lag()
            pending = {w.name.upper() for w in variables[i:]} - lagged
            stateful = refs(node) & pending
            if stateful:
                found = self._running(name, tr, up, order, v, node, pending | windowed)
                if found is None:
                    msg = f"variable port {v.name} reads the previous row's {sorted(stateful)}"
                    env[key] = tr.todo(msg)
                else:
                    running.extend(found[0])
                    env[key] = found[1]
                    windowed.add(key)
                continue
            sql = tr.translate(v.expression or "null")
            if refs(node) & windowed:
                env[key] = f"({sql})"
                windowed.add(key)
                continue
            if refs(node) & in_level:
                levels.append([])
                in_level = set()
            col = f"__v_{v.name.lower()}"
            levels[-1].append(f"{sql} as {col}")
            in_level.add(key)
            env[key] = f"{up}.{col}"
        return [level for level in levels if level], running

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

    def _running(
        self, name, tr, up, order, v: Port, node, unavailable
    ) -> tuple[list[str], str] | None:
        """A _Running variable: each restart row (the init branch; a NULL condition takes
        the ELSE branch) starts a group holding init, evaluated on that row. Every other
        row keeps the previous value, plus step. Before the first restart the variable
        holds its initial value (0, '', 1-1-0001). Returns (helper columns, value SQL)."""
        pattern = _match_running(node, v.name.upper())
        if pattern is None or order is None:
            return None
        if pattern.step is not None and type_family(v.datatype) != NUMBER:
            return None
        # cond, step and init may only read current-row values or lag()-resolved variables
        parts = [pattern.cond, pattern.init, *([pattern.step] if pattern.step else [])]
        if set().union(*map(refs, parts)) & unavailable:
            return None
        cond = f"coalesce({tr.sql(pattern.cond)}, false)"
        keeps = cond if pattern.keeps_on_true else f"not {cond}"
        group, step = f"__restarts_{v.name.lower()}", f"__step_{v.name.lower()}"
        columns = [
            f"sum(case when {keeps} then 0 else 1 end) over (order by {up}.{ROW}) as {group}"
        ]
        window = f"over (partition by {up}.{group} order by {up}.{ROW})"
        value = (
            f"case when {up}.{group} = 0 then {_initial_value(v.datatype)}"
            f" else first_value({tr.sql(pattern.init)}) {window} end"
        )
        if pattern.step is not None:
            columns.append(f"case when {keeps} then {tr.sql(pattern.step)} else 0 end as {step}")
            # v + NULL is NULL, and stays NULL until the next restart; sum() would skip it
            value = (
                f"case when bool_or({up}.{step} is null) {window} then null"
                f" else {value} + sum({up}.{step}) {window} end"
            )
        self.issue(name, f"{v.name} is a running value: window function ordered by {order}")
        return columns, f"({value})"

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
        else:
            # PowerCenter outputs the last row received: no input, no row. SQL would
            # return one row of NULLs (and 0 for COUNT).
            sql += "\nhaving count(*) > 0"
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


def _port_named(t: Transformation | None, name: str) -> Port | None:
    if t is None:
        return None
    return next((p for p in t.ports if p.name.upper() == name.upper()), None)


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


def _truncates(sql: str, table: str) -> bool:
    """`TRUNCATE TABLE [schema.]table`: the full refresh a dbt table model already does."""
    pattern = rf"truncate\s+table\s+(\w+\.)?{re.escape(table)}\s*;?"
    return re.fullmatch(pattern, sql.strip(), re.IGNORECASE) is not None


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


@dataclass(frozen=True)
class Written:
    """One target instance writing a table: its mapping, model and schema (if known)."""

    mapping: str
    target: str
    model: str
    schema: str | None


def written_tables(folder: Folder) -> dict[str, list[Written]]:
    """Table name -> every target instance writing it, in mapping order. Model names are
    the table name, suffixed with the instance name when a table is written twice."""
    out: dict[str, list[Written]] = {}
    seen: set[str] = set()
    for m in folder.mappings:
        sessions = [s for s in folder.sessions if s.mapping == m.name]
        for t in m.targets():
            table = _definition(folder.targets, t.ref, "target")
            model = table.name.lower()
            if model in seen:
                model = f"{model}__{t.name.lower()}"
            seen.add(model)
            schema = _target_schema(t.name, t.attributes, sessions)
            out.setdefault(table.name, []).append(Written(m.name, t.name, model, schema))
    return out


def _target_schema(instance: str, attributes: dict, sessions: list[Session]) -> str | None:
    """Target definitions carry no schema; a session's literal Table Name Prefix or a
    `TRUNCATE TABLE schema.table` Pre SQL tells where the mapping writes."""
    for s in sessions:
        prefix = s.overrides.get(instance, {}).get("Table Name Prefix", "")
        if prefix and not prefix.startswith("$$"):
            return prefix
    found = re.match(r"\s*truncate\s+table\s+(\w+)\.", attributes.get("Pre SQL", ""), re.I)
    return found.group(1) if found else None


def _writers_of(writers: dict[str, list[Written]], reader: str, table: Table) -> list[Written]:
    """Models another mapping writes this source table with. A writer whose schema is
    known and differs from the source's owner (DW.X vs RAW.X) is a different table."""
    return [
        w
        for w in writers.get(table.name, [])
        if w.mapping != reader
        and not (w.schema and table.owner and w.schema.upper() != table.owner.upper())
    ]


def ref_only_tables(folder: Folder) -> set[str]:
    """Source tables that every reading mapping reads through ref(): no source() needed."""
    writers = written_tables(folder)
    readers: dict[str, list[tuple[str, Table]]] = {}
    for m in folder.mappings:
        for i in m.instances.values():
            if i.type == SOURCE_INSTANCE:
                table = _definition(folder.sources, i.ref, "source")
                readers.setdefault(table.name, []).append((m.name, table))
    return {
        name
        for name, reads in readers.items()
        if all(_writers_of(writers, m, table) for m, table in reads)
    }


def build_models(folder: Folder) -> list[Model]:
    writers = written_tables(folder)
    models = []
    for m in folder.mappings:
        sessions = [s for s in folder.sessions if s.mapping == m.name]
        for t in m.targets():
            model = _TargetBuilder(folder, m, t.name, writers, sessions).build()
            table = _definition(folder.targets, t.ref, "target").name
            model.name = next(
                w.model for w in writers[table] if w.target == t.name and w.mapping == m.name
            )
            if model.name != table.lower():  # the same table loaded by two target instances
                model.issues.append(
                    Issue(
                        WARNING,
                        t.name,
                        f"table {model.target} is loaded by more than one target instance;"
                        f" this flow is model {model.name}",
                    )
                )
            models.append(model)
    return models
