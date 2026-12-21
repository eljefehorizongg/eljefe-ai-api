-- Format CV and Market Map are part of the monthly plans. Accounts without a plan get 3 free tries of each.
-- These two counters track the tries used. Safe to run more than once.
alter table profiles add column if not exists free_cv_uses integer not null default 0;
alter table profiles add column if not exists free_mm_uses integer not null default 0;

-- Undo:
-- alter table profiles drop column if exists free_cv_uses;
-- alter table profiles drop column if exists free_mm_uses;
