# /// script
# requires-python = ">=3.10"
# dependencies = ["numpy", "pandas"]
# ///
"""Generate synthetic cultivation runs -> synthetic_runs.sql (MySQL 8).

SYNTHETIC DATA. Run 1 is the only real run; these runs exist so the database
has enough runs to search, compare and aggregate. Every run name ends in
_SynNN so they can never be mistaken for real data.

Each run is simulated with a small kinetic model (mass balances, Euler step of
1 h), then sampled the way the lab samples a real run:
    growth   mu = mu_max * G/(G+Ks) * (1 - X/X_max)     Monod x logistic
    death    kd rises when glucose runs out and in the late phase
    glucose  dG/dt = D*(G_in - G) - qG*X
    product  dP/dt = qP*X - D*S*P       (S = sieving, fraction passing to harvest)
    batch: D = 0;  fed-batch: D = 0 plus a daily glucose bolus;  perfusion: D = CSPR*X

Output: synthetic_runs.sql, loaded AFTER DB.sql. It looks up variable and
instrument ids by name and offsets every new id by MAX(id), so it does not
depend on how many real rows exist. Expected size for 30 runs:
    cell_line +4, run +30, run_instrument ~160, sample ~970,
    sample_measurement ~7.8k, online_measurement ~120k rows.

Run:  uv run synth_runs.py
"""

from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------
OUT_SQL = Path(__file__).resolve().parent / "synthetic_runs.sql"

# Fixed seed: the script always writes the same file, so the database is
# reproducible and git diffs of the .sql stay meaningful.
SEED = 42
MODES = {"perfusion": 12, "fed-batch": 12, "batch": 6}    # 30 runs
OPERATORS = ["Giovanni", "Anna", "Marco", "Lea"]           # fictional (synthetic runs)
FIRST_DATE, LAST_DATE = "2023-01-09", "2025-11-24"

# New cell lines; accessions checked on the Cellosaurus API on 2026-12-12.
# The example run's CHO-K1 (CVCL_0214) is already in DB.sql.
NEW_CELL_LINES = [
    ("CHO-S",    "CVCL_7183", "Cricetulus griseus"),
    ("CHO-DG44", "CVCL_7180", "Cricetulus griseus"),
    ("HEK293",   "CVCL_0045", "Homo sapiens"),
    ("NS0",      "CVCL_3940", "Mus musculus"),
]
# Multipliers on (mu_max, qP) per cell line. ILLUSTRATIVE, not from literature:
# they only make "titer by cell line" queries show a difference.
CELL_LINE_FACTORS = {
    "CHO-K1":     (1.00, 1.00),
    "CHO-S":      (1.05, 0.90),
    "CHO-DG44":   (0.90, 1.10),
    "HEK293":     (1.15, 0.45),
    "NS0":        (0.95, 0.70),
}

DT_D = 1 / 24      # model step = online resolution (1 h), in days
KS_GLUCOSE = 0.1   # g/L; Monod constant, only there to stop growth when glucose runs out
KD_STARVE = 0.6    # 1/d; extra death rate while glucose < 0.5 g/L
D_MAX = 2.0        # 1/d; perfusion rate cap (2 reactor volumes per day)
FEED_START_D = 3   # fed-batch: first bolus on day 3, then every 24 h
FEED_GLUCOSE = 6.0 # g/L; fed-batch bolus tops glucose up to this value

# Measurement noise as coefficient of variation (multiplicative). Cell counts
# ~8 % (image-based counters are typically 5-10 %), chemistry/HPLC 3-4 %.
# Online signals vs biovolume BV [% v/v] = PCV computed from X and diameter.
# Linear fits on run 1 (55 reactor samples vs the hourly mean of the same hour):
BIOCAP_PER_BV = 3.98     # pF/cm per % BV, intercept 0.93; r = 0.992
BIOCAP_OFFSET = 0.93
O2_PER_BV = 2.53         # mL/min per % BV; r = 0.76 (O2 demand ~ cells)
CO2_BASE = 6.56          # mL/min; CO2 vs BV is weak in run 1 (r = 0.36), so
CO2_PER_BV = 0.25        #   it is mostly baseline + noise, as measured
AIR_FLOW = 30.0          # mL/min; run 1: fixed 30 for the whole run
STIRRER_RPM = 270.0      # rpm; run 1: fixed at 270 (the cascade acts on O2, not on stirring)

