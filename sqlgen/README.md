# sqlgen

Generate ready-to-run SQL instead of writing it by hand. Describe your tables once in a small JSON (or YAML)
spec, then produce schema scripts, CRUD statements, test data and migrations for **PostgreSQL, MySQL, SQLite and
SQL Server**. It can also turn a CSV file into a `CREATE TABLE` plus `INSERT`s.

* One file (`sqlgen.py`), **no dependencies**, Python 3.8+ (developed and tested on 3.12).
* **Deterministic**: the same input always gives byte-identical output (no timestamps), so generated files diff
  cleanly in git and CI can check they are up to date.

```bash
python sqlgen.py init -o schema.json                      # start from an example spec
python sqlgen.py ddl   schema.json -d postgres            # CREATE TABLE / INDEX / FOREIGN KEY
python sqlgen.py crud  schema.json -d mysql               # INSERT / SELECT / UPDATE / DELETE / upsert / find-by
python sqlgen.py seed  schema.json -d sqlite -n 50        # 50 rows per table, foreign keys consistent
python sqlgen.py csv   customers.csv --create --pk id     # CSV -> CREATE TABLE + INSERTs (types inferred)
python sqlgen.py diff  old.json schema.json -d postgres   # migration; add --down for the rollback
python sqlgen.py build schema.json -d postgres -o sql/    # schema + seed + crud + drop files in one go
```

Output goes to stdout (pipe it into `psql`, `mysql`, `sqlite3`, ...) or to a file with `-o`.
`sqlgen <command> --help` lists every option.

## The spec

```json
{
  "tables": {
    "users": {
      "columns": {
        "id":         {"type": "bigint", "pk": true, "auto": true},
        "email":      {"type": "string(255)", "nullable": false, "unique": true},
        "role":       {"type": "string(20)", "default": "member", "enum": ["admin", "member", "guest"]},
        "created_at": {"type": "timestamptz", "nullable": false, "default": "=now"}
      }
    },
    "orders": {
      "columns": {
        "id":      {"type": "bigint", "pk": true, "auto": true},
        "user_id": {"type": "bigint", "nullable": false, "references": "users.id", "on_delete": "cascade"}
      }
    }
  }
}
```

`sqlgen init` writes a fuller example (self-reference, composite key, checks, composite index).

| Column key | Meaning |
|---|---|
| `type` | `int` `bigint` `smallint` `string(n)` `text` `bool` `decimal(p,s)` `float` `double` `date` `time` `datetime` `timestamptz` `uuid` `json` `blob`. Anything else is passed through verbatim (`geometry(Point,4326)`). A bare string is shorthand: `"name": "string(80)"`. |
| `pk`, `auto` | Primary key; auto-generated integer key (identity / AUTO_INCREMENT / AUTOINCREMENT). |
| `nullable` | Defaults to `true`; primary-key columns are always `NOT NULL`. |
| `default` | A literal (`"member"`, `0`, `true`, `null`), `"=now"`, `"=uuid"`, or `"=<raw SQL>"`. |
| `unique`, `index` | Single-column unique constraint / plain index. |
| `references` | `"table"`, `"table.column"`; with `on_delete` / `on_update`: `cascade`, `set null`, `set default`, `restrict`, `no action`. |
| `check`, `enum` | A CHECK expression; or a list of allowed values (becomes a CHECK). |
| `comment` | Column comment (PostgreSQL and MySQL). |
| `renamed_from` | Old name, so a migration emits a rename instead of drop + add. |

| Table key | Meaning |
|---|---|
| `columns` | Required. |
| `primary_key` | Composite key: `["order_id", "product_id"]` (or flag several columns with `pk`). |
| `indexes`, `unique` | `[{"columns": ["a", "b"], "unique": true, "name": "..."}]`; `unique` is shorthand for lists of columns. |
| `foreign_keys` | Composite keys: `{"columns": ["a", "b"], "references": "parent(x, y)", "on_delete": "cascade"}`. |
| `checks`, `comment`, `seed_rows`, `renamed_from` | Table-level CHECKs, comment, rows for `seed` (overrides `-n`), rename hint. |

Top level: `"schema": "app"` puts everything in a schema (PostgreSQL/SQL Server) or database (MySQL).
Typos are errors, not silently ignored; keys starting with `_` or `$` are treated as comments.

## What each command does

**`ddl`** orders tables parents-first (circular references become `ALTER TABLE ... ADD CONSTRAINT`), names every
constraint, and **adds an index for every foreign key** (PostgreSQL does not; `--no-fk-indexes` turns it off).
`--if-not-exists` makes the script re-runnable, `--drop` prepends `DROP TABLE`, scripts run in a transaction where
the database supports transactional DDL (not MySQL).

**`crud`** writes, per table: create (returning the new row/key), read one, paginated list, find-by for every
index, update, delete and upsert. Placeholders: `--params named|qmark|numeric|pyformat|at`. Columns such as
`created_at` are left to their database default and never overwritten; `updated_at` is set to "now" on update.
With a generated primary key the upsert is keyed on a unique column (email, sku, ...).

