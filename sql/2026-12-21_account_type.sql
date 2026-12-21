-- El Jefe AI: two kinds of account, agency recruiters and in-house talent teams.
-- Run once in Supabase -> SQL Editor. Safe to run twice.
-- Existing accounts have no value and are treated as agency, so nothing changes for them.
-- New sign-ups choose a type on the sign-up form; the API copies it here the first time it reads the account.

alter table profiles
  add column if not exists account_type text;   -- 'agency' | 'inhouse'
