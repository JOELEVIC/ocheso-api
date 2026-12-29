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
--   ocheso_ratings      Glicko-2 per pool from rated academy games (week 2)
--   linked_ratings      FIDE / Lichess / Chess.com ratings a player proved
--   ocheso_index        those mapped onto one number and a Level 1-10
--   coaches             applications, the listing bar, availability, time off,
--                       payout accounts, search and the storefront (week 3)
--   academy_call        the signed dispatcher (ac-ping, ac-link-*, ac-fide-upsert)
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
  -- Deleting an account blanks them (db/account.sql).
  if tg_op = 'UPDATE' and not exists (select 1 from profiles where id = new.profile_id and closed_at is not null)
     and (new.birth_year, new.birth_month, new.invited_by, new.terms_version, new.joined_at)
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

-- The coach behind an invite code: private.ac_coach_by_invite, with the coaches (week 3).

-- =============================================================================
-- Ratings, the Index and levels (week 2, spec §3.4)
-- =============================================================================
-- Three kinds of evidence about how well someone plays:
--   ocheso_ratings   Glicko-2 from rated academy games, one row per pool;
--   linked_ratings   FIDE, Lichess and Chess.com ratings the player proved;
--   ocheso_index     the two mapped onto one FIDE-like number and a Level.
-- profiles.chess_rating stays Elo and keeps seeding tournaments: nothing about
-- Platforms or ordinary tournaments changes here.

-- Glicko-2, one game at a time. core/academy/glicko2.py is the reference;
-- tests/test_glicko2.py and db/test/test_academy.py hold the two together.
create or replace function private.glicko2_f(x float8, delta float8, phi float8, v float8, a float8, tau float8)
returns float8 language sql immutable as $$
  select exp(x) * (delta * delta - phi * phi - v - exp(x)) / (2 * (phi * phi + v + exp(x)) ^ 2)
         - (x - a) / (tau * tau)
$$;

create or replace function private.glicko2_update(
  p_r float8, p_rd float8, p_vol float8, p_opp_r float8, p_opp_rd float8, p_score float8,
  p_days_idle float8 default 0, p_tau float8 default 0.75,
  out rating float8, out rd float8, out vol float8)
language plpgsql immutable as $$
declare
  scale constant float8 := 173.7178;
  c2    constant float8 := (350.0 ^ 2 - 50.0 ^ 2) / 365.0;  -- RD 50 -> 350 in a year
  rd0 float8; mu float8; phi float8; mu_j float8; phi_j float8;
  g float8; e float8; v float8; dsum float8; delta float8;
  a float8; aa float8; bb float8; cc float8; fa float8; fb float8; fc float8;
  k int; sigma float8; phi_star float8; new_phi float8;
begin
  rd0 := case when p_days_idle > 0 then least(350, sqrt(p_rd * p_rd + c2 * p_days_idle)) else p_rd end;
  mu := (p_r - 1500) / scale;
  phi := rd0 / scale;
  mu_j := (p_opp_r - 1500) / scale;
  phi_j := p_opp_rd / scale;
  g := 1 / sqrt(1 + 3 * phi_j * phi_j / (pi() * pi()));
  e := 1 / (1 + exp(-g * (mu - mu_j)));
  v := 1 / (g * g * e * (1 - e));
  dsum := g * (p_score - e);
  delta := v * dsum;

  a := ln(p_vol * p_vol);
  aa := a;
  if delta * delta > phi * phi + v then
    bb := ln(delta * delta - phi * phi - v);
  else
    k := 1;
    while private.glicko2_f(a - k * p_tau, delta, phi, v, a, p_tau) < 0 loop
      k := k + 1;
    end loop;
    bb := a - k * p_tau;
  end if;
  fa := private.glicko2_f(aa, delta, phi, v, a, p_tau);
  fb := private.glicko2_f(bb, delta, phi, v, a, p_tau);
  while abs(bb - aa) > 1e-6 loop
    cc := aa + (aa - bb) * fa / (fb - fa);
    fc := private.glicko2_f(cc, delta, phi, v, a, p_tau);
    if fc * fb <= 0 then
      aa := bb; fa := fb;
    else
      fa := fa / 2;
    end if;
    bb := cc; fb := fc;
  end loop;
  sigma := exp(aa / 2);
  phi_star := sqrt(phi * phi + sigma * sigma);
  new_phi := 1 / sqrt(1 / (phi_star * phi_star) + 1 / v);
  rating := (mu + new_phi * new_phi * dsum) * scale + 1500;
  rd := greatest(30, least(350, new_phi * scale));
  vol := sigma;
end $$;

-- A game's pool from its estimated duration (Lichess's boundaries).
create or replace function private.pool_of(p_base_s int, p_inc_s int)
returns text language sql immutable as $$
  select case when p_base_s + 40 * p_inc_s < 180 then 'bullet'
              when p_base_s + 40 * p_inc_s < 480 then 'blitz'
              when p_base_s + 40 * p_inc_s < 1500 then 'rapid'
              else 'classical' end
$$;

-- Levels 1-10: under 800, then 200-point bands, 2400 and above.
create or replace function private.level_of(p_value int)
returns smallint language sql immutable as $$
  select case when p_value is null then null
              when p_value >= 2400 then 10
              when p_value < 800 then 1
              else ((p_value - 400) / 200)::smallint end
$$;

create table if not exists public.ocheso_ratings (
  profile_id uuid not null references public.profiles(id) on delete cascade,
  pool       text not null check (pool in ('blitz', 'rapid', 'classical')),
  rating     numeric(7,2) not null default 1500,
  rd         numeric(6,2) not null default 350,
  vol        numeric(8,6) not null default 0.06,
  games      int not null default 0,
  last_at    timestamptz,
  primary key (profile_id, pool)
);

create table if not exists public.rating_history (
  id         bigint generated always as identity primary key,
  profile_id uuid not null references public.profiles(id) on delete cascade,
  pool       text not null,
  rating     numeric(7,2) not null,
  rd         numeric(6,2) not null,
  game_id    uuid,
  at         timestamptz not null default now()
);
create index if not exists rating_history_profile on public.rating_history (profile_id, at desc);

create table if not exists public.linked_ratings (
  id          uuid primary key default gen_random_uuid(),
  profile_id  uuid not null references public.profiles(id) on delete cascade,
  system      text not null check (system in ('fide', 'national', 'chesscom', 'lichess')),
  external_id text not null check (char_length(external_id) between 1 and 40),
  status      text not null default 'claimed' check (status in ('claimed', 'verified', 'rejected')),
  proof_code  text,
  -- Per pool, FIDE's standard stored as classical: {"rapid": {"r": 1712, "games": 34}}
  ratings     jsonb not null default '{}',
  title       text,
  fetched_at  timestamptz,
  verified_at timestamptz,
  verified_by uuid,
  note        text,
  created_at  timestamptz not null default now(),
  updated_at  timestamptz not null default now(),
  unique (profile_id, system)
);
-- A player's FIDE identity proof (spec §3.4 step 3): an ID document in the
-- private bucket, under <their id>/id/. Deleted 30 days after the decision.
alter table public.linked_ratings add column if not exists id_proof_path text;
alter table public.linked_ratings add column if not exists id_proof_at timestamptz;
alter table public.linked_ratings add column if not exists id_decided_at timestamptz;
alter table public.linked_ratings add column if not exists id_purged_at timestamptz;
-- One verified owner per FIDE ID or username.
create unique index if not exists linked_ratings_one_owner
  on public.linked_ratings (system, lower(external_id)) where status = 'verified';
drop trigger if exists linked_ratings_touch on public.linked_ratings;
create trigger linked_ratings_touch before update on public.linked_ratings
  for each row execute function public.touch_updated_at();

create table if not exists public.index_tables (
  version    int not null,
  system     text not null,
  pool       text not null,
  a          numeric not null,
  b          numeric not null,
  weight     numeric not null,
  valid_from timestamptz not null default now(),
  primary key (version, system, pool)
);
-- Version 1, PROVISIONAL (decision 7): set by staff from public comparisons.
-- core/academy/index.py TABLE_V1 holds the same numbers.
insert into public.index_tables (version, system, pool, a, b, weight) values
  (1, 'fide', 'classical', 0, 1.0, 1.0),
  (1, 'fide', 'rapid', 0, 1.0, 0.6),
  (1, 'fide', 'blitz', 0, 1.0, 0.6),
  (1, 'lichess', 'classical', 50, 0.9, 0.4),
  (1, 'lichess', 'rapid', 0, 0.9, 0.4),
  (1, 'lichess', 'blitz', 0, 0.9, 0.25),
  (1, 'chesscom', 'rapid', 600, 0.7, 0.4),
  (1, 'chesscom', 'blitz', 800, 0.6, 0.25),
  (1, 'ocheso', 'classical', 0, 1.0, 0.7),
  (1, 'ocheso', 'rapid', 0, 1.0, 0.7)
on conflict (version, system, pool) do nothing;

create table if not exists public.ocheso_index (
  profile_id    uuid primary key references public.profiles(id) on delete cascade,
  value         int not null,
  confidence    text not null check (confidence in ('low', 'medium', 'high')),
  level         smallint not null,
  sources       jsonb not null,
  table_version int not null,
  computed_at   timestamptz not null default now()
);

-- FIDE's public rating list, loaded monthly by tools/import_fide_list.py, with
-- single players added from Lichess's FIDE mirror when someone claims an ID
-- the list doesn't hold yet (source 'lichess').
create table if not exists private.fide_players (
  fide_id    bigint primary key,
  name       text not null,
  fed        text,
  sex        text,
  title      text,
  w_title    text,
  b_year     int,
  standard   int,
  rapid      int,
  blitz      int,
  source     text not null default 'list',
  list_month date,
  updated_at timestamptz not null default now()
);

-- The newest table in force.
create or replace function private.index_version()
returns int language sql stable security definer set search_path = public as $$
  select max(version) from index_tables where valid_from <= now()
$$;

-- Every source with enough evidence, mapped with the table in force, and the
-- weighted mean of them. Deletes the Index when nothing counts any more.
create or replace function private.compute_index(p_profile uuid)
returns void language plpgsql security definer set search_path = public, extensions as $$
declare
  ver    int := private.index_version();
  used   jsonb := '[]';
  tw     float8 := 0;
  tot    float8 := 0;
  fide   boolean := false;
  val    int;
  conf   text;
  s      record;
  w      float8;
  mapped float8;
begin
  for s in
    -- Linked, verified ratings: one row per pool held.
    select l.system, p.key as pool, (p.value ->> 'r')::float8 as r,
           (p.value ->> 'games')::int as games, null::float8 as rd
      from linked_ratings l, jsonb_each(l.ratings) p
     where l.profile_id = p_profile and l.status = 'verified' and l.system in ('fide', 'lichess', 'chesscom')
    union all
    select 'ocheso', o.pool, o.rating::float8, o.games, o.rd::float8
      from ocheso_ratings o where o.profile_id = p_profile
  loop
    select t.weight::float8, t.a::float8 + t.b::float8 * s.r
      into w, mapped
      from index_tables t where t.version = ver and t.system = s.system and t.pool = s.pool;
    if w is null or s.r is null or s.r <= 0 then
      continue;
    end if;
    if s.system in ('lichess', 'chesscom') and coalesce(s.games, 0) < 20 then
      continue;
    end if;
    if s.system = 'ocheso' then
      if s.rd is null or s.rd >= 110 then
        continue;
      end if;
      w := w * (1 - s.rd / 350);
    end if;
    used := used || jsonb_build_object('system', s.system, 'pool', s.pool, 'rating', round(s.r),
                                       'mapped', round(mapped), 'weight', round(w::numeric, 3));
    tw := tw + w;
    tot := tot + w * mapped;
    fide := fide or s.system = 'fide';
  end loop;

  if tw <= 0 then
    delete from ocheso_index where profile_id = p_profile;
    return;
  end if;
  val := round(tot / tw);
  conf := case when fide or tw >= 1.2 then 'high' when tw >= 0.5 then 'medium' else 'low' end;
  insert into ocheso_index (profile_id, value, confidence, level, sources, table_version, computed_at)
  values (p_profile, val, conf, private.level_of(val), used, ver, now())
  on conflict (profile_id) do update
     set value = excluded.value, confidence = excluded.confidence, level = excluded.level,
         sources = excluded.sources, table_version = excluded.table_version, computed_at = now();
end $$;

-- A player's Glicko row before a game: the one they have, or a new one seeded
-- from their Index (RD 150) when they have one, else 1500 / 350.
create or replace function private.ac_rating_row(p_profile uuid, p_pool text)
returns public.ocheso_ratings language plpgsql security definer set search_path = public as $$
declare
  r  public.ocheso_ratings;
  ix int;
begin
  select * into r from ocheso_ratings where profile_id = p_profile and pool = p_pool for update;
  if found then
    return r;
  end if;
  select value into ix from ocheso_index where profile_id = p_profile;
  insert into ocheso_ratings (profile_id, pool, rating, rd)
  values (p_profile, p_pool, coalesce(ix, 1500), case when ix is null then 350 else 150 end)
  returning * into r;
  return r;
end $$;

-- After private.rate: the academy's Glicko-2, for chess games between two
-- academy members in a rated tournament, outside bullet, passing the same
-- rated-game test as private.rate. Called from private.finish_game.
create or replace function private.rate_academy(g public.games)
returns void language plpgsql security definer set search_path = public, extensions as $$
declare
  t    record;
  pl   text;
  w    public.ocheso_ratings;
  b    public.ocheso_ratings;
  sw   float8;
  wd   float8;
  bd   float8;
  nw   record;
  nb   record;
  c2   constant float8 := (350.0 ^ 2 - 50.0 ^ 2) / 365.0;
begin
  if g.black_id is null or g.result not in ('white', 'black', 'draw')
     or g.termination in ('arbiter', 'bye') or g.ply < 2 then
    return;
  end if;
  select game::text as game, rated, clock_base_s, clock_increment_s into t
    from tournaments where id = g.tournament_id;
  if t.game is distinct from 'chess' or not coalesce(t.rated, false) then
    return;
  end if;
  pl := private.pool_of(t.clock_base_s, t.clock_increment_s);
  if pl = 'bullet' then
    return;
  end if;
  if (select count(*) from academy_members m join profiles p on p.id = m.profile_id
       where m.profile_id in (g.white_id, g.black_id) and p.kind = 'account') < 2 then
    return;
  end if;

  w := private.ac_rating_row(g.white_id, pl);
  b := private.ac_rating_row(g.black_id, pl);
  sw := case g.result when 'white' then 1 when 'black' then 0 else 0.5 end;
  wd := coalesce(extract(epoch from now() - w.last_at) / 86400, 0);
  bd := coalesce(extract(epoch from now() - b.last_at) / 86400, 0);

  -- Each side meets the other's deviation as it stands today, idle days included.
  select * into nw from private.glicko2_update(w.rating::float8, w.rd::float8, w.vol::float8,
    b.rating::float8, least(350, sqrt(b.rd::float8 ^ 2 + c2 * bd)), sw, wd);
  select * into nb from private.glicko2_update(b.rating::float8, b.rd::float8, b.vol::float8,
    w.rating::float8, least(350, sqrt(w.rd::float8 ^ 2 + c2 * wd)), 1 - sw, bd);

  update ocheso_ratings set rating = round(nw.rating::numeric, 2), rd = round(nw.rd::numeric, 2),
         vol = round(nw.vol::numeric, 6), games = games + 1, last_at = now()
   where profile_id = g.white_id and pool = pl;
  update ocheso_ratings set rating = round(nb.rating::numeric, 2), rd = round(nb.rd::numeric, 2),
         vol = round(nb.vol::numeric, 6), games = games + 1, last_at = now()
   where profile_id = g.black_id and pool = pl;
  insert into rating_history (profile_id, pool, rating, rd, game_id) values
    (g.white_id, pl, round(nw.rating::numeric, 2), round(nw.rd::numeric, 2), g.id),
    (g.black_id, pl, round(nb.rating::numeric, 2), round(nb.rd::numeric, 2), g.id);
  perform private.compute_index(g.white_id);
  perform private.compute_index(g.black_id);
end $$;

-- Name matching for FIDE claims: FIDE writes "Surname, Firstname". A claim
-- matches when every word of the FIDE name (two letters or more) is in the
-- account's display name, in any order, ignoring case and punctuation.
create or replace function private.ac_name_words(p text)
returns text[] language sql immutable as $$
  select coalesce(array_agg(w), '{}')
    from regexp_split_to_table(lower(regexp_replace(coalesce(p, ''), '[^[:alpha:]]+', ' ', 'g')), ' ') w
   where char_length(w) >= 2
$$;

create or replace function private.ac_fide_matches(p_fide_name text, p_display text)
returns boolean language sql immutable as $$
  select cardinality(private.ac_name_words(p_fide_name)) > 0
     and private.ac_name_words(p_fide_name) <@ private.ac_name_words(p_display)
$$;

-- A proof code a player puts in their Lichess or Chess.com profile: no 0/O/1/I.
create or replace function private.ac_proof_code()
returns text language sql volatile as $$
  select 'OCH-' || string_agg(substr('ABCDEFGHJKLMNPQRSTUVWXYZ23456789', 1 + (get_byte(b, i) % 32), 1), '' order by i)
    from extensions.gen_random_bytes(5) b, generate_series(0, 4) i
$$;

-- The verified FIDE titles and the distance to each threshold (the light title
-- tracker, spec §3.4). Women's titles are listed alongside the open ones.
create or replace function private.ac_title_progress(p_profile uuid)
returns jsonb language sql stable security definer set search_path = public as $$
  with fide as (
    select (ratings -> 'classical' ->> 'r')::int as std, title
      from linked_ratings where profile_id = p_profile and system = 'fide' and status = 'verified'
  )
  select case when (select std from fide) is null then null else jsonb_build_object(
    'standard', (select std from fide),
    'title', (select title from fide),
    'thresholds', (select jsonb_agg(jsonb_build_object('title', t, 'rating', r,
                                                       'to_go', greatest(0, r - (select std from fide))) order by r)
                     from (values ('WCM', 2000), ('WFM', 2100), ('CM', 2200), ('WIM', 2200),
                                  ('FM', 2300), ('WGM', 2300), ('IM', 2400), ('GM', 2500)) v(t, r))
  ) end
$$;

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

-- Ratings (week 2). Your own rows; reviewers and support see their countries'
-- members' links. Everyone else reads ratings through academy_profile().
alter table public.ocheso_ratings enable row level security;
alter table public.rating_history enable row level security;
alter table public.linked_ratings enable row level security;
alter table public.index_tables   enable row level security;
alter table public.ocheso_index   enable row level security;

drop policy if exists ocheso_ratings_own on public.ocheso_ratings;
create policy ocheso_ratings_own on public.ocheso_ratings
  for select to authenticated using (profile_id = auth.uid());
drop policy if exists rating_history_own on public.rating_history;
create policy rating_history_own on public.rating_history
  for select to authenticated using (profile_id = auth.uid());
drop policy if exists linked_ratings_read on public.linked_ratings;
create policy linked_ratings_read on public.linked_ratings
  for select to authenticated
  using (profile_id = auth.uid()
         or exists (select 1 from academy_members m where m.profile_id = linked_ratings.profile_id
                     and (private.academy_is('reviewer', m.country) or private.academy_is('support', m.country))));
drop policy if exists index_tables_read on public.index_tables;
create policy index_tables_read on public.index_tables for select to anon, authenticated using (true);
drop policy if exists ocheso_index_own on public.ocheso_index;
create policy ocheso_index_own on public.ocheso_index
  for select to authenticated using (profile_id = auth.uid());

-- Every write goes through the functions below: nobody writes these tables.
revoke all on public.ocheso_ratings, public.rating_history, public.linked_ratings, public.index_tables,
              public.ocheso_index from public, anon, authenticated;
grant select on public.ocheso_ratings, public.rating_history, public.linked_ratings, public.ocheso_index
  to authenticated;
grant select on public.index_tables to anon, authenticated;
revoke all on private.fide_players from public, anon, authenticated;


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
    'index', (select jsonb_build_object('value', i.value, 'level', i.level, 'confidence', i.confidence)
                from ocheso_index i where i.profile_id = auth.uid()),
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
    'index', case when coalesce(m.visibility ->> 'ratings', 'public') = 'public' then
               (select jsonb_build_object('value', i.value, 'level', i.level, 'confidence', i.confidence)
                  from ocheso_index i where i.profile_id = p.id) end,
    'ratings', case when coalesce(m.visibility ->> 'ratings', 'public') = 'public' then
               (select jsonb_agg(jsonb_build_object('system', l.system, 'external_id', l.external_id,
                                                    'ratings', l.ratings, 'title', l.title) order by l.system)
                  from linked_ratings l where l.profile_id = p.id and l.status = 'verified') end,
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
  -- Commission has its own function, with its own checks (academy_set_commission).
  if p_changes -> 'services' ? 'commission'
     and p_changes -> 'services' -> 'commission' is distinct from before_row.services -> 'commission' then
    perform private.ac_fail(400, 'commission_elsewhere', 'Commission is changed on its own page.');
  end if;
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
    services         = case when p_changes ? 'services' then
                         (p_changes -> 'services') || case when c.services ? 'commission'
                           then jsonb_build_object('commission', c.services -> 'commission') else '{}'::jsonb end
                         else c.services end,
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

-- What a country's coaches pay: its own table, or the standard one where it has
-- none. {tiers: [[hours taught, basis points], ...], invited_bps}.
create or replace function private.ac_commission_terms(p_country text)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select jsonb_build_object(
    'tiers', coalesce(x.c -> 'tiers', '[[0, 2500], [20, 2000], [100, 1500]]'::jsonb),
    'invited_bps', coalesce(x.c -> 'invited_bps', '1000'::jsonb))
    from (select (select services -> 'commission' from academy_countries where code = p_country) as c) x
$$;
revoke all on function private.ac_commission_terms(text) from public, anon, authenticated;

-- Change a country's commission. Lessons already held or booked keep the table
-- they were booked under (lessons.commission_terms). It changes what every
-- coach there is paid, so the country code is typed again as p_confirm.
create or replace function public.academy_set_commission(p_code text, p_tiers jsonb, p_invited_bps int,
                                                         p_confirm text default null)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  row_now   public.academy_countries;
  was       jsonb;
  terms     jsonb;
  t         jsonb;
  hours     numeric;
  bps       numeric;
  last_h    numeric;
  last_bps  numeric;
begin
  if not private.academy_is('admin') then
    perform private.ac_fail(403, 'staff_only', 'Only an academy admin can change commission.');
  end if;
  select * into row_now from academy_countries where code = p_code for update;
  if row_now.code is null then
    perform private.ac_fail(404, 'not_found', 'No such country.');
  end if;
  if p_tiers is null or jsonb_typeof(p_tiers) <> 'array' or jsonb_array_length(p_tiers) not between 1 and 6 then
    perform private.ac_fail(400, 'invalid_tiers', 'Set between one and six rates.');
  end if;
  for t in select value from jsonb_array_elements(p_tiers) with ordinality order by ordinality loop
    if jsonb_typeof(t) <> 'array' then
      perform private.ac_fail(400, 'invalid_tiers', 'Each rate is hours taught and a percentage.');
    end if;
    if jsonb_array_length(t) <> 2 or jsonb_typeof(t -> 0) <> 'number' or jsonb_typeof(t -> 1) <> 'number' then
      perform private.ac_fail(400, 'invalid_tiers', 'Each rate is hours taught and a percentage.');
    end if;
    hours := (t ->> 0)::numeric;
    bps := (t ->> 1)::numeric;
    if bps <> trunc(bps) or bps not between 0 and 5000 then
      perform private.ac_fail(400, 'invalid_rate', 'A rate is between 0% and 50%.');
    end if;
    if last_h is null and hours <> 0 then
      perform private.ac_fail(400, 'invalid_tiers', 'The first rate starts at 0 hours.');
    end if;
    if hours <> trunc(hours) or hours > 10000 or hours <= last_h then
      perform private.ac_fail(400, 'invalid_tiers', 'Each rate starts at more whole hours than the one before it.');
    end if;
    if bps > last_bps then
      perform private.ac_fail(400, 'rate_rises', 'A coach''s rate can''t go up as they teach more.');
    end if;
    last_h := hours;
    last_bps := bps;
  end loop;
  if p_invited_bps is null or p_invited_bps not between 0 and 5000 then
    perform private.ac_fail(400, 'invalid_rate', 'A rate is between 0% and 50%.');
  end if;

  was := private.ac_commission_terms(p_code);
  terms := jsonb_build_object('tiers', p_tiers, 'invited_bps', p_invited_bps);
  if terms = was then
    perform private.ac_fail(400, 'nothing_to_change', 'Nothing to change.');
  end if;
  if p_confirm is distinct from p_code then
    perform private.ac_fail(409, 'confirm_required',
      format('Changing commission in %s needs the country code typed again to confirm.', p_code));
  end if;

  update academy_countries set services = services || jsonb_build_object('commission', terms)
   where code = p_code returning * into row_now;
  perform private.ac_audit('commission.set', 'country', p_code, was, terms);
  return to_jsonb(row_now);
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

-- -----------------------------------------------------------------------------
-- Ratings: what members call (week 2)
-- -----------------------------------------------------------------------------

-- The ratings screen in one read: your links, your Ocheso ratings, your Index,
-- the title tracker and the level bands.
create or replace function public.academy_ratings()
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select jsonb_build_object(
    'links', coalesce((select jsonb_agg(jsonb_build_object(
                 'id', l.id, 'system', l.system, 'external_id', l.external_id, 'status', l.status,
                 'proof_code', case when l.status = 'claimed' then l.proof_code end,
                 'ratings', l.ratings, 'title', l.title, 'fetched_at', l.fetched_at,
                 'verified_at', l.verified_at, 'note', l.note,
                 'id_proof_sent', l.id_proof_path is not null or l.id_purged_at is not null,
                 'id_proof_at', l.id_proof_at) order by l.system)
               from linked_ratings l where l.profile_id = auth.uid()), '[]'::jsonb),
    'ocheso', coalesce((select jsonb_agg(jsonb_build_object('pool', o.pool, 'rating', round(o.rating),
                 'rd', round(o.rd), 'games', o.games, 'last_at', o.last_at,
                 'change_30d', round(o.rating - coalesce((select h.rating from rating_history h
                                                            where h.profile_id = o.profile_id and h.pool = o.pool
                                                              and h.at < now() - interval '30 days'
                                                            order by h.at desc limit 1), o.rating)))
                 order by o.pool) from ocheso_ratings o where o.profile_id = auth.uid()), '[]'::jsonb),
    'index', (select jsonb_build_object('value', i.value, 'confidence', i.confidence, 'level', i.level,
                                        'sources', i.sources, 'table_version', i.table_version,
                                        'provisional', i.table_version = 1, 'computed_at', i.computed_at)
                from ocheso_index i where i.profile_id = auth.uid()),
    'titles', private.ac_title_progress(auth.uid()),
    'levels', (select jsonb_agg(jsonb_build_object('level', n, 'from', case when n = 1 then 0 else 400 + 200 * n end,
                                                   'to', case when n = 10 then null else 600 + 200 * n end) order by n)
                 from generate_series(1, 10) n)
  )
  where exists (select 1 from academy_members where profile_id = auth.uid())
$$;

-- Start linking a rating. Lichess and Chess.com get a proof code to put in the
-- profile; the API then reads it back (academy_link_check + ac-link-verify).
-- A FIDE ID must be on the list with the account's name and birth year; it
-- stays "claimed" (never counted) until a reviewer checks an ID document.
create or replace function public.academy_link_start(p_system text, p_external_id text)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me    uuid := auth.uid();
  m     public.academy_members;
  ext   text := lower(btrim(coalesce(p_external_id, '')));
  f     private.fide_players;
  dn    text;
  l     public.linked_ratings;
  rat   jsonb := '{}';
begin
  select * into m from academy_members where profile_id = me;
  if m.profile_id is null then
    perform private.ac_fail(404, 'not_joined', 'Join Ocheso Academy first.');
  end if;
  if p_system not in ('fide', 'lichess', 'chesscom') then
    perform private.ac_fail(400, 'invalid_system', 'Choose FIDE, Lichess or Chess.com.');
  end if;
  perform private.throttle('ac-link:' || me::text, 20, 3600);
  if p_system = 'fide' then
    if ext !~ '^[0-9]{3,10}$' then
      perform private.ac_fail(400, 'invalid_fide_id', 'A FIDE ID is a number, as on your FIDE profile.');
    end if;
  elsif ext !~ '^[a-z0-9_-]{2,30}$' then
    perform private.ac_fail(400, 'invalid_username', 'Enter your username exactly as it is on the site.');
  end if;
  if exists (select 1 from linked_ratings where system = p_system and lower(external_id) = ext
               and status = 'verified' and profile_id <> me) then
    perform private.ac_fail(409, 'already_linked', 'Someone else has already proved that account is theirs.');
  end if;

  if p_system = 'fide' then
    select * into f from private.fide_players where fide_id = ext::bigint;
    if f.fide_id is null then
      perform private.ac_fail(404, 'fide_not_found', 'That FIDE ID isn''t on the FIDE rating list.');
    end if;
    select display_name into dn from profiles where id = me;
    if not private.ac_fide_matches(f.name, dn) or f.b_year is distinct from m.birth_year then
      perform private.ac_fail(409, 'fide_mismatch',
        'The name or birth year on that FIDE profile doesn''t match your account. Check your display name and birth year.');
    end if;
    rat := jsonb_strip_nulls(jsonb_build_object(
      'classical', case when f.standard > 0 then jsonb_build_object('r', f.standard) end,
      'rapid', case when f.rapid > 0 then jsonb_build_object('r', f.rapid) end,
      'blitz', case when f.blitz > 0 then jsonb_build_object('r', f.blitz) end));
  end if;

  insert into linked_ratings (profile_id, system, external_id, status, proof_code, ratings, title, fetched_at,
                              verified_at, verified_by, note)
  values (me, p_system, ext, 'claimed',
          case when p_system = 'fide' then null else private.ac_proof_code() end,
          rat, case when p_system = 'fide' then coalesce(f.title, f.w_title) end,
          case when p_system = 'fide' then now() end, null, null, null)
  on conflict (profile_id, system) do update
     set external_id = excluded.external_id, status = 'claimed', proof_code = excluded.proof_code,
         ratings = excluded.ratings, title = excluded.title, fetched_at = excluded.fetched_at,
         verified_at = null, verified_by = null, note = null
  returning * into l;
  perform private.compute_index(me);
  return to_jsonb(l) - 'verified_by';
end $$;

-- Before the API reads a profile: is this your claim, and may you check again?
-- (5 checks an hour, spec §9.)
create or replace function public.academy_link_check(p_link uuid)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  l public.linked_ratings;
begin
  select * into l from linked_ratings where id = p_link and profile_id = auth.uid();
  if l.id is null then
    perform private.ac_fail(404, 'not_found', 'No such linked rating.');
  end if;
  if l.system not in ('lichess', 'chesscom') then
    perform private.ac_fail(409, 'not_checkable', 'A FIDE ID is checked by our reviewers, not automatically.');
  end if;
  perform private.throttle('ac-link-check:' || auth.uid()::text, 5, 3600);
  return jsonb_build_object('id', l.id, 'profile_id', l.profile_id, 'system', l.system,
                            'external_id', l.external_id, 'proof_code', l.proof_code, 'status', l.status);
end $$;

create or replace function public.academy_link_remove(p_link uuid)
returns void language plpgsql security definer set search_path = public, extensions as $$
begin
  delete from linked_ratings where id = p_link and profile_id = auth.uid();
  if not found then
    perform private.ac_fail(404, 'not_found', 'No such linked rating.');
  end if;
  perform private.compute_index(auth.uid());
end $$;

-- -----------------------------------------------------------------------------
-- Ratings: staff (reviewers decide FIDE claims; admins recompute)
-- -----------------------------------------------------------------------------
create or replace function public.academy_link_queue(p_status text default 'claimed')
returns jsonb language plpgsql stable security definer set search_path = public, extensions as $$
begin
  -- Any reviewer or admin may open the queue; the rows are filtered to the
  -- countries they serve below.
  if not exists (select 1 from academy_staff where user_id = auth.uid() and role in ('reviewer', 'admin')) then
    perform private.ac_fail(403, 'staff_only', 'Only academy reviewers can see this.');
  end if;
  return coalesce((select jsonb_agg(jsonb_build_object(
      'id', l.id, 'system', l.system, 'external_id', l.external_id, 'status', l.status,
      'ratings', l.ratings, 'title', l.title, 'created_at', l.created_at,
      'id_proof_path', l.id_proof_path, 'id_proof_at', l.id_proof_at,
      'coach_id_check', (select c.id_check from coaches c where c.profile_id = l.profile_id),
      'member', jsonb_build_object('id', p.id, 'username', p.username, 'display_name', p.display_name,
                                   'country', m.country, 'birth_year', m.birth_year),
      'fide', (select to_jsonb(f) from private.fide_players f
                where l.system = 'fide' and f.fide_id::text = l.external_id)) order by l.created_at)
    from linked_ratings l
    join academy_members m on m.profile_id = l.profile_id
    join profiles p on p.id = l.profile_id
   where l.system = 'fide' and l.status = p_status
     and (private.academy_is('reviewer', m.country) or private.academy_is('admin', m.country))), '[]'::jsonb);
end $$;

create or replace function public.academy_verify_link(p_link uuid, p_ok boolean, p_note text default null)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  l   public.linked_ratings;
  cty text;
  nxt public.linked_ratings;
begin
  select l2.* into l from linked_ratings l2 where l2.id = p_link for update;
  if l.id is null then
    perform private.ac_fail(404, 'not_found', 'No such linked rating.');
  end if;
  select country into cty from academy_members where profile_id = l.profile_id;
  if not (private.academy_is('reviewer', cty) or private.academy_is('admin', cty)) then
    perform private.ac_fail(403, 'staff_only', 'Only academy reviewers for this country can decide this.');
  end if;
  if l.profile_id = auth.uid() then
    perform private.ac_fail(403, 'own_claim', 'Someone else has to review your own claim.');
  end if;
  -- FIDE ownership is proven against identity: the player's own ID document,
  -- or, for a coach, the ID check that the coach queue decides.
  if p_ok and l.system = 'fide' and l.id_proof_path is null
     and not exists (select 1 from coaches c where c.profile_id = l.profile_id and c.id_check in ('submitted', 'passed')) then
    perform private.ac_fail(409, 'id_proof_missing', 'The player hasn''t sent an ID document yet.');
  end if;
  if p_ok and exists (select 1 from linked_ratings where system = l.system and lower(external_id) = lower(l.external_id)
                        and status = 'verified' and id <> l.id) then
    perform private.ac_fail(409, 'already_linked', 'Another account has already proved this one.');
  end if;
  update linked_ratings
     set status = case when p_ok then 'verified' else 'rejected' end,
         verified_at = case when p_ok then now() end, verified_by = auth.uid(), note = p_note,
         id_decided_at = case when id_proof_path is not null then now() end
   where id = p_link returning * into nxt;
  perform private.ac_audit(case when p_ok then 'link.verify' else 'link.reject' end, 'linked_rating', p_link::text,
                           jsonb_build_object('status', l.status), jsonb_build_object('status', nxt.status, 'note', p_note));
  perform private.compute_index(l.profile_id);
  return to_jsonb(nxt) - 'verified_by';
end $$;

