#!/usr/bin/env python3
"""sqlgen - generate ready-to-run SQL scripts from a small schema spec or a CSV file.

Zero dependencies (Python 3.8+).  Dialects: postgres, mysql, sqlite, mssql.

  sqlgen init  > schema.json                    scaffold an example spec
  sqlgen ddl   schema.json -d postgres          CREATE TABLE / INDEX / FOREIGN KEY
  sqlgen crud  schema.json -d mysql             INSERT / SELECT / UPDATE / DELETE / upsert / find-by
  sqlgen seed  schema.json -d sqlite -n 25      deterministic, FK-consistent test data
  sqlgen csv   data.csv --table t --create      CSV -> CREATE TABLE + batched INSERTs
  sqlgen diff  old.json new.json -d postgres    migration script (add --down for the rollback)
  sqlgen build schema.json -d postgres -o sql   schema + seed + crud + drop scripts in one go

Run `sqlgen <command> --help` for the options of each command.
"""
from __future__ import annotations

import argparse
import csv
import dataclasses
import datetime as dt
import hashlib
import json
import os
import random
import re
import sys
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

__version__ = "1.0.0"
MISSING: Any = object()          # "no default specified" (distinct from an explicit null default)
DIALECTS = ("postgres", "mysql", "sqlite", "mssql")


class SpecError(Exception):
    """A problem in the user's spec or input file; reported as a one-line error."""


def warn(msg: str) -> None:
    print(f"warning: {msg}", file=sys.stderr)


def ident(*parts: str, limit: int = 63) -> str:
    """Join name parts; if the result is too long for PostgreSQL/MySQL, shorten it with a stable hash."""
    name = "_".join(parts)
    if len(name) <= limit:
        return name
    return name[: limit - 7] + "_" + hashlib.md5(name.encode()).hexdigest()[:6]


def as_list(v: Any, where: str) -> List[str]:
    if isinstance(v, str):
        return [v]
    if isinstance(v, (list, tuple)) and v and all(isinstance(x, str) for x in v):
        return list(v)
    raise SpecError(f"{where}: expected a column name or a non-empty list of column names")


# ============================================================================
# 1. Portable type system
# ============================================================================
TYPE_RE = re.compile(r"^\s*([A-Za-z_]+)\s*(?:\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\))?\s*$")
ALIASES = {
    "int": "int", "integer": "int", "bigint": "bigint", "long": "bigint",
    "smallint": "smallint", "short": "smallint",
    "string": "string", "varchar": "string", "str": "string", "text": "text",
    "bool": "bool", "boolean": "bool",
    "decimal": "decimal", "numeric": "decimal",
    "float": "float", "real": "float", "double": "double",
    "date": "date", "time": "time", "datetime": "datetime", "timestamp": "datetime",
    "timestamptz": "timestamptz", "uuid": "uuid", "json": "json", "jsonb": "json",
    "blob": "blob", "bytes": "blob", "bytea": "blob",
}
INT_TYPES = ("smallint", "int", "bigint")


@dataclass(frozen=True)
class SqlType:
    base: str                    # canonical logical name from ALIASES, or "raw" (passed through verbatim)
    a: Optional[int] = None      # length / precision
    b: Optional[int] = None      # scale
    raw: str = ""

    @property
    def precision(self) -> Tuple[int, int]:
        p = self.a if self.a is not None else 12
        s = self.b if self.b is not None else (0 if self.a is not None else 2)
        return p, s

    @property
    def key(self) -> tuple:
        """Normalised identity, used to decide whether a column's type changed."""
        if self.base == "string":
            return ("string", self.a or 255)
        if self.base == "decimal":
            return ("decimal",) + self.precision
        if self.base == "raw":
            return ("raw", re.sub(r"\s+", "", self.raw.lower()))
        return (self.base,)


def parse_type(text: str) -> SqlType:
    """'string(255)', 'decimal(10,2)', 'bigint' ... Anything unknown is passed through as-is."""
    m = TYPE_RE.match(text)
    if m and m.group(1).lower() in ALIASES:
        return SqlType(ALIASES[m.group(1).lower()],
                       int(m.group(2)) if m.group(2) else None,
                       int(m.group(3)) if m.group(3) else None, text.strip())
    return SqlType("raw", raw=text.strip())


# ============================================================================
# 2. Schema model
# ============================================================================
@dataclass
class Column:
    name: str
    type: SqlType
    nullable: bool = True
    default: Any = MISSING
    auto: bool = False
    comment: Optional[str] = None
    enum: Optional[list] = None
    renamed_from: Optional[str] = None


@dataclass
class ForeignKey:
    name: str
    columns: List[str]
    ref_table: str
    ref_columns: Optional[List[str]]
    on_delete: Optional[str] = None
    on_update: Optional[str] = None


@dataclass
class Index:
    name: str
    columns: List[str]
    unique: bool = False


@dataclass
class Table:
    name: str
    columns: Dict[str, Column]
    pk: List[str]
    fks: List[ForeignKey]
    indexes: List[Index]
    checks: Dict[str, str]
    comment: Optional[str] = None
    seed_rows: Optional[int] = None
    renamed_from: Optional[str] = None
    pk_name: str = ""
    base: str = ""               # name used when generating constraint names (stable across rebuilds)


@dataclass
class Schema:
    tables: Dict[str, Table]
    namespace: Optional[str] = None


def ordered_tables(tables: Dict[str, Table]) -> List[Table]:
    """Parents before children. Cycles are broken at the first table left over."""
    deps = {n: {fk.ref_table for fk in t.fks if fk.ref_table != n and fk.ref_table in tables}
            for n, t in tables.items()}
    order: List[str] = []
    done: set = set()
    left = list(tables)
    while left:
        ready = [n for n in left if deps[n] <= done] or [left[0]]
        order += ready
        done.update(ready)
        left = [n for n in left if n not in done]
    return [tables[n] for n in order]


# ============================================================================
# 3. Spec loading, parsing and validation
# ============================================================================
COLUMN_KEYS = {"type", "pk", "auto", "nullable", "default", "unique", "index", "references",
               "on_delete", "on_update", "check", "enum", "comment", "renamed_from"}
TABLE_KEYS = {"columns", "primary_key", "indexes", "unique", "foreign_keys", "checks",
              "comment", "seed_rows", "renamed_from"}
ACTIONS = {"cascade": "CASCADE", "set null": "SET NULL", "set default": "SET DEFAULT",
           "restrict": "RESTRICT", "no action": "NO ACTION"}
REF_RE = re.compile(r"^\s*([^\s.()]+)\s*(?:\.\s*([^\s.()]+)|\(\s*([^)]*?)\s*\))?\s*$")


