# /// script
# requires-python = ">=3.10"
# dependencies = ["flask", "pymysql", "spc-io", "numpy", "scipy"]
# ///
"""Bioprocess DB web app: browse cultivation runs stored in MySQL (bioprocess_db).

Pages:
    /            home: title, about, database statistics, run search
    /run/<id>    one run: metadata, Cellosaurus link, instruments, a process
                 view (?view=<key>: stacked panels of related variables), chart
                 of up to 4 variables (?var=<id> repeated), sample table
    /run/<id>/raman   Raman spectra of one run, one per day overlaid
                 (?location=reactor|harvest, ?from=<n>&to=<n> day range,
                 ?prep=raw|sg|snv preprocessing, for sg also
                 ?window=<points>&order=<n>&deriv=0|1|2)
    /help        how to use the pages above
    /contact     who maintains the database (CONTACTS in the config)

Reads only; it connects as bpdb_app, a user with the read-only role
bpdb_reader (see roles.sql). Connection settings come from environment
variables so no password ends up in git:
    DB_HOST (default 127.0.0.1)  DB_PORT (3306)  DB_NAME (bioprocess_db)
    DB_USER (bpdb_app)           DB_PASSWORD (empty)
    They can also be written in DB/.env (git-ignored), one KEY=value per line.
    FLASK_PORT (5001)
    RAMAN_RAW_DIR (../app/data_example/Perfusion_run1): folder the
                 raman_spectrum.file_path values are relative to. Without
                 it the daily reactor spectra come from csv/raman_intensity.csv

Run:  uv run webapp/app.py     then open http://127.0.0.1:5001
"""

import os
from datetime import date
from functools import cache
from pathlib import Path

import numpy as np
import pymysql
import spc_io
from flask import Flask, abort, render_template, request
from scipy.signal import savgol_filter

# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------
# Local secrets file (DB/.env, git-ignored): lines like DB_PASSWORD=... so the
# app starts with a plain `uv run webapp/app.py`. Variables already set in the
# shell win over the file.
ENV_FILE = Path(__file__).resolve().parents[1] / ".env"


def load_env_file(path: Path) -> None:
    """Copy KEY=value lines of a .env file into os.environ (no overwrite).

    Written by hand instead of adding python-dotenv: ten lines, one less
    dependency. Blank lines and # comments are skipped.
    """
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


load_env_file(ENV_FILE)

DB_CONFIG = {
    "host": os.environ.get("DB_HOST", "127.0.0.1"),
    "port": int(os.environ.get("DB_PORT", "3306")),   # MySQL default port
    "database": os.environ.get("DB_NAME", "bioprocess_db"),
    "user": os.environ.get("DB_USER", "bpdb_app"),     # read-only, see roles.sql
    "password": os.environ.get("DB_PASSWORD", ""),
}
# 5001, not Flask's usual 5000: on macOS the AirPlay Receiver holds 5000.
PORT = int(os.environ.get("FLASK_PORT", "5001"))

# Run search filters. The values mirror the ENUM of run.mode in schema.sql.
RUN_MODES = ["batch", "fed-batch", "perfusion"]

# Variable of the single-variable chart when the run page opens. Glucose is
# in none of the PROCESS_VIEWS, so the page never draws the same curve twice
# (viable cell density is already the first panel of the default view).
DEFAULT_VARIABLE = "glucose"
# The compare chart shows up to this many variables at once. Four = one per
# colour of the first four palette slots; beyond that the panels get crowded.
MAX_COMPARE = 4

# The DB stores only the path of each .spc file (relative to the raw-data
# folder); the app reads the file itself. Only run 1 has Raman data.
RAMAN_RAW_DIR = Path(os.environ.get(
    "RAMAN_RAW_DIR",
    Path(__file__).resolve().parents[2] / "app" / "data_example" / "Perfusion_run1"))
# Fallback when the .spc files are absent: the daily reactor spectra exported
# by export_csv.py (spectrum_id, raman_shift, intensity).
RAMAN_CSV = Path(__file__).resolve().parents[1] / "csv" / "raman_intensity.csv"
# The daily spectrum shown is the one closest to the daily sample (07:00 UTC,
# ~09:00 local), so it can be compared with that day's offline values.
RAMAN_DAILY_HOUR_UTC = 7

