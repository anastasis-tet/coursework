import sqlite3
from io import BytesIO
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from openpyxl import load_workbook

from app import REPORT_MIME, create_app
from catalog import Catalog
from mediator import DEFAULT_SQL, Mediator
from planner import Optimizer
from sql_parser import parse_query


class MediatorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        cls.mediator = Mediator(cls.directory.name, order_count=8_000, customer_count=600)
        cls.sources, cls.tables = cls.mediator.catalog.snapshot()
        cls.optimizer = Optimizer(cls.sources, cls.tables)

    def test_native_and_python_joins_return_same_rows(self):
        queries = [
            DEFAULT_SQL,
            "SELECT o.id, c.id, c.name FROM customers c JOIN orders o ON o.customer_id=c.id "
            "WHERE o.id BETWEEN 1 AND 20 ORDER BY o.id",
            "SELECT * FROM orders JOIN customers ON orders.customer_id=customers.id "
            "WHERE (customers.city='Тула' OR customers.city='Калуга') "
            "AND orders.status IN ('новый', 'оплачен') ORDER BY orders.id LIMIT 9",
            "SELECT COUNT(*) AS items FROM orders o JOIN customers c ON o.customer_id=c.id "
            "WHERE o.amount > c.id AND NOT (c.city = 'Орёл')",
            "SELECT c.city AS city, AVG(o.amount) AS average_amount FROM orders o JOIN customers c "
            "ON o.customer_id=c.id GROUP BY c.city ORDER BY city",
        ]
        for sql in queries:
            with self.subTest(sql=sql):
                parsed = parse_query(sql, self.tables)
                plans = self.optimizer.alternatives(parsed)
                self.assertEqual({p.id for p in plans}, {"ship-sqlite", "ship-duckdb", "hash-python"})
                outputs = [self.mediator.execute(parsed, plan) for plan in plans]
                for output in outputs[1:]:
                    self.assertEqual(outputs[0], output)
                self.assertGreater(len(outputs[0][1]), 0)

    def test_run_executes_only_cheapest_plan_and_persists_history(self):
        with patch.object(self.mediator, "execute", wraps=self.mediator.execute) as execute:
            result = self.mediator.run(DEFAULT_SQL)
        execute.assert_called_once()
        metrics = result["alternatives"]
        self.assertEqual(result["plan"]["estimated_ms"], min(plan["estimated_ms"] for plan in metrics))
        self.assertEqual(result["plan"]["id"], execute.call_args.args[1].id)
        reopened = Catalog(Path(self.directory.name) / "mediator.sqlite3")
        entry = reopened.history_entry(result["id"])
        self.assertEqual(entry["plan"]["id"], result["plan"]["id"])
        self.assertEqual(len(entry["alternatives"]), 3)
        self.assertEqual(entry["sql"], DEFAULT_SQL)

    def test_source_capability_affects_candidate_set(self):
        sources = {
            key: value | {"capabilities": [item for item in value["capabilities"]
                                           if key != "sqlite" or item["id"] != "stage"]}
            for key, value in self.sources.items()
        }
        query = parse_query(DEFAULT_SQL, self.tables)
        plans = Optimizer(sources, self.tables).alternatives(query)
        self.assertEqual({plan.id for plan in plans}, {"ship-duckdb", "hash-python"})

    def test_native_route_for_every_single_source(self):
        for table, source, count in (("orders", "sqlite", 8_000), ("customers", "duckdb", 600)):
            with self.subTest(table=table):
                result = self.mediator.run(f"SELECT COUNT(*) AS total FROM {table}")
                self.assertEqual([p["id"] for p in result["alternatives"]], [f"direct-{source}"])
                self.assertEqual(result["rows"], [(count,)])

    def test_output_limits_and_empty_result(self):
        result = self.mediator.run("SELECT id FROM orders ORDER BY id")
        self.assertTrue(result["truncated"])
        self.assertEqual(result["rows"], [(index,) for index in range(1, 501)])
        result = self.mediator.run("SELECT id FROM orders WHERE id < 1")
        self.assertEqual(result["columns"], ["id"])
        self.assertEqual(result["rows"], [])
        self.assertFalse(result["truncated"])
        result = self.mediator.run("SELECT id FROM orders LIMIT 0")
        self.assertEqual(result["rows"], [])

    def test_parser_refuses_invalid_or_unsupported_queries(self):
        invalid = (
            "DELETE FROM orders", "SELECT id FROM orders; SELECT id FROM customers",
            "SELECT id FROM nonexistent", "SELECT nonexistent FROM orders",
            "SELECT id FROM orders o JOIN customers c ON o.customer_id = c.id",
            "SELECT * FROM orders LEFT JOIN customers ON orders.customer_id = customers.id",
            "SELECT read_csv('x') FROM orders", "SELECT id FROM orders WHERE id IN (SELECT id FROM customers)",
            "SELECT status, SUM(amount) FROM orders", "SELECT id FROM orders WHERE customer_id = 'текст'",
        )
        for sql in invalid:
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                parse_query(sql, self.tables)

    def test_http_query_catalog_and_history(self):
        client = create_app(self.mediator).test_client()
        with client.get("/") as page:
            self.assertEqual(page.status_code, 200)
        catalog = client.get("/api/catalog").get_json()
        self.assertEqual({table["name"] for table in catalog["tables"]}, {"orders", "customers", "products"})
        response = client.post("/api/query", json={"sql": DEFAULT_SQL})
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(len(payload["columns"]), 3)
        self.assertEqual(len(payload["alternatives"]), 3)
        self.assertEqual(client.get(f"/api/history/{payload['id']}").status_code, 200)
        self.assertEqual(client.post("/api/query", json={"sql": "SELECT 1"}).status_code, 400)


    def test_orders_join_products_can_run_in_sqlite_and_python(self):
        sql = (
            "SELECT p.category, COUNT(*) AS order_count FROM orders o "
            "JOIN products p ON o.product_id = p.id WHERE p.price >= 10000 "
            "GROUP BY p.category ORDER BY p.category"
        )
        parsed = parse_query(sql, self.tables)
        plans = self.optimizer.alternatives(parsed)
        self.assertEqual({plan.id for plan in plans}, {"ship-sqlite", "hash-python"})
        sqlite, python = [self.mediator.execute(parsed, plan) for plan in plans]
        self.assertEqual(sqlite, python)
        self.assertEqual(len(sqlite[1]), 3)

    def test_customers_can_join_csv_and_csv_can_aggregate(self):
        sql = (
            "SELECT c.id, p.category FROM customers c JOIN products p ON c.id = p.id "
            "ORDER BY c.id LIMIT 7"
        )
        parsed = parse_query(sql, self.tables)
        plans = self.optimizer.alternatives(parsed)
        self.assertEqual({plan.id for plan in plans}, {"ship-duckdb", "hash-python"})
        self.assertEqual(self.mediator.execute(parsed, plans[0]), self.mediator.execute(parsed, plans[1]))
        standalone = self.mediator.run("SELECT COUNT(*) AS total FROM products")
        self.assertEqual(standalone["rows"], [(5000,)])
        self.assertEqual(standalone["plan"]["id"], "local-csv")

    def test_preview_reads_five_rows_from_each_source(self):
        client = create_app(self.mediator).test_client()
        for name, metadata in self.tables.items():
            with self.subTest(table=name):
                response = client.get(f"/api/preview/{name}")
                self.assertEqual(response.status_code, 200)
                data = response.get_json()
                self.assertEqual(set(data["columns"]), set(metadata["columns"]))
                self.assertEqual(len(data["rows"]), 5)
                id_column = data["columns"].index("id")
                self.assertEqual([row[id_column] for row in data["rows"]], [1, 2, 3, 4, 5])
        self.assertEqual(client.get("/api/preview/missing").status_code, 404)

    def test_bootstrap_migrates_existing_orders_and_preserves_values(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "orders-v1.sqlite3"
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("""
                    CREATE TABLE orders (
                        id INTEGER PRIMARY KEY, customer_id INTEGER, order_date TEXT,
                        amount INTEGER, status TEXT
                    )
                """)
                db.execute("INSERT INTO orders VALUES (19, 1, '2024-01-03', 1900, 'новый')")
            first = Mediator(directory, customer_count=8)
            second = Mediator(directory, customer_count=8)
            for mediator in (first, second):
                products = mediator.run("SELECT COUNT(*) AS total FROM products")
                self.assertEqual(products["rows"], [(5000,)])
                orders = mediator.run("SELECT id, amount, product_id FROM orders")
                self.assertEqual(orders["rows"], [(19, 1900, 19)])


    def test_export_excel_preserves_types_and_writes_text_not_formulas(self):
        client = create_app(self.mediator).test_client()
        data = {"columns": ["город", "=1+2", "пусто"],
                "rows": [["Тула", 2, None], ["=2+2", 7.5, True], ["#N/A", 0, False]]}
        with client.post("/api/export", json=data) as response:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, REPORT_MIME)
            self.assertEqual(response.headers["Content-Disposition"], 'attachment; filename="query_result.xlsx"')
            book = load_workbook(BytesIO(response.data))
        try:
            sheet = book.active
            self.assertEqual(list(sheet.values), [tuple(data["columns"]), *map(tuple, data["rows"])])
            self.assertTrue(all(cell.font.bold for cell in sheet[1]))
            self.assertEqual((sheet["B1"].data_type, sheet["A3"].data_type, sheet["A4"].data_type), ("s", "s", "s"))
        finally:
            book.close()

    def test_export_rejects_malformed_rows_and_accepts_a_full_result(self):
        client = create_app(self.mediator).test_client()
        for data in ({"columns": [], "rows": []},
                     {"columns": ["id"], "rows": [[1, 2]]},
                     {"columns": ["id"], "rows": [[{"id": 1}]]},
                     {"columns": ["id"], "rows": [[1]] * 501}):
            with self.subTest(data=data), client.post("/api/export", json=data) as response:
                self.assertEqual(response.status_code, 400)
        data = {"columns": ["id", "описание"], "rows": [[n, "а" * 100] for n in range(500)]}
        with client.post("/api/export", json=data) as response:
            self.assertEqual(response.status_code, 200)
            book = load_workbook(BytesIO(response.data), read_only=True)
        try:
            self.assertEqual(book.active.max_row, 501)
        finally:
            book.close()


if __name__ == "__main__":
    unittest.main()
