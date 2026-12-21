-- El Jefe AI: only company email addresses can create an account (enforced in the database).
-- The signup form already blocks personal addresses, but anyone can skip the form and call the
-- sign-up service directly. This makes the database refuse them too.
--
-- Run in Supabase -> SQL Editor.  Safe to run twice.
-- Existing accounts are NOT affected: only new sign-ups and changes of email address are checked.
-- The list below matches frontend/lib/workEmail.ts. Keep the two in step.

-- 1) Helper: true for a personal / free mailbox address
create or replace function public.is_free_email(addr text)
returns boolean
language sql
immutable
as $$
  select case
    when split_part(lower(trim(addr)), '@', 2) = '' then false
    else
      split_part(lower(trim(addr)), '@', 2) = any (array[
        'gmail.com', 'googlemail.com', 'icloud.com', 'me.com', 'mac.com', 'aol.com', 'msn.com',
        'proton.me', 'protonmail.com', 'pm.me', 'gmx.com', 'gmx.net', 'gmx.de', 'mail.com', 'zoho.com',
        'yandex.com', 'yandex.ru', 'qq.com', '163.com', '126.com', '139.com', 'sina.com', 'sohu.com',
        'foxmail.com', 'naver.com', 'daum.net', 'hanmail.net', 'rediffmail.com', 'web.de', 't-online.de',
        'orange.fr', 'free.fr', 'laposte.net', 'btinternet.com', 'sky.com', 'tutanota.com', 'tuta.io',
        'fastmail.com', 'hey.com', 'duck.com', 'mailinator.com', 'guerrillamail.com', '10minutemail.com',
        'tempmail.com', 'yopmail.com'
      ])
      -- providers with many regional domains: yahoo.co.uk, hotmail.com.hk, outlook.sg, live.com.au ...
      or split_part(lower(trim(addr)), '@', 2) ~ '^(yahoo|hotmail|outlook|live|ymail|rocketmail)\.'
  end
$$;

-- 2) Trigger function: refuse a new user, or a changed email, that is a personal address
create or replace function public.block_personal_signups()
returns trigger
language plpgsql
as $$
begin
  if tg_op = 'INSERT' then
    if public.is_free_email(new.email) then
      raise exception 'Please use your company email address.';
    end if;
  elsif new.email is distinct from old.email then
    if public.is_free_email(new.email) then
      raise exception 'Please use your company email address.';
    end if;
  end if;
  return new;
end;
$$;

-- 3) Attach it to the sign-up table
drop trigger if exists block_personal_signups on auth.users;
create trigger block_personal_signups
  before insert or update of email on auth.users
  for each row execute function public.block_personal_signups();


-- ── CHECK IT (changes nothing). Expected: true, true, true, true, false, false, false ──
-- select addr, public.is_free_email(addr) as blocked
-- from (values ('a@gmail.com'), ('A@GMAIL.COM'), ('a@yahoo.com.hk'), ('a@outlook.sg'),
--              ('a@hsbc.com.hk'), ('a@liveperson.com'), ('a@outlookgroup.com')) as t(addr);

-- ── UNDO (e.g. to add a Gmail test user from the Supabase dashboard) ──
-- drop trigger if exists block_personal_signups on auth.users;
