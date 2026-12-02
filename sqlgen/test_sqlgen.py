#!/usr/bin/env python3
"""Tests for sqlgen.

The generated SQL is executed against a real SQLite database (foreign keys enforced), so DDL, seed data,
CRUD templates, CSV import and migrations are verified by running them. PostgreSQL, MySQL and SQL Server
output is checked structurally, because those engines are not part of the test run.

    python -m unittest -v
"""
import contextlib
import copy
import csv
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sqlgen as g  # noqa: E402

EXAMPLE = json.loads(g.EXAMPLE_SPEC)


# ---------------------------------------------------------------- helpers
def schema(spec, dialect="sqlite", fk_indexes=True):
    s = g.parse_schema(copy.deepcopy(spec), fk_indexes)
    with contextlib.redirect_stderr(io.StringIO()):
        g.adapt(s, g.get_dialect(dialect))
    return s


def quiet(fn, *args, **kwargs):
    """Call fn, returning (result, text written to stderr)."""
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        return fn(*args, **kwargs), err.getvalue()


def sqlite_db(*scripts):
    con = sqlite3.connect(":memory:")
    con.execute("PRAGMA foreign_keys = ON")
    for s in scripts:
        con.executescript(s)
    return con


def count(con, table):
    return con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]


def fingerprint(con):
    """Structure of every table: columns, indexes, foreign keys, CHECK expressions (order-insensitive)."""
    fp = {}
    rows = con.execute("SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
    for name, sql in rows.fetchall():
        cols = {r[1]: (r[2], r[3], r[4], r[5]) for r in con.execute(f'PRAGMA table_info("{name}")')}
        idx = {}
        for r in con.execute(f'PRAGMA index_list("{name}")'):
            if r[3] != "pk":
                idx[tuple(x[2] for x in con.execute(f'PRAGMA index_info("{r[1]}")'))] = bool(r[2])
        fks = sorted((r[3], r[2], r[4], r[6], r[5]) for r in con.execute(f'PRAGMA foreign_key_list("{name}")'))
        checks = sorted(re.sub(r"\s+", "", m) for m in re.findall(r"CHECK\s*\((.*?)\)(?:,|\s*\))", sql or "", re.S))
        fp[name] = {"cols": cols, "idx": idx, "fks": fks, "checks": checks}
    return fp


def crud_statement(sql, table, title):
    for section in sql.split("\n\n\n"):
        if section.splitlines()[1] == f"-- {table}":
            for stmt in section.split("\n\n"):
                if stmt.startswith(f"-- {title}"):
                    return "\n".join(line for line in stmt.splitlines() if not line.startswith("--"))
    raise KeyError((table, title))


SQLITE = g.get_dialect("sqlite")


# ---------------------------------------------------------------- DDL
class DdlTests(unittest.TestCase):
    def test_executes_and_enforces_constraints(self):
        con = sqlite_db(g.gen_ddl(schema(EXAMPLE), SQLITE))
        names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                           "AND name NOT LIKE 'sqlite_%'")}
        self.assertEqual(names, set(EXAMPLE["tables"]))
        with self.assertRaises(sqlite3.IntegrityError):                       # foreign key
            con.execute("INSERT INTO orders (user_id) VALUES (999)")
        with self.assertRaises(sqlite3.IntegrityError):                       # enum -> CHECK
            con.execute("INSERT INTO users (email, full_name, role) VALUES ('a', 'b', 'root')")
        with self.assertRaises(sqlite3.IntegrityError):                       # column-level check
            con.execute("INSERT INTO products (sku, name, price) VALUES ('s', 'n', -1)")

    def test_foreign_keys_get_an_index_unless_disabled(self):
        self.assertIn("idx_orders_user_id", {ix.name for ix in schema(EXAMPLE).tables["orders"].indexes})
        off = schema(EXAMPLE, fk_indexes=False)
        self.assertNotIn("idx_orders_user_id", {ix.name for ix in off.tables["orders"].indexes})

    def test_existing_index_prefix_covers_the_foreign_key(self):
        # products has (category_id, price): no extra index for category_id; order_items' PK covers order_id
        names = {ix.name for ix in schema(EXAMPLE).tables["products"].indexes}
        self.assertNotIn("idx_products_category_id", names)
        order_items = {ix.name for ix in schema(EXAMPLE).tables["order_items"].indexes}
        self.assertNotIn("idx_order_items_order_id", order_items)
        self.assertIn("idx_order_items_product_id", order_items)

    def test_if_not_exists_and_drop_make_scripts_rerunnable(self):
        s = schema(EXAMPLE)
        con = sqlite_db(g.gen_ddl(s, SQLITE, if_not_exists=True))
        con.executescript(g.gen_ddl(s, SQLITE, if_not_exists=True))
        con.executescript(g.gen_ddl(s, SQLITE, drop=True))
        con.executescript(g.gen_drop(s, SQLITE))
        self.assertEqual(con.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
                                     "AND name NOT LIKE 'sqlite_%'").fetchone()[0], 0)

    def test_circular_foreign_keys(self):
        spec = {"tables": {
            "a": {"columns": {"id": {"type": "int", "pk": True}, "b_id": {"type": "int", "references": "b.id"}}},
            "b": {"columns": {"id": {"type": "int", "pk": True}, "a_id": {"type": "int", "references": "a.id"}}}}}
        pg = g.gen_ddl(schema(spec, "postgres"), g.get_dialect("postgres"))
        self.assertEqual(pg.count("ALTER TABLE"), 1)                          # one FK deferred past both CREATEs
        self.assertLess(pg.index("CREATE TABLE \"b\""), pg.index("ALTER TABLE"))
        sqlite_db(g.gen_ddl(schema(spec), SQLITE))                            # SQLite accepts forward references

    def test_long_identifiers_are_shortened_deterministically(self):
        spec = {"tables": {"t" * 40: {"columns": {"id": {"type": "int", "pk": True},
                                                  "c" * 40: {"type": "int", "unique": True}}}}}
        ix = schema(spec).tables["t" * 40].indexes[0].name
        self.assertLessEqual(len(ix), 63)
        self.assertEqual(ix, schema(spec).tables["t" * 40].indexes[0].name)

    def test_composite_foreign_key(self):
        spec = {"tables": {
            "parent": {"columns": {"a": {"type": "int", "pk": True}, "b": {"type": "int", "pk": True}}},
            "child": {"columns": {"id": {"type": "int", "pk": True}, "pa": {"type": "int"}, "pb": {"type": "int"}},
                      "foreign_keys": [{"columns": ["pa", "pb"], "references": "parent(a, b)"}]}}}
        con = sqlite_db(g.gen_ddl(schema(spec), SQLITE))
        con.execute("INSERT INTO parent VALUES (1, 2)")
        con.execute("INSERT INTO child VALUES (1, 1, 2)")
        with self.assertRaises(sqlite3.IntegrityError):
            con.execute("INSERT INTO child VALUES (2, 1, 3)")

    def test_uuid_default_on_sqlite_generates_v4_looking_values(self):
        spec = {"tables": {"t": {"columns": {"id": {"type": "uuid", "pk": True, "default": "=uuid"},
                                             "n": {"type": "int"}}}}}
        con = sqlite_db(g.gen_ddl(schema(spec), SQLITE))
        con.execute("INSERT INTO t (n) VALUES (1)")
        self.assertRegex(con.execute("SELECT id FROM t").fetchone()[0],
                         r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")


# ---------------------------------------------------------------- seed data
class SeedTests(unittest.TestCase):
    def setUp(self):
        self.s = schema(EXAMPLE)

    def test_loads_with_foreign_keys_on_and_is_consistent(self):
        con = sqlite_db(g.gen_ddl(self.s, SQLITE), g.gen_seed(self.s, SQLITE, rows=25))
        self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])
        for table in EXAMPLE["tables"]:
            self.assertEqual(count(con, table), 25, table)
        self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_same_seed_same_output(self):
        a = g.gen_seed(self.s, SQLITE, rows=15, seed=7)
        self.assertEqual(a, g.gen_seed(self.s, SQLITE, rows=15, seed=7))
        self.assertNotEqual(a, g.gen_seed(self.s, SQLITE, rows=15, seed=8))

    def test_per_table_row_count_override(self):
        spec = copy.deepcopy(EXAMPLE)
        spec["tables"]["users"]["seed_rows"] = 3
        con = sqlite_db(g.gen_ddl(schema(spec), SQLITE), g.gen_seed(schema(spec), SQLITE, rows=12))
        self.assertEqual((count(con, "users"), count(con, "categories")), (3, 12))

    def test_values_follow_column_names_and_types(self):
        con = sqlite_db(g.gen_ddl(self.s, SQLITE), g.gen_seed(self.s, SQLITE, rows=10, null_rate=0))
        for (email,) in con.execute("SELECT email FROM users"):
            self.assertRegex(email, r"^[a-z]+\.[a-z]+\d+@example\.com$")
        self.assertTrue(all(r[0] in ("admin", "member", "guest") for r in con.execute("SELECT role FROM users")))
        self.assertTrue(all(r[0] >= 0 for r in con.execute("SELECT price FROM products")))

    def test_row_count_is_capped_when_unique_combinations_run_out(self):
        spec = {"tables": {
            "x": {"columns": {"id": {"type": "int", "pk": True}}, "seed_rows": 3},
            "y": {"columns": {"id": {"type": "int", "pk": True}}, "seed_rows": 3},
            "xy": {"columns": {"x_id": {"type": "int", "pk": True, "references": "x.id"},
                               "y_id": {"type": "int", "pk": True, "references": "y.id"}}}}}
        s = schema(spec)
        sql, err = quiet(g.gen_seed, s, SQLITE, rows=20)
        con = sqlite_db(g.gen_ddl(s, SQLITE), sql)
        self.assertEqual(count(con, "xy"), 9)
        self.assertIn("could only generate 9", err)

    def test_circular_schema_with_nullable_foreign_keys(self):
        spec = {"tables": {
            "a": {"columns": {"id": {"type": "int", "pk": True}, "b_id": {"type": "int", "references": "b.id"}}},
            "b": {"columns": {"id": {"type": "int", "pk": True}, "a_id": {"type": "int", "references": "a.id"}}}}}
        s = schema(spec)
        con = sqlite_db(g.gen_ddl(s, SQLITE), g.gen_seed(s, SQLITE, rows=5))
        self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_identity_handling_for_postgres_and_sqlserver(self):
        pg = g.gen_seed(schema(EXAMPLE, "postgres"), g.get_dialect("postgres"), rows=3)
        self.assertIn("pg_get_serial_sequence('\"users\"', 'id')", pg)         # sequence resynced after explicit ids
        ms = g.gen_seed(schema(EXAMPLE, "mssql"), g.get_dialect("mssql"), rows=3)
        self.assertIn("SET IDENTITY_INSERT [users] ON;", ms)
        self.assertIn("SET IDENTITY_INSERT [users] OFF;", ms)


