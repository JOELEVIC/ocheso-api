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
                 'verified_at', l.verified_at, 'note', l.note) order by l.system)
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
  if p_ok and exists (select 1 from linked_ratings where system = l.system and lower(external_id) = lower(l.external_id)
                        and status = 'verified' and id <> l.id) then
    perform private.ac_fail(409, 'already_linked', 'Another account has already proved this one.');
  end if;
  update linked_ratings
     set status = case when p_ok then 'verified' else 'rejected' end,
         verified_at = case when p_ok then now() end, verified_by = auth.uid(), note = p_note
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
--   {link, ratings, title}
create or replace function private.ac_link_refresh(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  l public.linked_ratings;
begin
  update linked_ratings
     set ratings = coalesce(body -> 'ratings', ratings), title = nullif(body ->> 'title', ''), fetched_at = now()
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
  if k is null or not k = any (array['ac-ping', 'ac-link-verify', 'ac-link-refresh', 'ac-fide-upsert']) then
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
