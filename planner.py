"""Generate executable alternatives and estimate all costs in milliseconds."""

from dataclasses import dataclass
from math import log2, prod

from sqlglot import exp


def clipped(value):
    return min(1.0, max(0.0, value))


def literal(node):
    if isinstance(node, exp.Literal):
        return node.this if node.is_string else int(node.this)
    if isinstance(node, exp.Neg):
        return -int(node.this.this)
    return None


def fraction(node, stats, rows):
    if isinstance(node, exp.Paren):
        return fraction(node.this, stats, rows)
    if isinstance(node, exp.Not):
        return 1 - fraction(node.this, stats, rows)
    if isinstance(node, (exp.And, exp.Or)):
        left = fraction(node.this, stats, rows)
        right = fraction(node.expression, stats, rows)
        return left * right if isinstance(node, exp.And) else left + right - left * right
    if isinstance(node, exp.Is):
        return 0.0
    if isinstance(node, exp.In):
        return clipped(sum(equality(stats[node.this.name], value, rows)
                           for value in {literal(item) for item in node.expressions}))
    if isinstance(node, exp.Between):
        return clipped(fraction(exp.LTE(this=node.this.copy(), expression=node.args["high"].copy()), stats, rows)
                       - fraction(exp.LT(this=node.this.copy(), expression=node.args["low"].copy()), stats, rows))
    if not isinstance(node.this, exp.Column) or isinstance(node.expression, exp.Column):
        return .5
    info = stats[node.this.name]
    value = literal(node.expression)
    if isinstance(node, (exp.EQ, exp.NEQ)):
        equal = equality(info, value, rows)
        return equal if isinstance(node, exp.EQ) else 1 - equal
    if isinstance(value, int) and isinstance(info["min"], int):
        low, high = info["min"], info["max"]
        lower = clipped((value - low) / (high - low + 1))
        inclusive = clipped((value - low + 1) / (high - low + 1))
        return {exp.LT: lower, exp.LTE: inclusive, exp.GTE: 1 - lower, exp.GT: 1 - inclusive}[type(node)]
    return .33


def equality(info, value, rows):
    if info["values"] is not None:
        return info["values"].get(value, 0) / max(1, rows)
    if value is not None and info["min"] is not None and not info["min"] <= value <= info["max"]:
        return 0.0
    return 1 / max(1, info["distinct"])


@dataclass
class Plan:
    id: str
    label: str
    executor: str
    destination: str
    steps: list[dict]
    cost_parts: dict[str, float]

    @property
    def cost(self):
        return sum(self.cost_parts.values())

    def public(self):
        return {
            "id": self.id, "label": self.label, "executor": self.executor, "destination": self.destination,
            "estimated_ms": round(self.cost, 4), "steps": self.steps,
            "cost_parts": {name: round(value, 4) for name, value in self.cost_parts.items()},
        }


def step(operator, engine, detail, rows=None, children=None):
    result = {"operator": operator, "engine": engine, "detail": detail, "children": children or []}
    if rows is not None:
        result["rows"] = round(rows)
    return result