# ---------------------------------------------------------------- CRUD
class CrudTests(unittest.TestCase):
    def test_templates_work_end_to_end(self):
        s = schema(EXAMPLE)
        crud = g.gen_crud(s, SQLITE)
        con = sqlite_db(g.gen_ddl(s, SQLITE))
        create = crud_statement(crud, "products", "Create")
        read = crud_statement(crud, "products", "Read one")
        update = crud_statement(crud, "products", "Update by primary key")
        upsert = crud_statement(crud, "products", "Upsert by sku")
        find = crud_statement(crud, "products", "Find by sku")
        delete = crud_statement(crud, "products", "Delete by primary key")
        listing = crud_statement(crud, "products", "List")

        row = con.execute(create, dict(sku="A-1", name="Lamp", description=None, price=9.5, stock=3,
                                       category_id=None)).fetchone()          # RETURNING * gives the new row
        pid = row[0]
        created_at = row[7]
        time.sleep(1.05)
        con.execute(update, dict(id=pid, sku="A-1", name="Lamp v2", description="x", price=10, stock=4,
                                 category_id=None))
        r = con.execute(read, dict(id=pid)).fetchone()
        self.assertEqual(r[2], "Lamp v2")
        self.assertEqual(r[7], created_at)                                      # created_at is never overwritten
        self.assertNotEqual(r[8], created_at)                                   # updated_at moves on UPDATE
        for name in ("v3", "v4"):
            con.execute(upsert, dict(sku="A-1", name=name, description=None, price=11, stock=5, category_id=None))
        con.execute(upsert, dict(sku="B-2", name="Desk", description=None, price=99, stock=1, category_id=None))
        self.assertEqual(con.execute("SELECT sku, name FROM products ORDER BY id").fetchall(),
                         [("A-1", "v4"), ("B-2", "Desk")])
        self.assertEqual(con.execute(find, dict(sku="B-2")).fetchone()[2], "Desk")
        self.assertEqual(len(con.execute(listing, dict(limit=1, offset=1)).fetchall()), 1)
        con.execute(delete, dict(id=pid))
        self.assertEqual(count(con, "products"), 1)

    def test_composite_key_statements(self):
        crud = g.gen_crud(schema(EXAMPLE), SQLITE)
        self.assertIn('WHERE "order_id" = :order_id AND "product_id" = :product_id',
                      crud_statement(crud, "order_items", "Read one"))
        self.assertIn("Upsert by order_id, product_id", crud)                    # natural (non-generated) key

    def test_placeholder_styles(self):
        s = schema(EXAMPLE, "postgres")
        pg = g.get_dialect("postgres")
        numeric = g.gen_crud(s, pg, "numeric")
        self.assertIn('WHERE "order_id" = $1 AND "product_id" = $2', numeric)
        self.assertIn("-- params: order_id, product_id", numeric)
        self.assertIn("%(email)s", g.gen_crud(s, pg, "pyformat"))
        self.assertIn('"email" = ?', g.gen_crud(s, pg, "qmark"))

    def test_dialect_specific_forms(self):
        def crud(name):
            return g.gen_crud(schema(EXAMPLE, name), g.get_dialect(name))
        self.assertIn("RETURNING *", crud("postgres"))
        self.assertIn("ON CONFLICT (\"email\") DO UPDATE SET", crud("postgres"))
        self.assertIn("ON DUPLICATE KEY UPDATE", crud("mysql"))
        self.assertIn("LAST_INSERT_ID()", crud("mysql"))
        ms = crud("mssql")
        self.assertIn("OUTPUT INSERTED.*", ms)
        self.assertIn("MERGE [users] AS t", ms)
        self.assertIn("OFFSET @offset ROWS FETCH NEXT @limit ROWS ONLY", ms)


