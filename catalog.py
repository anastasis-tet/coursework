"""Persistent catalog, common cost calibration, and query history."""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone


@dataclass(frozen=True)
class Table:
    name: str
    source: str
    columns: dict[str, str]
    primary_key: str


TABLES = {
    "orders": Table("orders", "sqlite", {
        "id": "INTEGER", "customer_id": "INTEGER", "order_date": "VARCHAR",
        "amount": "INTEGER", "status": "VARCHAR", "product_id": "INTEGER",
    }, "id"),
    "customers": Table("customers", "duckdb", {
        "id": "INTEGER", "name": "VARCHAR", "city": "VARCHAR", "segment": "VARCHAR",
    }, "id"),
    "products": Table("products", "csv", {
        "id": "INTEGER", "category": "VARCHAR", "price": "INTEGER",
    }, "id"),
}

SOURCES = {
    "sqlite": ("SQLite", "Файловая СУБД", ("scan", "filter", "join", "stage", "aggregate", "sort")),
    "duckdb": ("DuckDB", "Колоночная СУБД", ("scan", "filter", "join", "stage", "aggregate", "sort")),
    "csv": ("CSV", "Файл products.csv · pandas", ("scan", "filter")),
    "python": ("Python", "Слой медиатора", ("hash_join", "final_sql")),
}
OPERATIONS = {
    "scan": "Чтение таблицы",
    "filter": "Фильтрация в источнике",
    "join": "Соединение внутри СУБД",
    "stage": "Временная таблица",
    "aggregate": "Агрегация",
    "sort": "Сортировка",
    "hash_join": "Хеш-соединение",
    "final_sql": "Проекция и агрегация в локальной SQLite",
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY, label TEXT NOT NULL, kind TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS capabilities (
    source_id TEXT NOT NULL, operation TEXT NOT NULL,
    PRIMARY KEY (source_id, operation),
    FOREIGN KEY (source_id) REFERENCES sources(id)
);
CREATE TABLE IF NOT EXISTS source_tables (
    id TEXT PRIMARY KEY, source_id TEXT NOT NULL, columns_json TEXT NOT NULL,
    row_count INTEGER NOT NULL, stats_json TEXT NOT NULL,
    FOREIGN KEY (source_id) REFERENCES sources(id)
);
CREATE TABLE IF NOT EXISTS cost_estimates (
    source_id TEXT PRIMARY KEY, calibration_json TEXT NOT NULL,
    calibrated_at TEXT NOT NULL,
    FOREIGN KEY (source_id) REFERENCES sources(id)
);
CREATE TABLE IF NOT EXISTS query_history (
    id INTEGER PRIMARY KEY, submitted_at TEXT NOT NULL, sql TEXT NOT NULL,
    plan_id TEXT NOT NULL, estimated_ms REAL NOT NULL, actual_ms REAL NOT NULL,
    plan_json TEXT NOT NULL, alternatives_json TEXT NOT NULL,
    returned_rows INTEGER NOT NULL, truncated INTEGER NOT NULL
);
"""


class Catalog:
    def __init__(self, path):
        self.path = path
        with closing(self.connect()) as db:
            db.executescript("PRAGMA journal_mode = WAL;\n" + SCHEMA)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def refresh(self, statistics, calibration):
        now = datetime.now(timezone.utc).isoformat()
        with closing(self.connect()) as db, db:
            for key, (label, kind, capabilities) in SOURCES.items():
                db.execute("""
                    INSERT INTO sources VALUES (?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET label=excluded.label, kind=excluded.kind
                """, (key, label, kind))
                db.execute("DELETE FROM capabilities WHERE source_id=?", (key,))
                db.executemany("INSERT INTO capabilities VALUES (?, ?)", ((key, op) for op in capabilities))
                db.execute("""
                    INSERT INTO cost_estimates VALUES (?, ?, ?)
                    ON CONFLICT(source_id) DO UPDATE SET
                        calibration_json=excluded.calibration_json, calibrated_at=excluded.calibrated_at
                """, (key, json.dumps(calibration[key]), now))
            for table in TABLES.values():
                stats = statistics[table.name]
                db.execute("""
                    INSERT INTO source_tables VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET source_id=excluded.source_id,
                        columns_json=excluded.columns_json, row_count=excluded.row_count,
                        stats_json=excluded.stats_json
                """, (table.name, table.source, json.dumps(table.columns), stats["rows"], json.dumps(stats)))

    def snapshot(self):
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            sources = {row["id"]: dict(row) | {"capabilities": []} for row in db.execute("SELECT * FROM sources")}
            for row in db.execute("SELECT * FROM capabilities ORDER BY operation"):
                sources[row["source_id"]]["capabilities"].append({
                    "id": row["operation"], "label": OPERATIONS[row["operation"]],
                })
            for row in db.execute("SELECT * FROM cost_estimates"):
                sources[row["source_id"]]["calibration"] = json.loads(row["calibration_json"])
                sources[row["source_id"]]["calibrated_at"] = row["calibrated_at"]
            tables = {
                row["id"]: {
                    "source_id": row["source_id"], "rows": row["row_count"],
                    "columns": json.loads(row["columns_json"]), "stats": json.loads(row["stats_json"]),
                }
                for row in db.execute("SELECT * FROM source_tables ORDER BY id")
            }
        return sources, tables

    def save(self, sql, chosen, alternatives, actual_ms, returned, truncated):
        with closing(self.connect()) as db, db:
            cursor = db.execute("""
                INSERT INTO query_history (
                    submitted_at, sql, plan_id, estimated_ms, actual_ms, plan_json,
                    alternatives_json, returned_rows, truncated
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                datetime.now(timezone.utc).isoformat(), sql, chosen["id"], chosen["estimated_ms"], actual_ms,
                json.dumps(chosen, ensure_ascii=False), json.dumps(alternatives, ensure_ascii=False),
                returned, int(truncated),
            ))
            return cursor.lastrowid

    def history(self):
        with closing(self.connect()) as db:
            rows = db.execute("""
                SELECT id, submitted_at, sql, plan_id, estimated_ms, actual_ms, returned_rows, truncated, plan_json
                FROM query_history ORDER BY id DESC LIMIT 25
            """)
            return [
                {key: value for key, value in dict(row).items() if key != "plan_json"}
                | {"plan_label": json.loads(row["plan_json"])["label"]}
                for row in rows
            ]

    def history_entry(self, identifier):
        with closing(self.connect()) as db:
            row = db.execute("SELECT * FROM query_history WHERE id=?", (identifier,)).fetchone()
        if row is None:
            return None
        entry = dict(row)
        entry["plan"] = json.loads(entry.pop("plan_json"))
        entry["alternatives"] = json.loads(entry.pop("alternatives_json"))
        return entry
