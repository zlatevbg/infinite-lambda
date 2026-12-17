"""PowerCenter XML export -> plain dataclasses.

Only what the converter and the Fivetran report read is modelled; everything else in the
export (workflow order, partitions, cache sizes) is ignored.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

INPUT = "INPUT"
OUTPUT = "OUTPUT"
VARIABLE = "LOCAL VARIABLE"
MASTER = "MASTER"

SOURCE_INSTANCE = "SOURCE"
TARGET_INSTANCE = "TARGET"


@dataclass
class Field:
    """A column of a source or target definition."""

    name: str
    datatype: str
    precision: int
    scale: int
    nullable: bool
    primary_key: bool = False


@dataclass
class Table:
    """A source or target definition."""

    name: str
    owner: str
    fields: list[Field]


@dataclass
class Port:
    """A TRANSFORMFIELD. PORTTYPE is a '/'-joined set, e.g. 'INPUT/OUTPUT/MASTER'."""

    name: str
    porttype: str
    datatype: str
    precision: int
    scale: int
    expression: str | None = None
    expression_type: str | None = None  # GROUPBY on aggregator ports
    group: str | None = None  # Router / Union port group
    ref_field: str | None = None  # Router output port -> its input port
    sort_key: bool = False
    sort_descending: bool = False

    def _has(self, flag: str) -> bool:
        return flag in self.porttype.split("/")

    @property
    def is_input(self) -> bool:
        return self._has(INPUT)

    @property
    def is_output(self) -> bool:
        return self._has(OUTPUT)

    @property
    def is_variable(self) -> bool:
        return self.porttype == VARIABLE

    @property
    def is_master(self) -> bool:
        return self._has(MASTER)


@dataclass
class Group:
    """Router / Union port group. Router output groups carry the filter condition."""

    name: str
    type: str
    expression: str | None


@dataclass
class Transformation:
    name: str
    type: str
    ports: list[Port]
    attributes: dict[str, str]
    groups: list[Group] = field(default_factory=list)
    # Union: input port name -> output port name (FIELDDEPENDENCY)
    field_dependencies: dict[str, str] = field(default_factory=dict)

    def port(self, name: str) -> Port:
        return next(p for p in self.ports if p.name == name)


@dataclass
class Connector:
    from_instance: str
    from_field: str
    to_instance: str
    to_field: str


@dataclass
class Instance:
    """A node of the mapping graph. `ref` is the instantiated object's name."""

    name: str
    type: str  # SOURCE / TARGET / TRANSFORMATION / MAPPLET
    ref: str
    transformation_type: str = ""  # e.g. Expression, Mapplet, Source Definition
    associated_sources: list[str] = field(default_factory=list)  # Source Qualifier only
    attributes: dict[str, str] = field(default_factory=dict)  # e.g. a target's Pre SQL


@dataclass
class Variable:
    name: str
    datatype: str
    default: str


@dataclass
class Mapping:
    name: str
    instances: dict[str, Instance]
    transformations: dict[str, Transformation]
    connectors: list[Connector]
    variables: dict[str, Variable]

    def inputs(self, instance: str) -> list[Connector]:
        return [c for c in self.connectors if c.to_instance == instance]

    def outputs(self, instance: str) -> list[Connector]:
        return [c for c in self.connectors if c.from_instance == instance]

    def targets(self) -> list[Instance]:
        return [i for i in self.instances.values() if i.type == TARGET_INSTANCE]


@dataclass(frozen=True)
class Connection:
    """A relational connection object, by name: its host and user are not in the export.
    `variable` is set when the name is resolved from a parameter file at run time."""

    name: str
    subtype: str  # e.g. Oracle
    variable: str = ""


@dataclass
class Session:
    """A session runs one mapping. Its attributes (e.g. 'Parameter Filename') and the
    per-instance overrides it sets (e.g. a Source Qualifier's 'Sql Query') can change
    what the mapping produces."""

    name: str
    mapping: str
    attributes: dict[str, str]
    overrides: dict[str, dict[str, str]]  # instance name -> {attribute: value}
    # Source Qualifier instance -> the connections it reads through when the session runs:
    # one per workflow task instance running the session, else the session's own.
    readers: dict[str, list[Connection]] = field(default_factory=dict)


