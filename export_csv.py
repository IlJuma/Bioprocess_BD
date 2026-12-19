# /// script
# requires-python = ">=3.10"
# dependencies = ["pandas", "pymysql"]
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
raman_spectrum is left out on purpose: it only indexes .spc files that are
not shared. Times are UTC, written as yyyy-mm-dd hh:mm:ss. Runs whose name
ends in _SynNN are synthetic (synth_runs.py); run 1 is the only real run.

Run:  uv run export_csv.py
"""

import os
from pathlib import Path

import pandas as pd
import pymysql

# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------
HERE = Path(__file__).resolve().parent
ENV_FILE = HERE / ".env"
OUT_DIR = HERE / "csv"

# Every table of schema.sql except raman_spectrum, parents before children.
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


def main() -> None:
    """connect -> export every table -> print row counts."""
    OUT_DIR.mkdir(exist_ok=True)
    connection = connect()
    try:
        for table in TABLES:
            print(f"{table:20s} {export_table(connection, table):7d} rows")
    finally:
        connection.close()
    print(f"written {OUT_DIR}")


if __name__ == "__main__":
    main()