class Optimizer:
    def __init__(self, sources, tables):
        self.sources = sources
        self.tables = tables

    def supports(self, source, *operations):
        capabilities = {item["id"] for item in self.sources[source]["capabilities"]}
        return set(operations) <= capabilities

    def profile(self, source):
        return self.sources[source]["calibration"]

    def cardinality(self, query, rel):
        stats = self.tables[rel.table.name]["stats"]
        return stats["rows"] * prod(fraction(node, stats["columns"], stats["rows"])
                                    for node in query.pushed[rel.alias])

    def scan_cost(self, query, rel):
        base = self.tables[rel.table.name]["rows"]
        profile = self.profile(rel.table.source)
        width = .35 + .65 * len(query.columns[rel.alias]) / len(rel.table.columns)
        return base * profile["scan_ms_per_row"] * width

    def scan_step(self, query, rel, rows):
        detail = f"{rel.table.name} AS {rel.alias}"
        if query.pushed[rel.alias]:
            return step("Фильтр в источнике", rel.table.source,
                        " AND ".join(node.sql() for node in query.pushed[rel.alias]), rows,
                        [step("Чтение таблицы", rel.table.source, detail, self.tables[rel.table.name]["rows"])])
        return step("Чтение таблицы", rel.table.source, detail, rows)

    def finish_cost(self, query, source, rows):
        profile = self.profile(source)
        per_row = profile["join_ms_per_row"]
        cost = rows * per_row * (.2 + .65 * bool(query.group_keys or query.aggregate))
        if query.tree.args.get("order"):
            cost += rows * log2(max(2, rows)) * per_row * .09
        return cost

    def finish_step(self, query, source, input_step, rows):
        operators = []
        if query.residual:
            operators.append("Фильтр после соединения")
        if query.group_keys or query.aggregate:
            operators.append("Агрегация")
        operators.append("Проекция")
        if query.tree.args.get("order"):
            operators.append("Сортировка")
        if query.limit is not None:
            operators.append(f"LIMIT {query.limit}")
        if query.group_keys:
            groups = prod(self.tables[rel.table.name]["stats"]["columns"][column]["distinct"]
                          for alias, column in query.group_keys for rel in query.relations if rel.alias == alias)
            rows = min(rows, groups)
        elif query.aggregate:
            rows = 1
        if query.limit is not None:
            rows = min(rows, query.limit)
        output = step("Результат", source, " → ".join(operators), rows, [input_step])
        return step("Возврат строк", "python", "Передача результата в веб-интерфейс", min(rows, 500), [output])

    def join_rows(self, query, left_rows, right_rows):
        left, right = query.relations
        left_key, right_key = query.join_columns
        left_distinct = self.tables[left.table.name]["stats"]["columns"][left_key]["distinct"]
        right_distinct = self.tables[right.table.name]["stats"]["columns"][right_key]["distinct"]
        result = left_rows * right_rows / max(1, left_distinct, right_distinct)
        if left_key == left.table.primary_key:
            result = min(result, right_rows)
        if right_key == right.table.primary_key:
            result = min(result, left_rows)
        return result

    def alternatives(self, query):
        rows = [self.cardinality(query, rel) for rel in query.relations]
        scans = [self.scan_step(query, rel, count) for rel, count in zip(query.relations, rows)]
        reads = sum(self.scan_cost(query, rel) for rel in query.relations)
        base_ops = ["scan"]
        if any(query.pushed.values()) or query.residual:
            base_ops.append("filter")
        if query.group_keys or query.aggregate:
            base_ops.append("aggregate")
        if query.tree.args.get("order"):
            base_ops.append("sort")
        source_ids = {rel.table.source for rel in query.relations}
        if len(source_ids) == 1:
            source = next(iter(source_ids))
            if source == "csv":
                if not self.supports(source, "scan", "filter") or not self.supports("python", "final_sql"):
                    return []
                work = self.join_rows(query, *rows) if query.join_columns else rows[0]
                operation = step("Обработка в SQLite в памяти", "python",
                                 "Данные загружены из CSV через pandas", work, scans)
                return [Plan("local-csv", "Обработка CSV в медиаторе", "python", source,
                             [self.finish_step(query, "python", operation, work)], {
                                 "Загрузка файла": self.profile(source)["startup_ms"],
                                 "Чтение": reads,
                                 "Обработка": self.finish_cost(query, "sqlite", work)
                                 + (sum(rows) * self.profile("sqlite")["join_ms_per_row"]
                                    if query.join_columns else 0),
                             })]
            required = [*base_ops, "join"] if query.join_columns else base_ops
            if not self.supports(source, *required):
                return []
            profile = self.profile(source)
            work = self.join_rows(query, *rows) if query.join_columns else rows[0]
            input_step = step("INNER JOIN", source, "Соединение внутри источника", work, scans) if query.join_columns else scans[0]
            return [Plan(f"direct-{source}", f"Выполнение в {self.sources[source]['label']}", source, source,
                         [self.finish_step(query, source, input_step, work)], {
                             "Соединения и запуск": profile["startup_ms"],
                             "Чтение": reads,
                             "Обработка": self.finish_cost(query, source, work)
                             + (sum(rows) * profile["join_ms_per_row"] if query.join_columns else 0),
                         })]

        results = []
        work = self.join_rows(query, *rows)
        condition = query.tree.args["joins"][0].args["on"].sql()
        for index, local in enumerate(query.relations):
            source = local.table.source
            remote_index = 1 - index
            remote = query.relations[remote_index]
            remote_source = remote.table.source
            if not self.supports(source, *base_ops, "join", "stage") or not self.supports(remote_source, "scan", "filter"):
                continue
            profile = self.profile(source)
            remote_profile = self.profile(remote_source)
            remote_width = .4 + .6 * len(query.columns[remote.alias]) / len(remote.table.columns)
            transferred = rows[remote_index] * remote_width
            transfer = step("Временная таблица", source,
                            f"Перенос {remote.table.name} из {self.sources[remote_source]['label']}", rows[remote_index],
                            [scans[remote_index]])
            joined = step("INNER JOIN", source, condition, work, [scans[index], transfer])
            results.append(Plan(f"ship-{source}", f"Соединение в {self.sources[source]['label']}", source, source,
                                [self.finish_step(query, source, joined, work)], {
                                    "Соединения и запуск": profile["startup_ms"] + remote_profile["startup_ms"] + .18,
                                    "Чтение": reads,
                                    "Передача и загрузка": profile["stage_setup_ms"]
                                    + transferred * (profile["stage_ms_per_row"] + remote_profile["scan_ms_per_row"] * .3),
                                    "Соединение": sum(rows) * profile["join_ms_per_row"],
                                    "Формирование результата": self.finish_cost(query, source, work),
                                }))
        if self.supports("python", "hash_join", "final_sql") and all(
            self.supports(source, "scan", "filter") for source in source_ids
        ):
            profile = self.profile("python")
            joined = step("Хеш-соединение", "python", condition, work, scans)
            materialize = step("Локальная таблица результата JOIN", "python", "Передача в SQLite в памяти", work, [joined])
            results.append(Plan("hash-python", "Хеш-соединение в Python", "python", "python",
                                [self.finish_step(query, "python", materialize, work)], {
                                    "Соединения и запуск": sum(self.profile(source)["startup_ms"] for source in source_ids)
                                    + profile["startup_ms"],
                                    "Чтение": reads,
                                    "Передача строк медиатору": sum(rows) * .00012,
                                    "Хеш-соединение": sum(rows) * profile["join_ms_per_row"],
                                    "Формирование результата": work * profile["stage_ms_per_row"]
                                    + self.finish_cost(query, "sqlite", work),
                                }))
        return sorted(results, key=lambda plan: (plan.cost, plan.id))