NOISE_CV = {"cells": 0.08, "chem": 0.04, "hplc": 0.03, "osmo": 0.01}
MISSING_FRACTION = 0.04   # share of sample values dropped, like failed Nova reads

SAMPLE_HOUR_UTC = 7       # daily sample ~09:00 local (CEST), as in run 1
EXTRA_SAMPLE_P = 0.3      # chance of a second (afternoon) sample on a given day

EVE_VARIABLES = ["pH", "pO2", "temperature", "stirrer_speed", "vessel_weight",
                 "air_flow", "o2_flow", "co2_flow", "biocapacitance"]
LEVITRONIX_VARIABLES = ["hptff_flow", "hptff_pump_speed"]
SAMPLE_VARIABLES = ["glucose", "lactate", "glutamine", "glutamate", "ammonium",
                    "viable_cell_density", "total_cell_density", "viability",
                    "cell_diameter", "pcv", "osmolality", "titer"]
BASE_INSTRUMENTS = ["EVE", "Nova", "HPLC", "Osmometer", "PCV"]   # + Levitronix in perfusion

# Tables written, in foreign-key order (parents first), with their columns.
TABLE_COLUMNS = {
    "cell_line": ["id", "name", "cellosaurus_id", "species"],
    "run": ["id", "name", "cell_line_id", "operator", "mode", "start_time", "end_time"],
    "run_instrument": ["run_id", "instrument_id", "note"],
    "sample": ["id", "run_id", "label", "taken_at", "location"],
    "sample_measurement": ["sample_id", "variable_id", "value"],
    "online_measurement": ["run_id", "variable_id", "time", "value"],
}
Tables = dict[str, list[tuple]]   # table name -> rows


@dataclass
class RunParams:
    """Kinetic and operating parameters of one synthetic run."""
    mode: str
    duration_d: float
    x0: float            # 1e6 cells/mL, inoculum
    mu_max: float        # 1/d
    x_max: float         # 1e6 cells/mL, carrying capacity (bleed setpoint in perfusion)
    kd: float            # 1/d, basal death rate
    kd_late: float       # 1/d, extra death rate after t_decline
    t_decline: float     # d
    q_glc: float         # pg/cell/d, glucose uptake
    y_lac: float         # g lactate per g glucose, while growing
    t_lac_shift: float   # d, from here lactate is consumed instead of produced
    q_gln: float         # mmol/L per (1e6 cells/mL) per d
    q_p: float           # pg/cell/d
    g0: float            # g/L, glucose at start and in fresh perfusion medium
    gln0: float          # mmol/L
    osm0: float          # mOsm/kg
    cspr: float          # nL/cell/d, perfusion only
    sieving: float       # -, perfusion only
    diameter0: float     # um
    po2_setpoint: float  # %


# ----------------------------------------------------------------------------
# Parameters
# ----------------------------------------------------------------------------
def draw_params(mode: str, cell_line: str, rng: np.random.Generator) -> RunParams:
    """Draw one run's parameters.

    Ranges are centred on run 1 where it can tell us (perfusion, CHO-K1),
    otherwise on typical literature values.
    """
    mu_factor, qp_factor = CELL_LINE_FACTORS[cell_line]
    duration = rng.uniform(*{"batch": (7, 10), "fed-batch": (12, 16),
                             "perfusion": (18, 28)}[mode])
    # Peak VCD: fed-batch 10-30, perfusion up to ~100e6 cells/mL
    # (Bielser et al. 2018, Biotechnol Adv 36:1328); run 1 peaked at 35.
    x_max = rng.uniform(*{"batch": (6, 12), "fed-batch": (14, 28),
                          "perfusion": (25, 55)}[mode])
    return RunParams(
        mode=mode,
        duration_d=duration,
        x0=rng.uniform(0.3, 0.6),                       # run 1: 0.41
        mu_max=rng.uniform(0.50, 0.75) * mu_factor,     # run 1: ~0.58 /d (doubling ~29 h)
        x_max=x_max,
        kd=rng.uniform(0.01, 0.03),
        kd_late=rng.uniform(0.10, 0.30),                # run 1: viability 92 -> 58 % in ~7 d
        t_decline=duration * rng.uniform(0.6, 0.8),     # last 20-40 % of the run
        q_glc=rng.uniform(80, 200),                     # run 1: ~120 pg/cell/d
        y_lac=rng.uniform(0.3, 0.6),
        t_lac_shift=rng.uniform(4, 7),
        q_gln=rng.uniform(0.04, 0.08),
        q_p=rng.uniform(15, 45) * qp_factor,            # run 1: ~33; CHO mAb 10-50 pg/cell/d
        g0=rng.uniform(7, 10),                          # run 1: 9.3 g/L
        gln0=rng.uniform(2, 4),
        osm0=rng.uniform(285, 320),                     # run 1: 265-330 outside spikes
        cspr=rng.uniform(0.02, 0.05),                   # Bielser et al. 2018
        sieving=rng.uniform(0.75, 1.0),
        diameter0=rng.uniform(16, 19),                  # run 1: 18.3 um at start
        po2_setpoint=float(rng.choice([40.0, 50.0])),
    )


