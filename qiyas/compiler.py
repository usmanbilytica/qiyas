"""Compile a metrics query into SQL that cannot double count.

The usual way to build a report is to join every table the report needs and
aggregate once. When a measure lives on the "one" side of a one-to-many join
(an order's shipping fee joined to its order lines), every value is repeated
once per child row and SUM silently inflates it. This is the fan trap, and it
is why two dashboards over the same data so often disagree.

qiyas aggregates each measure at its own table first, joining only upward
(many-to-one, which never multiplies rows), then lines the results up on the
requested dimensions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

from .model import Model, ModelError, Relationship

OPS = {"=", "!=", "<", "<=", ">", ">=", "in", "not in", "like"}


@dataclass
class Query:
    measures: list[str]
    dimensions: list[str] = field(default_factory=list)
    filters: list[tuple[str, str, object]] = field(default_factory=list)
    order_by: list[str] = field(default_factory=list)   # names; prefix "-" for descending
    limit: int | None = None

    @classmethod
    def from_dict(cls, d: dict) -> "Query":
        filters = []
        for dim, cond in (d.get("filters") or {}).items():
            if isinstance(cond, dict):
                filters += [(dim, op, v) for op, v in cond.items()]
            elif isinstance(cond, list):
                filters.append((dim, "in", cond))
            else:
                filters.append((dim, "=", cond))
        return cls(list(d.get("measures") or []), list(d.get("dimensions") or []), filters,
                   list(d.get("order_by") or []), d.get("limit"))


def literal(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, (date, datetime)):
        return f"DATE '{v.isoformat()[:10]}'"
    return "'" + str(v).replace("'", "''") + "'"


def _check(model: Model, q: Query) -> None:
    if not q.measures:
        raise ModelError("A query needs at least one measure")
    for m in q.measures:
        if m not in model.measures:
            raise ModelError(f"Unknown measure {m!r}. Known: {', '.join(sorted(model.measures))}")
    for d in q.dimensions + [f[0] for f in q.filters]:
        if d not in model.dimensions:
            raise ModelError(f"Unknown dimension {d!r}. Known: {', '.join(sorted(model.dimensions))}")
    for _, op, _ in q.filters:
        if op.lower() not in OPS:
            raise ModelError(f"Unknown filter operator {op!r}. Use one of {sorted(OPS)}")
    for o in q.order_by:
        if o.lstrip("-") not in q.measures + q.dimensions:
            raise ModelError(f"order_by {o!r} must be one of the query's measures or dimensions")


def _join_tree(model: Model, base: str, targets: set[str]) -> list[Relationship]:
    """Upward joins from ``base`` that reach every target table, without repeats."""
    joins: list[Relationship] = []
    for t in sorted(targets):
        path = model.path_up(base, t)
        if path is None:
            raise ModelError(f"no many-to-one path from {base} to {t}")
        for rel in path:
            if rel not in joins:
                joins.append(rel)
    return joins


def _filter_sql(model: Model, alias_of, flt, dialect: str = "duckdb") -> str:
    dim, op, val = flt
    d = model.dimensions[dim]
    expr = d.expression(alias_of(d.table), dialect)
    op = op.lower()
    if op in ("in", "not in"):
        vals = val if isinstance(val, (list, tuple, set)) else [val]
        return f"{expr} {op.upper()} ({', '.join(literal(v) for v in vals)})"
    if val is None and op in ("=", "!="):
        return f"{expr} IS {'NOT ' if op == '!=' else ''}NULL"
    return f"{expr} {op.upper()} {literal(val)}"


def compile_query(model: Model, q: Query, dialect: str = "duckdb") -> str:
    """Return SQL for DuckDB, PostgreSQL, or BigQuery."""
    dialect = dialect.lower()
    if dialect not in {"duckdb", "postgres", "postgresql", "bigquery"}:
        raise ModelError(f"Unsupported SQL dialect {dialect!r}. Use duckdb, postgres, or bigquery")
    _check(model, q)
    groups: dict[str, list[str]] = {}
    for m in q.measures:
        groups.setdefault(model.measures[m].table, []).append(m)

    needed_dims = q.dimensions + [f[0] for f in q.filters]
    ctes = []
    for table, measures in groups.items():
        targets = {model.dimensions[d].table for d in needed_dims}
        unreachable = sorted(t for t in targets if model.path_up(table, t) is None)
        if unreachable:
            dims = [d for d in needed_dims if model.dimensions[d].table in unreachable]
            raise ModelError(
                f"Measure(s) {', '.join(measures)} on {table} cannot be broken down by "
                f"{', '.join(dims)}: {', '.join(unreachable)} is not reachable from {table} through "
                "many-to-one relationships, so any join would repeat or drop rows. "
                f"Use a dimension that {table} rolls up to, or add a relationship.")
        joins = _join_tree(model, table, targets)
        alias = lambda t: t  # noqa: E731  (each table appears once in an upward tree)
        select = [f"{model.dimensions[d].expression(alias(model.dimensions[d].table), dialect)} AS {d}"
                  for d in q.dimensions]
        select += [f"{model.measures[m].expression(alias(table))} AS {m}" for m in measures]
        lines = [f"  SELECT {', '.join(select)}",
                 f"  FROM {model.tables[table].source} AS {table}"]
        for r in joins:
            lines.append(f"  LEFT JOIN {model.tables[r.parent].source} AS {r.parent} "
                         f"ON {r.child}.{r.child_key} = {r.parent}.{r.parent_key}")
        if q.filters:
            lines.append("  WHERE " + "\n    AND ".join(
                _filter_sql(model, alias, f, dialect) for f in q.filters))
        if q.dimensions:
            lines.append("  GROUP BY " + ", ".join(str(i + 1) for i in range(len(q.dimensions))))
        ctes.append((f"agg_{table}", "\n".join(lines)))

    sql = ["WITH " + ",\n".join(f"{name} AS (\n{body}\n)" for name, body in ctes)]
    names = [n for n, _ in ctes]
    if q.dimensions:
        dims = ", ".join(q.dimensions)
        spine = "\n  UNION\n".join(f"  SELECT {dims} FROM {n}" for n in names)
        sql[0] += f",\nkeys AS (\n{spine}\n)"
        cols = [f"keys.{d}" for d in q.dimensions]
        cols += [f"{'agg_' + model.measures[m].table}.{m}" for m in q.measures]
        body = [f"SELECT {', '.join(cols)}", "FROM keys"]
        for n in names:
            cond = " AND ".join(f"keys.{d} IS NOT DISTINCT FROM {n}.{d}" for d in q.dimensions)
            body.append(f"LEFT JOIN {n} ON {cond}")
    else:
        cols = [f"{'agg_' + model.measures[m].table}.{m}" for m in q.measures]
        body = [f"SELECT {', '.join(cols)}", "FROM " + " CROSS JOIN ".join(names)]
    order = q.order_by or q.dimensions
    if order:
        body.append("ORDER BY " + ", ".join(
            f"{o.lstrip('-')} {'DESC' if o.startswith('-') else 'ASC'} NULLS LAST" for o in order))
    if q.limit:
        body.append(f"LIMIT {int(q.limit)}")
    return sql[0] + "\n" + "\n".join(body)


# --- What a naive single-join query would do ---------------------------------

def _undirected_path(model: Model, start: str, target: str):
    """Shortest join path ignoring direction: list of (relationship, going_up)."""
    frontier, seen = [(start, [])], {start}
    while frontier:
        nxt = []
        for t, path in frontier:
            if t == target:
                return path
            for r in model.relationships:
                if r.child == t and r.parent not in seen:
                    seen.add(r.parent)
                    nxt.append((r.parent, path + [(r, True)]))
                elif r.parent == t and r.child not in seen:
                    seen.add(r.child)
                    nxt.append((r.child, path + [(r, False)]))
        frontier = nxt
    return None


@dataclass
class FanOut:
    measure: str
    table: str
    multiplied_by: list[str]

    def explain(self, model: Model) -> str:
        via = ", ".join(self.multiplied_by)
        return (f"{self.measure} ({model.measures[self.measure].agg} on {self.table}) is repeated once per "
                f"matching row of {via}, so a single join would over-count it.")


def naive_sql(model: Model, q: Query) -> tuple[str, list[FanOut]]:
    """The one-big-join SQL most report tools generate, and which measures it inflates."""
    _check(model, q)
    tables = {model.measures[m].table for m in q.measures}
    tables |= {model.dimensions[d].table for d in q.dimensions + [f[0] for f in q.filters]}
    base = model.measures[q.measures[0]].table
    joined, edges = {base}, []
    for t in sorted(tables - {base}):
        path = _undirected_path(model, base, t)
        if path is None:
            raise ModelError(f"{t} is not connected to {base}")
        for rel, up in path:
            if (rel, up) not in edges:
                edges.append((rel, up))
                joined |= {rel.child, rel.parent}
    lines = [f"FROM {model.tables[base].source} AS {base}"]
    present = {base}
    for rel, _ in edges:
        new = rel.child if rel.parent in present else rel.parent
        present.add(new)
        lines.append(f"LEFT JOIN {model.tables[new].source} AS {new} "
                     f"ON {rel.child}.{rel.child_key} = {rel.parent}.{rel.parent_key}")
    alias = lambda t: t  # noqa: E731
    select = [f"{model.dimensions[d].expression(model.dimensions[d].table)} AS {d}" for d in q.dimensions]
    select += [f"{model.measures[m].expression(model.measures[m].table)} AS {m}" for m in q.measures]
    sql = [f"SELECT {', '.join(select)}"] + lines
    if q.filters:
        sql.append("WHERE " + " AND ".join(_filter_sql(model, alias, f) for f in q.filters))
    if q.dimensions:
        sql.append("GROUP BY " + ", ".join(str(i + 1) for i in range(len(q.dimensions))))
        sql.append("ORDER BY " + ", ".join(str(i + 1) for i in range(len(q.dimensions))))

    # A measure is inflated by every joined table it does not roll up to: its own
    # children (fan trap) and its siblings' children (chasm trap) both repeat its rows.
    # COUNT DISTINCT, MIN and MAX give the same answer however often a row repeats.
    fanouts = []
    for m in q.measures:
        if model.measures[m].agg in ("count_distinct", "min", "max"):
            continue
        mt = model.measures[m].table
        many = sorted(t for t in joined if t != mt and model.path_up(mt, t) is None)
        if many:
            fanouts.append(FanOut(m, mt, many))
    return "\n".join(sql), fanouts
