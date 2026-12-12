# /// script
# requires-python = ">=3.10"
# dependencies = ["flask", "pymysql"]
# ///
"""Bioprocess DB web app: browse cultivation runs stored in MySQL (bioprocess_db).

Pages:
    /            home: title, about, database statistics, run search
    /run/<id>    one run: metadata, instruments, samples, chart

Reads only; it never writes to the database. Connection settings come from
environment variables so no password ends up in git:
    DB_HOST (default 127.0.0.1)  DB_PORT (3306)  DB_NAME (bioprocess_db)
    DB_USER (root)               DB_PASSWORD (empty)
    FLASK_PORT (5000)

Run:  DB_PASSWORD=... uv run webapp/app.py     then open http://127.0.0.1:5000
"""

import os

import pymysql
from flask import Flask, abort, render_template, request

# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------
DB_CONFIG = {
    "host": os.environ.get("DB_HOST", "127.0.0.1"),
    "port": int(os.environ.get("DB_PORT", "3306")),   # MySQL default port
    "database": os.environ.get("DB_NAME", "bioprocess_db"),
    "user": os.environ.get("DB_USER", "root"),
    "password": os.environ.get("DB_PASSWORD", ""),
}
# Flask default port. On macOS the AirPlay Receiver can hold 5000: then start
# with FLASK_PORT=5001 (or switch AirPlay Receiver off in System Settings).
PORT = int(os.environ.get("FLASK_PORT", "5000"))

app = Flask(__name__)


# ----------------------------------------------------------------------------
# Database helpers
# ----------------------------------------------------------------------------
def query(sql: str, params: tuple = ()) -> list[dict]:
    """Run one SELECT and return the rows as dicts.

    `params` are passed separately to the driver, never pasted into the SQL
    string: the driver escapes them, which prevents SQL injection.
    A new connection per call is slow in theory but fine for a demo app.
    """
    connection = pymysql.connect(**DB_CONFIG, cursorclass=pymysql.cursors.DictCursor)
    try:
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            return list(cursor.fetchall())
    finally:
        connection.close()


def database_stats() -> dict:
    """Row counts shown on the home page (one query, several sub-selects)."""
    return query("""
        SELECT (SELECT COUNT(*) FROM run)                AS runs,
               (SELECT COUNT(*) FROM cell_line)          AS cell_lines,
               (SELECT COUNT(*) FROM sample)             AS samples,
               (SELECT COUNT(*) FROM sample_measurement) AS sample_values,
               (SELECT COUNT(*) FROM online_measurement) AS online_values,
               (SELECT COUNT(*) FROM raman_spectrum)     AS raman_spectra
    """)[0]


def search_runs(text: str) -> list[dict]:
    """Runs whose name, operator, mode or cell line contains `text` (all runs if empty)."""
    pattern = f"%{text}%"
    return query("""
        SELECT r.id, r.name, r.operator, r.mode, r.start_time, r.end_time,
               c.name AS cell_line
        FROM run r
        JOIN cell_line c ON c.id = r.cell_line_id
        WHERE r.name LIKE %s OR r.operator LIKE %s OR r.mode LIKE %s OR c.name LIKE %s
        ORDER BY r.start_time
    """, (pattern, pattern, pattern, pattern))


# ----------------------------------------------------------------------------
# Routes
# ----------------------------------------------------------------------------
@app.route("/")
def home():
    """Home page: about text, statistics and the run search (?q=...)."""
    text = request.args.get("q", "").strip()
    return render_template("index.html", stats=database_stats(),
                           runs=search_runs(text), q=text)


@app.route("/run/<int:run_id>")
def run_page(run_id: int):
    """Result page for one run: metadata, cell line link-out, instruments used."""
    rows = query("""
        SELECT r.*, c.name AS cell_line, c.cellosaurus_id, c.species
        FROM run r JOIN cell_line c ON c.id = r.cell_line_id
        WHERE r.id = %s
    """, (run_id,))
    if not rows:
        abort(404)
    instruments = query("""
        SELECT i.name, i.kind, ri.note
        FROM run_instrument ri JOIN instrument i ON i.id = ri.instrument_id
        WHERE ri.run_id = %s ORDER BY i.kind, i.name
    """, (run_id,))
    return render_template("run.html", run=rows[0], instruments=instruments)


def main() -> None:
    """Start the development server (local only)."""
    app.run(host="127.0.0.1", port=PORT, debug=True)


if __name__ == "__main__":
    main()