# ----------------------------------------------------------------------------
# Model
# ----------------------------------------------------------------------------
def simulate(p: RunParams) -> pd.DataFrame:
    """Integrate the mass balances hour by hour (explicit Euler).

    Returns one row per hour: t [d], X/Xd [1e6 cells/mL], G/L/P [g/L],
    Gln/Glu/NH4 [mmol/L], osm [mOsm/kg], D [1/d]. Units: an uptake of
    q pg/cell/d at X 1e6 cells/mL is q*X*1e-3 g/L/d.
    """
    x, xd, g, lac, gln, glu, nh4, prod = p.x0, 0.03 * p.x0, p.g0, 0.2, p.gln0, 1.0, 0.5, 0.0
    osm_feed = 0.0
    rows = []
    for k in range(int(p.duration_d * 24) + 1):
        t = k * DT_D
        d = min(p.cspr * x, D_MAX) if p.mode == "perfusion" and t >= 2 else 0.0

        limit = g / (g + KS_GLUCOSE)
        mu = p.mu_max * limit * max(0.0, 1 - x / p.x_max)
        kd = p.kd + (KD_STARVE if g < 0.5 else 0.0) + (p.kd_late if t > p.t_decline else 0.0)
        uptake = p.q_glc * x * 1e-3 * limit
        gln_uptake = p.q_gln * x * gln / (gln + 0.2)
        lac_rate = p.y_lac * uptake if t < p.t_lac_shift else -0.2 * uptake * (lac > 0.05)

        rows.append((t, x, xd, g, lac, gln, glu, nh4, prod, p.osm0 + 11 * lac + osm_feed, d))

        x += DT_D * (mu - kd) * x
        xd += DT_D * (kd * x - 0.05 * xd)                # dead cells lyse slowly
        g += DT_D * (d * (p.g0 - g) - uptake)
        lac += DT_D * (lac_rate - d * lac)
        gln += DT_D * (d * (p.gln0 - gln) - gln_uptake)
        nh4 += DT_D * (0.8 * gln_uptake + 0.01 * x - d * nh4)
        glu += DT_D * (0.004 * x - d * (glu - 1.0))
        prod += DT_D * (p.q_p * x * 1e-3 - d * p.sieving * prod)
        x, xd, g, lac, gln = (max(v, 0.0) for v in (x, xd, g, lac, gln))

        if p.mode == "fed-batch" and t >= FEED_START_D and k % 24 == 0:
            g = max(g, FEED_GLUCOSE)
            gln += 1.0
            osm_feed += 8.0                              # concentrated feed raises osmolality

    return pd.DataFrame(rows, columns=["t", "x", "xd", "g", "lac", "gln", "glu",
                                       "nh4", "prod", "osm", "d"])


# ----------------------------------------------------------------------------
# Sampling (offline) and logging (online)
# ----------------------------------------------------------------------------
def noisy(value: float, cv: float, rng: np.random.Generator) -> float:
    """Add multiplicative measurement noise with the given coefficient of variation."""
    return float(value * rng.lognormal(0.0, cv))


