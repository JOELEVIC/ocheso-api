-- =============================================================================
-- Ocheso Academy — foundation (week 1 of docs/OCHESO_ACADEMY_SPEC.md)
-- =============================================================================
-- Applied by hand after platforms.sql (db/apply.sh), idempotent: safe to run
-- more than once. The rules of schema.sql hold here too:
--   * authorisation lives in row level security and column grants, never in
--     the API, which forwards the caller's JWT and holds no service-role key;
--   * anything privileged goes through a SECURITY DEFINER function that checks
--     who is asking, and staff actions write to an append-only audit log;
--   * the API's machine requests come through one dispatcher, academy_call,
--     signed with the referee's key and limited to its own `ac-*` kinds.
--
-- What this file holds so far (spec §3.1–§3.3, §4.3):
--   academy_countries   the switchboard: per country, payments/payouts on/off
--   academy_staff       who runs the academy, by role and country
--   academy_audit       every staff action, append-only (private)
--   academy_waitlist    payments / wallet / juniors waitlists
--   academy_members     the academy profile of an adult Ocheso account
--   academy_call        the signed dispatcher (only ac-ping for now)
--
-- Errors: academy functions raise SQLSTATE 'OA' + the HTTP status (OA400,
-- OA403, OA404, OA409, OA429) with a sentence for people as the message and a
-- stable code word as the HINT. core/db.py fail() passes both through as
-- {detail, code}.
-- =============================================================================

-- The booking exclusion constraint (week 4) needs btree_gist. In `extensions`,
-- like pgcrypto (schema.sql), so pinned search paths keep finding it.
create extension if not exists btree_gist with schema extensions;

-- -----------------------------------------------------------------------------
-- Errors
-- -----------------------------------------------------------------------------
create or replace function private.ac_fail(p_status int, p_code text, p_message text)
returns void language plpgsql as $$
begin
  raise exception '%', p_message using errcode = 'OA' || p_status::text, hint = p_code;
end $$;
revoke all on function private.ac_fail(int, text, text) from public, anon, authenticated;

-- The terms a member accepts at joining. Bump it when the terms change: a join
-- that names an older version is refused, so nobody accepts text they never saw.
create or replace function private.ac_terms_version()
returns text language sql immutable as $$ select 'academy-2027-01' $$;
revoke all on function private.ac_terms_version() from public, anon, authenticated;

-- Adults only (spec §3.3). Year and month of birth: 18 or older in the current
-- month. Kept to the month on purpose - the day would be more data than the
-- rule needs.
create or replace function private.ac_is_adult(p_year int, p_month int)
returns boolean language sql stable as $$
  select p_year * 12 + p_month
         <= (extract(year from now())::int - 18) * 12 + extract(month from now())::int
$$;
revoke all on function private.ac_is_adult(int, int) from public, anon, authenticated;

-- =============================================================================
-- Countries: the switchboard (spec §3.1)
-- =============================================================================
-- A country missing from this table has everything off. Players from anywhere
-- may join and use the free services; money moves only where payments_on.
create table if not exists public.academy_countries (
  code              text primary key check (code ~ '^[A-Z]{2}$'),
  name              text not null check (char_length(name) between 2 and 60),
  currency          text not null check (currency ~ '^[A-Z]{3}$'),
  timezone          text not null,
  provider          text check (provider in ('paystack')),
  payments_on       boolean not null default false,
  payouts_on        boolean not null default false,
  services          jsonb not null default '{}'::jsonb check (jsonb_typeof(services) = 'object'),
  -- Per 60 minutes, in minor units; pro-rated by lesson length. Null: no minimum.
  min_price_minor   bigint check (min_price_minor > 0),
  payout_min_minor  bigint not null default 0 check (payout_min_minor >= 0),
  -- VAT on Ocheso's commission, in basis points. 0 until the position is confirmed.
  vat_bps           int not null default 0 check (vat_bps between 0 and 5000),
  launched_at       timestamptz,
  created_at        timestamptz not null default now(),
  updated_at        timestamptz not null default now(),
  -- Money can't move without a provider to move it.
  check (provider is not null or (not payments_on and not payouts_on))
);

