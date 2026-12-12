# /// script
# requires-python = ">=3.10"
# dependencies = ["pandas", "openpyxl"]
# ///
"""ETL for perfusion run 1: raw instrument files -> DB.sql (MySQL 8).

Extract the raw exports of one CHO perfusion run, transform them
into the long layout of schema.sql (7 tables), and load them as a single SQL
file: schema.sql followed by INSERT statements. `mysql < DB.sql` rebuilds the
whole `bioprocess_db` database.

Inputs (--raw-dir):
    nova.xlsx, sheet "Samples"   67 reactor samples x 72 columns (Nova FLEX2
                                 analytes, cell counts, osmolality, PCV)
    HPLC_titer.xlsx              titer [g/L]: "perfRun1_BR" 72 rows (reactor),
                                 "perfRun1_Harvest" 25 rows (harvest)

Output (next to this script):
    DB.sql   cell_line 1, instrument 6, variable 19, run 1, sample ~100,
             sample_measurement ~740 rows.

Run:  uv run etl_run1.py [--raw-dir PATH]   (uv reads the dependency block above)
"""

import argparse
from pathlib import Path

import pandas as pd

# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------
HERE = Path(__file__).resolve().parent
DEFAULT_RAW_DIR = HERE.parent / "app" / "data_example" / "Perfusion_run1"
SCHEMA_SQL = HERE / "schema.sql"
OUT_SQL = HERE / "DB.sql"

# CHO-K1 clone is an in-house clone of CHO-K1 (nova.xlsx "Cell_Expansion": CHO-K1).
# The clone is not in Cellosaurus, so it links to its parent line CHO-K1:
# https://www.cellosaurus.org/CVCL_0214
CELL_LINE = {"id": 1, "name": "CHO-K1", "cellosaurus_id": "CVCL_0214",
             "species": "Cricetulus griseus"}

RUN = {"id": 1, "name": "Example_Run", "cell_line_id": 1, "mode": "perfusion"}

# Nova, HPLC and Levitronix log Swiss local time. In April that is CEST = UTC+2:
# EVE writes both clocks and they differ by exactly 2 h (13:58 UTC = 15:58 local).
LOCAL_TO_UTC = pd.Timedelta(hours=2)

# HPLC row <-> Nova sample matching tolerance. Written sampling times and the
# Nova timestamp differ by up to 6 min in this run (sample 31: 20:05 vs 20:11).
# The spike test of 22/4 has one sample every 15 min: staying below 15/2 min
# means an HPLC row can never be within tolerance of two of them.
MATCH_TOLERANCE_MIN = 7

# Known typos in HPLC_titer.xlsx (local time). Sample sample 13 was taken on 16/4
# 23:45: the Nova instrument clock says so and it sits between the 16/4 14:42
# and 17/4 09:04 samples. The hand-written sheets say 17/4.
HPLC_DATE_FIXES = {"2025-04-17 23:45": "2025-04-16 23:45"}

# Rows per INSERT statement: far below MySQL's default max_allowed_packet
# (64 MB) and short enough to keep DB.sql readable.
INSERT_BATCH = 500

# instrument name -> kind
INSTRUMENTS = {
    "EVE": "online",          # INFORS bioreactor control software
    "Levitronix": "online",   # HPTFF retentate pump
    "Nova": "offline",        # Nova BioProfile FLEX2
    "HPLC": "offline",
    "Osmometer": "offline",
    "PCV": "offline",         # packed cell volume tube, read by hand
}

# variable name -> (unit, instrument, raw column). Nova FLEX2 units:
# metabolites g/L, amino acids and NH4+ mmol/L, cell density 1e6 cells/mL.
SAMPLE_VARIABLES = {
    "glucose":             ("g/L",          "Nova",      "Gluc"),
    "lactate":             ("g/L",          "Nova",      "Lac"),
    "glutamine":           ("mmol/L",       "Nova",      "Gln"),
    "glutamate":           ("mmol/L",       "Nova",      "Glu"),
    "ammonium":            ("mmol/L",       "Nova",      "NH4+"),
    "viable_cell_density": ("1e6 cells/mL", "Nova",      "Viable Density"),
    "total_cell_density":  ("1e6 cells/mL", "Nova",      "Total Density"),
    "viability":           ("%",            "Nova",      "Viability"),
    "cell_diameter":       ("um",           "Nova",      "Avg. Live Diameter"),
    "pcv":                 ("%",            "PCV",       "pcv (%)"),
    "osmolality":          ("mOsm/kg",      "Osmometer", "Mean Osmo"),
    "titer":               ("g/L",          "HPLC",      None),  # HPLC_titer.xlsx
}
ONLINE_VARIABLES = {
    "pH":               ("-",      "EVE",        "pH, -"),
    "pO2":              ("%",      "EVE",        "pO2, %"),
    "temperature":      ("°C",     "EVE",        "Temp, °C"),
    "stirrer_speed":    ("rpm",    "EVE",        "Stirrer, 1/min"),
    "vessel_weight":    ("g",      "EVE",        "Weight Vessel, g"),
    "hptff_flow":       ("mL/min", "Levitronix", "Flow RS485"),
    "hptff_pump_speed": ("rpm",    "Levitronix", "Speed"),
}