def sample_times(start: pd.Timestamp, p: RunParams, rng: np.random.Generator) -> list[pd.Timestamp]:
    """One sample a day around SAMPLE_HOUR_UTC, sometimes a second one in the afternoon."""
    times = [start + pd.Timedelta(hours=1)]
    day = start.normalize() + pd.Timedelta(days=1, hours=SAMPLE_HOUR_UTC)
    end = start + pd.Timedelta(days=p.duration_d)
    while day < end:
        times.append(day + pd.Timedelta(minutes=int(rng.integers(-30, 60))))
        if rng.random() < EXTRA_SAMPLE_P:
            times.append(day + pd.Timedelta(hours=7, minutes=int(rng.integers(0, 60))))
        day += pd.Timedelta(days=1)
    return [t for t in times if t < end]


def cell_diameter(t: float | pd.Series, p: RunParams) -> float | pd.Series:
    """Mean live-cell diameter [um] at time t [d]: cells grow ~2 um over a run (run 1: 18.3 -> 22.5)."""
    return p.diameter0 + 2.0 * t / p.duration_d


def biovolume(x: float | pd.Series, diameter: float | pd.Series) -> float | pd.Series:
    """Viable biovolume [% v/v] = cell number x volume of a sphere (diameter in cm -> mL).

    Check against run 1: 35e6 cells/mL at 21 um -> 17 %, measured PCV 16.4 %.
    """
    return 100 * x * 1e6 * (np.pi / 6) * (diameter * 1e-4) ** 3


def measure_sample(state: pd.Series, p: RunParams, rng: np.random.Generator) -> dict[str, float]:
    """Offline values of one reactor sample, as the Nova/HPLC/osmometer/PCV would report them."""
    viability = 100 * state.x / (state.x + state.xd)
    diameter = cell_diameter(state.t, p)
    pcv = biovolume(state.x, diameter)
    values = {
        "glucose": noisy(state.g, NOISE_CV["chem"], rng),
        "lactate": noisy(state.lac, NOISE_CV["chem"], rng),
        "glutamine": noisy(state.gln, NOISE_CV["chem"], rng),
        "glutamate": noisy(state.glu, NOISE_CV["chem"], rng),
        "ammonium": noisy(state.nh4, NOISE_CV["chem"], rng),
        "viable_cell_density": noisy(state.x, NOISE_CV["cells"], rng),
        "total_cell_density": noisy(state.x + state.xd, NOISE_CV["cells"], rng),
        "viability": min(100.0, noisy(viability, 0.01, rng)),
        "cell_diameter": noisy(diameter, 0.01, rng),
        "pcv": noisy(pcv, NOISE_CV["cells"], rng),
        "osmolality": noisy(state.osm, NOISE_CV["osmo"], rng),
        "titer": noisy(state["prod"], NOISE_CV["hplc"], rng),
    }
    return {k: round(v, 4) for k, v in values.items() if rng.random() >= MISSING_FRACTION}


def online_signals(sim: pd.DataFrame, p: RunParams, rng: np.random.Generator) -> pd.DataFrame:
    """Hourly means of the online variables (same layout as run 1's online_measurement)."""
    n = len(sim)
    bv = biovolume(sim.x, cell_diameter(sim.t, p))
    signals = {
        # Lactate acidifies; base addition keeps pH in a band. Run 1: 6.89-7.24.
        "pH": np.clip(7.10 - 0.08 * sim.lac + rng.normal(0, 0.01, n), 6.85, 7.25),
        # DO controller holds the setpoint; dips grow with oxygen demand (X).
        "pO2": np.clip(p.po2_setpoint - 0.05 * sim.x * rng.random(n) + rng.normal(0, 1.5, n), 0, 120),
        "temperature": 36.5 + rng.normal(0, 0.05, n),
        "stirrer_speed": STIRRER_RPM + rng.normal(0, 0.5, n),
        # Tared balance (as in run 1): level-controlled ~0; fed-batch gains ~30 g per bolus.
        "vessel_weight": (30.0 * np.floor(np.maximum(sim.t - FEED_START_D, -1) + 1)
                          if p.mode == "fed-batch" else 0.0) + rng.normal(0, 15, n),
        # pO2 cascade: fixed air, then pure O2 added as the oxygen demand grows.
        "air_flow": AIR_FLOW + rng.normal(0, 0.1, n),
        "o2_flow": np.clip(O2_PER_BV * bv * rng.lognormal(0, 0.25, n), 0, 200),
        "co2_flow": np.clip(CO2_BASE + CO2_PER_BV * bv + rng.normal(0, 1.5, n), 0, 60),
        # Biocapacitance tracks the viable biovolume (the fit with r = 0.992).
        "biocapacitance": BIOCAP_OFFSET + BIOCAP_PER_BV * bv + rng.normal(0, 0.5, n),
    }
    if p.mode == "perfusion":
        on = (sim.t >= 2).to_numpy()                    # HPTFF starts with perfusion
        signals["hptff_flow"] = np.where(on, 1100 + rng.normal(0, 25, n), 0.0)   # run 1: ~1100 mL/min
        signals["hptff_pump_speed"] = np.where(on, 2500 + rng.normal(0, 2, n), 0.0)
    return pd.DataFrame(signals).round(4)