drop trigger if exists academy_countries_touch on public.academy_countries;
create trigger academy_countries_touch before update on public.academy_countries
  for each row execute function public.touch_updated_at();

-- Nigeria first (decided 2026-12-12): Paystack, ₦5,000 an hour minimum and
-- payout floor, commission 25/20/15% at 20/100 hours taught, 10% on students a
-- coach invites. Seeded with payments and payouts OFF: an admin switches them on
-- at launch. Ghana is next and has no provider yet. `do nothing` on conflict,
-- so re-applying never undoes a change made in the console.
insert into public.academy_countries
  (code, name, currency, timezone, provider, min_price_minor, payout_min_minor, services)
values
  ('NG', 'Nigeria', 'NGN', 'Africa/Lagos', 'paystack', 500000, 500000,
   '{"news": true, "guides": true, "tournaments": true, "wallet": false,
     "payout_weekday": 1, "payout_hour": 9, "payout_confirm": true,
     "commission": {"tiers": [[0, 2500], [20, 2000], [100, 1500]], "invited_bps": 1000}}'::jsonb),
  ('GH', 'Ghana', 'GHS', 'Africa/Accra', null, null, 0,
   '{"news": false, "guides": true, "tournaments": false, "wallet": false}'::jsonb)
on conflict (code) do nothing;

-- =============================================================================
-- Staff and the audit log (spec §3.2)
-- =============================================================================
create table if not exists public.academy_staff (
  id          uuid primary key default gen_random_uuid(),
  user_id     uuid not null references public.profiles(id) on delete cascade,
  role        text not null check (role in ('admin', 'reviewer', 'editor', 'finance', 'support')),
  -- Null: every country.
  country     text check (country ~ '^[A-Z]{2}$'),
  granted_by  uuid references public.profiles(id) on delete set null,
  granted_at  timestamptz not null default now()
);
create unique index if not exists academy_staff_one
  on public.academy_staff (user_id, role, coalesce(country, ''));

-- Whether the caller holds `p_role` (or admin) for `p_country`. A country-scoped
-- grant covers only that country; asking with p_country null (an action on
-- every country) needs a grant with no country.
create or replace function private.academy_is(p_role text, p_country text default null)
returns boolean language sql stable security definer set search_path = public, extensions as $$
  select exists (
    select 1 from public.academy_staff s
     where s.user_id = auth.uid()
       and (s.role = p_role or s.role = 'admin')
       and (s.country is null or s.country = p_country)
  )
$$;
revoke all on function private.academy_is(text, text) from public, anon, authenticated;
-- A policy helper: row level security calls it as the person asking. It says
-- only whether they hold a role, which they can read in academy_staff anyway.
grant execute on function private.academy_is(text, text) to authenticated;

create table if not exists private.academy_audit (
  id            bigserial primary key,
  actor         uuid,
  action        text not null,
  subject_type  text,
  subject_id    text,
  before        jsonb,
  after         jsonb,
  at            timestamptz not null default now()
);
revoke all on private.academy_audit from public, anon, authenticated;
revoke all on sequence private.academy_audit_id_seq from public, anon, authenticated;

-- Append-only, for everyone: the owner of the table included, since a trigger
-- runs whoever is asking.
create or replace function private.academy_audit_frozen()
returns trigger language plpgsql as $$
begin
  raise exception 'the academy audit log is append-only' using errcode = 'insufficient_privilege';
end $$;
revoke all on function private.academy_audit_frozen() from public, anon, authenticated;

drop trigger if exists academy_audit_frozen on private.academy_audit;
create trigger academy_audit_frozen before update or delete on private.academy_audit
  for each row execute function private.academy_audit_frozen();

create or replace function private.ac_audit(p_action text, p_type text, p_id text, p_before jsonb, p_after jsonb)
returns void language sql security definer set search_path = public, extensions as $$
  insert into private.academy_audit (actor, action, subject_type, subject_id, before, after)
  values (auth.uid(), p_action, p_type, p_id, p_before, p_after);
$$;
revoke all on function private.ac_audit(text, text, text, jsonb, jsonb) from public, anon, authenticated;