# ---------------------------------------------------------------- CSV
class CsvTests(unittest.TestCase):
    def test_infer_type(self):
        cases = {
            ("1", "2", "-3"): "int", ("1", "3000000000"): "bigint", ("1.5", "2"): "decimal(18,1)",
            ("true", "no"): "bool", ("1", "0"): "int", ("2024-01-31",): "date",
            ("2024-01-31 10:00:00",): "datetime", ("2024-01-31T10:00:00Z",): "timestamptz",
            ("007", "12"): "string(255)", ("1e5", "2"): "double", ("a" * 300,): "text",
            ("2024-02-30",): "string(255)", (): "string(255)",
            ("123e4567-e89b-12d3-a456-426614174000",): "uuid",
        }
        for values, expected in cases.items():
            self.assertEqual(g.infer_type(values), expected, values)

    def _write(self, rows):
        fh = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, newline="", encoding="utf-8-sig")
        csv.writer(fh).writerows(rows)
        fh.close()
        self.addCleanup(os.unlink, fh.name)
        return fh.name

    def test_round_trip_of_awkward_data(self):
        rows = [
            ["Customer ID", "Full Name", "Zip", "Balance", "Active", "Joined", "Last Seen", "Notes", "Score"],
            ["1", "Ann O'Brien", "02134", "1234.50", "yes", "2024-02-29", "2024-03-01T10:15:30Z",
             'She said "hi", then left', "7"],
            ["2", "Jos\u00e9 \u00d1and\u00fa \u65e5\u672c\u8a9e \U0001F680", "90210", "-0.25", "no", "2023-12-31",
             "2024-03-01 10:15:30+05:30", "line1\nline2\\backslash", ""],
            ["3", "Bob", "10001", "99", "Y", "2024-01-01", "", "NULL", "12"],
        ]
        path = self._write(rows)
        sql = g.gen_csv(path, SQLITE, table="customers", create=True, pk="Customer ID")
        con = sqlite_db(sql)
        got = con.execute("SELECT * FROM customers ORDER BY customer_id").fetchall()
        self.assertEqual([r[1] for r in got], [r[1] for r in rows[1:]])             # unicode, apostrophes
        self.assertEqual(got[0][2], "02134")                                          # leading zero preserved
        self.assertEqual(got[1][7], "line1\nline2\\backslash")                        # newline and backslash
        self.assertEqual(got[0][7], 'She said "hi", then left')
        self.assertIsNone(got[2][7])                                                  # NULL marker
        self.assertIsNone(got[1][8])                                                  # empty cell
        self.assertEqual(got[1][6], "2024-03-01 04:45:30")                            # offset folded to UTC
        self.assertEqual([r[4] for r in got], [1, 0, 1])                              # yes/no/Y -> booleans
        self.assertEqual(g.parse_type(g.infer_type(["1234.50", "-0.25", "99"])).base, "decimal")

    def test_dialect_specific_literals(self):
        path = self._write([["id", "ts", "ok", "name"], ["1", "2024-03-01T10:15:30+05:30", "true", "a\\b'c"]])
        pg = g.gen_csv(path, g.get_dialect("postgres"), create=True)
        self.assertIn("TIMESTAMPTZ", pg)
        self.assertIn("'2024-03-01 10:15:30+05:30'", pg)
        self.assertIn("TRUE", pg)
        my = g.gen_csv(path, g.get_dialect("mysql"))
        self.assertIn("'2024-03-01 04:45:30'", my)                                    # no offsets in MySQL DATETIME
        self.assertIn("'a\\\\b''c'", my)                                              # backslash escaped for MySQL
        ms = g.gen_csv(path, g.get_dialect("mssql"))
        self.assertIn("N'a\\b''c'", ms)

    def test_batching_and_pk_validation(self):
        path = self._write([["id"]] + [[str(i)] for i in range(1, 11)])
        sql = g.gen_csv(path, SQLITE, table="nums", create=True, pk="id", batch=4)
        self.assertEqual(sql.count("INSERT INTO"), 3)                                  # 10 rows in batches of 4
        self.assertEqual(count(sqlite_db(sql), "nums"), 10)
        with self.assertRaises(g.SpecError):
            g.gen_csv(self._write([["id"], ["1"], [""]]), SQLITE, pk="id")
        with self.assertRaises(g.SpecError):
            g.gen_csv(path, SQLITE, pk="nope")
        with self.assertRaises(g.SpecError):
            g.gen_csv(self._write([["a"], ["1", "2"]]), SQLITE)