# ----------------------------------------------------------------------------
# Building the tables
# ----------------------------------------------------------------------------
# Ids are SQL expressions such as "@r0 + 3": the offset @r0 is read from the
# database when the file is loaded (see id_lookups), so the synthetic ids
# never collide with the real ones.

def new_cell_lines() -> tuple[list[tuple], dict[str, str]]:
    """Rows for the new cell lines, and cell line name -> its id expression."""
    rows = [(f"@cl0 + {i}", *line) for i, line in enumerate(NEW_CELL_LINES, start=1)]
    ref = {"CHO-K1": "@cl_run1"}                          # run 1's line, already in DB.sql
    ref |= {name: row[0] for (name, _, _), row in zip(NEW_CELL_LINES, rows)}
    return rows, ref


def run_schedule(rng: np.random.Generator) -> list[tuple[str, pd.Timestamp]]:
    """Mode and start time (on the hour) of every run, in chronological order."""
    modes = [mode for mode, n in MODES.items() for _ in range(n)]
    rng.shuffle(modes)
    starts = pd.to_datetime(np.sort(rng.uniform(pd.Timestamp(FIRST_DATE).value,
                                                pd.Timestamp(LAST_DATE).value, len(modes))))
    return [(mode, start.floor("h")) for mode, start in zip(modes, starts)]


def add_run(tables: Tables, k: int, mode: str, start: pd.Timestamp,
            cell_line_ref: dict[str, str], rng: np.random.Generator) -> None:
    """Simulate run number k and append its rows to every table."""
    cell_line = str(rng.choice(list(CELL_LINE_FACTORS)))
    p = draw_params(mode, cell_line, rng)
    run_ref = f"@r0 + {k}"
    name = f"{start:%Y%m%d}_Syn{k:02d}"
    end = start + pd.Timedelta(hours=int(p.duration_d * 24))
    tables["run"].append((run_ref, name, cell_line_ref[cell_line],
                          str(rng.choice(OPERATORS)), mode, start, end))

    instruments = BASE_INSTRUMENTS + (["Levitronix"] if mode == "perfusion" else [])
    tables["run_instrument"] += [(run_ref, f"@i_{i}", None) for i in instruments]

    sim = simulate(p)
    add_samples(tables, run_ref, name, start, sim, p, rng)
    add_online(tables, run_ref, start, sim, p, rng)


def add_samples(tables: Tables, run_ref: str, name: str, start: pd.Timestamp,
                sim: pd.DataFrame, p: RunParams, rng: np.random.Generator) -> None:
    """Append the run's reactor samples and their values.

    In perfusion every reactor sample has a harvest twin, with only a titer
    (harvest titer = sieving x reactor titer).
    """
    for i, t in enumerate(sample_times(start, p, rng), start=1):
        hour = min(int((t - start) / pd.Timedelta(hours=1)), len(sim) - 1)
        state = sim.iloc[hour]

        sample_ref = f"@s0 + {len(tables['sample']) + 1}"
        tables["sample"].append((sample_ref, run_ref, f"{name}_S{i:02d}", t, "reactor"))
        for var, value in measure_sample(state, p, rng).items():
            tables["sample_measurement"].append((sample_ref, f"@v_{var}", value))

        if p.mode == "perfusion" and state.d > 0:
            harvest_ref = f"@s0 + {len(tables['sample']) + 1}"
            tables["sample"].append((harvest_ref, run_ref, f"{name}_H{i:02d}", t, "harvest"))
            titer = noisy(p.sieving * state["prod"], NOISE_CV["hplc"], rng)
            tables["sample_measurement"].append((harvest_ref, "@v_titer", round(titer, 4)))


