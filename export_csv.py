# /// script
# requires-python = ">=3.10"
# dependencies = ["numpy", "pandas", "pymysql", "spc-io"]
# ///
"""Export the tables of bioprocess_db as CSV files, one file per table.

Reads the database loaded in MySQL (DB.sql + synthetic_runs.sql) with the
read-only user bpdb_app (see roles.sql); the password comes from DB/.env or
the DB_PASSWORD environment variable, as for the web app.

Output (csv/, next to this script), same columns as schema.sql:
    cell_line.csv            5 rows      run.csv                 31 rows
    instrument.csv           7 rows      run_instrument.csv     ~170 rows
    variable.csv            23 rows      sample.csv            ~1.1k rows
    sample_measurement.csv ~8.5k rows    online_measurement.csv ~125k rows
                                         (hourly means)
Raman: the .spc files are not shared, so only a sample is exported, the
daily reactor spectra the web app shows (one per day, closest to 07:00 UTC):
    raman_spectrum.csv     22 rows     the matching rows of raman_spectrum
    raman_intensity.csv   ~73k rows    spectrum_id, raman_shift [cm-1],
                                       intensity [counts]; 3326 points each
The web app reads raman_intensity.csv when the .spc files are absent.
Times are UTC, written as yyyy-mm-dd hh:mm:ss. Runs whose name ends in _SynNN
are synthetic (synth_runs.py).

Run:  uv run export_csv.py
"""

import os
from functools import cache
from pathlib import Path

import numpy as np
import pandas as pd
import pymysql
import spc_io

# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------
HERE = Path(__file__).resolve().parent
ENV_FILE = HERE / ".env"
OUT_DIR = HERE / "csv"
# Folder the raman_spectrum.file_path values are relative to (as in the web app).
RAMAN_RAW_DIR = Path(os.environ.get(
    "RAMAN_RAW_DIR", HERE.parent / "app" / "data_example" / "Perfusion_run1"))
RAMAN_RUN_ID = 1                  # the only run with Raman data
RAMAN_DAILY_HOUR_UTC = 7          # same choice as the web app's Raman page

# Every table of schema.sql, parents before children; raman_spectrum is
# exported apart (only the daily spectra, see export_raman).
TABLES = ["cell_line", "instrument", "variable", "run", "run_instrument",
          "sample", "sample_measurement", "online_measurement"]


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=value lines of a .env file (blank lines and # comments skipped)."""
    if not path.is_file():
        return {}
    pairs = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            pairs[key.strip()] = value.strip().strip("'\"")
    return pairs


def connect() -> pymysql.connections.Connection:
    """Open a connection; shell variables win over the .env file."""
    settings = read_env_file(ENV_FILE) | os.environ
    return pymysql.connect(host=settings.get("DB_HOST", "127.0.0.1"),
                           port=int(settings.get("DB_PORT", "3306")),
                           database=settings.get("DB_NAME", "bioprocess_db"),
                           user=settings.get("DB_USER", "bpdb_app"),
                           password=settings.get("DB_PASSWORD", ""))


def export_table(connection: pymysql.connections.Connection, table: str) -> int:
    """Write one table to OUT_DIR/<table>.csv, ordered by its key; return the row count."""
    with connection.cursor() as cursor:
        # Table names come from TABLES above, never from the user.
        cursor.execute(f"SELECT * FROM {table}")
        columns = [c[0] for c in cursor.description]
        df = pd.DataFrame(cursor.fetchall(), columns=columns)
    df = df.sort_values(columns[:3] if table == "online_measurement" else columns[:2])
    df.to_csv(OUT_DIR / f"{table}.csv", index=False, date_format="%Y-%m-%d %H:%M:%S")
    return len(df)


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


def daily_raman_spectra(connection: pymysql.connections.Connection) -> pd.DataFrame:
    """Rows of raman_spectrum for the daily reactor spectra (one per day, closest to 07:00 UTC).

    Same query as raman_daily_spectra() in webapp/app.py: ROW_NUMBER() ranks
    the spectra of each day by distance to 07:00, rank 1 is kept.
    """
    with connection.cursor() as cursor:
        cursor.execute("""
            WITH ranked AS (
                SELECT rs.*,
                       ROW_NUMBER() OVER (
                           PARTITION BY DATE(rs.acquired_at)
                           ORDER BY ABS(TIMESTAMPDIFF(SECOND, rs.acquired_at,
                                         DATE(rs.acquired_at) + INTERVAL %s HOUR))) AS rank_in_day
                FROM raman_spectrum rs
                WHERE rs.run_id = %s AND rs.location = 'reactor'
            )
            SELECT id, run_id, acquired_at, location, file_path FROM ranked
            WHERE rank_in_day = 1 ORDER BY acquired_at
        """, (RAMAN_DAILY_HOUR_UTC, RAMAN_RUN_ID))
        columns = [c[0] for c in cursor.description]
        return pd.DataFrame(cursor.fetchall(), columns=columns)


def export_raman(connection: pymysql.connections.Connection) -> int:
    """Write raman_spectrum.csv (index) and raman_intensity.csv (long layout); return the spectra count."""
    index = daily_raman_spectra(connection)
    frames = []
    for spectrum_id, file_path in zip(index["id"], index["file_path"]):
        with open(raw_spc_files()[file_path], "rb") as fh:
            spectrum = spc_io.SPC.from_bytes_io(fh)[0]
        frames.append(pd.DataFrame({"spectrum_id": spectrum_id,
                                    "raman_shift": np.asarray(spectrum.xarray, dtype=float),
                                    "intensity": np.asarray(spectrum.yarray, dtype=float)}))
    index.to_csv(OUT_DIR / "raman_spectrum.csv", index=False, date_format="%Y-%m-%d %H:%M:%S")
    pd.concat(frames).to_csv(OUT_DIR / "raman_intensity.csv", index=False)
    return len(index)


def main() -> None:
    """connect -> export every table -> export the daily Raman spectra -> print row counts."""
    OUT_DIR.mkdir(exist_ok=True)
    connection = connect()
    try:
        for table in TABLES:
            print(f"{table:20s} {export_table(connection, table):7d} rows")
        print(f"{'raman spectra':20s} {export_raman(connection):7d} spectra")
    finally:
        connection.close()
    print(f"written {OUT_DIR}")


if __name__ == "__main__":
    main()