# ----------------------------------------------------------------------------
# Lookup tables
# ----------------------------------------------------------------------------
def build_instruments() -> pd.DataFrame:
    """Return the `instrument` table (id, name, kind)."""
    df = pd.DataFrame(list(INSTRUMENTS.items()), columns=["name", "kind"])
    df.insert(0, "id", range(1, len(df) + 1))
    return df


def build_variables(instruments: pd.DataFrame) -> pd.DataFrame:
    """Return the `variable` table (id, name, unit, instrument_id)."""
    instrument_id = dict(zip(instruments["name"], instruments["id"]))
    rows = [(name, unit, instrument_id[instrument])
            for name, (unit, instrument, _) in {**SAMPLE_VARIABLES, **ONLINE_VARIABLES}.items()]
    df = pd.DataFrame(rows, columns=["name", "unit", "instrument_id"])
    df.insert(0, "id", range(1, len(df) + 1))
    return df


# ----------------------------------------------------------------------------
# Extract
# ----------------------------------------------------------------------------
def load_nova_samples(raw_dir: Path) -> pd.DataFrame:
    """Read the Nova "Samples" sheet: one row per reactor sample, time converted to UTC."""
    df = pd.read_excel(raw_dir / "nova.xlsx", sheet_name="Samples")
    df["taken_at"] = pd.to_datetime(df["Date & Time"]) - LOCAL_TO_UTC
    df["label"] = df["Sample Label"].str.strip()
    assert df["label"].is_unique, "duplicate Nova sample labels"
    return df


def parse_mixed_date(date_cell, time_cell) -> pd.Timestamp:
    """Combine an HPLC date + time cell; dates are a mix of Excel dates and 'dd/mm/yyyy' text."""
    if isinstance(date_cell, str):
        day = pd.to_datetime(date_cell, dayfirst=True)
    else:
        day = pd.Timestamp(date_cell)
    return day.normalize() + pd.to_timedelta(str(time_cell))


def fix_hplc_date(local_time: pd.Timestamp) -> pd.Timestamp:
    """Replace a known mistyped HPLC timestamp with the corrected one (see HPLC_DATE_FIXES)."""
    return pd.Timestamp(HPLC_DATE_FIXES.get(f"{local_time:%Y-%m-%d %H:%M}", local_time))


def load_hplc(raw_dir: Path) -> pd.DataFrame:
    """Read both HPLC sheets -> columns: location, taken_at (UTC), titer."""
    frames = []
    for sheet, location in [("perfRun1_BR", "reactor"), ("perfRun1_Harvest", "harvest")]:
        df = pd.read_excel(raw_dir / "HPLC_titer.xlsx", sheet_name=sheet)
        frames.append(pd.DataFrame({
            "location": location,
            "taken_at": [fix_hplc_date(parse_mixed_date(d, t)) - LOCAL_TO_UTC
                         for d, t in zip(df["Date"], df["Time"])],
            "titer": df["Titer"].astype(float),
        }))
    return pd.concat(frames, ignore_index=True)


# ----------------------------------------------------------------------------
# Transform
# ----------------------------------------------------------------------------
def match_reactor_sample(taken_at: pd.Timestamp, nova: pd.DataFrame) -> int | None:
    """Return the id of the Nova sample closest in time to an HPLC row, or None.

    Matching is by time, not by the "HPLC naming" number: that number drifts
    by one on 16-17/4 and on 22/4, so it is not a reliable key.
    """
    gaps = (nova["taken_at"] - taken_at).abs()
    best = gaps.idxmin()
    if gaps[best] <= pd.Timedelta(minutes=MATCH_TOLERANCE_MIN):
        return int(best) + 1          # sample ids follow Nova row order, from 1
    return None