-- =============================================================================
-- Waitlists (spec §3.2)
-- =============================================================================
create table if not exists public.academy_waitlist (
  profile_id  uuid not null default auth.uid() references public.profiles(id) on delete cascade,
  kind        text not null check (kind in ('payments', 'wallet', 'juniors')),
  country     text not null check (country ~ '^[A-Z]{2}$'),
  created_at  timestamptz not null default now(),
  primary key (profile_id, kind)
);

-- =============================================================================
-- Members: the academy profile of an adult account (spec §3.3)
-- =============================================================================
create table if not exists public.academy_members (
  profile_id     uuid primary key references public.profiles(id) on delete cascade,
  birth_year     int not null check (birth_year between 1900 and 2100),
  birth_month    smallint not null check (birth_month between 1 and 12),
  country        text not null check (country ~ '^[A-Z]{2}$'),
  timezone       text not null check (char_length(timezone) between 1 and 64),
  languages      text[] not null default '{en}'
                 check (cardinality(languages) between 1 and 8
                        and array_to_string(languages, ',') ~ '^[a-z]{2,3}(,[a-z]{2,3})*$'),
  roles          text[] not null default '{player}'
                 check (roles <@ array['player', 'coach', 'pro', 'official']::text[]
                        and 'player' = any (roles)),
  -- Per field: "public" or "private". Fields not named are public.
  visibility     jsonb not null default '{}'::jsonb,
  -- The coach whose link brought them. Set once, at joining; never changes.
  invited_by     uuid references public.profiles(id) on delete set null,
  terms_version  text not null,
  joined_at      timestamptz not null default now(),
  created_at     timestamptz not null default now(),
  updated_at     timestamptz not null default now()
);

drop trigger if exists academy_members_touch on public.academy_members;
create trigger academy_members_touch before update on public.academy_members
  for each row execute function public.touch_updated_at();

-- What no check constraint can say: the timezone is a real one, visibility
-- names only known fields, and nobody under 18 gets a row - whoever inserts it.
create or replace function private.academy_members_guard()
returns trigger language plpgsql security definer set search_path = public, extensions as $$
declare
  k text;
  v jsonb;
begin
  if tg_op = 'INSERT' and not private.ac_is_adult(new.birth_year, new.birth_month) then
    perform private.ac_fail(403, 'adults_only', 'Ocheso Academy is for adults (18 and over) for now.');
  end if;
  if tg_op = 'UPDATE' and (new.birth_year, new.birth_month, new.invited_by, new.terms_version, new.joined_at)
                          is distinct from (old.birth_year, old.birth_month, old.invited_by, old.terms_version, old.joined_at) then
    perform private.ac_fail(403, 'immutable_field', 'That part of an academy profile can''t be changed.');
  end if;
  if not exists (select 1 from pg_timezone_names where name = new.timezone) then
    perform private.ac_fail(400, 'invalid_timezone', 'That isn''t a time zone we know.');
  end if;
  if jsonb_typeof(new.visibility) <> 'object' then
    perform private.ac_fail(400, 'invalid_visibility', 'Visibility must be a list of fields.');
  end if;
  for k, v in select * from jsonb_each(new.visibility) loop
    if k not in ('country', 'languages', 'ratings', 'goals', 'games') or v not in ('"public"', '"private"') then
      perform private.ac_fail(400, 'invalid_visibility', format('Visibility of %s can only be public or private.', k));
    end if;
  end loop;
  return new;
end $$;
revoke all on function private.academy_members_guard() from public, anon, authenticated;

drop trigger if exists academy_members_guard on public.academy_members;
create trigger academy_members_guard before insert or update on public.academy_members
  for each row execute function private.academy_members_guard();

-- The coach behind an invite code. Coaches arrive in week 3 (spec §3.3), which
-- replaces this with a lookup on public.coaches; until then no code resolves.
create or replace function private.ac_coach_by_invite(p_code text)
returns uuid language sql stable as $$ select null::uuid $$;
revoke all on function private.ac_coach_by_invite(text) from public, anon, authenticated;

-- =============================================================================
-- Row level security
-- =============================================================================
alter table public.academy_countries enable row level security;
alter table public.academy_staff     enable row level security;
alter table public.academy_waitlist  enable row level security;
alter table public.academy_members   enable row level security;