def load_spec(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except OSError as e:
        raise SpecError(f"cannot read {path}: {e.strerror}")
    if path.lower().endswith((".yml", ".yaml")):
        try:
            import yaml  # optional dependency, only for YAML specs
        except ImportError:
            raise SpecError("YAML specs need PyYAML (pip install pyyaml); JSON specs need nothing")
        data = yaml.safe_load(text)
    else:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise SpecError(f"{path}: invalid JSON ({e})")
    if not isinstance(data, dict) or not isinstance(data.get("tables"), dict) or not data["tables"]:
        raise SpecError(f"{path}: expected an object with a non-empty 'tables' object")
    return data


def _check_keys(obj: Any, allowed: set, where: str) -> None:
    if not isinstance(obj, dict):
        raise SpecError(f"{where}: expected an object")
    bad = [k for k in obj if k not in allowed and not str(k).startswith(("_", "$"))]
    if bad:
        raise SpecError(f"{where}: unknown key {bad[0]!r} (allowed: {', '.join(sorted(allowed))})")


def _action(value: Any, where: str) -> Optional[str]:
    if value is None:
        return None
    key = str(value).strip().lower().replace("_", " ")
    if key not in ACTIONS:
        raise SpecError(f"{where}: unknown referential action {value!r} (use one of: {', '.join(ACTIONS)})")
    return ACTIONS[key]


def parse_ref(ref: Any, where: str) -> Tuple[str, Optional[List[str]]]:
    """'users' | 'users.id' | 'users(a, b)'  ->  (table, columns or None)."""
    m = REF_RE.match(ref) if isinstance(ref, str) else None
    if not m:
        raise SpecError(f"{where}: bad reference {ref!r} (use 'table', 'table.column' or 'table(col1, col2)')")
    table, one, many = m.groups()
    if one:
        return table, [one]
    if many:
        return table, [c.strip() for c in many.split(",")]
    return table, None


def _parse_table(tname: str, spec: Any) -> Table:
    where = f"table {tname!r}"
    if not isinstance(spec, dict) or not isinstance(spec.get("columns"), dict) or not spec["columns"]:
        raise SpecError(f"{where}: needs a non-empty 'columns' object")
    _check_keys(spec, TABLE_KEYS, where)
    cols: Dict[str, Column] = {}
    flagged: List[str] = []
    fks: List[ForeignKey] = []
    checks: Dict[str, str] = {}
    idx: Dict[Tuple[str, ...], Index] = {}

    def add_index(ix: Index) -> None:
        have = idx.get(tuple(ix.columns))
        if have is None or (ix.unique and not have.unique):
            idx[tuple(ix.columns)] = ix

    for cname, cspec in spec["columns"].items():
        cw = f"column {tname}.{cname}"
        if isinstance(cspec, str):
            cspec = {"type": cspec}
        _check_keys(cspec, COLUMN_KEYS, cw)
        if not isinstance(cspec.get("type"), str):
            raise SpecError(f"{cw}: needs a 'type', for example \"string(255)\"")
        ctype = parse_type(cspec["type"])
        if cspec.get("auto") and ctype.base not in INT_TYPES:
            raise SpecError(f"{cw}: 'auto' needs an integer type (smallint, int or bigint)")
        enum = cspec.get("enum")
        if enum is not None and (not isinstance(enum, list) or not enum):
            raise SpecError(f"{cw}: 'enum' must be a non-empty list")
        default = cspec["default"] if "default" in cspec else MISSING
        if (enum and default is not MISSING and default is not None
                and not (isinstance(default, str) and default.startswith("=")) and default not in enum):
            raise SpecError(f"{cw}: default {default!r} is not one of the enum values {enum}")
        cols[cname] = Column(cname, ctype, bool(cspec.get("nullable", True)), default,
                             bool(cspec.get("auto")), cspec.get("comment"), enum, cspec.get("renamed_from"))
        if cspec.get("pk"):
            flagged.append(cname)
        if cspec.get("unique"):
            add_index(Index(ident("uq", tname, cname), [cname], True))
        elif cspec.get("index"):
            add_index(Index(ident("idx", tname, cname), [cname]))
        if cspec.get("check"):
            checks[ident("ck", tname, cname)] = str(cspec["check"])
        if cspec.get("references"):
            rt, rc = parse_ref(cspec["references"], cw)
            fks.append(ForeignKey(ident("fk", tname, cname), [cname], rt, rc,
                                  _action(cspec.get("on_delete"), cw), _action(cspec.get("on_update"), cw)))

    pk = as_list(spec["primary_key"], f"{where} primary_key") if "primary_key" in spec else flagged
    for c in pk:
        if c not in cols:
            raise SpecError(f"{where}: primary key column {c!r} does not exist")
        cols[c].nullable = False

    for entry in spec.get("indexes", []):
        if isinstance(entry, (str, list)):
            entry = {"columns": entry}
        _check_keys(entry, {"columns", "unique", "name"}, f"{where} index")
        ic = as_list(entry.get("columns"), f"{where} index")
        u = bool(entry.get("unique"))
        add_index(Index(entry.get("name") or ident("uq" if u else "idx", tname, *ic), ic, u))
    for entry in spec.get("unique", []):
        ic = as_list(entry, f"{where} unique")
        add_index(Index(ident("uq", tname, *ic), ic, True))

    raw_checks = spec.get("checks", [])
    if isinstance(raw_checks, dict):
        for k, v in raw_checks.items():
            checks[ident("ck", tname, k)] = str(v)
    else:
        for i, expr in enumerate(raw_checks, 1):
            checks[ident("ck", tname, str(i))] = str(expr)

    for entry in spec.get("foreign_keys", []):
        _check_keys(entry, {"columns", "references", "on_delete", "on_update", "name"}, f"{where} foreign key")
        fcols = as_list(entry.get("columns"), f"{where} foreign key")
        rt, rc = parse_ref(entry.get("references"), f"{where} foreign key")
        fks.append(ForeignKey(entry.get("name") or ident("fk", tname, *fcols), fcols, rt, rc,
                              _action(entry.get("on_delete"), where), _action(entry.get("on_update"), where)))

    return Table(tname, cols, pk, fks, list(idx.values()), checks, spec.get("comment"),
                 spec.get("seed_rows"), spec.get("renamed_from"), ident("pk", tname), tname)


def _resolve_foreign_keys(tables: Dict[str, Table]) -> None:
    for t in tables.values():
        for fk in t.fks:
            w = f"foreign key {fk.name!r} on {t.name!r}"
            target = tables.get(fk.ref_table)
            if target is None:
                raise SpecError(f"{w}: references unknown table {fk.ref_table!r}")
            for c in fk.columns:
                if c not in t.columns:
                    raise SpecError(f"{w}: unknown column {c!r}")
            if fk.ref_columns is None:
                if len(target.pk) != len(fk.columns):
                    raise SpecError(f"{w}: say which column it points to, e.g. \"{fk.ref_table}.id\"")
                fk.ref_columns = list(target.pk)
            if len(fk.ref_columns) != len(fk.columns):
                raise SpecError(f"{w}: the number of columns on both sides must match")
            for c, rc in zip(fk.columns, fk.ref_columns):
                if rc not in target.columns:
                    raise SpecError(f"{w}: {fk.ref_table!r} has no column {rc!r}")
                if t.columns[c].type.base != target.columns[rc].type.base:
                    warn(f"{t.name}.{c} ({t.columns[c].type.raw}) references {fk.ref_table}.{rc} "
                         f"({target.columns[rc].type.raw}); the types differ")


def _covered(t: Table, cols: List[str]) -> bool:
    n = len(cols)
    return t.pk[:n] == cols or any(ix.columns[:n] == cols for ix in t.indexes)


def parse_schema(data: dict, fk_indexes: bool = True) -> Schema:
    """Validate a spec and turn it into a Schema. With fk_indexes, every foreign key gets an index
    unless an existing index/PK already starts with its columns (PostgreSQL does not do this itself)."""
    _check_keys(data, {"schema", "tables"}, "spec")
    tables = {name: _parse_table(name, spec) for name, spec in data["tables"].items()}
    _resolve_foreign_keys(tables)
    for t in tables.values():
        for ix in t.indexes:
            for cn in ix.columns:
                if cn not in t.columns:
                    raise SpecError(f"table {t.name!r}: index {ix.name!r} uses unknown column {cn!r}")
        if fk_indexes:
            for fk in t.fks:
                if not _covered(t, fk.columns):
                    t.indexes.append(Index(ident("idx", t.name, *fk.columns), list(fk.columns)))
    return Schema(tables, data.get("schema"))


CASCADING = {"CASCADE", "SET NULL", "SET DEFAULT"}


def _cascade_paths(schema: Schema) -> Dict[str, Dict[str, int]]:
    """For every table: how many distinct cascading foreign-key paths lead to each ancestor table."""
    memo: Dict[str, Dict[str, int]] = {}

    def paths(name: str, stack: Tuple[str, ...] = ()) -> Dict[str, int]:
        if name in memo:
            return memo[name]
        out: Dict[str, int] = {}
        for fk in schema.tables[name].fks:
            p = fk.ref_table
            if p == name or p in stack or not (fk.on_delete in CASCADING or fk.on_update in CASCADING):
                continue
            out[p] = out.get(p, 0) + 1
            for anc, n in paths(p, stack + (name,)).items():
                out[anc] = out.get(anc, 0) + n
        memo[name] = out
        return out

    return {n: paths(n) for n in schema.tables}


def adapt(schema: Schema, dialect: "Dialect", quiet: bool = False) -> None:
    """Warn about things that are valid in the spec but will bite on this database, and downgrade the
    few that the database would flatly reject. Applied to old and new specs alike so diffs stay comparable."""
    say: Callable[[str], None] = (lambda m: None) if quiet else warn
    for t in schema.tables.values():
        if not t.pk:
            say(f"table {t.name!r} has no primary key (key-based CRUD statements are skipped)")
        for c in t.columns.values():
            if c.auto and dialect.name == "sqlite" and t.pk != [c.name]:
                say(f"{t.name}.{c.name}: SQLite only supports auto-increment on a single-column primary key")
        if dialect.name in ("mysql", "mssql"):
            for ix in t.indexes:
                for cn in ix.columns:
                    if t.columns[cn].type.base in ("text", "json", "blob"):
                        say(f"index {ix.name!r}: {dialect.name} cannot index {t.columns[cn].type.base.upper()} "
                            f"column {t.name}.{cn} without a length/prefix")
        if dialect.name == "mssql":
            for fk in t.fks:
                if fk.ref_table == t.name and (fk.on_delete in CASCADING or fk.on_update in CASCADING):
                    say(f"{fk.name}: SQL Server rejects cascading actions on a self-referencing foreign key; "
                        f"generating NO ACTION instead")
                    fk.on_delete = fk.on_update = None
    if dialect.name == "mssql":
        for name, anc in _cascade_paths(schema).items():
            for a, n in anc.items():
                if n > 1:
                    say(f"{name}: {n} cascading paths lead to {a}; SQL Server rejects this ('multiple cascade "
                        f"paths'). Set on_delete/on_update to \"no action\" on one of the foreign keys.")


# ============================================================================
# 4. Dialects
# ============================================================================
def _paren(e: str) -> str:
    """Wrap a raw default expression in parentheses unless it already is, or is a CURRENT_* keyword."""
    if (e.startswith("(") and e.endswith(")")) or re.match(r"^CURRENT_(TIMESTAMP|DATE|TIME)\b", e, re.I):
        return e
    return f"({e})"


class Dialect:
    """Base class; the defaults follow PostgreSQL/SQLite. Subclasses override what differs."""
    name = ""
    types: Dict[str, str] = {}
    inline_indexes = False        # MySQL declares indexes inside CREATE TABLE
    auto_before_null = False      # SQL Server: IDENTITY(1,1) NOT NULL
    param_style = "named"

    # ---- identifiers and literals ------------------------------------------
    def q(self, ident_: str) -> str:
        return '"' + ident_.replace('"', '""') + '"'

    def qcols(self, cols: Sequence[str]) -> str:
        return ", ".join(self.q(c) for c in cols)

    def qn(self, name: str, ns: Optional[str] = None) -> str:
        return f"{self.q(ns)}.{self.q(name)}" if ns else self.q(name)

    def str_lit(self, s: str) -> str:
        return "'" + s.replace("'", "''") + "'"

    def bool_lit(self, v: bool) -> str:
        return "TRUE" if v else "FALSE"

    def blob_lit(self, b: bytes) -> str:
        return "X'" + b.hex() + "'"

    def literal(self, v: Any) -> str:
        if v is None:
            return "NULL"
        if isinstance(v, bool):
            return self.bool_lit(v)
        if isinstance(v, (int, Decimal)):
            return str(v)
        if isinstance(v, float):
            return repr(v)
        if isinstance(v, (bytes, bytearray)):
            return self.blob_lit(bytes(v))
        if isinstance(v, dt.datetime):
            return self.str_lit(v.isoformat(sep=" "))
        if isinstance(v, (dt.date, dt.time)):
            return self.str_lit(v.isoformat())
        return self.str_lit(str(v))

    # ---- types and defaults -------------------------------------------------
    def type_sql(self, t: SqlType) -> str:
        if t.base == "raw":
            return t.raw
        tpl = self.types[t.base]
        if t.base == "string":
            return tpl.format(n=t.key[1])
        if t.base == "decimal":
            p, s = t.precision
            return tpl.format(p=p, s=s)
        return tpl

    def now_expr(self, t: SqlType) -> str:
        return "CURRENT_TIMESTAMP"

    def uuid_expr(self) -> str:
        raise SpecError(f"the '=uuid' default is not available for {self.name}")

    def wrap_expr(self, e: str) -> str:
        return e

    def default_sql(self, c: Column) -> Optional[str]:
        """"=now" and "=uuid" are portable tokens, any other "=expr" is raw SQL, everything else a literal."""
        v = c.default
        if v is MISSING:
            return None
        if isinstance(v, str) and v.startswith("="):
            tok = v[1:].strip()
            if tok.lower() == "now":
                return self.now_expr(c.type)
            if tok.lower() == "uuid":
                return self.uuid_expr()
            return self.wrap_expr(tok)
        return self.literal(v)

    # ---- columns, constraints -----------------------------------------------
    def null_sql(self, c: Column) -> str:
        return "" if c.nullable else "NOT NULL"

    def auto_sql(self, c: Column) -> str:
        raise NotImplementedError

    def default_clause(self, tbl: Table, c: Column) -> str:
        e = self.default_sql(c)
        return f"DEFAULT {e}" if e is not None else ""

    def extra_sql(self, c: Column) -> str:
        return ""

    def column_def(self, tbl: Table, c: Column) -> str:
        auto = self.auto_sql(c) if c.auto else ""
        dflt = "" if c.auto else self.default_clause(tbl, c)
        nul = self.null_sql(c)
        order = [auto, nul] if self.auto_before_null else [nul, auto]
        parts = [self.q(c.name), self.type_sql(c.type)] + order + [dflt, self.extra_sql(c)]
        return " ".join(p for p in parts if p)

    def checks(self, tbl: Table) -> Dict[str, str]:
        """User CHECKs plus the ones generated from `enum` lists (rendered per dialect)."""
        out = dict(tbl.checks)
        for c in tbl.columns.values():
            if c.enum:
                vals = ", ".join(self.literal(v) for v in c.enum)
                out[ident("ck", tbl.base or tbl.name, c.name, "in")] = f"{self.q(c.name)} IN ({vals})"
        return out

    def action(self, a: str) -> str:
        return a

    def fk_clause(self, fk: ForeignKey, ns: Optional[str]) -> str:
        s = (f"CONSTRAINT {self.q(fk.name)} FOREIGN KEY ({self.qcols(fk.columns)}) "
             f"REFERENCES {self.qn(fk.ref_table, ns)} ({self.qcols(fk.ref_columns or [])})")
        if fk.on_delete:
            s += f" ON DELETE {self.action(fk.on_delete)}"
        if fk.on_update:
            s += f" ON UPDATE {self.action(fk.on_update)}"
        return s

    # ---- tables and indexes -------------------------------------------------
    def pk_is_inline(self, tbl: Table) -> bool:
        return False

    def table_head(self, tbl: Table, ns: Optional[str], if_not_exists: bool) -> str:
        return f"CREATE TABLE {'IF NOT EXISTS ' if if_not_exists else ''}{self.qn(tbl.name, ns)} "

    def table_suffix(self, tbl: Table) -> str:
        return ""

    def inline_index(self, ix: Index) -> str:
        raise NotImplementedError

    def create_table(self, tbl: Table, ns: Optional[str] = None, *, if_not_exists: bool = False,
                     fks: Optional[List[ForeignKey]] = None) -> List[str]:
        """CREATE TABLE plus its indexes/comments, as a list of statements."""
        fks = tbl.fks if fks is None else fks
        body = [self.column_def(tbl, c) for c in tbl.columns.values()]
        if tbl.pk and not self.pk_is_inline(tbl):
            body.append(f"CONSTRAINT {self.q(tbl.pk_name)} PRIMARY KEY ({self.qcols(tbl.pk)})")
        body += [self.fk_clause(fk, ns) for fk in fks]
        body += [f"CONSTRAINT {self.q(n)} CHECK ({e})" for n, e in self.checks(tbl).items()]
        if self.inline_indexes:
            body += [self.inline_index(ix) for ix in tbl.indexes]
        stmts = [self.table_head(tbl, ns, if_not_exists) + "(\n    " + ",\n    ".join(body) + "\n)"
                 + self.table_suffix(tbl) + ";"]
        if not self.inline_indexes:
            stmts += [self.create_index(tbl, ix, ns, if_not_exists) for ix in tbl.indexes]
        return stmts + self.comment_stmts(tbl, ns)

    def create_index(self, tbl: Table, ix: Index, ns: Optional[str] = None, if_not_exists: bool = False) -> str:
        u = "UNIQUE " if ix.unique else ""
        ine = "IF NOT EXISTS " if if_not_exists else ""
        return f"CREATE {u}INDEX {ine}{self.q(ix.name)} ON {self.qn(tbl.name, ns)} ({self.qcols(ix.columns)});"

    def drop_index(self, tbl: Table, ix: Index, ns: Optional[str] = None) -> str:
        return f"DROP INDEX {self.q(ix.name)};"

    def comment_stmts(self, tbl: Table, ns: Optional[str]) -> List[str]:
        return []

    def create_schema(self, ns: str) -> str:
        return f"CREATE SCHEMA IF NOT EXISTS {self.q(ns)};"

    def drop_table(self, name: str, ns: Optional[str] = None, *, if_exists: bool = True,
                   cascade: bool = False) -> str:
        return f"DROP TABLE {'IF EXISTS ' if if_exists else ''}{self.qn(name, ns)};"

    def drop_all(self, names: Sequence[str], ns: Optional[str] = None) -> List[str]:
        return [self.drop_table(n, ns, cascade=True) for n in names]

    def begin(self, ddl: bool = False) -> str:
        return "BEGIN;"

    def commit(self, ddl: bool = False) -> str:
        return "COMMIT;"

    # ---- CRUD templates -----------------------------------------------------
    def insert_sql(self, qt: str, cols: Sequence[str], vals: Sequence[str], returning: bool) -> str:
        s = f"INSERT INTO {qt} ({self.qcols(cols)})\nVALUES ({', '.join(vals)})"
        return s + ("\nRETURNING *;" if returning else ";")

    def upsert_sql(self, qt: str, cols: Sequence[str], vals: Sequence[str], key: Sequence[str],
                   update: Sequence[str], touch: Sequence[Tuple[str, str]] = ()) -> str:
        """Insert, or update when `key` already exists. `touch` holds extra (column, SQL expression) assignments."""
        s = (f"INSERT INTO {qt} ({self.qcols(cols)})\nVALUES ({', '.join(vals)})\n"
             f"ON CONFLICT ({self.qcols(key)}) ")
        sets = [f"{self.q(c)} = EXCLUDED.{self.q(c)}" for c in update] + [f"{self.q(c)} = {e}" for c, e in touch]
        return s + ("DO UPDATE SET " + ", ".join(sets) if sets else "DO NOTHING") + ";"

    def paginate(self, order: str, P: Callable[[str], str]) -> str:
        return f"ORDER BY {order}\nLIMIT {P('limit')} OFFSET {P('offset')}"

    # ---- hooks for inserting explicit values into identity columns (seed data) ----
    def before_explicit_ids(self, t: Table, ns: Optional[str]) -> List[str]:
        return []

    def after_explicit_ids(self, t: Table, ns: Optional[str]) -> List[str]:
        return []

    # ---- ALTER statements (migrations) ------------------------------------------
    def rename_table(self, old: str, new: str, ns: Optional[str] = None) -> str:
        return f"ALTER TABLE {self.qn(old, ns)} RENAME TO {self.q(new)};"

    def rename_column(self, tbl: Table, old: str, new: str, ns: Optional[str] = None) -> str:
        return f"ALTER TABLE {self.qn(tbl.name, ns)} RENAME COLUMN {self.q(old)} TO {self.q(new)};"

    def add_column(self, tbl: Table, c: Column, ns: Optional[str] = None) -> str:
        return f"ALTER TABLE {self.qn(tbl.name, ns)} ADD COLUMN {self.column_def(tbl, c)};"

    def drop_column(self, tbl: Table, c: Column, ns: Optional[str] = None,
                    old_table: Optional[str] = None) -> List[str]:
        return [f"ALTER TABLE {self.qn(tbl.name, ns)} DROP COLUMN {self.q(c.name)};"]

    def alter_column(self, otbl: Table, o: Column, ntbl: Table, n: Column,
                     ns: Optional[str] = None) -> List[str]:
        raise NotImplementedError

    def add_fk(self, tbl: Table, fk: ForeignKey, ns: Optional[str] = None) -> str:
        return f"ALTER TABLE {self.qn(tbl.name, ns)} ADD {self.fk_clause(fk, ns)};"

    def drop_fk(self, tbl: Table, fk: ForeignKey, ns: Optional[str] = None) -> str:
        return f"ALTER TABLE {self.qn(tbl.name, ns)} DROP CONSTRAINT {self.q(fk.name)};"

    def add_check(self, tbl: Table, name: str, expr: str, ns: Optional[str] = None) -> str:
        return f"ALTER TABLE {self.qn(tbl.name, ns)} ADD CONSTRAINT {self.q(name)} CHECK ({expr});"

    def drop_check(self, tbl: Table, name: str, ns: Optional[str] = None) -> str:
        return f"ALTER TABLE {self.qn(tbl.name, ns)} DROP CONSTRAINT {self.q(name)};"

    def add_pk(self, tbl: Table, ns: Optional[str] = None) -> str:
        return (f"ALTER TABLE {self.qn(tbl.name, ns)} ADD CONSTRAINT {self.q(tbl.pk_name)} "
                f"PRIMARY KEY ({self.qcols(tbl.pk)});")

    def drop_pk(self, tbl: Table, ns: Optional[str] = None) -> str:
        return f"ALTER TABLE {self.qn(tbl.name, ns)} DROP CONSTRAINT {self.q(tbl.pk_name)};"


class Postgres(Dialect):
    name = "postgres"
    types = dict(int="INTEGER", bigint="BIGINT", smallint="SMALLINT", string="VARCHAR({n})", text="TEXT",
                 bool="BOOLEAN", decimal="NUMERIC({p},{s})", float="REAL", double="DOUBLE PRECISION",
                 date="DATE", time="TIME", datetime="TIMESTAMP", timestamptz="TIMESTAMPTZ", uuid="UUID",
                 json="JSONB", blob="BYTEA")

    def blob_lit(self, b: bytes) -> str:
        return "'\\x" + b.hex() + "'"

    def uuid_expr(self) -> str:
        return "gen_random_uuid()"            # built in since PostgreSQL 13

    def auto_sql(self, c: Column) -> str:
        return "GENERATED BY DEFAULT AS IDENTITY"

    def drop_table(self, name, ns=None, *, if_exists=True, cascade=False) -> str:
        return (f"DROP TABLE {'IF EXISTS ' if if_exists else ''}{self.qn(name, ns)}"
                f"{' CASCADE' if cascade else ''};")

    def drop_index(self, tbl, ix, ns=None) -> str:
        return f"DROP INDEX {self.qn(ix.name, ns)};"

    def comment_stmts(self, tbl, ns) -> List[str]:
        out = []
        if tbl.comment:
            out.append(f"COMMENT ON TABLE {self.qn(tbl.name, ns)} IS {self.str_lit(tbl.comment)};")
        for c in tbl.columns.values():
            if c.comment:
                out.append(f"COMMENT ON COLUMN {self.qn(tbl.name, ns)}.{self.q(c.name)} IS "
                           f"{self.str_lit(c.comment)};")
        return out

    def after_explicit_ids(self, t, ns) -> List[str]:
        out = []
        for c in t.columns.values():
            if c.auto:
                qt = self.qn(t.name, ns)
                seq_arg = self.str_lit(qt)
                out.append(f"SELECT setval(pg_get_serial_sequence({seq_arg}, {self.str_lit(c.name)}), "
                           f"COALESCE(MAX({self.q(c.name)}), 1), MAX({self.q(c.name)}) IS NOT NULL) FROM {qt};")
        return out

    def alter_column(self, otbl, o, ntbl, n, ns=None) -> List[str]:
        pre = f"ALTER TABLE {self.qn(ntbl.name, ns)} ALTER COLUMN {self.q(n.name)}"
        out = []
        if o.type.key != n.type.key:
            t = self.type_sql(n.type)
            out.append(f"{pre} TYPE {t} USING {self.q(n.name)}::{t};")
        if o.nullable != n.nullable:
            out.append(f"{pre} {'DROP' if n.nullable else 'SET'} NOT NULL;")
        od, nd = self.default_sql(o), self.default_sql(n)
        if od != nd:
            out.append(f"{pre} SET DEFAULT {nd};" if nd is not None else f"{pre} DROP DEFAULT;")
        if o.auto != n.auto:
            out.append(f"-- NOTE: {ntbl.name}.{n.name}: switching identity on/off for an existing column "
                       f"is not automated; do it by hand.")
        return out


class MySQL(Dialect):
    name = "mysql"
    inline_indexes = True
    types = dict(int="INT", bigint="BIGINT", smallint="SMALLINT", string="VARCHAR({n})", text="TEXT",
                 bool="TINYINT(1)", decimal="DECIMAL({p},{s})", float="FLOAT", double="DOUBLE",
                 date="DATE", time="TIME", datetime="DATETIME", timestamptz="DATETIME", uuid="CHAR(36)",
                 json="JSON", blob="BLOB")

    def q(self, ident_: str) -> str:
        return "`" + ident_.replace("`", "``") + "`"

    def str_lit(self, s: str) -> str:
        return "'" + s.replace("\\", "\\\\").replace("'", "''") + "'"

    def uuid_expr(self) -> str:
        return "(UUID())"                     # expression defaults need MySQL 8.0.13+

    def wrap_expr(self, e: str) -> str:
        return _paren(e)

    def auto_sql(self, c: Column) -> str:
        return "AUTO_INCREMENT"

    def extra_sql(self, c: Column) -> str:
        return f"COMMENT {self.str_lit(c.comment)}" if c.comment else ""

    def table_suffix(self, tbl: Table) -> str:
        s = " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
        return s + (f" COMMENT={self.str_lit(tbl.comment)}" if tbl.comment else "")

    def inline_index(self, ix: Index) -> str:
        return f"{'UNIQUE KEY' if ix.unique else 'KEY'} {self.q(ix.name)} ({self.qcols(ix.columns)})"

    def drop_all(self, names, ns=None) -> List[str]:
        return (["SET FOREIGN_KEY_CHECKS = 0;"] + [self.drop_table(n, ns) for n in names]
                + ["SET FOREIGN_KEY_CHECKS = 1;"])

    def begin(self, ddl=False) -> str:
        return "" if ddl else "START TRANSACTION;"       # DDL commits implicitly in MySQL

    def commit(self, ddl=False) -> str:
        return "" if ddl else "COMMIT;"

    def insert_sql(self, qt, cols, vals, returning) -> str:
        s = f"INSERT INTO {qt} ({self.qcols(cols)})\nVALUES ({', '.join(vals)});"
        return s + ("\n-- new key: SELECT LAST_INSERT_ID();" if returning else "")

    def upsert_sql(self, qt, cols, vals, key, update, touch=()) -> str:
        sets = [f"{self.q(c)} = VALUES({self.q(c)})" for c in update] + [f"{self.q(c)} = {e}" for c, e in touch]
        sets = sets or [f"{self.q(key[0])} = {self.q(key[0])}"]          # no-op update: "insert if missing"
        return (f"INSERT INTO {qt} ({self.qcols(cols)})\nVALUES ({', '.join(vals)})\n"
                f"ON DUPLICATE KEY UPDATE " + ", ".join(sets) + ";")

    def rename_table(self, old, new, ns=None) -> str:
        return f"RENAME TABLE {self.qn(old, ns)} TO {self.qn(new, ns)};"

    def alter_column(self, otbl, o, ntbl, n, ns=None) -> List[str]:
        return [f"ALTER TABLE {self.qn(ntbl.name, ns)} MODIFY COLUMN {self.column_def(ntbl, n)};"]

    def drop_index(self, tbl, ix, ns=None) -> str:
        return f"DROP INDEX {self.q(ix.name)} ON {self.qn(tbl.name, ns)};"

    def drop_fk(self, tbl, fk, ns=None) -> str:
        return f"ALTER TABLE {self.qn(tbl.name, ns)} DROP FOREIGN KEY {self.q(fk.name)};"

    def drop_check(self, tbl, name, ns=None) -> str:
        return f"ALTER TABLE {self.qn(tbl.name, ns)} DROP CHECK {self.q(name)};"      # MySQL 8.0.16+

    def add_pk(self, tbl, ns=None) -> str:
        return f"ALTER TABLE {self.qn(tbl.name, ns)} ADD PRIMARY KEY ({self.qcols(tbl.pk)});"

    def drop_pk(self, tbl, ns=None) -> str:
        return f"ALTER TABLE {self.qn(tbl.name, ns)} DROP PRIMARY KEY;"


class SQLite(Dialect):
    name = "sqlite"
    types = dict(int="INTEGER", bigint="INTEGER", smallint="INTEGER", string="TEXT", text="TEXT",
                 bool="INTEGER", decimal="NUMERIC", float="REAL", double="REAL", date="TEXT", time="TEXT",
                 datetime="TEXT", timestamptz="TEXT", uuid="TEXT", json="TEXT", blob="BLOB")

    def qn(self, name: str, ns: Optional[str] = None) -> str:
        return self.q(name)                   # schema prefixes are ignored for SQLite

    def bool_lit(self, v: bool) -> str:
        return "1" if v else "0"

    def uuid_expr(self) -> str:
        return ("(lower(hex(randomblob(4))) || '-' || lower(hex(randomblob(2))) || '-4' || "
                "substr(lower(hex(randomblob(2))), 2) || '-' || substr('89ab', abs(random()) % 4 + 1, 1) || "
                "substr(lower(hex(randomblob(2))), 2) || '-' || lower(hex(randomblob(6))))")

    def wrap_expr(self, e: str) -> str:
        return _paren(e)

    def auto_sql(self, c: Column) -> str:
        return ""

    def pk_is_inline(self, tbl: Table) -> bool:
        return len(tbl.pk) == 1 and tbl.columns[tbl.pk[0]].auto

    def column_def(self, tbl: Table, c: Column) -> str:
        if c.auto and tbl.pk == [c.name]:
            return f"{self.q(c.name)} INTEGER PRIMARY KEY AUTOINCREMENT"
        return super().column_def(tbl, c)

    def create_schema(self, ns: str) -> str:
        return ""

    def rebuild_table(self, new: Table, copy: List[Tuple[str, str]]) -> List[str]:
        """SQLite cannot ALTER most things, so: create the new shape, copy the data, swap, re-index.
        `copy` lists (new_column, old_column) pairs; the table is assumed to already carry its new name."""
        tmp = dataclasses.replace(new, name=new.name + "__new", indexes=[])
        stmts = [self.create_table(tmp, None)[0]]
        if copy:
            stmts.append(f"INSERT INTO {self.q(tmp.name)} ({self.qcols([n for n, _ in copy])})\n"
                         f"SELECT {self.qcols([o for _, o in copy])}\nFROM {self.q(new.name)};")
        stmts.append(f"DROP TABLE {self.q(new.name)};")
        stmts.append(f"ALTER TABLE {self.q(tmp.name)} RENAME TO {self.q(new.name)};")
        stmts += [self.create_index(new, ix) for ix in new.indexes]
        return stmts


class MSSQL(Dialect):
    name = "mssql"
    auto_before_null = True
    param_style = "at"
    types = dict(int="INT", bigint="BIGINT", smallint="SMALLINT", string="NVARCHAR({n})", text="NVARCHAR(MAX)",
                 bool="BIT", decimal="DECIMAL({p},{s})", float="REAL", double="FLOAT", date="DATE",
                 time="TIME", datetime="DATETIME2", timestamptz="DATETIMEOFFSET", uuid="UNIQUEIDENTIFIER",
                 json="NVARCHAR(MAX)", blob="VARBINARY(MAX)")

    def q(self, ident_: str) -> str:
        return "[" + ident_.replace("]", "]]") + "]"

    def str_lit(self, s: str) -> str:
        return "N'" + s.replace("'", "''") + "'"

    def bool_lit(self, v: bool) -> str:
        return "1" if v else "0"

    def blob_lit(self, b: bytes) -> str:
        return "0x" + b.hex()

    def type_sql(self, t: SqlType) -> str:
        if t.base == "string":
            n = t.key[1]
            return f"NVARCHAR({n})" if n <= 4000 else "NVARCHAR(MAX)"
        return super().type_sql(t)

    def now_expr(self, t: SqlType) -> str:
        return "SYSDATETIMEOFFSET()" if t.base == "timestamptz" else "SYSUTCDATETIME()"

    def uuid_expr(self) -> str:
        return "NEWID()"

    def wrap_expr(self, e: str) -> str:
        return _paren(e)

    def action(self, a: str) -> str:
        return "NO ACTION" if a == "RESTRICT" else a        # SQL Server has no RESTRICT

    def null_sql(self, c: Column) -> str:
        return "NULL" if c.nullable else "NOT NULL"

    def auto_sql(self, c: Column) -> str:
        return "IDENTITY(1,1)"

    def df_name(self, table: str, col: str) -> str:
        """Default constraints are named objects in SQL Server; we name them predictably."""
        return ident("df", table, col, limit=128)

    def default_clause(self, tbl: Table, c: Column) -> str:
        e = self.default_sql(c)
        return f"CONSTRAINT {self.q(self.df_name(tbl.name, c.name))} DEFAULT ({e})" if e is not None else ""

    def table_head(self, tbl, ns, if_not_exists) -> str:
        qn = self.qn(tbl.name, ns)
        guard = f"IF OBJECT_ID(N'{qn.replace(chr(39), chr(39) * 2)}', N'U') IS NULL\n" if if_not_exists else ""
        return f"{guard}CREATE TABLE {qn} "

    def create_index(self, tbl, ix, ns=None, if_not_exists=False) -> str:
        qn = self.qn(tbl.name, ns)
        stmt = (f"CREATE {'UNIQUE ' if ix.unique else ''}INDEX {self.q(ix.name)} "
                f"ON {qn} ({self.qcols(ix.columns)});")
        if not if_not_exists:
            return stmt
        return (f"IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'{ix.name}' "
                f"AND object_id = OBJECT_ID(N'{qn}'))\n    {stmt}")

    def drop_index(self, tbl, ix, ns=None) -> str:
        return f"DROP INDEX {self.q(ix.name)} ON {self.qn(tbl.name, ns)};"

    def create_schema(self, ns: str) -> str:
        return f"IF SCHEMA_ID(N'{ns}') IS NULL EXEC(N'CREATE SCHEMA {self.q(ns)}');"

    def begin(self, ddl=False) -> str:
        return "SET XACT_ABORT ON;\nBEGIN TRANSACTION;"

    def commit(self, ddl=False) -> str:
        return "COMMIT TRANSACTION;"

    def insert_sql(self, qt, cols, vals, returning) -> str:
        out = "OUTPUT INSERTED.*\n" if returning else ""
        return f"INSERT INTO {qt} ({self.qcols(cols)})\n{out}VALUES ({', '.join(vals)});"

    def upsert_sql(self, qt, cols, vals, key, update, touch=()) -> str:
        src = ", ".join(f"{v} AS {self.q(c)}" for c, v in zip(cols, vals))
        on = " AND ".join(f"t.{self.q(k)} = s.{self.q(k)}" for k in key)
        s = f"MERGE {qt} AS t\nUSING (SELECT {src}) AS s\nON {on}\n"
        sets = [f"t.{self.q(c)} = s.{self.q(c)}" for c in update] + [f"t.{self.q(c)} = {e}" for c, e in touch]
        if sets:
            s += "WHEN MATCHED THEN UPDATE SET " + ", ".join(sets) + "\n"
        s += (f"WHEN NOT MATCHED THEN INSERT ({self.qcols(cols)}) VALUES ("
              + ", ".join(f"s.{self.q(c)}" for c in cols) + ");")
        return s

    def paginate(self, order, P) -> str:
        off = P("offset")
        lim = P("limit")
        return f"ORDER BY {order}\nOFFSET {off} ROWS FETCH NEXT {lim} ROWS ONLY"

    def before_explicit_ids(self, t, ns) -> List[str]:
        return [f"SET IDENTITY_INSERT {self.qn(t.name, ns)} ON;"]

    def after_explicit_ids(self, t, ns) -> List[str]:
        return [f"SET IDENTITY_INSERT {self.qn(t.name, ns)} OFF;"]

    def rename_table(self, old, new, ns=None) -> str:
        return f"EXEC sp_rename N'{self.qn(old, ns)}', N'{new}';"

    def rename_column(self, tbl, old, new, ns=None) -> str:
        return f"EXEC sp_rename N'{self.qn(tbl.name, ns)}.{self.q(old)}', N'{new}', N'COLUMN';"

    def add_column(self, tbl, c, ns=None) -> str:
        return f"ALTER TABLE {self.qn(tbl.name, ns)} ADD {self.column_def(tbl, c)};"

    def drop_column(self, tbl, c, ns=None, old_table=None) -> List[str]:
        qn = self.qn(tbl.name, ns)
        out = []
        if c.default is not MISSING:
            out.append(f"ALTER TABLE {qn} DROP CONSTRAINT {self.q(self.df_name(old_table or tbl.name, c.name))};")
        return out + [f"ALTER TABLE {qn} DROP COLUMN {self.q(c.name)};"]

    def alter_column(self, otbl, o, ntbl, n, ns=None) -> List[str]:
        qn, col = self.qn(ntbl.name, ns), self.q(n.name)
        type_changed = o.type.key != n.type.key
        dflt_changed = self.default_sql(o) != self.default_sql(n)
        drop_default = o.default is not MISSING and (dflt_changed or type_changed)
        out = []
        if drop_default:
            out.append(f"ALTER TABLE {qn} DROP CONSTRAINT {self.q(self.df_name(otbl.name, o.name))};")
        if type_changed or o.nullable != n.nullable:
            out.append(f"ALTER TABLE {qn} ALTER COLUMN {col} {self.type_sql(n.type)} {self.null_sql(n)};")
        if n.default is not MISSING and (dflt_changed or drop_default):
            out.append(f"ALTER TABLE {qn} ADD CONSTRAINT {self.q(self.df_name(ntbl.name, n.name))} "
                       f"DEFAULT ({self.default_sql(n)}) FOR {col};")
        if o.auto != n.auto:
            out.append(f"-- NOTE: {ntbl.name}.{n.name}: switching IDENTITY on/off needs a table rebuild; do it by hand.")
        return out


DIALECT_CLASSES = {"postgres": Postgres, "mysql": MySQL, "sqlite": SQLite, "mssql": MSSQL}


def get_dialect(name: str) -> Dialect:
    return DIALECT_CLASSES[name]()


def wrap_tx(d: Dialect, stmts: List[str], *, ddl: bool, transaction: bool = True) -> List[str]:
    if not transaction:
        return stmts
    b, c = d.begin(ddl), d.commit(ddl)
    return ([b] if b else []) + stmts + ([c] if c else [])


# ============================================================================
# 5. DDL generator
# ============================================================================
def plan_creation(tables: Dict[str, Table], existing: Sequence[str], d: Dialect):
    """Dependency order for CREATE TABLE, plus the foreign keys that cannot be declared inline
    because they point at a table created later (cycles). SQLite accepts forward references."""
    created = set(existing)
    steps: List[Tuple[Table, List[ForeignKey]]] = []
    deferred: List[Tuple[Table, ForeignKey]] = []
    for t in ordered_tables(tables):
        inline, later = [], []
        for fk in t.fks:
            ok = d.name == "sqlite" or fk.ref_table == t.name or fk.ref_table in created
            (inline if ok else later).append(fk)
        created.add(t.name)
        steps.append((t, inline))
        deferred += [(t, fk) for fk in later]
    return steps, deferred


def gen_ddl(schema: Schema, d: Dialect, *, drop: bool = False, if_not_exists: bool = False,
            transaction: bool = True) -> str:
    ns = schema.namespace
    steps, deferred = plan_creation(schema.tables, [], d)
    stmts: List[str] = []
    if ns and d.name in ("postgres", "mssql"):
        stmts.append(d.create_schema(ns))
    if drop:
        stmts += d.drop_all([t.name for t, _ in reversed(steps)], ns)
    for t, inline in steps:
        block = d.create_table(t, ns, if_not_exists=if_not_exists, fks=inline)
        if t.comment and d.name in ("sqlite", "mssql"):
            block.insert(0, "-- " + t.comment.replace("\n", " "))
        stmts.append("\n".join(block))
    stmts += [d.add_fk(t, fk, ns) for t, fk in deferred]
    return "\n\n".join(wrap_tx(d, stmts, ddl=True, transaction=transaction))


def gen_drop(schema: Schema, d: Dialect) -> str:
    steps, _ = plan_creation(schema.tables, [], d)
    return "\n".join(d.drop_all([t.name for t, _ in reversed(steps)], schema.namespace))


# ============================================================================
# 6. CRUD generator
# ============================================================================
PARAM_STYLES = ("named", "qmark", "numeric", "pyformat", "at")
TOUCH_COLUMNS = ("updated_at", "modified_at", "updated_on")      # set to "now" automatically on UPDATE / upsert
IMMUTABLE_COLUMNS = ("created_at", "created_on", "inserted_at")  # never overwritten by UPDATE / upsert


class Params:
    """Placeholder factory: named (:id), qmark (?), numeric ($1), pyformat (%(id)s) or at (@id)."""

    def __init__(self, style: str):
        self.style = style
        self.names: List[str] = []

    def __call__(self, name: str) -> str:
        self.names.append(name)
        if self.style == "qmark":
            return "?"
        if self.style == "numeric":
            return f"${len(self.names)}"
        if self.style == "pyformat":
            return f"%({name})s"
        if self.style == "at":
            return f"@{name}"
        return f":{name}"


def gen_crud(schema: Schema, d: Dialect, style: Optional[str] = None) -> str:
    style = style or d.param_style
    ns = schema.namespace
    sections: List[str] = []
    for t in schema.tables.values():
        qt = d.qn(t.name, ns)
        names = list(t.columns)
        select = f"SELECT {d.qcols(names)}\nFROM {qt}"
        auto = [c for c in names if t.columns[c].auto]
        touch = [c for c in names if c.lower() in TOUCH_COLUMNS
                 and t.columns[c].type.base in ("datetime", "timestamptz")]
        immutable = [c for c in names if c.lower() in IMMUTABLE_COLUMNS]
        managed = {c for c in touch + immutable if t.columns[c].default is not MISSING}   # DB fills these in
        insertable = [c for c in names if c not in auto and c not in managed]
        settable = [c for c in names if c not in t.pk and c not in auto and c not in touch and c not in immutable]
        touch_sets = [(c, d.now_expr(t.columns[c].type)) for c in touch]
        order = d.qcols(t.pk or names[:1])
        out = [f"-- {'=' * 70}\n-- {t.name}\n-- {'=' * 70}"]

        def add(title: str, build: Callable[[Params], str]) -> None:
            p = Params(style)
            sql = build(p)
            note = f"\n-- params: {', '.join(p.names)}" if style in ("qmark", "numeric") and p.names else ""
            out.append(f"-- {title}{note}\n{sql}")

        def key_filter(p: Params, cols: Sequence[str] = tuple(t.pk)) -> str:
            return " AND ".join(f"{d.q(c)} = {p(c)}" for c in cols)

        if insertable:
            add("Create", lambda p: d.insert_sql(qt, insertable, [p(c) for c in insertable], bool(auto)))
        if t.pk:
            add("Read one", lambda p: f"{select}\nWHERE {key_filter(p)};")
        add("List (paginated)", lambda p: f"{select}\n{d.paginate(order, p)};")
        for ix in t.indexes:
            if ix.columns == t.pk:
                continue
            tail = "" if ix.unique else f"\nORDER BY {order}"
            add(f"Find by {', '.join(ix.columns)}" + (" (unique)" if ix.unique else ""),
                lambda p, ix=ix, tail=tail: f"{select}\nWHERE {key_filter(p, ix.columns)}{tail};")
        if t.pk and (settable or touch_sets):
            def update(p: Params) -> str:
                sets = [f"{d.q(c)} = {p(c)}" for c in settable] + [f"{d.q(c)} = {e}" for c, e in touch_sets]
                return f"UPDATE {qt}\nSET {', '.join(sets)}\nWHERE {key_filter(p)};"
            add("Update by primary key", update)
        if t.pk:
            add("Delete by primary key", lambda p: f"DELETE FROM {qt}\nWHERE {key_filter(p)};")
        # Upsert needs a key the caller knows. With a generated primary key that is a unique natural key
        # (email, sku, ...); otherwise it is the primary key itself.
        if auto:
            keys = [list(ix.columns) for ix in t.indexes if ix.unique and not set(ix.columns) & set(auto)]
        else:
            keys = [list(t.pk)] if t.pk else []
        for key in keys:
            if not set(key) <= set(insertable):
                continue
            update_cols = [c for c in insertable if c not in key and c not in immutable and c not in touch]
            add(f"Upsert by {', '.join(key)} (insert, or update when it already exists)",
                lambda p, key=key, update_cols=update_cols: d.upsert_sql(
                    qt, insertable, [p(c) for c in insertable], key, update_cols, touch_sets))
        sections.append("\n\n".join(out))
    return "\n\n\n".join(sections)


# ============================================================================
# 7. Seed-data generator (deterministic, FK-consistent)
# ============================================================================
FIRST = ["Ava", "Liam", "Noah", "Mia", "Zoe", "Ethan", "Lena", "Omar", "Aisha", "Chen", "Priya", "Mateo",
         "Sofia", "Yuki", "Kofi", "Elena"]
LAST = ["Nguyen", "Smith", "Garcia", "Kim", "Patel", "Muller", "Silva", "Tan", "Ibrahim", "Rossi", "Haddad",
        "Lee", "Okafor", "Novak"]
ADJECTIVES = ["Smart", "Rustic", "Sleek", "Compact", "Classic", "Modern", "Deluxe", "Eco"]
NOUNS = ["Widget", "Lamp", "Chair", "Notebook", "Bottle", "Backpack", "Speaker", "Keyboard"]
CITIES = ["Berlin", "Lagos", "Toronto", "Osaka", "Lima", "Cairo", "Oslo", "Mumbai"]
COUNTRIES = ["Germany", "Nigeria", "Canada", "Japan", "Peru", "Egypt", "Norway", "India"]
COLORS = ["red", "green", "blue", "black", "white", "amber"]
STATUSES = ["active", "pending", "archived", "draft"]
WORDS = ("lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod tempor incididunt ut "
         "labore et dolore magna aliqua").split()
PERSON_TABLES = {"users", "user", "customers", "customer", "employees", "employee", "people", "persons",
                 "person", "authors", "author", "members", "member", "contacts", "contact", "students",
                 "student", "teachers", "patients", "clients", "accounts"}
SEED_EPOCH = dt.datetime(2024, 1, 1)          # fixed, so the same --seed always gives the same file


def _sentence(rng: random.Random) -> str:
    return " ".join(rng.choice(WORDS) for _ in range(rng.randint(5, 10))).capitalize() + "."


def fake_value(t: Table, c: Column, i: int, rng: random.Random, unique: bool) -> Any:
    """A plausible value for column `c` of row number `i`, guessed from its type and name."""
    n, base = c.name.lower(), c.type.base
    if c.enum:
        return rng.choice(c.enum)
    if base in ("string", "text"):
        limit = c.type.key[1] if base == "string" else 100_000
        first, last = rng.choice(FIRST), rng.choice(LAST)
        stamped = True                       # does the value already contain the row number (so it is unique)?
        if "email" in n:
            v = f"{first}.{last}{i}@example.com".lower()
        elif n in ("username", "user_name", "login", "handle"):
            v = f"{first}{i}".lower()
        elif n == "slug":
            v = f"item-{i}"
        elif ("first" in n and "name" in n) or n in ("given_name", "forename"):
            v, stamped = first, False
        elif ("last" in n and "name" in n) or n in ("surname", "family_name"):
            v, stamped = last, False
        elif n in ("full_name", "fullname") or (n == "name" and t.name.lower() in PERSON_TABLES):
            v, stamped = f"{first} {last}", False
        elif n.endswith("name") or n in ("title", "subject", "label", "headline"):
            v = f"{rng.choice(ADJECTIVES)} {rng.choice(NOUNS)} {i}"
        elif "phone" in n or n in ("mobile", "tel", "fax"):
            v, stamped = f"+1-555-{rng.randint(100, 999)}-{rng.randint(1000, 9999)}", False
        elif "url" in n or "website" in n or n in ("link", "homepage"):
            v = f"https://example.com/{t.name}/{i}"
        elif "city" in n:
            v, stamped = rng.choice(CITIES), False
        elif "country" in n:
            v, stamped = rng.choice(COUNTRIES), False
        elif "address" in n or "street" in n:
            v, stamped = f"{rng.randint(1, 999)} {rng.choice(LAST)} Street", False
        elif "zip" in n or "postal" in n:
            v, stamped = str(rng.randint(10000, 99999)), False
        elif n in ("description", "body", "content", "bio", "summary", "notes", "note", "comment", "message"):
            v, stamped = " ".join(_sentence(rng) for _ in range(rng.randint(1, 3))), False
        elif n in ("status", "state", "type", "kind", "category", "role"):
            v, stamped = rng.choice(STATUSES), False
        elif "sku" in n or n.endswith("code"):
            v = f"{'SKU' if 'sku' in n else n[:3].upper()}-{i:05d}"
        elif "color" in n or "colour" in n:
            v, stamped = rng.choice(COLORS), False
        else:
            v = f"{c.name}_{i}"
        if unique and not stamped:
            v = f"{v}-{i}"
        if len(v) > limit:
            tail = f"-{i}" if unique else ""
            v = v[: limit - len(tail)] + tail
        return v
    if base in INT_TYPES:
        if n == "age":
            return rng.randint(18, 80)
        if any(k in n for k in ("rating", "score", "stars")):
            return rng.randint(1, 5)
        if any(k in n for k in ("qty", "quantity", "count", "stock")):
            return rng.randint(1, 50)
        if n == "year":
            return rng.randint(1990, 2025)
        return rng.randint(1, 100 if base == "smallint" else 1000)
    if base == "decimal":
        p, s = c.type.precision
        hi = min(10 ** (p - s) - 1, 1000) if p > s else 0
        return Decimal(f"{rng.uniform(1, hi) if hi >= 1 else rng.uniform(0, 0.99):.{s}f}")
    if base in ("float", "double"):
        return round(rng.uniform(0, 1000), 3)
    if base == "bool":
        return rng.random() < 0.5
    if base in ("datetime", "timestamptz"):
        return SEED_EPOCH + dt.timedelta(seconds=rng.randint(0, 2 * 365 * 86400))
    if base == "date":
        return (SEED_EPOCH + dt.timedelta(days=rng.randint(0, 2 * 365))).date()
    if base == "time":
        return dt.time(rng.randint(0, 23), rng.randint(0, 59), rng.randint(0, 59))
    if base == "uuid":
        return str(uuid.UUID(int=rng.getrandbits(128), version=4))
    if base == "json":
        return json.dumps({"n": i})
    if base == "blob":
        return bytes(rng.getrandbits(8) for _ in range(8))
    return None


def make_rows(t: Table, n: int, data: Dict[str, List[dict]], rng: random.Random,
              null_rate: float) -> List[dict]:
    """Generate up to n rows for table t. Foreign keys pick real parent rows from `data`; unique
    constraints (including composite ones and the primary key) are honoured by retrying."""
    uniq: List[Tuple[Tuple[str, ...], set]] = [(tuple(ix.columns), set()) for ix in t.indexes if ix.unique]
    if t.pk:
        uniq.append((tuple(t.pk), set()))
    single_unique = {cols[0] for cols, _ in uniq if len(cols) == 1}
    rows: List[dict] = []
    for i in range(1, n + 1):
        row: Optional[dict] = None
        for _ in range(50):
            cand: Dict[str, Any] = {}
            feasible = True
            for fk in t.fks:
                parents = rows if fk.ref_table == t.name else data.get(fk.ref_table, [])
                nullable = all(t.columns[c].nullable for c in fk.columns)
                if not parents or (nullable and rng.random() < null_rate):
                    if not nullable:
                        feasible = False
                        break
                    cand.update({c: None for c in fk.columns})
                else:
                    parent = rng.choice(parents)
                    cand.update({c: parent[rc] for c, rc in zip(fk.columns, fk.ref_columns or [])})
            if not feasible:
                warn(f"{t.name}: no parent rows available for a NOT NULL foreign key; table skipped")
                return rows
            for c in t.columns.values():
                if c.name in cand:
                    continue
                if c.auto or (t.pk == [c.name] and c.type.base in INT_TYPES):
                    cand[c.name] = i
                elif c.nullable and c.name not in single_unique and rng.random() < null_rate:
                    cand[c.name] = None
                else:
                    cand[c.name] = fake_value(t, c, i, rng, c.name in single_unique)
            keys = [tuple(cand[x] for x in cols) for cols, _ in uniq]
            if any(None not in k and k in seen for k, (_, seen) in zip(keys, uniq)):
                continue
            for k, (_, seen) in zip(keys, uniq):
                if None not in k:
                    seen.add(k)
            row = cand
            break
        if row is None:
            warn(f"{t.name}: could only generate {len(rows)} unique rows (asked for {n})")
            break
        rows.append(row)
    return rows


def _seed_columns(t: Table) -> List[str]:
    """Columns that get explicit values. Columns that have a DB default are left to that default,
    unless they are keys or enums (those need controlled values)."""
    fk_cols = {c for fk in t.fks for c in fk.columns}
    return [c.name for c in t.columns.values()
            if c.auto or c.name in t.pk or c.name in fk_cols or c.default is MISSING or c.enum]


def gen_seed(schema: Schema, d: Dialect, *, rows: int = 10, seed: int = 42, null_rate: float = 0.1,
             batch: int = 100, transaction: bool = True) -> str:
    rng = random.Random(seed)
    ns = schema.namespace
    data: Dict[str, List[dict]] = {}
    stmts: List[str] = []
    for t in ordered_tables(schema.tables):
        n = t.seed_rows if t.seed_rows is not None else rows
        rs = make_rows(t, n, data, rng, null_rate) if n > 0 else []
        data[t.name] = rs
        if not rs:
            continue
        for c in t.columns.values():
            if c.type.base == "raw" and not c.nullable and c.default is MISSING and not c.auto:
                warn(f"{t.name}.{c.name}: cannot invent values for type {c.type.raw!r}; "
                     f"the INSERT will fail unless you add a default or make it nullable")
        cols = _seed_columns(t)
        qt = d.qn(t.name, ns)
        identity = any(c.auto for c in t.columns.values())
        block = [f"-- {t.name}: {len(rs)} rows"]
        if identity:
            block += d.before_explicit_ids(t, ns)
        for i in range(0, len(rs), batch):
            values = ",\n".join("    (" + ", ".join(d.literal(r[c]) for c in cols) + ")"
                                for r in rs[i:i + batch])
            block.append(f"INSERT INTO {qt} ({d.qcols(cols)}) VALUES\n{values};")
        if identity:
            block += d.after_explicit_ids(t, ns)
        stmts.append("\n".join(block))
    return "\n\n".join(wrap_tx(d, stmts, ddl=False, transaction=transaction))


# ============================================================================
# 8. CSV importer (type inference + batched INSERTs)
# ============================================================================
TRUE_WORDS = {"true", "t", "yes", "y"}
FALSE_WORDS = {"false", "f", "no", "n"}
BOOL_WORDS = TRUE_WORDS | FALSE_WORDS
INT_RE = re.compile(r"^[+-]?(0|[1-9]\d*)$")                 # leading zeros ("02134") stay text
DEC_RE = re.compile(r"^[+-]?(0|[1-9]\d*)?\.(\d+)$")
FLOAT_RE = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)[eE][+-]?\d+$")
DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
TS_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(\.\d{1,6})?)?\s*(Z|[+-]\d{2}:?\d{2})?$")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def _is_date(s: str) -> bool:
    m = DATE_RE.match(s)
    try:
        return bool(m) and bool(dt.date(*[int(x) for x in m.groups()]))
    except ValueError:
        return False


