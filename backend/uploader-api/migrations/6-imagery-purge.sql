-- Purged imagery (ADR 0012). Matches the baseline in init/0-main.sql, which an
-- existing database never re-runs.

ALTER TABLE uploads
    -- Set before anything is deleted, so the next run finishes a purge that
    -- stopped part-way.
    ADD COLUMN IF NOT EXISTS purge_started_at TIMESTAMPTZ,
    -- The row stays, so the next runs can clear a tilepack written after it.
    ADD COLUMN IF NOT EXISTS purged_at TIMESTAMPTZ;

ALTER TABLE imagery_changes
    -- Required for an admin purge.
    ADD COLUMN IF NOT EXISTS reason TEXT;