# ---------------------------------------------------------------- migrations
def migrate_example():
    old = copy.deepcopy(EXAMPLE)
    old["tables"]["audit_log"] = {"columns": {"id": {"type": "int", "pk": True, "auto": True},
                                              "msg": {"type": "text"}}}
    new = copy.deepcopy(old)
    t = new["tables"]
    del t["audit_log"]
    u = t["users"]["columns"]
    u["name"] = {"type": "string(150)", "nullable": False, "renamed_from": "full_name"}
    del u["full_name"], u["is_active"]
    u["phone"] = {"type": "string(30)"}
    u["last_login"] = {"type": "timestamptz"}
    u["role"]["enum"] = ["admin", "member", "guest", "owner"]
    t["categories"]["columns"]["parent_id"]["on_delete"] = "cascade"
    p = t["products"]
    p["columns"]["price"]["check"] = "price > 0"
    p["columns"]["stock"]["default"] = 10
    p["columns"]["description"] = {"type": "string(500)"}
    p["indexes"] = [{"columns": ["name"]}]
    t["purchases"] = t.pop("orders")
    t["purchases"]["renamed_from"] = "orders"
    t["purchases"]["columns"]["note"] = {"type": "text"}
    t["order_items"]["columns"]["order_id"]["references"] = "purchases.id"
    t["reviews"] = {"columns": {
        "id": {"type": "bigint", "pk": True, "auto": True},
        "user_id": {"type": "bigint", "nullable": False, "references": "users.id", "on_delete": "cascade"},
        "product_id": {"type": "bigint", "nullable": False, "references": "products.id", "on_delete": "cascade"},
        "rating": {"type": "smallint", "nullable": False, "check": "rating BETWEEN 1 AND 5"},
        "body": {"type": "text"}}}
    return old, new