@dataclass
class Folder:
    name: str
    sources: dict[str, Table]
    targets: dict[str, Table]
    mappings: list[Mapping]
    sessions: list[Session] = field(default_factory=list)


def _int(value: str | None) -> int:
    return int(value) if value else 0


def _table(el: ET.Element, field_tag: str) -> Table:
    return Table(
        name=el.get("NAME"),
        owner=el.get("OWNERNAME", ""),
        fields=[
            Field(
                name=f.get("NAME"),
                datatype=f.get("DATATYPE"),
                precision=_int(f.get("PRECISION")),
                scale=_int(f.get("SCALE")),
                nullable=f.get("NULLABLE") != "NOTNULL",
                primary_key="PRIMARY" in f.get("KEYTYPE", ""),
            )
            for f in el.findall(field_tag)
        ],
    )


def _attributes(el: ET.Element, tag: str) -> dict[str, str]:
    """Non-empty NAME/VALUE attribute children."""
    return {
        a.get("NAME"): a.get("VALUE") for a in el.findall(tag) if (a.get("VALUE") or "").strip()
    }


def _session(el: ET.Element) -> Session:
    overrides: dict[str, dict[str, str]] = {}
    # SESSTRANSFORMATIONINST carries a session's overrides of an instance's properties
    for inst in el.iter("SESSTRANSFORMATIONINST"):
        if attrs := _attributes(inst, "ATTRIBUTE"):
            overrides.setdefault(inst.get("SINSTANCENAME"), {}).update(attrs)
    return Session(
        name=el.get("NAME"),
        mapping=el.get("MAPPINGNAME"),
        attributes=_attributes(el, "ATTRIBUTE"),
        overrides=overrides,
        readers={sq: [c] for sq, c in _readers(el).items()},
    )


def _readers(el: ET.Element) -> dict[str, Connection]:
    """Source Qualifier instance -> reader connection, from a SESSION or TASKINSTANCE.
    READER extensions without a connection only link a source to its Source Qualifier."""
    out = {}
    for ext in el.findall("SESSIONEXTENSION"):
        ref = ext.find("CONNECTIONREFERENCE")
        if ext.get("TYPE") == "READER" and ref is not None:
            out[ext.get("SINSTANCENAME")] = Connection(
                ref.get("CONNECTIONNAME", ""),
                ref.get("CONNECTIONSUBTYPE", ""),
                ref.get("VARIABLE", ""),
            )
    return out


def _sessions(folder: ET.Element) -> list[Session]:
    """A workflow runs a reusable session through a task instance, which can override its
    connections. Each run reads through the session's connections with that run's
    overrides; a reusable session that no workflow runs keeps its own."""
    # reusable sessions sit in the folder, non-reusable ones inside a workflow
    sessions = [_session(s) for s in folder.iter("SESSION")]
    reusable = {s.get("NAME") for s in folder.findall("SESSION") if s.get("REUSABLE") == "YES"}
    runs: dict[str, list[dict[str, Connection]]] = {}
    for ti in folder.iter("TASKINSTANCE"):
        if ti.get("TASKTYPE") == "Session" and ti.get("TASKNAME") in reusable:
            runs.setdefault(ti.get("TASKNAME"), []).append(_readers(ti))
    for s in sessions:
        if s.name not in runs:
            continue
        defaults = {sq: conns[0] for sq, conns in s.readers.items()}
        merged: dict[str, list[Connection]] = {}
        for overrides in runs[s.name]:
            for sq, conn in (defaults | overrides).items():
                merged.setdefault(sq, []).append(conn)  # duplicates: the report dedupes
        s.readers = merged
    return sessions


def _transformation(el: ET.Element) -> Transformation:
    return Transformation(
        name=el.get("NAME"),
        type=el.get("TYPE"),
        ports=[
            Port(
                name=f.get("NAME"),
                porttype=f.get("PORTTYPE"),
                datatype=f.get("DATATYPE"),
                precision=_int(f.get("PRECISION")),
                scale=_int(f.get("SCALE")),
                expression=f.get("EXPRESSION"),
                expression_type=f.get("EXPRESSIONTYPE"),
                group=f.get("GROUP"),
                ref_field=f.get("REF_FIELD"),
                sort_key=f.get("ISSORTKEY") == "YES",
                sort_descending=f.get("SORTDIRECTION") == "DESCENDING",
            )
            for f in el.findall("TRANSFORMFIELD")
        ],
        attributes={a.get("NAME"): a.get("VALUE", "") for a in el.findall("TABLEATTRIBUTE")},
        groups=[
            Group(name=g.get("NAME"), type=g.get("TYPE"), expression=g.get("EXPRESSION"))
            for g in el.findall("GROUP")
        ],
        field_dependencies={
            d.get("INPUTFIELD"): d.get("OUTPUTFIELD") for d in el.iter("FIELDDEPENDENCY")
        },
    )