# Spectral preprocessing, applied to each spectrum on its own. key -> menu label.
RAMAN_PREPROCESSING = {"raw": "Raw", "sg": "Savitzky-Golay", "snv": "SNV"}

# Savitzky-Golay: fit a polynomial of order `order` in a sliding window of
# `window` points and keep its value (deriv 0) or its derivative (1, 2) at the
# centre. The user sets the three values; these are the defaults and bounds.
# Default window 15: the spectra have 1 point per cm-1, so 15 points = 15 cm-1,
# narrower than most Raman bands of an aqueous culture (~10-30 cm-1 wide), so
# peaks are not flattened, wide enough to average out the pixel noise. Window
# 15 / order 2 / 1st derivative is a common starting point, not a universal
# optimum: Rinnan et al. 2009, TrAC 28:1201, doi:10.1016/j.trac.2009.07.007.
SG_DEFAULT = {"window": 15, "order": 2, "deriv": 1}
# Window: >= 5 so an order-2 or higher fit has points to average; <= 101
# (101 cm-1) because beyond that the window is wider than the bands and
# flattens them. Order <= 5: higher orders follow the noise instead of
# smoothing it. Deriv <= 2: the derivatives used in spectroscopy (Rinnan 2009).
SG_BOUNDS = {"window": (5, 101), "order": (1, 5), "deriv": (0, 2)}

# Process views: related variables shown as stacked panels sharing the time
# axis (one y-axis per panel: the variables have different units).
# key -> (title, explanation, variable names). Variables a run lacks are skipped.
PROCESS_VIEWS = {
    "growth": ("Cell growth",
               "Viable cell density, viability and cell size from the Nova.",
               ["viable_cell_density", "viability", "cell_diameter"]),
    "oxygen": ("Oxygen control",
               "pO2 is held at its setpoint by a cascade: air at a fixed flow, "
               "then pure O2 is added as the cells consume more oxygen.",
               ["pO2", "o2_flow", "air_flow", "stirrer_speed"]),
    "ph": ("pH control",
           "CO2 dissolves as carbonic acid and pulls the pH down; lactate "
           "from the cells acidifies the medium too.",
           ["pH", "co2_flow", "lactate"]),
    "biocap": ("Biocapacitance vs offline biomass",
               "Living cells polarise in an AC field, so the online permittivity "
               "follows the viable biovolume (cell number x cell size), here "
               "compared with the offline Nova counts and the packed cell volume.",
               ["biocapacitance", "viable_cell_density", "cell_diameter", "pcv"]),
}
DEFAULT_VIEW = "growth"

# Columns of the sample table on the run page: (variable name, header).
SAMPLE_TABLE_COLUMNS = [
    ("viable_cell_density", "VCD [1e6 cells/mL]"),
    ("viability",           "Viability [%]"),
    ("glucose",             "Glucose [g/L]"),
    ("lactate",             "Lactate [g/L]"),
    ("titer",               "Titer [g/L]"),
]

# Values of sample.location and raman_spectrum.location (ENUM in schema.sql):
# the sample-table filter tabs and the Raman probe menu.
LOCATIONS = ["reactor", "harvest"]

# People shown on the Contact page: (name, role, email). Edit here only.
# An empty email is shown as "email not set" instead of a broken mailto link.
CONTACTS = [
    ("Giovanni Ceresa", "Database and web app", "giovanni.ceresa@fhnw.ch"),
]

app = Flask(__name__)


# ----------------------------------------------------------------------------
# Database queries (one function per question asked to MySQL)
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

