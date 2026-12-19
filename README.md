# Bioprocess DB

A MySQL database for upstream data of mammalian cell cultivations (CHO perfusion,
fed-batch and batch runs), with an ETL script for the raw instrument exports and a
read-only Flask web app to search runs and plot their data.

FHNW · Databases course project.

## How the pieces fit together

```mermaid
flowchart LR
    raw["Raw instrument files<br/>Nova, HPLC, EVE, Levitronix, Raman<br/>(not in this repo)"]
    etl["etl_run1.py"]
    synth["synth_runs.py<br/>kinetic model, seed 42"]
    dbsql["DB.sql<br/>schema + real run 1"]
    synsql["synthetic_runs.sql<br/>30 synthetic runs"]
    roles["roles.sql<br/>read-only and loader users"]
    mysql[("MySQL 8<br/>bioprocess_db")]
    app["webapp/app.py<br/>Flask, read-only user"]
    csv["export_csv.py<br/>csv/ one file per table"]

    raw --> etl --> dbsql --> mysql
    synth --> synsql --> mysql
    roles --> mysql
    mysql --> app
    mysql --> csv
```

## Database schema

Nine tables in a long layout: a new analyte or sensor is a new row in `variable`,
never a new column. Full definition with comments in [schema.sql](schema.sql).

```mermaid
erDiagram
    cell_line ||--o{ run : "grown in"
    run ||--o{ run_instrument : uses
    instrument ||--o{ run_instrument : "used in"
    instrument ||--o{ variable : measures
    run ||--o{ sample : "sampled as"
    sample ||--o{ sample_measurement : has
    variable ||--o{ sample_measurement : "value of"
    run ||--o{ online_measurement : logs
    variable ||--o{ online_measurement : "value of"
    run ||--o{ raman_spectrum : records

    cell_line {
        int id PK
        varchar name
        varchar cellosaurus_id
        varchar species
    }
    instrument {
        int id PK
        varchar name
        enum kind "online | offline"
    }
    variable {
        int id PK
        varchar name
        varchar unit
        int instrument_id FK
    }
    run {
        int id PK
        varchar name
        int cell_line_id FK
        varchar operator
        enum mode "batch | fed-batch | perfusion"
        datetime start_time
        datetime end_time
    }
    run_instrument {
        int run_id PK, FK
        int instrument_id PK, FK
        varchar note
    }
    sample {
        int id PK
        int run_id FK
        varchar label
        datetime taken_at
        enum location "reactor | harvest"
    }
    sample_measurement {
        int sample_id PK, FK
        int variable_id PK, FK
        double value
    }
    online_measurement {
        int run_id PK, FK
        int variable_id PK, FK
        datetime time PK
        double value
    }
    raman_spectrum {
        int id PK
        int run_id FK
        datetime acquired_at
        enum location "reactor | harvest"
        varchar file_path
    }
```

## Quick start

Requirements: MySQL 8 and [uv](https://docs.astral.sh/uv/). uv reads the
dependencies at the top of each script, so no virtual environment is needed.

```bash
# 1. Load the database (DB.sql creates bioprocess_db and drops existing tables)
mysql -u root -p < DB.sql
mysql -u root -p < synthetic_runs.sql
mysql -u root -p < roles.sql        # prints the generated passwords once: copy them

# 2. Give the web app its password (git-ignored file)
echo "DB_PASSWORD=<password of bpdb_app>" > .env

# 3. Start the web app, then open http://127.0.0.1:5001
uv run webapp/app.py
```

To use the data without MySQL, open the CSV files in [csv/](csv/): one file per
table, same columns as the schema.

## The data

| Part | Content |
| --- | --- |
| **Run 1** (`Example_Run`) | The only real run: CHO-K1, perfusion, 20.7 days. 104 samples (79 reactor, 25 harvest); online signals as hourly means (5.5k values). |
| **30 synthetic runs** (`*_SynNN`) | Simulated with a small kinetic model calibrated on run 1, so the database has enough runs to search, compare and aggregate. Never mistake them for real data. |
| **Times** | All in UTC. The lab PCs log Swiss local time (CEST = UTC+2 in April); the ETL converts. |
| **Raman** | Only the index of the 15k spectra is in the database (time, probe, file path). The `.spc` files are not in this repo, so the Raman page works only where the raw data is available (`RAMAN_RAW_DIR`). |

## Web app

Run page: metadata, instruments, process views (related variables in stacked
panels sharing the time axis), a chart to compare up to 4 variables, and the
sample table.

![Run page: biocapacitance vs offline biomass](docs/run_page.png)

Raman page: one spectrum per day, raw or preprocessed (Savitzky-Golay, SNV).

![Raman page: Savitzky-Golay 1st derivative of the daily spectra](docs/raman_page.png)

## Files

| File | What it does |
| --- | --- |
| [schema.sql](schema.sql), [schema.dbml](schema.dbml) | Table definitions; the `.dbml` renders on [dbdiagram.io](https://dbdiagram.io) |
| [etl_run1.py](etl_run1.py) | Raw files of run 1 → `DB.sql` (needs the raw data: `--raw-dir`) |
| [synth_runs.py](synth_runs.py) | Kinetic model → `synthetic_runs.sql` |
| [roles.sql](roles.sql) | Roles `bpdb_reader` / `bpdb_loader` and their users (least privilege) |
| [export_csv.py](export_csv.py) | MySQL → `csv/` |
| [webapp/](webapp/) | Flask app (`app.py`), templates and chart scripts |