drop policy if exists academy_countries_read on public.academy_countries;
create policy academy_countries_read on public.academy_countries
  for select to anon, authenticated using (true);

drop policy if exists academy_staff_read on public.academy_staff;
create policy academy_staff_read on public.academy_staff
  for select to authenticated using (user_id = auth.uid() or private.academy_is('admin'));

drop policy if exists academy_waitlist_own on public.academy_waitlist;
create policy academy_waitlist_own on public.academy_waitlist
  for all to authenticated using (profile_id = auth.uid()) with check (profile_id = auth.uid());

-- Your own row; support and reviewers see members of their countries. Everyone
-- else reads a member through academy_profile(), which applies visibility.
drop policy if exists academy_members_read on public.academy_members;
create policy academy_members_read on public.academy_members
  for select to authenticated
  using (profile_id = auth.uid() or private.academy_is('support', country) or private.academy_is('reviewer', country));

drop policy if exists academy_members_update on public.academy_members;
create policy academy_members_update on public.academy_members
  for update to authenticated using (profile_id = auth.uid()) with check (profile_id = auth.uid());

-- RLS decides which ROWS; grants decide which COLUMNS. Supabase grants ALL to
-- anon and authenticated by default, so everything is revoked first.
revoke all on public.academy_countries, public.academy_staff, public.academy_waitlist, public.academy_members
  from public, anon, authenticated;
grant select on public.academy_countries to anon, authenticated;
grant select on public.academy_staff to authenticated;
grant select, delete on public.academy_waitlist to authenticated;
grant insert (kind, country) on public.academy_waitlist to authenticated;
grant select on public.academy_members to authenticated;
grant update (timezone, languages, visibility) on public.academy_members to authenticated;

-- =============================================================================
-- Functions people call
-- =============================================================================

-- Join the academy: one row per account, adults only, current terms only.
create or replace function public.academy_join(
  p_birth_year int, p_birth_month int, p_country text, p_timezone text,
  p_languages text[], p_terms_version text, p_invite_code text default null)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me     uuid := auth.uid();
  coach  uuid;
  m      public.academy_members;
begin
  if me is null or not exists (select 1 from profiles where id = me and kind = 'account') then
    perform private.ac_fail(403, 'account_required', 'Sign in with an Ocheso account first.');
  end if;
  perform private.throttle('ac-join:' || me::text, 10, 3600);
  if exists (select 1 from academy_members where profile_id = me) then
    perform private.ac_fail(409, 'already_joined', 'You''re already in Ocheso Academy.');
  end if;
  if p_terms_version is distinct from private.ac_terms_version() then
    perform private.ac_fail(409, 'terms_outdated', 'The terms have changed. Reload the page to read the current ones.');
  end if;
  if p_country is null or p_country !~ '^[A-Z]{2}$' then
    perform private.ac_fail(400, 'invalid_country', 'Choose your country.');
  end if;
  if p_birth_year is null or p_birth_month is null or p_birth_month not between 1 and 12
     or p_birth_year not between 1900 and extract(year from now())::int then
    perform private.ac_fail(400, 'invalid_birth_date', 'Enter the month and year you were born.');
  end if;
  if not private.ac_is_adult(p_birth_year, p_birth_month) then
    perform private.ac_fail(403, 'adults_only', 'Ocheso Academy is for adults (18 and over) for now.');
  end if;
  if p_invite_code is not null and p_invite_code ~ '^[A-Za-z0-9]{4,16}$' then
    coach := private.ac_coach_by_invite(upper(p_invite_code));
    if coach = me then
      coach := null;
    end if;
  end if;

  insert into academy_members (profile_id, birth_year, birth_month, country, timezone, languages, invited_by, terms_version)
  values (me, p_birth_year, p_birth_month::smallint, p_country, p_timezone,
          coalesce(nullif(p_languages, '{}'), '{en}'), coach, p_terms_version)
  returning * into m;

  -- The profile's country, if it had none: the flag shown on pairings.
  update profiles set country = p_country where id = me and country is null;

  return to_jsonb(m) - 'birth_year' - 'birth_month';
end $$;

