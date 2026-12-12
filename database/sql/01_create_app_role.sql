-- =====================================================================================================
-- Chanakya Research Commons: the APPLICATION login (run ONCE per PostgreSQL server, as a superuser).
--
--   psql -h localhost -U postgres -d postgres -f database/sql/01_create_app_role.sql
--   psql -h localhost -U postgres -d postgres -c "\password chanakya_app"      (type the password; never in a file)
--
-- Two logins, two jobs:
--   chanakya_migrator  owns the databases and tables; runs migrations (flask db upgrade) and the data copy.
--   chanakya_app       what the running website uses: read and write DATA only (see 02_grant_app_privileges.sql).
--                      It cannot create, alter, drop or truncate tables, create databases or roles, or change
--                      which migration a database is at.
-- This file contains no password: the role is created without one, then \password sets it interactively.
-- =====================================================================================================

CREATE ROLE chanakya_app
    LOGIN
    NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT
    CONNECTION LIMIT 30;                           -- website + scheduler + headroom (each process has its own pool)

-- Safety limits for every session of this login (an administrator can still change them later):
ALTER ROLE chanakya_app SET statement_timeout = '60s';                    -- no runaway query holds the database
ALTER ROLE chanakya_app SET lock_timeout = '10s';                         -- fail fast instead of queueing on locks
ALTER ROLE chanakya_app SET idle_in_transaction_session_timeout = '5min'; -- release locks of forgotten transactions

COMMENT ON ROLE chanakya_app IS 'Chanakya Research Commons web application: data read/write only (no DDL).';
