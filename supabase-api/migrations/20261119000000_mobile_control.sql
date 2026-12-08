BEGIN;
CREATE SCHEMA IF NOT EXISTS app_mobile;
REVOKE ALL ON SCHEMA app_mobile FROM PUBLIC, anon, authenticated;
CREATE TABLE IF NOT EXISTS app_mobile.sessions (
 id uuid PRIMARY KEY, token_hash text UNIQUE NOT NULL, refresh_hash text UNIQUE NOT NULL,
 source text NOT NULL, source_key text NOT NULL, company_id uuid NOT NULL,
 credential_signature text NOT NULL, expires_at timestamptz NOT NULL, refresh_expires_at timestamptz NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS app_mobile.rate_limits (
 key text PRIMARY KEY, attempts integer NOT NULL DEFAULT 0, reset_at timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS app_mobile.projects (
 company_id uuid NOT NULL, project_key text NOT NULL, revision uuid NOT NULL,
 name text NOT NULL, kind text NOT NULL CHECK(kind IN ('pdf','dxf')),
 owner_username text NOT NULL, manifest jsonb NOT NULL, files jsonb NOT NULL,
 updated_at timestamptz NOT NULL DEFAULT now(), deleted_at timestamptz,
 PRIMARY KEY(company_id,project_key)
);
CREATE TABLE IF NOT EXISTS app_mobile.operations (
 id uuid PRIMARY KEY, company_id uuid NOT NULL, principal_id text NOT NULL,
 entity text NOT NULL, kind text NOT NULL, base_revision text NOT NULL,
 payload jsonb NOT NULL, uploads jsonb NOT NULL DEFAULT '{}', receipt jsonb,
 state text NOT NULL DEFAULT 'reserved' CHECK(state IN ('reserved','uploaded','committed','conflict')),
 expires_at timestamptz NOT NULL DEFAULT now()+interval '20 minutes',
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS mobile_live_publication ON app_mobile.operations(company_id,entity)
 WHERE state IN ('reserved','uploaded');
CREATE TABLE IF NOT EXISTS app_mobile.catalogs (
 company_id uuid PRIMARY KEY, revision uuid NOT NULL, file_id text NOT NULL,
 index jsonb NOT NULL DEFAULT '[]', updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS app_mobile.configuration (
 key text PRIMARY KEY, value jsonb NOT NULL
);
INSERT INTO app_mobile.configuration(key,value) VALUES ('pwa_coordinator_ready','false') ON CONFLICT DO NOTHING;
ALTER TABLE app_mobile.sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE app_mobile.rate_limits ENABLE ROW LEVEL SECURITY;
ALTER TABLE app_mobile.projects ENABLE ROW LEVEL SECURITY;
ALTER TABLE app_mobile.operations ENABLE ROW LEVEL SECURITY;
ALTER TABLE app_mobile.catalogs ENABLE ROW LEVEL SECURITY;
ALTER TABLE app_mobile.configuration ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON ALL TABLES IN SCHEMA app_mobile FROM PUBLIC, anon, authenticated;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA app_mobile FROM PUBLIC, anon, authenticated;
COMMIT;
