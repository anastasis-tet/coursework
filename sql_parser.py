"""Parse a bounded, portable SELECT dialect and resolve references through the catalog."""

import re
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from catalog import TABLES, Table

NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}")
INTEGER = re.compile(r"[0-9]{1,12}")
AGGREGATES = (exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max)
COMPARISONS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)
SELECT_FIELDS = {"expressions", "from_", "joins", "where", "group", "order", "limit"}


@dataclass(frozen=True)
class Relation:
    table: Table
    alias: str


@dataclass
class LogicalQuery:
    tree: exp.Select
    relations: tuple[Relation, ...]
    columns: dict[str, dict[str, str]]
    pushed: dict[str, list]
    residual: list
    join_columns: tuple[str, str] | None
    limit: int | None
    operators: list[str]
    group_keys: tuple[tuple[str, str], ...]
    aggregate: bool

    def scan(self, relation):
        fields = [exp.column(name, table=relation.alias) for name in self.columns[relation.alias]]
        query = exp.select(*fields).from_(table_ref(relation.table.name, relation.alias))
        if self.pushed[relation.alias]:
            query = query.where(and_all(self.pushed[relation.alias]))
        return query

    def logical_steps(self):
        return {
            "operators": self.operators,
            "tables": [
                {
                    "table": rel.table.name, "alias": rel.alias, "source": rel.table.source,
                    "columns": list(self.columns[rel.alias]),
                    "filters": [item.sql() for item in self.pushed[rel.alias]],
                }
                for rel in self.relations
            ],
            "join": self.tree.args["joins"][0].args["on"].sql() if self.join_columns else None,
            "residual": [item.sql() for item in self.residual],
        }


def present(node):
    return {key for key, value in node.args.items() if value is not None and value is not False and value != []}


def validated_name(value):
    if not NAME.fullmatch(value):
        raise ValueError(f"Недопустимое имя «{value}». Используйте латиницу, цифры и подчёркивание.")
    return value.lower()


def table_ref(name, alias):
    return exp.Table(this=exp.to_identifier(name), alias=exp.TableAlias(this=exp.to_identifier(alias)))


def relation_for(node, catalog_tables):
    if not isinstance(node, exp.Table) or present(node) - {"this", "alias"} or not isinstance(node.this, exp.Identifier):
        raise ValueError("В FROM и JOIN укажите таблицу из каталога.")
    name = validated_name(node.name)
    if name not in catalog_tables or name not in TABLES:
        raise ValueError(f"Таблица «{name}» отсутствует в каталоге.")
    alias = validated_name(node.alias_or_name)
    if node.args.get("alias") and present(node.args["alias"]) != {"this"}:
        raise ValueError("Псевдоним таблицы не должен переименовывать её столбцы.")
    return Relation(TABLES[name], alias)


def as_column(node, relations):
    if not isinstance(node, exp.Column) or present(node) - {"this", "table"} or not isinstance(node.this, exp.Identifier):
        raise ValueError("Здесь ожидается имя столбца.")
    name = validated_name(node.name)
    alias = validated_name(node.table) if node.table else None
    matches = [
        rel for rel in relations if (alias is None or rel.alias == alias) and name in rel.table.columns
    ]
    if not matches:
        raise ValueError(f"Неизвестный столбец «{node.sql()}».")
    if len(matches) > 1:
        raise ValueError(f"Уточните, к какой таблице относится «{name}».")
    node.set("this", exp.to_identifier(name))
    node.set("table", exp.to_identifier(matches[0].alias))
    return matches[0].table.columns[name]


def value_type(node, relations):
    if isinstance(node, exp.Column):
        return as_column(node, relations)
    if isinstance(node, exp.Literal):
        if node.is_string:
            return "VARCHAR"
        if INTEGER.fullmatch(node.this):
            return "INTEGER"
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal) and not node.this.is_string:
        if INTEGER.fullmatch(node.this.this):
            return "INTEGER"
    raise ValueError("Поддерживаются столбцы, целые числа и строки в одинарных кавычках.")


