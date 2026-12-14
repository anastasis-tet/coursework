"""Flask interface for the local federated query mediator."""

import argparse
import math
from io import BytesIO
import sqlite3
from pathlib import Path

import duckdb
from flask import Flask, jsonify, request, send_file
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font
from werkzeug.serving import make_server

from mediator import MAX_RESULT_ROWS, Mediator
from wrappers import SourceError

ROOT = Path(__file__).resolve().parent
REPORT_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def export_workbook(payload):
    if not isinstance(payload, dict):
        raise ValueError("Ожидается объект с полями columns и rows.")
    columns, rows = payload.get("columns"), payload.get("rows")
    if not isinstance(columns, list) or not 1 <= len(columns) <= 260 or not all(
        isinstance(value, str) for value in columns
    ):
        raise ValueError("Передайте список названий столбцов.")
    if not isinstance(rows, list) or len(rows) > MAX_RESULT_ROWS or any(
        not isinstance(row, list) or len(row) != len(columns) for row in rows
    ):
        raise ValueError("Каждая строка должна содержать столько же значений, сколько задано столбцов.")

    book = Workbook()
    sheet = book.active
    sheet.title = "Результат"
    bold = Font(bold=True)
    for row_index, row in enumerate([columns, *rows], start=1):
        for column_index, value in enumerate(row, start=1):
            if isinstance(value, str):
                if len(value) > 32767 or ILLEGAL_CHARACTERS_RE.search(value):
                    raise ValueError("Одно из текстовых значений выходит за ограничения Excel.")
            elif isinstance(value, float) and not math.isfinite(value):
                raise ValueError("Значения Excel должны быть конечными числами.")
            elif value is not None and type(value) not in (int, float, bool):
                raise ValueError("Допустимы строки, числа, логические и пустые значения.")
            if type(value) is int and abs(value) >= 10**15:
                value = str(value)
            cell = sheet.cell(row=row_index, column=column_index, value=value)
            if isinstance(value, str):
                # Spreadsheet text from query results should never become a formula.
                cell.data_type = "s"
            if row_index == 1:
                cell.font = bold
    stream = BytesIO()
    book.save(stream)
    stream.seek(0)
    return stream


def create_app(mediator):
    app = Flask(__name__, static_folder=str(ROOT / "static"))
    app.config.update(MAX_CONTENT_LENGTH=32_768)
    app.json.ensure_ascii = False

    @app.after_request
    def headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.before_request
    def local_origin():
        domain = request.host.split(":", 1)[0]
        foreign = request.headers.get("Origin")
        if domain not in ("127.0.0.1", "localhost") or (foreign and foreign != f"http://{request.host}"):
            return jsonify(error="Откройте приложение через его локальный адрес."), 403

    @app.errorhandler(413)
    def too_large(_error):
        return jsonify(error="Размер запроса превышает лимит."), 413

    @app.get("/")
    def index():
        return app.send_static_file("index.html")

    @app.get("/favicon.ico")
    def favicon():
        return "", 204

    @app.get("/api/catalog")
    def catalog():
        return jsonify(mediator.options())

    @app.get("/api/preview/<table_name>")
    def preview(table_name):
        try:
            result = mediator.preview(table_name)
        except (SourceError, sqlite3.Error, duckdb.Error):
            app.logger.exception("Source preview failed")
            return jsonify(error="Не удалось прочитать данные источника."), 502
        if result is None:
            return jsonify(error="Таблица отсутствует в каталоге."), 404
        return jsonify(result)

    @app.get("/api/history")
    def history():
        return jsonify(mediator.catalog.history())

    @app.get("/api/history/<int:identifier>")
    def history_entry(identifier):
        entry = mediator.catalog.history_entry(identifier)
        if entry is None:
            return jsonify(error="Запись отсутствует."), 404
        return jsonify(entry)

    @app.post("/api/export")
    def export():
        request.max_content_length = 16 * 1024 * 1024
        try:
            stream = export_workbook(request.get_json(silent=True))
        except (ValueError, RecursionError) as error:
            message = str(error) if isinstance(error, ValueError) else "Некорректный формат JSON."
            return jsonify(error=message), 400
        response = send_file(stream, mimetype=REPORT_MIME, as_attachment=True, download_name="query_result.xlsx")
        response.headers["Content-Disposition"] = 'attachment; filename="query_result.xlsx"'
        return response

    @app.post("/api/query")
    def query():
        try:
            payload = request.get_json(silent=True)
        except RecursionError:
            return jsonify(error="Некорректный формат JSON."), 400
        if not isinstance(payload, dict) or not isinstance(payload.get("sql"), str):
            return jsonify(error="Передайте запрос в поле sql."), 400
        try:
            return jsonify(mediator.run(payload["sql"]))
        except ValueError as error:
            return jsonify(error=str(error)), 400
        except (SourceError, sqlite3.Error, duckdb.Error):
            app.logger.exception("Database execution failed")
            return jsonify(error="Выбранный план не выполнен. Проверьте состояние источников."), 502

    return app


def main():
    parser = argparse.ArgumentParser(description="Локальный SQL-медиатор")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--data-dir", type=Path, default=ROOT / ".mediator-data")
    args = parser.parse_args()
    mediator = Mediator(args.data_dir)
    server = make_server("127.0.0.1", args.port, create_app(mediator), threaded=True)
    print(f"http://127.0.0.1:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