def search_runs(operator: str, modes: list[str],
                started_after: str, ended_before: str) -> list[dict]:
    """Runs filtered by operator name, mode(s), start date and end date.

    started_after keeps runs that started on or after that day; ended_before
    keeps runs that ended on or before that day. The WHERE clause is assembled
    from the filters actually set; values always go in as %s parameters.
    """
    conditions, params = [], []
    if operator:
        conditions.append("r.operator LIKE %s")
        params.append(f"%{operator}%")
    if modes:
        conditions.append("r.mode IN (" + ", ".join(["%s"] * len(modes)) + ")")
        params.extend(modes)
    if started_after:
        conditions.append("DATE(r.start_time) >= %s")
        params.append(started_after)
    if ended_before:
        conditions.append("DATE(r.end_time) <= %s")
        params.append(ended_before)
    where = "WHERE " + " AND ".join(conditions) if conditions else ""
    return query(f"""
        SELECT r.id, r.name, r.operator, r.mode, r.start_time, r.end_time,
               c.name AS cell_line
        FROM run r
        JOIN cell_line c ON c.id = r.cell_line_id
        {where}
        ORDER BY r.start_time
    """, tuple(params))

def get_run_or_404(run_id: int) -> dict:
    """One run with its cell line; stops the request with 404 if the id does not exist."""
    rows = query("""
        SELECT r.*, c.name AS cell_line, c.cellosaurus_id, c.species
        FROM run r JOIN cell_line c ON c.id = r.cell_line_id
        WHERE r.id = %s
    """, (run_id,))
    if not rows:
        abort(404)
    return rows[0]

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

def sample_table(run_id: int, location: str = "") -> list[dict]:
    """One row per sample, one column per variable in SAMPLE_TABLE_COLUMNS.

    location: '' = all samples, else only 'reactor' or 'harvest' samples
    (checked against LOCATIONS by the caller; passed as %s anyway).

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
        WHERE s.run_id = %s AND (%s = '' OR s.location = %s)
        GROUP BY s.id
        ORDER BY s.taken_at
    """, (run_id, location, location))

def run_instruments(run_id: int) -> list[dict]:
    """Instruments listed for a run, each with how much data it produced in that run.

    run_instrument only says an instrument was *used*; the counts say whether
    its data actually reached the database. One correlated subquery per kind
    of data: values on samples, online values, Raman spectra. raman_spectrum
    has no instrument_id (spectra are files, not variables), so it is matched
    by the instrument name.
    """
    return query("""
        SELECT i.name, i.kind, ri.note,
               (SELECT COUNT(*)
                FROM sample_measurement sm
                JOIN sample s   ON s.id = sm.sample_id
                JOIN variable v ON v.id = sm.variable_id
                WHERE s.run_id = ri.run_id AND v.instrument_id = i.id) AS sample_values,
               (SELECT COUNT(DISTINCT sm.sample_id)
                FROM sample_measurement sm
                JOIN sample s   ON s.id = sm.sample_id
                JOIN variable v ON v.id = sm.variable_id
                WHERE s.run_id = ri.run_id AND v.instrument_id = i.id) AS samples,
               (SELECT COUNT(*)
                FROM online_measurement om
                JOIN variable v ON v.id = om.variable_id
                WHERE om.run_id = ri.run_id AND v.instrument_id = i.id) AS online_values,
               CASE WHEN i.name = 'Raman'
                    THEN (SELECT COUNT(*) FROM raman_spectrum rs WHERE rs.run_id = ri.run_id)
                    ELSE 0 END AS spectra
        FROM run_instrument ri JOIN instrument i ON i.id = ri.instrument_id
        WHERE ri.run_id = %s ORDER BY i.kind, i.name
    """, (run_id,))

def raman_count(run_id: int) -> int:
    """Number of Raman spectra indexed for a run (0 = no link to the Raman page)."""
    return query("SELECT COUNT(*) AS n FROM raman_spectrum WHERE run_id = %s", (run_id,))[0]["n"]

def raman_daily_spectra(run_id: int, location: str) -> list[dict]:
    """One spectrum per day for a run and location: the one closest to RAMAN_DAILY_HOUR_UTC.

    ROW_NUMBER() is a window function: it numbers the rows inside each group
    (here: each calendar day) in the given order, so rank 1 = closest to 07:00.
    """
    return query("""
        WITH ranked AS (
            SELECT rs.id, rs.acquired_at, rs.file_path,
                   TIMESTAMPDIFF(SECOND, r.start_time, rs.acquired_at) / 86400 AS day,
                   ROW_NUMBER() OVER (
                       PARTITION BY DATE(rs.acquired_at)
                       ORDER BY ABS(TIMESTAMPDIFF(SECOND, rs.acquired_at,
                                     DATE(rs.acquired_at) + INTERVAL %s HOUR))) AS rank_in_day
            FROM raman_spectrum rs JOIN run r ON r.id = rs.run_id
            WHERE rs.run_id = %s AND rs.location = %s
        )
        SELECT id, acquired_at, file_path, day FROM ranked
        WHERE rank_in_day = 1 ORDER BY acquired_at
    """, (RAMAN_DAILY_HOUR_UTC, run_id, location))


