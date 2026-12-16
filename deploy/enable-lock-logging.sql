-- Run as the DBA on the intended database. Existing pooled connections need to reconnect.
\set ON_ERROR_STOP on
SELECT format('ALTER DATABASE %I SET log_lock_waits = on', current_database()) \gexec
SELECT format('ALTER DATABASE %I SET deadlock_timeout = %L', current_database(), '1s') \gexec
\connect :DBNAME
SELECT current_database(), current_setting('log_lock_waits') AS log_lock_waits,
       current_setting('deadlock_timeout') AS deadlock_timeout;