def _is_ts(s: str) -> bool:
    m = TS_RE.match(s)
    if not m:
        return False
    y, mo, da, h, mi, sec = (int(x or 0) for x in m.groups()[:6])
    try:
        dt.datetime(y, mo, da, h, mi, sec)
        return True
    except ValueError:
        return False


def infer_type(values: Sequence[str]) -> str:
    """Pick the narrowest portable type that every non-empty value fits."""
    v = [x.strip() for x in values]
    if not v:
        return "string(255)"
    if all(x.lower() in BOOL_WORDS for x in v):
        return "bool"
    if all(INT_RE.match(x) for x in v):
        biggest = max(abs(int(x)) for x in v)
        return "int" if biggest < 2 ** 31 else ("bigint" if biggest < 2 ** 63 else "string(255)")
    if all(INT_RE.match(x) or DEC_RE.match(x) for x in v):
        scale = max(len(x.split(".")[1]) for x in v if "." in x)
        digits = max(len(x.lstrip("+-").split(".")[0]) for x in v)
        prec = 18 if digits + scale <= 18 else 38
        return f"decimal({prec},{scale})" if digits + scale <= 38 else "double"
    if all(INT_RE.match(x) or DEC_RE.match(x) or FLOAT_RE.match(x) for x in v):
        return "double"
    if all(_is_date(x) for x in v):
        return "date"
    if all(_is_ts(x) for x in v):
        return "timestamptz" if any(TS_RE.match(x).group(8) for x in v) else "datetime"
    if all(UUID_RE.match(x) for x in v):
        return "uuid"
    return "string(255)" if max(len(x) for x in values) <= 255 else "text"