# ----------------------------------------------------------------------------
# Chart data (shaped for static/charts.js)
# ----------------------------------------------------------------------------
def view_panels(run_id: int, names: list[str], variables: list[dict]) -> list[dict]:
    """One panel per variable of a process view: {variable, series}.

    Variables this run never measured are skipped (e.g. no biocapacitance probe).
    """
    by_name = {v["name"]: v for v in variables}
    return [{"variable": by_name[name], "series": variable_series(run_id, by_name[name]["id"])}
            for name in names if name in by_name]

def chosen_variables(variables: list[dict], requested: list[str]) -> list[dict]:
    """The variables to compare: the requested ids this run has, in order,
    without duplicates, at most MAX_COMPARE. Falls back to DEFAULT_VARIABLE."""
    by_id = {str(v["id"]): v for v in variables}
    chosen = []
    for var_id in requested:
        if var_id in by_id and by_id[var_id] not in chosen:
            chosen.append(by_id[var_id])
    chosen = chosen[:MAX_COMPARE]
    if not chosen:
        default = next((v for v in variables if v["name"] == DEFAULT_VARIABLE), None)
        chosen = [default or variables[0]] if variables else []
    return chosen

def compare_panels(run_id: int, chosen: list[dict]) -> list[dict]:
    """Group the chosen variables by unit: one panel per unit.

    A chart has one y-axis, so only variables with the same unit share a
    panel (glucose + lactate in g/L); different units go to stacked panels
    that share the time axis. `slot` = position in the selection, which
    fixes the colour of the variable in the chart.
    """
    panels: dict[str, dict] = {}
    for slot, variable in enumerate(chosen):
        panel = panels.setdefault(variable["unit"], {"unit": variable["unit"], "items": []})
        panel["items"].append({"variable": variable, "slot": slot,
                               "series": variable_series(run_id, variable["id"])})
    return list(panels.values())

def run_duration_days(run: dict) -> float | None:
    """Run length in days, used as the common x-axis end of the stacked panels."""
    if run["start_time"] and run["end_time"]:
        return round((run["end_time"] - run["start_time"]).total_seconds() / 86400, 2)
    return None


# ----------------------------------------------------------------------------
# Raman spectra (read the .spc files and preprocess them)
# ----------------------------------------------------------------------------
@cache
def raw_spc_files() -> dict[str, Path]:
    """file_path as stored in the DB -> the real .spc file under RAMAN_RAW_DIR.

    The raw file names carry people's initials, so etl_run1.py stores only
    folder + acquisition stamp (Raman/Bioreactor/20250412-160827.spc); the
    real file is the one whose name ends in that stamp. Scanned once.
    """
    files = {}
    for path in RAMAN_RAW_DIR.glob("Raman/*/*.spc"):
        stamp = path.stem.rsplit("_", 1)[-1]
        files[f"Raman/{path.parent.name}/{stamp}.spc"] = path
    return files


@cache
def exported_spectra() -> dict[int, tuple[np.ndarray, np.ndarray]]:
    """Spectra in RAMAN_CSV: spectrum id -> (shift, intensity). Read once, then cached."""
    if not RAMAN_CSV.is_file():
        return {}
    data = np.loadtxt(RAMAN_CSV, delimiter=",", skiprows=1)   # rows: id, shift, intensity
    ids = data[:, 0].astype(int)
    return {int(i): (data[ids == i, 1], data[ids == i, 2]) for i in np.unique(ids)}


