-- Least-privilege PostgreSQL role setup for production / staging.
-- Run as a cluster superuser / migration admin before starting the API or worker.
-- Replace <MIGRATION_PASSWORD> and <APP_PASSWORD> via your secret manager.

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agentic_migrator') THEN
        CREATE ROLE agentic_migrator LOGIN PASSWORD '<MIGRATION_PASSWORD>';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agentic_app') THEN
        CREATE ROLE agentic_app LOGIN PASSWORD '<APP_PASSWORD>';
    END IF;
END
$$;

-- Migration role owns schema changes (used only by one-shot `alembic upgrade head`).
GRANT ALL PRIVILEGES ON DATABASE agentic_teammate TO agentic_migrator;

-- Application role gets DML only (no DDL, no schema ownership).
GRANT USAGE ON SCHEMA public TO agentic_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO agentic_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO agentic_app;

-- Append-only enforcement on audit_log: INSERT and SELECT only.
REVOKE UPDATE, DELETE, TRUNCATE ON TABLE audit_log FROM agentic_app;
GRANT SELECT, INSERT ON TABLE audit_log TO agentic_app;
