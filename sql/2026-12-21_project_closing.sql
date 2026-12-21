-- El Jefe AI: close / reopen projects (job filled, cancelled, on hold)
-- Run once in Supabase -> SQL Editor. Safe to re-run (IF NOT EXISTS).
-- Existing projects keep working: a null status is treated as "open".

alter table projects
  add column if not exists status                text default 'open',   -- open | closed
  add column if not exists closed_at             timestamptz,
  add column if not exists closed_outcome        text,                  -- filled_us | filled_elsewhere | cancelled
  add column if not exists closed_note           text,
  add column if not exists closed_candidate_id   text,                  -- who was placed (when filled by us)
  add column if not exists closed_candidate_name text;