def read_spectrum(spectrum_id: int, file_path: str) -> tuple[np.ndarray, np.ndarray] | None:
    """One spectrum -> (Raman shift [cm-1], intensity [counts]), two arrays of ~3300 points.

    Shift goes from 100 to 3425 cm-1, 1 point per cm-1. Read from the .spc
    file if the raw data is on this computer, else from RAMAN_CSV; None if
    it is in neither.
    """
    path = raw_spc_files().get(file_path)
    if path is None:
        return exported_spectra().get(spectrum_id)
    with open(path, "rb") as fh:
        spectrum = spc_io.SPC.from_bytes_io(fh)[0]
    return np.asarray(spectrum.xarray, dtype=float), np.asarray(spectrum.yarray, dtype=float)

def sg_params(args) -> dict[str, int]:
    """Read window, order and deriv from the query string and make them valid.

    Each value is clamped to SG_BOUNDS (missing or not a number -> SG_DEFAULT).
    Then the rules of the method: the window is odd, so it is centred on the
    point being computed; the order is below the window size, otherwise the
    polynomial passes through every point and smooths nothing; the derivative
    is at most the order (the 3rd derivative of a parabola is just 0).
    The corrected values are shown back in the form.
    """
    params = {}
    for name, (low, high) in SG_BOUNDS.items():
        text = args.get(name, "")
        value = int(text) if text.isdigit() else SG_DEFAULT[name]
        params[name] = min(max(value, low), high)
    if params["window"] % 2 == 0:
        params["window"] += 1
    params["order"] = min(params["order"], params["window"] - 1)
    params["deriv"] = min(params["deriv"], params["order"])
    return params

def preprocess(y: np.ndarray, method: str, sg: dict[str, int]) -> np.ndarray:
    """Apply one RAMAN_PREPROCESSING method to an intensity array (same length out).

    sg   Savitzky-Golay. deriv 0 = smoothing: removes pixel noise, keeps band
         shape. deriv 1: a flat or slowly rising background (fluorescence) has
         a ~0 derivative, so mostly the bands remain. deriv 2: also removes a
         linearly sloping background; bands become negative peaks.
    snv  Standard Normal Variate: (y - mean) / std of the spectrum itself.
         Removes differences in overall intensity and offset between spectra
         (Barnes et al. 1989, Appl. Spectrosc. 43:772, doi:10.1366/0003702894202201).
    """
    if method == "sg":
        # x step = 1 cm-1, so the derivative is per cm-1 without rescaling.
        return savgol_filter(y, sg["window"], sg["order"], deriv=sg["deriv"])
    if method == "snv":
        return (y - y.mean()) / y.std()
    return y

def y_axis_label(method: str, sg: dict[str, int]) -> str:
    """Y-axis title with units for the chosen preprocessing."""
    if method == "snv":
        return "SNV intensity [-]"
    if method == "sg" and sg["deriv"] == 1:
        return "dI/d(shift) [counts/cm⁻¹]"
    if method == "sg" and sg["deriv"] == 2:
        return "d²I/d(shift)² [counts/cm⁻²]"
    return "Intensity [counts]"

def raman_chart_title(run: dict, location: str, prep: str, sg: dict[str, int]) -> str:
    """Chart title: probe, run and preprocessing (with the SG settings when used)."""
    method = RAMAN_PREPROCESSING[prep]
    if prep == "sg":
        method += f", window {sg['window']}, order {sg['order']}, derivative {sg['deriv']}"
    return f"Raman spectra, {location} probe, {run['name']} ({method})"


# ----------------------------------------------------------------------------
# Query-string parameters (validate whatever the URL contains)
# ----------------------------------------------------------------------------
def arg_choice(name: str, allowed, default: str) -> str:
    """Query-string value `name` if it is one of `allowed`, else `default`.

    Every value that selects something (view, location, preprocessing) goes
    through here, so an unknown or hand-edited URL never breaks a page.
    """
    value = request.args.get(name, default)
    return value if value in allowed else default

def valid_date(text: str) -> str:
    """Return text if it is an ISO date (yyyy-mm-dd, what <input type=date> sends), else ''."""
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return ""

def day_index(text: str | None, n_days: int, default: int) -> int:
    """Parse a day index from the query string, clamped to 0..n_days-1."""
    if text is None or not text.isdigit():
        return default
    return min(int(text), n_days - 1)


