-- El Jefe AI: concrete pay + role details on projects
-- Run once in Supabase -> SQL Editor. Safe to re-run (IF NOT EXISTS).
-- Until this is run, new projects still save fine; the new fields are simply skipped.

alter table projects
  add column if not exists salary_currency   text,
  add column if not exists salary_min        numeric,
  add column if not exists salary_max        numeric,
  add column if not exists salary_period     text,      -- year | month | day | hour
  add column if not exists salary_negotiable boolean default false,
  add column if not exists salary_extras     text[],    -- e.g. {Bonus,Commission,Equity,Allowances}
  add column if not exists salary_extras_note text,     -- e.g. "2 to 3 months guaranteed"
  add column if not exists employment_type   text,      -- Permanent | Contract | Temp
  add column if not exists work_arrangement  text,      -- On-site | Hybrid | Remote
  add column if not exists seniority         text;

-- The existing salary_band text column stays and is still filled with a readable summary
-- (for example "HKD 45,000–60,000 per month + Bonus"), so the project page keeps working.
