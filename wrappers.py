"""Adapters for the file-backed sources and repeatable local probes."""

import csv
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from random import Random
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns

import duckdb
import pandas as pd
from sqlglot import exp

from catalog import TABLES

SQLITE_FILE = "orders-v1.sqlite3"
DUCKDB_FILE = "customers-v1.duckdb"
CSV_FILE = "products.csv"
PRODUCT_COUNT = 5_000


class SourceError(RuntimeError):
    """A source file could not be opened or does not match its catalog schema."""


def identifier(value):
    return '"' + value.replace('"', '""') + '"'


def definition(columns):
    return ", ".join(f"{identifier(name)} {kind}" for name, kind in columns.items())


class Wrapper:
    def __init__(self, key, dialect, path):
        self.key = key
        self.dialect = dialect
        self.path = path

    def execute(self, connection, query):
        cursor = connection.execute(query.sql(dialect=self.dialect, identify=True, comments=False))
        return [column[0] for column in cursor.description], cursor.fetchall()

    def scan(self, query):
        with closing(self.connect()) as connection:
            return self.execute(connection, query)[1]

    def preview(self, table, limit=5):
        query = (
            exp.select(*(exp.column(column) for column in table.columns))
            .from_(exp.to_table(table.name)).order_by(exp.column(table.primary_key)).limit(limit)
        )
        with closing(self.connect()) as connection:
            return self.execute(connection, query)

    def stage(self, connection, name, columns, rows, temporary=True):
        prefix = "TEMP " if temporary else ""
        connection.execute(f"CREATE {prefix}TABLE {identifier(name)} ({definition(columns)})")
        self.insert(connection, name, columns, rows)


class SQLiteWrapper(Wrapper):
    def __init__(self, path):
        super().__init__("sqlite", "sqlite", path)

    def connect(self):
        if self.path is None:
            return sqlite3.connect(":memory:")
        return sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True)

    def insert(self, connection, name, columns, rows):
        placeholders = ", ".join("?" for _ in columns)
        connection.executemany(f"INSERT INTO {identifier(name)} VALUES ({placeholders})", rows)


class DuckDBWrapper(Wrapper):
    def __init__(self, path):
        super().__init__("duckdb", "duckdb", path)

    def connect(self):
        return duckdb.connect(str(self.path), read_only=True, config={"threads": 1})

    def insert(self, connection, name, columns, rows):
        if not rows:
            return
        with TemporaryDirectory(prefix="mediator-transfer-") as directory:
            path = Path(directory) / "rows.csv"
            with path.open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerows(tuple(r"\N" if value is None else value for value in row) for row in rows)
            escaped = str(path).replace("'", "''")
            connection.execute(f"COPY {identifier(name)} FROM '{escaped}' (FORMAT CSV, NULL '\\N')")


class CSVWrapper(Wrapper):
    def __init__(self, path):
        super().__init__("csv", "sqlite", path)

    def connect(self):
        table = TABLES["products"]
        try:
            frame = pd.read_csv(
                self.path,
                dtype={"id": "int64", "category": str, "price": "int64"},
                keep_default_na=False,
            )
        except (OSError, ValueError, OverflowError) as error:
            raise SourceError("Не удалось прочитать products.csv.") from error
        if set(frame.columns) != set(table.columns) or frame.empty or not frame["id"].is_unique:
            raise SourceError("В products.csv ожидаются id, category, price и уникальные id.")

        connection = sqlite3.connect(":memory:")
        try:
            rows = frame[list(table.columns)].itertuples(index=False, name=None)
            # Apply the same SQL filter semantics as the other adapters.
            SQLiteWrapper(None).stage(connection, table.name, table.columns, rows, temporary=False)
        except Exception:
            connection.close()
            raise
        return connection


def make_products(path):
    rng = Random(52)
    records = [
        (identifier, rng.choice(("Электроника", "Одежда", "Книги")), rng.randrange(200, 30_001))
        for identifier in range(1, PRODUCT_COUNT + 1)
    ]
    with TemporaryDirectory(prefix="mediator-products-", dir=path.parent) as directory:
        temporary = Path(directory) / path.name
        pd.DataFrame(records, columns=list(TABLES["products"].columns)).to_csv(temporary, index=False)
        try:
            path.hardlink_to(temporary)
        except FileExistsError:
            pass


def make_customers(count):
    cities = ("Тула", "Москва", "Калуга", "Рязань", "Орёл")
    segments = ("розница", "бизнес", "премиум")
    rng = Random(23)
    return [
        (idx, f"Клиент {idx:04d}", rng.choices(cities, (4, 4, 2, 1, 1))[0], rng.choices(segments, (7, 2, 1))[0])
        for idx in range(1, count + 1)
    ]


def make_orders(count, customer_count):
    statuses = ("оплачен", "отменён", "новый")
    origin = date(2024, 1, 1)
    rng = Random(2026)
    return [
        (
            idx, rng.randint(1, customer_count), (origin + timedelta(days=rng.randrange(731))).isoformat(),
            rng.randrange(200, 20100, 25), rng.choices(statuses, (15, 2, 3))[0],
            (idx - 1) % PRODUCT_COUNT + 1,
        )
        for idx in range(1, count + 1)
    ]