def add_online(tables: Tables, run_ref: str, start: pd.Timestamp,
               sim: pd.DataFrame, p: RunParams, rng: np.random.Generator) -> None:
    """Append the run's hourly online values (long layout: run, variable, time, value)."""
    online = online_signals(sim, p, rng)
    times = [start + pd.Timedelta(hours=h) for h in range(len(sim))]
    for var in online.columns:
        tables["online_measurement"] += [(run_ref, f"@v_{var}", t, v)
                                         for t, v in zip(times, online[var])]


def build_runs(rng: np.random.Generator) -> Tables:
    """Simulate every run and collect the rows of each table."""
    tables: Tables = {table: [] for table in TABLE_COLUMNS}
    tables["cell_line"], cell_line_ref = new_cell_lines()
    for k, (mode, start) in enumerate(run_schedule(rng), start=1):
        add_run(tables, k, mode, start, cell_line_ref, rng)
    return tables


# ----------------------------------------------------------------------------
# SQL writing
# ----------------------------------------------------------------------------
def sql_literal(value) -> str:
    """Format a Python value as a MySQL literal; '@...' strings pass through as SQL expressions."""
    if value is None:
        return "NULL"
    if isinstance(value, pd.Timestamp):
        return f"'{value:%Y-%m-%d %H:%M:%S}'"
    if isinstance(value, str) and value.startswith("@"):
        return value
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    return repr(round(float(value), 4))


def insert_statements(table: str, rows: list[tuple], batch: int = 1000) -> list[str]:
    """Batched multi-row INSERT statements (columns from TABLE_COLUMNS)."""
    head = f"INSERT INTO {table} ({', '.join(TABLE_COLUMNS[table])}) VALUES\n  "
    lines = ["(" + ", ".join(sql_literal(v) for v in row) + ")" for row in rows]
    return [head + ",\n  ".join(lines[i:i + batch]) + ";" for i in range(0, len(lines), batch)]


def id_lookups() -> list[str]:
    """SET statements: id offsets (MAX(id)) and one @v_<name> / @i_<name> per variable and instrument."""
    lines = [
        "SET @cl0 = (SELECT COALESCE(MAX(id), 0) FROM cell_line);",
        "SET @r0  = (SELECT COALESCE(MAX(id), 0) FROM run);",
        "SET @s0  = (SELECT COALESCE(MAX(id), 0) FROM sample);",
        "SET @cl_run1 = (SELECT id FROM cell_line WHERE name = 'CHO-K1');",
    ]
    for name in SAMPLE_VARIABLES + EVE_VARIABLES + LEVITRONIX_VARIABLES:
        lines.append(f"SET @v_{name} = (SELECT id FROM variable WHERE name = '{name}');")
    for name in BASE_INSTRUMENTS + ["Levitronix"]:
        lines.append(f"SET @i_{name} = (SELECT id FROM instrument WHERE name = '{name}');")
    return lines


def write_sql(tables: Tables) -> None:
    """Write the header, the id lookups and all INSERTs into OUT_SQL."""
    parts = ["-- SYNTHETIC RUNS generated by synth_runs.py (seed "
             f"{SEED}). Load after DB.sql. Do not edit by hand.",
             "USE bioprocess_db;", *id_lookups()]
    for table, rows in tables.items():
        parts.append(f"\n-- {table}: {len(rows)} rows")
        parts += insert_statements(table, rows)
    OUT_SQL.write_text("\n".join(parts) + "\n")


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
def main() -> None:
    """draw parameters -> simulate -> sample -> write synthetic_runs.sql."""
    rng = np.random.default_rng(SEED)
    tables = build_runs(rng)
    write_sql(tables)
    for table, rows in tables.items():
        print(f"{table:20s} {len(rows):7d} rows")
    print(f"written {OUT_SQL}")


if __name__ == "__main__":
    main()