-- Add or remove the profiles you choose yourself. "coach" comes only from a
-- coach listing (week 3); "player" is always there.
create or replace function public.academy_set_roles(p_pro boolean, p_official boolean)
returns text[] language plpgsql security definer set search_path = public, extensions as $$
declare
  me  uuid := auth.uid();
  cur text[];
  nxt text[];
begin
  select roles into cur from academy_members where profile_id = me for update;
  if cur is null then
    perform private.ac_fail(404, 'not_joined', 'Join Ocheso Academy first.');
  end if;
  nxt := array['player'];
  if 'coach' = any (cur) then nxt := nxt || 'coach'::text; end if;
  if p_pro then nxt := nxt || 'pro'::text; end if;
  if p_official then nxt := nxt || 'official'::text; end if;
  update academy_members set roles = nxt where profile_id = me;
  return nxt;
end $$;

-- Everything the academy's pages need about the caller, in one read.
create or replace function public.academy_me()
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select jsonb_build_object(
    'profile', (select jsonb_build_object('id', p.id, 'username', p.username, 'display_name', p.display_name,
                                          'avatar_url', p.avatar_url, 'country', p.country)
                  from profiles p where p.id = auth.uid()),
    'member', (select to_jsonb(m) - 'birth_year' - 'birth_month'
                 from academy_members m where m.profile_id = auth.uid()),
    'country', (select to_jsonb(c) - 'created_at' - 'updated_at'
                  from academy_countries c
                 where c.code = coalesce((select country from academy_members where profile_id = auth.uid()),
                                         (select country from profiles where id = auth.uid()))),
    'staff', coalesce((select jsonb_agg(jsonb_build_object('role', s.role, 'country', s.country) order by s.role)
                         from academy_staff s where s.user_id = auth.uid()), '[]'::jsonb),
    'waitlists', coalesce((select jsonb_agg(w.kind order by w.kind)
                             from academy_waitlist w where w.profile_id = auth.uid()), '[]'::jsonb),
    'terms_version', private.ac_terms_version()
  )
  where auth.uid() is not null
$$;

-- A member as anyone may see them, with their visibility choices applied.
-- Null for someone who isn't a member.
create or replace function public.academy_profile(p_username text)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select jsonb_strip_nulls(jsonb_build_object(
    'username', p.username,
    'display_name', p.display_name,
    'avatar_url', p.avatar_url,
    'country', case when coalesce(m.visibility ->> 'country', 'public') = 'public' then m.country end,
    'languages', case when coalesce(m.visibility ->> 'languages', 'public') = 'public' then to_jsonb(m.languages) end,
    'roles', to_jsonb(m.roles),
    'joined_at', m.joined_at
  ))
    from profiles p
    join academy_members m on m.profile_id = p.id
   where p.username = lower(p_username)
$$;

-- -----------------------------------------------------------------------------
-- Staff functions. Every change is checked here and written to the audit log.
-- -----------------------------------------------------------------------------

-- Change a country, or add one. Switching payments or payouts ON needs the
-- country code typed again as p_confirm: it is the switch that lets money move.
create or replace function public.academy_set_country(p_code text, p_changes jsonb, p_confirm text default null)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  before_row public.academy_countries;
  after_row  public.academy_countries;
  k          text;
  turning_on boolean;