def build_samples(nova: pd.DataFrame, hplc: pd.DataFrame,
                  variables: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Build `sample` and `sample_measurement`.

    Every Nova row is a reactor sample. An HPLC reactor row that matches a Nova
    sample adds its titer to it; any other HPLC row (spike test of 22/4, all
    harvest rows) becomes a new sample.
    """
    var_id = dict(zip(variables["name"], variables["id"]))
    samples, values = [], []

    for sample_id, row in enumerate(nova.itertuples(index=False), start=1):
        samples.append((sample_id, RUN["id"], row.label, row.taken_at, "reactor"))
        for name, (_, _, column) in SAMPLE_VARIABLES.items():
            if column is None:
                continue
            value = pd.to_numeric(nova.loc[sample_id - 1, column], errors="coerce")
            if pd.notna(value):
                values.append((sample_id, var_id[name], float(value)))

    next_id = len(samples) + 1
    for row in hplc.itertuples(index=False):
        if pd.isna(row.titer):
            continue
        sample_id = None
        if row.location == "reactor":
            sample_id = match_reactor_sample(row.taken_at, nova)
        if sample_id is None:
            tag = "BR" if row.location == "reactor" else "H"
            label = f"{RUN['name']}_HPLC_{tag}_{row.taken_at:%Y%m%d_%H%M}"
            sample_id = next_id
            next_id += 1
            samples.append((sample_id, RUN["id"], label, row.taken_at, row.location))
        values.append((sample_id, var_id["titer"], float(row.titer)))

    sample_df = pd.DataFrame(samples, columns=["id", "run_id", "label", "taken_at", "location"])
    value_df = pd.DataFrame(values, columns=["sample_id", "variable_id", "value"])
    assert sample_df["label"].is_unique
    assert not value_df.duplicated(["sample_id", "variable_id"]).any(), \
        "two values for the same (sample, variable): check the HPLC matching"
    return sample_df, value_df


# ----------------------------------------------------------------------------
# Load: write SQL
# ----------------------------------------------------------------------------
def sql_literal(value) -> str:
    """Format one Python value as a MySQL literal (NULL, number, quoted string/datetime)."""
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return "NULL"
    if isinstance(value, pd.Timestamp):
        return f"'{value:%Y-%m-%d %H:%M:%S}'"
    if isinstance(value, (int, float)):
        return repr(value)
    return "'" + str(value).replace("\\", "\\\\").replace("'", "''") + "'"


def insert_statements(table: str, df: pd.DataFrame) -> list[str]:
    """Turn a DataFrame into batched multi-row INSERT statements."""
    columns = ", ".join(df.columns)
    rows = ["(" + ", ".join(sql_literal(v) for v in record) + ")"
            for record in df.astype(object).itertuples(index=False)]
    return [f"INSERT INTO {table} ({columns}) VALUES\n  " + ",\n  ".join(rows[i:i + INSERT_BATCH]) + ";"
            for i in range(0, len(rows), INSERT_BATCH)]


def write_sql(tables: dict[str, pd.DataFrame]) -> None:
    """Write schema.sql + all INSERTs into OUT_SQL; `tables` must be in foreign-key order."""
    parts = [SCHEMA_SQL.read_text(), "\n-- Data: generated by etl_run1.py, do not edit by hand."]
    for table, df in tables.items():
        parts.append(f"\n-- {table}: {len(df)} rows")
        parts.extend(insert_statements(table, df))
    OUT_SQL.write_text("\n".join(parts) + "\n")


def main() -> None:
    """extract -> transform -> write DB.sql, printing row counts as a sanity check."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR)
    raw_dir = parser.parse_args().raw_dir

    instruments = build_instruments()
    variables = build_variables(instruments)
    nova = load_nova_samples(raw_dir)
    hplc = load_hplc(raw_dir)
    samples, sample_values = build_samples(nova, hplc, variables)

    tables = {                         # parents before children (foreign keys)
        "cell_line": pd.DataFrame([CELL_LINE]),
        "instrument": instruments,
        "variable": variables,
        "run": pd.DataFrame([{**RUN, "start_time": None, "end_time": None}]),
        "sample": samples,
        "sample_measurement": sample_values,
    }
    write_sql(tables)
    for table, df in tables.items():
        print(f"{table:20s} {len(df):6d} rows")
    print(f"written {OUT_SQL}")


if __name__ == "__main__":
    main()