-- -----------------------------------------------------------------------------
-- Ratings: the API's signed requests (academy_call kinds)
-- -----------------------------------------------------------------------------
-- ac-link-verify: the API read the proof code back from the profile.
--   {by, link, ratings, title}
create or replace function private.ac_link_verify(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  l public.linked_ratings;
begin
  select * into l from linked_ratings where id = (body ->> 'link')::uuid for update;
  if l.id is null or l.profile_id::text is distinct from body ->> 'by' or l.system not in ('lichess', 'chesscom') then
    perform private.ac_fail(404, 'not_found', 'No such linked rating.');
  end if;
  if exists (select 1 from linked_ratings where system = l.system and lower(external_id) = lower(l.external_id)
               and status = 'verified' and id <> l.id) then
    perform private.ac_fail(409, 'already_linked', 'Someone else has already proved that account is theirs.');
  end if;
  update linked_ratings
     set status = 'verified', ratings = coalesce(body -> 'ratings', '{}'), title = nullif(body ->> 'title', ''),
         fetched_at = now(), verified_at = coalesce(verified_at, now()), proof_code = null, note = null
   where id = l.id returning * into l;
  perform private.compute_index(l.profile_id);
  return to_jsonb(l) - 'verified_by';
end $$;

-- ac-link-refresh: the daily refresh of a verified Lichess or Chess.com link.
--   {link, ratings, title}, or {link, failed: reason} when the site couldn't be
--   read: the ratings stay as they were and the link waits a day.
create or replace function private.ac_link_refresh(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  l public.linked_ratings;
begin
  if body ? 'failed' then
    update linked_ratings set fetched_at = now(), note = left('refresh: ' || (body ->> 'failed'), 200)
     where id = (body ->> 'link')::uuid and status = 'verified' and system in ('lichess', 'chesscom');
    return jsonb_build_object('refreshed', false, 'noted', found);
  end if;
  update linked_ratings
     set ratings = coalesce(body -> 'ratings', ratings), title = nullif(body ->> 'title', ''), fetched_at = now(),
         note = null
   where id = (body ->> 'link')::uuid and status = 'verified' and system in ('lichess', 'chesscom')
  returning * into l;
  if l.id is null then
    return jsonb_build_object('refreshed', false);
  end if;
  perform private.compute_index(l.profile_id);
  return jsonb_build_object('refreshed', true, 'link', l.id);
end $$;

-- ac-fide-upsert: one player from Lichess's FIDE mirror, for an ID the monthly
-- list doesn't hold yet. Never overwrites a row the list loaded.
--   {player: {fide_id, name, fed, sex, title, w_title, b_year, standard, rapid, blitz}}
create or replace function private.ac_fide_upsert(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  p jsonb := body -> 'player';
begin
  if (p ->> 'fide_id') !~ '^[0-9]{3,10}$' or coalesce(p ->> 'name', '') = '' then
    perform private.ac_fail(400, 'invalid_player', 'Not a FIDE player.');
  end if;
  insert into private.fide_players (fide_id, name, fed, sex, title, w_title, b_year, standard, rapid, blitz, source)
  values ((p ->> 'fide_id')::bigint, p ->> 'name', p ->> 'fed', p ->> 'sex', nullif(p ->> 'title', ''),
          nullif(p ->> 'w_title', ''), (p ->> 'b_year')::int, (p ->> 'standard')::int, (p ->> 'rapid')::int,
          (p ->> 'blitz')::int, 'lichess')
  on conflict (fide_id) do update
     set name = excluded.name, fed = excluded.fed, title = excluded.title, w_title = excluded.w_title,
         b_year = excluded.b_year, standard = excluded.standard, rapid = excluded.rapid, blitz = excluded.blitz,
         updated_at = now()
   where private.fide_players.source = 'lichess';
  return jsonb_build_object('ok', true);
end $$;

-- =============================================================================
-- Coaches (week 3, spec §3.3 and §3.6)
-- =============================================================================
-- A member applies (draft), fills in a profile and prices, uploads an ID
-- document and a sample lesson, and submits. A reviewer in their country
-- checks the ID and the sample; the coach is listed only when the listing bar
-- holds (ac_listing_missing). Everything here is written through functions:
-- the tables are read-only to people, and public pages read through
-- coach_search() and academy_coach_page(), which show listed coaches only.
--
-- Pipeline (coaches.status):
--   draft          the coach is editing; a refusal sends them back here
--   submitted      waiting for the ID check (and the sample)
--   sample_review  ID passed; waiting for the sample, or for the rest of the bar
--   listed         bookable, in search
--   paused         by the coach (they can resume) or by staff (staff relist)
--   removed        by staff; final
do $$ begin
  create type public.academy_coach_status as enum
    ('draft', 'submitted', 'sample_review', 'listed', 'paused', 'removed');
exception when duplicate_object then null; end $$;

create table if not exists public.coaches (
  profile_id        uuid primary key references public.academy_members(profile_id) on delete cascade,
  status            public.academy_coach_status not null default 'draft',
  headline          text check (char_length(headline) <= 90),
  bio               text check (char_length(bio) <= 1200),
  -- FIDE titles, from a verified FIDE link only (ac_coach_refresh).
  titles            text[] not null default '{}',
  -- Per 60 minutes, in minor units of `currency`.
  price_minor       bigint check (price_minor > 0),
  trial_price_minor bigint check (trial_price_minor > 0),
  currency          text not null check (currency ~ '^[A-Z]{3}$'),
  lesson_minutes    int[] not null default '{60}'
                    check (cardinality(lesson_minutes) between 1 and 4 and lesson_minutes <@ array[30, 45, 60, 90]),
  badge             text not null default 'none' check (badge in ('none', 'verified')),
  -- Completed, paid lesson hours. Written by the tick (week 5).
  hours_taught      numeric(8, 2) not null default 0,
  invite_code       text unique not null default upper(encode(extensions.gen_random_bytes(4), 'hex')),
  video_link_hint   text check (char_length(video_link_hint) <= 60),
  -- In the private bucket academy-private, under the coach's own folder.
  id_document_path  text,
  id_check          text not null default 'none' check (id_check in ('none', 'submitted', 'passed', 'failed')),
  -- The sample lesson: an upload, or a link (an unlisted video) for coaches
  -- whose connection can't carry a large upload.
  sample_video_path text,
  sample_url        text check (sample_url ~ '^https://\S{4,250}$'),
  sample_check      text not null default 'none' check (sample_check in ('none', 'submitted', 'approved', 'rejected')),
  reviewed_by       uuid references public.profiles(id) on delete set null,
  reviewed_at       timestamptz,
  review_note       text check (char_length(review_note) <= 500),
  paused_by         text check (paused_by in ('coach', 'staff')),
  submitted_at      timestamptz,
  listed_at         timestamptz,
  created_at        timestamptz not null default now(),
  updated_at        timestamptz not null default now(),
  -- The trial is at least half off.
  check (trial_price_minor is null or price_minor is null or trial_price_minor * 2 <= price_minor)
);
create index if not exists coaches_status on public.coaches (status);

drop trigger if exists coaches_touch on public.coaches;
create trigger coaches_touch before update on public.coaches
  for each row execute function public.touch_updated_at();

-- The weekly pattern, in the coach's own time zone (academy_members.timezone).
-- weekday: 0 = Sunday ... 6 = Saturday. Minutes from midnight, on a 15-minute grid.
create table if not exists public.coach_availability (
  coach_id  uuid not null references public.coaches(profile_id) on delete cascade,
  weekday   smallint not null check (weekday between 0 and 6),
  start_min int not null check (start_min between 0 and 1425 and start_min % 15 = 0),
  end_min   int not null check (end_min between 15 and 1440 and end_min % 15 = 0),
  primary key (coach_id, weekday, start_min),
  check (start_min < end_min)
);

create table if not exists public.coach_time_off (
  coach_id uuid not null references public.coaches(profile_id) on delete cascade,
  during   tstzrange not null check (not isempty(during) and not lower_inf(during) and not upper_inf(during)),
  primary key (coach_id, during)
);

-- Where a coach is paid. Week 5 fills it through a signed request (Paystack
-- resolves the account and creates the transfer recipient); it is here now
-- because the listing bar needs a verified one.
create table if not exists public.coach_payout_accounts (
  profile_id     uuid primary key references public.coaches(profile_id) on delete cascade,
  provider       text not null default 'paystack' check (provider in ('paystack')),
  bank_code      text not null,
  bank_name      text,
  account_last4  text check (account_last4 ~ '^[0-9]{4}$'),
  account_name   text,
  recipient_code text,
  verified_at    timestamptz,
  created_at     timestamptz not null default now(),
  updated_at     timestamptz not null default now()
);
-- Week 5: whether Paystack's account name matched the coach's, and the
-- reviewer who accepted one that didn't.
alter table public.coach_payout_accounts add column if not exists name_match boolean;
alter table public.coach_payout_accounts add column if not exists verified_by uuid;

alter table public.coaches               enable row level security;
alter table public.coach_availability    enable row level security;
alter table public.coach_time_off        enable row level security;
alter table public.coach_payout_accounts enable row level security;

-- Your own rows; reviewers (and support) see their countries' coaches.
drop policy if exists coaches_read on public.coaches;
create policy coaches_read on public.coaches
  for select to authenticated
  using (profile_id = auth.uid()
         or exists (select 1 from academy_members m where m.profile_id = coaches.profile_id
                     and (private.academy_is('reviewer', m.country) or private.academy_is('support', m.country))));
drop policy if exists coach_availability_read on public.coach_availability;
create policy coach_availability_read on public.coach_availability
  for select to authenticated using (coach_id = auth.uid());
drop policy if exists coach_time_off_read on public.coach_time_off;
create policy coach_time_off_read on public.coach_time_off
  for select to authenticated using (coach_id = auth.uid());
drop policy if exists coach_payout_accounts_read on public.coach_payout_accounts;
create policy coach_payout_accounts_read on public.coach_payout_accounts
  for select to authenticated using (profile_id = auth.uid());

revoke all on public.coaches, public.coach_availability, public.coach_time_off, public.coach_payout_accounts
  from public, anon, authenticated;
grant select on public.coaches, public.coach_availability, public.coach_time_off to authenticated;
-- Never the recipient code: it is Paystack's handle for sending money.
grant select (profile_id, provider, bank_name, account_last4, account_name, verified_at, name_match)
  on public.coach_payout_accounts to authenticated;

-- -----------------------------------------------------------------------------
-- Uploads: ID documents and sample lessons (Supabase Storage)
-- -----------------------------------------------------------------------------
-- A private bucket. Each person writes only under their own folder,
--   <profile id>/id/...      an ID document (image or PDF)
--   <profile id>/sample/...  a sample lesson video
-- and reads only their own files; reviewers read their countries' members'
-- files (by a signed URL made with their own token). Nobody updates a file;
-- a new upload is a new name. Kept in a block so a database without Storage
-- (the test stack before its shim) still applies.
do $storage$
begin
  if to_regclass('storage.objects') is null then
    return;
  end if;
  insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
  values ('academy-private', 'academy-private', false, 52428800,
          array['image/jpeg', 'image/png', 'image/webp', 'application/pdf',
                'video/mp4', 'video/webm', 'video/quicktime'])
  on conflict (id) do update
     set public = false, file_size_limit = excluded.file_size_limit, allowed_mime_types = excluded.allowed_mime_types;

  execute 'drop policy if exists academy_private_insert on storage.objects';
  execute $p$
    create policy academy_private_insert on storage.objects for insert to authenticated
      with check (bucket_id = 'academy-private'
                  and (storage.foldername(name))[1] = auth.uid()::text
                  and (storage.foldername(name))[2] in ('id', 'sample')
                  and exists (select 1 from public.academy_members m where m.profile_id = auth.uid()))
  $p$;
  execute 'drop policy if exists academy_private_read on storage.objects';
  execute $p$
    create policy academy_private_read on storage.objects for select to authenticated
      using (bucket_id = 'academy-private'
             and ((storage.foldername(name))[1] = auth.uid()::text
                  or exists (select 1 from public.academy_members m
                              where m.profile_id::text = (storage.foldername(name))[1]
                                and private.academy_is('reviewer', m.country))))
  $p$;
  execute 'drop policy if exists academy_private_delete on storage.objects';
  execute $p$
    create policy academy_private_delete on storage.objects for delete to authenticated
      using (bucket_id = 'academy-private' and (storage.foldername(name))[1] = auth.uid()::text)
  $p$;
end
$storage$;

-- Whether an uploaded file is there. True where Storage isn't (a bare test
-- database): the path rules below still hold.
create or replace function private.ac_upload_exists(p_path text)
returns boolean language plpgsql stable security definer set search_path = public, extensions as $$
declare
  found_it boolean;
begin
  if to_regclass('storage.objects') is null then
    return true;
  end if;
  execute 'select exists (select 1 from storage.objects where bucket_id = $1 and name = $2)'
     into found_it using 'academy-private', p_path;
  return found_it;
end $$;

-- -----------------------------------------------------------------------------
-- Coaches: helpers
-- -----------------------------------------------------------------------------

-- What still stands between a coach and a listing (spec §3.3, "the listing
-- bar"). Empty: they can be listed.
create or replace function private.ac_listing_missing(p_coach uuid)
returns text[] language sql stable security definer set search_path = public, extensions as $$
  select coalesce(array_remove(array[
    case when c.headline is null or c.bio is null or c.price_minor is null then 'profile' end,
    case when c.id_check <> 'passed' then 'id_check' end,
    case when c.sample_check <> 'approved' then 'sample' end,
    case when not exists (select 1 from linked_ratings l where l.profile_id = c.profile_id and l.status = 'verified')
           or not exists (select 1 from ocheso_index i where i.profile_id = c.profile_id
                           and i.value >= 1600 and i.confidence in ('medium', 'high'))
         then 'index' end,
    case when not exists (select 1 from coach_payout_accounts a
                           where a.profile_id = c.profile_id and a.verified_at is not null) then 'payout_account' end,
    case when not coalesce(ac.payouts_on, false) then 'payouts_off' end
  ], null), '{}')
    from coaches c
    join academy_members m on m.profile_id = c.profile_id
    left join academy_countries ac on ac.code = m.country
   where c.profile_id = p_coach
$$;

-- The badge and titles, from FIDE: "verified" for a FIDE title or any verified
-- FIDE rating. Run whenever a FIDE link changes, and at listing.
create or replace function private.ac_coach_refresh(p_profile uuid)
returns void language sql security definer set search_path = public, extensions as $$
  update coaches c
     set badge = case when exists (select 1 from linked_ratings l
                                    where l.profile_id = c.profile_id and l.system = 'fide' and l.status = 'verified'
                                      and (l.title is not null or l.ratings <> '{}'::jsonb))
                      then 'verified' else 'none' end,
         titles = coalesce((select array[l.title] from linked_ratings l
                             where l.profile_id = c.profile_id and l.system = 'fide' and l.status = 'verified'
                               and l.title is not null), '{}')
   where c.profile_id = p_profile;
$$;

create or replace function private.ac_coach_refresh_trigger()
returns trigger language plpgsql security definer set search_path = public, extensions as $$
begin
  perform private.ac_coach_refresh(coalesce(new.profile_id, old.profile_id));
  return null;
end $$;
drop trigger if exists linked_ratings_coach on public.linked_ratings;
create trigger linked_ratings_coach after insert or update or delete on public.linked_ratings
  for each row execute function private.ac_coach_refresh_trigger();

-- The coach behind an invite code (spec §3.8). Any coach who isn't removed:
-- a coach shares the link while their application is still in review.
create or replace function private.ac_coach_by_invite(p_code text)
returns uuid language sql stable security definer set search_path = public, extensions as $$
  select profile_id from coaches where invite_code = p_code and status <> 'removed'
$$;

-- Open time between p_from and p_to: the weekly pattern laid on the calendar
-- in the coach's time zone (so it follows their daylight saving, if any),
-- less time off. Week 4 also takes booked lessons out.
create or replace function private.ac_open_windows(p_coach uuid, p_from timestamptz, p_to timestamptz)
returns setof tstzrange language sql stable security definer set search_path = public, extensions as $$
  with c as (
    select m.timezone as tz from academy_members m where m.profile_id = p_coach
  ), days as (
    select d::date as d, c.tz
      from c, generate_series(((p_from at time zone c.tz)::date - 1)::timestamp, ((p_to at time zone c.tz)::date + 1)::timestamp,
                              interval '1 day') d
  ), avail as (
    select tstzrange((days.d + make_interval(mins => a.start_min)) at time zone days.tz,
                     (days.d + make_interval(mins => a.end_min)) at time zone days.tz) as r
      from days
      join coach_availability a on a.coach_id = p_coach and a.weekday = extract(dow from days.d)
  ), open as (
    select (coalesce((select range_agg(r) from avail), '{}'::tstzmultirange)
            - coalesce((select range_agg(during) from coach_time_off where coach_id = p_coach), '{}'::tstzmultirange))
           * tstzmultirange(tstzrange(p_from, p_to)) as m
  )
  select unnest(m) from open
$$;

-- How a coach has done with students (spec §3.6 ranking). Until lessons and
-- reviews exist (weeks 4 and 6) everyone has no gain figure, no reviews and a
-- clean record; those weeks replace this function with the real numbers.
create or replace function private.ac_coach_stats(p_coach uuid)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select jsonb_build_object('median_gain', null, 'gain_students', 0, 'reviews_avg', null, 'reviews_n', 0,
                            'reliability', 1.0, 'lessons', 0)
$$;

-- The ranking score: 0.5 gain + 0.3 reviews + 0.1 reliability + 0.1 new-coach
-- boost, each in 0..1. No gain figure (fewer than 3 qualifying students): its
-- weight moves to reviews. Reviews are a Bayesian average, prior 4.2 weighted
-- as 5 reviews. The boost fades over the first 30 days listed.
create or replace function private.ac_coach_score(p_stats jsonb, p_listed_at timestamptz)
returns numeric language sql stable as $$
  with s as (
    select ((4.2 * 5 + coalesce((p_stats ->> 'reviews_avg')::numeric, 0) * (p_stats ->> 'reviews_n')::numeric)
            / (5 + (p_stats ->> 'reviews_n')::numeric) - 1) / 4 as review,
           -- A median gain of +200 in 90 days or more scores the full point.
           case when p_stats ->> 'median_gain' is not null
                then least(greatest((p_stats ->> 'median_gain')::numeric / 200, 0), 1) end as gain,
           (p_stats ->> 'reliability')::numeric as rel,
           greatest(0, 1 - extract(epoch from now() - coalesce(p_listed_at, now())) / (30 * 86400)) as boost
  )
  select round(case when gain is null then 0.8 * review else 0.5 * gain + 0.3 * review end
               + 0.1 * rel + 0.1 * boost::numeric, 4)
    from s
$$;

-- A coach as search results and the storefront show them.
create or replace function private.ac_coach_card(p_coach uuid)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select jsonb_build_object(
    'id', c.profile_id, 'username', p.username, 'display_name', p.display_name, 'avatar_url', p.avatar_url,
    'headline', c.headline, 'price_minor', c.price_minor, 'trial_price_minor', c.trial_price_minor,
    'currency', c.currency, 'lesson_minutes', to_jsonb(c.lesson_minutes), 'badge', c.badge,
    'titles', to_jsonb(c.titles), 'languages', to_jsonb(m.languages), 'country', m.country,
    'hours_taught', c.hours_taught, 'listed_at', c.listed_at,
    'new', c.listed_at > now() - interval '30 days',
    'index', (select jsonb_build_object('value', i.value, 'level', i.level, 'confidence', i.confidence)
                from ocheso_index i where i.profile_id = c.profile_id),
    'stats', private.ac_coach_stats(c.profile_id),
    'score', private.ac_coach_score(private.ac_coach_stats(c.profile_id), c.listed_at))
    from coaches c
    join profiles p on p.id = c.profile_id
    join academy_members m on m.profile_id = c.profile_id
   where c.profile_id = p_coach
$$;

-- The coach's own view: everything about their application, what is left,
-- their week and their time off. Never the payout recipient code.
create or replace function private.ac_coach_self(p_coach uuid)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select (to_jsonb(c) - 'reviewed_by')
    || jsonb_build_object(
         'missing', to_jsonb(private.ac_listing_missing(c.profile_id)),
         'display_name', (select display_name from profiles where id = c.profile_id),
         'timezone', m.timezone,
         'min_price_minor', ac.min_price_minor,
         'payments_on', coalesce(ac.payments_on, false),
         'index', (select jsonb_build_object('value', i.value, 'level', i.level, 'confidence', i.confidence)
                     from ocheso_index i where i.profile_id = c.profile_id),
         'availability', coalesce((select jsonb_agg(jsonb_build_object('weekday', a.weekday, 'start_min', a.start_min,
                                                                       'end_min', a.end_min)
                                                    order by a.weekday, a.start_min)
                                     from coach_availability a where a.coach_id = c.profile_id), '[]'::jsonb),
         'time_off', coalesce((select jsonb_agg(jsonb_build_object('from', lower(t.during), 'to', upper(t.during))
                                                order by lower(t.during))
                                 from coach_time_off t where t.coach_id = c.profile_id and upper(t.during) > now()),
                              '[]'::jsonb),
         'payout_account', (select jsonb_build_object('bank_name', a.bank_name, 'account_last4', a.account_last4,
                                                      'account_name', a.account_name, 'verified', a.verified_at is not null,
                                                      'name_match', a.name_match)
                              from coach_payout_accounts a where a.profile_id = c.profile_id))
    from coaches c
    join academy_members m on m.profile_id = c.profile_id
    left join academy_countries ac on ac.code = m.country
   where c.profile_id = p_coach
$$;

-- -----------------------------------------------------------------------------
-- Coaches: what the coach calls
-- -----------------------------------------------------------------------------
create or replace function public.academy_coach()
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select private.ac_coach_self(auth.uid())
$$;

-- Start an application (a draft). Coaching is open where a country is on the
-- switchboard; the currency is that country's.
create or replace function public.academy_coach_start()
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me  uuid := auth.uid();
  cur text;
begin
  select ac.currency into cur
    from academy_members m left join academy_countries ac on ac.code = m.country
   where m.profile_id = me;
  if not found then
    perform private.ac_fail(404, 'not_joined', 'Join Ocheso Academy first.');
  end if;
  if cur is null then
    perform private.ac_fail(409, 'country_not_open', 'Coaching isn''t open in your country yet.');
  end if;
  insert into coaches (profile_id, currency) values (me, cur) on conflict (profile_id) do nothing;
  return private.ac_coach_self(me);
end $$;

-- Edit the profile and prices: any of headline, bio, price_minor,
-- trial_price_minor (null: no trial), lesson_minutes, video_link_hint.
-- Prices are per 60 minutes and at least the country's minimum; a trial at
-- least half of that minimum and at most half the regular price.
create or replace function public.academy_coach_update(p jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me     uuid := auth.uid();
  c      public.coaches;
  k      text;
  minp   bigint;
  head   text;
  newbio text;
  price  bigint;
  trial  bigint;
  mins   int[];
  hint   text;
begin
  select * into c from coaches where profile_id = me for update;
  if c.profile_id is null then
    perform private.ac_fail(404, 'not_coach', 'Start a coach application first.');
  end if;
  if c.status = 'removed' then
    perform private.ac_fail(403, 'coach_removed', 'This coach profile was removed. Contact support.');
  end if;
  if jsonb_typeof(p) is distinct from 'object' then
    perform private.ac_fail(400, 'invalid_body', 'Send the fields to change.');
  end if;
  for k in select jsonb_object_keys(p) loop
    if k not in ('headline', 'bio', 'price_minor', 'trial_price_minor', 'lesson_minutes', 'video_link_hint') then
      perform private.ac_fail(400, 'invalid_field', format('%s can''t be changed here.', k));
    end if;
  end loop;

  head  := case when p ? 'headline' then nullif(btrim(p ->> 'headline'), '') else c.headline end;
  newbio := case when p ? 'bio' then nullif(btrim(p ->> 'bio'), '') else c.bio end;
  hint  := case when p ? 'video_link_hint' then nullif(btrim(p ->> 'video_link_hint'), '') else c.video_link_hint end;
  price := case when p ? 'price_minor' then (p ->> 'price_minor')::bigint else c.price_minor end;
  trial := case when p ? 'trial_price_minor' then (p ->> 'trial_price_minor')::bigint else c.trial_price_minor end;
  if p ? 'lesson_minutes' then
    if jsonb_typeof(p -> 'lesson_minutes') <> 'array' then
      perform private.ac_fail(400, 'invalid_lesson_minutes', 'Choose lesson lengths: 30, 45, 60 or 90 minutes.');
    end if;
    select array_agg(distinct x::int order by x::int) into mins from jsonb_array_elements_text(p -> 'lesson_minutes') x;
    if mins is null or not mins <@ array[30, 45, 60, 90] then
      perform private.ac_fail(400, 'invalid_lesson_minutes', 'Choose lesson lengths: 30, 45, 60 or 90 minutes.');
    end if;
  else
    mins := c.lesson_minutes;
  end if;

  if char_length(head) > 90 then
    perform private.ac_fail(400, 'headline_too_long', 'Keep the headline to 90 characters.');
  end if;
  if char_length(newbio) > 1200 then
    perform private.ac_fail(400, 'bio_too_long', 'Keep the bio to 1,200 characters.');
  end if;
  if char_length(hint) > 60 then
    perform private.ac_fail(400, 'invalid_field', 'Keep the video call note short, e.g. "Google Meet".');
  end if;

  select ac.min_price_minor into minp
    from academy_members m join academy_countries ac on ac.code = m.country where m.profile_id = me;
  if price is not null and (price <= 0 or price < coalesce(minp, 1)) then
    perform private.ac_fail(400, 'below_min_price',
      format('The lowest price here is %s %s an hour.', to_char(coalesce(minp, 1) / 100.0, 'FM999,999,990'), c.currency));
  end if;
  if trial is not null then
    if trial <= 0 or trial * 2 < coalesce(minp, 1) then
      perform private.ac_fail(400, 'below_min_price',
        format('A trial costs at least %s %s an hour.', to_char(coalesce(minp, 2) / 200.0, 'FM999,999,990'), c.currency));
    end if;
    if price is null or trial * 2 > price then
      perform private.ac_fail(400, 'trial_too_high', 'A trial lesson is at least half off your regular price.');
    end if;
  end if;

  update coaches
     set headline = head, bio = newbio, price_minor = price, trial_price_minor = trial,
         lesson_minutes = mins, video_link_hint = hint
   where profile_id = me;
  return private.ac_coach_self(me);
end $$;

-- Replace the weekly pattern: [{weekday, start_min, end_min}], in the coach's
-- time zone, on a 15-minute grid, no overlaps within a day.
create or replace function public.academy_coach_set_availability(p_slots jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me uuid := auth.uid();
  s  jsonb;
  bad boolean;
begin
  if not exists (select 1 from coaches where profile_id = me and status <> 'removed') then
    perform private.ac_fail(404, 'not_coach', 'Start a coach application first.');
  end if;
  if jsonb_typeof(p_slots) is distinct from 'array' or jsonb_array_length(p_slots) > 60 then
    perform private.ac_fail(400, 'invalid_availability', 'Send your week as a list of times.');
  end if;
  for s in select * from jsonb_array_elements(p_slots) loop
    if jsonb_typeof(s -> 'weekday') <> 'number' or jsonb_typeof(s -> 'start_min') <> 'number'
       or jsonb_typeof(s -> 'end_min') <> 'number'
       or (s ->> 'weekday')::int not between 0 and 6
       or (s ->> 'start_min')::int not between 0 and 1425 or (s ->> 'end_min')::int not between 15 and 1440
       or (s ->> 'start_min')::int % 15 <> 0 or (s ->> 'end_min')::int % 15 <> 0
       or (s ->> 'start_min')::int >= (s ->> 'end_min')::int then
      perform private.ac_fail(400, 'invalid_availability', 'Each time needs a day, a start and a later end, in quarter hours.');
    end if;
  end loop;
  select exists (
    select 1
      from jsonb_array_elements(p_slots) with ordinality a(v, i)
      join jsonb_array_elements(p_slots) with ordinality b(v, j) on a.i < b.j
     where (a.v ->> 'weekday')::int = (b.v ->> 'weekday')::int
       and (a.v ->> 'start_min')::int < (b.v ->> 'end_min')::int
       and (b.v ->> 'start_min')::int < (a.v ->> 'end_min')::int) into bad;
  if bad then
    perform private.ac_fail(400, 'availability_overlap', 'Two of those times overlap on the same day.');
  end if;

  delete from coach_availability where coach_id = me;
  insert into coach_availability (coach_id, weekday, start_min, end_min)
  select me, (v ->> 'weekday')::smallint, (v ->> 'start_min')::int, (v ->> 'end_min')::int
    from jsonb_array_elements(p_slots) v;
  return private.ac_coach_self(me);
end $$;

-- Add (p_on) or remove time off. Up to a year ahead.
create or replace function public.academy_coach_time_off(p_from timestamptz, p_to timestamptz, p_on boolean default true)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me uuid := auth.uid();
begin
  if not exists (select 1 from coaches where profile_id = me and status <> 'removed') then
    perform private.ac_fail(404, 'not_coach', 'Start a coach application first.');
  end if;
  if p_on then
    if p_from is null or p_to is null or p_to <= p_from or p_to > now() + interval '366 days'
       or p_to - p_from > interval '120 days' then
      perform private.ac_fail(400, 'invalid_time_off', 'Time off needs a start and a later end, within the next year.');
    end if;
    if (select count(*) from coach_time_off where coach_id = me and upper(during) > now()) >= 50 then
      perform private.ac_fail(409, 'too_much_time_off', 'Remove some old time off first.');
    end if;
    insert into coach_time_off (coach_id, during) values (me, tstzrange(p_from, p_to)) on conflict do nothing;
  else
    delete from coach_time_off where coach_id = me and during = tstzrange(p_from, p_to);
  end if;
  return private.ac_coach_self(me);
end $$;

-- Submit for review. The ID and the sample are needed unless already
-- approved (a resubmission after one of them was refused sends only that).
-- Paths must be the coach's own uploads in academy-private.
create or replace function public.academy_coach_submit(p_id_path text default null, p_sample_path text default null,
                                                       p_sample_url text default null)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me  uuid := auth.uid();
  c   public.coaches;
begin
  select * into c from coaches where profile_id = me for update;
  if c.profile_id is null then
    perform private.ac_fail(404, 'not_coach', 'Start a coach application first.');
  end if;
  if c.status <> 'draft' then
    perform private.ac_fail(409, 'already_submitted', 'Your application has already been sent.');
  end if;
  perform private.throttle('ac-coach-submit:' || me::text, 10, 86400);
  if c.headline is null or c.bio is null or c.price_minor is null then
    perform private.ac_fail(400, 'profile_incomplete', 'Add a headline, a short bio and your price first.');
  end if;

  if c.id_check <> 'passed' then
    if p_id_path is null and c.id_check = 'submitted' then
      p_id_path := c.id_document_path;
    end if;
    if p_id_path is null or p_id_path !~ ('^' || me::text || '/id/[A-Za-z0-9._-]{1,120}$')
       or not private.ac_upload_exists(p_id_path) then
      perform private.ac_fail(400, 'id_required', 'Upload a photo of your ID document.');
    end if;
  end if;
  if c.sample_check <> 'approved' then
    if p_sample_path is null and p_sample_url is null and c.sample_check = 'submitted' then
      p_sample_path := c.sample_video_path;
      p_sample_url := c.sample_url;
    end if;
    if p_sample_path is not null then
      if p_sample_path !~ ('^' || me::text || '/sample/[A-Za-z0-9._-]{1,120}$') or not private.ac_upload_exists(p_sample_path) then
        perform private.ac_fail(400, 'sample_required', 'Upload your sample lesson, or give a link to it.');
      end if;
    elsif p_sample_url is null or p_sample_url !~ '^https://\S{4,250}$' then
      perform private.ac_fail(400, 'sample_required', 'Upload your sample lesson, or give a link to it.');
    end if;
  end if;

  update coaches
     set status = case when id_check = 'passed' then 'sample_review'::public.academy_coach_status
                       else 'submitted'::public.academy_coach_status end,
         id_document_path = case when id_check = 'passed' then id_document_path else p_id_path end,
         id_check = case when id_check = 'passed' then 'passed' else 'submitted' end,
         sample_video_path = case when sample_check = 'approved' then sample_video_path
                                  else case when p_sample_path is not null then p_sample_path end end,
         sample_url = case when sample_check = 'approved' then sample_url
                           else case when p_sample_path is null then p_sample_url end end,
         sample_check = case when sample_check = 'approved' then 'approved' else 'submitted' end,
         submitted_at = now(), review_note = null
   where profile_id = me;
  return private.ac_coach_self(me);
end $$;

-- A listed coach takes a break (p_paused), or comes back from one they took.
-- Coming back needs the listing bar to hold still.
create or replace function public.academy_coach_pause(p_paused boolean)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me uuid := auth.uid();
  c  public.coaches;
  missing text[];
begin
  select * into c from coaches where profile_id = me for update;
  if c.profile_id is null then
    perform private.ac_fail(404, 'not_coach', 'Start a coach application first.');
  end if;
  if p_paused then
    if c.status <> 'listed' then
      perform private.ac_fail(409, 'not_listed', 'Only a listed profile can be paused.');
    end if;
    update coaches set status = 'paused', paused_by = 'coach' where profile_id = me;
  else
    if c.status <> 'paused' or c.paused_by is distinct from 'coach' then
      perform private.ac_fail(409, 'not_paused_by_you', 'Our team paused this profile. Contact support to come back.');
    end if;
    missing := private.ac_listing_missing(me);
    if cardinality(missing) > 0 then
      perform private.ac_fail(409, 'listing_requirements',
        'Your profile can''t go back up yet: ' || array_to_string(missing, ', ') || '.');
    end if;
    update coaches set status = 'listed', paused_by = null where profile_id = me;
  end if;
  return private.ac_coach_self(me);
end $$;

-- -----------------------------------------------------------------------------
-- Coaches: what reviewers call
-- -----------------------------------------------------------------------------
create or replace function private.ac_coach_review_row(p_coach uuid)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select (to_jsonb(c) - 'reviewed_by')
    || jsonb_build_object(
         'missing', to_jsonb(private.ac_listing_missing(c.profile_id)),
         'member', jsonb_build_object('id', p.id, 'username', p.username, 'display_name', p.display_name,
                                      'country', m.country, 'birth_year', m.birth_year, 'languages', to_jsonb(m.languages)),
         'index', (select to_jsonb(i) - 'profile_id' from ocheso_index i where i.profile_id = c.profile_id),
         'links', coalesce((select jsonb_agg(jsonb_build_object('system', l.system, 'external_id', l.external_id,
                                                                'status', l.status, 'ratings', l.ratings, 'title', l.title)
                                             order by l.system)
                              from linked_ratings l where l.profile_id = c.profile_id), '[]'::jsonb),
         'fide', (select to_jsonb(f) from linked_ratings l join private.fide_players f on f.fide_id::text = l.external_id
                   where l.profile_id = c.profile_id and l.system = 'fide'),
         'payout_account', (select jsonb_build_object('bank_name', a.bank_name, 'account_last4', a.account_last4,
                                                      'account_name', a.account_name, 'verified', a.verified_at is not null,
                                                      'name_match', a.name_match)
                              from coach_payout_accounts a where a.profile_id = c.profile_id))
    from coaches c
    join profiles p on p.id = c.profile_id
    join academy_members m on m.profile_id = c.profile_id
   where c.profile_id = p_coach
$$;

-- The coach queue: applications in one status, oldest first, filtered to the
-- countries the reviewer serves.
create or replace function public.academy_coach_queue(p_status text default 'submitted')
returns jsonb language plpgsql stable security definer set search_path = public, extensions as $$
begin
  if not exists (select 1 from academy_staff where user_id = auth.uid() and role in ('reviewer', 'admin')) then
    perform private.ac_fail(403, 'staff_only', 'Only academy reviewers can see this.');
  end if;
  if p_status not in ('draft', 'submitted', 'sample_review', 'listed', 'paused', 'removed') then
    perform private.ac_fail(400, 'invalid_status', 'No such coach status.');
  end if;
  return coalesce((select jsonb_agg(private.ac_coach_review_row(c.profile_id) order by c.submitted_at nulls last, c.created_at)
    from coaches c
    join academy_members m on m.profile_id = c.profile_id
   where c.status = p_status::public.academy_coach_status
     and (private.academy_is('reviewer', m.country) or private.academy_is('admin', m.country))), '[]'::jsonb);
end $$;

-- Staff on a coach of their country, never themselves.
create or replace function private.ac_coach_for_staff(p_coach uuid)
returns public.coaches language plpgsql security definer set search_path = public, extensions as $$
declare
  c   public.coaches;
  cty text;
begin
  select * into c from coaches where profile_id = p_coach for update;
  if c.profile_id is null then
    perform private.ac_fail(404, 'not_found', 'No such coach.');
  end if;
  select country into cty from academy_members where profile_id = p_coach;
  if not (private.academy_is('reviewer', cty) or private.academy_is('admin', cty)) then
    perform private.ac_fail(403, 'staff_only', 'Only academy reviewers for this country can decide this.');
  end if;
  if p_coach = auth.uid() then
    perform private.ac_fail(403, 'own_claim', 'Someone else has to review your own application.');
  end if;
  return c;
end $$;

-- Decide the ID check and/or the sample. A refusal needs a note (the coach
-- reads it) and sends the application back to draft.
create or replace function public.academy_review_coach(p_coach uuid, p_id_ok boolean default null,
                                                       p_sample_ok boolean default null, p_note text default null)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  c   public.coaches := private.ac_coach_for_staff(p_coach);
  idc text;
  smp text;
  nxt public.academy_coach_status;
begin
  if c.status not in ('submitted', 'sample_review') then
    perform private.ac_fail(409, 'not_in_review', 'That application isn''t waiting for a review.');
  end if;
  if p_id_ok is null and p_sample_ok is null then
    perform private.ac_fail(400, 'nothing_decided', 'Decide the ID, the sample, or both.');
  end if;
  if (p_id_ok is false or p_sample_ok is false) and coalesce(btrim(p_note), '') = '' then
    perform private.ac_fail(400, 'note_required', 'Say what the coach should fix.');
  end if;
  if p_id_ok is not null and c.id_check <> 'submitted' then
    perform private.ac_fail(409, 'not_in_review', 'The ID has already been decided.');
  end if;
  if p_sample_ok is not null and c.sample_check <> 'submitted' then
    perform private.ac_fail(409, 'not_in_review', 'The sample has already been decided.');
  end if;
  idc := case when p_id_ok is null then c.id_check when p_id_ok then 'passed' else 'failed' end;
  smp := case when p_sample_ok is null then c.sample_check when p_sample_ok then 'approved' else 'rejected' end;
  nxt := case when idc = 'failed' or smp = 'rejected' then 'draft'
              when idc = 'passed' then 'sample_review'
              else 'submitted' end;
  update coaches
     set id_check = idc, sample_check = smp, status = nxt, reviewed_by = auth.uid(), reviewed_at = now(),
         review_note = nullif(btrim(p_note), '')
   where profile_id = p_coach;
  perform private.ac_audit('coach.review', 'coach', p_coach::text,
                           jsonb_build_object('status', c.status, 'id_check', c.id_check, 'sample_check', c.sample_check),
                           jsonb_build_object('status', nxt, 'id_check', idc, 'sample_check', smp, 'note', p_note));
  return private.ac_coach_review_row(p_coach);
end $$;

-- List a coach: only when the listing bar holds, each gap named.
create or replace function public.academy_list_coach(p_coach uuid)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  c       public.coaches := private.ac_coach_for_staff(p_coach);
  missing text[];
begin
  if c.status not in ('sample_review', 'paused') then
    perform private.ac_fail(409, 'not_in_review', 'Only a reviewed or paused coach can be listed.');
  end if;
  missing := private.ac_listing_missing(p_coach);
  if cardinality(missing) > 0 then
    perform private.ac_fail(409, 'listing_requirements', 'Not yet: ' || array_to_string(missing, ', ') || '.');
  end if;
  perform private.ac_coach_refresh(p_coach);
  update coaches set status = 'listed', listed_at = coalesce(listed_at, now()), paused_by = null
   where profile_id = p_coach;
  update academy_members set roles = array(select distinct r from unnest(roles || 'coach'::text) r order by r)
   where profile_id = p_coach and not 'coach' = any (roles);
  perform private.ac_audit('coach.list', 'coach', p_coach::text, jsonb_build_object('status', c.status),
                           jsonb_build_object('status', 'listed'));
  return private.ac_coach_review_row(p_coach);
end $$;

-- Pause or remove a coach. Removing is final and takes the coach role away.
create or replace function public.academy_coach_set_status(p_coach uuid, p_status text, p_note text)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  c public.coaches := private.ac_coach_for_staff(p_coach);
begin
  if p_status not in ('paused', 'removed') then
    perform private.ac_fail(400, 'invalid_status', 'A coach can be paused or removed here; list them to bring them back.');
  end if;
  if coalesce(btrim(p_note), '') = '' then
    perform private.ac_fail(400, 'note_required', 'Say why.');
  end if;
  if c.status = 'removed' then
    perform private.ac_fail(409, 'coach_removed', 'That coach was already removed.');
  end if;
  if p_status = 'paused' and c.status <> 'listed' then
    perform private.ac_fail(409, 'not_listed', 'Only a listed coach can be paused.');
  end if;
  update coaches
     set status = p_status::public.academy_coach_status, paused_by = case when p_status = 'paused' then 'staff' end,
         review_note = btrim(p_note), reviewed_by = auth.uid(), reviewed_at = now()
   where profile_id = p_coach;
  if p_status = 'removed' then
    update academy_members set roles = array_remove(roles, 'coach') where profile_id = p_coach;
  end if;
  perform private.ac_audit('coach.' || p_status, 'coach', p_coach::text, jsonb_build_object('status', c.status),
                           jsonb_build_object('status', p_status, 'note', p_note));
  return private.ac_coach_review_row(p_coach);
end $$;

-- -----------------------------------------------------------------------------
-- Coaches: what anyone can read
-- -----------------------------------------------------------------------------

-- Search (spec §3.6), best first. Filters, all optional:
--   q          words in the name, username or headline
--   language   a language code
--   country    the coach's country
--   max_price  per 60 minutes, minor units
--   level_min, level_max   the coach's level
--   badge      'verified'
--   trial      true: offers a trial
--   tz + part  open time in the next week in the searcher's time zone:
--              part 'morning' (6-12), 'afternoon' (12-17), 'evening' (17-22);
--              days 'weekdays' or 'weekend'
--   limit (max 50), offset
create or replace function public.coach_search(p_filters jsonb default '{}'::jsonb)
returns jsonb language plpgsql stable security definer set search_path = public, extensions as $$
declare
  f     jsonb := coalesce(p_filters, '{}'::jsonb);
  tz    text := f ->> 'tz';
  part  text := f ->> 'part';
  dys   text := f ->> 'days';
  h1    int;
  h2    int;
  lim   int := least(greatest(coalesce((f ->> 'limit')::int, 20), 1), 50);
  off   int := greatest(coalesce((f ->> 'offset')::int, 0), 0);
  q     text := nullif(lower(btrim(f ->> 'q')), '');
begin
  if tz is not null and not exists (select 1 from pg_timezone_names where name = tz) then
    perform private.ac_fail(400, 'invalid_timezone', 'That isn''t a time zone we know.');
  end if;
  if part is not null then
    h1 := case part when 'morning' then 6 when 'afternoon' then 12 when 'evening' then 17 end;
    h2 := case part when 'morning' then 12 when 'afternoon' then 17 when 'evening' then 22 end;
    if h1 is null then
      perform private.ac_fail(400, 'invalid_filter', 'Times are morning, afternoon or evening.');
    end if;
  end if;
  if dys is not null and dys not in ('weekdays', 'weekend') then
    perform private.ac_fail(400, 'invalid_filter', 'Days are weekdays or weekend.');
  end if;
  if (part is not null or dys is not null) and tz is null then
    tz := 'UTC';
  end if;

  return jsonb_build_object('coaches', coalesce((
    select jsonb_agg(card order by (card ->> 'score')::numeric desc, card ->> 'username')
      from (select card from (
        select private.ac_coach_card(c.profile_id) as card
          from coaches c
          join profiles p on p.id = c.profile_id
          join academy_members m on m.profile_id = c.profile_id
          left join ocheso_index i on i.profile_id = c.profile_id
         where c.status = 'listed'
           and (q is null or position(q in lower(coalesce(p.display_name, '') || ' ' || coalesce(p.username, '') || ' '
                                                  || coalesce(c.headline, ''))) > 0)
           and (f ->> 'language' is null or (f ->> 'language') = any (m.languages))
           and (f ->> 'country' is null or m.country = upper(f ->> 'country'))
           and (f ->> 'max_price' is null or c.price_minor <= (f ->> 'max_price')::bigint)
           and (f ->> 'level_min' is null or i.level >= (f ->> 'level_min')::int)
           and (f ->> 'level_max' is null or i.level <= (f ->> 'level_max')::int)
           and (f ->> 'badge' is null or c.badge = f ->> 'badge')
           and (coalesce((f ->> 'trial')::boolean, false) = false or c.trial_price_minor is not null)
           and (tz is null or exists (
                 select 1
                   from generate_series(0, 7) k
                   cross join lateral (select (now() at time zone tz)::date + k as d) dd
                   cross join lateral private.ac_open_windows(c.profile_id, now() + interval '12 hours',
                                                              now() + interval '8 days') w
                  where (dys is null or (dys = 'weekend') = (extract(dow from dd.d) in (0, 6)))
                    and w && tstzrange((dd.d + make_interval(hours => coalesce(h1, 0))) at time zone tz,
                                       (dd.d + make_interval(hours => coalesce(h2, 24))) at time zone tz)))
      ) found
     order by (card ->> 'score')::numeric desc, card ->> 'username'
     limit lim offset off) page), '[]'::jsonb));
end $$;

-- A coach's storefront: the card, the bio, and open time for the next 14
-- days (from 12 hours ahead, the booking notice). Listed coaches only - and
-- the coach themselves, previewing.
create or replace function public.academy_coach_page(p_username text)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select private.ac_coach_card(c.profile_id)
    || jsonb_build_object(
         'status', c.status,
         'bio', c.bio,
         'video_link_hint', c.video_link_hint,
         'timezone', m.timezone,
         'payments_on', coalesce(ac.payments_on, false),
         'country_name', ac.name,
         'windows', coalesce((select jsonb_agg(jsonb_build_object('from', lower(w), 'to', upper(w)) order by lower(w))
                                from private.ac_open_windows(c.profile_id, now() + interval '12 hours',
                                                             now() + interval '14 days') w
                               where upper(w) - lower(w) >= interval '30 minutes'), '[]'::jsonb))
    from coaches c
    join profiles p on p.id = c.profile_id
    join academy_members m on m.profile_id = c.profile_id
    left join academy_countries ac on ac.code = m.country
   where p.username = lower(p_username)
     and (c.status = 'listed' or c.profile_id = auth.uid())
$$;

-- An invite link's coach, for the page the link opens.
create or replace function public.academy_invite(p_code text)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select jsonb_build_object('username', p.username, 'display_name', p.display_name, 'listed', c.status = 'listed')
    from coaches c join profiles p on p.id = c.profile_id
   where c.invite_code = upper(p_code) and c.status <> 'removed'
$$;

revoke all on function private.ac_upload_exists(text) from public, anon, authenticated;
revoke all on function private.ac_listing_missing(uuid) from public, anon, authenticated;
revoke all on function private.ac_coach_refresh(uuid) from public, anon, authenticated;
revoke all on function private.ac_coach_refresh_trigger() from public, anon, authenticated;
revoke all on function private.ac_coach_by_invite(text) from public, anon, authenticated;
revoke all on function private.ac_open_windows(uuid, timestamptz, timestamptz) from public, anon, authenticated;
revoke all on function private.ac_coach_stats(uuid) from public, anon, authenticated;
revoke all on function private.ac_coach_score(jsonb, timestamptz) from public, anon, authenticated;
revoke all on function private.ac_coach_card(uuid) from public, anon, authenticated;
revoke all on function private.ac_coach_self(uuid) from public, anon, authenticated;
revoke all on function private.ac_coach_review_row(uuid) from public, anon, authenticated;
revoke all on function private.ac_coach_for_staff(uuid) from public, anon, authenticated;
revoke all on function public.academy_coach() from public, anon;
revoke all on function public.academy_coach_start() from public, anon;
revoke all on function public.academy_coach_update(jsonb) from public, anon;
revoke all on function public.academy_coach_set_availability(jsonb) from public, anon;
revoke all on function public.academy_coach_time_off(timestamptz, timestamptz, boolean) from public, anon;
revoke all on function public.academy_coach_submit(text, text, text) from public, anon;
revoke all on function public.academy_coach_pause(boolean) from public, anon;
revoke all on function public.academy_coach_queue(text) from public, anon;
revoke all on function public.academy_review_coach(uuid, boolean, boolean, text) from public, anon;
revoke all on function public.academy_list_coach(uuid) from public, anon;
revoke all on function public.academy_coach_set_status(uuid, text, text) from public, anon;
revoke all on function public.coach_search(jsonb) from public;
revoke all on function public.academy_coach_page(text) from public;
revoke all on function public.academy_invite(text) from public;

grant execute on function public.academy_coach() to authenticated;
grant execute on function public.academy_coach_start() to authenticated;
grant execute on function public.academy_coach_update(jsonb) to authenticated;
grant execute on function public.academy_coach_set_availability(jsonb) to authenticated;
grant execute on function public.academy_coach_time_off(timestamptz, timestamptz, boolean) to authenticated;
grant execute on function public.academy_coach_submit(text, text, text) to authenticated;
grant execute on function public.academy_coach_pause(boolean) to authenticated;
grant execute on function public.academy_coach_queue(text) to authenticated;
grant execute on function public.academy_review_coach(uuid, boolean, boolean, text) to authenticated;
grant execute on function public.academy_list_coach(uuid) to authenticated;
grant execute on function public.academy_coach_set_status(uuid, text, text) to authenticated;
grant execute on function public.coach_search(jsonb) to anon, authenticated;
grant execute on function public.academy_coach_page(text) to anon, authenticated;
grant execute on function public.academy_invite(text) to anon, authenticated;

-- =============================================================================
-- Lessons and money (week 4, spec §3.6 and §3.7)
-- =============================================================================
-- A student holds a slot (15 minutes to pay), pays by Paystack or with
-- credit, and the lesson is booked. Money sits in escrow for that lesson
-- until it is released to the coach (24 hours after the lesson, less
-- commission), refunded to the student's credit, or split by support.
--
-- Every movement of money is one balanced transaction in a double-entry
-- ledger (private.ledger_*): amounts are signed, debits positive, each
-- transaction sums to zero per currency (a deferred constraint trigger), and
-- nothing is ever updated or deleted. Liabilities (escrow, what we owe a
-- coach, a student's credit) therefore carry negative balances.
--
-- One settler: private.ac_settle_payment is the only code that marks a
-- Paystack payment successful, by compare-and-set, after the API has verified
-- the transaction with Paystack itself. A webhook is only a reason to verify.
do $$ begin
  create type public.academy_lesson_status as enum
    ('held', 'booked', 'completed', 'cancelled_student', 'cancelled_coach',
     'no_show_student', 'no_show_coach', 'disputed', 'refunded', 'released');
exception when duplicate_object then null; end $$;

create table if not exists public.lessons (
  id             uuid primary key default gen_random_uuid(),
  coach_id       uuid not null references public.coaches(profile_id),
  student_id     uuid not null references public.academy_members(profile_id),
  kind           text not null check (kind in ('trial', 'regular')),
  during         tstzrange not null check (not isempty(during) and not lower_inf(during) and not upper_inf(during)),
  minutes        int not null check (minutes in (30, 45, 60, 90)),
  price_minor    bigint not null check (price_minor > 0),
  currency       text not null check (currency ~ '^[A-Z]{3}$'),
  country        text not null check (country ~ '^[A-Z]{2}$'),
  status         public.academy_lesson_status not null default 'held',
  -- A held slot is let go 15 minutes after the hold, unpaid (the tick).
  hold_until     timestamptz,
  payment_id     uuid,
  commission_bps int check (commission_bps between 0 and 10000),
  released_at    timestamptz,
  -- When the lesson's money last left escrow: released, refunded or split.
  settled_at     timestamptz,
  video_link     text check (video_link ~ '^https://\S{4,250}$'),
  coach_notes    text check (char_length(coach_notes) <= 4000),
  dispute_reason text check (char_length(dispute_reason) <= 1000),
  disputed_by    uuid,
  dispute_decided_by uuid,
  dispute_outcome text,
  cancelled_at   timestamptz,
  cancelled_by   uuid,
  created_at     timestamptz not null default now(),
  updated_at     timestamptz not null default now(),
  check (coach_id <> student_id),
  -- Double booking is a database fact: no two live lessons of one coach overlap.
  constraint no_double_booking exclude using gist
    (coach_id with =, during with &&) where (status in ('held', 'booked', 'completed', 'disputed'))
);
-- The commission table in force when the lesson was held: a later change never
-- touches a lesson already booked. The coach's hours are still read at release,
-- so a better rate they earn in between is theirs.
alter table public.lessons add column if not exists commission_terms jsonb;
create index if not exists lessons_student on public.lessons (student_id, lower(during));
create index if not exists lessons_coach on public.lessons (coach_id, lower(during));
create index if not exists lessons_status on public.lessons (status, upper(during));

drop trigger if exists lessons_touch on public.lessons;
create trigger lessons_touch before update on public.lessons
  for each row execute function public.touch_updated_at();

create table if not exists public.payments (
  id                 uuid primary key default gen_random_uuid(),
  reference          text unique not null,
  provider           text not null check (provider in ('paystack', 'credit')),
  country            text not null,
  payer_id           uuid not null references public.profiles(id),
  lesson_id          uuid references public.lessons(id) on delete set null,
  amount_minor       bigint not null check (amount_minor > 0),
  currency           text not null check (currency ~ '^[A-Z]{3}$'),
  credit_used_minor  bigint not null default 0 check (credit_used_minor >= 0),
  charge_minor       bigint not null check (charge_minor >= 0),
  status             text not null default 'initialized'
                     check (status in ('initialized', 'success', 'failed', 'abandoned', 'refunded_part', 'refunded')),
  provider_tx_id     text,
  provider_fee_minor bigint not null default 0 check (provider_fee_minor >= 0),
  channel            text,
  paid_at            timestamptz,
  -- What landed in credit instead of a lesson, when the slot was lost.
  outcome            text check (outcome in ('booked', 'slot_lost_credited')),
  raw                jsonb,
  created_at         timestamptz not null default now(),
  updated_at         timestamptz not null default now(),
  check (charge_minor + credit_used_minor = amount_minor)
);
create index if not exists payments_payer on public.payments (payer_id, created_at desc);
create index if not exists payments_open on public.payments (status, created_at) where status = 'initialized';

drop trigger if exists payments_touch on public.payments;
create trigger payments_touch before update on public.payments
  for each row execute function public.touch_updated_at();

-- -----------------------------------------------------------------------------
-- The ledger
-- -----------------------------------------------------------------------------
create table if not exists private.ledger_accounts (
  id        bigserial primary key,
  kind      text not null check (kind in ('provider_clearing', 'provider_fees', 'escrow', 'coach_payable',
                                          'student_credit', 'platform_revenue', 'vat_payable', 'refunds_in_flight')),
  -- The coach, the student, or the lesson (escrow); null for Ocheso's own.
  owner_id  uuid,
  currency  text not null check (currency ~ '^[A-Z]{3}$'),
  created_at timestamptz not null default now(),
  unique nulls not distinct (kind, owner_id, currency)
);

create table if not exists private.ledger_entries (
  id           bigserial primary key,
  txn_id       uuid not null,
  account_id   bigint not null references private.ledger_accounts(id),
  amount_minor bigint not null check (amount_minor <> 0),
  currency     text not null,
  memo         text not null,
  lesson_id    uuid,
  payment_id   uuid,
  created_at   timestamptz not null default now()
);
create index if not exists ledger_entries_txn on private.ledger_entries (txn_id);
create index if not exists ledger_entries_account on private.ledger_entries (account_id);

revoke all on private.ledger_accounts, private.ledger_entries from public, anon, authenticated;
revoke all on sequence private.ledger_accounts_id_seq, private.ledger_entries_id_seq from public, anon, authenticated;

-- Each transaction sums to zero per currency, checked at commit.
create or replace function private.ledger_balanced()
returns trigger language plpgsql security definer set search_path = public, extensions as $$
begin
  if exists (select 1 from private.ledger_entries where txn_id = new.txn_id
              group by currency having sum(amount_minor) <> 0) then
    raise exception 'ledger transaction % does not balance', new.txn_id using errcode = 'check_violation';
  end if;
  return null;
end $$;
revoke all on function private.ledger_balanced() from public, anon, authenticated;
drop trigger if exists ledger_balanced on private.ledger_entries;
create constraint trigger ledger_balanced after insert on private.ledger_entries
  deferrable initially deferred for each row execute function private.ledger_balanced();

-- Nothing is ever changed or removed: corrections are new transactions.
create or replace function private.ledger_frozen()
returns trigger language plpgsql as $$
begin
  raise exception 'the ledger is append-only' using errcode = 'insufficient_privilege';
end $$;
revoke all on function private.ledger_frozen() from public, anon, authenticated;
drop trigger if exists ledger_frozen on private.ledger_entries;
create trigger ledger_frozen before update or delete on private.ledger_entries
  for each row execute function private.ledger_frozen();

-- An account, created the first time it is used.
create or replace function private.ac_acct(p_kind text, p_owner uuid, p_currency text)
returns bigint language plpgsql security definer set search_path = public, extensions as $$
declare
  found_id bigint;
begin
  insert into private.ledger_accounts (kind, owner_id, currency) values (p_kind, p_owner, p_currency)
  on conflict (kind, owner_id, currency) do nothing;
  select id into found_id from private.ledger_accounts
   where kind = p_kind and owner_id is not distinct from p_owner and currency = p_currency;
  return found_id;
end $$;

-- Post one transaction: legs [{kind, owner, amount}] in one currency, summing
-- to zero (checked here and again at commit). Zero legs are dropped.
create or replace function private.ac_post(p_currency text, p_memo text, p_legs jsonb,
                                           p_lesson uuid default null, p_payment uuid default null)
returns uuid language plpgsql security definer set search_path = public, extensions as $$
declare
  txn uuid := gen_random_uuid();
  leg jsonb;
  total bigint := 0;
begin
  for leg in select * from jsonb_array_elements(p_legs) loop
    total := total + (leg ->> 'amount')::bigint;
  end loop;
  if total <> 0 then
    raise exception 'ledger transaction "%" does not balance (%)', p_memo, total using errcode = 'check_violation';
  end if;
  insert into private.ledger_entries (txn_id, account_id, amount_minor, currency, memo, lesson_id, payment_id)
  select txn, private.ac_acct(l ->> 'kind', (l ->> 'owner')::uuid, p_currency), (l ->> 'amount')::bigint,
         p_currency, p_memo, p_lesson, p_payment
    from jsonb_array_elements(p_legs) l
   where (l ->> 'amount')::bigint <> 0;
  return txn;
end $$;

-- An account's balance as the books hold it (debits positive). Liabilities
-- are negative: what a coach is owed is -balance('coach_payable', coach).
create or replace function private.ac_balance(p_kind text, p_owner uuid, p_currency text)
returns bigint language sql stable security definer set search_path = public, extensions as $$
  select coalesce(sum(e.amount_minor), 0)::bigint
    from private.ledger_entries e
    join private.ledger_accounts a on a.id = e.account_id
   where a.kind = p_kind and a.owner_id is not distinct from p_owner and a.currency = p_currency
$$;

-- -----------------------------------------------------------------------------
-- Prices and commission (core/academy/ledger.py holds the same arithmetic)
-- -----------------------------------------------------------------------------
-- A lesson's price from the hourly price, rounded to the minor unit.
create or replace function private.ac_lesson_price(p_hourly bigint, p_minutes int)
returns bigint language sql immutable as $$ select round(p_hourly * p_minutes / 60.0)::bigint $$;

-- The commission on a lesson, from the coach's hours taught before it (spec
-- §3.7): the table the lesson was booked under, or the invited rate when the
-- coach brought the student in.
create or replace function private.ac_commission_bps(p_lesson uuid)
returns int language sql stable security definer set search_path = public, extensions as $$
  select case
           when m.invited_by = l.coach_id then (x.terms ->> 'invited_bps')::int
           else coalesce((select (t ->> 1)::int from jsonb_array_elements(x.terms -> 'tiers') t
                           where (t ->> 0)::numeric <= c.hours_taught
                           order by (t ->> 0)::numeric desc limit 1), 2500)
         end
    from lessons l
    join coaches c on c.profile_id = l.coach_id
    join academy_members m on m.profile_id = l.student_id
    cross join lateral (select coalesce(l.commission_terms, private.ac_commission_terms(l.country)) as terms) x
   where l.id = p_lesson
$$;

-- -----------------------------------------------------------------------------
-- Money moves (each one transaction)
-- -----------------------------------------------------------------------------
-- What escrow holds for a lesson (positive: money waiting).
create or replace function private.ac_escrow(p_lesson uuid, p_currency text)
returns bigint language sql stable security definer set search_path = public, extensions as $$
  select -private.ac_balance('escrow', p_lesson, p_currency)
$$;

-- Escrow to the coach, less commission (and VAT inside the commission).
-- p_taught: the lesson happened, so its hours count toward the coach's tier.
create or replace function private.ac_release(p_lesson uuid, p_status public.academy_lesson_status,
                                              p_taught boolean, p_memo text)
returns void language plpgsql security definer set search_path = public, extensions as $$
declare
  l     public.lessons;
  held  bigint;
  bps   int;
  comm  bigint;
  vat   bigint;
  vbps  int;
begin
  select * into l from lessons where id = p_lesson for update;
  held := private.ac_escrow(l.id, l.currency);
  bps := private.ac_commission_bps(l.id);
  select coalesce(vat_bps, 0) into vbps from academy_countries where code = l.country;
  comm := round(held * bps / 10000.0)::bigint;
  vat := round(comm * coalesce(vbps, 0) / (10000.0 + coalesce(vbps, 0)))::bigint;
  if held > 0 then
    perform private.ac_post(l.currency, p_memo, jsonb_build_array(
      jsonb_build_object('kind', 'escrow', 'owner', l.id, 'amount', held),
      jsonb_build_object('kind', 'coach_payable', 'owner', l.coach_id, 'amount', -(held - comm)),
      jsonb_build_object('kind', 'platform_revenue', 'owner', null, 'amount', -(comm - vat)),
      jsonb_build_object('kind', 'vat_payable', 'owner', null, 'amount', -vat)), l.id);
  end if;
  update lessons set status = p_status, commission_bps = bps, settled_at = now(),
                     released_at = case when p_status = 'released' then now() else released_at end
   where id = l.id;
  if p_taught then
    update coaches set hours_taught = hours_taught + l.minutes / 60.0 where profile_id = l.coach_id;
  end if;
end $$;

-- Escrow (all of it, or p_amount) to the student's credit.
create or replace function private.ac_refund_credit(p_lesson uuid, p_status public.academy_lesson_status,
                                                    p_memo text, p_amount bigint default null)
returns bigint language plpgsql security definer set search_path = public, extensions as $$
declare
  l    public.lessons;
  amt  bigint;
begin
  select * into l from lessons where id = p_lesson for update;
  amt := least(coalesce(p_amount, private.ac_escrow(l.id, l.currency)), private.ac_escrow(l.id, l.currency));
  if amt > 0 then
    perform private.ac_post(l.currency, p_memo, jsonb_build_array(
      jsonb_build_object('kind', 'escrow', 'owner', l.id, 'amount', amt),
      jsonb_build_object('kind', 'student_credit', 'owner', l.student_id, 'amount', -amt)), l.id);
  end if;
  if p_status is not null then
    update lessons set status = p_status, settled_at = now() where id = l.id;
  end if;
  return amt;
end $$;

-- A coach who cancels 3 lessons in 30 days is paused (spec §3.6).
create or replace function private.ac_cancellation_check(p_coach uuid)
returns void language plpgsql security definer set search_path = public, extensions as $$
begin
  if (select count(*) from lessons where coach_id = p_coach and status = 'cancelled_coach'
        and cancelled_at > now() - interval '30 days') >= 3 then
    update coaches set status = 'paused', paused_by = 'staff', reviewed_at = now(),
                       review_note = 'Paused automatically after 3 cancellations in 30 days. Contact support.'
     where profile_id = p_coach and status = 'listed';
  end if;
end $$;

-- -----------------------------------------------------------------------------
-- Open time now leaves out live lessons (replaces the week 3 version)
-- -----------------------------------------------------------------------------
create or replace function private.ac_open_windows(p_coach uuid, p_from timestamptz, p_to timestamptz)
returns setof tstzrange language sql stable security definer set search_path = public, extensions as $$
  with c as (
    select m.timezone as tz from academy_members m where m.profile_id = p_coach
  ), days as (
    select d::date as d, c.tz
      from c, generate_series(((p_from at time zone c.tz)::date - 1)::timestamp,
                              ((p_to at time zone c.tz)::date + 1)::timestamp, interval '1 day') d
  ), avail as (
    select tstzrange((days.d + make_interval(mins => a.start_min)) at time zone days.tz,
                     (days.d + make_interval(mins => a.end_min)) at time zone days.tz) as r
      from days
      join coach_availability a on a.coach_id = p_coach and a.weekday = extract(dow from days.d)
  ), open as (
    select (coalesce((select range_agg(r) from avail), '{}'::tstzmultirange)
            - coalesce((select range_agg(during) from coach_time_off where coach_id = p_coach), '{}'::tstzmultirange)
            - coalesce((select range_agg(during) from lessons where coach_id = p_coach
                         and status in ('held', 'booked', 'completed', 'disputed')
                         and not (status = 'held' and hold_until < now())), '{}'::tstzmultirange))
           * tstzmultirange(tstzrange(p_from, p_to)) as m
  )
  select unnest(m) from open
$$;

-- Reliability from real lessons now (replaces the week 3 placeholder): 1 less
-- the coach's cancellations and no-shows over the last 60 days.
create or replace function private.ac_coach_stats(p_coach uuid)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  with recent as (
    select status from lessons
     where coach_id = p_coach and lower(during) > now() - interval '60 days' and lower(during) < now()
       and status not in ('held', 'cancelled_student')
  )
  select jsonb_build_object(
    'median_gain', null, 'gain_students', 0, 'reviews_avg', null, 'reviews_n', 0,
    'reliability', case when (select count(*) from recent) = 0 then 1.0
                        else round(1 - (select count(*) from recent where status in ('cancelled_coach', 'no_show_coach'))::numeric
                                       / (select count(*) from recent), 3) end,
    'lessons', (select count(*) from lessons where coach_id = p_coach and status = 'released'))
$$;

-- -----------------------------------------------------------------------------
-- Booking: what the student calls
-- -----------------------------------------------------------------------------

-- Hold a slot for 15 minutes while the student pays (spec §3.6). Each refusal
-- has its own code.
create or replace function public.academy_hold_lesson(p_coach uuid, p_starts_at timestamptz, p_minutes int,
                                                      p_kind text default 'regular')
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me    uuid := auth.uid();
  c     public.coaches;
  cty   text;
  pays  boolean;
  hourly bigint;
  span  tstzrange;
  l     public.lessons;
begin
  if not exists (select 1 from academy_members where profile_id = me) then
    perform private.ac_fail(404, 'not_joined', 'Join Ocheso Academy first.');
  end if;
  if p_coach = me then
    perform private.ac_fail(409, 'own_lesson', 'You can''t book a lesson with yourself.');
  end if;
  select * into c from coaches where profile_id = p_coach;
  if c.profile_id is null or c.status <> 'listed' then
    perform private.ac_fail(409, 'not_listed', 'That coach isn''t taking bookings right now.');
  end if;
  select m.country, coalesce(ac.payments_on, false) into cty, pays
    from academy_members m left join academy_countries ac on ac.code = m.country where m.profile_id = p_coach;
  if not pays then
    perform private.ac_fail(409, 'payments_off_in_country', 'Payments aren''t open in this coach''s country yet.');
  end if;
  if p_kind not in ('trial', 'regular') then
    perform private.ac_fail(400, 'invalid_kind', 'A lesson is a trial or a regular lesson.');
  end if;
  if p_minutes is null or not p_minutes = any (c.lesson_minutes) then
    perform private.ac_fail(400, 'invalid_length', 'This coach doesn''t teach lessons of that length.');
  end if;
  if p_starts_at is null or p_starts_at < now() + interval '12 hours' then
    perform private.ac_fail(409, 'too_soon', 'Book at least 12 hours ahead.');
  end if;
  if p_starts_at > now() + interval '60 days' then
    perform private.ac_fail(409, 'slot_unavailable', 'Book within the next two months.');
  end if;
  if p_kind = 'trial' then
    if c.trial_price_minor is null then
      perform private.ac_fail(409, 'no_trial', 'This coach doesn''t offer a trial lesson.');
    end if;
    if exists (select 1 from lessons where coach_id = p_coach and student_id = me and kind = 'trial'
                 and status not in ('cancelled_coach', 'refunded')
                 and not (status = 'held' and hold_until < now())) then
      perform private.ac_fail(409, 'trial_used', 'You''ve already had a trial with this coach.');
    end if;
  end if;
  perform private.throttle('ac-hold:' || me::text, 10, 3600);

  span := tstzrange(p_starts_at, p_starts_at + make_interval(mins => p_minutes));
  -- A lapsed hold (anyone's) on this time doesn't stand in the way. If it is
  -- paid after all, the settler finds no lesson and the money becomes credit.
  delete from lessons where coach_id = p_coach and status = 'held' and hold_until < now() and during && span;
  if not exists (select 1 from private.ac_open_windows(p_coach, lower(span), upper(span)) w where w @> span) then
    perform private.ac_fail(409, 'slot_unavailable', 'That time isn''t free any more. Choose another.');
  end if;

  hourly := case when p_kind = 'trial' then c.trial_price_minor else c.price_minor end;
  begin
    insert into lessons (coach_id, student_id, kind, during, minutes, price_minor, currency, country, status, hold_until,
                         commission_terms)
    values (p_coach, me, p_kind, span, p_minutes, private.ac_lesson_price(hourly, p_minutes), c.currency, cty, 'held',
            now() + interval '15 minutes', private.ac_commission_terms(cty))
    returning * into l;
  exception when exclusion_violation then
    perform private.ac_fail(409, 'slot_unavailable', 'Someone has just taken that time. Choose another.');
  end;
  return to_jsonb(l) - 'coach_notes';
end $$;

-- Start paying for a held lesson by Paystack: a payment row with its own
-- reference. Each call is a new attempt; an older attempt still settles if
-- it was in fact paid (then the second payment becomes credit).
create or replace function public.academy_payment_start(p_lesson uuid)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me  uuid := auth.uid();
  l   public.lessons;
  p   public.payments;
  em  text;
begin
  select * into l from lessons where id = p_lesson and student_id = me for update;
  if l.id is null then
    perform private.ac_fail(404, 'not_found', 'No such lesson.');
  end if;
  if l.status <> 'held' then
    perform private.ac_fail(409, 'already_settled', 'This lesson is already paid for.');
  end if;
  if l.hold_until < now() then
    perform private.ac_fail(409, 'hold_expired', 'The 15 minutes to pay ran out. Choose the time again.');
  end if;
  if not coalesce((select payments_on from academy_countries where code = l.country), false) then
    perform private.ac_fail(409, 'payments_off_in_country', 'Payments aren''t open in this coach''s country yet.');
  end if;
  insert into payments (reference, provider, country, payer_id, lesson_id, amount_minor, currency, charge_minor)
  values ('OCH-' || upper(encode(extensions.gen_random_bytes(8), 'hex')), 'paystack', l.country, me, l.id,
          l.price_minor, l.currency, l.price_minor)
  returning * into p;
  update lessons set payment_id = p.id where id = l.id;
  select email into em from auth.users where id = me;
  return jsonb_build_object('reference', p.reference, 'charge_minor', p.charge_minor, 'currency', p.currency,
                            'lesson_id', l.id, 'payer_id', me, 'email', em);
end $$;

-- Pay for a held lesson entirely from credit: no card, no Paystack.
create or replace function public.academy_pay_by_credit(p_lesson uuid)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me  uuid := auth.uid();
  l   public.lessons;
  p   public.payments;
begin
  select * into l from lessons where id = p_lesson and student_id = me for update;
  if l.id is null then
    perform private.ac_fail(404, 'not_found', 'No such lesson.');
  end if;
  if l.status <> 'held' then
    perform private.ac_fail(409, 'already_settled', 'This lesson is already paid for.');
  end if;
  if l.hold_until < now() then
    perform private.ac_fail(409, 'hold_expired', 'The 15 minutes to pay ran out. Choose the time again.');
  end if;
  -- Locks the student's credit account row so two bookings can't spend it twice.
  perform 1 from private.ledger_accounts
   where id = private.ac_acct('student_credit', me, l.currency) for update;
  if -private.ac_balance('student_credit', me, l.currency) < l.price_minor then
    perform private.ac_fail(409, 'not_enough_credit', 'Your credit doesn''t cover this lesson.');
  end if;
  insert into payments (reference, provider, country, payer_id, lesson_id, amount_minor, currency, credit_used_minor,
                        charge_minor, status, paid_at, outcome)
  values ('OCH-' || upper(encode(extensions.gen_random_bytes(8), 'hex')), 'credit', l.country, me, l.id,
          l.price_minor, l.currency, l.price_minor, 0, 'success', now(), 'booked')
  returning * into p;
  perform private.ac_post(l.currency, 'lesson paid by credit', jsonb_build_array(
    jsonb_build_object('kind', 'student_credit', 'owner', me, 'amount', l.price_minor),
    jsonb_build_object('kind', 'escrow', 'owner', l.id, 'amount', -l.price_minor)), l.id, p.id);
  update lessons set status = 'booked', payment_id = p.id, hold_until = null where id = l.id;
  return jsonb_build_object('reference', p.reference, 'status', 'booked', 'lesson_id', l.id);
end $$;

-- A payment as its payer sees it (the return page polls this).
create or replace function public.academy_payment(p_reference text)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select jsonb_build_object(
    'reference', p.reference, 'status', p.status, 'outcome', p.outcome, 'provider', p.provider,
    'amount_minor', p.amount_minor, 'charge_minor', p.charge_minor, 'currency', p.currency,
    'created_at', p.created_at, 'paid_at', p.paid_at,
    'lesson', (select jsonb_build_object('id', l.id, 'status', l.status, 'starts_at', lower(l.during),
                                         'minutes', l.minutes, 'kind', l.kind,
                                         'coach', (select username from profiles where id = l.coach_id))
                 from lessons l where l.id = p.lesson_id))
    from payments p
   where p.reference = p_reference and p.payer_id = auth.uid()
$$;

-- -----------------------------------------------------------------------------
-- The settler: the API's signed ac-settle, after Paystack verified it.
--   {reference, verified: {amount, currency, id, fees, channel, paid_at}}
-- -----------------------------------------------------------------------------
create or replace function private.ac_settle_payment(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  v    jsonb := body -> 'verified';
  p    public.payments;
  l    public.lessons;
  fee  bigint := greatest(coalesce((v ->> 'fees')::bigint, 0), 0);
  booked boolean := false;
begin
  select * into p from payments where reference = body ->> 'reference' for update;
  -- Only the provider the payment was started with can settle it.
  if p.id is null or p.provider not in ('paystack', 'fapshi', 'fapshi_link')
     or p.provider <> coalesce(body ->> 'provider', 'paystack') then
    perform private.ac_fail(404, 'not_found', 'No such payment.');
  end if;
  if p.status = 'success' then
    return jsonb_build_object('status', 'already_settled', 'reference', p.reference, 'outcome', p.outcome);
  end if;
  if p.status not in ('initialized', 'abandoned', 'failed') then
    perform private.ac_fail(409, 'already_settled', 'That payment was already closed.');
  end if;
  if (v ->> 'amount')::bigint is distinct from p.charge_minor or (v ->> 'currency') is distinct from p.currency then
    perform private.ac_fail(409, 'amount_mismatch', 'The amount paid doesn''t match the lesson.');
  end if;
  -- A Train bundle: no lesson, no escrow (db/train.sql).
  if p.purpose = 'bundle' then
    return private.train_settle(p.id, v);
  end if;

  -- The money arrived: clearing and fees against the lesson's escrow (or the
  -- student's credit if there is no lesson to hold it for any more).
  select * into l from lessons where id = p.lesson_id for update;
  booked := l.id is not null and l.status = 'held' and l.payment_id = p.id;
  if not booked and l.id is not null and l.status = 'held' then
    -- A newer attempt is the lesson's payment, but this one paid first: it books.
    booked := true;
  end if;

  update payments
     set status = 'success', provider_tx_id = v ->> 'id', provider_fee_minor = fee, channel = v ->> 'channel',
         paid_at = coalesce((v ->> 'paid_at')::timestamptz, now()), raw = v,
         mode = case when v ->> 'mode' in ('test', 'live') then v ->> 'mode' end,
         outcome = case when booked then 'booked' else 'slot_lost_credited' end
   where id = p.id;

  if booked then
    perform private.ac_post(p.currency, 'lesson paid', jsonb_build_array(
      jsonb_build_object('kind', 'provider_clearing', 'owner', null, 'amount', p.charge_minor - fee),
      jsonb_build_object('kind', 'provider_fees', 'owner', null, 'amount', fee),
      jsonb_build_object('kind', 'escrow', 'owner', l.id, 'amount', -p.charge_minor)), l.id, p.id);
    update lessons set status = 'booked', payment_id = p.id, hold_until = null where id = l.id;
    return jsonb_build_object('status', 'settled', 'reference', p.reference, 'outcome', 'booked', 'lesson', l.id);
  end if;

  perform private.ac_post(p.currency, 'payment after the slot was lost: to credit', jsonb_build_array(
    jsonb_build_object('kind', 'provider_clearing', 'owner', null, 'amount', p.charge_minor - fee),
    jsonb_build_object('kind', 'provider_fees', 'owner', null, 'amount', fee),
    jsonb_build_object('kind', 'student_credit', 'owner', p.payer_id, 'amount', -p.charge_minor)), p.lesson_id, p.id);
  return jsonb_build_object('status', 'settled', 'reference', p.reference, 'outcome', 'slot_lost_credited');
end $$;

-- A Paystack verify that says the charge failed or was abandoned.
--   {reference, status: failed|abandoned}
create or replace function private.ac_payment_failed(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
begin
  update payments set status = body ->> 'status'
   where reference = body ->> 'reference' and status = 'initialized' and body ->> 'status' in ('failed', 'abandoned');
  return jsonb_build_object('updated', found);
end $$;

-- Webhook deliveries already handled: Paystack retries with the same body.
create table if not exists private.academy_webhook_seen (
  event  text not null,
  key    text not null,
  at     timestamptz not null default now(),
  primary key (event, key)
);
revoke all on private.academy_webhook_seen from public, anon, authenticated;

-- {event, key, peek}: with peek, only asks; without, records it as handled.
create or replace function private.ac_webhook_seen(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
begin
  if coalesce((body ->> 'peek')::boolean, false) then
    return jsonb_build_object('seen', exists (select 1 from private.academy_webhook_seen
                                               where event = body ->> 'event' and key = body ->> 'key'));
  end if;
  insert into private.academy_webhook_seen (event, key) values (body ->> 'event', body ->> 'key')
  on conflict do nothing;
  return jsonb_build_object('first', found);
end $$;

-- -----------------------------------------------------------------------------
-- After booking: cancel, no-shows, disputes
-- -----------------------------------------------------------------------------

-- Cancel. The student, 24 hours or more ahead: back to credit. Later: the
-- coach is paid as for a no-show. The coach, any time: back to the
-- student's credit, and three of those in 30 days pause the listing. A held
-- (unpaid) lesson is simply let go.
create or replace function public.academy_cancel_lesson(p_lesson uuid)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me  uuid := auth.uid();
  l   public.lessons;
begin
  select * into l from lessons where id = p_lesson and (student_id = me or coach_id = me) for update;
  if l.id is null then
    perform private.ac_fail(404, 'not_found', 'No such lesson.');
  end if;
  if l.status = 'held' and l.student_id = me then
    delete from lessons where id = l.id;
    return jsonb_build_object('id', l.id, 'status', 'let_go');
  end if;
  if l.status <> 'booked' or lower(l.during) <= now() then
    perform private.ac_fail(409, 'cancel_window_closed', 'Only a lesson that hasn''t started can be cancelled.');
  end if;
  update lessons set cancelled_at = now(), cancelled_by = me where id = l.id;
  if me = l.coach_id then
    perform private.ac_refund_credit(l.id, 'cancelled_coach', 'cancelled by the coach: to the student''s credit');
    perform private.ac_cancellation_check(l.coach_id);
    return jsonb_build_object('id', l.id, 'status', 'cancelled_coach', 'refund', 'credit');
  end if;
  if lower(l.during) >= now() + interval '24 hours' then
    perform private.ac_refund_credit(l.id, 'cancelled_student', 'cancelled by the student in time: to credit');
    return jsonb_build_object('id', l.id, 'status', 'cancelled_student', 'refund', 'credit');
  end if;
  perform private.ac_release(l.id, 'cancelled_student', false, 'late cancellation: the coach is paid');
  return jsonb_build_object('id', l.id, 'status', 'cancelled_student', 'refund', 'none');
end $$;

-- Report that the other side didn't come: from the lesson's end to two hours
-- after. The money moves 24 hours after the lesson unless the other side
-- disputes it first.
create or replace function public.academy_report_no_show(p_lesson uuid)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me  uuid := auth.uid();
  l   public.lessons;
  nxt public.academy_lesson_status;
begin
  select * into l from lessons where id = p_lesson and (student_id = me or coach_id = me) for update;
  if l.id is null then
    perform private.ac_fail(404, 'not_found', 'No such lesson.');
  end if;
  if l.status not in ('booked', 'completed') or now() < upper(l.during) or now() > upper(l.during) + interval '2 hours' then
    perform private.ac_fail(409, 'report_window_closed', 'A no-show is reported in the two hours after the lesson.');
  end if;
  nxt := case when me = l.student_id then 'no_show_coach' else 'no_show_student' end;
  update lessons set status = nxt where id = l.id;
  return jsonb_build_object('id', l.id, 'status', nxt);
end $$;

-- Dispute, within 24 hours of the lesson's end: the student a completed
-- lesson or a no-show the coach reported; the coach a no-show the student
-- reported. Support decides.
create or replace function public.academy_dispute_lesson(p_lesson uuid, p_reason text)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me  uuid := auth.uid();
  l   public.lessons;
begin
  select * into l from lessons where id = p_lesson and (student_id = me or coach_id = me) for update;
  if l.id is null then
    perform private.ac_fail(404, 'not_found', 'No such lesson.');
  end if;
  if coalesce(btrim(p_reason), '') = '' or char_length(p_reason) > 1000 then
    perform private.ac_fail(400, 'reason_required', 'Say what happened, in up to 1,000 characters.');
  end if;
  if now() > upper(l.during) + interval '24 hours' or l.settled_at is not null
     or not ((me = l.student_id and l.status in ('completed', 'no_show_student'))
             or (me = l.coach_id and l.status = 'no_show_coach')) then
    perform private.ac_fail(409, 'dispute_window_closed', 'This lesson can''t be disputed now.');
  end if;
  update lessons set status = 'disputed', dispute_reason = btrim(p_reason), disputed_by = me where id = l.id;
  return jsonb_build_object('id', l.id, 'status', 'disputed');
end $$;

-- Coach's own notes and the video link on a lesson.
create or replace function public.academy_lesson_update(p_lesson uuid, p jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me uuid := auth.uid();
  l  public.lessons;
begin
  select * into l from lessons where id = p_lesson and coach_id = me for update;
  if l.id is null then
    perform private.ac_fail(404, 'not_found', 'No such lesson.');
  end if;
  if p ? 'video_link' and nullif(p ->> 'video_link', '') is not null and (p ->> 'video_link') !~ '^https://\S{4,250}$' then
    perform private.ac_fail(400, 'invalid_link', 'A video link starts with https://');
  end if;
  update lessons
     set video_link = case when p ? 'video_link' then nullif(p ->> 'video_link', '') else video_link end,
         coach_notes = case when p ? 'coach_notes' then left(nullif(p ->> 'coach_notes', ''), 4000) else coach_notes end
   where id = l.id;
  return jsonb_build_object('id', l.id, 'ok', true);
end $$;

-- My lessons, as student and as coach, with what I can do to each.
create or replace function public.academy_lessons()
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select coalesce(jsonb_agg(x order by x ->> 'starts_at' desc), '[]'::jsonb) from (
    select jsonb_build_object(
      'id', l.id, 'role', case when l.coach_id = auth.uid() then 'coach' else 'student' end,
      'with', (select jsonb_build_object('id', p.id, 'username', p.username, 'display_name', p.display_name,
                                         'avatar_url', p.avatar_url)
                 from profiles p where p.id = case when l.coach_id = auth.uid() then l.student_id else l.coach_id end),
      'kind', l.kind, 'starts_at', lower(l.during), 'ends_at', upper(l.during), 'minutes', l.minutes,
      'price_minor', l.price_minor, 'currency', l.currency, 'status', l.status, 'hold_until', l.hold_until,
      -- The link shows from 15 minutes before the lesson (spec §3.6).
      'video_link', case when now() >= lower(l.during) - interval '15 minutes' and l.status = 'booked' then l.video_link end,
      'has_video_link', l.video_link is not null,
      'coach_notes', case when l.coach_id = auth.uid() then l.coach_notes end,
      'dispute_reason', l.dispute_reason, 'dispute_outcome', l.dispute_outcome,
      'can_cancel', l.status = 'booked' and lower(l.during) > now(),
      'cancel_refunds', l.coach_id = auth.uid() or lower(l.during) >= now() + interval '24 hours',
      'can_report', l.status in ('booked', 'completed') and now() between upper(l.during)
                    and upper(l.during) + interval '2 hours',
      'can_dispute', l.settled_at is null and now() <= upper(l.during) + interval '24 hours'
                     and ((l.student_id = auth.uid() and l.status in ('completed', 'no_show_student'))
                          or (l.coach_id = auth.uid() and l.status = 'no_show_coach'))) as x
      from lessons l
     where (l.student_id = auth.uid() or l.coach_id = auth.uid())
       and not (l.status = 'held' and l.hold_until < now())
  ) s
$$;

-- What the ledger owes me: credit to spend on lessons, and (as a coach)
-- earnings waiting for the weekly payout.
create or replace function public.academy_balances()
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select coalesce(jsonb_agg(jsonb_build_object('kind', a.kind, 'currency', a.currency,
                                               'amount_minor', -coalesce((select sum(e.amount_minor)
                                                                             from private.ledger_entries e
                                                                            where e.account_id = a.id), 0))
                            order by a.kind, a.currency), '[]'::jsonb)
    from private.ledger_accounts a
   where a.owner_id = auth.uid() and a.kind in ('student_credit', 'coach_payable')
$$;

-- -----------------------------------------------------------------------------
-- Support: disputes
-- -----------------------------------------------------------------------------
create or replace function public.academy_lesson_queue(p_status text default 'disputed')
returns jsonb language plpgsql stable security definer set search_path = public, extensions as $$
begin
  if not exists (select 1 from academy_staff where user_id = auth.uid() and role in ('support', 'admin')) then
    perform private.ac_fail(403, 'staff_only', 'Only academy support can see this.');
  end if;
  return coalesce((select jsonb_agg(jsonb_build_object(
      'id', l.id, 'status', l.status, 'kind', l.kind, 'starts_at', lower(l.during), 'minutes', l.minutes,
      'price_minor', l.price_minor, 'currency', l.currency, 'escrow_minor', private.ac_escrow(l.id, l.currency),
      'dispute_reason', l.dispute_reason, 'disputed_by', l.disputed_by,
      'coach', (select jsonb_build_object('id', p.id, 'username', p.username, 'display_name', p.display_name)
                  from profiles p where p.id = l.coach_id),
      'student', (select jsonb_build_object('id', p.id, 'username', p.username, 'display_name', p.display_name)
                    from profiles p where p.id = l.student_id),
      'coach_cancellations_30d', (select count(*) from lessons x where x.coach_id = l.coach_id
                                    and x.status = 'cancelled_coach' and x.cancelled_at > now() - interval '30 days'))
      order by lower(l.during))
    from lessons l
   where l.status::text = p_status and private.academy_is('support', l.country)), '[]'::jsonb);
end $$;

-- Decide a dispute: release to the coach, refund the student's credit, or
-- split (p_student_bps of the escrow to the student, the rest released).
create or replace function public.academy_decide_dispute(p_lesson uuid, p_outcome text, p_student_bps int default null,
                                                         p_note text default null)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  l    public.lessons;
  part bigint;
begin
  select * into l from lessons where id = p_lesson for update;
  if l.id is null then
    perform private.ac_fail(404, 'not_found', 'No such lesson.');
  end if;
  if not private.academy_is('support', l.country) then
    perform private.ac_fail(403, 'staff_only', 'Only academy support for this country can decide this.');
  end if;
  if auth.uid() in (l.coach_id, l.student_id) then
    perform private.ac_fail(403, 'own_claim', 'Someone else has to decide your own lesson.');
  end if;
  if l.status <> 'disputed' then
    perform private.ac_fail(409, 'not_disputed', 'That lesson isn''t in dispute.');
  end if;
  if p_outcome = 'release' then
    perform private.ac_release(l.id, 'released', true, 'dispute decided: released to the coach');
  elsif p_outcome = 'refund' then
    perform private.ac_refund_credit(l.id, 'refunded', 'dispute decided: refunded to credit');
  elsif p_outcome = 'split' then
    if p_student_bps is null or p_student_bps not between 1 and 9999 then
      perform private.ac_fail(400, 'invalid_split', 'Give the student''s share between 0.01% and 99.99%.');
    end if;
    part := round(private.ac_escrow(l.id, l.currency) * p_student_bps / 10000.0)::bigint;
    perform private.ac_refund_credit(l.id, null, 'dispute decided: the student''s part to credit', part);
    perform private.ac_release(l.id, 'released', true, 'dispute decided: the rest released to the coach');
  else
    perform private.ac_fail(400, 'invalid_outcome', 'Release, refund or split.');
  end if;
  update lessons set dispute_decided_by = auth.uid(),
                     dispute_outcome = p_outcome || case when p_outcome = 'split' then ':' || p_student_bps else '' end
   where id = l.id;
  perform private.ac_audit('lesson.dispute', 'lesson', l.id::text, jsonb_build_object('status', l.status),
                           jsonb_build_object('outcome', p_outcome, 'student_bps', p_student_bps, 'note', p_note));
  return (select to_jsonb(x) - 'coach_notes' from lessons x where x.id = l.id);
end $$;

-- -----------------------------------------------------------------------------
-- The tick's steps (signed ac-tick-* kinds; the schedule arrives in week 5)
-- -----------------------------------------------------------------------------
-- Let go of holds nobody paid for in time. Returns the open payment
-- references on them, so the API can verify each one last time first.
create or replace function private.ac_tick_holds(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  refs jsonb;
  n    int;
begin
  select coalesce(jsonb_agg(p.reference), '[]'::jsonb) into refs
    from lessons l join payments p on p.lesson_id = l.id and p.status = 'initialized'
   where l.status = 'held' and l.hold_until < now();
  if coalesce((body ->> 'verified')::boolean, false) or refs = '[]'::jsonb then
    delete from lessons where status = 'held' and hold_until < now();
    get diagnostics n = row_count;
    return jsonb_build_object('released_holds', n, 'verify_first', '[]'::jsonb);
  end if;
  return jsonb_build_object('released_holds', 0, 'verify_first', refs);
end $$;

-- booked -> completed, 15 minutes after the end.
create or replace function private.ac_tick_complete(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  n int;
begin
  update lessons set status = 'completed'
   where status = 'booked' and upper(during) + interval '15 minutes' <= now();
  get diagnostics n = row_count;
  return jsonb_build_object('completed', n);
end $$;

-- 24 hours after the end, if nobody disputed: completed lessons and student
-- no-shows are paid to the coach; coach no-shows go back to the student.
create or replace function private.ac_tick_release(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  l public.lessons;
  released int := 0;
  refunded int := 0;
begin
  for l in select * from lessons
            where status in ('completed', 'no_show_student', 'no_show_coach') and settled_at is null
              and upper(during) + interval '24 hours' <= now()
            order by upper(during) limit 500 for update skip locked loop
    if l.status = 'completed' then
      perform private.ac_release(l.id, 'released', true, 'lesson released to the coach');
      released := released + 1;
    elsif l.status = 'no_show_student' then
      perform private.ac_release(l.id, 'no_show_student', false, 'student no-show: the coach is paid');
      released := released + 1;
    else
      perform private.ac_refund_credit(l.id, 'no_show_coach', 'coach no-show: to the student''s credit');
      refunded := refunded + 1;
    end if;
  end loop;
  return jsonb_build_object('released', released, 'refunded', refunded);
end $$;

-- -----------------------------------------------------------------------------
-- Who reads what
-- -----------------------------------------------------------------------------
alter table public.lessons  enable row level security;
alter table public.payments enable row level security;

drop policy if exists lessons_read on public.lessons;
create policy lessons_read on public.lessons
  for select to authenticated
  using (student_id = auth.uid() or coach_id = auth.uid() or private.academy_is('support', country));
drop policy if exists payments_read on public.payments;
create policy payments_read on public.payments
  for select to authenticated
  using (payer_id = auth.uid() or private.academy_is('finance', country));

revoke all on public.lessons, public.payments from public, anon, authenticated;
grant select on public.lessons, public.payments to authenticated;

revoke all on function private.ac_acct(text, uuid, text) from public, anon, authenticated;
revoke all on function private.ac_post(text, text, jsonb, uuid, uuid) from public, anon, authenticated;
revoke all on function private.ac_balance(text, uuid, text) from public, anon, authenticated;
revoke all on function private.ac_lesson_price(bigint, int) from public, anon, authenticated;
revoke all on function private.ac_commission_bps(uuid) from public, anon, authenticated;
revoke all on function private.ac_escrow(uuid, text) from public, anon, authenticated;
revoke all on function private.ac_release(uuid, public.academy_lesson_status, boolean, text) from public, anon, authenticated;
revoke all on function private.ac_refund_credit(uuid, public.academy_lesson_status, text, bigint) from public, anon, authenticated;
revoke all on function private.ac_cancellation_check(uuid) from public, anon, authenticated;
revoke all on function private.ac_open_windows(uuid, timestamptz, timestamptz) from public, anon, authenticated;
revoke all on function private.ac_coach_stats(uuid) from public, anon, authenticated;
revoke all on function private.ac_settle_payment(jsonb) from public, anon, authenticated;
revoke all on function private.ac_payment_failed(jsonb) from public, anon, authenticated;
revoke all on function private.ac_webhook_seen(jsonb) from public, anon, authenticated;
revoke all on function private.ac_tick_holds(jsonb) from public, anon, authenticated;
revoke all on function private.ac_tick_complete(jsonb) from public, anon, authenticated;
revoke all on function private.ac_tick_release(jsonb) from public, anon, authenticated;
revoke all on function public.academy_hold_lesson(uuid, timestamptz, int, text) from public, anon;
revoke all on function public.academy_payment_start(uuid) from public, anon;
revoke all on function public.academy_pay_by_credit(uuid) from public, anon;
revoke all on function public.academy_payment(text) from public, anon;
revoke all on function public.academy_cancel_lesson(uuid) from public, anon;
revoke all on function public.academy_report_no_show(uuid) from public, anon;
revoke all on function public.academy_dispute_lesson(uuid, text) from public, anon;
revoke all on function public.academy_lesson_update(uuid, jsonb) from public, anon;
revoke all on function public.academy_lessons() from public, anon;
revoke all on function public.academy_balances() from public, anon;
revoke all on function public.academy_lesson_queue(text) from public, anon;
revoke all on function public.academy_decide_dispute(uuid, text, int, text) from public, anon;

grant execute on function public.academy_hold_lesson(uuid, timestamptz, int, text) to authenticated;
grant execute on function public.academy_payment_start(uuid) to authenticated;
grant execute on function public.academy_pay_by_credit(uuid) to authenticated;
grant execute on function public.academy_payment(text) to authenticated;
grant execute on function public.academy_cancel_lesson(uuid) to authenticated;
grant execute on function public.academy_report_no_show(uuid) to authenticated;
grant execute on function public.academy_dispute_lesson(uuid, text) to authenticated;
grant execute on function public.academy_lesson_update(uuid, jsonb) to authenticated;
grant execute on function public.academy_lessons() to authenticated;
grant execute on function public.academy_balances() to authenticated;
grant execute on function public.academy_lesson_queue(text) to authenticated;
grant execute on function public.academy_decide_dispute(uuid, text, int, text) to authenticated;


-- =============================================================================
-- Refunds to card, payouts, reminders and the academy tick (week 5)
-- =============================================================================
-- Paystack is called only by the API. The database prepares each step (and
-- moves the money in the ledger), the API calls Paystack, and reports back
-- through signed ac-* kinds. A step that never reports back is retried by the
-- tick with the same references, and Paystack refuses a duplicate reference,
-- so a retry can't pay twice.

alter table public.lessons add column if not exists reminded_24_at timestamptz;
alter table public.lessons add column if not exists reminded_1_at timestamptz;
alter table public.payments add column if not exists refunded_minor bigint not null default 0;
-- -----------------------------------------------------------------------------
-- Refunds to card (spec §3.7, §4.2 step 4)
-- -----------------------------------------------------------------------------
create table if not exists private.academy_refunds (
  id                 uuid primary key default gen_random_uuid(),
  payment_id         uuid not null references public.payments(id),
  lesson_id          uuid references public.lessons(id) on delete set null,
  amount_minor       bigint not null check (amount_minor > 0),
  currency           text not null,
  -- pending: in refunds_in_flight, not yet accepted by Paystack;
  -- sent: Paystack has it; processed / failed: settled either way.
  status             text not null default 'pending' check (status in ('pending', 'sent', 'processed', 'failed')),
  provider_refund_id text,
  requested_by       uuid,
  failure            text,
  created_at         timestamptz not null default now(),
  sent_at            timestamptz,
  settled_at         timestamptz
);
create index if not exists academy_refunds_open on private.academy_refunds (status, created_at)
  where status in ('pending', 'sent');
revoke all on private.academy_refunds from public, anon, authenticated;

-- Support refunds a disputed lesson to the card it was paid with. What was
-- paid by card goes to refunds_in_flight until Paystack confirms; any part
-- paid by credit goes straight back to credit. Returns what the API sends to
-- Paystack, or null when nothing was paid by card.
create or replace function public.academy_refund_to_card(p_lesson uuid, p_note text default null)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  l    public.lessons;
  p    public.payments;
  held bigint;
  card bigint;
  r    private.academy_refunds;
begin
  select * into l from lessons where id = p_lesson for update;
  if l.id is null then
    perform private.ac_fail(404, 'not_found', 'No such lesson.');
  end if;
  if not private.academy_is('support', l.country) then
    perform private.ac_fail(403, 'staff_only', 'Only academy support for this country can decide this.');
  end if;
  if auth.uid() in (l.coach_id, l.student_id) then
    perform private.ac_fail(403, 'own_claim', 'Someone else has to decide your own lesson.');
  end if;
  if l.status <> 'disputed' then
    perform private.ac_fail(409, 'not_disputed', 'That lesson isn''t in dispute.');
  end if;
  select * into p from payments where id = l.payment_id;
  if p.id is null or p.provider <> 'paystack' or p.status <> 'success' then
    perform private.ac_fail(409, 'not_card_paid', 'This lesson wasn''t paid by card. Refund it to credit.');
  end if;
  held := private.ac_escrow(l.id, l.currency);
  card := least(held, p.charge_minor - p.refunded_minor);
  if card <= 0 then
    perform private.ac_fail(409, 'not_card_paid', 'Nothing paid by card is left to refund.');
  end if;
  perform private.ac_post(l.currency, 'refund to card started', jsonb_build_array(
    jsonb_build_object('kind', 'escrow', 'owner', l.id, 'amount', card),
    jsonb_build_object('kind', 'refunds_in_flight', 'owner', null, 'amount', -card)), l.id, p.id);
  if held > card then
    perform private.ac_refund_credit(l.id, null, 'refund: the part paid by credit back to credit', held - card);
  end if;
  update payments set refunded_minor = refunded_minor + card where id = p.id;
  update lessons set status = 'refunded', settled_at = now(), dispute_decided_by = auth.uid(),
                     dispute_outcome = 'refund_card' where id = l.id;
  insert into private.academy_refunds (payment_id, lesson_id, amount_minor, currency, requested_by)
  values (p.id, l.id, card, l.currency, auth.uid()) returning * into r;
  perform private.ac_audit('lesson.dispute', 'lesson', l.id::text, jsonb_build_object('status', l.status),
                           jsonb_build_object('outcome', 'refund_card', 'amount_minor', card, 'note', p_note));
  return jsonb_build_object('refund_id', r.id, 'reference', p.reference, 'amount_minor', card, 'currency', l.currency);
end $$;

-- {refund_id, provider_refund_id}: Paystack accepted the refund.
create or replace function private.ac_refund_started(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
begin
  update private.academy_refunds
     set status = 'sent', provider_refund_id = coalesce(body ->> 'provider_refund_id', provider_refund_id), sent_at = now()
   where id = (body ->> 'refund_id')::uuid and status = 'pending';
  return jsonb_build_object('updated', found);
end $$;

-- {refund_id | provider_refund_id, status: processed|failed, reason}: settled.
-- Processed: the money left our Paystack balance. Failed: it comes back as the
-- student's credit, so nobody is left out of pocket, and support is told.
create or replace function private.ac_refund_result(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  r private.academy_refunds;
  p public.payments;
  st text := body ->> 'status';
begin
  select * into r from private.academy_refunds
   where (id::text = body ->> 'refund_id' or provider_refund_id = body ->> 'provider_refund_id')
   for update;
  if r.id is null then
    return jsonb_build_object('updated', false, 'reason', 'unknown refund');
  end if;
  if r.status in ('processed', 'failed') then
    return jsonb_build_object('updated', false, 'status', r.status);
  end if;
  if st = 'processed' then
    perform private.ac_post(r.currency, 'refund to card confirmed', jsonb_build_array(
      jsonb_build_object('kind', 'refunds_in_flight', 'owner', null, 'amount', r.amount_minor),
      jsonb_build_object('kind', 'provider_clearing', 'owner', null, 'amount', -r.amount_minor)), r.lesson_id, r.payment_id);
    update private.academy_refunds set status = 'processed', settled_at = now() where id = r.id;
    update payments set status = case when refunded_minor >= charge_minor then 'refunded' else 'refunded_part' end
     where id = r.payment_id returning * into p;
    insert into private.mail_outbox (kind, to_user, data)
    values ('academy-refund', p.payer_id, jsonb_build_object('amount_minor', r.amount_minor, 'currency', r.currency,
                                                             'reference', p.reference, 'to', 'card',
                                                             'for', p.purpose));
  elsif st = 'failed' then
    select * into p from payments where id = r.payment_id;
    perform private.ac_post(r.currency, 'refund to card failed: to the student''s credit', jsonb_build_array(
      jsonb_build_object('kind', 'refunds_in_flight', 'owner', null, 'amount', r.amount_minor),
      jsonb_build_object('kind', 'student_credit', 'owner', p.payer_id, 'amount', -r.amount_minor)), r.lesson_id, r.payment_id);
    update private.academy_refunds set status = 'failed', settled_at = now(), failure = left(body ->> 'reason', 500)
     where id = r.id;
    update payments set refunded_minor = greatest(refunded_minor - r.amount_minor, 0) where id = r.payment_id;
    perform private.ac_audit('refund.failed', 'lesson', coalesce(r.lesson_id::text, r.payment_id::text), null,
                             jsonb_build_object('amount_minor', r.amount_minor, 'reason', body ->> 'reason'));
    insert into private.mail_outbox (kind, to_user, data)
    values ('academy-refund', p.payer_id, jsonb_build_object('amount_minor', r.amount_minor, 'currency', r.currency,
                                                             'reference', p.reference, 'to', 'credit'));
  else
    return jsonb_build_object('updated', false, 'status', r.status);
  end if;
  return jsonb_build_object('updated', true, 'status', st);
end $$;

-- -----------------------------------------------------------------------------
-- Payout accounts (spec §4.1: resolve, match the name, a transfer recipient)
-- -----------------------------------------------------------------------------
-- {by, bank_code, bank_name, last4, account_name, recipient_code, name_match}:
-- the API resolved the account with Paystack and made the recipient. The full
-- number never reaches the database. A name that matches the coach's is
-- verified at once; one that doesn't waits for a reviewer.
create or replace function private.ac_payout_account(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me  uuid := (body ->> 'by')::uuid;
  ok  boolean := coalesce((body ->> 'name_match')::boolean, false);
begin
  if not exists (select 1 from coaches where profile_id = me and status <> 'removed') then
    perform private.ac_fail(404, 'not_coach', 'Start a coach application first.');
  end if;
  if coalesce(body ->> 'recipient_code', '') !~ '^RCP_[A-Za-z0-9]{4,40}$' or coalesce(body ->> 'last4', '') !~ '^[0-9]{4}$' then
    perform private.ac_fail(400, 'invalid_account', 'That account couldn''t be set up.');
  end if;
  insert into coach_payout_accounts (profile_id, bank_code, bank_name, account_last4, account_name, recipient_code,
                                     name_match, verified_at, verified_by)
  values (me, body ->> 'bank_code', left(body ->> 'bank_name', 120), body ->> 'last4', left(body ->> 'account_name', 120),
          body ->> 'recipient_code', ok, case when ok then now() end, null)
  on conflict (profile_id) do update
     set bank_code = excluded.bank_code, bank_name = excluded.bank_name, account_last4 = excluded.account_last4,
         account_name = excluded.account_name, recipient_code = excluded.recipient_code,
         name_match = excluded.name_match, verified_at = excluded.verified_at, verified_by = null;
  perform private.ac_audit('coach.payout_account', 'coach', me::text, null,
                           jsonb_build_object('bank_code', body ->> 'bank_code', 'last4', body ->> 'last4',
                                              'name_match', ok));
  return private.ac_coach_self(me);
end $$;

-- A reviewer accepts an account whose name didn't match (a business name, a
-- middle name), having checked it against the ID.
create or replace function public.academy_accept_payout_account(p_coach uuid)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  cty text;
begin
  select m.country into cty from academy_members m where m.profile_id = p_coach;
  if not private.academy_is('reviewer', cty) then
    perform private.ac_fail(403, 'staff_only', 'Only reviewers for this coach''s country can do this.');
  end if;
  if auth.uid() = p_coach then
    perform private.ac_fail(403, 'own_claim', 'Someone else has to check your own account.');
  end if;
  update coach_payout_accounts set verified_at = now(), verified_by = auth.uid()
   where profile_id = p_coach and verified_at is null;
  if not found then
    perform private.ac_fail(409, 'nothing_to_accept', 'There''s no account waiting for a check.');
  end if;
  perform private.ac_audit('coach.payout_account_accepted', 'coach', p_coach::text, null, null);
  return private.ac_coach_review_row(p_coach);
end $$;

-- -----------------------------------------------------------------------------
-- Payouts (spec §3.7, §4.2 step 5, §7 payout safety)
-- -----------------------------------------------------------------------------
create table if not exists public.payout_batches (
  id           uuid primary key default gen_random_uuid(),
  country      text not null,
  currency     text not null,
  -- built: waiting for finance; confirmed: to send; sending: claimed and
  -- posted, Paystack not yet confirmed it took them; sent; cancelled.
  status       text not null default 'built' check (status in ('built', 'confirmed', 'sending', 'sent', 'cancelled')),
  total_minor  bigint not null default 0,
  payouts_n    int not null default 0,
  built_at     timestamptz not null default now(),
  confirmed_by uuid,
  confirmed_at timestamptz,
  sent_at      timestamptz,
  last_error   text
);
create unique index if not exists payout_batches_one_open on public.payout_batches (country)
  where status in ('built', 'confirmed', 'sending');

create table if not exists public.payouts (
  id            uuid primary key default gen_random_uuid(),
  batch_id      uuid references public.payout_batches(id),
  coach_id      uuid not null references public.coaches(profile_id),
  amount_minor  bigint not null check (amount_minor > 0),
  currency      text not null,
  reference     text unique not null,
  recipient_code text not null,
  transfer_code text,
  status        text not null default 'queued' check (status in ('queued', 'pending', 'success', 'failed', 'reversed', 'cancelled')),
  fee_minor     bigint not null default 0,
  failure       text,
  created_at    timestamptz not null default now(),
  settled_at    timestamptz
);
create index if not exists payouts_coach on public.payouts (coach_id, created_at desc);
create index if not exists payouts_open on public.payouts (status, created_at) where status = 'pending';

alter table public.payout_batches enable row level security;
alter table public.payouts enable row level security;
drop policy if exists payout_batches_read on public.payout_batches;
create policy payout_batches_read on public.payout_batches
  for select to authenticated using (private.academy_is('finance', country));
drop policy if exists payouts_read on public.payouts;
create policy payouts_read on public.payouts
  for select to authenticated
  using (coach_id = auth.uid()
         or private.academy_is('finance', (select country from academy_members where profile_id = coach_id)));
revoke all on public.payout_batches, public.payouts from public, anon, authenticated;
grant select on public.payout_batches to authenticated;
grant select (id, batch_id, coach_id, amount_minor, currency, reference, status, fee_minor, failure, created_at, settled_at)
  on public.payouts to authenticated;

-- What a coach can be paid now: their whole balance, if it reaches the
-- country's floor, they have a verified account, and none of their lessons
-- from the last 7 days is in dispute.
create or replace function private.ac_payable(p_country text)
returns table (coach_id uuid, amount bigint, currency text, recipient_code text)
language sql stable security definer set search_path = public, extensions as $$
  select c.profile_id, -private.ac_balance('coach_payable', c.profile_id, ac.currency), ac.currency, a.recipient_code
    from coaches c
    join academy_members m on m.profile_id = c.profile_id and m.country = p_country
    join academy_countries ac on ac.code = p_country
    join coach_payout_accounts a on a.profile_id = c.profile_id and a.verified_at is not null and a.recipient_code is not null
   where -private.ac_balance('coach_payable', c.profile_id, ac.currency) >= greatest(ac.payout_min_minor, 1)
     and not exists (select 1 from lessons l where l.coach_id = c.profile_id and l.status = 'disputed'
                      and upper(l.during) > now() - interval '7 days')
     and not exists (select 1 from payouts p where p.coach_id = c.profile_id and p.status in ('queued', 'pending'))
$$;

-- Build one batch per country whose payouts are on and that has no batch
-- open. {country?}: one country (finance's "build now"); none: every one.
-- Returns the batches built, and those to send now (auto-confirmed).
create or replace function private.ac_payout_build(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  c     public.academy_countries;
  b     public.payout_batches;
  built jsonb := '[]'::jsonb;
begin
  for c in select * from academy_countries
            where payouts_on and (body ->> 'country' is null or code = body ->> 'country') loop
    continue when exists (select 1 from payout_batches where country = c.code and status in ('built', 'confirmed', 'sending'));
    continue when not exists (select 1 from private.ac_payable(c.code));
    insert into payout_batches (country, currency, status, confirmed_at)
    values (c.code, c.currency,
            case when coalesce((c.services ->> 'payout_confirm')::boolean, true) then 'built' else 'confirmed' end,
            case when coalesce((c.services ->> 'payout_confirm')::boolean, true) then null else now() end)
    returning * into b;
    insert into payouts (batch_id, coach_id, amount_minor, currency, reference, recipient_code)
    select b.id, x.coach_id, x.amount, x.currency, 'OCHP-' || upper(encode(extensions.gen_random_bytes(8), 'hex')),
           x.recipient_code
      from private.ac_payable(c.code) x;
    update payout_batches
       set total_minor = (select coalesce(sum(amount_minor), 0) from payouts where batch_id = b.id),
           payouts_n = (select count(*) from payouts where batch_id = b.id)
     where id = b.id returning * into b;
    built := built || jsonb_build_object('id', b.id, 'country', b.country, 'status', b.status,
                                         'total_minor', b.total_minor, 'payouts', b.payouts_n);
  end loop;
  return jsonb_build_object('built', built);
end $$;

-- Finance confirms a built batch (the first four, and any while the country's
-- payout_confirm is on). Sending follows at once from the API.
create or replace function public.academy_payout_confirm(p_batch uuid)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  b public.payout_batches;
begin
  select * into b from payout_batches where id = p_batch for update;
  if b.id is null then
    perform private.ac_fail(404, 'not_found', 'No such batch.');
  end if;
  if not private.academy_is('finance', b.country) then
    perform private.ac_fail(403, 'staff_only', 'Only academy finance can confirm payouts.');
  end if;
  if b.status <> 'built' then
    perform private.ac_fail(409, 'not_built', 'That batch isn''t waiting for confirmation.');
  end if;
  update payout_batches set status = 'confirmed', confirmed_by = auth.uid(), confirmed_at = now()
   where id = b.id returning * into b;
  perform private.ac_audit('payouts.confirm', 'payout_batch', b.id::text, null,
                           jsonb_build_object('total_minor', b.total_minor, 'payouts', b.payouts_n));
  return to_jsonb(b);
end $$;

-- Finance cancels a batch nothing has been sent from. Its coaches keep their
-- balances and are picked up by the next batch.
create or replace function public.academy_payout_cancel(p_batch uuid, p_note text default null)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  b public.payout_batches;
begin
  select * into b from payout_batches where id = p_batch for update;
  if b.id is null then
    perform private.ac_fail(404, 'not_found', 'No such batch.');
  end if;
  if not private.academy_is('finance', b.country) then
    perform private.ac_fail(403, 'staff_only', 'Only academy finance can cancel payouts.');
  end if;
  if b.status not in ('built', 'confirmed') then
    perform private.ac_fail(409, 'already_sent', 'That batch has gone to Paystack and can''t be cancelled here.');
  end if;
  update payouts set status = 'cancelled', settled_at = now() where batch_id = b.id;
  update payout_batches set status = 'cancelled' where id = b.id returning * into b;
  perform private.ac_audit('payouts.cancel', 'payout_batch', b.id::text, null, jsonb_build_object('note', p_note));
  return to_jsonb(b);
end $$;

-- {batch}: claim a confirmed batch to send (or one already sending, for a
-- retry). The first claim takes each payout out of the coach's balance;
-- a retry posts nothing and returns the same references.
create or replace function private.ac_payout_claim(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  b public.payout_batches;
  p public.payouts;
begin
  select * into b from payout_batches where id = (body ->> 'batch')::uuid for update;
  if b.id is null or b.status not in ('confirmed', 'sending') then
    return jsonb_build_object('transfers', '[]'::jsonb, 'status', b.status);
  end if;
  if b.status = 'confirmed' then
    for p in select * from payouts where batch_id = b.id and status = 'queued' loop
      -- A balance that shrank since the batch was built (it can't, today, but
      -- a later correction could) sends what is there, or nothing.
      if -private.ac_balance('coach_payable', p.coach_id, p.currency) < p.amount_minor then
        update payouts set status = 'cancelled', failure = 'balance changed before sending', settled_at = now()
         where id = p.id;
        continue;
      end if;
      perform private.ac_post(p.currency, 'payout sent to the coach''s bank', jsonb_build_array(
        jsonb_build_object('kind', 'coach_payable', 'owner', p.coach_id, 'amount', p.amount_minor),
        jsonb_build_object('kind', 'provider_clearing', 'owner', null, 'amount', -p.amount_minor)));
      update payouts set status = 'pending' where id = p.id;
    end loop;
    update payout_batches set status = 'sending' where id = b.id;
  end if;
  return jsonb_build_object('batch', b.id, 'currency', b.currency, 'transfers', coalesce((
    select jsonb_agg(jsonb_build_object('reference', reference, 'amount', amount_minor, 'recipient', recipient_code)
                     order by created_at)
      from payouts where batch_id = b.id and status = 'pending' and transfer_code is null), '[]'::jsonb));
end $$;

-- {batch, transfers: [{reference, transfer_code}], error?}: Paystack took
-- the bulk request (or refused it: the batch stays 'sending' and is retried).
create or replace function private.ac_payout_sent(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  t jsonb;
begin
  if body ? 'error' then
    update payout_batches set last_error = left(body ->> 'error', 500) where id = (body ->> 'batch')::uuid;
    return jsonb_build_object('ok', false);
  end if;
  for t in select * from jsonb_array_elements(coalesce(body -> 'transfers', '[]'::jsonb)) loop
    update payouts set transfer_code = coalesce(t ->> 'transfer_code', transfer_code),
                       mode = case when body ->> 'mode' in ('test', 'live') then body ->> 'mode' else mode end
     where reference = t ->> 'reference' and batch_id = (body ->> 'batch')::uuid;
  end loop;
  update payout_batches set status = 'sent', sent_at = now(), last_error = null
   where id = (body ->> 'batch')::uuid and status = 'sending';
  return jsonb_build_object('ok', true);
end $$;

-- {reference, status: success|failed|reversed, fee, transfer_code, reason}:
-- what /transfer/verify said. Success books the transfer fee as our cost and
-- emails a statement. Failed or reversed gives the coach their balance back.
create or replace function private.ac_payout_result(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  p   public.payouts;
  st  text := body ->> 'status';
  fee bigint := greatest(coalesce((body ->> 'fee')::bigint, 0), 0);
begin
  select * into p from payouts where reference = body ->> 'reference' for update;
  if p.id is null then
    return jsonb_build_object('updated', false, 'reason', 'unknown payout');
  end if;
  if st = 'success' and p.status = 'pending' then
    if fee > 0 then
      perform private.ac_post(p.currency, 'transfer fee', jsonb_build_array(
        jsonb_build_object('kind', 'provider_fees', 'owner', null, 'amount', fee),
        jsonb_build_object('kind', 'provider_clearing', 'owner', null, 'amount', -fee)));
    end if;
    update payouts set status = 'success', fee_minor = fee, settled_at = now(),
                       transfer_code = coalesce(body ->> 'transfer_code', transfer_code)
     where id = p.id;
    insert into private.mail_outbox (kind, to_user, data)
    values ('academy-payout', p.coach_id, jsonb_build_object('amount_minor', p.amount_minor, 'currency', p.currency,
                                                             'reference', p.reference));
    return jsonb_build_object('updated', true, 'status', 'success');
  end if;
  if st in ('failed', 'reversed') and p.status in ('pending', 'success') then
    perform private.ac_post(p.currency, 'payout ' || st || ': back to the coach''s balance', jsonb_build_array(
      jsonb_build_object('kind', 'coach_payable', 'owner', p.coach_id, 'amount', -p.amount_minor),
      jsonb_build_object('kind', 'provider_clearing', 'owner', null, 'amount', p.amount_minor)));
    if p.status = 'success' and p.fee_minor > 0 then
      -- Paystack returns the fee with a reversal.
      perform private.ac_post(p.currency, 'transfer fee returned', jsonb_build_array(
        jsonb_build_object('kind', 'provider_fees', 'owner', null, 'amount', -p.fee_minor),
        jsonb_build_object('kind', 'provider_clearing', 'owner', null, 'amount', p.fee_minor)));
    end if;
    update payouts set status = st, failure = left(coalesce(body ->> 'reason', st), 500), settled_at = now()
     where id = p.id;
    perform private.ac_audit('payout.' || st, 'payout', p.id::text, null,
                             jsonb_build_object('reason', body ->> 'reason', 'amount_minor', p.amount_minor));
    return jsonb_build_object('updated', true, 'status', st);
  end if;
  return jsonb_build_object('updated', false, 'status', p.status);
end $$;

-- Finance's view of money: open and recent batches with their payouts,
-- refunds in flight, and the books' totals by kind of account.
create or replace function public.academy_money(p_country text default 'NG')
returns jsonb language plpgsql stable security definer set search_path = public, extensions as $$
declare
  cur text;
begin
  if not private.academy_is('finance', p_country) then
    perform private.ac_fail(403, 'staff_only', 'Only academy finance can see this.');
  end if;
  select currency into cur from academy_countries where code = p_country;
  return jsonb_build_object(
    'country', p_country, 'currency', cur,
    'payable_now', (select coalesce(sum(amount), 0) from private.ac_payable(p_country)),
    'coaches_payable_now', (select count(*) from private.ac_payable(p_country)),
    'batches', coalesce((select jsonb_agg(jsonb_build_object(
        'id', b.id, 'status', b.status, 'total_minor', b.total_minor, 'payouts_n', b.payouts_n,
        'built_at', b.built_at, 'confirmed_at', b.confirmed_at, 'sent_at', b.sent_at, 'last_error', b.last_error,
        'payouts', (select coalesce(jsonb_agg(jsonb_build_object(
                       'id', p.id, 'reference', p.reference, 'amount_minor', p.amount_minor, 'status', p.status,
                       'fee_minor', p.fee_minor, 'failure', p.failure,
                       'coach', (select jsonb_build_object('username', pr.username, 'display_name', pr.display_name)
                                   from profiles pr where pr.id = p.coach_id),
                       'account', (select jsonb_build_object('bank_name', a.bank_name, 'last4', a.account_last4,
                                                              'account_name', a.account_name)
                                     from coach_payout_accounts a where a.profile_id = p.coach_id))
                     order by p.amount_minor desc), '[]'::jsonb)
                      from payouts p where p.batch_id = b.id))
      order by b.built_at desc)
      from (select * from payout_batches where country = p_country order by built_at desc limit 12) b), '[]'::jsonb),
    'refunds', coalesce((select jsonb_agg(jsonb_build_object('id', r.id, 'amount_minor', r.amount_minor,
                                                            'status', r.status, 'created_at', r.created_at,
                                                            'failure', r.failure) order by r.created_at desc)
      from (select r.* from private.academy_refunds r join payments p on p.id = r.payment_id
             where p.country = p_country order by r.created_at desc limit 20) r), '[]'::jsonb),
    'accounts', coalesce((select jsonb_object_agg(kind, total) from (
        select a.kind, -sum(e.amount_minor) as total
          from private.ledger_entries e join private.ledger_accounts a on a.id = e.account_id
         where a.currency = cur group by a.kind) t), '{}'::jsonb),
    'books_balance', (select coalesce(sum(amount_minor), 0) from private.ledger_entries));
end $$;

-- A coach's own payouts.
create or replace function public.academy_my_payouts()
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select coalesce(jsonb_agg(jsonb_build_object('reference', reference, 'amount_minor', amount_minor,
                                               'currency', currency, 'status', status, 'failure', failure,
                                               'created_at', created_at, 'settled_at', settled_at)
                            order by created_at desc), '[]'::jsonb)
    from (select * from payouts where coach_id = auth.uid() and status <> 'cancelled'
           order by created_at desc limit 50) p
$$;

-- -----------------------------------------------------------------------------
-- Reminders (24 hours and 1 hour before, to both sides)
-- -----------------------------------------------------------------------------
create or replace function private.ac_tick_reminders(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  l    public.lessons;
  n    int := 0;
  ahead text;
begin
  for l in select * from lessons
            where status = 'booked' and lower(during) > now()
              and ((reminded_24_at is null and lower(during) <= now() + interval '24 hours'
                    and lower(during) > now() + interval '2 hours')
                   or (reminded_1_at is null and lower(during) <= now() + interval '1 hour'))
            order by lower(during) limit 200 for update skip locked loop
    ahead := case when lower(l.during) <= now() + interval '1 hour' then '1h' else '24h' end;
    insert into private.mail_outbox (kind, to_user, data)
    select 'academy-reminder', who.id,
           jsonb_build_object('lead', ahead, 'starts_at', lower(l.during), 'minutes', l.minutes, 'kind', l.kind,
                              'timezone', (select timezone from academy_members where profile_id = who.id),
                              'role', who.role,
                              'with', (select coalesce(display_name, username) from profiles where id = who.other),
                              'has_link', l.video_link is not null)
      from (values (l.student_id, 'student', l.coach_id), (l.coach_id, 'coach', l.student_id)) as who(id, role, other);
    if ahead = '1h' then
      update lessons set reminded_1_at = now(), reminded_24_at = coalesce(reminded_24_at, now()) where id = l.id;
    else
      update lessons set reminded_24_at = now() where id = l.id;
    end if;
    n := n + 1;
  end loop;
  return jsonb_build_object('reminded', n);
end $$;

-- A booking confirmation to both sides, when a lesson becomes booked.
create or replace function private.ac_booked_mail()
returns trigger language plpgsql security definer set search_path = public, extensions as $$
begin
  if new.status = 'booked' and old.status = 'held' then
    insert into private.mail_outbox (kind, to_user, data)
    select 'academy-booked', who.id,
           jsonb_build_object('starts_at', lower(new.during), 'minutes', new.minutes, 'kind', new.kind,
                              'timezone', (select timezone from academy_members where profile_id = who.id),
                              'role', who.role, 'price_minor', new.price_minor, 'currency', new.currency,
                              'with', (select coalesce(display_name, username) from profiles where id = who.other))
      from (values (new.student_id, 'student', new.coach_id), (new.coach_id, 'coach', new.student_id)) as who(id, role, other);
  end if;
  return null;
end $$;
revoke all on function private.ac_booked_mail() from public, anon, authenticated;
drop trigger if exists lessons_booked_mail on public.lessons;
create trigger lessons_booked_mail after update of status on public.lessons
  for each row execute function private.ac_booked_mail();

-- -----------------------------------------------------------------------------
-- The tick's other steps
-- -----------------------------------------------------------------------------
-- Payments still open 2 to 60 minutes after they started: the API verifies
-- each. Older ones are marked abandoned (a late success still settles: the
-- settler accepts abandoned, and the money becomes credit if the slot went).
create or replace function private.ac_tick_pending(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  n int;
begin
  update payments set status = 'abandoned'
   where status = 'initialized'
     and created_at < now() - case when provider in ('fapshi', 'fapshi_link') then interval '25 hours' else interval '60 minutes' end;
  get diagnostics n = row_count;
  return jsonb_build_object('abandoned', n, 'verify', coalesce((
    select jsonb_agg(reference) from (
      select reference from payments
       where status = 'initialized' and provider = 'paystack'
         and created_at between now() - interval '60 minutes' and now() - interval '2 minutes'
       order by created_at limit 50) x), '[]'::jsonb), 'fapshi', coalesce((
    -- A Fapshi link can be paid for 24 hours and its webhook is sent only once,
    -- so these are asked about until Fapshi itself says expired: often in the
    -- first hour, then about once an hour.
    select jsonb_agg(reference) from (
      select reference from payments
       -- `failed` too: after a failed try, the same link can still be paid.
       where status in ('initialized', 'failed') and provider = 'fapshi'
         and created_at between now() - interval '25 hours' and now() - interval '2 minutes'
         and (created_at > now() - interval '60 minutes' or extract(minute from now()) < 6)
       order by created_at desc limit 50) x), '[]'::jsonb));
end $$;

-- What the API should chase: refunds never sent or not confirmed, payouts
-- not confirmed after 15 minutes, batches stuck in 'sending', confirmed
-- batches to send.
create or replace function private.ac_tick_open(body jsonb)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select jsonb_build_object(
    'refunds_to_send', coalesce((select jsonb_agg(jsonb_build_object('refund_id', r.id, 'reference', p.reference,
                                                                     'amount_minor', r.amount_minor))
                                   from private.academy_refunds r join payments p on p.id = r.payment_id
                                  where r.status = 'pending' and p.provider = 'paystack'
                                    and r.created_at < now() - interval '2 minutes'), '[]'::jsonb),
    'refunds_to_check', coalesce((select jsonb_agg(jsonb_build_object('refund_id', id,
                                                                      'provider_refund_id', provider_refund_id))
                                    from private.academy_refunds
                                   where status = 'sent' and provider_refund_id is not null
                                     and sent_at < now() - interval '30 minutes'), '[]'::jsonb),
    'payouts_to_check', coalesce((select jsonb_agg(reference) from payouts
                                   where status = 'pending' and transfer_code is not null
                                     and created_at < now() - interval '15 minutes'), '[]'::jsonb),
    'batches_to_send', coalesce((select jsonb_agg(id) from payout_batches
                                  where status = 'confirmed'
                                     or (status = 'sending' and coalesce(confirmed_at, built_at) < now() - interval '5 minutes')),
                                '[]'::jsonb))
$$;

-- Daily: every ledger transaction balances, and the whole ledger sums to zero.
create or replace function private.ac_tick_audit(body jsonb)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select jsonb_build_object(
    'unbalanced_txns', (select count(*) from (select txn_id from private.ledger_entries
                                               group by txn_id, currency having sum(amount_minor) <> 0) x),
    'total', (select coalesce(sum(amount_minor), 0) from private.ledger_entries),
    'refunds_in_flight', (select coalesce(sum(amount_minor), 0) from private.academy_refunds
                           where status in ('pending', 'sent')))
$$;

-- -----------------------------------------------------------------------------
-- Which jobs are due (spec §5). The API's tick asks, and each job it is told
-- to run is stamped as run, so two ticks never both run it.
-- -----------------------------------------------------------------------------
create table if not exists private.academy_jobs (
  name     text primary key,
  last_run timestamptz
);
revoke all on private.academy_jobs from public, anon, authenticated;

create table if not exists private.academy_tick_settings (
  id        int primary key default 1 check (id = 1),
  enabled   boolean not null default false,
  tick_url  text check (tick_url ~ '^https?://\S+/v1/internal/academy-tick$')
);
insert into private.academy_tick_settings default values on conflict do nothing;
revoke all on private.academy_tick_settings from public, anon, authenticated;

create table if not exists private.academy_kicks (
  request_id bigint,
  at         timestamptz not null default now()
);
revoke all on private.academy_kicks from public, anon, authenticated;

create or replace function private.ac_tick_due(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  cadence constant jsonb := '{"holds": 60, "complete": 600, "release": 600, "reminders": 600, "pending": 300,
                            "open": 300, "mail": 60, "audit": 86400, "goals": 3600, "links": 600, "paylinks": 60}';
  k     text;
  due   text[] := '{}';
  last  timestamptz;
  pay   timestamptz;
  c     public.academy_countries;
begin
  -- In this order: a lesson completed now can be released in the same tick,
  -- and payouts (below) come after both.
  for k in select unnest(array['holds', 'pending', 'complete', 'release', 'reminders', 'goals', 'open', 'mail', 'audit', 'links', 'paylinks']) loop
    insert into private.academy_jobs (name) values (k) on conflict do nothing;
    select last_run into last from private.academy_jobs where name = k for update;
    if last is null or last <= now() - make_interval(secs => (cadence ->> k)::int - 5) then
      update private.academy_jobs set last_run = now() where name = k;
      due := due || k;
    end if;
  end loop;
  -- Payouts: each country's weekday and hour, in its own time zone.
  for c in select * from academy_countries where payouts_on loop
    pay := (date_trunc('week', now() at time zone c.timezone)
            + make_interval(days => (coalesce((c.services ->> 'payout_weekday')::int, 1) + 6) % 7,
                            hours => coalesce((c.services ->> 'payout_hour')::int, 9))) at time zone c.timezone;
    if now() >= pay then
      insert into private.academy_jobs (name) values ('payouts:' || c.code) on conflict do nothing;
      select last_run into last from private.academy_jobs where name = 'payouts:' || c.code for update;
      if last is null or last < pay then
        update private.academy_jobs set last_run = now() where name = 'payouts:' || c.code;
        due := due || ('payouts:' || c.code);
      end if;
    end if;
  end loop;
  return jsonb_build_object('due', to_jsonb(due));
end $$;

-- Every minute from pg_cron: knock on the API when the academy tick is on.
-- Signed like the autopilot's, with its own key, so neither can stand in for
-- the other.
create or replace function private.academy_kick()
returns bigint language plpgsql security definer set search_path = public, extensions as $$
declare
  cfg private.academy_tick_settings;
  b   jsonb;
  req bigint;
begin
  if not pg_try_advisory_xact_lock(hashtext('ocheso:academy-kick')) then
    return null;
  end if;
  select * into cfg from private.academy_tick_settings;
  if not coalesce(cfg.enabled, false) or cfg.tick_url is null then
    return null;
  end if;
  if exists (select 1 from private.academy_kicks k
              where k.at > now() - interval '55 seconds'
                and not exists (select 1 from net._http_response r where r.id = k.request_id)) then
    return null;
  end if;
  delete from private.academy_kicks where at < now() - interval '1 day';
  b := jsonb_build_object('kind', 'academy-tick', 'ts', extract(epoch from now())::bigint,
                          'nonce', encode(extensions.gen_random_bytes(12), 'hex'));
  req := net.http_post(
    url := cfg.tick_url,
    body := b,
    headers := jsonb_build_object('Content-Type', 'application/json',
                                  'X-Ocheso-Tick', encode(extensions.hmac(b::text, private.derived_key('ocheso:v1:academy-tick'), 'sha256'), 'hex')),
    timeout_milliseconds := 60000);
  insert into private.academy_kicks (request_id) values (req);
  return req;
end $$;

do $$
begin
  if exists (select 1 from pg_available_extensions where name = 'pg_cron')
     and exists (select 1 from pg_available_extensions where name = 'pg_net') then
    create extension if not exists pg_cron with schema pg_catalog;
    perform cron.schedule('ocheso-academy', '* * * * *', 'select private.academy_kick()');
  end if;
end $$;

-- -----------------------------------------------------------------------------
-- Who may call what (week 5)
-- -----------------------------------------------------------------------------
revoke all on function private.ac_refund_started(jsonb) from public, anon, authenticated;
revoke all on function private.ac_refund_result(jsonb) from public, anon, authenticated;
revoke all on function private.ac_payout_account(jsonb) from public, anon, authenticated;
revoke all on function private.ac_payable(text) from public, anon, authenticated;
revoke all on function private.ac_payout_build(jsonb) from public, anon, authenticated;
revoke all on function private.ac_payout_claim(jsonb) from public, anon, authenticated;
revoke all on function private.ac_payout_sent(jsonb) from public, anon, authenticated;
revoke all on function private.ac_payout_result(jsonb) from public, anon, authenticated;
revoke all on function private.ac_tick_reminders(jsonb) from public, anon, authenticated;
revoke all on function private.ac_tick_pending(jsonb) from public, anon, authenticated;
revoke all on function private.ac_tick_open(jsonb) from public, anon, authenticated;
revoke all on function private.ac_tick_audit(jsonb) from public, anon, authenticated;
revoke all on function private.ac_tick_due(jsonb) from public, anon, authenticated;
revoke all on function private.academy_kick() from public, anon, authenticated;
revoke all on function public.academy_refund_to_card(uuid, text) from public, anon;
revoke all on function public.academy_accept_payout_account(uuid) from public, anon;
revoke all on function public.academy_payout_confirm(uuid) from public, anon;
revoke all on function public.academy_payout_cancel(uuid, text) from public, anon;
revoke all on function public.academy_money(text) from public, anon;
revoke all on function public.academy_my_payouts() from public, anon;
grant execute on function public.academy_refund_to_card(uuid, text) to authenticated;
grant execute on function public.academy_accept_payout_account(uuid) to authenticated;
grant execute on function public.academy_payout_confirm(uuid) to authenticated;
grant execute on function public.academy_payout_cancel(uuid, text) to authenticated;
grant execute on function public.academy_money(text) to authenticated;
grant execute on function public.academy_my_payouts() to authenticated;



-- =============================================================================
-- The lesson room, homework, chat, reviews, goals and content (week 6)
-- =============================================================================

-- -----------------------------------------------------------------------------
-- The board (spec §3.6 Room and board)
-- -----------------------------------------------------------------------------
-- One random topic per lesson, `live:l:<32 hex>`, handed out only to its
-- coach and student. A table of its own rather than private.live_topics,
-- whose kinds platforms.sql owns.
create table if not exists private.lesson_topics (
  lesson_id uuid primary key references public.lessons(id) on delete cascade,
  topic     text not null unique default encode(extensions.gen_random_bytes(16), 'hex') check (topic ~ '^[0-9a-f]{32}$')
);
revoke all on private.lesson_topics from public, anon, authenticated;

-- `pgn` holds the moves played on the board since `start_fen`, as UCI
-- ("e2e4 e7e5"): a teaching board isn't a game, so there is no result.
create table if not exists public.lesson_boards (
  lesson_id   uuid primary key references public.lessons(id) on delete cascade,
  fen         text not null,
  start_fen   text not null,
  pgn         text not null default '',
  orientation text not null default 'white' check (orientation in ('white', 'black')),
  rev         int not null default 0,
  updated_by  uuid,
  updated_at  timestamptz not null default now()
);
alter table public.lesson_boards enable row level security;
revoke all on public.lesson_boards from public, anon, authenticated;

create or replace function private.ac_fen_ok(f text)
returns boolean language sql immutable as $$
  select f ~ '^([pnbrqkPNBRQK1-8]{1,8}/){7}[pnbrqkPNBRQK1-8]{1,8} [wb] (-|[KQkq]{1,4}) (-|[a-h][36]) [0-9]{1,3} [0-9]{1,4}$'
     and (select bool_and(r) from (
            select (select sum(case when c ~ '[1-8]' then c::int else 1 end)
                      from regexp_split_to_table(row, '') c) = 8 as r
              from regexp_split_to_table(split_part(f, ' ', 1), '/') row) x)
$$;

create or replace function private.ac_lesson_topic(p_lesson uuid)
returns text language plpgsql security definer set search_path = public, extensions as $$
declare
  t text;
begin
  insert into private.lesson_topics (lesson_id) values (p_lesson) on conflict do nothing;
  select 'live:l:' || topic into t from private.lesson_topics where lesson_id = p_lesson;
  return t;
end $$;

-- The coach moves the pieces; both sides see it at once on the lesson's
-- topic, and a reload reads it back from lesson_boards.
create or replace function public.academy_board_set(p_lesson uuid, p_fen text, p_pgn text default '',
                                                    p_orientation text default null, p_start_fen text default null)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  l public.lessons;
  b public.lesson_boards;
begin
  select * into l from lessons where id = p_lesson;
  if l.id is null or auth.uid() not in (l.coach_id, l.student_id) then
    perform private.ac_fail(404, 'not_found', 'No such lesson.');
  end if;
  if auth.uid() <> l.coach_id then
    perform private.ac_fail(403, 'coach_only', 'Only the coach moves the pieces.');
  end if;
  if l.status <> 'booked' then
    perform private.ac_fail(409, 'not_live', 'The board is open while the lesson is booked.');
  end if;
  if not private.ac_fen_ok(p_fen) or (p_start_fen is not null and not private.ac_fen_ok(p_start_fen)) then
    perform private.ac_fail(400, 'invalid_fen', 'That isn''t a position.');
  end if;
  if coalesce(p_pgn, '') !~ '^([a-h][1-8][a-h][1-8][qrbn]?( |$))*$' or char_length(coalesce(p_pgn, '')) > 6000 then
    perform private.ac_fail(400, 'invalid_moves', 'Those moves can''t be read.');
  end if;
  if p_orientation is not null and p_orientation not in ('white', 'black') then
    perform private.ac_fail(400, 'invalid_orientation', 'White or black.');
  end if;
  insert into lesson_boards (lesson_id, fen, start_fen, pgn, orientation, rev, updated_by)
  values (l.id, p_fen, coalesce(p_start_fen, p_fen), coalesce(p_pgn, ''), coalesce(p_orientation, 'white'), 1, auth.uid())
  on conflict (lesson_id) do update
     set fen = excluded.fen, start_fen = coalesce(p_start_fen, lesson_boards.start_fen), pgn = excluded.pgn,
         orientation = coalesce(p_orientation, lesson_boards.orientation), rev = lesson_boards.rev + 1,
         updated_by = auth.uid(), updated_at = now()
  returning * into b;
  if to_regprocedure('realtime.send(jsonb, text, text, boolean)') is not null then
    perform realtime.send(jsonb_build_object('fen', b.fen, 'pgn', b.pgn, 'orientation', b.orientation, 'rev', b.rev,
                                             'start_fen', b.start_fen, 'server_now', now()),
                          'board', private.ac_lesson_topic(l.id), true);
  end if;
  return jsonb_build_object('fen', b.fen, 'start_fen', b.start_fen, 'pgn', b.pgn, 'orientation', b.orientation,
                            'rev', b.rev, 'updated_at', b.updated_at);
end $$;

-- Realtime admits anyone holding the topic, so the topic is the secret. Our
-- own policy: platforms.sql drops and recreates ocheso_live_read each run.
do $$
begin
  if to_regclass('realtime.messages') is not null then
    execute 'drop policy if exists ocheso_academy_live_read on realtime.messages';
    execute $p$create policy ocheso_academy_live_read on realtime.messages for select to anon, authenticated
               using (extension = 'broadcast' and realtime.topic() ~ '^live:l:[0-9a-f]{32}$')$p$;
  end if;
end $$;

-- -----------------------------------------------------------------------------
-- Homework (three kinds)
-- -----------------------------------------------------------------------------
create table if not exists public.homework (
  id          uuid primary key default gen_random_uuid(),
  lesson_id   uuid not null references public.lessons(id) on delete cascade,
  coach_id    uuid not null references public.profiles(id) on delete cascade,
  student_id  uuid not null references public.profiles(id) on delete cascade,
  -- study: {text, link?, items[]}; play_rated: {pool, games};
  -- position: {fen, question}.
  kind        text not null check (kind in ('study', 'play_rated', 'position')),
  payload     jsonb not null,
  -- study: {items_done: [0, 2]}; play_rated: {games: n}; position: {move, note}.
  answer      jsonb not null default '{}',
  due_at      timestamptz,
  done_at     timestamptz,
  coach_check text check (coach_check in ('ok', 'redo')),
  coach_note  text check (char_length(coach_note) <= 500),
  created_at  timestamptz not null default now()
);
create index if not exists homework_student on public.homework (student_id, done_at, due_at);
create index if not exists homework_coach on public.homework (coach_id, created_at desc);
alter table public.homework enable row level security;
drop policy if exists homework_read on public.homework;
create policy homework_read on public.homework
  for select to authenticated using (coach_id = auth.uid() or student_id = auth.uid());
revoke all on public.homework from public, anon, authenticated;
grant select on public.homework to authenticated;

create or replace function private.ac_homework_json(h public.homework)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select to_jsonb(h) || jsonb_build_object(
    'role', case when h.coach_id = auth.uid() then 'coach' else 'student' end,
    'with', (select jsonb_build_object('username', p.username, 'display_name', p.display_name)
               from profiles p where p.id = case when h.coach_id = auth.uid() then h.student_id else h.coach_id end),
    'progress', case when h.kind = 'play_rated' then (
        select count(*) from rating_history r
         where r.profile_id = h.student_id and r.pool = h.payload ->> 'pool'
           and r.game_id is not null and r.at >= h.created_at) end)
$$;

create or replace function public.academy_homework_set(p_lesson uuid, p_kind text, p_payload jsonb,
                                                        p_due timestamptz default null)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  l public.lessons;
  h public.homework;
  items jsonb;
begin
  select * into l from lessons where id = p_lesson;
  if l.id is null or l.coach_id is distinct from auth.uid() then
    perform private.ac_fail(404, 'not_found', 'No such lesson of yours.');
  end if;
  if l.status not in ('booked', 'completed', 'released') then
    perform private.ac_fail(409, 'not_taught', 'Homework goes with a lesson that is booked or taught.');
  end if;
  if (select count(*) from homework where lesson_id = l.id) >= 10 then
    perform private.ac_fail(409, 'too_much', 'Ten pieces of homework per lesson at most.');
  end if;
  if p_due is not null and (p_due < now() or p_due > now() + interval '60 days') then
    perform private.ac_fail(400, 'invalid_due', 'Set a due date within the next 60 days.');
  end if;
  if p_kind = 'study' then
    items := coalesce(p_payload -> 'items', '[]'::jsonb);
    if char_length(coalesce(p_payload ->> 'text', '')) not between 1 and 2000
       or jsonb_typeof(items) <> 'array' or jsonb_array_length(items) > 12
       or exists (select 1 from jsonb_array_elements(items) i
                   where jsonb_typeof(i) <> 'string' or char_length(i #>> '{}') not between 1 and 200)
       or (p_payload ? 'link' and (coalesce(p_payload ->> 'link', '') !~ '^https://\S{4,}$'
                                   or char_length(p_payload ->> 'link') > 500)) then
      perform private.ac_fail(400, 'invalid_homework', 'Say what to study (up to 2,000 characters, 12 steps, an https link).');
    end if;
    p_payload := jsonb_strip_nulls(jsonb_build_object('text', p_payload ->> 'text', 'link', p_payload ->> 'link',
                                                      'items', items));
  elsif p_kind = 'play_rated' then
    if coalesce(p_payload ->> 'pool', '') not in ('blitz', 'rapid', 'classical')
       or coalesce(p_payload ->> 'games', '') !~ '^[0-9]{1,2}$' or (p_payload ->> 'games')::int not between 1 and 30 then
      perform private.ac_fail(400, 'invalid_homework', 'Choose blitz, rapid or classical, and 1 to 30 games.');
    end if;
    p_payload := jsonb_build_object('pool', p_payload ->> 'pool', 'games', (p_payload ->> 'games')::int);
  elsif p_kind = 'position' then
    if not private.ac_fen_ok(coalesce(p_payload ->> 'fen', ''))
       or char_length(coalesce(p_payload ->> 'question', '')) not between 1 and 300 then
      perform private.ac_fail(400, 'invalid_homework', 'Give a position and a question (up to 300 characters).');
    end if;
    p_payload := jsonb_build_object('fen', p_payload ->> 'fen', 'question', p_payload ->> 'question');
  else
    perform private.ac_fail(400, 'invalid_homework', 'Study, play rated games, or a position.');
  end if;
  insert into homework (lesson_id, coach_id, student_id, kind, payload, due_at)
  values (l.id, l.coach_id, l.student_id, p_kind, p_payload, p_due) returning * into h;
  insert into private.mail_outbox (kind, to_user, data)
  values ('academy-homework', l.student_id,
          jsonb_build_object('kind', p_kind, 'due_at', p_due,
                             'timezone', (select timezone from academy_members where profile_id = l.student_id),
                             'with', (select coalesce(display_name, username) from profiles where id = l.coach_id)));
  return private.ac_homework_json(h);
end $$;

create or replace function public.academy_homework(p_lesson uuid default null)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select coalesce(jsonb_agg(private.ac_homework_json(h)
                            order by (h.done_at is not null), h.due_at nulls last, h.created_at desc), '[]'::jsonb)
    from (select * from homework
           where (coach_id = auth.uid() or student_id = auth.uid())
             and (p_lesson is null or lesson_id = p_lesson)
           order by created_at desc limit 200) h
$$;

-- The student hands it in: ticks study steps (done when every step is, or
-- when there are none), or answers a position with a move.
create or replace function public.academy_homework_submit(p_id uuid, p_answer jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  h public.homework;
  done jsonb;
  n int;
begin
  select * into h from homework where id = p_id for update;
  if h.id is null or h.student_id is distinct from auth.uid() then
    perform private.ac_fail(404, 'not_found', 'No such homework of yours.');
  end if;
  if h.kind = 'play_rated' then
    perform private.ac_fail(409, 'automatic', 'This one ticks itself off as you play rated games.');
  end if;
  if h.coach_check = 'ok' then
    perform private.ac_fail(409, 'already_checked', 'Your coach has already marked this.');
  end if;
  if h.kind = 'study' then
    n := jsonb_array_length(coalesce(h.payload -> 'items', '[]'::jsonb));
    select coalesce(jsonb_agg(distinct v order by v), '[]'::jsonb) into done
      from jsonb_array_elements(coalesce(p_answer -> 'items_done', '[]'::jsonb)) e,
           lateral (select (e #>> '{}')::int as v where (e #>> '{}') ~ '^[0-9]{1,2}$') x
     where v < n;
    update homework set answer = jsonb_build_object('items_done', done),
                        done_at = case when jsonb_array_length(done) >= n and (n > 0 or coalesce((p_answer ->> 'done')::boolean, false))
                                       then coalesce(done_at, now()) end
     where id = h.id returning * into h;
  else
    if coalesce(p_answer ->> 'move', '') !~ '^[a-h][1-8][a-h][1-8][qrbn]?$' then
      perform private.ac_fail(400, 'invalid_answer', 'Answer with a move on the board.');
    end if;
    update homework set answer = jsonb_strip_nulls(jsonb_build_object('move', p_answer ->> 'move',
                                                                      'note', left(p_answer ->> 'note', 300))),
                        done_at = now(), coach_check = null
     where id = h.id returning * into h;
  end if;
  return private.ac_homework_json(h);
end $$;

-- The coach marks a position answer (or any homework) right, or asks again.
create or replace function public.academy_homework_check(p_id uuid, p_ok boolean, p_note text default null)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  h public.homework;
begin
  select * into h from homework where id = p_id for update;
  if h.id is null or h.coach_id is distinct from auth.uid() then
    perform private.ac_fail(404, 'not_found', 'No such homework you set.');
  end if;
  if h.done_at is null then
    perform private.ac_fail(409, 'not_handed_in', 'Your student hasn''t handed this in yet.');
  end if;
  update homework set coach_check = case when p_ok then 'ok' else 'redo' end, coach_note = left(p_note, 500),
                      done_at = case when p_ok then done_at end
   where id = h.id returning * into h;
  return private.ac_homework_json(h);
end $$;

-- play_rated ticks itself off as rated games come in.
create or replace function private.ac_homework_from_games()
returns trigger language plpgsql security definer set search_path = public, extensions as $$
begin
  if new.game_id is null then
    return null;
  end if;
  update homework h set done_at = now(),
                        answer = jsonb_build_object('games', (h.payload ->> 'games')::int)
   where h.student_id = new.profile_id and h.kind = 'play_rated' and h.done_at is null
     and h.payload ->> 'pool' = new.pool
     and (select count(*) from rating_history r
           where r.profile_id = h.student_id and r.pool = new.pool and r.game_id is not null
             and r.at >= h.created_at) >= (h.payload ->> 'games')::int;
  return null;
end $$;
drop trigger if exists rating_history_homework on public.rating_history;
create trigger rating_history_homework after insert on public.rating_history
  for each row execute function private.ac_homework_from_games();

-- -----------------------------------------------------------------------------
-- Chat: one thread per coach and student, contacts hidden until their 3rd
-- released lesson (spec §3.6). The unmasked text is never stored.
-- -----------------------------------------------------------------------------
create table if not exists public.lesson_messages (
  id         bigint generated always as identity primary key,
  coach_id   uuid not null references public.profiles(id) on delete cascade,
  student_id uuid not null references public.profiles(id) on delete cascade,
  sender     uuid not null,
  body       text not null check (char_length(body) between 1 and 2000),
  created_at timestamptz not null default now(),
  check (sender in (coach_id, student_id))
);
create index if not exists lesson_messages_pair on public.lesson_messages (coach_id, student_id, id desc);
alter table public.lesson_messages enable row level security;
drop policy if exists lesson_messages_read on public.lesson_messages;
create policy lesson_messages_read on public.lesson_messages
  for select to authenticated using (coach_id = auth.uid() or student_id = auth.uid());
revoke all on public.lesson_messages from public, anon, authenticated;
grant select on public.lesson_messages to authenticated;

create or replace function private.mask_contacts_text(t text)
returns text language sql immutable as $$
  select regexp_replace(regexp_replace(regexp_replace(regexp_replace(regexp_replace(regexp_replace(t,
    -- links to WhatsApp, Telegram, Signal
    '(https?://)?(www\.)?(wa\.me|api\.whatsapp\.com|chat\.whatsapp\.com|whatsapp\.com|t\.me|telegram\.me|telegram\.dog|signal\.me)(/\S*)?',
    '[hidden until your 3rd lesson]', 'gi'),
    -- email addresses, and the spelt-out "name (at) gmail (dot) com" / "name at gmail dot com"
    '[A-Za-z0-9._%+-]+\s*(@|\(at\)|\[at\])\s*[A-Za-z0-9-]+(\s*(\.|\(dot\)|\[dot\]|\s+dot\s+)\s*[A-Za-z0-9-]+)*\s*(\.|\(dot\)|\[dot\]|\s+dot\s+)\s*[A-Za-z]{2,}',
    '[hidden until your 3rd lesson]', 'gi'),
    '[A-Za-z0-9._%+-]+\s+at\s+(gmail|yahoo|ymail|hotmail|outlook|live|icloud|aol|proton(mail)?)\s*(\.|\s+dot\s+)\s*[A-Za-z]{2,}(\s*(\.|\s+dot\s+)\s*[A-Za-z]{2,})?',
    '[hidden until your 3rd lesson]', 'gi'),
    -- phone numbers: international (+...), Nigerian (234 / 0, then 7-9, 0-1, eight digits), any 9+ digit run
    '(\+\s*\d[\d\s().-]{6,}\d)|(\m(234|0)[\s.-]*[789][\s.-]*[01]([\s.-]*\d){8}\M)|(\d{9,})',
    '[hidden until your 3rd lesson]', 'g'),
    -- @handles (not the @ in an address, which is already gone)
    '(^|[^A-Za-z0-9_])@[A-Za-z0-9_.]{2,}',
    '\1[hidden until your 3rd lesson]', 'g'),
    '(\[hidden until your 3rd lesson\])(\s*\[hidden until your 3rd lesson\])+', '\1', 'g')
$$;

create or replace function private.ac_pair_unmasked(p_coach uuid, p_student uuid)
returns boolean language sql stable security definer set search_path = public, extensions as $$
  select (select count(*) from lessons
           where coach_id = p_coach and student_id = p_student and kind = 'regular' and status = 'released') >= 3
$$;

create or replace function private.mask_contacts()
returns trigger language plpgsql security definer set search_path = public, extensions as $$
begin
  if not private.ac_pair_unmasked(new.coach_id, new.student_id) then
    new.body := private.mask_contacts_text(new.body);
  end if;
  return new;
end $$;
drop trigger if exists lesson_messages_mask on public.lesson_messages;
create trigger lesson_messages_mask before insert on public.lesson_messages
  for each row execute function private.mask_contacts();

-- Which side of a pair the caller is with someone, from their lessons: the
-- pair needs a lesson that got past the hold.
create or replace function private.ac_pair(p_other uuid)
returns table (coach_id uuid, student_id uuid)
language sql stable security definer set search_path = public, extensions as $$
  select distinct l.coach_id, l.student_id from lessons l
   where l.status <> 'held'
     and ((l.coach_id = auth.uid() and l.student_id = p_other) or (l.student_id = auth.uid() and l.coach_id = p_other))
   order by 1 limit 1
$$;

create or replace function public.academy_messages(p_other uuid, p_before bigint default null)
returns jsonb language plpgsql stable security definer set search_path = public, extensions as $$
declare
  pr record;
begin
  select * into pr from private.ac_pair(p_other);
  if pr.coach_id is null then
    perform private.ac_fail(404, 'no_lessons', 'You can message someone once you have a lesson together.');
  end if;
  return jsonb_build_object(
    'with', (select jsonb_build_object('id', p.id, 'username', p.username, 'display_name', p.display_name,
                                       'avatar_url', p.avatar_url) from profiles p where p.id = p_other),
    'masked', not private.ac_pair_unmasked(pr.coach_id, pr.student_id),
    'messages', coalesce((select jsonb_agg(jsonb_build_object('id', m.id, 'mine', m.sender = auth.uid(),
                                                              'body', m.body, 'at', m.created_at) order by m.id)
                            from (select * from lesson_messages
                                   where coach_id = pr.coach_id and student_id = pr.student_id
                                     and (p_before is null or id < p_before)
                                   order by id desc limit 100) m), '[]'::jsonb));
end $$;

create or replace function public.academy_message_send(p_other uuid, p_body text)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  pr record;
  m public.lesson_messages;
begin
  select * into pr from private.ac_pair(p_other);
  if pr.coach_id is null then
    perform private.ac_fail(404, 'no_lessons', 'You can message someone once you have a lesson together.');
  end if;
  if char_length(btrim(coalesce(p_body, ''))) not between 1 and 2000 then
    perform private.ac_fail(400, 'invalid_message', 'Write up to 2,000 characters.');
  end if;
  -- Spec §9: 60 messages an hour.
  if (select count(*) from lesson_messages where sender = auth.uid() and created_at > now() - interval '1 hour') >= 60 then
    perform private.ac_fail(429, 'slow_down', 'That''s a lot of messages for one hour. Wait a little.');
  end if;
  insert into lesson_messages (coach_id, student_id, sender, body)
  values (pr.coach_id, pr.student_id, auth.uid(), btrim(p_body)) returning * into m;
  return jsonb_build_object('id', m.id, 'mine', true, 'body', m.body, 'at', m.created_at);
end $$;

-- Everyone I can message, with the latest line of each thread.
create or replace function public.academy_threads()
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select coalesce(jsonb_agg(t order by t ->> 'last_at' desc nulls last), '[]'::jsonb) from (
    select jsonb_build_object(
      'with', (select jsonb_build_object('id', p.id, 'username', p.username, 'display_name', p.display_name,
                                         'avatar_url', p.avatar_url) from profiles p where p.id = x.other),
      'role', x.role,
      'last', (select left(m.body, 120) from lesson_messages m
                where m.coach_id = x.coach_id and m.student_id = x.student_id order by m.id desc limit 1),
      'last_at', (select max(m.created_at) from lesson_messages m
                   where m.coach_id = x.coach_id and m.student_id = x.student_id)) as t
      from (select distinct l.coach_id, l.student_id,
                   case when l.coach_id = auth.uid() then l.student_id else l.coach_id end as other,
                   case when l.coach_id = auth.uid() then 'coach' else 'student' end as role
              from lessons l
             where l.status <> 'held' and (l.coach_id = auth.uid() or l.student_id = auth.uid())) x
  ) s
$$;

-- -----------------------------------------------------------------------------
-- Reviews: the student, in the 14 days after the lesson
-- -----------------------------------------------------------------------------
create table if not exists public.lesson_reviews (
  lesson_id     uuid primary key references public.lessons(id) on delete cascade,
  coach_id      uuid not null references public.profiles(id) on delete cascade,
  rating        smallint not null check (rating between 1 and 5),
  text          text check (char_length(text) <= 500),
  created_at    timestamptz not null default now(),
  hidden_by     uuid,
  hidden_reason text
);
create index if not exists lesson_reviews_coach on public.lesson_reviews (coach_id, created_at desc);
alter table public.lesson_reviews enable row level security;
revoke all on public.lesson_reviews from public, anon, authenticated;

create or replace function public.academy_review(p_lesson uuid, p_rating int, p_text text default null)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  l public.lessons;
begin
  select * into l from lessons where id = p_lesson;
  if l.id is null or l.student_id is distinct from auth.uid() then
    perform private.ac_fail(404, 'not_found', 'No such lesson of yours.');
  end if;
  if l.status not in ('completed', 'released') or now() > upper(l.during) + interval '14 days' then
    perform private.ac_fail(409, 'review_closed', 'You can review a lesson you took, for 14 days after it.');
  end if;
  if p_rating is null or p_rating not between 1 and 5 or char_length(coalesce(p_text, '')) > 500 then
    perform private.ac_fail(400, 'invalid_review', 'One to five stars, and up to 500 characters.');
  end if;
  insert into lesson_reviews (lesson_id, coach_id, rating, text)
  values (l.id, l.coach_id, p_rating, nullif(btrim(p_text), ''))
  on conflict (lesson_id) do update set rating = excluded.rating, text = excluded.text, created_at = now()
   where lesson_reviews.hidden_by is null;
  return jsonb_build_object('lesson_id', l.id, 'rating', p_rating);
end $$;

-- Support hides a review that breaks the rules (abuse, contact details); it
-- stops counting towards the coach's score.
create or replace function public.academy_review_hide(p_lesson uuid, p_reason text)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  cty text;
begin
  select l.country into cty from lessons l where l.id = p_lesson;
  if not private.academy_is('support', cty) then
    perform private.ac_fail(403, 'staff_only', 'Only academy support can hide a review.');
  end if;
  if char_length(btrim(coalesce(p_reason, ''))) < 3 then
    perform private.ac_fail(400, 'reason_needed', 'Say why.');
  end if;
  update lesson_reviews set hidden_by = auth.uid(), hidden_reason = left(p_reason, 300) where lesson_id = p_lesson;
  if not found then
    perform private.ac_fail(404, 'not_found', 'No review on that lesson.');
  end if;
  perform private.ac_audit('review.hide', 'lesson', p_lesson::text, null, jsonb_build_object('reason', p_reason));
  return jsonb_build_object('hidden', true);
end $$;

-- The coach's figures with real reviews (replaces week 4's): reliability as
-- before, a Bayesian review average over visible reviews.
create or replace function private.ac_coach_stats(p_coach uuid)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  with recent as (
    select status from lessons
     where coach_id = p_coach and lower(during) > now() - interval '60 days' and lower(during) < now()
       and status not in ('held', 'cancelled_student')
  ), rv as (
    select avg(rating)::numeric as avg, count(*) as n from lesson_reviews where coach_id = p_coach and hidden_by is null
  )
  select jsonb_build_object(
    'median_gain', null, 'gain_students', 0,
    'reviews_avg', (select round(avg, 2) from rv), 'reviews_n', (select n from rv),
    'reliability', case when (select count(*) from recent) = 0 then 1.0
                        else round(1 - (select count(*) from recent where status in ('cancelled_coach', 'no_show_coach'))::numeric
                                       / (select count(*) from recent), 3) end,
    'lessons', (select count(*) from lessons where coach_id = p_coach and status = 'released'))
$$;

create or replace function public.academy_coach_reviews(p_username text)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select coalesce(jsonb_agg(jsonb_build_object('rating', r.rating, 'text', r.text, 'at', r.created_at,
                                               'kind', l.kind,
                                               'by', (select coalesce(nullif(split_part(p.display_name, ' ', 1), ''), p.username)
                                                        from profiles p where p.id = l.student_id))
                            order by r.created_at desc), '[]'::jsonb)
    from (select r.* from lesson_reviews r join profiles c on c.id = r.coach_id
           where c.username = lower(p_username) and r.hidden_by is null
           order by r.created_at desc limit 30) r
    join lessons l on l.id = r.lesson_id
$$;

-- -----------------------------------------------------------------------------
-- My lessons (replaces week 4's): one lesson as the room needs it
-- -----------------------------------------------------------------------------
create or replace function private.ac_lesson_json(l public.lessons)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select jsonb_build_object(
    'id', l.id, 'role', case when l.coach_id = auth.uid() then 'coach' else 'student' end,
    'with', (select jsonb_build_object('id', p.id, 'username', p.username, 'display_name', p.display_name,
                                       'avatar_url', p.avatar_url)
               from profiles p where p.id = case when l.coach_id = auth.uid() then l.student_id else l.coach_id end),
    'kind', l.kind, 'starts_at', lower(l.during), 'ends_at', upper(l.during), 'minutes', l.minutes,
    'price_minor', l.price_minor, 'currency', l.currency, 'status', l.status, 'hold_until', l.hold_until,
    -- The link shows from 15 minutes before the lesson (spec §3.6).
    'video_link', case when (now() >= lower(l.during) - interval '15 minutes' and l.status = 'booked')
                            or l.coach_id = auth.uid() then l.video_link end,
    'has_video_link', l.video_link is not null,
    'coach_notes', case when l.coach_id = auth.uid() then l.coach_notes end,
    'dispute_reason', l.dispute_reason, 'dispute_outcome', l.dispute_outcome,
    'can_cancel', l.status = 'booked' and lower(l.during) > now(),
    'cancel_refunds', l.coach_id = auth.uid() or lower(l.during) >= now() + interval '24 hours',
    'can_report', l.status in ('booked', 'completed') and now() between upper(l.during)
                  and upper(l.during) + interval '2 hours',
    'can_dispute', l.settled_at is null and now() <= upper(l.during) + interval '24 hours'
                   and ((l.student_id = auth.uid() and l.status in ('completed', 'no_show_student'))
                        or (l.coach_id = auth.uid() and l.status = 'no_show_coach')),
    'review', (select jsonb_build_object('rating', r.rating, 'text', r.text) from lesson_reviews r
                where r.lesson_id = l.id and (l.student_id = auth.uid() or r.hidden_by is null)),
    'can_review', l.student_id = auth.uid() and l.status in ('completed', 'released')
                  and now() <= upper(l.during) + interval '14 days',
    'homework_open', (select count(*) from homework h where h.lesson_id = l.id and h.done_at is null))
$$;

create or replace function public.academy_lessons()
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select coalesce(jsonb_agg(private.ac_lesson_json(l) order by lower(l.during) desc), '[]'::jsonb)
    from lessons l
   where (l.student_id = auth.uid() or l.coach_id = auth.uid())
     and not (l.status = 'held' and l.hold_until < now())
$$;

-- The room: the lesson, its board, its homework, and where to listen.
create or replace function public.academy_lesson_room(p_lesson uuid)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  l public.lessons;
begin
  select * into l from lessons where id = p_lesson;
  if l.id is null or auth.uid() is null or auth.uid() not in (l.coach_id, l.student_id)
     or (l.status = 'held' and l.hold_until < now()) then
    perform private.ac_fail(404, 'not_found', 'No such lesson.');
  end if;
  return jsonb_build_object(
    'lesson', private.ac_lesson_json(l),
    'board', (select jsonb_build_object('fen', b.fen, 'start_fen', b.start_fen, 'pgn', b.pgn,
                                        'orientation', b.orientation, 'rev', b.rev, 'updated_at', b.updated_at)
                from lesson_boards b where b.lesson_id = l.id),
    'topic', case when l.status = 'booked' then private.ac_lesson_topic(l.id) end,
    'homework', public.academy_homework(l.id),
    'server_now', now());
end $$;

-- -----------------------------------------------------------------------------
-- Goals (spec §3.5)
-- -----------------------------------------------------------------------------
create table if not exists public.goals (
  id          uuid primary key default gen_random_uuid(),
  profile_id  uuid not null references public.profiles(id) on delete cascade,
  metric      text not null check (metric in ('index', 'ocheso_rating', 'fide_rating', 'level', 'first_fide_rating')),
  pool        text check (pool in ('blitz', 'rapid', 'classical')),
  target      int not null,
  deadline    date not null,
  baseline    int not null,
  baseline_at timestamptz not null default now(),
  status      text not null default 'active' check (status in ('active', 'achieved', 'expired', 'dropped')),
  achieved_at timestamptz,
  created_at  timestamptz not null default now()
);
create index if not exists goals_active on public.goals (profile_id) where status = 'active';
alter table public.goals enable row level security;
drop policy if exists goals_own on public.goals;
create policy goals_own on public.goals for select to authenticated using (profile_id = auth.uid());
revoke all on public.goals from public, anon, authenticated;
grant select on public.goals to authenticated;

-- Where someone stands on a metric now; null when they have no figure yet.
create or replace function private.ac_goal_value(p_profile uuid, p_metric text, p_pool text)
returns int language sql stable security definer set search_path = public, extensions as $$
  select case p_metric
    when 'index' then (select value from ocheso_index where profile_id = p_profile)
    when 'level' then (select level::int from ocheso_index where profile_id = p_profile)
    when 'ocheso_rating' then (select round(rating)::int from ocheso_ratings
                                where profile_id = p_profile and pool = p_pool and games > 0)
    when 'fide_rating' then (select (ratings -> p_pool ->> 'r')::int from linked_ratings
                              where profile_id = p_profile and system = 'fide' and status = 'verified')
    when 'first_fide_rating' then (select case when exists (
                                      select 1 from linked_ratings, jsonb_each(ratings) r
                                       where profile_id = p_profile and system = 'fide' and status = 'verified'
                                         and (r.value ->> 'r') ~ '^[0-9]+$') then 1 else 0 end)
  end
$$;

create or replace function public.goal_progress(p_goal uuid)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select jsonb_build_object(
    'value', v.value,
    'percent', case when g.status = 'achieved' then 100
                    when v.value is null then 0
                    when g.target = g.baseline then 100
                    else greatest(0, least(100, round(100.0 * (v.value - g.baseline) / (g.target - g.baseline)))) end,
    'per_week', case when g.status <> 'active' or v.value is null or v.value >= g.target then 0
                     else ceil((g.target - v.value)::numeric
                               / greatest(1, (g.deadline - current_date)::numeric / 7)) end,
    'weeks_left', greatest(0, round((g.deadline - current_date)::numeric / 7, 1)))
    from goals g, lateral (select private.ac_goal_value(g.profile_id, g.metric, g.pool) as value) v
   where g.id = p_goal and (g.profile_id = auth.uid() or auth.uid() is null)
$$;

create or replace function private.ac_goal_json(g public.goals)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select to_jsonb(g) - 'profile_id' || jsonb_build_object('progress', public.goal_progress(g.id))
$$;

create or replace function public.academy_goals()
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select coalesce(jsonb_agg(private.ac_goal_json(g)
                            order by (g.status = 'active') desc, g.deadline, g.created_at desc), '[]'::jsonb)
    from (select * from goals where profile_id = auth.uid() and status <> 'dropped'
           order by created_at desc limit 30) g
$$;

create or replace function public.academy_goal_set(p_metric text, p_target int, p_deadline date, p_pool text default null)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me  uuid := auth.uid();
  now_v int;
  g   public.goals;
begin
  if not exists (select 1 from academy_members where profile_id = me) then
    perform private.ac_fail(403, 'not_member', 'Join the academy first.');
  end if;
  if (select count(*) from goals where profile_id = me and status = 'active') >= 3 then
    perform private.ac_fail(409, 'too_many_goals', 'Three goals at a time. Drop one to add another.');
  end if;
  if p_metric not in ('index', 'ocheso_rating', 'fide_rating', 'level', 'first_fide_rating') then
    perform private.ac_fail(400, 'invalid_goal', 'Choose what to aim for.');
  end if;
  if p_metric in ('ocheso_rating', 'fide_rating') and coalesce(p_pool, '') not in ('blitz', 'rapid', 'classical') then
    perform private.ac_fail(400, 'invalid_goal', 'Choose blitz, rapid or classical.');
  end if;
  if p_metric not in ('ocheso_rating', 'fide_rating') then
    p_pool := null;
  end if;
  if p_metric = 'first_fide_rating' then
    p_target := 1;
  end if;
  if p_deadline is null or p_deadline < current_date + 7 or p_deadline > current_date + 730 then
    perform private.ac_fail(400, 'invalid_deadline', 'Set a date between a week and two years from now.');
  end if;
  now_v := private.ac_goal_value(me, p_metric, p_pool);
  if p_metric = 'level' and (p_target is null or p_target not between 1 and 10) then
    perform private.ac_fail(400, 'invalid_goal', 'Levels run from 1 to 10.');
  end if;
  if p_metric in ('index', 'ocheso_rating', 'fide_rating') and (p_target is null or p_target not between 400 and 3000) then
    perform private.ac_fail(400, 'invalid_goal', 'Aim for a rating between 400 and 3000.');
  end if;
  if now_v is not null and now_v >= p_target then
    perform private.ac_fail(409, 'already_there', 'You''re already there. Aim higher.');
  end if;
  if p_metric = 'fide_rating' and now_v is null then
    perform private.ac_fail(409, 'no_fide_rating', 'Link a FIDE ID with a rating first, or aim for your first FIDE rating.');
  end if;
  insert into goals (profile_id, metric, pool, target, deadline, baseline)
  values (me, p_metric, p_pool, p_target, p_deadline, coalesce(now_v, case when p_metric = 'level' then 1 else 0 end))
  returning * into g;
  return private.ac_goal_json(g);
end $$;

create or replace function public.academy_goal_drop(p_goal uuid)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
begin
  update goals set status = 'dropped' where id = p_goal and profile_id = auth.uid() and status = 'active';
  if not found then
    perform private.ac_fail(404, 'not_found', 'No such active goal.');
  end if;
  return public.academy_goals();
end $$;

-- Tick off whatever a person has reached, now. Called as ratings change and
-- hourly from the tick; queues the "goal reached" email.
create or replace function private.ac_goals_check(p_profile uuid)
returns int language plpgsql security definer set search_path = public, extensions as $$
declare
  g public.goals;
  v int;
  n int := 0;
begin
  for g in select * from goals where profile_id = p_profile and status = 'active' for update skip locked loop
    v := private.ac_goal_value(g.profile_id, g.metric, g.pool);
    if v is not null and v >= g.target then
      update goals set status = 'achieved', achieved_at = now() where id = g.id;
      insert into private.mail_outbox (kind, to_user, data)
      values ('academy-goal', g.profile_id, jsonb_build_object('metric', g.metric, 'pool', g.pool, 'target', g.target,
                                                               'value', v, 'baseline', g.baseline,
                                                               'days', (current_date - g.created_at::date)));
      n := n + 1;
    end if;
  end loop;
  return n;
end $$;

create or replace function private.ac_goals_on_rating()
returns trigger language plpgsql security definer set search_path = public, extensions as $$
begin
  perform private.ac_goals_check(new.profile_id);
  return null;
end $$;
drop trigger if exists rating_history_goals on public.rating_history;
create trigger rating_history_goals after insert on public.rating_history
  for each row execute function private.ac_goals_on_rating();
drop trigger if exists ocheso_index_goals on public.ocheso_index;
create trigger ocheso_index_goals after insert or update on public.ocheso_index
  for each row execute function private.ac_goals_on_rating();
drop trigger if exists linked_ratings_goals on public.linked_ratings;
create trigger linked_ratings_goals after update of ratings, status on public.linked_ratings
  for each row execute function private.ac_goals_on_rating();

-- Hourly: anything reached that no trigger saw, and goals past their date.
create or replace function private.ac_tick_goals(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  achieved int := 0;
  expired int;
  p uuid;
begin
  for p in select distinct profile_id from goals where status = 'active' loop
    achieved := achieved + private.ac_goals_check(p);
  end loop;
  update goals set status = 'expired' where status = 'active' and deadline < current_date;
  get diagnostics expired = row_count;
  return jsonb_build_object('achieved', achieved, 'expired', expired);
end $$;

-- -----------------------------------------------------------------------------
-- Content: news, guides, Go Pro, pages; external events (spec §3.9)
-- -----------------------------------------------------------------------------
create table if not exists public.articles (
  id           uuid primary key default gen_random_uuid(),
  country      text check (country ~ '^[A-Z]{2}$'),
  kind         text not null check (kind in ('news', 'guide', 'gopro', 'page')),
  slug         text not null unique check (slug ~ '^[a-z0-9]+(-[a-z0-9]+)*$' and char_length(slug) <= 80),
  title        text not null check (char_length(title) between 3 and 120),
  summary      text not null check (char_length(summary) between 1 and 160),
  body_md      text not null default '' check (char_length(body_md) <= 20000),
  -- [{id, text, action?: {label, href}}]
  steps        jsonb not null default '[]',
  action       jsonb,
  cover_path   text,
  status       text not null default 'draft' check (status in ('draft', 'review', 'published', 'archived')),
  author_id    uuid references public.profiles(id) on delete set null,
  reviewer_id  uuid references public.profiles(id) on delete set null,
  published_at timestamptz,
  created_at   timestamptz not null default now(),
  updated_at   timestamptz not null default now()
);
create index if not exists articles_list on public.articles (kind, status, published_at desc);
drop trigger if exists articles_touch on public.articles;
create trigger articles_touch before update on public.articles
  for each row execute function public.touch_updated_at();
alter table public.articles enable row level security;
revoke all on public.articles from public, anon, authenticated;

create table if not exists public.guide_progress (
  profile_id uuid not null references public.profiles(id) on delete cascade,
  article_id uuid not null references public.articles(id) on delete cascade,
  steps_done text[] not null default '{}',
  updated_at timestamptz not null default now(),
  primary key (profile_id, article_id)
);
alter table public.guide_progress enable row level security;
revoke all on public.guide_progress from public, anon, authenticated;

create table if not exists public.external_events (
  id               uuid primary key default gen_random_uuid(),
  country          text not null check (country ~ '^[A-Z]{2}$'),
  name             text not null check (char_length(name) between 3 and 140),
  city             text check (char_length(city) <= 80),
  starts_on        date not null,
  ends_on          date not null,
  fide_rated       boolean not null default false,
  pool             text check (pool in ('blitz', 'rapid', 'classical')),
  organiser        text check (char_length(organiser) <= 120),
  url              text check (url ~ '^https://\S{4,}$' and char_length(url) <= 500),
  registration_url text check (registration_url ~ '^https://\S{4,}$' and char_length(url) <= 500),
  tournament_id    uuid references public.tournaments(id) on delete set null,
  source           text check (char_length(source) <= 200),
  status           text not null default 'draft' check (status in ('draft', 'published', 'cancelled')),
  created_by       uuid,
  created_at       timestamptz not null default now(),
  updated_at       timestamptz not null default now(),
  check (ends_on >= starts_on)
);
create index if not exists external_events_list on public.external_events (country, status, starts_on);
drop trigger if exists external_events_touch on public.external_events;
create trigger external_events_touch before update on public.external_events
  for each row execute function public.touch_updated_at();
alter table public.external_events enable row level security;
revoke all on public.external_events from public, anon, authenticated;

create or replace function private.ac_article_card(a public.articles)
returns jsonb language sql stable as $$
  select jsonb_build_object('id', a.id, 'kind', a.kind, 'slug', a.slug, 'title', a.title, 'summary', a.summary,
                            'country', a.country, 'cover_path', a.cover_path, 'published_at', a.published_at,
                            'steps_n', jsonb_array_length(a.steps))
$$;

-- Published articles of a kind, for a country (and those for everyone).
create or replace function public.academy_content(p_kind text default null, p_country text default null)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select coalesce(jsonb_agg(private.ac_article_card(a) order by a.published_at desc), '[]'::jsonb)
    from (select * from articles
           where status = 'published' and (p_kind is null or kind = p_kind)
             and (country is null or p_country is null or country = p_country)
           order by published_at desc limit 100) a
$$;

create or replace function public.academy_article(p_slug text)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select private.ac_article_card(a) || jsonb_build_object(
           'body_md', a.body_md, 'steps', a.steps, 'action', a.action, 'status', a.status,
           'steps_done', (select to_jsonb(g.steps_done) from guide_progress g
                           where g.profile_id = auth.uid() and g.article_id = a.id))
    from articles a
   where a.slug = lower(p_slug)
     and (a.status = 'published'
          or (a.status <> 'archived' and private.academy_is('editor', coalesce(a.country, 'NG'))))
$$;

create or replace function public.academy_guide_step(p_article uuid, p_step text, p_done boolean)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  a public.articles;
  done text[];
begin
  select * into a from articles where id = p_article and status = 'published';
  if a.id is null or auth.uid() is null then
    perform private.ac_fail(404, 'not_found', 'No such guide.');
  end if;
  if not exists (select 1 from jsonb_array_elements(a.steps) s where s ->> 'id' = p_step) then
    perform private.ac_fail(400, 'invalid_step', 'No such step.');
  end if;
  insert into guide_progress (profile_id, article_id, steps_done)
  values (auth.uid(), a.id, case when p_done then array[p_step] else '{}' end)
  on conflict (profile_id, article_id) do update
     set steps_done = case when p_done
                           then (select array_agg(distinct x) from unnest(guide_progress.steps_done || p_step) x)
                           else array_remove(guide_progress.steps_done, p_step) end,
         updated_at = now()
  returning steps_done into done;
  return jsonb_build_object('steps_done', to_jsonb(done));
end $$;

-- Editors: every article they may work on.
create or replace function public.academy_articles_admin(p_status text default null)
returns jsonb language plpgsql stable security definer set search_path = public, extensions as $$
begin
  if not exists (select 1 from academy_staff where user_id = auth.uid() and role in ('editor', 'admin')) then
    perform private.ac_fail(403, 'staff_only', 'Only academy editors can see this.');
  end if;
  return coalesce((select jsonb_agg(private.ac_article_card(a) || jsonb_build_object(
                     'status', a.status, 'updated_at', a.updated_at,
                     'author', (select username from profiles where id = a.author_id),
                     'reviewer', (select username from profiles where id = a.reviewer_id),
                     'mine', a.author_id = auth.uid())
                   order by a.updated_at desc)
                     from articles a
                    where (p_status is null or a.status = p_status)
                      and private.academy_is('editor', coalesce(a.country, 'NG'))), '[]'::jsonb);
end $$;

create or replace function private.ac_steps_ok(s jsonb)
returns boolean language sql immutable as $$
  select jsonb_typeof(s) = 'array' and jsonb_array_length(s) <= 12
     and not exists (select 1 from jsonb_array_elements(s) e
                      where coalesce(e ->> 'id', '') !~ '^[a-z0-9-]{1,30}$'
                         or char_length(coalesce(e ->> 'text', '')) not between 1 and 300
                         or (e ? 'action' and (char_length(coalesce(e -> 'action' ->> 'label', '')) not between 1 and 40
                                               or coalesce(e -> 'action' ->> 'href', '') !~ '^(/[^\s]*|https://\S+)$')))
     and (select count(distinct e ->> 'id') from jsonb_array_elements(s) e) = jsonb_array_length(s)
$$;

-- Create (no id) or change a draft. A published article goes back to draft
-- when it is changed, and needs a second look again.
create or replace function public.academy_article_save(p jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  a public.articles;
  cty text := nullif(p ->> 'country', '');
begin
  if not private.academy_is('editor', coalesce(cty, 'NG')) then
    perform private.ac_fail(403, 'staff_only', 'Only academy editors can write content.');
  end if;
  if coalesce(p ->> 'kind', '') not in ('news', 'guide', 'gopro', 'page')
     or coalesce(p ->> 'slug', '') !~ '^[a-z0-9]+(-[a-z0-9]+)*$' or char_length(p ->> 'slug') > 80
     or char_length(coalesce(p ->> 'title', '')) not between 3 and 120
     or char_length(coalesce(p ->> 'summary', '')) not between 1 and 160
     or char_length(coalesce(p ->> 'body_md', '')) > 20000
     or not private.ac_steps_ok(coalesce(p -> 'steps', '[]'::jsonb)) then
    perform private.ac_fail(400, 'invalid_article', 'Check the kind, slug, title (3–120), summary (up to 160) and steps.');
  end if;
  if p ? 'id' and p ->> 'id' is not null then
    select * into a from articles where id = (p ->> 'id')::uuid for update;
    if a.id is null or a.status = 'archived' then
      perform private.ac_fail(404, 'not_found', 'No such article.');
    end if;
    update articles set country = cty, kind = p ->> 'kind', slug = p ->> 'slug', title = p ->> 'title',
                        summary = p ->> 'summary', body_md = coalesce(p ->> 'body_md', ''),
                        steps = coalesce(p -> 'steps', '[]'::jsonb), action = p -> 'action',
                        status = case when status = 'published' then 'draft' else status end,
                        reviewer_id = null
     where id = a.id returning * into a;
  else
    insert into articles (country, kind, slug, title, summary, body_md, steps, action, author_id)
    values (cty, p ->> 'kind', p ->> 'slug', p ->> 'title', p ->> 'summary', coalesce(p ->> 'body_md', ''),
            coalesce(p -> 'steps', '[]'::jsonb), p -> 'action', auth.uid())
    returning * into a;
  end if;
  return public.academy_article(a.slug);
exception when unique_violation then
  perform private.ac_fail(409, 'slug_taken', 'Another article has that slug.');
end $$;

-- draft -> review (send for a second look); review -> published (someone
-- else, or an admin on their own, logged); review -> draft (send back);
-- published -> archived.
create or replace function public.academy_article_status(p_id uuid, p_to text, p_note text default null)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  a public.articles;
  self boolean;
begin
  select * into a from articles where id = p_id for update;
  if a.id is null or not private.academy_is('editor', coalesce(a.country, 'NG')) then
    perform private.ac_fail(404, 'not_found', 'No such article.');
  end if;
  self := coalesce(a.author_id = auth.uid(), false);
  if not ((a.status = 'draft' and p_to = 'review') or (a.status = 'review' and p_to in ('published', 'draft'))
          or (a.status = 'published' and p_to = 'archived') or (a.status = 'archived' and p_to = 'draft')) then
    perform private.ac_fail(409, 'bad_transition', 'An article can''t go from ' || a.status || ' to ' || p_to || '.');
  end if;
  if p_to = 'published' and self and not private.academy_is('admin', coalesce(a.country, 'NG')) then
    perform private.ac_fail(403, 'second_reviewer', 'Someone else has to publish what you wrote.');
  end if;
  update articles set status = p_to,
                      reviewer_id = case when p_to = 'published' then auth.uid() else reviewer_id end,
                      published_at = case when p_to = 'published' then coalesce(published_at, now()) else published_at end
   where id = a.id returning * into a;
  perform private.ac_audit('article.' || p_to, 'article', a.id::text, null,
                           jsonb_build_object('slug', a.slug, 'note', p_note, 'self_approved', p_to = 'published' and self));
  return public.academy_article(a.slug);
end $$;

create or replace function public.academy_events(p_country text default 'NG', p_past boolean default false)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select coalesce(jsonb_agg(to_jsonb(e) - 'created_by' - 'source'
                            || jsonb_build_object('tournament_slug', (select t.slug from tournaments t where t.id = e.tournament_id))
                            order by case when p_past then -extract(epoch from e.starts_on) else extract(epoch from e.starts_on) end),
                  '[]'::jsonb)
    from external_events e
   where e.country = p_country and e.status <> 'draft'
     and (case when p_past then e.ends_on < current_date else e.ends_on >= current_date end)
$$;

create or replace function public.academy_events_admin(p_country text default 'NG')
returns jsonb language plpgsql stable security definer set search_path = public, extensions as $$
begin
  if not private.academy_is('editor', p_country) then
    perform private.ac_fail(403, 'staff_only', 'Only academy editors can see this.');
  end if;
  return coalesce((select jsonb_agg(to_jsonb(e) order by e.starts_on desc)
                     from external_events e where e.country = p_country), '[]'::jsonb);
end $$;

create or replace function public.academy_event_save(p jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  e public.external_events;
  cty text := coalesce(p ->> 'country', 'NG');
begin
  if not private.academy_is('editor', cty) then
    perform private.ac_fail(403, 'staff_only', 'Only academy editors can list events.');
  end if;
  if coalesce(p ->> 'status', 'draft') not in ('draft', 'published', 'cancelled') then
    perform private.ac_fail(400, 'invalid_event', 'Draft, published or cancelled.');
  end if;
  begin
    if p ? 'id' and p ->> 'id' is not null then
      update external_events set country = cty, name = p ->> 'name', city = nullif(p ->> 'city', ''),
             starts_on = (p ->> 'starts_on')::date, ends_on = coalesce((p ->> 'ends_on')::date, (p ->> 'starts_on')::date),
             fide_rated = coalesce((p ->> 'fide_rated')::boolean, false), pool = nullif(p ->> 'pool', ''),
             organiser = nullif(p ->> 'organiser', ''), url = nullif(p ->> 'url', ''),
             registration_url = nullif(p ->> 'registration_url', ''), source = nullif(p ->> 'source', ''),
             status = coalesce(p ->> 'status', status)
       where id = (p ->> 'id')::uuid returning * into e;
      if e.id is null then
        perform private.ac_fail(404, 'not_found', 'No such event.');
      end if;
    else
      insert into external_events (country, name, city, starts_on, ends_on, fide_rated, pool, organiser, url,
                                   registration_url, source, status, created_by)
      values (cty, p ->> 'name', nullif(p ->> 'city', ''), (p ->> 'starts_on')::date,
              coalesce((p ->> 'ends_on')::date, (p ->> 'starts_on')::date), coalesce((p ->> 'fide_rated')::boolean, false),
              nullif(p ->> 'pool', ''), nullif(p ->> 'organiser', ''), nullif(p ->> 'url', ''),
              nullif(p ->> 'registration_url', ''), nullif(p ->> 'source', ''), coalesce(p ->> 'status', 'draft'), auth.uid())
      returning * into e;
    end if;
  exception when check_violation or not_null_violation or invalid_datetime_format or datetime_field_overflow
                 or invalid_text_representation then
    perform private.ac_fail(400, 'invalid_event', 'Check the name, the dates, and that links start with https://.');
  end;
  perform private.ac_audit('event.save', 'event', e.id::text, null, jsonb_build_object('name', e.name, 'status', e.status));
  return to_jsonb(e);
end $$;

-- -----------------------------------------------------------------------------
-- The Today bundle (spec §4.1 GET /me): next lesson, homework due, goals
-- -----------------------------------------------------------------------------
create or replace function public.academy_today()
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select jsonb_build_object(
    'next_lesson', (select private.ac_lesson_json(l) from lessons l
                     where (l.student_id = auth.uid() or l.coach_id = auth.uid()) and l.status = 'booked'
                       and upper(l.during) > now()
                     order by lower(l.during) limit 1),
    'homework_due', (select coalesce(jsonb_agg(private.ac_homework_json(h) order by h.due_at nulls last), '[]'::jsonb)
                       from (select * from homework where student_id = auth.uid() and done_at is null
                              order by due_at nulls last, created_at limit 3) h),
    'homework_open', (select count(*) from homework where student_id = auth.uid() and done_at is null),
    'to_check', (select count(*) from homework where coach_id = auth.uid() and done_at is not null and coach_check is null
                   and kind = 'position'),
    'goals', (select coalesce(jsonb_agg(private.ac_goal_json(g) order by g.deadline), '[]'::jsonb)
                from goals g where g.profile_id = auth.uid() and g.status = 'active'),
    'goal_reached', (select private.ac_goal_json(g) from goals g
                      where g.profile_id = auth.uid() and g.status = 'achieved' and g.achieved_at > now() - interval '7 days'
                      order by g.achieved_at desc limit 1),
    'to_review', (select coalesce(jsonb_agg(jsonb_build_object('id', l.id, 'with',
                                                               (select coalesce(display_name, username) from profiles
                                                                 where id = l.coach_id), 'starts_at', lower(l.during))), '[]'::jsonb)
                    from (select * from lessons l
                           where l.student_id = auth.uid() and l.status in ('completed', 'released')
                             and now() <= upper(l.during) + interval '14 days'
                             and not exists (select 1 from lesson_reviews r where r.lesson_id = l.id)
                           order by lower(l.during) desc limit 2) l))
  where auth.uid() is not null
$$;

-- -----------------------------------------------------------------------------
-- Who may call what (week 6)
-- -----------------------------------------------------------------------------
revoke all on function private.ac_fen_ok(text) from public, anon, authenticated;
revoke all on function private.ac_lesson_topic(uuid) from public, anon, authenticated;
revoke all on function private.ac_homework_json(public.homework) from public, anon, authenticated;
revoke all on function private.ac_homework_from_games() from public, anon, authenticated;
revoke all on function private.mask_contacts_text(text) from public, anon, authenticated;
revoke all on function private.ac_pair_unmasked(uuid, uuid) from public, anon, authenticated;
revoke all on function private.mask_contacts() from public, anon, authenticated;
revoke all on function private.ac_pair(uuid) from public, anon, authenticated;
revoke all on function private.ac_lesson_json(public.lessons) from public, anon, authenticated;
revoke all on function private.ac_goal_value(uuid, text, text) from public, anon, authenticated;
revoke all on function private.ac_goal_json(public.goals) from public, anon, authenticated;
revoke all on function private.ac_goals_check(uuid) from public, anon, authenticated;
revoke all on function private.ac_goals_on_rating() from public, anon, authenticated;
revoke all on function private.ac_tick_goals(jsonb) from public, anon, authenticated;
revoke all on function private.ac_article_card(public.articles) from public, anon, authenticated;
revoke all on function private.ac_steps_ok(jsonb) from public, anon, authenticated;

revoke all on function public.academy_board_set(uuid, text, text, text, text) from public, anon;
revoke all on function public.academy_homework_set(uuid, text, jsonb, timestamptz) from public, anon;
revoke all on function public.academy_homework(uuid) from public, anon;
revoke all on function public.academy_homework_submit(uuid, jsonb) from public, anon;
revoke all on function public.academy_homework_check(uuid, boolean, text) from public, anon;
revoke all on function public.academy_messages(uuid, bigint) from public, anon;
revoke all on function public.academy_message_send(uuid, text) from public, anon;
revoke all on function public.academy_threads() from public, anon;
revoke all on function public.academy_review(uuid, int, text) from public, anon;
revoke all on function public.academy_review_hide(uuid, text) from public, anon;
revoke all on function public.academy_lessons() from public, anon;
revoke all on function public.academy_lesson_room(uuid) from public, anon;
revoke all on function public.goal_progress(uuid) from public, anon;
revoke all on function public.academy_goals() from public, anon;
revoke all on function public.academy_goal_set(text, int, date, text) from public, anon;
revoke all on function public.academy_goal_drop(uuid) from public, anon;
revoke all on function public.academy_guide_step(uuid, text, boolean) from public, anon;
revoke all on function public.academy_articles_admin(text) from public, anon;
revoke all on function public.academy_article_save(jsonb) from public, anon;
revoke all on function public.academy_article_status(uuid, text, text) from public, anon;
revoke all on function public.academy_events_admin(text) from public, anon;
revoke all on function public.academy_event_save(jsonb) from public, anon;
revoke all on function public.academy_today() from public, anon;
grant execute on function public.academy_board_set(uuid, text, text, text, text) to authenticated;
grant execute on function public.academy_homework_set(uuid, text, jsonb, timestamptz) to authenticated;
grant execute on function public.academy_homework(uuid) to authenticated;
grant execute on function public.academy_homework_submit(uuid, jsonb) to authenticated;
grant execute on function public.academy_homework_check(uuid, boolean, text) to authenticated;
grant execute on function public.academy_messages(uuid, bigint) to authenticated;
grant execute on function public.academy_message_send(uuid, text) to authenticated;
grant execute on function public.academy_threads() to authenticated;
grant execute on function public.academy_review(uuid, int, text) to authenticated;
grant execute on function public.academy_review_hide(uuid, text) to authenticated;
grant execute on function public.academy_lessons() to authenticated;
grant execute on function public.academy_lesson_room(uuid) to authenticated;
grant execute on function public.goal_progress(uuid) to authenticated;
grant execute on function public.academy_goals() to authenticated;
grant execute on function public.academy_goal_set(text, int, date, text) to authenticated;
grant execute on function public.academy_goal_drop(uuid) to authenticated;
grant execute on function public.academy_guide_step(uuid, text, boolean) to authenticated;
grant execute on function public.academy_articles_admin(text) to authenticated;
grant execute on function public.academy_article_save(jsonb) to authenticated;
grant execute on function public.academy_article_status(uuid, text, text) to authenticated;
grant execute on function public.academy_events_admin(text) to authenticated;
grant execute on function public.academy_event_save(jsonb) to authenticated;
grant execute on function public.academy_today() to authenticated;
-- Content, events and reviews are public.
revoke all on function public.academy_content(text, text) from public;
revoke all on function public.academy_article(text) from public;
revoke all on function public.academy_events(text, boolean) from public;
revoke all on function public.academy_coach_reviews(text) from public;
grant execute on function public.academy_content(text, text) to anon, authenticated;
grant execute on function public.academy_article(text) to anon, authenticated;
grant execute on function public.academy_events(text, boolean) to anon, authenticated;
grant execute on function public.academy_coach_reviews(text) to anon, authenticated;

-- -----------------------------------------------------------------------------
-- The ten Nigeria guides (spec §8, week 6). Seeded for review, not published:
-- publishing needs a second staff member (§3.9), and the facts about the
-- Nigeria Chess Federation's process must be checked against what it does
-- today. A seed never overwrites an article an editor has touched.
-- -----------------------------------------------------------------------------
insert into public.articles (country, kind, slug, title, summary, body_md, steps, action, status) values
('NG', 'guide', 'get-your-fide-id', 'Get your FIDE ID',
 'Your FIDE ID is your number for life in rated chess. Here is how a Nigerian player gets one.',
 $md$A FIDE ID is the number FIDE, the world chess federation, gives every registered player. It stays the same for your whole chess life, over the board and online, and every rated result you ever play is filed under it.

You don't apply to FIDE yourself. Your national federation registers you, and in Nigeria that is the Nigeria Chess Federation (NCF). Most players are registered when they first enter a FIDE-rated tournament: the organiser sends your details to the federation, and the federation enters you in FIDE's database.

**Before you do anything, check you don't already have one.** Search your name on FIDE's ratings site. Players who once entered a rated event often have an ID they have forgotten. Look for the federation code NGR.

Once you have your ID, link it on Ocheso so it counts towards your Index.$md$,
 '[{"id":"search","text":"Search your name on ratings.fide.com to check you aren''t already registered","action":{"label":"Search FIDE","href":"https://ratings.fide.com/"}},
   {"id":"ncf","text":"Become a registered member of the Nigeria Chess Federation (see our guide)","action":{"label":"Read the guide","href":"/academy/guides/ncf-membership"}},
   {"id":"event","text":"Enter a FIDE-rated tournament: the organiser asks for your details and the federation registers you","action":{"label":"Find an event","href":"/academy/events"}},
   {"id":"link","text":"Link your FIDE ID on Ocheso","action":{"label":"Link ratings","href":"/academy/ratings"}}]',
 '{"label":"Link your FIDE ID","href":"/academy/ratings"}', 'review'),

('NG', 'guide', 'ncf-membership', 'Join the Nigeria Chess Federation',
 'Federation membership is what puts you in the system: rated events, your FIDE ID, national selection.',
 $md$The Nigeria Chess Federation (NCF) is Nigeria's member of FIDE. It registers Nigerian players with FIDE, sanctions rated tournaments and picks national teams.

Membership usually runs through your **state chess association**, which knows the current form, fee and timetable. Federation rules and fees change, so take them from the federation or your state association, not from a forum post.

What you will normally be asked for:

- your full legal name, exactly as it should appear on FIDE's list;
- your date of birth;
- a photo and contact details;
- the season's membership fee.

Keep the receipt. Organisers of rated events may ask whether you are a registered member.$md$,
 '[{"id":"state","text":"Find your state chess association and ask for the current registration form and fee"},
   {"id":"site","text":"Check the federation''s own website for national announcements","action":{"label":"Open the NCF site","href":"https://nigeriachessfederation.com/"}},
   {"id":"name","text":"Register with your legal name spelled exactly as you want it on the FIDE list"},
   {"id":"receipt","text":"Keep your receipt or membership number for tournament entries"}]',
 null, 'review'),

('NG', 'guide', 'first-rated-event', 'Play your first rated event',
 'What to expect at a FIDE-rated tournament in Nigeria, from entry to your first published rating.',
 $md$A FIDE-rated event is an ordinary tournament whose results are sent to FIDE. You don't need a rating to play one: unrated players are welcome, and this is how ratings begin.

**Before:** register early, bring your federation membership details, and confirm the time control. Classical, rapid and blitz each have their own rating.

**At the board:** you write your moves down in classical games, you shake hands, and you stop the clock only to call the arbiter. If something goes wrong, raise your hand and wait for the arbiter. Don't argue with your opponent.

**After:** the organiser reports the results. Your first rating appears on FIDE's list once you have enough rated results. Under the rules in force since March 2024, a new rating must be at least 1400, and results from up to 26 months can be pooled to reach it. Your games against unrated players don't count towards it, so a tournament with rated opponents helps.$md$,
 '[{"id":"find","text":"Choose a rated event near you","action":{"label":"See events","href":"/academy/events"}},
   {"id":"enter","text":"Enter early and confirm the time control"},
   {"id":"notation","text":"Practise writing your moves down: classical games need a scoresheet"},
   {"id":"play","text":"Play every round. Withdrawals can cost you results"},
   {"id":"check","text":"A month or two later, check your FIDE profile for the results"}]',
 '{"label":"Find a rated event","href":"/academy/events"}', 'review'),

('NG', 'guide', 'reading-your-fide-profile', 'Read your FIDE profile',
 'Standard, rapid, blitz, K-factor, games played: what every line on your FIDE profile means.',
 $md$Your FIDE profile on ratings.fide.com is public. Here is what it shows.

- **Standard, Rapid, Blitz:** three separate ratings. Standard is classical chess, the slowest and the one titles are based on.
- **Federation:** NGR for Nigeria.
- **B-Year:** your year of birth. Juniors are rated with a bigger swing.
- **Title:** CM, FM, IM, GM and the women's titles, if you have one.
- **Rating history:** one figure a month. Results are added when the list is published, so a tournament can take a month or two to show.
- **Games:** each rated game, with your opponent's rating and your change.

Your K-factor decides how far one game moves your rating: higher for new and junior players, lower once you are established. The exact values are in FIDE's rating regulations.

On Ocheso, a verified FIDE rating weighs most heavily in your Index.$md$,
 '[{"id":"open","text":"Open your profile on ratings.fide.com","action":{"label":"Open FIDE ratings","href":"https://ratings.fide.com/"}},
   {"id":"history","text":"Look at your rating history and the last event that counted"},
   {"id":"link","text":"Link it on Ocheso so it feeds your Index","action":{"label":"Link ratings","href":"/academy/ratings"}}]',
 null, 'review'),

(null, 'guide', 'ocheso-index-explained', 'The Ocheso Index, explained',
 'One number for your strength, from every rating you link, and how sure we are about it.',
 $md$Most players have several ratings: Chess.com, Lichess, FIDE, perhaps a national one. They don't agree, because each pool is different. The **Ocheso Index** turns them into one number on a single scale, so you can see where you stand and track your progress.

- **Sources:** each linked rating is mapped onto the same scale and weighted. A verified FIDE rating counts most, then classical and rapid ratings with plenty of games.
- **Confidence:** low, medium or high, from how many rated games stand behind the number and how recent they are.
- **Level:** the Index puts you on a ladder of levels, so lessons, homework and goals can be pitched at the right point.

The Index updates when your linked ratings refresh and when you play rated games on Ocheso. It is a guide, not a title. Only FIDE gives titles.$md$,
 '[{"id":"link","text":"Link at least one rating","action":{"label":"Link ratings","href":"/academy/ratings"}},
   {"id":"goal","text":"Set an Index goal with a date","action":{"label":"Set a goal","href":"/academy/goals"}}]',
 '{"label":"See your Index","href":"/academy/ratings"}', 'review'),

(null, 'guide', 'choosing-a-coach', 'Choose a coach',
 'Rating isn''t everything. How to pick a coach who will actually make you better.',
 $md$A strong player isn't always a good teacher. When you compare coaches, look at:

- **Student progress:** where it shows, the median Index gain of a coach's regular students is the best single sign.
- **Reviews:** read what students at your level say, not just the stars.
- **Reliability:** coaches who cancel or miss lessons rank lower.
- **Fit:** language, time zone, and whether they teach players at your level.

**Book a trial lesson first.** It costs less, and you will know in 30 minutes whether the coach listens, explains clearly and gives you something to work on.

Every lesson is paid through Ocheso and held until after it ends. If a lesson doesn't happen as booked, you can report it or raise a dispute.$md$,
 '[{"id":"browse","text":"Browse coaches at your level","action":{"label":"Find a coach","href":"/academy/coaches"}},
   {"id":"trial","text":"Book a trial lesson"},
   {"id":"decide","text":"After the trial, decide: book regular lessons or try another coach"}]',
 '{"label":"Find a coach","href":"/academy/coaches"}', 'review'),

(null, 'guide', 'preparing-for-a-lesson', 'Prepare for a lesson',
 'Ten minutes of preparation doubles what you get from an hour with a coach.',
 $md$Your coach can only work with what you bring. Before each lesson:

1. **Bring two or three of your own games**, ideally losses, with a note of where you felt lost.
2. **Do the homework**, or say honestly that you didn't. Both are useful.
3. **Test your video and audio** ten minutes early. The link appears in the lesson room 15 minutes before the start.
4. **Have a board or the lesson room open**, and something to write on.

After the lesson, write down the one idea you will try in your next games. That is what turns a lesson into rating points.$md$,
 '[{"id":"games","text":"Pick two or three of your recent games to show your coach"},
   {"id":"homework","text":"Finish or review your homework","action":{"label":"My lessons","href":"/academy/lessons"}},
   {"id":"tech","text":"Check your camera, microphone and connection"},
   {"id":"note","text":"After the lesson, write down one idea to try"}]',
 null, 'review'),

(null, 'guide', 'how-titles-work', 'How chess titles work',
 'CM, FM, IM, GM and the women''s titles: what each needs, and why rating alone isn''t enough.',
 $md$FIDE awards titles for life. The main ones, from the top:

- **Grandmaster (GM)** and **International Master (IM):** a peak rating (2500 for GM, 2400 for IM) **and** norms, which are outstanding results in tournaments that meet strict conditions on opponents and titles.
- **FIDE Master (FM)** and **Candidate Master (CM):** a rating threshold alone (2300 and 2200), or certain results at continental and world events.
- **Women's titles (WGM, WIM, WFM, WCM)** follow the same pattern at lower thresholds. Women may also earn any open title.

The thresholds refer to the standard (classical) rating. Some championships give titles directly. FIDE publishes the full Title Regulations in its handbook, and they are updated from time to time, so check there before you plan around a norm.

A title fee is paid through your federation when the title is confirmed.$md$,
 '[{"id":"rules","text":"Read FIDE''s Title Regulations in the handbook","action":{"label":"FIDE handbook","href":"https://handbook.fide.com/"}},
   {"id":"goal","text":"Set a FIDE rating goal on Ocheso","action":{"label":"Set a goal","href":"/academy/goals"}}]',
 null, 'review'),

('NG', 'guide', 'becoming-a-fide-arbiter', 'Become a FIDE arbiter',
 'Arbiters run rated chess. The route from a federation seminar to the FIDE Arbiter title.',
 $md$Every rated tournament needs arbiters. It is respected work, it pays at bigger events, and Nigeria needs more of it.

The usual route:

1. **National Arbiter:** your federation trains and licenses arbiters for national events. Ask the Nigeria Chess Federation or your state association about the next course.
2. **FIDE Arbiters' Seminar and exam:** FIDE's Arbiters' Commission runs seminars, many of them online, including ones organised for Nigeria. You need to pass the exam.
3. **Norms:** you then act as an arbiter at qualifying rated events and collect norms.
4. **The FA title:** with the exam, the norms and your federation's application, FIDE can award the FIDE Arbiter title. International Arbiter follows the same pattern at a higher level.

The exact requirements are in FIDE's Arbiter regulations, and FIDE's Arbiters' Commission lists upcoming seminars.$md$,
 '[{"id":"local","text":"Ask your state association about the next national arbiter course"},
   {"id":"laws","text":"Study the FIDE Laws of Chess, especially the competition rules","action":{"label":"FIDE handbook","href":"https://handbook.fide.com/"}},
   {"id":"seminar","text":"Find an upcoming FIDE Arbiters'' Seminar","action":{"label":"Arbiters'' Commission","href":"https://arbiters.fide.com/"}},
   {"id":"norms","text":"Work rated events to collect your norms"}]',
 null, 'review'),

('NG', 'guide', 'becoming-a-fide-trainer', 'Become a FIDE trainer',
 'From Developmental Instructor to FIDE Trainer: the certificates coaches can earn.',
 $md$FIDE's Trainers' Commission certifies coaches. The titles, from the first step up:

- **Developmental Instructor (DI)**
- **National Instructor (NI)**
- **FIDE Instructor (FI)**
- **FIDE Trainer (FT)**
- **FIDE Senior Trainer (FST)**

Each needs a seminar, an exam or assessment, and, for the higher ones, a playing strength and a record of students' results. A FIDE title of your own isn't required for the first levels.

On Ocheso, a trainer certificate shows on your coach page, but students choose by results: how much your students improve matters most in the ranking. The Trainers' Commission publishes seminars and the current requirements.$md$,
 '[{"id":"seminar","text":"Look for an upcoming FIDE trainers'' seminar","action":{"label":"FIDE Trainers'' Commission","href":"https://trainers.fide.com/"}},
   {"id":"coach","text":"Start coaching on Ocheso","action":{"label":"Coach Studio","href":"/academy/coach"}}]',
 '{"label":"Coach on Ocheso","href":"/academy/coach"}', 'review')
on conflict (slug) do nothing;

-- =============================================================================
-- Week 7: fair-play flags, the ratings desk, ID images deleted after 30 days
-- (spec §5 audit job, §7 Ratings, §9)
-- =============================================================================

-- -----------------------------------------------------------------------------
-- Fair play (spec §9): a drop of more than 150 Ocheso points within 14 days
-- raises a flag, once the rating has settled (RD under 150). Staff read it beside the history and clear it or act on it.
-- One open flag per person and pool; the table is reached only through the
-- functions below.
-- -----------------------------------------------------------------------------
create table if not exists public.rating_flags (
  id         uuid primary key default gen_random_uuid(),
  profile_id uuid not null references public.profiles(id) on delete cascade,
  kind       text not null check (kind in ('sudden_drop', 'manual')),
  pool       text check (pool in ('blitz', 'rapid', 'classical')),
  detail     jsonb not null default '{}'::jsonb,
  status     text not null default 'open' check (status in ('open', 'cleared', 'actioned')),
  note       text check (char_length(note) <= 500),
  raised_by  uuid references public.profiles(id) on delete set null,
  decided_by uuid references public.profiles(id) on delete set null,
  decided_at timestamptz,
  created_at timestamptz not null default now()
);
create unique index if not exists rating_flags_one_open
  on public.rating_flags (profile_id, kind, coalesce(pool, '')) where status = 'open';
create index if not exists rating_flags_status on public.rating_flags (status, created_at desc);
alter table public.rating_flags enable row level security;
revoke all on public.rating_flags from public, anon, authenticated;

create or replace function private.ac_flag_drops()
returns trigger language plpgsql security definer set search_path = public as $$
declare
  peak numeric;
  at_peak timestamptz;
begin
  select h.rating, h.at into peak, at_peak
    from rating_history h
   where h.profile_id = new.profile_id and h.pool = new.pool and h.at > now() - interval '14 days'
   order by h.rating desc, h.at desc limit 1;
  -- Only once the rating has settled (RD under 150): a new player's rating
  -- swings by 150 or more on a single result, and that is Glicko working.
  if peak is not null and peak - new.rating > 150 and new.rd < 150 then
    insert into rating_flags (profile_id, kind, pool, detail)
    values (new.profile_id, 'sudden_drop', new.pool,
            jsonb_build_object('peak', round(peak), 'peak_at', at_peak, 'now', round(new.rating),
                               'drop', round(peak - new.rating), 'rd', round(new.rd),
                               'games', (select games from ocheso_ratings
                                          where profile_id = new.profile_id and pool = new.pool)))
    on conflict do nothing;
  end if;
  return null;
end $$;
revoke all on function private.ac_flag_drops() from public, anon, authenticated;
drop trigger if exists rating_history_flag on public.rating_history;
create trigger rating_history_flag after insert on public.rating_history
  for each row execute function private.ac_flag_drops();

-- The ratings desk (spec §7): index table versions, the FIDE list, flags.
create or replace function public.academy_ratings_desk()
returns jsonb language plpgsql stable security definer set search_path = public, extensions as $$
declare
  ver int := private.index_version();
begin
  if not private.academy_is('admin') then
    perform private.ac_fail(403, 'staff_only', 'Only an academy admin can see the ratings desk.');
  end if;
  return jsonb_build_object(
    'index_version', ver,
    'tables', coalesce((select jsonb_agg(jsonb_build_object('version', t.version, 'rows', t.rows,
                                                           'valid_from', t.valid_from) order by t.version desc)
                          from (select version, count(*) as rows, min(valid_from) as valid_from
                                  from index_tables group by version) t), '[]'::jsonb),
    'rows', coalesce((select jsonb_agg(jsonb_build_object('system', system, 'pool', pool, 'a', a, 'b', b,
                                                         'weight', weight) order by system, pool)
                        from index_tables where version = ver), '[]'::jsonb),
    'indexed', (select count(*) from ocheso_index),
    'stale', (select count(*) from ocheso_index where table_version is distinct from ver),
    'members', (select count(*) from academy_members),
    'fide', (select jsonb_build_object('players', count(*),
                                       'from_list', count(*) filter (where source = 'list'),
                                       'from_lichess', count(*) filter (where source = 'lichess'),
                                       'list_month', max(list_month), 'updated_at', max(updated_at))
               from private.fide_players),
    'open_flags', (select count(*) from rating_flags where status = 'open'));
end $$;

create or replace function public.academy_rating_flags(p_status text default 'open')
returns jsonb language plpgsql stable security definer set search_path = public, extensions as $$
begin
  if not private.academy_is('admin') then
    perform private.ac_fail(403, 'staff_only', 'Only an academy admin can see rating flags.');
  end if;
  if p_status not in ('open', 'cleared', 'actioned') then
    perform private.ac_fail(400, 'invalid_status', 'That isn''t a flag status.');
  end if;
  return coalesce((select jsonb_agg(jsonb_build_object(
      'id', f.id, 'kind', f.kind, 'pool', f.pool, 'detail', f.detail, 'status', f.status, 'note', f.note,
      'created_at', f.created_at, 'decided_at', f.decided_at,
      'player', jsonb_build_object('id', p.id, 'username', p.username, 'display_name', p.display_name),
      'decided_by', (select username from profiles where id = f.decided_by),
      'history', (select coalesce(jsonb_agg(jsonb_build_object('rating', round(h.rating), 'at', h.at)
                                           order by h.at), '[]'::jsonb)
                    from (select rating, at from rating_history
                           where profile_id = f.profile_id and pool is not distinct from f.pool
                             and at > f.created_at - interval '21 days'
                           order by at desc limit 20) h))
      order by f.created_at desc)
    from rating_flags f join profiles p on p.id = f.profile_id
   where f.status = p_status), '[]'::jsonb);
end $$;

create or replace function public.academy_flag_decide(p_flag uuid, p_status text, p_note text default null)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  f public.rating_flags;
  done public.rating_flags;
begin
  if not private.academy_is('admin') then
    perform private.ac_fail(403, 'staff_only', 'Only an academy admin can decide rating flags.');
  end if;
  if p_status not in ('cleared', 'actioned') then
    perform private.ac_fail(400, 'invalid_status', 'A flag is cleared or actioned.');
  end if;
  if p_status = 'actioned' and coalesce(btrim(p_note), '') = '' then
    perform private.ac_fail(400, 'note_required', 'Say what was done.');
  end if;
  select * into f from rating_flags where id = p_flag for update;
  if not found then
    perform private.ac_fail(404, 'not_found', 'No such flag.');
  end if;
  if f.status <> 'open' then
    perform private.ac_fail(409, 'already_decided', 'That flag was already decided.');
  end if;
  update rating_flags set status = p_status, note = nullif(btrim(p_note), ''), decided_by = auth.uid(),
                          decided_at = now()
   where id = p_flag returning * into done;
  perform private.ac_audit('flag.' || p_status, 'rating_flag', p_flag::text, to_jsonb(f), to_jsonb(done));
  return to_jsonb(done);
end $$;

-- Raise a flag by hand (a report from an arbiter, a pattern seen elsewhere).
create or replace function public.academy_flag_raise(p_username text, p_pool text, p_note text)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  who uuid;
  made public.rating_flags;
begin
  if not private.academy_is('admin') then
    perform private.ac_fail(403, 'staff_only', 'Only an academy admin can raise rating flags.');
  end if;
  select id into who from profiles where username = lower(btrim(p_username));
  if who is null then
    perform private.ac_fail(404, 'not_found', 'Nobody is called that.');
  end if;
  if p_pool is not null and p_pool not in ('blitz', 'rapid', 'classical') then
    perform private.ac_fail(400, 'invalid_pool', 'That isn''t a pool.');
  end if;
  if coalesce(btrim(p_note), '') = '' then
    perform private.ac_fail(400, 'note_required', 'Say why.');
  end if;
  -- The reason it was raised stays in detail; note is the decision's.
  insert into rating_flags (profile_id, kind, pool, detail, raised_by)
  values (who, 'manual', p_pool, jsonb_build_object('reason', btrim(p_note)), auth.uid())
  on conflict do nothing
  returning * into made;
  if made.id is null then
    perform private.ac_fail(409, 'already_open', 'There is already an open flag for that.');
  end if;
  perform private.ac_audit('flag.raise', 'rating_flag', made.id::text, null, to_jsonb(made));
  return to_jsonb(made);
end $$;

-- Recompute the Index for members whose Index is missing or on an older
-- table, oldest first, a batch at a time (an admin presses again for more).
create or replace function public.academy_recompute_index(p_limit int default 200)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  ver  int := private.index_version();
  pid  uuid;
  n    int := 0;
  left_over int;
begin
  if not private.academy_is('admin') then
    perform private.ac_fail(403, 'staff_only', 'Only an academy admin can recompute the Index.');
  end if;
  for pid in
    select m.profile_id
      from academy_members m left join ocheso_index i on i.profile_id = m.profile_id
     where i.profile_id is null or i.table_version is distinct from ver
     order by i.computed_at nulls first
     limit greatest(1, least(coalesce(p_limit, 200), 1000))
  loop
    perform private.compute_index(pid);
    n := n + 1;
  end loop;
  select count(*) into left_over
    from academy_members m left join ocheso_index i on i.profile_id = m.profile_id
   where i.table_version is distinct from ver
     and (i.profile_id is not null
          or exists (select 1 from linked_ratings l where l.profile_id = m.profile_id and l.status = 'verified')
          or exists (select 1 from ocheso_ratings r where r.profile_id = m.profile_id and r.games > 0));
  perform private.ac_audit('index.recompute', 'index', ver::text, null,
                           jsonb_build_object('done', n, 'left', left_over));
  return jsonb_build_object('done', n, 'left', left_over, 'version', ver);
end $$;

-- -----------------------------------------------------------------------------
-- ID images are deleted 30 days after the decision (spec §9); the decision and
-- the reviewer stay. Supabase refuses deletes straight from storage.objects,
-- so the daily audit job asks the Storage API through pg_net, with a key the
-- founder keeps in Vault as 'academy_storage_key' and the project URL as
-- 'academy_storage_url'. Without them, nothing is deleted and the job reports
-- how many images are waiting.
-- -----------------------------------------------------------------------------
alter table public.coaches add column if not exists id_decided_at timestamptz;
alter table public.coaches add column if not exists id_purged_at timestamptz;
update public.coaches set id_decided_at = reviewed_at
 where id_decided_at is null and id_check in ('passed', 'failed') and reviewed_at is not null;

create or replace function private.ac_coach_id_decided()
returns trigger language plpgsql as $$
begin
  if new.id_check in ('passed', 'failed') and new.id_check is distinct from old.id_check then
    new.id_decided_at := now();
  elsif new.id_check = 'submitted' and new.id_check is distinct from old.id_check then
    new.id_decided_at := null;
    new.id_purged_at := null;
  end if;
  return new;
end $$;
revoke all on function private.ac_coach_id_decided() from public, anon, authenticated;
drop trigger if exists coaches_id_decided on public.coaches;
create trigger coaches_id_decided before update of id_check on public.coaches
  for each row execute function private.ac_coach_id_decided();

create table if not exists private.academy_purges (
  path       text not null,
  coach_id   uuid,
  request_id bigint,
  at         timestamptz not null default now()
);
revoke all on private.academy_purges from public, anon, authenticated;

create or replace function private.ac_secret(p_name text)
returns text language plpgsql stable security definer set search_path = public as $$
declare v text;
begin
  if to_regclass('vault.decrypted_secrets') is null then
    return null;
  end if;
  execute 'select decrypted_secret from vault.decrypted_secrets where name = $1 limit 1' into v using p_name;
  return nullif(btrim(v), '');
end $$;
revoke all on function private.ac_secret(text) from public, anon, authenticated;

create or replace function private.ac_tick_purge(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  key   text := private.ac_secret('academy_storage_key');
  base  text := private.ac_secret('academy_storage_url');
  c     record;
  req   bigint;
  sent  int := 0;
  due   int;
begin
  select (select count(*) from coaches
           where id_document_path is not null and id_decided_at < now() - interval '30 days')
       + (select count(*) from linked_ratings
           where id_proof_path is not null and id_decided_at < now() - interval '30 days') into due;
  if due = 0 then
    return jsonb_build_object('due', 0, 'sent', 0);
  end if;
  if key is null or base is null or base !~ '^https://\S+$' or not exists (select 1 from pg_proc p join pg_namespace n on n.oid = p.pronamespace
                                                                    where n.nspname = 'net' and p.proname = 'http_delete') then
    return jsonb_build_object('due', due, 'sent', 0, 'waiting', 'storage key not set in Vault');
  end if;
  for c in
    select id, id_document_path from coaches
     where id_document_path is not null and id_decided_at < now() - interval '30 days'
     order by id_decided_at limit 50
  loop
    req := net.http_delete(
      url := rtrim(base, '/') || '/storage/v1/object/academy-private/' || c.id_document_path,
      headers := jsonb_build_object('Authorization', 'Bearer ' || key, 'apikey', key));
    insert into private.academy_purges (path, coach_id, request_id) values (c.id_document_path, c.id, req);
    update coaches set id_document_path = null, id_purged_at = now() where id = c.id;
    sent := sent + 1;
  end loop;
  -- Players' FIDE identity proofs, on the same 30 days.
  for c in
    select id, id_proof_path as path from linked_ratings
     where id_proof_path is not null and id_decided_at < now() - interval '30 days'
     order by id_decided_at limit 50
  loop
    req := net.http_delete(
      url := rtrim(base, '/') || '/storage/v1/object/academy-private/' || c.path,
      headers := jsonb_build_object('Authorization', 'Bearer ' || key, 'apikey', key));
    insert into private.academy_purges (path, request_id) values (c.path, req);
    update linked_ratings set id_proof_path = null, id_purged_at = now() where id = c.id;
    sent := sent + 1;
  end loop;
  return jsonb_build_object('due', due, 'sent', sent,
    -- Deletes from earlier days that Storage refused: staff see them on the desk.
    'failed', (select count(*) from private.academy_purges p join net._http_response r on r.id = p.request_id
                where p.at > now() - interval '7 days' and r.status_code not between 200 and 299));
end $$;
revoke all on function private.ac_tick_purge(jsonb) from public, anon, authenticated;

-- -----------------------------------------------------------------------------
-- Staff by name, for the console: the list with usernames, and a grant by
-- username (academy_set_staff checks and audits it).
-- -----------------------------------------------------------------------------
create or replace function public.academy_staff_list()
returns jsonb language plpgsql stable security definer set search_path = public, extensions as $$
begin
  if not private.academy_is('admin') then
    perform private.ac_fail(403, 'staff_only', 'Only an academy admin can see the staff list.');
  end if;
  return coalesce((select jsonb_agg(jsonb_build_object(
      'id', s.id, 'user_id', s.user_id, 'role', s.role, 'country', s.country, 'granted_at', s.granted_at,
      'username', p.username, 'display_name', p.display_name,
      'granted_by', (select username from profiles where id = s.granted_by)) order by p.username, s.role)
    from academy_staff s join profiles p on p.id = s.user_id), '[]'::jsonb);
end $$;

create or replace function public.academy_set_staff_named(p_username text, p_role text, p_country text, p_on boolean)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare who uuid;
begin
  if not private.academy_is('admin') then
    perform private.ac_fail(403, 'staff_only', 'Only an academy admin can change staff.');
  end if;
  select id into who from profiles where username = lower(btrim(ltrim(p_username, '@'))) and kind = 'account';
  if who is null then
    perform private.ac_fail(404, 'no_such_account', 'Nobody is called that.');
  end if;
  perform public.academy_set_staff(who, p_role, p_country, p_on);
  return public.academy_staff_list();
end $$;
revoke all on function public.academy_staff_list() from public, anon;
revoke all on function public.academy_set_staff_named(text, text, text, boolean) from public, anon;
grant execute on function public.academy_staff_list() to authenticated;
grant execute on function public.academy_set_staff_named(text, text, text, boolean) to authenticated;

-- =============================================================================
-- Week 8: launch. Which Paystack mode moved each naira, and the §11 checklist
-- read from the database so nobody has to remember what's done.
-- =============================================================================

-- 'test' or 'live': Paystack's own `domain` for a payment (from verify), the
-- API's key mode for a payout. Null: before week 8, or paid by credit.
alter table public.payments add column if not exists mode text check (mode in ('test', 'live'));

-- What was bought: a lesson, or a Train bundle (db/train.sql, train_orders).
-- One payments table, so one settler, one webhook and one reconciliation.
alter table public.payments add column if not exists purpose text not null default 'lesson'
  check (purpose in ('lesson', 'bundle'));
-- Fapshi: MTN MoMo and Orange Money in Cameroon (Train bundles only), through
-- its checkout (fapshi) or a payment link made in its dashboard (fapshi_link).
alter table public.payments drop constraint if exists payments_provider_check;
alter table public.payments add constraint payments_provider_check
  check (provider in ('paystack', 'fapshi', 'fapshi_link', 'credit'));
alter table public.payments drop constraint if exists payments_outcome_check;
alter table public.payments add constraint payments_outcome_check
  check (outcome in ('booked', 'slot_lost_credited', 'bundle'));
alter table public.payouts  add column if not exists mode text check (mode in ('test', 'live'));

-- The launch checklist (spec §11) for one country, for admins. Each item:
-- {key, label, ok, detail, owner}. ok is null where only a person can say
-- (the VAT position). The API adds what only it knows (its keys and switches).
create or replace function public.academy_launch_check(p_country text default 'NG')
returns jsonb language plpgsql stable security definer set search_path = public, extensions as $$
declare
  c        public.academy_countries;
  items    jsonb := '[]'::jsonb;
  missing  text[];
  n        bigint;
  last_at  timestamptz;
  t        private.academy_tick_settings;
  pay_ref  text;
  out_ref  text;
begin
  if not private.academy_is('admin') then
    perform private.ac_fail(403, 'staff_only', 'Only an academy admin can see the launch checklist.');
  end if;
  select * into c from academy_countries where code = upper(p_country);
  if c.code is null then
    perform private.ac_fail(404, 'not_found', 'No such country.');
  end if;

  items := items || jsonb_build_object('key', 'provider', 'owner', 'founder', 'label', 'A payment provider for ' || c.name,
    'ok', c.provider is not null, 'detail', coalesce(c.provider, 'none set'));

  items := items || jsonb_build_object('key', 'vat', 'owner', 'founder', 'label', 'VAT on commission confirmed with an accountant',
    'ok', null, 'detail', trim_scale(round(c.vat_bps / 100.0, 2))::text || '% is set; only the accountant can say it is right');

  select array_agg(r) into missing from unnest(array['reviewer', 'support', 'finance', 'editor']) r
   where not exists (select 1 from academy_staff s where s.role = r and (s.country = c.code or s.country is null));
  items := items || jsonb_build_object('key', 'staff', 'owner', 'founder', 'label', 'Reviewer, support, finance and editor named',
    'ok', missing is null, 'detail', case when missing is null then 'all four held'
                                          else 'nobody holds: ' || array_to_string(missing, ', ') end);

  select count(*) into n from coaches k join academy_members m on m.profile_id = k.profile_id
   where k.status = 'listed' and m.country = c.code;
  items := items || jsonb_build_object('key', 'coaches', 'owner', 'founder', 'label', '30 coaches listed',
    'ok', n >= 30, 'detail', n || ' listed');

  select count(*) into n from articles where kind = 'guide' and status = 'published'
     and (country = c.code or country is null);
  items := items || jsonb_build_object('key', 'guides', 'owner', 'founder', 'label', '10 guides published',
    'ok', n >= 10, 'detail', n || ' published');

  select * into t from private.academy_tick_settings where id = 1;
  select max(at) into last_at from private.academy_kicks;
  items := items || jsonb_build_object('key', 'tick', 'owner', 'system', 'label', 'The academy tick runs',
    'ok', coalesce(t.enabled, false) and t.tick_url is not null and last_at > now() - interval '15 minutes',
    'detail', case when not coalesce(t.enabled, false) then 'switched off in private.academy_tick_settings'
                   when t.tick_url is null then 'no tick_url set'
                   when last_at is null then 'never kicked'
                   else 'last kicked ' || to_char(last_at at time zone c.timezone, 'DD Mon HH24:MI') end);

  items := items || jsonb_build_object('key', 'id_purge', 'owner', 'founder', 'label', 'ID images can be deleted (Vault secrets)',
    'ok', private.ac_secret('academy_storage_key') is not null and private.ac_secret('academy_storage_url') is not null,
    'detail', case when private.ac_secret('academy_storage_key') is null then 'academy_storage_key not in Vault'
                   when private.ac_secret('academy_storage_url') is null then 'academy_storage_url not in Vault'
                   else 'both set' end);

  select max(at) into last_at from private.academy_webhook_seen;
  items := items || jsonb_build_object('key', 'webhook', 'owner', 'founder', 'label', 'Paystack webhooks arrive',
    'ok', last_at is not null, 'detail', coalesce('last one ' || to_char(last_at at time zone c.timezone, 'DD Mon HH24:MI'),
                                                   'none received yet'));

  select p.reference into pay_ref from payments p join lessons l on l.id = p.lesson_id
   where p.mode = 'live' and p.status = 'success' and p.country = c.code and l.status = 'released'
   order by p.paid_at limit 1;
  items := items || jsonb_build_object('key', 'live_lesson', 'owner', 'founder', 'label', 'A real lesson paid and released',
    'ok', pay_ref is not null, 'detail', coalesce(pay_ref, 'no live payment has reached a released lesson'));

  select o.reference into out_ref from payouts o join payout_batches b on b.id = o.batch_id
   where o.mode = 'live' and o.status = 'success' and b.country = c.code order by o.settled_at limit 1;
  items := items || jsonb_build_object('key', 'live_payout', 'owner', 'founder', 'label', 'A real payout received',
    'ok', out_ref is not null, 'detail', coalesce(out_ref, 'no live payout has succeeded'));

  items := items || jsonb_build_object('key', 'switches', 'owner', 'founder', 'label', c.name || ' payments and payouts on',
    'ok', c.payments_on and c.payouts_on,
    'detail', 'payments ' || case when c.payments_on then 'on' else 'off' end
              || ', payouts ' || case when c.payouts_on then 'on' else 'off' end);

  return jsonb_build_object('country', c.code, 'terms_version', private.ac_terms_version(), 'items', items);
end $$;
revoke all on function public.academy_launch_check(text) from public, anon;
grant execute on function public.academy_launch_check(text) to authenticated;

-- -----------------------------------------------------------------------------
-- Who may call what (week 7)
-- -----------------------------------------------------------------------------
revoke all on function public.academy_ratings_desk() from public, anon;
revoke all on function public.academy_rating_flags(text) from public, anon;
revoke all on function public.academy_flag_decide(uuid, text, text) from public, anon;
revoke all on function public.academy_flag_raise(text, text, text) from public, anon;
revoke all on function public.academy_recompute_index(int) from public, anon;
grant execute on function public.academy_ratings_desk() to authenticated;
grant execute on function public.academy_rating_flags(text) to authenticated;
grant execute on function public.academy_flag_decide(uuid, text, text) to authenticated;
grant execute on function public.academy_flag_raise(text, text, text) to authenticated;
grant execute on function public.academy_recompute_index(int) to authenticated;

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
  if k is null or not k = any (array['ac-ping', 'ac-link-verify', 'ac-link-refresh', 'ac-fide-upsert',
                                     'ac-settle', 'ac-payment-failed', 'ac-webhook-seen',
                                     'ac-tick-holds', 'ac-tick-complete', 'ac-tick-release',
                                     'ac-refund-started', 'ac-refund-result', 'ac-payout-account', 'ac-payout-build',
                                     'ac-payout-claim', 'ac-payout-sent', 'ac-payout-result', 'ac-tick-reminders',
                                     'ac-tick-pending', 'ac-tick-open', 'ac-tick-audit', 'ac-tick-due',
                                     'ac-tick-goals', 'ac-tick-purge', 'ac-tick-links',
                                     'ac-paylink-due', 'ac-paylink-seen']) then
    raise exception 'that request is for something else' using errcode = '28000';
  end if;
  case k
    when 'ac-ping' then
      return jsonb_build_object('ok', true, 'kind', k, 'at', now());
    when 'ac-link-verify' then
      return private.ac_link_verify(body);
    when 'ac-link-refresh' then
      return private.ac_link_refresh(body);
    when 'ac-fide-upsert' then
      return private.ac_fide_upsert(body);
    when 'ac-settle' then
      return private.ac_settle_payment(body);
    when 'ac-payment-failed' then
      return private.ac_payment_failed(body);
    when 'ac-webhook-seen' then
      return private.ac_webhook_seen(body);
    when 'ac-tick-holds' then
      return private.ac_tick_holds(body);
    when 'ac-tick-complete' then
      return private.ac_tick_complete(body);
    when 'ac-tick-release' then
      return private.ac_tick_release(body);
    when 'ac-refund-started' then
      return private.ac_refund_started(body);
    when 'ac-refund-result' then
      return private.ac_refund_result(body);
    when 'ac-payout-account' then
      return private.ac_payout_account(body);
    when 'ac-payout-build' then
      return private.ac_payout_build(body);
    when 'ac-payout-claim' then
      return private.ac_payout_claim(body);
    when 'ac-payout-sent' then
      return private.ac_payout_sent(body);
    when 'ac-payout-result' then
      return private.ac_payout_result(body);
    when 'ac-tick-reminders' then
      return private.ac_tick_reminders(body);
    when 'ac-tick-pending' then
      return private.ac_tick_pending(body);
    when 'ac-tick-open' then
      return private.ac_tick_open(body);
    when 'ac-tick-audit' then
      return private.ac_tick_audit(body);
    when 'ac-tick-due' then
      return private.ac_tick_due(body);
    when 'ac-tick-purge' then
      return private.ac_tick_purge(body);
    when 'ac-tick-goals' then
      return private.ac_tick_goals(body);
    when 'ac-tick-links' then
      return private.ac_tick_links(body);
    -- Payment links for Train bundles (db/train.sql).
    when 'ac-paylink-due' then
      return private.train_paylink_due(body);
    when 'ac-paylink-seen' then
      return private.train_paylink_seen(body);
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
revoke all on function public.academy_set_commission(text, jsonb, int, text) from public, anon;
revoke all on function public.academy_set_staff(uuid, text, text, boolean) from public, anon;
revoke all on function public.academy_audit_log(int, bigint) from public, anon;
revoke all on function public.academy_waitlist_counts() from public, anon;
revoke all on function public.academy_call(text, text) from public;
revoke all on function public.academy_ratings() from public, anon;
revoke all on function public.academy_link_start(text, text) from public, anon;
revoke all on function public.academy_link_check(uuid) from public, anon;
revoke all on function public.academy_link_remove(uuid) from public, anon;
revoke all on function public.academy_link_queue(text) from public, anon;
revoke all on function public.academy_verify_link(uuid, boolean, text) from public, anon;
revoke all on function private.glicko2_f(float8, float8, float8, float8, float8, float8) from public, anon, authenticated;
revoke all on function private.glicko2_update(float8, float8, float8, float8, float8, float8, float8, float8) from public, anon, authenticated;
revoke all on function private.pool_of(int, int) from public, anon, authenticated;
revoke all on function private.level_of(int) from public, anon, authenticated;
revoke all on function private.index_version() from public, anon, authenticated;
revoke all on function private.compute_index(uuid) from public, anon, authenticated;
revoke all on function private.ac_rating_row(uuid, text) from public, anon, authenticated;
revoke all on function private.rate_academy(public.games) from public, anon, authenticated;
revoke all on function private.ac_name_words(text) from public, anon, authenticated;
revoke all on function private.ac_fide_matches(text, text) from public, anon, authenticated;
revoke all on function private.ac_proof_code() from public, anon, authenticated;
revoke all on function private.ac_title_progress(uuid) from public, anon, authenticated;
revoke all on function private.ac_link_verify(jsonb) from public, anon, authenticated;
revoke all on function private.ac_link_refresh(jsonb) from public, anon, authenticated;
revoke all on function private.ac_fide_upsert(jsonb) from public, anon, authenticated;

grant execute on function public.academy_join(int, int, text, text, text[], text, text) to authenticated;
grant execute on function public.academy_set_roles(boolean, boolean) to authenticated;
grant execute on function public.academy_me() to authenticated;
grant execute on function public.academy_profile(text) to anon, authenticated;
grant execute on function public.academy_set_country(text, jsonb, text) to authenticated;
grant execute on function public.academy_set_commission(text, jsonb, int, text) to authenticated;
grant execute on function public.academy_set_staff(uuid, text, text, boolean) to authenticated;
grant execute on function public.academy_audit_log(int, bigint) to authenticated;
grant execute on function public.academy_waitlist_counts() to authenticated;
grant execute on function public.academy_call(text, text) to anon, authenticated;
grant execute on function public.academy_ratings() to authenticated;
grant execute on function public.academy_link_start(text, text) to authenticated;
grant execute on function public.academy_link_check(uuid) to authenticated;
grant execute on function public.academy_link_remove(uuid) to authenticated;
grant execute on function public.academy_link_queue(text) to authenticated;
grant execute on function public.academy_verify_link(uuid, boolean, text) to authenticated;

-- The first admin can't be granted through academy_set_staff (nobody is an admin
-- yet). The founder adds them once, by hand, in the SQL editor:
--   insert into public.academy_staff (user_id, role) values ('<their profile id>', 'admin');

-- =============================================================================
-- Week 9 (audit, 2026-12-14): the gaps found before launch.
--   - the daily refresh of verified Lichess and Chess.com links (spec §5)
--   - players' FIDE identity proof (spec §3.4 step 3, decision 6)
--   - the emails nothing sent: cancellations, no-shows, disputes, a slot lost
--     after payment, coach and FIDE decisions, failed payouts
--   - support: lesson search, coach cancellation counts
--   - finance: our side of the reconciliation with Paystack
-- =============================================================================

-- ac-tick-links: verified Lichess and Chess.com links not read for 20 hours,
-- a few at a time (the API reads them one by one, spec §3.4). {limit}
create or replace function private.ac_tick_links(body jsonb)
returns jsonb language sql security definer set search_path = public, extensions as $$
  select jsonb_build_object('links', coalesce(jsonb_agg(jsonb_build_object(
           'id', l.id, 'system', l.system, 'external_id', l.external_id)), '[]'::jsonb))
    from (select id, system, external_id from linked_ratings
           where status = 'verified' and system in ('lichess', 'chesscom')
             and (fetched_at is null or fetched_at < now() - interval '20 hours')
           order by fetched_at nulls first
           limit least(greatest(coalesce((body ->> 'limit')::int, 8), 1), 50)) l
$$;
revoke all on function private.ac_tick_links(jsonb) from public, anon, authenticated;

-- A player sends the ID document for their FIDE claim. The file is already in
-- the private bucket under <their id>/id/ (uploaded with their own token).
create or replace function public.academy_link_id_proof(p_link uuid, p_path text)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me uuid := auth.uid();
  l  public.linked_ratings;
begin
  perform private.throttle('ac-link-proof:' || coalesce(me::text, ''), 10, 86400);
  select * into l from linked_ratings where id = p_link and profile_id = me for update;
  if l.id is null then
    perform private.ac_fail(404, 'not_found', 'No such linked rating.');
  end if;
  if l.system <> 'fide' or l.status <> 'claimed' then
    perform private.ac_fail(409, 'not_in_review', 'Only a FIDE ID waiting for review needs an ID document.');
  end if;
  if p_path is null or p_path !~ ('^' || me::text || '/id/[A-Za-z0-9._-]{1,120}$')
     or not private.ac_upload_exists(p_path) then
    perform private.ac_fail(400, 'invalid_upload', 'Upload the ID document again.');
  end if;
  update linked_ratings set id_proof_path = p_path, id_proof_at = now(), id_decided_at = null, id_purged_at = null
   where id = l.id returning * into l;
  return jsonb_build_object('id', l.id, 'status', l.status, 'id_proof_sent', true, 'id_proof_at', l.id_proof_at);
end $$;
revoke all on function public.academy_link_id_proof(uuid, text) from public, anon;
grant execute on function public.academy_link_id_proof(uuid, text) to authenticated;

-- -----------------------------------------------------------------------------
-- Emails (template names: core/mail.py, kind with '-' read as '_')
-- -----------------------------------------------------------------------------
create or replace function private.ac_name(p uuid)
returns text language sql stable security definer set search_path = public as $$
  select coalesce(display_name, username) from profiles where id = p
$$;
revoke all on function private.ac_name(uuid) from public, anon, authenticated;

create or replace function private.ac_tz(p uuid)
returns text language sql stable security definer set search_path = public as $$
  select timezone from academy_members where profile_id = p
$$;
revoke all on function private.ac_tz(uuid) from public, anon, authenticated;

-- Lessons: cancelled, a no-show reported, disputed, a dispute decided.
create or replace function private.ac_lesson_mail()
returns trigger language plpgsql security definer set search_path = public, extensions as $$
declare
  base jsonb := jsonb_build_object('starts_at', lower(new.during), 'minutes', new.minutes, 'kind', new.kind,
                                   'price_minor', new.price_minor, 'currency', new.currency, 'lesson', new.id);
  in_time boolean := new.cancelled_at is not null and lower(new.during) >= new.cancelled_at + interval '24 hours';
begin
  if new.status is distinct from old.status and old.status = 'booked' then
    if new.status = 'cancelled_coach' then
      insert into private.mail_outbox (kind, to_user, data) values
        ('academy-cancelled', new.student_id, base || jsonb_build_object('by', 'coach', 'role', 'student', 'refund', 'credit',
          'with', private.ac_name(new.coach_id), 'timezone', private.ac_tz(new.student_id))),
        ('academy-cancelled', new.coach_id, base || jsonb_build_object('by', 'coach', 'role', 'coach', 'refund', 'credit',
          'with', private.ac_name(new.student_id), 'timezone', private.ac_tz(new.coach_id)));
    elsif new.status = 'cancelled_student' then
      insert into private.mail_outbox (kind, to_user, data) values
        ('academy-cancelled', new.student_id, base || jsonb_build_object('by', 'student', 'role', 'student',
          'refund', case when in_time then 'credit' else 'none' end,
          'with', private.ac_name(new.coach_id), 'timezone', private.ac_tz(new.student_id))),
        ('academy-cancelled', new.coach_id, base || jsonb_build_object('by', 'student', 'role', 'coach',
          'refund', case when in_time then 'credit' else 'none' end,
          'with', private.ac_name(new.student_id), 'timezone', private.ac_tz(new.coach_id)));
    end if;
  end if;
  if new.status is distinct from old.status and new.status in ('no_show_coach', 'no_show_student') then
    -- To the side said not to have come: they have 24 hours to dispute it.
    insert into private.mail_outbox (kind, to_user, data)
    select 'academy-noshow', who, base || jsonb_build_object('role', case when who = new.coach_id then 'coach' else 'student' end,
             'with', private.ac_name(case when who = new.coach_id then new.student_id else new.coach_id end),
             'timezone', private.ac_tz(who))
      from (select case when new.status = 'no_show_coach' then new.coach_id else new.student_id end as who) w;
  end if;
  if new.status is distinct from old.status and new.status = 'disputed' then
    insert into private.mail_outbox (kind, to_user, data)
    select 'academy-dispute', who, base || jsonb_build_object('stage', 'raised',
             'role', case when who = new.coach_id then 'coach' else 'student' end,
             'with', private.ac_name(case when who = new.coach_id then new.student_id else new.coach_id end),
             'timezone', private.ac_tz(who))
      from unnest(array[new.coach_id, new.student_id]) who;
  end if;
  if new.dispute_outcome is not null and old.dispute_outcome is null then
    insert into private.mail_outbox (kind, to_user, data)
    select 'academy-dispute', who, base || jsonb_build_object('stage', 'decided', 'outcome', new.dispute_outcome,
             'role', case when who = new.coach_id then 'coach' else 'student' end,
             'with', private.ac_name(case when who = new.coach_id then new.student_id else new.coach_id end),
             'timezone', private.ac_tz(who))
      from unnest(array[new.coach_id, new.student_id]) who;
  end if;
  return null;
end $$;
revoke all on function private.ac_lesson_mail() from public, anon, authenticated;
drop trigger if exists lessons_mail on public.lessons;
create trigger lessons_mail after update of status, dispute_outcome on public.lessons
  for each row execute function private.ac_lesson_mail();

-- A payment that arrived after its slot was let go: the money is credit.
create or replace function private.ac_payment_mail()
returns trigger language plpgsql security definer set search_path = public, extensions as $$
begin
  if new.outcome = 'slot_lost_credited' and old.outcome is distinct from new.outcome then
    insert into private.mail_outbox (kind, to_user, data)
    values ('academy-slot-lost', new.payer_id, jsonb_build_object('amount_minor', new.charge_minor,
            'currency', new.currency, 'reference', new.reference));
  end if;
  return null;
end $$;
revoke all on function private.ac_payment_mail() from public, anon, authenticated;
drop trigger if exists payments_mail on public.payments;
create trigger payments_mail after update of outcome on public.payments
  for each row execute function private.ac_payment_mail();

-- Coach applications: each decision the coach has to hear about.
create or replace function private.ac_coach_mail()
returns trigger language plpgsql security definer set search_path = public, extensions as $$
declare
  ev text;
begin
  if new.status is distinct from old.status and new.status = 'listed'
     and not (old.status = 'paused' and old.paused_by = 'coach') then
    ev := 'listed';
  elsif new.status is distinct from old.status and new.status = 'paused' and new.paused_by is distinct from 'coach' then
    ev := 'paused';
  elsif new.status is distinct from old.status and new.status = 'removed' then
    ev := 'removed';
  elsif new.id_check = 'failed' and old.id_check is distinct from 'failed' then
    ev := 'id_failed';
  elsif new.sample_check = 'rejected' and old.sample_check is distinct from 'rejected' then
    ev := 'sample_failed';
  elsif new.status = 'sample_review' and old.status is distinct from 'sample_review' then
    ev := 'id_passed';
  end if;
  if ev is not null then
    insert into private.mail_outbox (kind, to_user, data)
    values ('academy-coach', new.profile_id, jsonb_build_object('event', ev, 'note', new.review_note,
            'sample_ok', new.sample_check = 'approved'));
  end if;
  return null;
end $$;
revoke all on function private.ac_coach_mail() from public, anon, authenticated;
drop trigger if exists coaches_mail on public.coaches;
create trigger coaches_mail after update of status, id_check, sample_check on public.coaches
  for each row execute function private.ac_coach_mail();

-- A FIDE claim decided by a reviewer.
create or replace function private.ac_link_mail()
returns trigger language plpgsql security definer set search_path = public, extensions as $$
begin
  if new.system = 'fide' and old.status = 'claimed' and new.status in ('verified', 'rejected') then
    insert into private.mail_outbox (kind, to_user, data)
    values ('academy-fide', new.profile_id, jsonb_build_object('ok', new.status = 'verified',
            'fide_id', new.external_id, 'note', new.note));
  end if;
  return null;
end $$;
revoke all on function private.ac_link_mail() from public, anon, authenticated;
drop trigger if exists linked_ratings_mail on public.linked_ratings;
create trigger linked_ratings_mail after update of status on public.linked_ratings
  for each row execute function private.ac_link_mail();

-- A payout the bank refused or reversed: the money is back in the balance.
create or replace function private.ac_payout_mail()
returns trigger language plpgsql security definer set search_path = public, extensions as $$
begin
  if new.status in ('failed', 'reversed') and old.status is distinct from new.status then
    insert into private.mail_outbox (kind, to_user, data)
    values ('academy-payout', new.coach_id, jsonb_build_object('amount_minor', new.amount_minor,
            'currency', new.currency, 'reference', new.reference, 'status', new.status, 'failure', new.failure));
  end if;
  return null;
end $$;
revoke all on function private.ac_payout_mail() from public, anon, authenticated;
drop trigger if exists payouts_mail on public.payouts;
create trigger payouts_mail after update of status on public.payouts
  for each row execute function private.ac_payout_mail();

-- -----------------------------------------------------------------------------
-- Support: find any lesson; coaches who cancel
-- -----------------------------------------------------------------------------
-- p_q: a username (coach or student), or a lesson id. p_status: one status.
create or replace function public.academy_lesson_search(p_q text default null, p_status text default null,
                                                        p_limit int default 50)
returns jsonb language plpgsql stable security definer set search_path = public, extensions as $$
declare
  q text := nullif(lower(btrim(coalesce(p_q, ''))), '');
begin
  if not exists (select 1 from academy_staff where user_id = auth.uid() and role in ('support', 'admin')) then
    perform private.ac_fail(403, 'staff_only', 'Only academy support can see this.');
  end if;
  q := ltrim(q, '@');
  return coalesce((select jsonb_agg(x order by (x ->> 'starts_at') desc) from (
    select jsonb_build_object(
      'id', l.id, 'status', l.status, 'kind', l.kind, 'starts_at', lower(l.during), 'minutes', l.minutes,
      'price_minor', l.price_minor, 'currency', l.currency, 'escrow_minor', private.ac_escrow(l.id, l.currency),
      'dispute_reason', l.dispute_reason, 'dispute_outcome', l.dispute_outcome, 'cancelled_at', l.cancelled_at,
      'coach', jsonb_build_object('id', c.id, 'username', c.username, 'display_name', c.display_name),
      'student', jsonb_build_object('id', s.id, 'username', s.username, 'display_name', s.display_name),
      'review', (select jsonb_build_object('rating', r.rating, 'text', r.text, 'hidden', r.hidden_by is not null,
                                           'hidden_reason', r.hidden_reason)
                   from lesson_reviews r where r.lesson_id = l.id),
      'coach_cancellations_30d', (select count(*) from lessons z where z.coach_id = l.coach_id
                                    and z.status = 'cancelled_coach' and z.cancelled_at > now() - interval '30 days')) as x
      from lessons l
      join profiles c on c.id = l.coach_id
      join profiles s on s.id = l.student_id
     where private.academy_is('support', l.country)
       and (p_status is null or l.status::text = p_status)
       and (q is null or l.id::text = q or lower(c.username) = q or lower(s.username) = q)
     order by lower(l.during) desc
     limit least(greatest(coalesce(p_limit, 50), 1), 200)) t), '[]'::jsonb);
end $$;
revoke all on function public.academy_lesson_search(text, text, int) from public, anon;
grant execute on function public.academy_lesson_search(text, text, int) to authenticated;

-- Coaches with cancellations or no-shows in the last 30 days, most first.
create or replace function public.academy_coach_cancellations()
returns jsonb language plpgsql stable security definer set search_path = public, extensions as $$
begin
  if not exists (select 1 from academy_staff where user_id = auth.uid() and role in ('support', 'admin')) then
    perform private.ac_fail(403, 'staff_only', 'Only academy support can see this.');
  end if;
  return coalesce((select jsonb_agg(x order by (x ->> 'cancelled')::int desc, (x ->> 'no_shows')::int desc) from (
    select jsonb_build_object('coach', jsonb_build_object('id', p.id, 'username', p.username,
                                                          'display_name', p.display_name),
             'status', co.status,
             'cancelled', count(*) filter (where l.status = 'cancelled_coach'),
             'no_shows', count(*) filter (where l.status = 'no_show_coach')) as x
      from lessons l
      join coaches co on co.profile_id = l.coach_id
      join profiles p on p.id = l.coach_id
     where private.academy_is('support', l.country)
       and ((l.status = 'cancelled_coach' and l.cancelled_at > now() - interval '30 days')
            or (l.status = 'no_show_coach' and upper(l.during) > now() - interval '30 days'))
     group by p.id, p.username, p.display_name, co.status) t), '[]'::jsonb);
end $$;
revoke all on function public.academy_coach_cancellations() from public, anon;
grant execute on function public.academy_coach_cancellations() to authenticated;

-- -----------------------------------------------------------------------------
-- Finance: our side of the reconciliation (spec §7). The API lists Paystack's
-- successful transactions and transfers for the same days and compares.
-- -----------------------------------------------------------------------------
create or replace function public.academy_reconcile_rows(p_country text, p_from date, p_to date)
returns jsonb language plpgsql stable security definer set search_path = public, extensions as $$
begin
  if not private.academy_is('finance', p_country) then
    perform private.ac_fail(403, 'staff_only', 'Only academy finance can see this.');
  end if;
  if p_to < p_from or p_to - p_from > 31 then
    perform private.ac_fail(400, 'invalid_range', 'Choose up to 31 days.');
  end if;
  return jsonb_build_object(
    'payments', coalesce((select jsonb_agg(jsonb_build_object('reference', p.reference, 'status', p.status,
                   'charge_minor', p.charge_minor, 'currency', p.currency, 'fee_minor', p.provider_fee_minor,
                   'paid_at', p.paid_at, 'mode', p.mode) order by p.paid_at)
                 from payments p
                where p.provider = 'paystack' and p.country = p_country and p.charge_minor > 0
                  and coalesce(p.paid_at, p.created_at) >= p_from
                  and coalesce(p.paid_at, p.created_at) < p_to + 1), '[]'::jsonb),
    'payouts', coalesce((select jsonb_agg(jsonb_build_object('reference', o.reference, 'status', o.status,
                   'amount_minor', o.amount_minor, 'currency', o.currency, 'fee_minor', o.fee_minor,
                   'created_at', o.created_at) order by o.created_at)
                 from payouts o join academy_members m on m.profile_id = o.coach_id
                where m.country = p_country and o.status <> 'cancelled'
                  and o.created_at >= p_from and o.created_at < p_to + 1), '[]'::jsonb));
end $$;
revoke all on function public.academy_reconcile_rows(text, date, date) from public, anon;
grant execute on function public.academy_reconcile_rows(text, date, date) to authenticated;
