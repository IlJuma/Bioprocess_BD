-- Bioprocess database — schema (MySQL 8)
--
-- Seven tables:
--   cell_line           the cell line used in a run (linked to Cellosaurus)
--   instrument          the device that produces measurements
--   variable            what is measured (glucose, pH, ...), its unit and instrument
--   run                 one bioreactor cultivation
--   sample              a physical sample taken from a run
--   sample_measurement  values measured on a sample (offline: Nova, HPLC)
--   online_measurement  values logged automatically over time (EVE, Levitronix)
--
-- Run:  mysql -u root < schema.sql
-- WARNING: re-running drops and recreates every table (all data is lost).

CREATE DATABASE IF NOT EXISTS bioprocess_db;
USE bioprocess_db;

-- Drop children before parents, otherwise the foreign keys block the drop.
DROP TABLE IF EXISTS online_measurement;
DROP TABLE IF EXISTS sample_measurement;
DROP TABLE IF EXISTS sample;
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
    mode         ENUM('batch', 'fed-batch', 'perfusion') NOT NULL,
    start_time   DATETIME,
    end_time     DATETIME,
    FOREIGN KEY (cell_line_id) REFERENCES cell_line(id)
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
