-- Applied by the PostgreSQL superuser in one transaction on every release and reset; every
-- statement converges, so a second run changes nothing.
DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'pyracast_owner') THEN
    CREATE ROLE pyracast_owner;
  END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'pyracast_app') THEN
    CREATE ROLE pyracast_app;
  END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'pyracast_links') THEN
    CREATE ROLE pyracast_links;
  END IF;
  EXECUTE format('REVOKE ALL ON DATABASE %I FROM PUBLIC, pyracast_links', current_database());
  EXECUTE format('GRANT CONNECT ON DATABASE %I TO pyracast_owner, pyracast_app, pyracast_links',
                 current_database());
  EXECUTE format('REVOKE CREATE ON DATABASE %I FROM pyracast_owner, pyracast_app', current_database());
END $$;
ALTER ROLE pyracast_owner LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
ALTER ROLE pyracast_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
-- One collector thread. Allow a reconnect while the previous backend exits.
ALTER ROLE pyracast_links LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
    CONNECTION LIMIT 2;
GRANT pyracast_owner TO CURRENT_USER WITH SET TRUE;
CREATE EXTENSION IF NOT EXISTS btree_gist WITH SCHEMA public;
CREATE EXTENSION IF NOT EXISTS pg_stat_statements WITH SCHEMA public;
REVOKE SELECT ON public.pg_stat_statements, public.pg_stat_statements_info FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION public.pg_stat_statements(boolean), public.pg_stat_statements_info()
    FROM PUBLIC;
-- The application role reads the counters, and the text of its own statements only.
GRANT SELECT ON public.pg_stat_statements, public.pg_stat_statements_info TO pyracast_app;
GRANT EXECUTE ON FUNCTION public.pg_stat_statements(boolean), public.pg_stat_statements_info()
    TO pyracast_app;
-- A statement's text carries its values, so no error, lock wait or temporary file line repeats it
-- in the server log; the application logs its slow statements without values.
DO $$
BEGIN
  EXECUTE format('ALTER DATABASE %I SET log_min_error_statement = panic', current_database());
  EXECUTE format('ALTER DATABASE %I SET log_temp_files = %L', current_database(), '16MB');
  EXECUTE format('ALTER DATABASE %I SET track_io_timing = on', current_database());
END $$;
ALTER SCHEMA public OWNER TO pyracast_owner;
SET LOCAL ROLE pyracast_owner;
REVOKE ALL ON SCHEMA public FROM PUBLIC, pyracast_links;
GRANT USAGE ON SCHEMA public TO pyracast_app, pyracast_links;
ALTER DEFAULT PRIVILEGES FOR ROLE pyracast_owner IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO pyracast_app;
ALTER DEFAULT PRIVILEGES FOR ROLE pyracast_owner IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO pyracast_app;
ALTER DEFAULT PRIVILEGES FOR ROLE pyracast_owner
    REVOKE ALL ON TABLES FROM pyracast_links;
ALTER DEFAULT PRIVILEGES FOR ROLE pyracast_owner
    REVOKE ALL ON SEQUENCES FROM pyracast_links;
ALTER DEFAULT PRIVILEGES FOR ROLE pyracast_owner IN SCHEMA public
    REVOKE ALL ON TABLES FROM pyracast_links;
ALTER DEFAULT PRIVILEGES FOR ROLE pyracast_owner IN SCHEMA public
    REVOKE ALL ON SEQUENCES FROM pyracast_links;
-- Only migrations, run by the owner, write the ledger; default privileges granted it to the app.
DO $$
BEGIN
  IF to_regclass('public.django_migrations') IS NOT NULL THEN
    REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON public.django_migrations FROM pyracast_app;
  END IF;
END $$;
RESET ROLE;

-- Before migration, keep the serving grants intact if the new schema is incomplete.
-- After migration or restore, replace the collector's table and column grants together.
DO $links$
BEGIN
  REVOKE ALL ON ALL TABLES IN SCHEMA public FROM pyracast_links;
  REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM pyracast_links;
  GRANT SELECT (id, deleted_at) ON public.accounts_tenant TO pyracast_links;
  GRANT SELECT (id, region_id) ON public.plants_plant TO pyracast_links;
  GRANT SELECT (id, tenant_id, deleted_at, status, revision, approved_revision,
                latitude, longitude, timezone) ON public.regions_region TO pyracast_links;
  GRANT SELECT, UPDATE (phase, revision, next_attempt, accepted_at, failure, lost_at,
      discovery, discard_at, page, secret, candidate, session, expires_at, renewing, pace,
      status, refusal, attempts, lease_token, lease_expires_at, due_at, dispatched_at,
      last_success) ON public.links_sourceaccount TO pyracast_links;
  GRANT SELECT (id, account_id, external_id, plant_id, revoked_at, missing, refusal, progress,
                denied_at, repaired_at, last_data_at, last_poll_at, missed_since, data_since,
                login_notice_at, permission_notice_at, hour_revision),
        UPDATE (refusal, progress, denied_at, repaired_at, last_data_at, last_poll_at,
                missed_since, missing, data_since, login_notice_at, permission_notice_at, hour_revision)
      ON public.links_sourcegrant TO pyracast_links;
  GRANT SELECT, INSERT, UPDATE (retired_at, serial, last_seen, model, rated_kw, repair,
      polled_at, sample_at, fresh, latest, last_data_at, missed_since, open_time, close_time)
      ON public.links_device TO pyracast_links;
  GRANT SELECT, INSERT, UPDATE ("values", revision, arrived_at)
      ON public.links_deviceday TO pyracast_links;
  GRANT SELECT, INSERT ON public.links_linkedhour TO pyracast_links;
  -- Django returns the identity after an insert. The payload stays unreadable.
  GRANT INSERT, SELECT (id) ON public.links_sourcereply TO pyracast_links;
EXCEPTION WHEN undefined_table OR undefined_column THEN
  NULL;
END $links$;
