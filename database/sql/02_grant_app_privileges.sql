-- =====================================================================================================
-- Give chanakya_app exactly what the running website needs, in ONE database.
-- Run by the database OWNER (chanakya_migrator), connected to the target database, AFTER `flask db upgrade`:
--
--   psql -h localhost -U chanakya_migrator -d <database> -v ON_ERROR_STOP=1 -f database/sql/02_grant_app_privileges.sql
--
-- Safe to run again (GRANT/REVOKE are idempotent). Verify afterwards with:
--   python database/check_app_role.py --url postgresql://chanakya_app@localhost:5432/<database>
-- =====================================================================================================

-- The database this script is connected to (psql variable DBNAME), so the file never names a database itself.
SELECT current_database() AS "DBNAME" \gset

-- Only chosen logins may connect to this database (PostgreSQL lets every login connect by default).
REVOKE CONNECT, TEMPORARY ON DATABASE :"DBNAME" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"DBNAME" TO chanakya_app;

-- See the tables (USAGE), but not create objects in the schema (no CREATE).
GRANT USAGE ON SCHEMA public TO chanakya_app;

-- Data: read and write rows. Not TRUNCATE, REFERENCES, TRIGGER, ALTER or DROP (only the owner can alter/drop).
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO chanakya_app;

-- The migration bookkeeping table: the app only reads it (start-up check), never changes it.
REVOKE INSERT, UPDATE, DELETE ON TABLE alembic_version FROM chanakya_app;
GRANT SELECT ON TABLE alembic_version TO chanakya_app;

-- New ids for inserted rows (nextval needs USAGE). Not UPDATE: the app never resets a sequence (setval).
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO chanakya_app;

-- Tables and sequences that FUTURE migrations create (as chanakya_migrator) get the same rights automatically.
ALTER DEFAULT PRIVILEGES FOR ROLE chanakya_migrator IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO chanakya_app;
ALTER DEFAULT PRIVILEGES FOR ROLE chanakya_migrator IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO chanakya_app;
