-- Bioprocess database — schema (MySQL 8)
--
-- Nine tables:
--   cell_line           the cell line used in a run (linked to Cellosaurus)
--   instrument          the device that produces measurements
--   variable            what is measured (glucose, pH, ...), its unit and instrument
--   run                 one bioreactor cultivation
--   run_instrument      which instruments were used in which run (many-to-many)
--   sample              a physical sample taken from a run
--   sample_measurement  values measured on a sample (offline: Nova, HPLC)
--   online_measurement  values logged automatically over time (EVE, Levitronix)
--   raman_spectrum      one Raman spectrum: metadata + path to the .spc file
--
-- Run:  mysql -u root < schema.sql
-- WARNING: re-running drops and recreates every table (all data is lost).

CREATE DATABASE IF NOT EXISTS bioprocess_db;
USE bioprocess_db;

-- Drop children before parents, otherwise the foreign keys block the drop.
DROP TABLE IF EXISTS raman_spectrum;
DROP TABLE IF EXISTS online_measurement;
DROP TABLE IF EXISTS sample_measurement;
DROP TABLE IF EXISTS sample;
DROP TABLE IF EXISTS run_instrument;
DROP TABLE IF EXISTS run;
DROP TABLE IF EXISTS variable;
DROP TABLE IF EXISTS instrument;
DROP TABLE IF EXISTS cell_line;


CREATE TABLE cell_line (
    id             INT AUTO_INCREMENT PRIMARY KEY,
    name           VARCHAR(100) NOT NULL UNIQUE,   -- e.g. 'CHO-K1'
    cellosaurus_id VARCHAR(20)  UNIQUE,            -- e.g. 'CVCL_0214', used for the link-out
    species        VARCHAR(100)                    -- e.g. 'Cricetulus griseus'
);

CREATE TABLE instrument (
    id   INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(50) NOT NULL UNIQUE,              -- e.g. 'EVE', 'Nova', 'HPLC'
    kind ENUM('online', 'offline') NOT NULL        -- online = continuous, offline = on samples
);

CREATE TABLE variable (
    id            INT AUTO_INCREMENT PRIMARY KEY,
    name          VARCHAR(100) NOT NULL,           -- e.g. 'glucose'
    unit          VARCHAR(30),                     -- e.g. 'g/L'
    instrument_id INT NOT NULL,
    FOREIGN KEY (instrument_id) REFERENCES instrument(id),
    -- Same analyte on two instruments = two variables (glucose by Nova vs by HPLC).
    UNIQUE (name, instrument_id)
);

CREATE TABLE run (
    id           INT AUTO_INCREMENT PRIMARY KEY,
    name         VARCHAR(100) NOT NULL UNIQUE,     -- e.g. '20250325_Run36'
    cell_line_id INT NOT NULL,
    operator     VARCHAR(100),                     -- who ran the cultivation
    mode         ENUM('batch', 'fed-batch', 'perfusion') NOT NULL,
    start_time   DATETIME,
    end_time     DATETIME,
    FOREIGN KEY (cell_line_id) REFERENCES cell_line(id)
);

-- Junction table between run and instrument (many-to-many): a row means
-- "this instrument was used in this run". A new instrument is a new row,
-- never a new has_<instrument> column in `run`.
CREATE TABLE run_instrument (
    run_id        INT NOT NULL,
    instrument_id INT NOT NULL,
    note          VARCHAR(255),                    -- e.g. probe serial number
    PRIMARY KEY (run_id, instrument_id),
    FOREIGN KEY (run_id)        REFERENCES run(id) ON DELETE CASCADE,
    FOREIGN KEY (instrument_id) REFERENCES instrument(id)
);

CREATE TABLE sample (
    id       INT AUTO_INCREMENT PRIMARY KEY,
    run_id   INT NOT NULL,
    label    VARCHAR(100) NOT NULL,                -- e.g. 'Run36_S01'
    taken_at DATETIME NOT NULL,
    location ENUM('reactor', 'harvest') NOT NULL,
    FOREIGN KEY (run_id) REFERENCES run(id) ON DELETE CASCADE,
    UNIQUE (run_id, label)
);

-- Junction table between sample and variable (many-to-many) carrying the value.
CREATE TABLE sample_measurement (
    sample_id   INT NOT NULL,
    variable_id INT NOT NULL,
    value       DOUBLE NOT NULL,
    PRIMARY KEY (sample_id, variable_id),
    FOREIGN KEY (sample_id)   REFERENCES sample(id) ON DELETE CASCADE,
    FOREIGN KEY (variable_id) REFERENCES variable(id)
);

-- Time series: one row per (run, variable, time).
-- A new sensor is a new row in `variable`, not a new column here.
CREATE TABLE online_measurement (
    run_id      INT NOT NULL,
    variable_id INT NOT NULL,
    time        DATETIME NOT NULL,
    value       DOUBLE NOT NULL,
    PRIMARY KEY (run_id, variable_id, time),
    FOREIGN KEY (run_id)      REFERENCES run(id) ON DELETE CASCADE,
    FOREIGN KEY (variable_id) REFERENCES variable(id)
);

-- A spectrum is ~3300 intensities (100-3425 cm-1), analysed as a whole, never
-- filtered point by point in SQL: the DB keeps only metadata and the path of
-- the .spc file (relative to the raw-data folder), the app reads the file.
CREATE TABLE raman_spectrum (
    id          INT AUTO_INCREMENT PRIMARY KEY,
    run_id      INT NOT NULL,
    acquired_at DATETIME NOT NULL,
    location    ENUM('reactor', 'harvest') NOT NULL,
    file_path   VARCHAR(255) NOT NULL UNIQUE,      -- e.g. 'Raman/Bioreactor/....spc'
    FOREIGN KEY (run_id) REFERENCES run(id) ON DELETE CASCADE,
    INDEX (run_id, acquired_at)
);