class MigrationTests(unittest.TestCase):
    def diff(self, old, new, dialect="sqlite", down=False, **kw):
        o, n = schema(old, dialect), schema(new, dialect)
        renames = g.find_renames(o, n)
        if down:
            o, n, renames = n, o, g.invert_renames(renames)
        sql, err = quiet(g.gen_diff, o, n, g.get_dialect(dialect), renames, **kw)
        return sql, err

    def test_migrated_database_matches_a_fresh_one_and_keeps_its_data(self):
        old, new = migrate_example()
        con = sqlite_db(g.gen_ddl(schema(old), SQLITE), g.gen_seed(schema(old), SQLITE, rows=10))
        con.execute("INSERT INTO audit_log (msg) VALUES ('x')")
        names = [r[0] for r in con.execute("SELECT full_name FROM users ORDER BY id")]
        up, err = self.diff(old, new)
        self.assertIn("drop table audit_log", err)                                     # destructive change is reported
        con.executescript(up)
        self.assertEqual([r[0] for r in con.execute("SELECT name FROM users ORDER BY id")], names)
        for table in ("users", "categories", "products", "purchases", "order_items"):
            self.assertEqual(count(con, table), 10, table)
        self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(fingerprint(con), fingerprint(sqlite_db(g.gen_ddl(schema(new), SQLITE))))

    def test_rollback_restores_the_old_structure(self):
        old, new = migrate_example()
        con = sqlite_db(g.gen_ddl(schema(new), SQLITE))
        down, _ = self.diff(old, new, down=True)
        con.executescript(down)
        self.assertEqual(fingerprint(con), fingerprint(sqlite_db(g.gen_ddl(schema(old), SQLITE))))

    def test_identical_specs_produce_no_changes(self):
        sql, _ = self.diff(EXAMPLE, EXAMPLE)
        self.assertEqual(sql.strip(), "-- No schema changes.")

    def test_simple_changes_do_not_rebuild_sqlite_tables(self):
        old = {"tables": {"people": {"columns": {"id": {"type": "int", "pk": True, "auto": True},
                                                 "nick": {"type": "string(30)"}, "age": {"type": "int"}}},
                          "tmp": {"columns": {"id": {"type": "int", "pk": True}}}}}
        new = copy.deepcopy(old)
        cols = new["tables"]["people"]["columns"]
        cols["handle"] = {"type": "string(30)", "renamed_from": "nick"}
        del cols["nick"]
        cols["city"] = {"type": "string(50)", "default": "Unknown"}
        new["tables"]["people"]["indexes"] = [{"columns": ["age"]}]
        del new["tables"]["tmp"]
        up, _ = self.diff(old, new)
        self.assertNotIn("__new", up)
        self.assertIn('RENAME COLUMN "nick" TO "handle"', up)
        con = sqlite_db(g.gen_ddl(schema(old), SQLITE))
        con.execute("INSERT INTO people (nick, age) VALUES ('neo', 30)")
        con.executescript(up)
        self.assertEqual(con.execute("SELECT handle, age, city FROM people").fetchall(), [("neo", 30, "Unknown")])

    def test_skip_destructive_comments_out_drops(self):
        old, new = migrate_example()
        up, err = self.diff(old, new, skip_destructive=True)
        self.assertIn('-- DROP TABLE "audit_log";', up)
        self.assertIn("commented out", err)
        con = sqlite_db(g.gen_ddl(schema(old), SQLITE))
        con.executescript(up)
        self.assertIn("audit_log", {r[0] for r in con.execute("SELECT name FROM sqlite_master")})
        self.assertIn("is_active", [r[1] for r in con.execute("PRAGMA table_info(users)")])   # kept by the rebuild

    def test_without_a_rename_hint_a_rename_is_drop_plus_add(self):
        old = {"tables": {"t": {"columns": {"id": {"type": "int", "pk": True}, "a": {"type": "int"}}}}}
        new = {"tables": {"t": {"columns": {"id": {"type": "int", "pk": True}, "b": {"type": "int"}}}}}
        up, err = self.diff(old, new, "postgres")
        self.assertIn('ADD COLUMN "b"', up)
        self.assertIn("-- DESTRUCTIVE: drop column t.a", up)
        self.assertNotIn("RENAME", up)

    def test_postgres_migration_shape(self):
        old, new = migrate_example()
        up, _ = self.diff(old, new, "postgres")
        self.assertTrue(up.startswith("BEGIN;") and up.rstrip().endswith("COMMIT;"))
        self.assertIn('ALTER TABLE "orders" RENAME TO "purchases";', up)
        self.assertIn('ALTER TABLE "users" RENAME COLUMN "full_name" TO "name";', up)
        self.assertIn('ALTER COLUMN "name" TYPE VARCHAR(150) USING "name"::VARCHAR(150);', up)
        self.assertIn('ALTER COLUMN "stock" SET DEFAULT 10;', up)
        self.assertLess(up.index("RENAME TO"), up.index('CREATE TABLE "reviews"'))
        self.assertLess(up.index('CREATE TABLE "reviews"'), up.index('DROP TABLE "audit_log"'))

    def test_mysql_creates_replacement_indexes_before_dropping_old_ones(self):
        old, new = migrate_example()
        up, _ = self.diff(old, new, "mysql")
        self.assertLess(up.index("CREATE INDEX `idx_products_category_id`"),
                        up.index("DROP INDEX `idx_products_category_id_price`"))
        self.assertIn("MODIFY COLUMN `name` VARCHAR(150) NOT NULL", up)
        self.assertNotIn("BEGIN", up)                                                 # DDL commits implicitly in MySQL

    def test_sqlserver_default_constraints_are_dropped_by_name(self):
        old, new = migrate_example()
        up, _ = self.diff(old, new, "mssql")
        self.assertIn("DROP CONSTRAINT [df_users_is_active];\nALTER TABLE [users] DROP COLUMN [is_active];", up)
        self.assertIn("EXEC sp_rename N'[users].[full_name]', N'name', N'COLUMN';", up)
        self.assertIn("ADD CONSTRAINT [df_products_stock] DEFAULT (10) FOR [stock];", up)


