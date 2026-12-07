"""Semantic model: tables, many-to-one relationships, measures and dimensions."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_REL = re.compile(r"^\s*(\w+)\.(\w+)\s*->\s*(\w+)\.(\w+)\s*$")
AGGREGATIONS = {"sum", "count", "count_distinct", "avg", "min", "max"}
TIME_GRAINS = {"day", "week", "month", "quarter", "year"}


class ModelError(ValueError):
    """The model or the query cannot be compiled. The message says why and what to do."""


def _ident(name: str, what: str) -> str:
    if not _IDENT.match(name or ""):
        raise ModelError(f"{what} {name!r} is not a valid identifier")
    return name


@dataclass
class Table:
    name: str
    primary_key: str
    sql: str | None = None  # source table or view; defaults to the name

    @property
    def source(self) -> str:
        return self.sql or self.name


@dataclass(frozen=True)
class Relationship:
    """Many rows of ``child`` point to one row of ``parent``."""
    child: str
    child_key: str
    parent: str
    parent_key: str


@dataclass
class Measure:
    name: str
    table: str
    agg: str
    sql: str | None = None
    label: dict = field(default_factory=dict)
    format: str = "number"   # number | currency | percent | integer

    def expression(self, alias: str) -> str:
        col = self.sql or "*"
        if col != "*" and _IDENT.match(col):
            col = f"{alias}.{col}"
        elif col != "*":
            col = re.sub(r"\{(\w+)\}", lambda m: f"{alias}.{m.group(1)}", col)
        if self.agg == "count":
            return "COUNT(*)" if col == "*" else f"COUNT({col})"
        if self.agg == "count_distinct":
            return f"COUNT(DISTINCT {col})"
        return f"{self.agg.upper()}({col})"


@dataclass
class Dimension:
    name: str
    table: str
    sql: str
    time_grain: str | None = None
    label: dict = field(default_factory=dict)

    def expression(self, alias: str, dialect: str = "duckdb") -> str:
        col = f"{alias}.{self.sql}" if _IDENT.match(self.sql) else re.sub(
            r"\{(\w+)\}", lambda m: f"{alias}.{m.group(1)}", self.sql)
        if self.time_grain:
            if dialect == "bigquery":
                return f"DATE_TRUNC(CAST({col} AS DATE), {self.time_grain.upper()})"
            return f"CAST(date_trunc('{self.time_grain}', {col}) AS DATE)"
        return col


@dataclass
class Model:
    tables: dict[str, Table]
    relationships: list[Relationship]
    measures: dict[str, Measure]
    dimensions: dict[str, Dimension]

    @classmethod
    def from_dict(cls, d: dict) -> "Model":
        tables = {}
        for name, spec in (d.get("tables") or {}).items():
            spec = spec or {}
            tables[_ident(name, "Table")] = Table(name, _ident(spec.get("primary_key", "id"), "Primary key"),
                                                   spec.get("sql"))
        rels = []
        for r in d.get("relationships") or []:
            m = _REL.match(r)
            if not m:
                raise ModelError(f"Relationship {r!r} must look like 'orders.customer_id -> customers.customer_id'")
            child, ck, parent, pk = m.groups()
            for t in (child, parent):
                if t not in tables:
                    raise ModelError(f"Relationship {r!r} uses unknown table {t!r}")
            rels.append(Relationship(child, ck, parent, pk))
        measures = {}
        for name, spec in (d.get("measures") or {}).items():
            agg = spec.get("agg", "sum")
            if agg not in AGGREGATIONS:
                raise ModelError(f"Measure {name!r}: agg must be one of {sorted(AGGREGATIONS)}")
            if spec.get("table") not in tables:
                raise ModelError(f"Measure {name!r} uses unknown table {spec.get('table')!r}")
            measures[_ident(name, "Measure")] = Measure(name, spec["table"], agg, spec.get("sql"),
                                                        spec.get("label") or {}, spec.get("format", "number"))
        dims = {}
        for name, spec in (d.get("dimensions") or {}).items():
            if spec.get("table") not in tables:
                raise ModelError(f"Dimension {name!r} uses unknown table {spec.get('table')!r}")
            grain = spec.get("time_grain")
            if grain and grain not in TIME_GRAINS:
                raise ModelError(f"Dimension {name!r}: time_grain must be one of {sorted(TIME_GRAINS)}")
            dims[_ident(name, "Dimension")] = Dimension(name, spec["table"], spec.get("sql", name), grain,
                                                        spec.get("label") or {})
        model = cls(tables, rels, measures, dims)
        model._check_unique_paths()
        return model

    @classmethod
    def load(cls, path: str | Path) -> "Model":
        import yaml  # optional dependency, only needed for YAML files
        return cls.from_dict(yaml.safe_load(Path(path).read_text(encoding="utf-8")))

    # --- graph ----------------------------------------------------------

    def parents(self, table: str) -> list[Relationship]:
        return [r for r in self.relationships if r.child == table]

    def path_up(self, start: str, target: str) -> list[Relationship] | None:
        """The many-to-one path from ``start`` to ``target`` ([] if the same table, None if unreachable).

        Two different paths mean two different meanings (a customer's city vs a store's city), so
        that is an error rather than a silent choice.
        """
        if start == target:
            return []
        found: list[list[Relationship]] = []

        def walk(table: str, path: list[Relationship], seen: set[str]) -> None:
            for rel in self.parents(table):
                if rel.parent in seen:
                    continue
                if rel.parent == target:
                    found.append(path + [rel])
                else:
                    walk(rel.parent, path + [rel], seen | {rel.parent})

        walk(start, [], {start})
        if len(found) > 1:
            via = " and ".join(" -> ".join([start] + [r.parent for r in p]) for p in found)
            raise ModelError(f"{start} reaches {target} by more than one path ({via}). "
                             "Remove one relationship or model the second one as its own table "
                             "(for example billing_city and delivery_city).")
        return found[0] if found else None

    def _check_unique_paths(self) -> None:
        for a in self.tables:
            for b in self.tables:
                self.path_up(a, b)

    def label(self, name: str, lang: str = "en") -> str:
        obj = self.measures.get(name) or self.dimensions.get(name)
        if obj and obj.label:
            return obj.label.get(lang) or obj.label.get("en") or name
        return name.replace("_", " ").capitalize()