def bootstrap(directory, order_count=36_000, customer_count=2_400):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    sqlite = SQLiteWrapper(directory / SQLITE_FILE)
    duck = DuckDBWrapper(directory / DUCKDB_FILE)
    products = CSVWrapper(directory / CSV_FILE)
    if not products.path.exists():
        make_products(products.path)
    if not sqlite.path.exists():
        temporary = sqlite.path.with_suffix(".build.sqlite3")
        with closing(sqlite3.connect(temporary)) as db, db:
            db.execute("DROP TABLE IF EXISTS orders")
            db.execute("""
                CREATE TABLE orders (
                    id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL, order_date TEXT NOT NULL,
                    amount INTEGER NOT NULL, status TEXT NOT NULL, product_id INTEGER NOT NULL
                )
            """)
            sqlite.insert(db, "orders", TABLES["orders"].columns, make_orders(order_count, customer_count))
            db.execute("CREATE INDEX orders_customer ON orders(customer_id)")
            db.execute("CREATE INDEX orders_status ON orders(status)")
            db.execute("CREATE INDEX orders_product ON orders(product_id)")
            db.execute("ANALYZE")
        temporary.replace(sqlite.path)
    else:
        with closing(sqlite3.connect(sqlite.path, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in db.execute("PRAGMA table_info(orders)")}
            if "product_id" not in columns:
                # Extend previous local demo files without regenerating existing orders.
                db.execute("ALTER TABLE orders ADD COLUMN product_id INTEGER NOT NULL DEFAULT 1")
                db.execute("UPDATE orders SET product_id = (id - 1) % ? + 1", (PRODUCT_COUNT,))
                db.execute("CREATE INDEX orders_product ON orders(product_id)")
                db.execute("ANALYZE")

    if not duck.path.exists():
        temporary = duck.path.with_suffix(".build.duckdb")
        with closing(duckdb.connect(str(temporary), config={"threads": 1})) as db:
            db.execute("DROP TABLE IF EXISTS customers")
            db.execute("""
                CREATE TABLE customers (
                    id INTEGER PRIMARY KEY, name VARCHAR NOT NULL, city VARCHAR NOT NULL, segment VARCHAR NOT NULL
                )
            """)
            duck.insert(db, "customers", TABLES["customers"].columns, make_customers(customer_count))
            db.execute("ANALYZE")
        temporary.replace(duck.path)
    return {"sqlite": sqlite, "duckdb": duck, "csv": products}


def collect_stats(table, wrapper):
    name = identifier(table.name)
    with closing(wrapper.connect()) as db:
        count = db.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
        columns = {}
        for column, kind in table.columns.items():
            field = identifier(column)
            distinct, lower, upper = db.execute(
                f"SELECT COUNT(DISTINCT {field}), MIN({field}), MAX({field}) FROM {name}"
            ).fetchone()
            data = {"distinct": distinct, "min": lower, "max": upper, "values": None}
            if distinct <= 32 and kind == "VARCHAR":
                data["values"] = dict(db.execute(f"SELECT {field}, COUNT(*) FROM {name} GROUP BY {field}").fetchall())
            columns[column] = data
    return {"rows": count, "columns": columns}


def milliseconds(operation, rounds=3):
    values = []
    for _ in range(rounds):
        start = perf_counter_ns()
        operation()
        values.append((perf_counter_ns() - start) / 1_000_000)
    return median(values)


def probe_wrapper(wrapper, table):
    def contact():
        with closing(wrapper.connect()) as db:
            db.execute("SELECT 1").fetchone()

    startup = milliseconds(contact)
    with closing(wrapper.connect()) as db:
        name = identifier(table.name)
        rows = db.execute(f"SELECT * FROM {name} LIMIT 1500").fetchall()
        latency = milliseconds(lambda: db.execute("SELECT 1").fetchall())
        elapsed = milliseconds(lambda: db.execute(f"SELECT * FROM {name} LIMIT {len(rows)}").fetchall())
        scan = {
            "startup_ms": max(.08, startup),
            "scan_ms_per_row": max(.00006, (elapsed - latency) / len(rows)),
            "sample_rows": len(rows),
        }
        if wrapper.key == "csv":
            return scan

        def stage_sample(sample):
            wrapper.stage(db, "_calibrate", table.columns, sample)
            db.execute("DROP TABLE _calibrate")

        small = rows[:min(32, len(rows))]
        small_write = milliseconds(lambda: stage_sample(small))
        large_write = milliseconds(lambda: stage_sample(rows))
        write_rate = max(.00012, (large_write - small_write) / max(1, len(rows) - len(small)))
        db.execute(f"CREATE TEMP TABLE _keys AS SELECT id FROM {name} LIMIT {len(rows)}")
        join = milliseconds(lambda: db.execute(
            "SELECT count(*) FROM _keys AS a JOIN _keys AS b ON a.id = b.id"
        ).fetchall())
        db.execute("DROP TABLE _keys")

    return {
        **scan,
        "stage_setup_ms": max(.02, small_write - write_rate * len(small)),
        "stage_ms_per_row": write_rate,
        "join_ms_per_row": max(.00008, (join - latency) / (len(rows) * 2)),
    }


def hash_join(left, right, left_key, right_key):
    buckets = {}
    for row in right:
        key = row[right_key]
        if key is not None:
            buckets.setdefault(key, []).append(row)
    for row in left:
        key = row[left_key]
        if key is not None:
            for match in buckets.get(key, ()):
                yield row + match


def probe_python():
    wrapper = SQLiteWrapper(None)
    rows = [(index, index % 20) for index in range(1500)]
    with closing(wrapper.connect()) as db:
        def finish_sample():
            wrapper.stage(db, "_calibrate", {"id": "INTEGER", "amount": "INTEGER"}, rows)
            db.execute("SELECT SUM(amount) FROM _calibrate").fetchone()
            db.execute("DROP TABLE _calibrate")

        write = milliseconds(finish_sample)
    join = milliseconds(lambda: list(hash_join(rows, rows, 0, 0)))
    return {
        "startup_ms": .12,
        "join_ms_per_row": max(.00006, join / (len(rows) * 2)),
        "stage_ms_per_row": max(.00015, write / len(rows)),
        "sample_rows": len(rows),
    }