def predicate(node, relations):
    if isinstance(node, (exp.And, exp.Or)):
        predicate(node.this, relations)
        predicate(node.expression, relations)
    elif isinstance(node, (exp.Paren, exp.Not)):
        predicate(node.this, relations)
    elif isinstance(node, COMPARISONS):
        if value_type(node.this, relations) != value_type(node.expression, relations):
            raise ValueError("В сравнении должны быть значения одного типа.")
    elif isinstance(node, exp.Is) and isinstance(node.expression, exp.Null):
        as_column(node.this, relations)
    elif isinstance(node, exp.In) and not present(node) - {"this", "expressions"} and node.expressions:
        kind = as_column(node.this, relations)
        if any(isinstance(item, exp.Column) or value_type(item, relations) != kind for item in node.expressions):
            raise ValueError("Список IN должен содержать однотипные литералы.")
    elif isinstance(node, exp.Between):
        kind = as_column(node.this, relations)
        if kind != value_type(node.args["low"], relations) or kind != value_type(node.args["high"], relations):
            raise ValueError("Границы BETWEEN должны совпадать по типу со столбцом.")
    else:
        raise ValueError("В WHERE поддерживаются сравнения, AND, OR, NOT, IN, BETWEEN и IS NULL.")


def and_terms(node):
    if isinstance(node, exp.Paren):
        return and_terms(node.this)
    if isinstance(node, exp.And):
        return and_terms(node.this) + and_terms(node.expression)
    return [node]


def and_all(terms):
    combined = terms[0].copy()
    for term in terms[1:]:
        combined = exp.and_(combined, term.copy())
    return combined


def projection(query, relations):
    expanded = []
    for item in query.expressions:
        if isinstance(item, exp.Star) or (isinstance(item, exp.Column) and item.is_star):
            star = item if isinstance(item, exp.Star) else item.this
            if present(star) or (isinstance(item, exp.Column) and present(item) - {"this", "table"}):
                raise ValueError("Поддерживаются только * и псевдоним.*.")
            prefix = validated_name(item.table) if isinstance(item, exp.Column) else None
            matching = [rel for rel in relations if prefix is None or rel.alias == prefix]
            if not matching:
                raise ValueError(f"Неизвестный псевдоним «{prefix}».")
            expanded.extend(exp.column(name, table=rel.alias) for rel in matching for name in rel.table.columns)
        else:
            expanded.append(item)

    output = []
    selected_columns = set()
    aliases = set()
    aggregated = False
    for item in expanded:
        explicit = isinstance(item, exp.Alias)
        value = item.this if explicit else item
        if isinstance(value, exp.Column):
            as_column(value, relations)
            selected_columns.add((value.table, value.name))
            default = value.name
        elif isinstance(value, AGGREGATES):
            allowed = {"this", "big_int"}
            if present(value) - allowed:
                raise ValueError("Агрегат принимает один столбец.")
            argument = value.this
            if isinstance(value, exp.Count) and isinstance(argument, exp.Star) and not present(argument):
                pass
            else:
                kind = as_column(argument, relations)
                if isinstance(value, (exp.Sum, exp.Avg)) and kind != "INTEGER":
                    raise ValueError("SUM и AVG требуют числовой столбец.")
            default = value.key
            aggregated = True
        else:
            value_type(value, relations)
            default = "value"
        label = validated_name(item.alias) if explicit else default
        if explicit and label in aliases:
            raise ValueError(f"Имя результата «{label}» уже занято.")
        suffix = 2
        while label in aliases:
            label = f"{default}_{suffix}"
            suffix += 1
        aliases.add(label)
        output.append(exp.alias_(value.copy(), label))
    if not output:
        raise ValueError("Укажите хотя бы один столбец в SELECT.")
    query.set("expressions", output)
    return selected_columns, aliases, aggregated


