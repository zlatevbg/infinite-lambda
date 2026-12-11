"""Mapping graph -> one dbt model (SQL) per target instance.

Each transformation instance upstream of the target becomes a CTE named after it, so
the SQL can be read side by side with the mapping. Port references are resolved through
the mapping's connectors: an input port reads `<upstream cte>.<from field>`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .expr import TODO, WARNING, ExprError, Translator, parse, refs
from .model import Folder, Mapping, Port, Table, Transformation

SOURCE_QUALIFIER = "Source Qualifier"
EXPRESSION = "Expression"
FILTER = "Filter"
SORTER = "Sorter"
AGGREGATOR = "Aggregator"
JOINER = "Joiner"
ROUTER = "Router"
CUSTOM = "Custom Transformation"
UNION_MODULE = "pmuniontrans"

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


def sql_type(datatype: str, precision: int, scale: int) -> str | None:
    """PowerCenter / Oracle column type -> DuckDB type (None if unknown)."""
    dt = datatype.lower()
    if dt in ("varchar2", "nvarchar2", "varchar", "char", "nchar", "string", "nstring", "text"):
        return "varchar"
    if dt in ("number(p,s)", "number", "decimal", "numeric"):
        return f"decimal({min(precision, 38)}, {scale})" if precision else "double"
    if dt in ("integer", "small integer", "smallint", "int"):
        return "integer"
    if dt == "bigint":
        return "bigint"
    if dt in ("double", "float", "real"):
        return "double"
    if dt in ("date", "date/time", "timestamp"):
        return "timestamp"
    return None


@dataclass
class Model:
    name: str
    mapping: str
    target: str
    sql: str
    issues: list[str] = field(default_factory=list)


class _TargetBuilder:
    def __init__(self, folder: Folder, mapping: Mapping, target: str, produced: set[str]):
        self.folder = folder
        self.m = mapping
        self.target = target
        self.produced = produced  # table names written by some mapping -> ref()
        self.issues: list[str] = []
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

    def issue(self, instance: str, message: str):
        """Record a problem; messages starting with TODO(converter) are untranslated."""
        kind = TODO if message.startswith(TODO) else WARNING
        text = f"{kind}: {instance}: {message.removeprefix(TODO + ': ')}"
        if text not in self.issues:
            self.issues.append(text)

    def needed_outputs(self, instance: str, t: Transformation) -> list[Port]:
        wanted = self.needed.get(instance, set())
        return [p for p in t.ports if p.is_output and p.name.upper() in wanted]

    def inputs_env(self, instance: str, t: Transformation) -> dict[str, str]:
        # An unconnected input port is NULL in PowerCenter.
        return {p.name.upper(): self.src(instance, p.name) or "null" for p in t.ports if p.is_input}

    def translator(self, instance: str, t: Transformation, env: dict[str, str]) -> Translator:
        types = {p.name.upper(): p.datatype for p in t.ports}
        return Translator(resolve=env.__getitem__, datatype=types.get, params=self.params)

    def translate(self, instance: str, tr: Translator, text: str) -> str:
        before = len(tr.issues)
        out = tr.translate(text)
        for message in tr.issues[before:]:
            self.issue(instance, message)
        return out

    # --- transformations ------------------------------------------------------------

    def build(self) -> Model:
        ctes = []
        for name in self.order:
            inst = self.m.instances[name]
            if inst.type == "SOURCE" or name == self.target:
                continue
            t = self.m.transformations[name]
            ctes.extend(self.emit(name, t))
        table = self.folder.targets[self.m.instances[self.target].ref]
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
            return [(self.cte(name), self.expression(name, t))]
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
                self.issue(name, f"Source Qualifier '{attr}' is not translated")
        if t.attributes.get("Select Distinct") == "YES":
            self.issue(name, "Source Qualifier 'Select Distinct' is not translated")
        if len(inst.associated_sources) != 1:
            self.issue(name, f"joins {len(inst.associated_sources)} sources; not translated")
        source_inst = self.m.instances[inst.associated_sources[0]]
        table = self.folder.sources[source_inst.ref]
        cols = []
        for p in self.needed_outputs(name, t):
            feed = self.feeds.get((name, p.name.upper()))
            col = ident(feed[1]) if feed else "null"
            cols.append(
                col if feed and feed[1].upper() == p.name.upper() else f"{col} as {ident(p.name)}"
            )
        return _select(cols) + f"\nfrom {self.relation(table)}"

    def relation(self, table: Table) -> str:
        if table.name in self.produced:
            return f"{{{{ ref('{table.name.lower()}') }}}}"
        return f"{{{{ source('{source_name(table)}', '{table.name.lower()}') }}}}"

    def expression(self, name: str, t: Transformation) -> str:
        env = self.inputs_env(name, t)
        tr = self.translator(name, t, env)
        variables = [p for p in t.ports if p.is_variable]
        # PowerCenter evaluates variable ports top-down; reading a variable that is not
        # yet evaluated in this row (itself or a later one) yields the previous row's value.
        for i, v in enumerate(variables):
            not_yet = {w.name.upper() for w in variables[i:]}
            try:
                stateful = refs(parse(v.expression or "")) & not_yet
            except ExprError:
                stateful = set()
            if stateful:
                env[v.name.upper()] = tr.todo(
                    f"variable port {v.name} reads the previous row's {sorted(stateful)}"
                )
                self.issue(name, tr.issues[-1])
            else:
                env[v.name.upper()] = f"({self.translate(name, tr, v.expression or 'null')})"
        cols = []
        for p in self.needed_outputs(name, t):
            if p.is_input:
                value = env[p.name.upper()]
            else:
                value = self.translate(name, tr, p.expression or "null")
            cols.append(_alias(value, p.name))
        return _select(cols) + f"\nfrom {self.single_upstream(name, t)}"

    def filter_or_sorter(self, name: str, t: Transformation) -> str:
        env = self.inputs_env(name, t)
        cols = [_alias(env[p.name.upper()], p.name) for p in self.needed_outputs(name, t)]
        distinct = t.type == SORTER and t.attributes.get("Distinct") == "YES"
        sql = _select(cols, distinct) + f"\nfrom {self.single_upstream(name, t)}"
        if t.type == FILTER:
            tr = self.translator(name, t, env)
            sql += (
                f"\nwhere {self.translate(name, tr, t.attributes.get('Filter Condition', 'TRUE'))}"
            )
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
            self.issue(name, f"{TODO}: aggregator variable ports are not translated")
        group_by = [p for p in t.ports if p.expression_type == "GROUPBY"]
        cols = []
        for p in self.needed_outputs(name, t):
            if p.expression_type == "GROUPBY":
                value = env[p.name.upper()]
            elif p.is_input:
                # Pass-through port: PowerCenter returns the value of the last row per group.
                self.issue(name, f"{p.name} is neither grouped nor aggregated: any_value()")
                value = f"any_value({env[p.name.upper()]})"
            else:
                value = self.translate(name, tr, p.expression or "null")
            cols.append(_alias(value, p.name))
        sql = _select(cols) + f"\nfrom {self.single_upstream(name, t)}"
        if group_by:
            sql += "\ngroup by " + ", ".join(env[p.name.upper()] for p in group_by)
        return sql

    def joiner(self, name: str, t: Transformation) -> str:
        env = self.inputs_env(name, t)
        tr = self.translator(name, t, env)
        master = self.upstream(name, [p.name for p in t.ports if p.is_input and p.is_master])
        detail = self.upstream(name, [p.name for p in t.ports if p.is_input and not p.is_master])
        join_type = t.attributes.get("Join Type", "Normal Join")
        if len(master) != 1 or len(detail) != 1 or master == detail:
            self.issue(name, f"{TODO}: joiner sides master={master} detail={detail}")
        if join_type not in JOIN_TYPES:
            self.issue(name, f"{TODO}: join type {join_type!r}")
        cond = self.translate(name, tr, t.attributes.get("Join Condition", "TRUE"))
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
        groups = [g for g in t.groups if g.type.startswith("OUTPUT")]
        conditions = {
            g.name: self.translate(name, tr, g.expression or "TRUE")
            for g in groups
            if g.type == "OUTPUT"
        }
        ctes = []
        for g in groups:
            cols = [_alias(env[p.ref_field.upper()], p.name) for p in outputs if p.group == g.name]
            if not cols:
                if g.type == "OUTPUT/DEFAULT":
                    self.issue(
                        name, "DEFAULT group is unconnected: rows matching no group are dropped"
                    )
                continue
            if g.type == "OUTPUT/DEFAULT":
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
            if g.type != "INPUT":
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
        self.issue(name, f"{TODO}: transformation type {t.type!r} is not supported")
        cols = [f"null as {ident(p.name)}" for p in self.needed_outputs(name, t)]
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


def _alias(value: str, port: str) -> str:
    col = ident(port)
    return value if value.rsplit(".", 1)[-1] == col else f"{value} as {col}"


def _select(cols: list[str], distinct: bool = False) -> str:
    head = "select distinct" if distinct else "select"
    return head + "\n" + ",\n".join(f"    {c}" for c in cols)


def _indent(sql: str) -> str:
    return "\n".join(f"    {line}" if line else line for line in sql.splitlines())


def source_name(table: Table) -> str:
    return (table.owner or "src").lower()


def produced_tables(folder: Folder) -> set[str]:
    return {folder.targets[t.ref].name for m in folder.mappings for t in m.targets()}


def build_models(folder: Folder) -> list[Model]:
    produced = produced_tables(folder)
    return [
        _TargetBuilder(folder, m, t.name, produced).build()
        for m in folder.mappings
        for t in m.targets()
    ]
