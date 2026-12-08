BEGIN;
CREATE TABLE IF NOT EXISTS app_mobile.report_requests (
    operation_id uuid PRIMARY KEY,
    company_id uuid NOT NULL,
    principal_id text NOT NULL,
    report_id bigint NOT NULL,
    expected_photos smallint NOT NULL CHECK (expected_photos BETWEEN 0 AND 3),
    confirmed boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE app_mobile.report_requests ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON app_mobile.report_requests FROM PUBLIC, anon, authenticated;
COMMIT;