def norm_datetime(s: str, d: Dialect) -> str:
    """ISO-ish timestamp -> a literal the target database accepts (offsets are folded to UTC where needed)."""
    y, mo, da, h, mi, sec, frac, tz = TS_RE.match(s).groups()
    t = dt.datetime(int(y), int(mo), int(da), int(h), int(mi), int(sec or 0))
    tz_txt = ""
    if tz:
        sign = -1 if tz.startswith("-") else 1
        digits = tz[1:].replace(":", "")
        off = dt.timedelta(0) if tz == "Z" else sign * dt.timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
        if d.name in ("mysql", "sqlite"):
            t = t - off                                        # these store naive UTC
        else:
            total = int(off.total_seconds())
            tz_txt = f"{'-' if total < 0 else '+'}{abs(total) // 3600:02d}:{abs(total) % 3600 // 60:02d}"
    return f"{t.year:04d}-{t.month:02d}-{t.day:02d} {t:%H:%M:%S}{frac or ''}{tz_txt}"


def csv_literal(raw: str, t: SqlType, d: Dialect, nulls: set) -> str:
    if raw in nulls:
        return "NULL"
    if t.base == "bool":
        return d.bool_lit(raw.strip().lower() in TRUE_WORDS)
    if t.base in INT_TYPES:
        return str(int(raw))
    if t.base == "decimal":
        return str(Decimal(raw.strip()))
    if t.base == "double":
        return repr(float(raw))
    if t.base == "date":
        return d.str_lit(raw.strip())
    if t.base in ("datetime", "timestamptz"):
        return d.str_lit(norm_datetime(raw.strip(), d))
    return d.str_lit(raw)


