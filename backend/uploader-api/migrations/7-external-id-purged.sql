-- A purged upload frees its external_id (ADR 0012). Matches the baseline in
-- init/0-main.sql, which an existing database never re-runs.

BEGIN;

DROP INDEX IF EXISTS uploads_external_id_active_idx;
CREATE UNIQUE INDEX uploads_external_id_active_idx
    ON uploads (external_id)
    WHERE external_id IS NOT NULL
      AND status NOT IN ('Failed', 'Error', 'Aborted')
      AND purged_at IS NULL;

COMMIT;