def _mapping(el: ET.Element, shared: dict[str, Transformation]) -> Mapping:
    local = {t.get("NAME"): _transformation(t) for t in el.findall("TRANSFORMATION")}
    instances = {
        i.get("NAME"): Instance(
            name=i.get("NAME"),
            type=i.get("TYPE"),
            ref=i.get("TRANSFORMATION_NAME"),
            transformation_type=i.get("TRANSFORMATION_TYPE", ""),
            associated_sources=[a.get("NAME") for a in i.findall("ASSOCIATED_SOURCE_INSTANCE")],
            attributes=_attributes(i, "TABLEATTRIBUTE"),
        )
        for i in el.findall("INSTANCE")
    }
    # Instance names can differ from the object they instantiate (e.g. a second copy
    # of SQ_X named SQ_X1), so transformations are re-keyed by instance name. Reusable
    # transformations live at folder level.
    transformations = {
        # Anything else (a mapplet, an unresolved shortcut) becomes a portless placeholder
        # that the emitter reports as unsupported.
        i.name: local.get(i.ref)
        or shared.get(i.ref)
        or Transformation(i.ref, i.transformation_type or i.type, [], {})
        for i in instances.values()
        if i.type not in (SOURCE_INSTANCE, TARGET_INSTANCE)
    }
    return Mapping(
        name=el.get("NAME"),
        instances=instances,
        transformations=transformations,
        connectors=[
            Connector(
                from_instance=c.get("FROMINSTANCE"),
                from_field=c.get("FROMFIELD"),
                to_instance=c.get("TOINSTANCE"),
                to_field=c.get("TOFIELD"),
            )
            for c in el.findall("CONNECTOR")
        ],
        variables={
            v.get("NAME"): Variable(
                name=v.get("NAME"),
                datatype=v.get("DATATYPE"),
                default=v.get("DEFAULTVALUE", ""),
            )
            for v in el.findall("MAPPINGVARIABLE")
        },
    )


# SHORTCUT OBJECTTYPE -> which kind of definition it points at
_SHORTCUT_KINDS = {"SOURCE": "sources", "TARGET": "targets", "TRANSFORMATION": "transformations"}


def parse(path: str) -> list[Folder]:
    root = ET.parse(path).getroot()
    elements = list(root.iter("FOLDER"))
    defs = {
        f.get("NAME"): {
            "sources": {s.get("NAME"): _table(s, "SOURCEFIELD") for s in f.findall("SOURCE")},
            "targets": {t.get("NAME"): _table(t, "TARGETFIELD") for t in f.findall("TARGET")},
            "transformations": {
                t.get("NAME"): _transformation(t) for t in f.findall("TRANSFORMATION")
            },
        }
        for f in elements
    }
    # A shortcut is a folder-level alias of a definition in another (shared) folder;
    # exporting with dependencies puts that folder in the same file. Instances name
    # the shortcut, so it is resolved under its own name. Unresolvable ones are left out.
    for f in elements:
        for sc in f.findall("SHORTCUT"):
            kind = _SHORTCUT_KINDS.get(sc.get("OBJECTTYPE"))
            target = defs.get(sc.get("FOLDERNAME"), {}).get(kind, {}).get(sc.get("REFOBJECTNAME"))
            if target is not None:
                defs[f.get("NAME")][kind][sc.get("NAME")] = target
    return [
        Folder(
            name=f.get("NAME"),
            sources=defs[f.get("NAME")]["sources"],
            targets=defs[f.get("NAME")]["targets"],
            mappings=[
                _mapping(m, defs[f.get("NAME")]["transformations"]) for m in f.findall("MAPPING")
            ],
            sessions=_sessions(f),
        )
        for f in elements
    ]