begin
  if not private.academy_is('admin') then
    perform private.ac_fail(403, 'staff_only', 'Only an academy admin can change countries.');
  end if;
  if p_code is null or p_code !~ '^[A-Z]{2}$' then
    perform private.ac_fail(400, 'invalid_country', 'A country is two capital letters, like NG.');
  end if;
  if p_changes is null or jsonb_typeof(p_changes) <> 'object' or p_changes = '{}'::jsonb then
    perform private.ac_fail(400, 'nothing_to_change', 'Nothing to change.');
  end if;
  for k in select jsonb_object_keys(p_changes) loop
    if k not in ('name', 'currency', 'timezone', 'provider', 'payments_on', 'payouts_on', 'services',
                 'min_price_minor', 'payout_min_minor', 'vat_bps', 'launched_at') then
      perform private.ac_fail(400, 'unknown_field', format('%s isn''t a country setting.', k));
    end if;
  end loop;
  if p_changes ? 'timezone' and not exists (select 1 from pg_timezone_names where name = p_changes ->> 'timezone') then
    perform private.ac_fail(400, 'invalid_timezone', 'That isn''t a time zone we know.');
  end if;

  select * into before_row from academy_countries where code = p_code for update;
  turning_on := (coalesce((p_changes ->> 'payments_on')::boolean, false) and not coalesce(before_row.payments_on, false))
             or (coalesce((p_changes ->> 'payouts_on')::boolean, false) and not coalesce(before_row.payouts_on, false));
  if turning_on and p_confirm is distinct from p_code then
    perform private.ac_fail(409, 'confirm_required',
      format('Switching money on in %s needs the country code typed again to confirm.', p_code));
  end if;

  if before_row.code is null then
    if not (p_changes ? 'name' and p_changes ? 'currency' and p_changes ? 'timezone') then
      perform private.ac_fail(400, 'country_incomplete', 'A new country needs a name, a currency and a time zone.');
    end if;
    insert into academy_countries (code, name, currency, timezone) values
      (p_code, p_changes ->> 'name', p_changes ->> 'currency', p_changes ->> 'timezone');
  end if;

  update academy_countries c set
    name             = coalesce(p_changes ->> 'name', c.name),
    currency         = coalesce(p_changes ->> 'currency', c.currency),
    timezone         = coalesce(p_changes ->> 'timezone', c.timezone),
    provider         = case when p_changes ? 'provider' then p_changes ->> 'provider' else c.provider end,
    payments_on      = coalesce((p_changes ->> 'payments_on')::boolean, c.payments_on),
    payouts_on       = coalesce((p_changes ->> 'payouts_on')::boolean, c.payouts_on),
    services         = coalesce(p_changes -> 'services', c.services),
    min_price_minor  = case when p_changes ? 'min_price_minor' then (p_changes ->> 'min_price_minor')::bigint else c.min_price_minor end,
    payout_min_minor = coalesce((p_changes ->> 'payout_min_minor')::bigint, c.payout_min_minor),
    vat_bps          = coalesce((p_changes ->> 'vat_bps')::int, c.vat_bps),
    launched_at      = case when p_changes ? 'launched_at' then (p_changes ->> 'launched_at')::timestamptz else c.launched_at end
  where c.code = p_code
  returning * into after_row;

  perform private.ac_audit('country.set', 'country', p_code,
                           case when before_row.code is null then null else to_jsonb(before_row) end,
                           to_jsonb(after_row));
  return to_jsonb(after_row);
end $$;

-- Grant or remove a staff role. Global admins only; nobody removes their own
-- last admin grant, so the academy can't lock itself out.
create or replace function public.academy_set_staff(p_user uuid, p_role text, p_country text, p_on boolean)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  row_before public.academy_staff;
  row_after  public.academy_staff;
begin
  if not private.academy_is('admin') then
    perform private.ac_fail(403, 'staff_only', 'Only an academy admin can change staff.');
  end if;
  if p_role not in ('admin', 'reviewer', 'editor', 'finance', 'support') then
    perform private.ac_fail(400, 'invalid_role', 'That isn''t an academy role.');
  end if;
  if p_country is not null and p_country !~ '^[A-Z]{2}$' then
    perform private.ac_fail(400, 'invalid_country', 'A country is two capital letters, like NG.');
  end if;
  if not exists (select 1 from profiles where id = p_user and kind = 'account') then
    perform private.ac_fail(404, 'no_such_account', 'No such account.');
  end if;
  select * into row_before from academy_staff
   where user_id = p_user and role = p_role and coalesce(country, '') = coalesce(p_country, '');

  if p_on then
    if row_before.id is not null then
      return to_jsonb(row_before);
    end if;
    insert into academy_staff (user_id, role, country, granted_by)
    values (p_user, p_role, p_country, auth.uid()) returning * into row_after;
    perform private.ac_audit('staff.grant', 'staff', row_after.id::text, null, to_jsonb(row_after));
    return to_jsonb(row_after);
  end if;

  if row_before.id is null then
    return null;
  end if;
  if p_user = auth.uid() and p_role = 'admin' and p_country is null
     and not exists (select 1 from academy_staff where role = 'admin' and country is null and user_id <> p_user) then
    perform private.ac_fail(409, 'last_admin', 'You''re the only academy admin. Add another before removing yourself.');
  end if;
  delete from academy_staff where id = row_before.id;
  perform private.ac_audit('staff.revoke', 'staff', row_before.id::text, to_jsonb(row_before), null);
  return null;