def snake(s: str, i: int) -> str:
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", s.strip())
    s = re.sub(r"[^\w]+", "_", s).strip("_").lower()
    if not s:
        return f"col_{i}"
    return "c_" + s if s[0].isdigit() else s


def gen_csv(path: str, d: Dialect, *, table: Optional[str] = None, create: bool = False,
            pk: Optional[str] = None, batch: int = 500, delimiter: str = ",", encoding: str = "utf-8-sig",
            null_values: Sequence[str] = ("", "NULL", "null"), transaction: bool = True) -> str:
    try:
        with open(path, newline="", encoding=encoding) as fh:
            rows = list(csv.reader(fh, delimiter=delimiter))
    except OSError as e:
        raise SpecError(f"cannot read {path}: {e.strerror}")
    except UnicodeDecodeError:
        raise SpecError(f"{path}: not valid {encoding}; try --encoding latin-1")
    except csv.Error as e:
        raise SpecError(f"{path}: {e}")
    if not rows:
        raise SpecError(f"{path}: file is empty")
    header, body = rows[0], []
    for lineno, r in enumerate(rows[1:], 2):
        if not r:
            continue
        if len(r) > len(header):
            raise SpecError(f"{path}: line {lineno} has {len(r)} fields but the header has {len(header)}")
        body.append(r + [""] * (len(header) - len(r)))

    nulls = set(null_values)
    names: List[str] = []
    for i, h in enumerate(header, 1):
        base, n, k = snake(h, i), snake(h, i), 2
        while n in names:
            n, k = f"{base}_{k}", k + 1
        names.append(n)
    table = table or snake(os.path.splitext(os.path.basename(path))[0], 0)
    columns = list(zip(*body)) if body else [() for _ in names]

    cols: Dict[str, Column] = {}
    for name, vals in zip(names, columns):
        present = [x for x in vals if x not in nulls]
        cols[name] = Column(name, parse_type(infer_type(present)), nullable=len(present) < len(vals))
    pkcol = None
    if pk:
        pkcol = pk if pk in cols else snake(pk, 0)
        if pkcol not in cols:
            raise SpecError(f"--pk {pk!r} is not a column of {path} (columns: {', '.join(names)})")
        if cols[pkcol].nullable:
            raise SpecError(f"--pk column {pkcol!r} contains empty values")
    tbl = Table(table, cols, [pkcol] if pkcol else [], [], [], {}, pk_name=ident("pk", table))

    out: List[str] = []
    if create:
        out.append("\n".join(d.create_table(tbl)))
    qt = d.qn(table)
    inserts = []
    for i in range(0, len(body), batch):
        values = ",\n".join(
            "    (" + ", ".join(csv_literal(v, cols[n].type, d, nulls) for n, v in zip(names, r)) + ")"
            for r in body[i:i + batch])
        inserts.append(f"INSERT INTO {qt} ({d.qcols(names)}) VALUES\n{values};")
    out += wrap_tx(d, inserts, ddl=False, transaction=transaction) if inserts else []
    return "\n\n".join(out)


