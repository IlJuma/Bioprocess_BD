# /// script
# requires-python = ">=3.10"
# dependencies = ["flask", "pymysql"]
# ///
"""Bioprocess DB web app: browse cultivation runs stored in MySQL (bioprocess_db).

Pages:
    /            home: title, about, database statistics, run search
    /run/<id>    one run: metadata, Cellosaurus link, instruments, chart of
                 one variable (?var=<variable id>), sample table

Reads only; it connects as bpdb_app, a user with the read-only role
bpdb_reader (see roles.sql). Connection settings come from environment
variables so no password ends up in git:
    DB_HOST (default 127.0.0.1)  DB_PORT (3306)  DB_NAME (bioprocess_db)
    DB_USER (bpdb_app)           DB_PASSWORD (empty)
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
    "user": os.environ.get("DB_USER", "bpdb_app"),     # read-only, see roles.sql
    "password": os.environ.get("DB_PASSWORD", ""),
}
# Flask default port. On macOS the AirPlay Receiver can hold 5000: then start
# with FLASK_PORT=5001 (or switch AirPlay Receiver off in System Settings).
PORT = int(os.environ.get("FLASK_PORT", "5000"))

# Variable plotted when the run page opens: cell growth is the first thing a
# bioprocess engineer looks at.
DEFAULT_VARIABLE = "viable_cell_density"

# Columns of the sample table on the run page: (variable name, header).
SAMPLE_TABLE_COLUMNS = [
    ("viable_cell_density", "VCD [1e6 cells/mL]"),
    ("viability",           "Viability [%]"),
    ("glucose",             "Glucose [g/L]"),
    ("lactate",             "Lactate [g/L]"),
    ("titer",               "Titer [g/L]"),
]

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


def run_variables(run_id: int) -> list[dict]:
    """Variables that have at least one value in this run (offline or online)."""
    return query("""
        SELECT v.id, v.name, v.unit, i.name AS instrument
        FROM variable v JOIN instrument i ON i.id = v.instrument_id
        WHERE v.id IN (SELECT sm.variable_id
                       FROM sample_measurement sm JOIN sample s ON s.id = sm.sample_id
                       WHERE s.run_id = %s)
           OR v.id IN (SELECT variable_id FROM online_measurement WHERE run_id = %s)
        ORDER BY i.kind DESC, v.name
    """, (run_id, run_id))


def variable_series(run_id: int, variable_id: int) -> dict[str, list[dict]]:
    """Time series of one variable, split by where it was measured.

    Returns {location: [{"x": days since start, "y": value}, ...]}, where
    location is reactor / harvest (samples) or online (hourly means).
    """
    rows = query("""
        SELECT s.location AS location,
               TIMESTAMPDIFF(SECOND, r.start_time, s.taken_at) / 86400 AS day,
               sm.value
        FROM sample s
        JOIN sample_measurement sm ON sm.sample_id = s.id
        JOIN run r ON r.id = s.run_id
        WHERE s.run_id = %s AND sm.variable_id = %s
        UNION ALL
        SELECT 'online', TIMESTAMPDIFF(SECOND, r.start_time, om.time) / 86400, om.value
        FROM online_measurement om JOIN run r ON r.id = om.run_id
        WHERE om.run_id = %s AND om.variable_id = %s
        ORDER BY location, day
    """, (run_id, variable_id, run_id, variable_id))
    series: dict[str, list[dict]] = {}
    for row in rows:
        series.setdefault(row["location"], []).append(
            {"x": round(float(row["day"]), 3), "y": row["value"]})
    return series


def sample_table(run_id: int) -> list[dict]:
    """One row per sample, one column per variable in SAMPLE_TABLE_COLUMNS.

    The long table (one row per value) is pivoted in SQL with conditional
    aggregation: MAX(CASE WHEN variable = x THEN value END) per column.
    The column names come from our own config, never from the user.
    """
    pivot = ",\n".join(
        f"MAX(CASE WHEN v.name = '{name}' THEN sm.value END) AS `{name}`"
        for name, _ in SAMPLE_TABLE_COLUMNS)
    return query(f"""
        SELECT s.label, s.taken_at, s.location,
               {pivot}
        FROM sample s
        JOIN sample_measurement sm ON sm.sample_id = s.id
        JOIN variable v ON v.id = sm.variable_id
        WHERE s.run_id = %s
        GROUP BY s.id
        ORDER BY s.taken_at
    """, (run_id,))


@app.route("/run/<int:run_id>")
def run_page(run_id: int):
    """Result page for one run: metadata + Cellosaurus link, instruments,
    chart of one variable (?var=<id>) and the sample table."""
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

    variables = run_variables(run_id)
    chosen = next((v for v in variables if str(v["id"]) == request.args.get("var")), None)
    chosen = chosen or next((v for v in variables if v["name"] == DEFAULT_VARIABLE), None)
    chosen = chosen or (variables[0] if variables else None)
    series = variable_series(run_id, chosen["id"]) if chosen else {}

    return render_template("run.html", run=rows[0], instruments=instruments,
                           variables=variables, chosen=chosen, series=series,
                           samples=sample_table(run_id), columns=SAMPLE_TABLE_COLUMNS)


def main() -> None:
    """Start the development server (local only)."""
    app.run(host="127.0.0.1", port=PORT, debug=True)


if __name__ == "__main__":
    main()