def parse_query(sql, catalog_tables):
    if not isinstance(sql, str) or not sql.strip() or len(sql) > 8_000:
        raise ValueError("Введите SELECT длиной до 8 000 символов.")
    try:
        expressions = sqlglot.parse(sql, read="sqlite")
    except (SqlglotError, RecursionError, ValueError) as error:
        raise ValueError("Не удалось разобрать SQL. Проверьте имена, кавычки и синтаксис.") from error
    if len(expressions) != 1 or not isinstance(expressions[0], exp.Select):
        raise ValueError("Допустим один запрос SELECT.")
    query = expressions[0]
    if sum(1 for _ in query.walk()) > 260 or present(query) - SELECT_FIELDS:
        raise ValueError("Поддерживаются SELECT, один INNER JOIN, WHERE, GROUP BY, ORDER BY и LIMIT.")
    from_ = query.args.get("from_")
    if from_ is None or present(from_) != {"this"}:
        raise ValueError("Укажите исходную таблицу после FROM.")
    left = relation_for(from_.this, catalog_tables)
    from_.set("this", table_ref(left.table.name, left.alias))
    relations = (left,)
    join_columns = None

    joins = query.args.get("joins") or []
    if joins:
        join = joins[0]
        if len(joins) != 1 or present(join) - {"this", "kind", "on"} or join.kind not in ("", "INNER"):
            raise ValueError("Поддерживается один INNER JOIN с условием равенства ключей.")
        right = relation_for(join.this, catalog_tables)
        if left.alias == right.alias:
            raise ValueError("Для соединяемых таблиц нужны разные псевдонимы.")
        relations = (left, right)
        join.set("this", table_ref(right.table.name, right.alias))
        on = join.args.get("on")
        if not isinstance(on, exp.EQ):
            raise ValueError("Условие JOIN должно иметь вид таблица.ключ = таблица.ключ.")
        first, second = on.this, on.expression
        if as_column(first, relations) != as_column(second, relations) or first.table == second.table:
            raise ValueError("В JOIN сравниваются однотипные столбцы разных таблиц.")
        join_columns = (first.name, second.name) if first.table == left.alias else (second.name, first.name)
        if left.table.primary_key != join_columns[0] and right.table.primary_key != join_columns[1]:
            raise ValueError("Одна сторона JOIN должна использовать первичный ключ id.")

    selected, aliases, aggregate = projection(query, relations)
    group = query.args.get("group")
    grouped = []
    if group:
        if present(group) != {"expressions"}:
            raise ValueError("Укажите после GROUP BY обычные столбцы.")
        for item in group.expressions:
            as_column(item, relations)
            grouped.append((item.table, item.name))
    if (group or aggregate) and not selected <= set(grouped):
        raise ValueError("Столбцы SELECT без агрегата должны входить в GROUP BY.")

    order = query.args.get("order")
    if order:
        if present(order) != {"expressions"}:
            raise ValueError("Укажите после ORDER BY столбцы или их имена в результате.")
        for item in order.expressions:
            value = item.this
            if not isinstance(value, exp.Column):
                raise ValueError("В ORDER BY нужны столбцы или псевдонимы столбцов результата.")
            if not value.table and value.name.lower() in aliases:
                value.set("this", exp.to_identifier(value.name.lower()))
            else:
                as_column(value, relations)
                if (group or aggregate) and (value.table, value.name) not in grouped:
                    raise ValueError("При агрегации сортируйте по группе или псевдониму агрегата.")

    limit = query.args.get("limit")
    limit_count = None
    if limit is not None:
        value = limit.expression
        if present(limit) != {"expression"} or not isinstance(value, exp.Literal) or value.is_string:
            raise ValueError("LIMIT должен содержать неотрицательное целое число.")
        if not INTEGER.fullmatch(value.this):
            raise ValueError("LIMIT должен содержать неотрицательное целое число.")
        limit_count = int(value.this)

    pushed = {rel.alias: [] for rel in relations}
    residual = []
    where = query.args.get("where")
    if where:
        predicate(where.this, relations)
        for term in and_terms(where.this):
            dependencies = {column.table for column in term.find_all(exp.Column)}
            if len(dependencies) == 1:
                pushed[dependencies.pop()].append(term)
            else:
                residual.append(term)

    referenced = {(column.table, column.name) for column in query.find_all(exp.Column)}
    columns = {
        rel.alias: {
            name: kind for name, kind in rel.table.columns.items() if (rel.alias, name) in referenced
        } or {rel.table.primary_key: rel.table.columns[rel.table.primary_key]}
        for rel in relations
    }
    operators = ["SCAN"]
    for enabled, name in ((joins, "INNER JOIN"), (where, "FILTER"), (group or aggregate, "AGGREGATE"),
                          (True, "PROJECT"), (order, "ORDER BY"), (limit, "LIMIT")):
        if enabled:
            operators.append(name)
    return LogicalQuery(query, relations, columns, pushed, residual, join_columns, limit_count,
                        operators, tuple(grouped), aggregate)