# ============================================================================
# 9. Migration generator (schema diff)
# ============================================================================
@dataclass
class TableDiff:
    old: Table
    new: Table
    renamed_cols: List[Tuple[str, str]]          # (old name, new name)
    added: List[Column]
    dropped: List[Column]
    altered: List[Tuple[Column, Column]]         # (old, new)
    idx_drop: List[Index]
    idx_add: List[Index]
    fk_drop: List[ForeignKey]
    fk_add: List[ForeignKey]
    ck_drop: List[Tuple[str, str]]               # (constraint name, expression)
    ck_add: List[Tuple[str, str]]
    pk_changed: bool

    def sqlite_needs_rebuild(self) -> bool:
        """SQLite can only ADD a plain column; every other structural change means rebuilding the table."""
        if (self.altered or self.dropped or self.pk_changed or self.fk_drop or self.fk_add
                or self.ck_drop or self.ck_add):
            return True
        for c in self.added:
            non_constant_default = isinstance(c.default, str) and c.default.startswith("=")
            if c.auto or c.name in self.new.pk or non_constant_default or (not c.nullable and c.default is MISSING):
                return True
        return False


Renames = Tuple[Dict[str, str], Dict[str, Dict[str, str]]]    # ({new table: old table}, {new table: {new col: old col}})


