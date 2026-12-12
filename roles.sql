-- Bioprocess database: roles and users (MySQL 8)
--
-- A role is a named set of privileges. We grant privileges to the role once
-- and the role to the users, so privileges are never repeated user by user.
--
--   bpdb_reader  SELECT only.       User bpdb_app: the Flask web app.
--   bpdb_loader  read + write + DDL. User bpdb_etl: loads DB.sql and
--                synthetic_runs.sql (DB.sql drops and recreates the tables,
--                so the loader needs CREATE and DROP, not only INSERT).
--
-- Least privilege: the web app is the part exposed to users, so it gets a
-- read-only account. Even an SQL injection bug in it could not change data.
-- root is only needed to run this file.
--
-- Run (as root, after DB.sql):  mysql -u root -p < roles.sql
-- Passwords: IDENTIFIED BY RANDOM PASSWORD makes MySQL generate them and print
-- them ONCE in the output, so no password ever lands in git. Copy them then.
-- Re-running the file recreates the users with new passwords.

-- Drop users before roles (a user holds the role).
DROP USER IF EXISTS 'bpdb_app'@'localhost', 'bpdb_etl'@'localhost';
DROP ROLE IF EXISTS 'bpdb_reader', 'bpdb_loader';

CREATE ROLE 'bpdb_reader', 'bpdb_loader';

-- `bioprocess_db.*` = every table of this database only, nothing else on the server.
GRANT SELECT ON bioprocess_db.* TO 'bpdb_reader';
GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, DROP, ALTER, INDEX, REFERENCES
    ON bioprocess_db.* TO 'bpdb_loader';

-- 'localhost' = the account can connect only from this machine.
CREATE USER 'bpdb_app'@'localhost' IDENTIFIED BY RANDOM PASSWORD;
CREATE USER 'bpdb_etl'@'localhost' IDENTIFIED BY RANDOM PASSWORD;

GRANT 'bpdb_reader' TO 'bpdb_app'@'localhost';
GRANT 'bpdb_loader' TO 'bpdb_etl'@'localhost';

-- In MySQL a granted role is NOT active at login unless it is a default role:
-- without these two lines the users would connect with no privileges at all.
SET DEFAULT ROLE 'bpdb_reader' TO 'bpdb_app'@'localhost';
SET DEFAULT ROLE 'bpdb_loader' TO 'bpdb_etl'@'localhost';

-- Check:  SHOW GRANTS FOR 'bpdb_app'@'localhost' USING 'bpdb_reader';