# ---------------------------------------------------------------- dialect details, validation, CLI
class DialectTests(unittest.TestCase):
    def ddl(self, name, spec=EXAMPLE):
        return g.gen_ddl(schema(spec, name), g.get_dialect(name))

    def test_identity_syntax(self):
        for name, text in {"postgres": "GENERATED BY DEFAULT AS IDENTITY", "mysql": "AUTO_INCREMENT",
                           "sqlite": "INTEGER PRIMARY KEY AUTOINCREMENT", "mssql": "IDENTITY(1,1)"}.items():
            self.assertIn(text, self.ddl(name), name)

    def test_transactions(self):
        self.assertTrue(self.ddl("postgres").splitlines()[0] == "BEGIN;")
        self.assertNotIn("BEGIN", self.ddl("mysql"))
        self.assertIn("SET XACT_ABORT ON;\nBEGIN TRANSACTION;", self.ddl("mssql"))
        self.assertNotIn("BEGIN", g.gen_ddl(schema(EXAMPLE), SQLITE, transaction=False))

    def test_mysql_declares_indexes_inline(self):
        sql = self.ddl("mysql")
        self.assertIn("UNIQUE KEY `uq_users_email` (`email`)", sql)
        self.assertNotIn("CREATE UNIQUE INDEX", sql)

    def test_sqlserver_rejected_constructs_are_adapted(self):
        sql, err = quiet(g.gen_ddl, schema(EXAMPLE, "mssql"), g.get_dialect("mssql"))
        self.assertNotRegex(sql, r"fk_categories_parent_id[^\n]*ON DELETE")         # self-referencing cascade removed
        self.assertIn("ON DELETE NO ACTION", sql)                                      # RESTRICT -> NO ACTION
        spec = {"tables": {
            "users": {"columns": {"id": {"type": "int", "pk": True}}},
            "posts": {"columns": {"id": {"type": "int", "pk": True},
                                  "user_id": {"type": "int", "references": "users.id", "on_delete": "cascade"}}},
            "comments": {"columns": {"id": {"type": "int", "pk": True},
                                     "user_id": {"type": "int", "references": "users.id", "on_delete": "cascade"},
                                     "post_id": {"type": "int", "references": "posts.id", "on_delete": "cascade"}}}}}
        _, err = quiet(g.adapt, g.parse_schema(spec), g.get_dialect("mssql"))
        self.assertIn("comments: 2 cascading paths lead to users", err)

    def test_literals_are_escaped_per_dialect(self):
        v = "O'Brien \\ x"
        self.assertEqual(g.get_dialect("postgres").literal(v), "'O''Brien \\ x'")
        self.assertEqual(g.get_dialect("mysql").literal(v), "'O''Brien \\\\ x'")
        self.assertEqual(g.get_dialect("mssql").literal(v), "N'O''Brien \\ x'")
        self.assertEqual(g.get_dialect("sqlite").literal(True), "1")
        self.assertEqual(g.get_dialect("postgres").literal(True), "TRUE")
        self.assertEqual(g.get_dialect("postgres").literal(Decimal("1.50")), "1.50")
        self.assertEqual(g.get_dialect("mssql").literal(b"\x01\xff"), "0x01ff")
        self.assertEqual(g.get_dialect("postgres").literal(b"\x01\xff"), "'\\x01ff'")

    def test_comments_namespace_and_raw_types(self):
        spec = {"schema": "app", "tables": {"t": {
            "comment": "A table", "columns": {
                "id": {"type": "int", "pk": True, "comment": "the key"},
                "geo": {"type": "geometry(Point,4326)"},
                "d": {"type": "string", "default": "=lower('X')"}}}}}
        pg = self.ddl("postgres", spec)
        self.assertIn('CREATE SCHEMA IF NOT EXISTS "app";', pg)
        self.assertIn('CREATE TABLE "app"."t"', pg)
        self.assertIn("COMMENT ON TABLE \"app\".\"t\" IS 'A table';", pg)
        self.assertIn("\"geo\" geometry(Point,4326)", pg)                              # unknown types pass through
        self.assertIn("DEFAULT lower('X')", pg)
        self.assertIn("DEFAULT (lower('X'))", self.ddl("mysql", spec))                 # MySQL needs parentheses
        self.assertIn("COMMENT 'the key'", self.ddl("mysql", spec))

    def test_every_command_renders_for_every_dialect(self):
        for name in g.DIALECTS:
            s, d = schema(EXAMPLE, name), g.get_dialect(name)
            for sql in (g.gen_ddl(s, d, drop=True, if_not_exists=True), g.gen_crud(s, d), g.gen_seed(s, d, rows=4),
                        g.gen_drop(s, d)):
                self.assertTrue(sql.strip(), name)