def find_renames(old: Schema, new: Schema) -> Renames:
    """Renames are declared in the new spec with "renamed_from"; without a hint a rename looks like drop + add."""
    tmap = {t.name: t.renamed_from for t in new.tables.values()
            if t.renamed_from and t.renamed_from in old.tables and t.name not in old.tables}
    cmap: Dict[str, Dict[str, str]] = {}
    for t in new.tables.values():
        ot = old.tables.get(tmap.get(t.name, t.name))
        if ot is None:
            continue
        m = {c.name: c.renamed_from for c in t.columns.values()
             if c.renamed_from and c.renamed_from in ot.columns and c.name not in ot.columns}
        if m:
            cmap[t.name] = m
    return tmap, cmap


def invert_renames(r: Renames) -> Renames:
    """The same renames seen from the other direction (used for the --down script)."""
    tmap, cmap = r
    return ({o: n for n, o in tmap.items()},
            {tmap.get(nt, nt): {o: n for n, o in m.items()} for nt, m in cmap.items()})


def gen_diff(old: Schema, new: Schema, d: Dialect, renames: Optional[Renames] = None, *,
             skip_destructive: bool = False) -> str:
    ns = new.namespace
    tmap, cmap = renames if renames is not None else find_renames(old, new)
    t_new = {o: n for n, o in tmap.items()}                                   # old table name -> new name
    cinv = {n: {o: nc for nc, o in m.items()} for n, m in cmap.items()}       # new table -> {old col: new col}

    def new_col(old_table: str, col: str) -> str:
        return cinv.get(t_new.get(old_table, old_table), {}).get(col, col)

    def old_col(new_table: str, col: str) -> str:
        return cmap.get(new_table, {}).get(col, col)

    def norm(e: str) -> str:
        return re.sub(r"\s+", " ", e.strip())

    def table_diff(ot: Table, nt: Table) -> TableDiff:
        inv = cinv.get(nt.name, {})
        added = [c for c in nt.columns.values() if old_col(nt.name, c.name) not in ot.columns]
        dropped = [c for c in ot.columns.values() if inv.get(c.name, c.name) not in nt.columns]
        altered = []
        for nc in nt.columns.values():
            oc = ot.columns.get(old_col(nt.name, nc.name))
            if oc is not None and (oc.type.key != nc.type.key or oc.nullable != nc.nullable
                                   or oc.auto != nc.auto or d.default_sql(oc) != d.default_sql(nc)):
                altered.append((oc, nc))

        # Indexes / keys are compared by what they do (columns, uniqueness, targets), not by name,
        # with the old side translated through the declared renames.
        def ix_old(ix: Index) -> tuple:
            return tuple(new_col(ot.name, c) for c in ix.columns), ix.unique

        def ix_new(ix: Index) -> tuple:
            return tuple(ix.columns), ix.unique

        def fk_old(fk: ForeignKey) -> tuple:
            return (tuple(new_col(ot.name, c) for c in fk.columns), t_new.get(fk.ref_table, fk.ref_table),
                    tuple(new_col(fk.ref_table, c) for c in fk.ref_columns or []), fk.on_delete, fk.on_update)

        def fk_new(fk: ForeignKey) -> tuple:
            return (tuple(fk.columns), fk.ref_table, tuple(fk.ref_columns or []), fk.on_delete, fk.on_update)

        o_ix = {ix_old(ix): ix for ix in ot.indexes}
        n_ix = {ix_new(ix): ix for ix in nt.indexes}
        o_fk = {fk_old(fk): fk for fk in ot.fks}
        n_fk = {fk_new(fk): fk for fk in nt.fks}
        o_ck = {norm(e): (n, e) for n, e in d.checks(ot).items()}
        n_ck = {norm(e): (n, e) for n, e in d.checks(nt).items()}
        return TableDiff(
            ot, nt, [(o, n) for n, o in cmap.get(nt.name, {}).items()], added, dropped, altered,
            [ix for s, ix in o_ix.items() if s not in n_ix], [ix for s, ix in n_ix.items() if s not in o_ix],
            [fk for s, fk in o_fk.items() if s not in n_fk], [fk for s, fk in n_fk.items() if s not in o_fk],
            [v for k, v in o_ck.items() if k not in n_ck], [v for k, v in n_ck.items() if k not in o_ck],
            [new_col(ot.name, c) for c in ot.pk] != nt.pk)

    pairs: List[Tuple[Table, Table]] = []
    created: Dict[str, Table] = {}
    for nt in new.tables.values():
        ot = old.tables.get(tmap.get(nt.name, nt.name))
        if ot is None:
            created[nt.name] = nt
        else:
            pairs.append((ot, nt))
    kept = {ot.name for ot, _ in pairs}
    dropped_tables = {n: t for n, t in old.tables.items() if n not in kept}
    diffs = [table_diff(ot, nt) for ot, nt in pairs]
    rebuild = {td.new.name for td in diffs if d.name == "sqlite" and td.sqlite_needs_rebuild()}

    S: List[str] = []
    risky: List[str] = []

    def destructive(desc: str, stmts: List[str]) -> None:
        risky.append(desc)
        if skip_destructive:
            commented = "\n".join("-- " + line for s in stmts for line in s.splitlines())
            S.append(f"-- SKIPPED (destructive): {desc}\n{commented}")
        else:
            S.append(f"-- DESTRUCTIVE: {desc}\n" + "\n".join(stmts))

    # 1. remove constraints that are gone or changed (tables still have their old names here). Indexes are
    #    dropped later, after their replacements exist (MySQL refuses to drop an index a foreign key still
    #    needs) - except where a new index reuses the name of an old one.
    reused = {ix.name for td in diffs for ix in td.idx_add}
    for td in diffs:
        if td.new.name in rebuild:
            continue
        S += [d.drop_fk(td.old, fk, ns) for fk in td.fk_drop]
        S += [d.drop_check(td.old, name, ns) for name, _ in td.ck_drop]
        S += [d.drop_index(td.old, ix, ns) for ix in td.idx_drop if ix.name in reused]
        if td.pk_changed and td.old.pk:
            S.append(d.drop_pk(td.old, ns))
    # 2. renames: tables first, then columns
    S += [d.rename_table(td.old.name, td.new.name, ns) for td in diffs if td.old.name != td.new.name]
    for td in diffs:
        if td.new.name not in rebuild:
            S += [d.rename_column(td.new, o, n, ns) for o, n in td.renamed_cols]
    # 3. new tables, parents first
    steps, deferred = plan_creation(created, [td.new.name for td in diffs], d)
    S += ["\n".join(d.create_table(t, ns, fks=inline)) for t, inline in steps]
    # 4. column changes
    for td in diffs:
        nt = td.new
        if nt.name in rebuild:                                        # only reachable for SQLite
            target = nt
            if td.dropped:
                gone = ", ".join(f"{nt.name}.{c.name}" for c in td.dropped)
                risky.append(f"drop column {gone} (table rebuild)")
                if skip_destructive:      # keep the columns the new spec no longer lists
                    target = dataclasses.replace(nt, columns={**nt.columns, **{c.name: c for c in td.dropped}})
                    S.append(f"-- SKIPPED (destructive): drop column {gone}; the column(s) stay in the rebuilt table")
                else:
                    S.append(f"-- DESTRUCTIVE: drop column {gone} (SQLite rebuilds the table to do this)")
            copy = [(c.name, old_col(nt.name, c.name)) for c in target.columns.values()
                    if old_col(nt.name, c.name) in td.old.columns]
            S.append("\n".join(d.rebuild_table(target, copy)))
            continue
        for c in td.added:
            if not c.nullable and c.default is MISSING and not c.auto:
                warn(f"{nt.name}.{c.name} is NOT NULL without a default: ADD COLUMN fails if the table has rows")
            S.append(d.add_column(nt, c, ns))
        for o, n in td.altered:
            if o.type.key != n.type.key:
                S.append(f"-- REVIEW: {nt.name}.{n.name} changes type ({o.type.raw} -> {n.type.raw}); "
                         f"existing values must convert cleanly.")
            S += d.alter_column(td.old, o, nt, n, ns)
        for c in td.dropped:
            destructive(f"drop column {nt.name}.{c.name}", d.drop_column(nt, c, ns, old_table=td.old.name))
    # 5. new keys, checks, indexes and foreign keys
    for td in diffs:
        nt = td.new
        if nt.name in rebuild:
            continue
        if td.pk_changed and nt.pk:
            S.append(d.add_pk(nt, ns))
        S += [d.add_check(nt, name, expr, ns) for name, expr in td.ck_add]
        S += [d.create_index(nt, ix, ns) for ix in td.idx_add]
        S += [d.drop_index(nt, ix, ns) for ix in td.idx_drop if ix.name not in reused]
        S += [d.add_fk(nt, fk, ns) for fk in td.fk_add]
    S += [d.add_fk(t, fk, ns) for t, fk in deferred]
    # 6. tables that no longer exist, children first
    for t in reversed(ordered_tables(dropped_tables)):
        destructive(f"drop table {t.name}", [d.drop_table(t.name, ns, if_exists=False)])

    if not S:
        return "-- No schema changes.\n"
    if risky:
        what = "commented out" if skip_destructive else "included; review before running"
        warn(f"{len(risky)} destructive change(s) {what}: " + "; ".join(risky))
    body = wrap_tx(d, S + (["PRAGMA foreign_key_check;"] if rebuild else []), ddl=True)
    if rebuild:       # SQLite: this pragma cannot be changed inside a transaction
        body = ["PRAGMA foreign_keys = OFF;"] + body + ["PRAGMA foreign_keys = ON;"]
    return "\n\n".join(body)


