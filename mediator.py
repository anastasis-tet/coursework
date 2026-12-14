"""Coordinate catalog resolution, physical planning, execution and logging."""

from contextlib import closing
from pathlib import Path
from time import perf_counter_ns

from sqlglot import exp

from catalog import Catalog, TABLES
from planner import Optimizer
from sql_parser import parse_query, table_ref
from wrappers import SQLiteWrapper, bootstrap, collect_stats, hash_join, probe_python, probe_wrapper

MAX_RESULT_ROWS = 500
DEFAULT_SQL = """SELECT c.city, COUNT(*) AS order_count, SUM(o.amount) AS total_amount
FROM orders AS o
JOIN customers AS c ON o.customer_id = c.id
WHERE o.status = 'оплачен' AND c.segment = 'бизнес'
GROUP BY c.city
ORDER BY total_amount DESC, c.city ASC;"""


class Mediator:
    def __init__(self, path, order_count=36_000, customer_count=2_400):
        directory = Path(path)
        self.wrappers = bootstrap(directory, order_count, customer_count)
        self.catalog = Catalog(directory / "mediator.sqlite3")
        stats = {table.name: collect_stats(table, self.wrappers[table.source]) for table in TABLES.values()}
        samples = {
            table.source: probe_wrapper(self.wrappers[table.source], table)
            for table in TABLES.values()
        }
        samples["python"] = probe_python()
        self.catalog.refresh(stats, samples)

    def options(self):
        sources, tables = self.catalog.snapshot()
        return {
            "sources": list(sources.values()),
            "tables": [{"name": name, **details} for name, details in tables.items()],
            "default_sql": DEFAULT_SQL,
            "result_limit": MAX_RESULT_ROWS,
        }

    def preview(self, table_name):
        _, tables = self.catalog.snapshot()
        if table_name not in tables or table_name not in TABLES:
            return None
        source = self.wrappers[tables[table_name]["source_id"]]
        columns, rows = source.preview(TABLES[table_name])
        return {"columns": columns, "rows": rows}

    def run(self, sql):
        sources, tables = self.catalog.snapshot()
        query = parse_query(sql, tables)
        alternatives = Optimizer(sources, tables).alternatives(query)
        if not alternatives:
            raise ValueError("Для этого запроса нет плана, поддерживаемого источниками.")
        chosen = alternatives[0]
        started = perf_counter_ns()
        columns, rows = self.execute(query, chosen)
        actual_ms = round((perf_counter_ns() - started) / 1_000_000, 4)
        truncated = len(rows) > MAX_RESULT_ROWS
        rows = rows[:MAX_RESULT_ROWS]
        public_plans = [plan.public() for plan in alternatives]
        selected = public_plans[0]
        identifier = self.catalog.save(sql, selected, public_plans, actual_ms, len(rows), truncated)
        return {
            "id": identifier,
            "columns": columns, "rows": rows, "truncated": truncated,
            "actual_ms": actual_ms, "plan": selected, "alternatives": public_plans,
            "logical": query.logical_steps(),
        }

    def execute(self, query, plan):
        tree = query.tree.copy()
        requested = query.limit if query.limit is not None else MAX_RESULT_ROWS + 1
        tree = tree.limit(min(requested, MAX_RESULT_ROWS + 1))
        if plan.id == "hash-python":
            return self.execute_hash(query, tree)

        engine = self.wrappers[plan.destination]
        with closing(engine.connect()) as connection:
            if plan.id.startswith("ship-"):
                index = next(i for i, rel in enumerate(query.relations) if rel.table.source != plan.destination)
                remote = query.relations[index]
                rows = self.wrappers[remote.table.source].scan(query.scan(remote))
                engine.stage(connection, "_federated_input", query.columns[remote.alias], rows)
                node = tree.args["from_"] if index == 0 else tree.args["joins"][0]
                node.set("this", table_ref("_federated_input", remote.alias))
            return engine.execute(connection, tree)

    def execute_hash(self, query, tree):
        left, right = query.relations
        left_cols = list(query.columns[left.alias])
        right_cols = list(query.columns[right.alias])
        left_rows = self.wrappers[left.table.source].scan(query.scan(left))
        right_rows = self.wrappers[right.table.source].scan(query.scan(right))
        left_key, right_key = query.join_columns
        if len(left_rows) < len(right_rows):
            rows = (
                item[len(right_cols):] + item[:len(right_cols)]
                for item in hash_join(right_rows, left_rows, right_cols.index(right_key), left_cols.index(left_key))
            )
        else:
            rows = hash_join(left_rows, right_rows, left_cols.index(left_key), right_cols.index(right_key))

        refs = [(rel.alias, name, kind) for rel in query.relations for name, kind in query.columns[rel.alias].items()]
        mapping = {(alias, name): f"_c{index}" for index, (alias, name, _) in enumerate(refs)}
        schema = {mapping[alias, name]: kind for alias, name, kind in refs}
        tree.set("from_", exp.From(this=exp.to_table("_joined")))
        tree.set("joins", None)

        def remap(node):
            if isinstance(node, exp.Column) and node.table:
                return exp.column(mapping[node.table, node.name])
            return node

        rewritten = tree.transform(remap)
        memory = SQLiteWrapper(None)
        with closing(memory.connect()) as db:
            memory.stage(db, "_joined", schema, rows)
            return memory.execute(db, rewritten)