class SpecValidationTests(unittest.TestCase):
    def bad(self, spec, message):
        with self.assertRaises(g.SpecError) as cm:
            g.parse_schema(spec)
        self.assertIn(message, str(cm.exception))

    def test_helpful_errors(self):
        col = lambda **k: {"tables": {"t": {"columns": {"id": dict({"type": "int"}, **k)}}}}  # noqa: E731
        self.bad(col(nullabel=False), "unknown key 'nullabel'")
        self.bad({"tables": {"t": {"columns": {"id": {"type": "string(5)", "auto": True}}}}}, "'auto' needs an integer")
        self.bad({"tables": {"t": {"columns": {"s": {"type": "string(5)", "enum": ["a"], "default": "c"}}}}},
                 "not one of the enum values")
        self.bad({"tables": {"t": {"columns": {"id": {"type": "int"}}, "primary_key": ["nope"]}}}, "does not exist")
        self.bad({"tables": {"t": {"columns": {"x": {"type": "int", "references": "zzz.id"}}}}}, "unknown table 'zzz'")
        self.bad({"tables": {"a": {"columns": {"id": {"type": "int", "pk": True}}},
                             "t": {"columns": {"x": {"type": "int", "references": "a.nope"}}}}}, "no column 'nope'")
        self.bad({"tables": {"a": {"columns": {"x": {"type": "int"}}},
                             "t": {"columns": {"y": {"type": "int", "references": "a"}}}}}, 'e.g. "a.id"')
        self.bad({"tables": {"a": {"columns": {"id": {"type": "int", "pk": True}}},
                             "t": {"columns": {"x": {"type": "int", "references": "a", "on_delete": "boom"}}}}},
                 "unknown referential action")
        self.bad({"tables": {"t": {"columns": {"id": {"type": "int"}}, "indexes": [["zzz"]]}}}, "unknown column 'zzz'")
        self.bad({"tables": {"t": {"columns": {}}}}, "non-empty 'columns'")
        self.bad({"tabels": {}}, "unknown key 'tabels'")

    def test_keys_starting_with_underscore_or_dollar_are_comments(self):
        spec = {"$schema": "x", "tables": {"t": {"_note": "hi", "columns": {"id": {"type": "int", "_why": "?"}}}}}
        self.assertIn("t", g.parse_schema(spec).tables)

    def test_column_shorthand_and_default_semantics(self):
        s = g.parse_schema({"tables": {"t": {"columns": {"id": {"type": "int", "pk": True}, "n": "string(10)",
                                                         "z": {"type": "int", "default": None},
                                                         "f": {"type": "bool", "default": False}}}}})
        pg = g.get_dialect("postgres")
        cols = s.tables["t"].columns
        self.assertEqual(pg.type_sql(cols["n"].type), "VARCHAR(10)")
        self.assertEqual(pg.default_sql(cols["z"]), "NULL")
        self.assertEqual(pg.default_sql(cols["f"]), "FALSE")
        self.assertIsNone(pg.default_sql(cols["n"]))