# ============================================================================
# 10. Command-line interface
# ============================================================================
EXAMPLE_SPEC = """{
  "tables": {
    "users": {
      "comment": "Application users",
      "columns": {
        "id":         {"type": "bigint", "pk": true, "auto": true},
        "email":      {"type": "string(255)", "nullable": false, "unique": true},
        "full_name":  {"type": "string(120)", "nullable": false},
        "role":       {"type": "string(20)", "nullable": false, "default": "member",
                       "enum": ["admin", "member", "guest"]},
        "is_active":  {"type": "bool", "nullable": false, "default": true},
        "created_at": {"type": "timestamptz", "nullable": false, "default": "=now"}
      }
    },
    "categories": {
      "columns": {
        "id":        {"type": "int", "pk": true, "auto": true},
        "name":      {"type": "string(80)", "nullable": false, "unique": true},
        "parent_id": {"type": "int", "references": "categories.id", "on_delete": "set null"}
      }
    },
    "products": {
      "columns": {
        "id":          {"type": "bigint", "pk": true, "auto": true},
        "sku":         {"type": "string(40)", "nullable": false, "unique": true},
        "name":        {"type": "string(200)", "nullable": false},
        "description": {"type": "text"},
        "price":       {"type": "decimal(10,2)", "nullable": false, "check": "price >= 0"},
        "stock":       {"type": "int", "nullable": false, "default": 0},
        "category_id": {"type": "int", "references": "categories.id", "on_delete": "set null"},
        "created_at":  {"type": "timestamptz", "nullable": false, "default": "=now"},
        "updated_at":  {"type": "timestamptz", "nullable": false, "default": "=now"}
      },
      "indexes": [{"columns": ["category_id", "price"]}]
    },
    "orders": {
      "columns": {
        "id":        {"type": "bigint", "pk": true, "auto": true},
        "user_id":   {"type": "bigint", "nullable": false, "references": "users.id", "on_delete": "cascade"},
        "status":    {"type": "string(20)", "nullable": false, "default": "pending",
                      "enum": ["pending", "paid", "shipped", "cancelled"]},
        "total":     {"type": "decimal(12,2)", "nullable": false, "default": 0},
        "placed_at": {"type": "timestamptz", "nullable": false, "default": "=now"}
      }
    },
    "order_items": {
      "comment": "Composite primary key: one row per product in an order",
      "columns": {
        "order_id":   {"type": "bigint", "pk": true, "references": "orders.id", "on_delete": "cascade"},
        "product_id": {"type": "bigint", "pk": true, "references": "products.id", "on_delete": "restrict"},
        "quantity":   {"type": "int", "nullable": false, "default": 1, "check": "quantity > 0"},
        "unit_price": {"type": "decimal(10,2)", "nullable": false}
      }
    }
  }
}
"""


def header(src: str, d: Dialect, what: str, ddl: bool = False) -> str:
    # No timestamp on purpose: identical input gives byte-identical output, so generated files diff cleanly in git.
    note = ("-- Note: MySQL commits every DDL statement implicitly, so this script is not atomic: if it stops\n"
            "-- half-way, fix the cause and re-run only the statements that did not complete.\n"
            if ddl and d.name == "mysql" else "")
    return (f"-- {what} | sqlgen {__version__} | dialect: {d.name} | source: {src}\n"
            f"-- Generated file: change the source and regenerate instead of editing by hand.\n{note}\n")


def emit(text: str, out: Optional[str]) -> None:
    if not text.endswith("\n"):
        text += "\n"
    if out:
        os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
        with open(out, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        print(f"wrote {out}", file=sys.stderr)
    else:
        sys.stdout.write(text)


def load_schema(path: str, d: Dialect, fk_indexes: bool = True, quiet: bool = False) -> Schema:
    schema = parse_schema(load_spec(path), fk_indexes)
    adapt(schema, d, quiet)
    return schema


def _batch(d: Dialect, n: int) -> int:
    if d.name == "mssql" and n > 1000:
        warn("SQL Server allows at most 1000 rows per INSERT ... VALUES; using --batch 1000")
        return 1000
    return max(1, n)


def cmd_init(a: argparse.Namespace) -> None:
    emit(EXAMPLE_SPEC, a.out)


def cmd_ddl(a: argparse.Namespace) -> None:
    d = get_dialect(a.dialect)
    s = load_schema(a.spec, d, not a.no_fk_indexes)
    emit(header(os.path.basename(a.spec), d, "DDL", ddl=not a.no_transaction)
         + gen_ddl(s, d, drop=a.drop, if_not_exists=a.if_not_exists, transaction=not a.no_transaction), a.out)


def cmd_crud(a: argparse.Namespace) -> None:
    d = get_dialect(a.dialect)
    s = load_schema(a.spec, d, not a.no_fk_indexes)
    emit(header(os.path.basename(a.spec), d, "CRUD templates") + gen_crud(s, d, a.params), a.out)


def cmd_seed(a: argparse.Namespace) -> None:
    d = get_dialect(a.dialect)
    s = load_schema(a.spec, d, not a.no_fk_indexes)
    body = gen_seed(s, d, rows=a.rows, seed=a.seed, null_rate=a.null_rate, batch=_batch(d, a.batch),
                    transaction=not a.no_transaction)
    emit(header(os.path.basename(a.spec), d, f"Seed data (seed={a.seed})") + body, a.out)


def cmd_csv(a: argparse.Namespace) -> None:
    d = get_dialect(a.dialect)
    body = gen_csv(a.file, d, table=a.table, create=a.create, pk=a.pk, batch=_batch(d, a.batch),
                   delimiter=a.delimiter, encoding=a.encoding, null_values=a.null_values,
                   transaction=not a.no_transaction)
    emit(header(os.path.basename(a.file), d, "CSV import") + body, a.out)


def cmd_diff(a: argparse.Namespace) -> None:
    d = get_dialect(a.dialect)
    old = load_schema(a.old, d, not a.no_fk_indexes, quiet=True)
    new = load_schema(a.new, d, not a.no_fk_indexes)
    renames, label = find_renames(old, new), "up"
    if a.down:
        old, new, renames, label = new, old, invert_renames(renames), "down (rollback)"
    body = gen_diff(old, new, d, renames, skip_destructive=a.skip_destructive)
    src = f"{os.path.basename(a.old)} -> {os.path.basename(a.new)}"
    emit(header(src, d, f"Migration {label}", ddl=True) + body, a.out)


def cmd_build(a: argparse.Namespace) -> None:
    d = get_dialect(a.dialect)
    s = load_schema(a.spec, d, not a.no_fk_indexes)
    src = os.path.basename(a.spec)
    files = [("01_schema.sql", "DDL", gen_ddl(s, d, if_not_exists=a.if_not_exists)),
             ("03_crud.sql", "CRUD templates", gen_crud(s, d, a.params)),
             ("99_drop.sql", "DROP script", gen_drop(s, d))]
    if a.rows > 0:
        files.insert(1, ("02_seed.sql", f"Seed data (seed={a.seed})",
                         gen_seed(s, d, rows=a.rows, seed=a.seed, null_rate=a.null_rate)))
    for name, what, body in files:
        emit(header(src, d, what) + body, os.path.join(a.out, name))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="sqlgen", formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Generate ready-to-run SQL scripts from a schema spec or a CSV file.",
        epilog="examples:\n"
               "  sqlgen init -o schema.json\n"
               "  sqlgen ddl schema.json -d postgres -o schema.sql\n"
               "  sqlgen seed schema.json -d sqlite -n 50 | sqlite3 app.db\n"
               "  sqlgen csv customers.csv --create --pk id -d mysql | mysql mydb\n"
               "  git show HEAD:schema.json > /tmp/old.json && sqlgen diff /tmp/old.json schema.json -d postgres\n")
    p.add_argument("--version", action="version", version=f"sqlgen {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="command")

    def common(sp: argparse.ArgumentParser, out_help: str = "write to this file instead of stdout") -> None:
        sp.add_argument("-d", "--dialect", choices=DIALECTS, default="postgres", help="target database (default: postgres)")
        sp.add_argument("-o", "--out", help=out_help)

    def spec_cmd(name: str, help_: str, func: Callable[[argparse.Namespace], None],
                 out_help: str = "write to this file instead of stdout") -> argparse.ArgumentParser:
        sp = sub.add_parser(name, help=help_, description=help_)
        sp.add_argument("spec", help="schema spec (.json, or .yaml when PyYAML is installed)")
        common(sp, out_help)
        sp.add_argument("--no-fk-indexes", action="store_true", help="do not create an index for every foreign key")
        sp.set_defaults(func=func)
        return sp

    sp = sub.add_parser("init", help="write an example spec to start from", description="Write an example spec.")
    sp.add_argument("-o", "--out", help="write to this file instead of stdout")
    sp.set_defaults(func=cmd_init)

    sp = spec_cmd("ddl", "CREATE TABLE / INDEX / FOREIGN KEY statements", cmd_ddl)
    sp.add_argument("--drop", action="store_true", help="start with DROP TABLE for every table (destructive)")
    sp.add_argument("--if-not-exists", action="store_true", help="make the script safe to re-run")
    sp.add_argument("--no-transaction", action="store_true", help="do not wrap the script in a transaction")

    sp = spec_cmd("crud", "parameterised INSERT / SELECT / UPDATE / DELETE / upsert statements per table", cmd_crud)
    sp.add_argument("--params", choices=PARAM_STYLES, help="placeholder style (default depends on dialect: named, "
                                                           "or at for mssql)")

    sp = spec_cmd("seed", "deterministic, FK-consistent test data", cmd_seed)
    sp.add_argument("-n", "--rows", type=int, default=10, help="rows per table (default 10; a table can set seed_rows)")
    sp.add_argument("--seed", type=int, default=42, help="random seed: same seed, same output (default 42)")
    sp.add_argument("--null-rate", type=float, default=0.1, help="chance that a nullable column is NULL (default 0.1)")
    sp.add_argument("--batch", type=int, default=100, help="rows per INSERT statement (default 100)")
    sp.add_argument("--no-transaction", action="store_true", help="do not wrap the script in a transaction")

    sp = sub.add_parser("csv", help="CSV file -> CREATE TABLE + batched INSERTs", description="CSV file to SQL.")
    sp.add_argument("file", help="CSV file with a header row")
    common(sp)
    sp.add_argument("-t", "--table", help="table name (default: derived from the file name)")
    sp.add_argument("--create", action="store_true", help="also emit CREATE TABLE with inferred column types")
    sp.add_argument("--pk", help="column to declare as primary key")
    sp.add_argument("--batch", type=int, default=500, help="rows per INSERT statement (default 500)")
    sp.add_argument("--delimiter", default=",", help="field delimiter (default ,)")
    sp.add_argument("--encoding", default="utf-8-sig", help="file encoding (default utf-8-sig, which also reads plain UTF-8)")
    sp.add_argument("--null-values", nargs="*", default=["", "NULL", "null"], metavar="TEXT",
                    help='cell values that mean NULL (default: "" NULL null)')
    sp.add_argument("--no-transaction", action="store_true", help="do not wrap the INSERTs in a transaction")
    sp.set_defaults(func=cmd_csv)

    sp = sub.add_parser("diff", help="migration script between two spec versions",
                        description="Generate the ALTER/CREATE/DROP statements that turn OLD into NEW. "
                                    'Mark renames in NEW with "renamed_from"; otherwise they become drop + add.')
    sp.add_argument("old", help="previous spec")
    sp.add_argument("new", help="current spec")
    common(sp)
    sp.add_argument("--down", action="store_true", help="generate the rollback script (NEW -> OLD) instead")
    sp.add_argument("--skip-destructive", action="store_true", help="comment out DROP TABLE / DROP COLUMN")
    sp.add_argument("--no-fk-indexes", action="store_true", help="do not create an index for every foreign key")
    sp.set_defaults(func=cmd_diff)

    sp = spec_cmd("build", "write schema, seed, CRUD and drop scripts into a directory", cmd_build,
                  out_help="output directory (default: sql)")
    sp.set_defaults(out="sql")
    sp.add_argument("-n", "--rows", type=int, default=10, help="seed rows per table, 0 to skip seed data (default 10)")
    sp.add_argument("--seed", type=int, default=42)
    sp.add_argument("--null-rate", type=float, default=0.1)
    sp.add_argument("--params", choices=PARAM_STYLES, help="placeholder style for the CRUD file")
    sp.add_argument("--if-not-exists", action="store_true", help="make the schema script safe to re-run")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")        # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    try:
        args.func(args)
    except SpecError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except BrokenPipeError:                             # e.g. `sqlgen ddl ... | head`
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
