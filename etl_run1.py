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
    EVE_csv.csv                  ~31k rows (1/min) x ~100 columns, reactor control
    Levitronix/*.csv             7 files, ~450k rows (1 every 5 s), HPTFF pump
    Raman/{Bioreactor,Harvest}/  ~15k .spc spectra; only file names are read

Output (next to this script):
    DB.sql   cell_line 1, instrument 7, variable 23, run 1, sample ~100,
             sample_measurement ~740, online_measurement ~5k rows
             (hourly means of 11 variables over the ~490 h of the run),
             run_instrument 7, raman_spectrum ~15k rows.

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

# Published as an anonymous example run: run name, the in-house clone name,
# sample labels and Raman file names (which carry people's initials) are
# replaced; dates and measured values are kept.
# The clone is derived from CHO-K1 and not in Cellosaurus, so it is stored as
# its parent line: https://www.cellosaurus.org/CVCL_0214
CELL_LINE = {"id": 1, "name": "CHO-K1", "cellosaurus_id": "CVCL_0214",
             "species": "Cricetulus griseus"}

RUN = {"id": 1, "name": "Example_Run", "cell_line_id": 1, "operator": "Giovanni",
       "mode": "perfusion"}

# Nova, HPLC and Levitronix log Swiss local time. In April that is CEST = UTC+2:
# EVE writes both clocks and they differ by exactly 2 h (13:58 UTC = 15:58 local).
LOCAL_TO_UTC = pd.Timedelta(hours=2)

# HPLC row <-> Nova sample matching tolerance. Written sampling times and the
# Nova timestamp differ by up to 6 min in this run (one sample: 20:05 vs 20:11).
# The spike test of 22/4 has one sample every 15 min: staying below 15/2 min
# means an HPLC row can never be within tolerance of two of them.
MATCH_TOLERANCE_MIN = 7

# Known typos in HPLC_titer.xlsx (local time). One sample was taken on 16/4
# 23:45: the Nova instrument clock says so and it sits between the 16/4 14:42
# and 17/4 09:04 samples. The hand-written sheets say 17/4.
HPLC_DATE_FIXES = {"2025-04-17 23:45": "2025-04-16 23:45"}

# Online data are averaged per hour, labelled by the start of the hour. Offline
# samples are 1-3/day, so 1 h is >= 10x finer than the offline grid: enough for
# trend plots, while DB.sql stays small (raw EVE alone is ~3M values).
RESAMPLE = "1h"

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
    "Raman": "online",        # in-line probes in reactor and harvest line
}

# Raman sub-folder -> sample location
RAMAN_FOLDERS = {"Bioreactor": "reactor", "Harvest": "harvest"}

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
    # Gassing. pO2 is controlled by a cascade: air at a fixed 30 mL/min, then
    # pure O2 added as the cells consume more. CO2 is the acid that pulls pH down.
    # (N2 flow is ~0 for the whole run and the exit-gas analyser reads 0: skipped.)
    # \u2082 is the subscript 2 that EVE writes in its headers (O₂, CO₂).
    "air_flow":         ("mL/min", "EVE",        "Air Flow, ml/min"),
    "o2_flow":          ("mL/min", "EVE",        "O\u2082 Flow, ml/min"),
    "co2_flow":         ("mL/min", "EVE",        "CO\u2082 Flow, ml/min"),
    # Biocapacitance: living cells with intact membranes polarise in an AC field,
    # so the permittivity rises with the viable biovolume. "BioCap" is the
    # background-corrected value (raw "Permittivity" minus the medium).
    "biocapacitance":   ("pF/cm",  "EVE",        "BioCap 2.BioCap, pF/cm"),
    "hptff_flow":       ("mL/min", "Levitronix", "Flow RS485"),
    "hptff_pump_speed": ("rpm",    "Levitronix", "Speed"),
}


# ----------------------------------------------------------------------------
# Lookup tables
# ----------------------------------------------------------------------------
def name_to_id(table: pd.DataFrame) -> dict[str, int]:
    """Map the `name` column of a lookup table to its `id` (e.g. 'glucose' -> 1)."""
    return dict(zip(table["name"], table["id"]))


def build_instruments() -> pd.DataFrame:
    """Return the `instrument` table (id, name, kind)."""
    df = pd.DataFrame(list(INSTRUMENTS.items()), columns=["name", "kind"])
    df.insert(0, "id", range(1, len(df) + 1))
    return df


def build_variables(instruments: pd.DataFrame) -> pd.DataFrame:
    """Return the `variable` table (id, name, unit, instrument_id)."""
    instrument_id = name_to_id(instruments)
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


def load_eve(raw_dir: Path) -> pd.DataFrame:
    """Read the EVE export: index = UTC time (1/min), columns = the EVE variables + inoculation clock."""
    columns = {raw: name for name, (_, inst, raw) in ONLINE_VARIABLES.items() if inst == "EVE"}
    # Line 1 is the EVE version ("1.142.64;en-US"), line 2 the header.
    df = pd.read_csv(raw_dir / "EVE_csv.csv", sep=";", skiprows=1,
                     usecols=["Date Time UTC", "Batch Time (since inoc.), sec", *columns])
    df.index = pd.to_datetime(df.pop("Date Time UTC"), format="%m/%d/%Y %I:%M:%S %p")
    return df.rename(columns=columns | {"Batch Time (since inoc.), sec": "since_inoculation_s"})


def read_levitronix_file(path: Path) -> pd.DataFrame:
    """Read one Levitronix log: ~20 metadata lines, header, repeated header, units, data, checksum footer."""
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    header = next(i for i, line in enumerate(lines) if line.startswith("Sample;Date;"))
    columns = {raw: name for name, (_, inst, raw) in ONLINE_VARIABLES.items() if inst == "Levitronix"}
    df = pd.read_csv(path, sep=";", encoding="utf-8-sig", na_values="--",
                     skiprows=list(range(header)) + [header + 1, header + 2],
                     usecols=["Date", "Time", *columns])
    df = df.dropna(subset=["Date", "Time"])        # the "Logfile Checksum" footer line
    local = pd.to_datetime(df.pop("Date") + " " + df.pop("Time"), format="%d.%m.%Y %H:%M:%S")
    df.index = local - LOCAL_TO_UTC
    return df.rename(columns=columns)


def load_levitronix(raw_dir: Path) -> pd.DataFrame:
    """Concatenate all Levitronix logs into one time series, index = UTC time."""
    files = sorted((raw_dir / "Levitronix").glob("*.csv"))
    df = pd.concat([read_levitronix_file(f) for f in files]).sort_index()
    # Consecutive logs overlap by one row (last row of a file = first of the next).
    return df[~df.index.duplicated(keep="first")]


def load_raman_index(raw_dir: Path) -> pd.DataFrame:
    """List the Raman .spc files -> acquired_at (UTC), location, file_path.

    The time comes from the file name (..._20250412-160827.spc), not from the
    file header: the header date is the export date, not the acquisition.
    The rest of the file name carries people's initials, so file_path keeps
    only folder + stamp (Raman/Bioreactor/20250412-160827.spc); the web app
    finds the real file by that stamp.
    Assumption (not verified): the Raman PC clock is local time, like the
    other lab PCs.
    """
    rows = []
    for folder, location in RAMAN_FOLDERS.items():
        for path in sorted((raw_dir / "Raman" / folder).glob("*.spc")):
            stamp = path.stem.rsplit("_", 1)[-1]           # '20250412-160827'
            local = pd.to_datetime(stamp, format="%Y%m%d-%H%M%S")
            rows.append((local - LOCAL_TO_UTC, location, f"Raman/{folder}/{stamp}.spc"))
    df = pd.DataFrame(rows, columns=["acquired_at", "location", "file_path"])
    assert df["file_path"].is_unique, "two Raman files with the same time stamp"
    return df


# ----------------------------------------------------------------------------
# Transform
# ----------------------------------------------------------------------------
def run_window(eve: pd.DataFrame) -> tuple[pd.Timestamp, pd.Timestamp]:
    """Run start = inoculation (first non-empty EVE inoculation clock), end = last EVE row."""
    inoculated = eve["since_inoculation_s"].dropna()
    start = inoculated.index[0] - pd.Timedelta(seconds=inoculated.iloc[0])
    return start.round("min"), eve.index[-1]


def build_online(eve: pd.DataFrame, levitronix: pd.DataFrame, variables: pd.DataFrame,
                 start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    """Hourly means of every online variable inside the run window, in long layout.

    Wide (one column per variable) -> long (one row per run, variable, time):
    that is the shape of `online_measurement`.
    """
    wide = pd.concat([eve.drop(columns="since_inoculation_s"), levitronix]).sort_index()
    wide = wide.loc[start:end].resample(RESAMPLE).mean()
    long = wide.reset_index(names="time").melt(id_vars="time", var_name="name", value_name="value")
    long = long.dropna(subset=["value"])
    long["variable_id"] = long["name"].map(name_to_id(variables))
    long["run_id"] = RUN["id"]
    return long[["run_id", "variable_id", "time", "value"]].reset_index(drop=True)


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
    var_id = name_to_id(variables)
    samples, values = [], []

    # 1) Every Nova row is a reactor sample, with all its Nova/PCV/osmometer values.
    for sample_id, (_, row) in enumerate(nova.iterrows(), start=1):
        label = f"{RUN['name']}_S{sample_id:02d}"        # raw labels carry initials
        samples.append((sample_id, RUN["id"], label, row["taken_at"], "reactor"))
        for name, (_, _, column) in SAMPLE_VARIABLES.items():
            if column is None:                 # titer: comes from HPLC, step 2
                continue
            value = pd.to_numeric(row[column], errors="coerce")
            if pd.notna(value):
                values.append((sample_id, var_id[name], float(value)))

    # 2) HPLC titers: attached to the matching Nova sample, or a new sample.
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

    eve = load_eve(raw_dir)
    start, end = run_window(eve)
    online = build_online(eve, load_levitronix(raw_dir), variables, start, end)

    raman = load_raman_index(raw_dir)
    raman.insert(0, "id", range(1, len(raman) + 1))
    raman.insert(1, "run_id", RUN["id"])

    # Run 1 used every instrument in the catalogue.
    run_instrument = pd.DataFrame({"run_id": RUN["id"], "instrument_id": instruments["id"],
                                   "note": None})

    tables = {                         # parents before children (foreign keys)
        "cell_line": pd.DataFrame([CELL_LINE]),
        "instrument": instruments,
        "variable": variables,
        "run": pd.DataFrame([{**RUN, "start_time": start, "end_time": end}]),
        "run_instrument": run_instrument,
        "sample": samples,
        "sample_measurement": sample_values,
        "online_measurement": online,
        "raman_spectrum": raman,
    }
    write_sql(tables)
    for table, df in tables.items():
        print(f"{table:20s} {len(df):6d} rows")
    print(f"written {OUT_SQL}")


if __name__ == "__main__":
    main()