**`seed`** generates plausible values from column names and types (emails, names, prices, statuses, dates),
picks real parent rows for foreign keys, respects unique and composite keys, and fills enum columns from their
lists. `--seed N` reproduces a data set exactly; `--null-rate` controls NULLs. Explicit ids are inserted, and
the identity sequence is re-synced afterwards (PostgreSQL `setval`, SQL Server `IDENTITY_INSERT`).

**`csv`** infers `int`/`bigint`, `decimal`, `double`, `bool`, `date`, `datetime`/`timestamptz`, `uuid`, string or
text per column. Values with leading zeros ("02134") stay text. Empty cells and `NULL` become NULL
(`--null-values` to change). Quotes, newlines, backslashes and Unicode are escaped per dialect. Rows are batched
(`--batch`, SQL Server is capped at 1000).

**`diff`** compares two spec versions and writes the migration, with a safe statement order. Keep the previous
spec in git:

```bash
git show HEAD:schema.json > /tmp/old.json
python sqlgen.py diff /tmp/old.json schema.json -d postgres -o migrations/0042_up.sql
python sqlgen.py diff /tmp/old.json schema.json -d postgres --down -o migrations/0042_down.sql
```

Handles new/dropped/renamed tables and columns, type / nullability / default changes, indexes, foreign keys,
CHECKs and primary keys. Data-losing statements (`DROP TABLE`, `DROP COLUMN`) are marked `-- DESTRUCTIVE:` and
reported on stderr; `--skip-destructive` comments them out. Mark renames with `renamed_from`, otherwise a rename
looks like drop + add. SQLite cannot alter most things, so those tables are rebuilt (create new, copy data,
swap, re-index).

**`build`** writes `01_schema.sql`, `02_seed.sql`, `03_crud.sql` and `99_drop.sql` into a directory. A handy CI
check that generated files are current: run `build`, then `git diff --exit-code sql/`.

## Type mapping

| spec | PostgreSQL | MySQL | SQLite | SQL Server |
|---|---|---|---|---|
| `bigint` auto | `BIGINT ... GENERATED BY DEFAULT AS IDENTITY` | `BIGINT AUTO_INCREMENT` | `INTEGER PRIMARY KEY AUTOINCREMENT` | `BIGINT IDENTITY(1,1)` |
| `string(n)` | `VARCHAR(n)` | `VARCHAR(n)` | `TEXT` | `NVARCHAR(n)` |
| `float` / `double` | `REAL` / `DOUBLE PRECISION` | `FLOAT` / `DOUBLE` | `REAL` | `REAL` / `FLOAT` |
| `bool` | `BOOLEAN` | `TINYINT(1)` | `INTEGER` | `BIT` |
| `decimal(p,s)` | `NUMERIC(p,s)` | `DECIMAL(p,s)` | `NUMERIC` | `DECIMAL(p,s)` |
| `datetime` / `timestamptz` | `TIMESTAMP` / `TIMESTAMPTZ` | `DATETIME` | `TEXT` | `DATETIME2` / `DATETIMEOFFSET` |
| `uuid` | `UUID` | `CHAR(36)` | `TEXT` | `UNIQUEIDENTIFIER` |
| `json` | `JSONB` | `JSON` | `TEXT` | `NVARCHAR(MAX)` |
| `blob` | `BYTEA` | `BLOB` | `BLOB` | `VARBINARY(MAX)` |

## Verified, and not verified

`python -m unittest -v` runs 48 tests. The generated SQL is **executed on SQLite with foreign keys enforced**:
schema, seed data, every CRUD template, CSV round-trips of awkward data, and migrations (a migrated database is
compared with a freshly built one, and the rollback restores the old structure).

PostgreSQL, MySQL and SQL Server output is checked structurally and was reviewed by hand, but **has not been run
against those engines here**. Run a generated migration against a copy of your database before production.
Known requirements and limits:

* PostgreSQL 10+ (identity columns); `=uuid` needs 13+. MySQL 8.0.16+ for CHECK and 8.0.13+ for `=uuid`;
  `RENAME COLUMN` needs MySQL 8.0 / MariaDB 10.5.2. SQL Server 2016+ (`DROP TABLE IF EXISTS`).
* SQL Server rejects cascading actions on a self-referencing key (generated as `NO ACTION`, with a warning) and
  "multiple cascade paths" (warned about, not fixed). Its default constraints are named `df_<table>_<column>`.
* MySQL cannot index `TEXT`/`JSON`/`BLOB` columns without a prefix length; sqlgen warns instead of guessing.
* Circular foreign keys work for creating and migrating, but those scripts are not re-runnable with
  `--if-not-exists` (the deferred `ALTER TABLE` has no IF NOT EXISTS form), and SQL Server cannot drop such
  tables in a single pass.
* MySQL commits DDL implicitly, so its schema and migration scripts are not atomic (the script header says so).
* Out of scope: views, triggers, stored procedures, sequences, partitioning, column order changes, comment changes
  in migrations, switching an existing column to/from identity.
* Seed values are guessed. Enums and unique/foreign keys are honoured, but an arbitrary `check` expression
  (`price >= 0`) is not parsed, so unusual checks can reject generated rows.
* CSV files are read into memory (200,000 rows took about 2 seconds).