class CliTests(unittest.TestCase):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = g.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.spec = os.path.join(self.tmp.name, "schema.json")
        self.run_cli("init", "-o", self.spec)

    def test_init_output_is_a_valid_spec(self):
        with open(self.spec) as fh:
            self.assertEqual(json.load(fh), EXAMPLE)

    def test_commands_write_to_stdout(self):
        for cmd in ("ddl", "crud", "seed"):
            code, out, _ = self.run_cli(cmd, self.spec, "-d", "postgres")
            self.assertEqual(code, 0)
            self.assertTrue(out.startswith("-- "), cmd)

    def test_errors_exit_with_code_2_and_a_one_line_message(self):
        code, out, err = self.run_cli("ddl", os.path.join(self.tmp.name, "missing.json"))
        self.assertEqual((code, out), (2, ""))
        self.assertTrue(err.startswith("error: cannot read"))

    def test_build_writes_four_files(self):
        out_dir = os.path.join(self.tmp.name, "sql")
        code, _, _ = self.run_cli("build", self.spec, "-d", "mysql", "-o", out_dir, "-n", "3")
        self.assertEqual(code, 0)
        self.assertEqual(sorted(os.listdir(out_dir)), ["01_schema.sql", "02_seed.sql", "03_crud.sql", "99_drop.sql"])
        _, _, _ = self.run_cli("build", self.spec, "-o", os.path.join(self.tmp.name, "s2"), "-n", "0")
        self.assertNotIn("02_seed.sql", os.listdir(os.path.join(self.tmp.name, "s2")))

    def test_output_is_byte_for_byte_reproducible(self):
        a = self.run_cli("ddl", self.spec, "-d", "postgres")[1]
        self.assertEqual(a, self.run_cli("ddl", self.spec, "-d", "postgres")[1])        # no timestamps in headers

    def test_diff_cli_with_down(self):
        old, new = migrate_example()
        o, n = (os.path.join(self.tmp.name, f) for f in ("old.json", "new.json"))
        for path, spec in ((o, old), (n, new)):
            with open(path, "w") as fh:
                json.dump(spec, fh)
        _, up, _ = self.run_cli("diff", o, n, "-d", "postgres")
        _, down, _ = self.run_cli("diff", o, n, "-d", "postgres", "--down")
        self.assertIn('RENAME TO "purchases"', up)
        self.assertIn('RENAME TO "orders"', down)                                       # rollback renames back
        self.assertIn("Migration down", down)


if __name__ == "__main__":
    unittest.main(verbosity=2)