end $$;

-- The audit log, newest first, for admins. p_before pages backwards by id.
create or replace function public.academy_audit_log(p_limit int default 50, p_before bigint default null)
returns jsonb language plpgsql stable security definer set search_path = public, extensions as $$
begin
  if not private.academy_is('admin') then
    perform private.ac_fail(403, 'staff_only', 'Only an academy admin can read the audit log.');
  end if;
  return coalesce((
    select jsonb_agg(to_jsonb(a) order by a.id desc)
      from (select * from private.academy_audit
             where p_before is null or id < p_before
             order by id desc
             limit least(greatest(coalesce(p_limit, 50), 1), 200)) a), '[]'::jsonb);
end $$;

-- Waitlist sizes by kind and country, for staff of any role.
create or replace function public.academy_waitlist_counts()
returns jsonb language plpgsql stable security definer set search_path = public, extensions as $$
begin
  if not exists (select 1 from academy_staff where user_id = auth.uid()) then
    perform private.ac_fail(403, 'staff_only', 'Only academy staff can see waitlists.');
  end if;
  return coalesce((select jsonb_agg(jsonb_build_object('kind', kind, 'country', country, 'n', n) order by kind, country)
                     from (select kind, country, count(*) as n from academy_waitlist group by kind, country) w),
                  '[]'::jsonb);
end $$;

-- =============================================================================
-- The dispatcher (spec §4.3)
-- =============================================================================
-- Requests the API signs for the academy: Paystack settlement, payouts, link
-- checks, the tick. The signature over the whole payload is checked first
-- (private.machine_request, db/agents.sql), and kinds outside this list are
-- refused, so nothing signed for system_call, org_call, embed_call, the
-- referee or the agents can be replayed here - nor the reverse, since every
-- other dispatcher refuses ac-* kinds. Weeks 2-5 add kinds to the list.
create or replace function public.academy_call(p_payload text, p_sig text)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  body jsonb := private.machine_request(p_payload, p_sig, p_payload::jsonb ->> 'kind');
  k    text := body ->> 'kind';
begin
  if k is null or not k = any (array['ac-ping']) then
    raise exception 'that request is for something else' using errcode = '28000';
  end if;
  case k
    when 'ac-ping' then
      return jsonb_build_object('ok', true, 'kind', k, 'at', now());
  end case;
end $$;

-- =============================================================================
-- Who may call what
-- =============================================================================
revoke all on function public.academy_join(int, int, text, text, text[], text, text) from public, anon;
revoke all on function public.academy_set_roles(boolean, boolean) from public, anon;
revoke all on function public.academy_me() from public, anon;
revoke all on function public.academy_profile(text) from public;
revoke all on function public.academy_set_country(text, jsonb, text) from public, anon;
revoke all on function public.academy_set_staff(uuid, text, text, boolean) from public, anon;
revoke all on function public.academy_audit_log(int, bigint) from public, anon;
revoke all on function public.academy_waitlist_counts() from public, anon;
revoke all on function public.academy_call(text, text) from public;

grant execute on function public.academy_join(int, int, text, text, text[], text, text) to authenticated;
grant execute on function public.academy_set_roles(boolean, boolean) to authenticated;
grant execute on function public.academy_me() to authenticated;
grant execute on function public.academy_profile(text) to anon, authenticated;
grant execute on function public.academy_set_country(text, jsonb, text) to authenticated;
grant execute on function public.academy_set_staff(uuid, text, text, boolean) to authenticated;
grant execute on function public.academy_audit_log(int, bigint) to authenticated;
grant execute on function public.academy_waitlist_counts() to authenticated;
grant execute on function public.academy_call(text, text) to anon, authenticated;

-- The first admin can't be granted through academy_set_staff (nobody is an admin
-- yet). The founder adds them once, by hand, in the SQL editor:
--   insert into public.academy_staff (user_id, role) values ('<their profile id>', 'admin');