# ----------------------------------------------------------------------------
# Routes (one per page)
# ----------------------------------------------------------------------------
@app.route("/")
def home():
    """Home page: about, statistics, run search by operator (?q=) with side
    filters: mode (?mode= repeated), started on/after (?start=), ended on/before (?end=)."""
    filters = {
        "q": request.args.get("q", "").strip(),
        "modes": [m for m in request.args.getlist("mode") if m in RUN_MODES],
        "start": valid_date(request.args.get("start", "")),
        "end": valid_date(request.args.get("end", "")),
    }
    runs = search_runs(filters["q"], filters["modes"], filters["start"], filters["end"])
    return render_template("index.html", stats=database_stats(), runs=runs,
                           filters=filters, run_modes=RUN_MODES)


@app.route("/run/<int:run_id>")
def run_page(run_id: int):
    """Result page for one run: metadata + Cellosaurus link, instruments,
    process view (?view=), compare chart (?var=<id>, up to 4) and the sample
    table, optionally only reactor or harvest samples (?location=)."""
    run = get_run_or_404(run_id)
    variables = run_variables(run_id)
    view_key = arg_choice("view", PROCESS_VIEWS, DEFAULT_VIEW)
    chosen = chosen_variables(variables, request.args.getlist("var"))
    location = arg_choice("location", LOCATIONS, "")                 # "" = all

    return render_template("run.html", run=run, instruments=run_instruments(run_id),
                           views=PROCESS_VIEWS, view_key=view_key,
                           panels=view_panels(run_id, PROCESS_VIEWS[view_key][2], variables),
                           duration_d=run_duration_days(run), raman_count=raman_count(run_id),
                           variables=variables, chosen=chosen, max_compare=MAX_COMPARE,
                           compare=compare_panels(run_id, chosen),
                           samples=sample_table(run_id, location), columns=SAMPLE_TABLE_COLUMNS,
                           location=location, locations=LOCATIONS)


@app.route("/run/<int:run_id>/raman")
def raman_page(run_id: int):
    """Raman spectra of one run: one per day in the chosen day range, overlaid,
    raw or preprocessed."""
    run = get_run_or_404(run_id)
    location = arg_choice("location", LOCATIONS, "reactor")
    days = raman_daily_spectra(run_id, location)

    prep = arg_choice("prep", RAMAN_PREPROCESSING, "raw")
    sg = sg_params(request.args)
    first = day_index(request.args.get("from"), len(days), 0)
    last = day_index(request.args.get("to"), len(days), len(days) - 1)
    first, last = min(first, last), max(first, last)     # from > to: swap, don't fail

    spectra, missing = [], []
    for row in days[first:last + 1]:
        spectrum = read_spectrum(row["id"], row["file_path"])
        if spectrum is None:
            missing.append(row["file_path"])
            continue
        shift, intensity = spectrum
        intensity = preprocess(intensity, prep, sg)
        spectra.append({"day": round(float(row["day"]), 1),
                        "points": [{"x": round(float(x), 1), "y": round(float(y), 4)}
                                   for x, y in zip(shift, intensity)]})

    return render_template("raman.html", run=run, location=location, locations=LOCATIONS,
                           days=days, first=first, last=last, prep=prep, sg=sg,
                           sg_bounds=SG_BOUNDS, y_label=y_axis_label(prep, sg),
                           chart_title=raman_chart_title(run, location, prep, sg),
                           preprocessing=RAMAN_PREPROCESSING, spectra=spectra,
                           missing=missing)


@app.route("/help")
def help_page():
    """Static help page: what each page of the app shows and how to use it."""
    return render_template("help.html", max_compare=MAX_COMPARE,
                           preprocessing=RAMAN_PREPROCESSING, views=PROCESS_VIEWS)


@app.route("/contact")
def contact_page():
    """Static contact page: the people listed in CONTACTS."""
    return render_template("contact.html", contacts=CONTACTS)


def main() -> None:
    """Start the development server (local only)."""
    app.run(host="127.0.0.1", port=PORT, debug=True)


if __name__ == "__main__":
    main()
