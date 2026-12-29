-- =============================================================================
-- Train's rooms: levels you open by playing, bundles that open the rest
-- =============================================================================
-- Applied by hand after academy.sql (db/apply.sh), idempotent. Needs academy.sql
-- for its staff roles (private.academy_is), its audit log (private.ac_audit) and
-- its way of refusing (private.ac_fail: SQLSTATE OA + status, code as the HINT).
--
--   train_items     the positions (db/train_content.sql and db/train_blind.sql, generated)
--   train_rooms     the seven rooms
--   train_bundles   what can be sold or given: a named set of rooms
--   train_grants    who holds a bundle, until when, and who gave it
--   train_codes     referral codes: what each gives, and to how many
--   train_code_uses who used which
--   train_shops     where bundles are sold, in which currency, and whether now
--   train_prices    what a bundle costs there, for 30 days or a year
--   train_orders    what each bundle payment (public.payments) bought
--   train_runs      every finished level, graded here
--   train_plans     the three rooms chosen for someone's day
--   train_recalls   each day's best at the memory test (pieces put back)
--
-- Two locks, checked in this order by private.train_gate():
--   1. the bundle: levels above train_free_levels() need an active grant for
--      a bundle holding that room;
--   2. playing: a level opens when the one before it is passed. A grant with
--      open_all skips this lock (for trying things out, or a coach's pupil).
--
-- Nobody but these functions reads or writes the tables. Practice is never
-- rated: nothing here touches a rating or the Ocheso Index.
-- =============================================================================

create or replace function private.train_free_levels() returns int language sql immutable as $$ select 3 $$;
create or replace function private.train_per_level()   returns int language sql immutable as $$ select 6 $$;
create or replace function private.train_pass()        returns int language sql immutable as $$ select 4 $$;

create table if not exists public.train_rooms (
  key       text primary key check (key ~ '^[a-z]{3,16}$'),
  name      text not null,
  position  int not null
);
insert into public.train_rooms (key, name, position) values
  ('shots', 'Shots', 1), ('mates', 'Mates', 2), ('safe', 'Safe or Slip', 3), ('replay', 'Spot the Slip', 4),
  ('holds', 'Hold On', 5), ('endings', 'Endings', 6), ('blind', 'Blind Board', 7)
on conflict (key) do update set name = excluded.name, position = excluded.position;
-- How long each room is. Blind Board climbs further: from four pieces held in
-- mind to a whole game with no board (tools/build_blind_board.py, LEVELS).
alter table public.train_rooms add column if not exists levels int not null default 10;
alter table public.train_rooms drop constraint if exists train_rooms_levels_check;
alter table public.train_rooms add constraint train_rooms_levels_check check (levels between 1 and 40);
update public.train_rooms set levels = 30 where key = 'blind' and levels <> 30;
create or replace function private.train_levels(p_room text)
returns int language sql stable security definer set search_path = public, extensions as $$
  select levels from train_rooms where key = p_room
$$;

create table if not exists public.train_bundles (
  key       text primary key check (key ~ '^[a-z][a-z-]{2,30}$'),
  name      text not null,
  line      text not null,
  rooms     text[] not null check (cardinality(rooms) > 0),
  position  int not null,
  active    boolean not null default true
);
insert into public.train_bundles (key, name, line, rooms, position) values
  ('attack',  'Attack',     'See the winning shot and finish the game.',          '{shots,mates}', 1),
  ('defence', 'Defence',    'Stop giving points away.',                            '{safe,replay,holds}', 2),
  ('depth',   'Depth',      'Convert endings and see further ahead.',              '{endings,blind}', 3),
  ('all',     'Everything', 'All seven exercises, every level.',
   '{shots,mates,safe,replay,holds,endings,blind}', 4)
on conflict (key) do update set name = excluded.name, line = excluded.line, rooms = excluded.rooms,
                                position = excluded.position;

create table if not exists public.train_items (
  id       text primary key,
  room     text not null references public.train_rooms(key),
  level    int not null,
  pos      int not null check (pos between 1 and 6),
  payload  jsonb not null,
  -- The answer, move by move (UCI), or for `replay` the index of the slip.
  key      text[] not null,
  unique (room, level, pos)
);
alter table public.train_items drop constraint if exists train_items_level_check;
alter table public.train_items add constraint train_items_level_check check (level between 1 and 40);

create table if not exists public.train_grants (
  id          uuid primary key default gen_random_uuid(),
  user_id     uuid not null references public.profiles(id) on delete cascade,
  bundle      text not null references public.train_bundles(key),
  starts_at   timestamptz not null default now(),
  ends_at     timestamptz,                    -- null: until someone takes it back
  open_all    boolean not null default false,
  source      text not null default 'staff' check (source in ('staff', 'purchase')),
  note        text check (char_length(note) <= 300),
  granted_by  uuid references public.profiles(id) on delete set null,
  created_at  timestamptz not null default now(),
  revoked_at  timestamptz,
  revoked_by  uuid references public.profiles(id) on delete set null,
  check (ends_at is null or ends_at > starts_at)
);
create index if not exists train_grants_user on public.train_grants (user_id) where revoked_at is null;

-- Referral codes. Staff write them in /train/admin and choose what they give:
-- a bundle, a lower price, or both, for so many days from the day it is used.
-- A grant that came from one names it (its source stays 'staff').
create table if not exists public.train_codes (
  code        text primary key check (code ~ '^[A-Z0-9][A-Z0-9_-]{2,23}$'),
  note        text check (char_length(note) <= 300),
  bundle      text references public.train_bundles(key),
  open_all    boolean not null default false,
  off         int not null default 0 check (off between 0 and 90),   -- percent off every bundle
  days        int check (days between 1 and 3650),                   -- null: no end
  new_only    boolean not null default false,                        -- accounts made in the last week
  max_uses    int check (max_uses between 1 and 1000000),
  closes_at   timestamptz,                                           -- nobody can use it after this
  active      boolean not null default true,
  used        int not null default 0,                                -- stays when an account is deleted
  created_by  uuid references public.profiles(id) on delete set null,
  created_at  timestamptz not null default now(),
  check (bundle is not null or off > 0)
);
create table if not exists public.train_code_uses (
  code       text not null references public.train_codes(code),
  user_id    uuid not null references public.profiles(id) on delete cascade,
  off        int not null default 0,             -- as it was that day: a later change is for later people
  off_until  timestamptz,                        -- null: no end
  at         timestamptz not null default now(),
  primary key (code, user_id)
);
create index if not exists train_code_uses_user on public.train_code_uses (user_id);
alter table public.train_grants add column if not exists code text references public.train_codes(code);
-- A bought pass whose time went into a wider one (private.train_moves): which,
-- and how many days it became there. It is closed from that moment.
alter table public.train_grants add column if not exists moved_to uuid references public.train_grants(id);
alter table public.train_grants add column if not exists moved_days int;
-- Its two emails: a few days before the end, and once it has ended.
alter table public.train_grants add column if not exists told_soon_at timestamptz;
alter table public.train_grants add column if not exists told_end_at timestamptz;
create index if not exists train_grants_moved on public.train_grants (moved_to) where moved_to is not null;
create index if not exists train_grants_ends on public.train_grants (ends_at) where revoked_at is null;

-- Prices (decided 25 Dec 2026). '*' is everywhere without a row of its own:
-- the price is shown there, but nothing can be bought until that country has a
-- payment provider. on_sale is the founder's switch (/train/admin), so
-- applying this file again never touches it.
create table if not exists public.train_shops (
  country   text primary key check (country ~ '^([A-Z]{2}|\*)$'),
  currency  text not null check (currency ~ '^[A-Z]{3}$'),
  on_sale   boolean not null default false,
  check (country <> '*' or not on_sale)
);
insert into public.train_shops (country, currency) values ('NG', 'NGN'), ('*', 'USD') on conflict do nothing;
-- Who takes the money there. None: the prices are only shown.
alter table public.train_shops add column if not exists provider text check (provider in ('paystack', 'fapshi'));
-- Off: people there see the default shop's prices instead of their own.
alter table public.train_shops add column if not exists shown boolean not null default true;
-- The shop for every country without one of its own. Exactly one.
alter table public.train_shops add column if not exists is_default boolean not null default false;
create unique index if not exists train_shops_default on public.train_shops (is_default) where is_default;
update public.train_shops set provider = 'paystack' where country = 'NG' and provider is null;
insert into public.train_shops (country, currency, provider) values ('CM', 'XAF', 'fapshi') on conflict do nothing;
-- Until Nigeria opens, CFA is the default. The console can change it.
update public.train_shops set is_default = true
 where country = 'CM' and not exists (select 1 from public.train_shops where is_default);

create table if not exists public.train_prices (
  country       text not null references public.train_shops(country),
  bundle        text not null references public.train_bundles(key),
  days          int not null check (days in (30, 365)),
  -- In hundredths, whatever the currency: 100000 is 1,000 FCFA. One rule for
  -- naira, dollars and francs; Fapshi's client turns it into whole francs.
  amount_minor  bigint not null check (amount_minor > 0),
  primary key (country, bundle, days)
);
-- Starting prices only. The console changes them, so applying this file again
-- never puts them back (nor a price the console removed).
insert into public.train_prices (country, bundle, days, amount_minor)
select v.* from (values
  ('NG', 'attack', 30, 150000), ('NG', 'defence', 30, 150000), ('NG', 'depth', 30, 150000),
  ('NG', 'all', 30, 250000), ('NG', 'all', 365, 2000000),
  ('*', 'attack', 30, 500), ('*', 'defence', 30, 500), ('*', 'depth', 30, 500),
  ('*', 'all', 30, 1000), ('*', 'all', 365, 7200),
  ('CM', 'attack', 30, 100000), ('CM', 'defence', 30, 100000), ('CM', 'depth', 30, 100000),
  ('CM', 'all', 30, 200000), ('CM', 'all', 365, 1500000)) v(country, bundle, days, amount_minor)
 where not exists (select 1 from public.train_prices p where p.country = v.country);

create table if not exists public.train_orders (
  payment_id  uuid primary key references public.payments(id),
  user_id     uuid not null references public.profiles(id),
  bundle      text not null references public.train_bundles(key),
  days        int not null check (days in (30, 365)),
  grant_id    uuid references public.train_grants(id),
  created_at  timestamptz not null default now()
);
create index if not exists train_orders_user on public.train_orders (user_id, created_at desc);
create index if not exists train_orders_grant on public.train_orders (grant_id);

-- Payment links made in Fapshi's dashboard, instead of its checkout. A link
-- knows nothing of our orders, so each order gets a code of six consonants,
-- which the payer types as their name: Fapshi shows it beside the payment.
-- pay_by is the founder's switch; both ways of paying stay set up.
alter table public.train_shops add column if not exists pay_by text not null default 'checkout' check (pay_by in ('checkout', 'link'));
alter table public.train_orders add column if not exists code text check (code ~ '^[B-DF-HJ-NP-TV-XZ]{6}$');
alter table public.train_orders add column if not exists link_id text;
create unique index if not exists train_orders_code on public.train_orders (code);
-- Every link ever used. An old one is still read while someone may be paying on it.
create table if not exists public.train_pay_pages (
  link_id      text primary key check (link_id ~ '^[0-9]{6,12}$'),
  country      text not null references public.train_shops(country),
  title        text,
  fixed_minor  bigint,                        -- null: the payer chooses
  checked_at   timestamptz,                   -- last asked
  read_at      timestamptz,                   -- last understood
  problem      text                           -- why the last look failed
);
-- One link for each price: Fapshi's links have a set amount.
create table if not exists public.train_pay_links (
  country       text not null references public.train_shops(country),
  amount_minor  bigint not null check (amount_minor > 0),
  link_id       text not null references public.train_pay_pages(link_id),
  primary key (country, amount_minor)
);
-- Payments seen on those pages. Fapshi gives them no number, so what it shows
-- is their identity (nth: the same person, amount and second, twice).
create table if not exists public.train_link_payments (
  id              bigserial primary key,
  link_id         text not null references public.train_pay_pages(link_id),
  payer_name      text not null,
  amount_minor    bigint not null check (amount_minor > 0),
  received_minor  bigint not null check (received_minor >= 0),
  paid_text       text not null,
  nth             int not null default 1,
  seen_at         timestamptz not null default now(),
  before          boolean not null default false,  -- already there when the link was added
  payment_id      uuid unique references public.payments(id),
  dismissed_at    timestamptz,
  unique (link_id, paid_text, payer_name, amount_minor, nth)
);

create table if not exists public.train_runs (
  id       bigserial primary key,
  user_id  uuid not null references public.profiles(id) on delete cascade,
  room     text not null references public.train_rooms(key),
  level    int not null,
  score    int not null check (score between 0 and 6),
  passed   boolean not null,
  day      date not null,                     -- the player's own day
  at       timestamptz not null default now()
);
create index if not exists train_runs_user on public.train_runs (user_id, room, level);
create index if not exists train_runs_day  on public.train_runs (user_id, day);

create table if not exists public.train_plans (
  user_id  uuid not null references public.profiles(id) on delete cascade,
  day      date not null,
  rooms    text[] not null,
  primary key (user_id, day)
);

-- The daily memory test: the most pieces put back without a slip that day.
create table if not exists public.train_recalls (
  user_id  uuid not null references public.profiles(id) on delete cascade,
  day      date not null,
  pieces   int not null check (pieces between 0 and 32),
  primary key (user_id, day)
);

do $$
declare t text;
begin
  foreach t in array array['train_recalls', 'train_rooms', 'train_bundles', 'train_items', 'train_grants', 'train_runs', 'train_plans',
                          'train_shops', 'train_prices', 'train_orders', 'train_pay_pages', 'train_pay_links',
                          'train_link_payments', 'train_codes', 'train_code_uses'] loop
    execute format('alter table public.%I enable row level security', t);
    execute format('revoke all on public.%I from public, anon, authenticated', t);
  end loop;
end $$;
revoke all on sequence public.train_runs_id_seq, public.train_link_payments_id_seq from public, anon, authenticated;

-- -----------------------------------------------------------------------------
-- The two locks
-- -----------------------------------------------------------------------------
create or replace function private.train_grant_active(g public.train_grants)
returns boolean language sql stable as $$
  select g.revoked_at is null and g.starts_at <= now() and (g.ends_at is null or g.ends_at > now())
$$;

-- What this person holds for this room: null (nothing), 'levels' (paid levels,
-- opened by playing) or 'all' (every level at once).
create or replace function private.train_access(p_user uuid, p_room text)
returns text language sql stable security definer set search_path = public, extensions as $$
  select case when bool_or(g.open_all) then 'all' when count(*) > 0 then 'levels' end
    from train_grants g join train_bundles b on b.key = g.bundle
   where g.user_id = p_user and p_room = any (b.rooms) and private.train_grant_active(g)
$$;

-- How many levels in a row, from the first, this person has passed.
create or replace function private.train_reached(p_user uuid, p_room text)
returns int language sql stable security definer set search_path = public, extensions as $$
  select coalesce(min(n) - 1, private.train_levels(p_room))::int
    from generate_series(1, private.train_levels(p_room)) n
   where not exists (select 1 from train_runs r
                      where r.user_id = p_user and r.room = p_room and r.level = n and r.passed)
$$;

-- Null when the level is open, otherwise why not: sign_in, bundle or play.
create or replace function private.train_gate(p_user uuid, p_room text, p_level int)
returns text language plpgsql stable security definer set search_path = public, extensions as $$
declare access text;
begin
  if p_level = 1 then return null; end if;
  if p_user is null then return 'sign_in'; end if;
  access := private.train_access(p_user, p_room);
  if p_level > private.train_free_levels() and access is null then return 'bundle'; end if;
  if access = 'all' or private.train_reached(p_user, p_room) >= p_level - 1 then return null; end if;
  return 'play';
end $$;

create or replace function private.train_check(p_room text, p_level int)
returns void language plpgsql stable security definer set search_path = public, extensions as $$
declare why text;
begin
  if not exists (select 1 from train_rooms where key = p_room)
     or p_level is null or p_level not between 1 and private.train_levels(p_room) then
    perform private.ac_fail(404, 'no_such_level', 'There is no such level.');
  end if;
  why := private.train_gate(auth.uid(), p_room, p_level);
  if why = 'sign_in' then
    perform private.ac_fail(401, 'sign_in', 'Sign in to go past level 1. It keeps your levels on every device.');
  elsif why = 'bundle' then
    perform private.ac_fail(403, 'needs_bundle', format('Level %s needs a bundle.', p_level));
  elsif why = 'play' then
    perform private.ac_fail(403, 'play_first', format('Pass level %s first.', private.train_reached(auth.uid(), p_room) + 1));
  end if;
end $$;

-- The caller's own calendar day, as their device says it. Trusted only within
-- a day of ours, which is as far apart as two time zones can be.
create or replace function private.train_day(p_day date)
returns date language sql stable as $$
  select case when p_day between (now() at time zone 'utc')::date - 1 and (now() at time zone 'utc')::date + 1
              then p_day else (now() at time zone 'utc')::date end
$$;

-- -----------------------------------------------------------------------------
-- Playing
-- -----------------------------------------------------------------------------
-- The page answers at once, so the answers travel with the positions. The
-- score that opens the next level is still worked out here (train_finish).
create or replace function public.train_level(p_room text, p_level int)
returns jsonb language plpgsql stable security definer set search_path = public, extensions as $$
begin
  perform private.train_check(p_room, p_level);
  return jsonb_build_object('room', p_room, 'level', p_level, 'pass', private.train_pass(),
    'items', coalesce((select jsonb_agg(jsonb_build_object('id', i.id, 'key', to_jsonb(i.key)) || i.payload order by i.pos)
                         from train_items i where i.room = p_room and i.level = p_level), '[]'::jsonb));
end $$;

-- Is this answer right? Moves must match the key exactly. A Blind Board round
-- may allow a slip or two (payload.allow): so many questions, or so many pieces
-- missing or misplaced when the board is rebuilt.
create or replace function private.train_right(p_item public.train_items, p_answer jsonb)
returns boolean language sql immutable as $$
  select case
    when jsonb_typeof(p_answer) is distinct from 'array' then false
    when coalesce((p_item.payload ->> 'allow')::int, 0) = 0 then to_jsonb(p_item.key) = p_answer
    when jsonb_array_length(p_answer) > cardinality(p_item.key) then false
    when p_item.payload #>> '{asks,0,ask}' = 'rebuild' then
      cardinality(p_item.key) - (select count(distinct a) from jsonb_array_elements_text(p_answer) a where a = any (p_item.key))
        <= (p_item.payload ->> 'allow')::int
    else (select count(*) from unnest(p_item.key) with ordinality k(v, i) where p_answer ->> (k.i - 1)::int is distinct from k.v)
        <= (p_item.payload ->> 'allow')::int
  end
$$;

-- p_answers: {"<item id>": ["e2e4", ...]}, every position of the level.
create or replace function public.train_finish(p_room text, p_level int, p_answers jsonb, p_day date default null)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me     uuid := auth.uid();
  got    int;
  before int;
begin
  if me is null then
    perform private.ac_fail(401, 'sign_in', 'Sign in to keep your result.');
  end if;
  perform private.train_check(p_room, p_level);
  if jsonb_typeof(p_answers) is distinct from 'object'
     or (select count(*) from train_items i where i.room = p_room and i.level = p_level
            and jsonb_typeof(p_answers -> i.id) = 'array') <> private.train_per_level() then
    perform private.ac_fail(400, 'invalid_answers', 'Finish every position in the level first.');
  end if;
  -- One person finishing at a time, so two tabs can't both be "first".
  perform pg_advisory_xact_lock(hashtextextended('train:' || me::text, 0));
  select count(*) into got from train_items i
   where i.room = p_room and i.level = p_level and private.train_right(i, p_answers -> i.id);
  before := private.train_reached(me, p_room);
  insert into train_runs (user_id, room, level, score, passed, day)
  values (me, p_room, p_level, got, got >= private.train_pass(), private.train_day(p_day));
  return jsonb_build_object('score', got, 'of', private.train_per_level(), 'pass', private.train_pass(),
    'passed', got >= private.train_pass(),
    'first_pass', private.train_reached(me, p_room) > before,
    'next', case when p_level < private.train_levels(p_room) then jsonb_build_object(
              'level', p_level + 1, 'locked', private.train_gate(me, p_room, p_level + 1)) end);
end $$;

-- The memory test: keeps the day's best (p_pieces null: only look).
create or replace function public.train_recall(p_day date default null, p_pieces int default null)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me uuid := auth.uid();
  d  date := private.train_day(p_day);
begin
  if me is null then
    perform private.ac_fail(401, 'sign_in', 'Sign in to keep your best on every device.');
  end if;
  if p_pieces is not null then
    if p_pieces not between 0 and 32 then
      perform private.ac_fail(400, 'invalid_pieces', 'That isn''t a number of pieces.');
    end if;
    insert into train_recalls (user_id, day, pieces) values (me, d, p_pieces)
    on conflict (user_id, day) do update set pieces = greatest(train_recalls.pieces, excluded.pieces);
  end if;
  return jsonb_build_object(
    'best', (select max(pieces) from train_recalls where user_id = me),
    'today', (select pieces from train_recalls where user_id = me and day = d),
    'days', coalesce((select jsonb_agg(jsonb_build_object('day', day, 'pieces', pieces) order by day)
                        from (select * from train_recalls where user_id = me order by day desc limit 30) r), '[]'::jsonb));
end $$;

-- Did this person train that day, in either way?
create or replace function private.train_active(p_user uuid, p_day date)
returns boolean language plpgsql stable security definer set search_path = public, extensions as $$
begin
  return exists (select 1 from train_runs where user_id = p_user and day = p_day)
      or exists (select 1 from train_days where user_id = p_user and day = p_day and tried > 0);
end $$;
revoke all on function private.train_active(uuid, date) from public, anon, authenticated;

-- Everything the rooms page shows. For a visitor: the rooms, and level 1 open.
create or replace function public.train_home(p_day date default null)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me    uuid := auth.uid();
  d     date := private.train_day(p_day);
  picks text[];
  n     int := 0;
  c     date;
begin
  if me is not null and exists (select 1 from profiles where id = me) then
    -- Three rooms for the day, kept once chosen: the ones not tried yet come
    -- first, then the weakest of the last two weeks.
    insert into train_plans (user_id, day, rooms)
    select me, d, array_agg(key order by rank)
      from (select k.key, row_number() over (order by s.acc nulls first, k.position) as rank
              from train_rooms k
              left join lateral (select avg(r.score) as acc from train_runs r
                                  where r.user_id = me and r.room = k.key and r.day > d - 14) s on true) x
     where rank <= 3
    on conflict do nothing;
    select rooms into picks from train_plans where user_id = me and day = d;
    -- The streak: days in a row, today or up to yesterday, with a finished level
    -- or a position from the player's own games (train_days, db/train_plan.sql).
    c := case when private.train_active(me, d) then d else d - 1 end;
    while private.train_active(me, c) loop
      n := n + 1;
      c := c - 1;
    end loop;
  end if;
  return jsonb_build_object(
    'signed_in', me is not null,
    'me', (select jsonb_build_object('username', p.username, 'display_name', p.display_name, 'country', p.country)
             from profiles p where p.id = me),
    'free_levels', private.train_free_levels(),
    'per_level', private.train_per_level(), 'pass', private.train_pass(),
    'streak', n,
    -- For a device that has practice it hasn't sent yet: it counts the streak from both.
    'level_days', coalesce((select jsonb_agg(day order by day) from (select distinct day from train_runs
                                                                      where user_id = me and day > d - 400) x), '[]'::jsonb),
    'rooms', (select jsonb_agg(jsonb_build_object(
        'key', k.key, 'name', k.name,
        'access', case when me is not null then private.train_access(me, k.key) end,
        'reached', case when me is null then 0 else private.train_reached(me, k.key) end,
        'levels', (select jsonb_agg(jsonb_build_object('level', l,
                      'best', (select max(r.score) from train_runs r where r.user_id = me and r.room = k.key and r.level = l),
                      'locked', private.train_gate(me, k.key, l)) order by l)
                     from generate_series(1, k.levels) l)) order by k.position)
      from train_rooms k),
    'week', (select jsonb_agg(jsonb_build_object('day', g::date,
                      'runs', (select count(*) from train_runs r where r.user_id = me and r.day = g::date),
                      'tried', coalesce((select t.tried from train_days t where t.user_id = me and t.day = g::date), 0)) order by g)
               from generate_series(d - 6, d, interval '1 day') g),
    'today', case when picks is not null then (select jsonb_agg(jsonb_build_object('room', p.room,
                      'done', exists (select 1 from train_runs r where r.user_id = me and r.day = d and r.room = p.room)) order by p.i)
                      from unnest(picks) with ordinality p(room, i)) end,
    'bundles', (select jsonb_agg(jsonb_build_object('key', b.key, 'name', b.name, 'line', b.line, 'rooms', b.rooms,
                      'held', exists (select 1 from train_grants g where g.user_id = me and g.bundle = b.key
                                         and private.train_grant_active(g)),
                      'ends_at', (select max(g.ends_at) from train_grants g where g.user_id = me and g.bundle = b.key
                                     and private.train_grant_active(g)
                                     and not exists (select 1 from train_grants f where f.user_id = me and f.bundle = b.key
                                                       and private.train_grant_active(f) and f.ends_at is null)))
                      order by b.position)
                  from train_bundles b where b.active),
    'staff', me is not null and private.academy_is('support'));
end $$;

-- -----------------------------------------------------------------------------
-- The console: find a customer, switch a bundle on or off for them
-- -----------------------------------------------------------------------------
-- Support staff may look; only an admin gives or takes, because it gives away
-- something Ocheso sells. Each change goes to the academy's audit log.
create or replace function private.train_staff(p_write boolean)
returns void language plpgsql stable security definer set search_path = public, extensions as $$
begin
  if not private.academy_is(case when p_write then 'admin' else 'support' end) then
    perform private.ac_fail(403, 'staff_only', case when p_write then 'Only an admin can change someone''s bundles.'
                                                    else 'This page is for Ocheso staff.' end);
  end if;
end $$;

create or replace function private.train_customer(p_user uuid)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select jsonb_build_object(
    'id', p.id, 'username', p.username, 'display_name', p.display_name, 'email', u.email, 'joined_at', p.created_at,
    'runs', (select count(*) from train_runs r where r.user_id = p.id),
    'last_run', (select max(r.at) from train_runs r where r.user_id = p.id),
    'rooms', (select jsonb_agg(jsonb_build_object('key', k.key, 'name', k.name, 'levels', k.levels,
                        'reached', private.train_reached(p.id, k.key), 'access', private.train_access(p.id, k.key)) order by k.position)
                from train_rooms k),
    'grants', coalesce((select jsonb_agg(jsonb_build_object('id', g.id, 'bundle', g.bundle, 'name', b.name,
                        'active', private.train_grant_active(g), 'open_all', g.open_all, 'source', g.source, 'code', g.code, 'note', g.note,
                        'created_at', g.created_at, 'ends_at', g.ends_at, 'revoked_at', g.revoked_at,
                        'granted_by', (select username from profiles where id = g.granted_by),
                        'revoked_by', (select username from profiles where id = g.revoked_by),
                        'moved', case when g.moved_to is not null then jsonb_build_object('days', g.moved_days,
                                   'name', (select w.name from train_grants m join train_bundles w on w.key = m.bundle where m.id = g.moved_to)) end,
                        -- What the right to a refund turns on: levels past the free ones,
                        -- in this bundle, finished while this pass was open.
                        'played', (select jsonb_build_object('levels', count(*), 'first', min(r.at)) from train_runs r
                                    where r.user_id = g.user_id and r.room = any (b.rooms)
                                      and r.level > private.train_free_levels()
                                      and r.at between g.created_at and least(g.revoked_at, g.ends_at, 'infinity')),
                        'paid', (select jsonb_build_object('reference', p.reference, 'amount_minor', p.charge_minor,
                                          'currency', p.currency, 'days', o.days, 'mode', p.mode, 'provider', p.provider,
                                          'refund', (select f.status from private.academy_refunds f where f.payment_id = p.id
                                                      order by f.created_at desc limit 1))
                                   from train_orders o join payments p on p.id = o.payment_id where o.grant_id = g.id))
                        order by private.train_grant_active(g) desc, g.created_at desc)
                          from train_grants g join train_bundles b on b.key = g.bundle where g.user_id = p.id), '[]'::jsonb))
    from profiles p left join auth.users u on u.id = p.id
   where p.id = p_user and p.kind = 'account'
$$;

-- A name as letters only, its words in order of the alphabet: "Joel Égbe" is "egbe joel".
create or replace function private.train_name_key(p text)
returns text language sql immutable as $$
  select string_agg(w, ' ' order by w)
    from regexp_split_to_table(lower(regexp_replace(normalize(coalesce(p, ''), NFKD), E'[\u0300-\u036f]', '', 'g')), '[^a-z]+') w
   where w <> ''
$$;

-- The order whose code is in the name typed at Fapshi.
create or replace function private.train_code_order(p_name text)
returns uuid language sql stable security definer set search_path = public, extensions as $$
  select o.payment_id from train_orders o
   where o.code is not null and o.created_at > now() - interval '180 days'
     and position(o.code in regexp_replace(upper(p_name), '[^A-Z]', '', 'g')) > 0
   order by o.created_at desc limit 1
$$;

-- Money that came in on a link and nobody's order explains, for staff to place.
create or replace function private.train_loose(p_country text)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select coalesce(jsonb_agg(jsonb_build_object('id', s.id, 'payer_name', s.payer_name, 'amount_minor', s.amount_minor,
           'paid_text', s.paid_text, 'seen_at', s.seen_at,
           -- Who it may be: the code's owner (paid twice, or another amount), then everyone waiting on that price.
           'maybe', (select coalesce(jsonb_agg(jsonb_build_object('user_id', m.user_id, 'username', f.username, 'display_name', f.display_name,
                              'bundle', m.bundle, 'days', m.days) order by m.first desc, m.created_at desc), '[]'::jsonb)
                       from (select o.*, o.payment_id is not distinct from private.train_code_order(s.payer_name) as first
                               from train_orders o join payments p on p.id = o.payment_id
                              where o.payment_id = private.train_code_order(s.payer_name)
                                 or (o.link_id is not null and p.status in ('initialized', 'abandoned')
                                     and p.charge_minor = s.amount_minor
                                     and o.created_at between s.seen_at - interval '3 days' and s.seen_at)
                              order by first desc, o.created_at desc limit 10) m
                       join profiles f on f.id = m.user_id)) order by s.id desc), '[]'::jsonb)
    from (select x.* from train_link_payments x join train_pay_pages g on g.link_id = x.link_id
           where g.country = p_country and x.payment_id is null and x.dismissed_at is null and not x.before
           order by x.id desc limit 50) s
$$;

create or replace function public.train_admin(p_q text default null)
returns jsonb language plpgsql stable security definer set search_path = public, extensions as $$
declare
  term text := lower(btrim(ltrim(btrim(coalesce(p_q, '')), '@')));
  safe text := replace(replace(replace(term, '\', '\\'), '%', '\%'), '_', '\_');
begin
  perform private.train_staff(false);
  return jsonb_build_object(
    'can_change', private.academy_is('admin'),
    'bundles', (select jsonb_agg(jsonb_build_object('key', key, 'name', name, 'line', line, 'rooms', rooms) order by position)
                  from train_bundles where active),
    'shops', (select jsonb_agg(jsonb_build_object('country', h.country, 'currency', h.currency, 'on_sale', h.on_sale,
                       'provider', h.provider, 'shown', h.shown, 'is_default', h.is_default, 'pay_by', h.pay_by,
                       'links', (select coalesce(jsonb_agg(jsonb_build_object('amount_minor', k.amount_minor, 'url', 'https://pay.fapshi.com/' || k.link_id,
                                          'title', g.title, 'read_at', g.read_at, 'problem', g.problem) order by k.amount_minor), '[]'::jsonb)
                                   from train_pay_links k join train_pay_pages g on g.link_id = k.link_id where k.country = h.country),
                       'loose', private.train_loose(h.country),
                       'prices', (select coalesce(jsonb_agg(jsonb_build_object('bundle', t.bundle, 'days', t.days,
                                                                               'amount_minor', t.amount_minor)), '[]'::jsonb)
                                    from train_prices t where t.country = h.country),
                       'sold', (select count(*) from train_orders o join payments p on p.id = o.payment_id
                                 where p.country = h.country and p.mode = 'live' and p.status = 'success'),
                       'taken_minor', (select coalesce(sum(p.charge_minor - p.refunded_minor), 0) from train_orders o
                                         join payments p on p.id = o.payment_id
                                        where p.country = h.country and p.mode = 'live' and p.paid_at is not null))
                       order by h.country = '*', h.country)
                from train_shops h),
    -- Searching: by username or name from two letters, by email only in full
    -- up to the @, so a console search can't be used to browse addresses.
    'found', case when char_length(term) < 2 then '[]'::jsonb else coalesce((
      select jsonb_agg(jsonb_build_object('id', id, 'username', username, 'display_name', display_name, 'email', email)
                       order by exact desc, username)
        from (select p.id, p.username, p.display_name, u.email,
                     (p.username = term or lower(u.email) = term) as exact
                from profiles p left join auth.users u on u.id = p.id
               where p.kind = 'account'
                 and (p.username like safe || '%' or lower(p.display_name) like '%' || safe || '%'
                      or lower(u.email) = term or split_part(lower(u.email), '@', 1) = term)
               order by exact desc, p.username limit 20) f), '[]'::jsonb) end,
    'recent', coalesce((select jsonb_agg(jsonb_build_object('user_id', g.user_id, 'username', p.username,
                     'display_name', p.display_name, 'name', b.name, 'open_all', g.open_all, 'ends_at', g.ends_at,
                     'created_at', g.created_at) order by g.created_at desc)
                  from (select * from train_grants x where private.train_grant_active(x) order by created_at desc limit 20) g
                  join profiles p on p.id = g.user_id join train_bundles b on b.key = g.bundle), '[]'::jsonb),
    'codes', coalesce((select jsonb_agg(to_jsonb(c) - 'created_by' || jsonb_build_object(
                     'made_by', (select username from profiles where id = c.created_by),
                     -- Who went on to pay, after using it.
                     'bought', (select count(distinct o.user_id) from train_code_uses u join train_orders o on o.user_id = u.user_id
                                  join payments p on p.id = o.payment_id
                                 where u.code = c.code and p.mode = 'live' and p.paid_at > u.at),
                     'people', (select coalesce(jsonb_agg(jsonb_build_object('user_id', x.user_id, 'username', p.username,
                                         'display_name', p.display_name, 'at', x.at) order by x.at desc), '[]'::jsonb)
                                  from (select * from train_code_uses u where u.code = c.code order by u.at desc limit 10) x
                                  join profiles p on p.id = x.user_id)) order by c.active desc, c.created_at desc)
                  from train_codes c), '[]'::jsonb));
end $$;

create or replace function public.train_admin_customer(p_user uuid)
returns jsonb language plpgsql stable security definer set search_path = public, extensions as $$
declare found_one jsonb;
begin
  perform private.train_staff(false);
  found_one := private.train_customer(p_user);
  if found_one is null then
    perform private.ac_fail(404, 'no_such_account', 'No such account.');
  end if;
  return found_one;
end $$;

-- Switch a bundle on. Doing it again replaces the running grant of the same
-- bundle, so there is one answer to "until when".
create or replace function public.train_admin_grant(p_user uuid, p_bundle text, p_days int default null,
                                                    p_open_all boolean default false, p_note text default null)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  old public.train_grants;
  new_row public.train_grants;
begin
  perform private.train_staff(true);
  if not exists (select 1 from profiles where id = p_user and kind = 'account') then
    perform private.ac_fail(404, 'no_such_account', 'No such account.');
  end if;
  if not exists (select 1 from train_bundles where key = p_bundle and active) then
    perform private.ac_fail(400, 'no_such_bundle', 'There is no such bundle.');
  end if;
  if p_days is not null and p_days not between 1 and 3650 then
    perform private.ac_fail(400, 'invalid_days', 'Choose between 1 and 3650 days, or no end date.');
  end if;
  perform pg_advisory_xact_lock(hashtextextended('train-grant:' || p_user::text, 0));
  for old in select * from train_grants g where g.user_id = p_user and g.bundle = p_bundle and g.source = 'staff'
                                            and private.train_grant_active(g) for update loop
    update train_grants set revoked_at = now(), revoked_by = auth.uid() where id = old.id;
  end loop;
  insert into train_grants (user_id, bundle, ends_at, open_all, note, granted_by)
  values (p_user, p_bundle, now() + make_interval(days => p_days), coalesce(p_open_all, false),
          nullif(btrim(p_note), ''), auth.uid())
  returning * into new_row;
  perform private.ac_audit('train.grant', 'train_grant', new_row.id::text,
                           case when old.id is not null then to_jsonb(old) end, to_jsonb(new_row));
  return private.train_customer(p_user);
end $$;

create or replace function public.train_admin_revoke(p_grant uuid)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  old public.train_grants;
  new_row public.train_grants;
begin
  perform private.train_staff(true);
  select * into old from train_grants where id = p_grant for update;
  if old.id is null then
    perform private.ac_fail(404, 'no_such_grant', 'That bundle isn''t there any more.');
  end if;
  if old.revoked_at is null then
    update train_grants set revoked_at = now(), revoked_by = auth.uid() where id = p_grant returning * into new_row;
    perform private.ac_audit('train.revoke', 'train_grant', p_grant::text, to_jsonb(old), to_jsonb(new_row));
  end if;
  return private.train_customer(old.user_id);
end $$;

-- -----------------------------------------------------------------------------
-- Referral codes: written by staff, used once by each account
-- -----------------------------------------------------------------------------
create or replace function private.train_code_key(p text)
returns text language sql immutable as $$ select upper(regexp_replace(coalesce(p, ''), '\s', '', 'g')) $$;

-- Null when it can be used, otherwise why not.
create or replace function private.train_code_closed(c public.train_codes)
returns text language sql stable as $$
  select case when c.code is null or not c.active then 'We don''t know that code. Check the spelling.'
              when c.closes_at <= now() then 'That code has ended.'
              when c.used >= c.max_uses then 'That code has been used as many times as it can be.' end
$$;

create or replace function private.train_code_gives(c public.train_codes)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select jsonb_build_object('code', c.code, 'bundle', c.bundle, 'name', (select name from train_bundles where key = c.bundle),
                            'open_all', c.open_all, 'off', c.off, 'days', c.days, 'new_only', c.new_only)
$$;

-- What a code gives, for someone who hasn't signed in yet. Answers rather than
-- raises when there is none, so that wrong guesses stay counted.
create or replace function public.train_code(p_code text)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  c   public.train_codes;
  why text;
begin
  select * into c from train_codes where code = private.train_code_key(p_code);
  why := private.train_code_closed(c);
  if why is not null then
    perform private.throttle('train-code-look', 300, 3600);
    return jsonb_build_object('ok', false, 'says', why);
  end if;
  return private.train_code_gives(c) || '{"ok": true}';
end $$;

create or replace function public.train_code_use(p_code text)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me    uuid := auth.uid();
  c     public.train_codes;
  mine  public.profiles;
  why   text;
  ends  timestamptz;
  given boolean := false;
begin
  select * into mine from profiles where id = me and kind = 'account' and closed_at is null;
  if mine.id is null then
    perform private.ac_fail(401, 'sign_in', 'Sign in to use a code.');
  end if;
  perform private.throttle('train-code:' || me, 20, 3600);
  select * into c from train_codes where code = private.train_code_key(p_code) for update;
  -- Asked twice (a slow connection, the same link again): the same answer, nothing more.
  if exists (select 1 from train_code_uses where code = c.code and user_id = me) then
    return private.train_code_gives(c) || jsonb_build_object('ok', true, 'again', true,
      'ends_at', (select max(g.ends_at) from train_grants g where g.user_id = me and g.code = c.code));
  end if;
  why := private.train_code_closed(c);
  if why is null and c.new_only and mine.created_at < now() - interval '7 days' then
    why := 'That code is for new accounts only.';
  end if;
  if why is not null then
    return jsonb_build_object('ok', false, 'says', why);
  end if;

  if c.bundle is not null then
    perform pg_advisory_xact_lock(hashtextextended('train-grant:' || me::text, 0));
    given := not exists (select 1 from train_grants g join train_bundles h on h.key = g.bundle join train_bundles w on w.key = c.bundle
                          where g.user_id = me and private.train_grant_active(g) and g.ends_at is null
                            and h.rooms @> w.rooms and (g.open_all or not c.open_all));
    -- Not spent on someone it would do nothing for.
    if not given and c.off = 0 then
      return jsonb_build_object('ok', false, 'says', 'Your account already opens everything this code gives.');
    end if;
    if given then
      -- From the end of the pass they have, so nothing they paid for is lost.
      select make_interval(days => c.days) + greatest(now(), coalesce(max(g.ends_at), now())) into ends
        from train_grants g where g.user_id = me and g.bundle = c.bundle and private.train_grant_active(g);
      insert into train_grants (user_id, bundle, ends_at, open_all, code) values (me, c.bundle, ends, c.open_all, c.code);
    end if;
  end if;
  insert into train_code_uses (code, user_id, off, off_until) values (c.code, me, c.off, now() + make_interval(days => c.days));
  update train_codes set used = used + 1 where code = c.code;
  return private.train_code_gives(c) || jsonb_build_object('ok', true, 'again', false, 'ends_at', ends);
end $$;

-- The best percent off someone's codes give them today.
create or replace function private.train_off(p_user uuid)
returns int language sql stable security definer set search_path = public, extensions as $$
  select coalesce(max(off), 0) from train_code_uses where user_id = p_user and (off_until is null or off_until > now())
$$;

-- A price with that taken off: whole francs, and never under what the
-- payment companies accept.
create or replace function private.train_price(p_minor bigint, p_off int, p_currency text)
returns bigint language sql immutable as $$
  select case when p_off = 0 then p_minor
              when p_currency in ('XAF', 'NGN') then least(p_minor, greatest(10000, (ceil(p_minor * (100 - p_off) / 10000.0) * 100)::bigint))
              else greatest(1, ceil(p_minor * (100 - p_off) / 100.0)::bigint) end
$$;

-- Write a new code, or change one. Only what p_change names changes, and only
-- for the people who use it from now on.
create or replace function public.train_admin_code(p_code text, p_change jsonb, p_new boolean default false)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  k    text := private.train_code_key(p_code);
  old  public.train_codes;
  c    public.train_codes;
  want jsonb;
begin
  perform private.train_staff(true);
  if k !~ '^[A-Z0-9][A-Z0-9_-]{2,23}$' then
    perform private.ac_fail(400, 'bad_code', 'A code is 3 to 24 letters and numbers, with - or _ if you like.');
  end if;
  select * into old from train_codes where code = k for update;
  if p_new and old.code is not null then
    perform private.ac_fail(409, 'code_taken', 'That code exists already. Change it below, or choose another.');
  elsif not p_new and old.code is null then
    perform private.ac_fail(404, 'no_such_code', 'There is no such code.');
  end if;
  select coalesce(jsonb_object_agg(key, value), '{}') into want from jsonb_each(coalesce(p_change, '{}'))
   where key in ('note', 'bundle', 'open_all', 'off', 'days', 'new_only', 'max_uses', 'closes_at', 'active');
  c := jsonb_populate_record(case when p_new then null::public.train_codes else old end,
         case when p_new then '{"open_all": false, "off": 0, "new_only": false, "active": true, "used": 0}'::jsonb else '{}' end || want);
  if c.bundle is not null and not exists (select 1 from train_bundles where key = c.bundle and active) then
    perform private.ac_fail(400, 'no_such_bundle', 'There is no such bundle.');
  end if;
  if c.bundle is null and coalesce(c.off, 0) = 0 then
    perform private.ac_fail(400, 'gives_nothing', 'Choose what the code gives: a bundle, a lower price, or both.');
  end if;
  c.open_all := c.open_all and c.bundle is not null;
  if p_new then
    insert into train_codes (code, note, bundle, open_all, off, days, new_only, max_uses, closes_at, active, created_by)
    values (k, nullif(btrim(c.note), ''), c.bundle, c.open_all, c.off, c.days, c.new_only, c.max_uses, c.closes_at, c.active, auth.uid());
  else
    update train_codes set note = nullif(btrim(c.note), ''), bundle = c.bundle, open_all = c.open_all, off = c.off, days = c.days,
           new_only = c.new_only, max_uses = c.max_uses, closes_at = c.closes_at, active = c.active where code = k;
  end if;
  perform private.ac_audit('train.code', 'train_code', k, case when not p_new then to_jsonb(old) end,
                           (select to_jsonb(x) from train_codes x where x.code = k));
  return public.train_admin();
end $$;

-- -----------------------------------------------------------------------------
-- What is left of someone's bought passes when they buy a wider bundle: worth
-- the same money there. Twenty days of a bundle at half the price are ten days
-- of Everything (a started day counts whole). Each pass only counts its own
-- days: one bought early runs from the end of the one before. Nothing moves
-- without a 30-day price for both, and what was given free just runs on.
create or replace function private.train_moves(p_user uuid, p_bundle text, p_country text)
returns table (grant_id uuid, bundle text, name text, days int, gives int)
language sql stable security definer set search_path = public, extensions as $$
  select g.id, g.bundle, b.name, ceil(x.left_days)::int, ceil(x.left_days * a.amount_minor / z.amount_minor)::int
    from train_grants g
    join train_orders o on o.grant_id = g.id
    join train_bundles b on b.key = g.bundle
    join train_bundles w on w.key = p_bundle and w.rooms @> b.rooms and not b.rooms @> w.rooms
    join train_prices a on a.country = p_country and a.bundle = b.key and a.days = 30
    join train_prices z on z.country = p_country and z.bundle = w.key and z.days = 30
    cross join lateral (select extract(epoch from g.ends_at - greatest(now(), g.ends_at - make_interval(days => o.days))) / 86400 as left_days) x
   where g.user_id = p_user and g.source = 'purchase' and g.ends_at is not null and private.train_grant_active(g)
$$;

-- Buying a bundle: a pass that ends by itself, never a subscription
-- -----------------------------------------------------------------------------
-- The price where someone is. Staff may look at any country's.
drop function if exists public.train_shop(text);
create or replace function public.train_shop(p_country text default null, p_exact boolean default false)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select jsonb_build_object('country', h.country, 'currency', h.currency, 'on_sale', h.on_sale, 'provider', h.provider, 'pay_by', h.pay_by,
    'staff', auth.uid() is not null and private.academy_is('support'),
    'off', o.off,
    -- What the visitor's own passes would add to a wider one.
    'moves', (select coalesce(jsonb_agg(jsonb_build_object('to', m.wide, 'bundle', m.bundle, 'name', m.name, 'days', m.days, 'gives', m.gives)
                                        order by m.position), '[]'::jsonb)
                from (select w.key as wide, b.position, v.bundle, v.name, sum(v.days) as days, sum(v.gives) as gives
                        from train_bundles w, lateral private.train_moves(auth.uid(), w.key, h.country) v join train_bundles b on b.key = v.bundle
                       where w.active and auth.uid() is not null group by 1, 2, 3, 4) m),
    -- payable: with payment links, a price without a link can only be looked at.
    'prices', (select coalesce(jsonb_agg(jsonb_build_object('bundle', t.bundle, 'days', t.days,
                                'amount_minor', private.train_price(t.amount_minor, o.off, h.currency), 'full_minor', t.amount_minor,
                                'payable', h.pay_by = 'checkout' or exists (select 1 from train_pay_links k
                                              where k.country = h.country and k.amount_minor = t.amount_minor))
                                order by b.position, t.days), '[]'::jsonb)
                 from train_prices t join train_bundles b on b.key = t.bundle where t.country = h.country and b.active))
    -- A payment link takes one set amount, so a code's lower price needs the checkout.
    from train_shops h, lateral (select case when h.pay_by = 'link' then 0 else private.train_off(auth.uid()) end as off) o
   where h.is_default
      or (h.country = p_country
          -- Staff may look at any shop by name, shown or not.
          and ((h.shown and h.country <> '*') or (p_exact and auth.uid() is not null and private.academy_is('support'))))
   order by h.country is not distinct from p_country desc limit 1
$$;

-- A code nobody has: no vowels, so it is never someone's name.
create or replace function private.train_pay_code()
returns text language plpgsql volatile security definer set search_path = public, extensions as $$
declare c text;
begin
  loop
    select string_agg(substr('BCDFGHJKLMNPQRSTVWXZ', get_byte(b, i) % 20 + 1, 1), '') into c
      from (select extensions.gen_random_bytes(6) as b) r, generate_series(0, 5) i;
    exit when not exists (select 1 from train_orders where code = c);
  end loop;
  return c;
end $$;

-- A payment to start. Before a shop is on sale only staff get this far, to try
-- it; the API adds that a test key sells to staff only.
create or replace function public.train_buy(p_bundle text, p_days int, p_country text)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me    uuid := auth.uid();
  shop  public.train_shops;
  price bigint;
  p     public.payments;
  link  text;
  o     public.train_orders;
begin
  if me is null or not exists (select 1 from profiles where id = me and kind = 'account') then
    perform private.ac_fail(401, 'sign_in', 'Sign in to buy a bundle.');
  end if;
  select * into shop from train_shops where country = p_country and provider is not null;
  if shop.country is null then
    perform private.ac_fail(409, 'not_in_your_country', 'Bundles can''t be bought in your country yet.');
  end if;
  if not shop.on_sale and not private.academy_is('support') then
    perform private.ac_fail(409, 'not_on_sale', 'Bundles aren''t on sale yet.');
  end if;
  select t.amount_minor into price from train_prices t join train_bundles b on b.key = t.bundle and b.active
   where t.country = shop.country and t.bundle = p_bundle and t.days = p_days;
  if price is null then
    perform private.ac_fail(400, 'no_such_offer', 'That bundle isn''t sold for that long.');
  end if;
  -- Nothing to sell when it is theirs with no end date, or when a wider
  -- bundle already opens the same rooms.
  if exists (select 1 from train_grants g join train_bundles h on h.key = g.bundle join train_bundles w on w.key = p_bundle
              where g.user_id = me and private.train_grant_active(g)
                and ((g.bundle = w.key and g.ends_at is null) or (g.bundle <> w.key and h.rooms @> w.rooms))) then
    perform private.ac_fail(409, 'already_yours', 'Your bundle already opens these exercises.');
  end if;
  if shop.pay_by <> 'link' then
    price := private.train_price(price, private.train_off(me), shop.currency);
  else
    select k.link_id into link from train_pay_links k where k.country = shop.country and k.amount_minor = price;
    if link is null then
      perform private.ac_fail(409, 'no_link', 'That one can''t be paid for yet. Try again later, or write to us.');
    end if;
    -- Asking again within the day gives the same order, so the code never changes under someone paying.
    perform pg_advisory_xact_lock(hashtextextended('train-buy:' || me::text, 0));
    select q.* into p from payments q join train_orders x on x.payment_id = q.id
     where x.user_id = me and x.bundle = p_bundle and x.days = p_days and x.link_id = link and q.status = 'initialized'
       and q.charge_minor = price and q.created_at > now() - interval '24 hours' order by q.created_at desc limit 1;
    if p.id is not null then
      return jsonb_build_object('reference', p.reference, 'provider', p.provider);
    end if;
  end if;
  if (select count(*) from payments where payer_id = me and purpose = 'bundle' and created_at > now() - interval '1 hour') >= 10 then
    perform private.ac_fail(429, 'rate_limited', 'That''s a lot of tries. Wait an hour, or write to us.');
  end if;
  insert into payments (reference, provider, country, payer_id, amount_minor, currency, charge_minor, purpose)
  values ('OCH-' || upper(encode(extensions.gen_random_bytes(8), 'hex')),
          case when link is null then shop.provider else 'fapshi_link' end, shop.country, me, price, shop.currency,
          price, 'bundle')
  returning * into p;
  insert into train_orders (payment_id, user_id, bundle, days, link_id, code)
  values (p.id, me, p_bundle, p_days, link, case when link is not null then private.train_pay_code() end);
  return jsonb_build_object('reference', p.reference, 'charge_minor', p.charge_minor, 'currency', p.currency,
                            'provider', p.provider, 'bundle', p_bundle, 'name', (select name from train_bundles where key = p_bundle),
                            'days', p_days, 'payer_id', me, 'email', (select email from auth.users where id = me));
end $$;

-- An order as its buyer sees it: the page they come back to asks for this.
create or replace function public.train_payment(p_reference text)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select jsonb_build_object('reference', p.reference, 'status', p.status, 'provider', p.provider, 'amount_minor', p.charge_minor,
                            'currency', p.currency, 'bundle', o.bundle, 'name', b.name, 'days', o.days, 'ends_at', g.ends_at,
                            'moved_days', (select sum(m.moved_days) from train_grants m where m.moved_to = g.id),
                            -- Where to pay and the name to type there, until it is paid.
                            'link', case when p.provider = 'fapshi_link' and p.status in ('initialized', 'abandoned') then
                              jsonb_build_object('id', o.link_id, 'url', 'https://pay.fapshi.com/' || o.link_id, 'code', 'OCHESO ' || o.code,
                                                 'trouble', (select k.problem is not null from train_pay_pages k where k.link_id = o.link_id)) end)
    from payments p join train_orders o on o.payment_id = p.id join train_bundles b on b.key = o.bundle
    left join train_grants g on g.id = o.grant_id
   where p.reference = p_reference and p.payer_id = auth.uid()
$$;

-- Which links the API should read now, and that it is reading them. {link_id}:
-- someone is waiting on that one, at most every 8 seconds. Otherwise every
-- minute while an order is fresh, every 10 minutes for the rest.
create or replace function private.train_paylink_due(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare ids jsonb;
begin
  with due as (
    select g.link_id from train_pay_pages g
     where case when body ->> 'link_id' is not null
                then g.link_id = body ->> 'link_id' and coalesce(g.checked_at < now() - interval '8 seconds', true)
                else (exists (select 1 from train_orders o join payments p on p.id = o.payment_id
                               where o.link_id = g.link_id and p.status in ('initialized', 'abandoned')
                                 and o.created_at > now() - interval '2 hours')
                      and coalesce(g.checked_at < now() - interval '45 seconds', true))
                  or ((exists (select 1 from train_pay_links k join train_shops h on h.country = k.country
                                where k.link_id = g.link_id and h.pay_by = 'link')
                       or exists (select 1 from train_orders o join payments p on p.id = o.payment_id
                                   where o.link_id = g.link_id and p.status in ('initialized', 'abandoned')
                                     and o.created_at > now() - interval '7 days'))
                      and coalesce(g.checked_at < now() - interval '9 minutes 30 seconds', true))
           end
     order by g.checked_at nulls first limit 10 for update skip locked),
  asked as (update train_pay_pages g set checked_at = now() from due where g.link_id = due.link_id returning g.link_id)
  select jsonb_agg(link_id) into ids from asked;
  return jsonb_build_object('links', coalesce(ids, '[]'::jsonb));
end $$;

-- What a link's page says now: {link_id, title, fixed_minor, payments: [{name,
-- amount_minor, received_minor, at}]}, or {link_id, problem}. New payments are
-- kept, and each is given to the order it belongs to:
--   1. the order's code is in the name: certain, whichever link it came by;
--   2. the name is the account's own, and exactly one order was waiting.
-- The amount must be the order's. Anything else waits for staff.
create or replace function private.train_paylink_seen(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  page   public.train_pay_pages;
  s      public.train_link_payments;
  who    uuid;
  opened text[] := '{}';
  loose  int := 0;
begin
  select * into page from train_pay_pages where link_id = body ->> 'link_id' for update;
  if page.link_id is null then
    perform private.ac_fail(404, 'no_such_link', 'No such payment link.');
  end if;
  if body ->> 'problem' is not null then
    update train_pay_pages set problem = left(body ->> 'problem', 200) where link_id = page.link_id;
    return jsonb_build_object('opened', '[]'::jsonb, 'loose', 0);
  end if;
  insert into train_link_payments (link_id, payer_name, amount_minor, received_minor, paid_text, nth, before)
  select page.link_id, x.name, x.amount_minor, least(x.received_minor, x.amount_minor), x.at,
         row_number() over (partition by x.name, x.amount_minor, x.at), page.read_at is null
    from jsonb_to_recordset(body -> 'payments') x(name text, amount_minor bigint, received_minor bigint, at text)
  on conflict do nothing;
  update train_pay_pages set read_at = now(), problem = null, title = body ->> 'title', fixed_minor = (body ->> 'fixed_minor')::bigint
   where link_id = page.link_id;

  for s in select * from train_link_payments where link_id = page.link_id and payment_id is null and dismissed_at is null
            order by id desc limit 200 loop
    who := private.train_code_order(s.payer_name);
    if who is null and not s.before and char_length(private.train_name_key(s.payer_name)) >= 5 then
      select case when count(*) = 1 then (array_agg(o.payment_id))[1] end into who
        from train_orders o join payments p on p.id = o.payment_id join profiles f on f.id = o.user_id
       where o.link_id = s.link_id and p.status in ('initialized', 'abandoned') and p.charge_minor = s.amount_minor
         and o.created_at between s.seen_at - interval '24 hours' and s.seen_at
         and private.train_name_key(f.display_name) = private.train_name_key(s.payer_name);
    end if;
    if who is not null and exists (select 1 from payments p where p.id = who and p.provider = 'fapshi_link'
                                      and p.status in ('initialized', 'abandoned') and p.charge_minor = s.amount_minor) then
      perform private.train_link_settle(s.id, who);
      opened := opened || (select reference from payments where id = who);
    elsif not s.before then
      loose := loose + 1;
    end if;
  end loop;
  return jsonb_build_object('opened', to_jsonb(opened), 'loose', loose);
end $$;

-- This payment pays for that order.
create or replace function private.train_link_settle(p_seen bigint, p_payment uuid)
returns void language plpgsql security definer set search_path = public, extensions as $$
declare
  s public.train_link_payments;
  p public.payments;
begin
  select * into s from train_link_payments where id = p_seen for update;
  select * into p from payments where id = p_payment;
  perform private.ac_settle_payment(jsonb_build_object('reference', p.reference, 'provider', 'fapshi_link', 'verified', jsonb_build_object(
    'amount', s.amount_minor, 'currency', 'XAF', 'id', 'link-' || s.link_id || '-' || s.id, 'fees', s.amount_minor - s.received_minor,
    'channel', 'payment link', 'mode', 'live', 'payer_name', s.payer_name, 'paid_text', s.paid_text)));
  update train_link_payments set payment_id = p.id where id = s.id;
end $$;

-- Paystack confirmed it (private.ac_settle_payment, which holds the payment's
-- row and has checked the amount). The money is revenue at once, and the pass
-- runs from the end of the one they have, so buying early loses nothing.
create or replace function private.train_settle(p_payment uuid, v jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  p    public.payments;
  o    public.train_orders;
  g    public.train_grants;
  fee  bigint := greatest(coalesce((v ->> 'fees')::bigint, 0), 0);
  vat  bigint;
  more int;
  went jsonb;
begin
  select * into p from payments where id = p_payment;
  select * into o from train_orders where payment_id = p_payment;
  perform pg_advisory_xact_lock(hashtextextended('train-grant:' || o.user_id::text, 0));
  select round(p.charge_minor * vat_bps / (10000.0 + vat_bps))::bigint into vat from academy_countries where code = p.country;
  vat := coalesce(vat, 0);
  update payments
     set status = 'success', provider_tx_id = v ->> 'id', provider_fee_minor = fee, channel = v ->> 'channel',
         paid_at = coalesce((v ->> 'paid_at')::timestamptz, now()), raw = v,
         mode = case when v ->> 'mode' in ('test', 'live') then v ->> 'mode' end, outcome = 'bundle'
   where id = p.id;
  perform private.ac_post(p.currency, 'train bundle paid', jsonb_build_array(
    jsonb_build_object('kind', 'provider_clearing', 'owner', null, 'amount', p.charge_minor - fee),
    jsonb_build_object('kind', 'provider_fees', 'owner', null, 'amount', fee),
    jsonb_build_object('kind', 'vat_payable', 'owner', null, 'amount', -vat),
    jsonb_build_object('kind', 'platform_revenue', 'owner', null, 'amount', -(p.charge_minor - vat))), null, p.id);
  -- What was left of narrower passes comes along.
  select coalesce(sum(m.gives), 0), jsonb_agg(to_jsonb(m)) into more, went from private.train_moves(o.user_id, o.bundle, p.country) m;
  insert into train_grants (user_id, bundle, ends_at, source)
  select o.user_id, o.bundle, make_interval(days => o.days + more) + greatest(now(), coalesce(max(x.ends_at), now())), 'purchase'
    from train_grants x where x.user_id = o.user_id and x.bundle = o.bundle and private.train_grant_active(x)
  returning * into g;
  update train_orders set grant_id = g.id where payment_id = p.id;
  update train_grants t set revoked_at = now(), moved_to = g.id, moved_days = m.gives
    from jsonb_to_recordset(coalesce(went, '[]'::jsonb)) m(grant_id uuid, gives int) where t.id = m.grant_id;
  insert into private.mail_outbox (kind, to_user, data)
  select 'train-paid', o.user_id, jsonb_build_object('name', b.name, 'days', o.days, 'amount_minor', p.charge_minor, 'currency', p.currency,
           'reference', p.reference, 'ends_at', g.ends_at, 'moved', (
             select jsonb_agg(jsonb_build_object('name', x.name, 'days', x.days, 'gives', x.gives))
               from (select m.name, sum(m.days) as days, sum(m.gives) as gives
                       from jsonb_to_recordset(went) m(name text, days int, gives int) group by 1) x))
    from train_bundles b where b.key = o.bundle;
  return jsonb_build_object('status', 'settled', 'reference', p.reference, 'outcome', 'bundle');
end $$;

-- Give the money back and close the pass. The API sends it to Paystack, whose
-- answer settles it (private.ac_refund_result). Asking again while nothing
-- was sent returns the same refund, so a failed send can be repeated.
create or replace function public.train_admin_refund(p_grant uuid)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  g    public.train_grants;
  p    public.payments;
  r    private.academy_refunds;
  vat  bigint;
begin
  perform private.train_staff(true);
  select * into g from train_grants where id = p_grant for update;
  select q.* into p from payments q join train_orders o on o.payment_id = q.id where o.grant_id = p_grant for update of q;
  if p.id is null then
    perform private.ac_fail(404, 'not_bought', 'That bundle wasn''t bought, so there is nothing to refund.');
  end if;
  select * into r from private.academy_refunds where payment_id = p.id order by created_at desc limit 1;
  if r.id is null then
    select coalesce(-sum(e.amount_minor), 0) into vat from private.ledger_entries e
      join private.ledger_accounts a on a.id = e.account_id where e.payment_id = p.id and a.kind = 'vat_payable';
    perform private.ac_post(p.currency, 'train bundle refund started', jsonb_build_array(
      jsonb_build_object('kind', 'platform_revenue', 'owner', null, 'amount', p.charge_minor - vat),
      jsonb_build_object('kind', 'vat_payable', 'owner', null, 'amount', vat),
      jsonb_build_object('kind', 'refunds_in_flight', 'owner', null, 'amount', -p.charge_minor)), null, p.id);
    update payments set refunded_minor = charge_minor where id = p.id;
    insert into private.academy_refunds (payment_id, amount_minor, currency, requested_by)
    values (p.id, p.charge_minor, p.currency, auth.uid()) returning * into r;
    update train_grants set revoked_at = coalesce(revoked_at, now()), revoked_by = coalesce(revoked_by, auth.uid()) where id = g.id;
    -- The passes that went into it are theirs again, with the time they had.
    update train_grants set ends_at = ends_at + (now() - revoked_at), revoked_at = null, moved_to = null, moved_days = null
     where moved_to = g.id;
    -- And one that went into a wider pass takes its days out of that one.
    if g.moved_to is not null then
      update train_grants set ends_at = greatest(ends_at - make_interval(days => g.moved_days), now(), starts_at + interval '1 second')
       where id = g.moved_to and ends_at is not null;
      update train_grants set moved_to = null, moved_days = null where id = g.id;
    end if;
    perform private.ac_audit('train.refund', 'train_grant', g.id::text, to_jsonb(g),
                             jsonb_build_object('reference', p.reference, 'amount_minor', p.charge_minor));
  elsif r.status <> 'pending' then
    perform private.ac_fail(409, 'already_refunded', 'That refund is already on its way.');
  end if;
  return jsonb_build_object('refund_id', r.id, 'reference', p.reference, 'amount_minor', r.amount_minor, 'user_id', g.user_id,
                            'provider', p.provider);
end $$;

-- Fapshi has no refunds: a person sends the money back, then says so here.
create or replace function public.train_admin_refund_sent(p_grant uuid)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  who  uuid;
  p    public.payments;
  r    private.academy_refunds;
begin
  perform private.train_staff(true);
  select q.* into p from payments q join train_orders o on o.payment_id = q.id where o.grant_id = p_grant for update of q;
  select * into r from private.academy_refunds where payment_id = p.id and status = 'pending';
  if r.id is null or p.provider not in ('fapshi', 'fapshi_link') then
    perform private.ac_fail(409, 'nothing_to_send', 'There is no refund waiting to be sent by hand.');
  end if;
  perform private.ac_refund_result(jsonb_build_object('refund_id', r.id, 'status', 'processed'));
  perform private.ac_audit('train.refund_sent', 'train_grant', p_grant::text, null,
                           jsonb_build_object('reference', p.reference, 'amount_minor', r.amount_minor));
  select user_id into who from train_grants where id = p_grant;
  return public.train_admin_customer(who);
end $$;

-- A shop's prices, whether its own country sees them, and whether everyone
-- without a shop does. Null leaves a thing as it is. `p_prices` is the whole
-- list ([{bundle, days, amount_minor}]): what isn't in it is no longer sold.
create or replace function public.train_admin_pricing(p_country text, p_prices jsonb default null,
                                                      p_shown boolean default null, p_default boolean default null)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  old  public.train_shops;
  was  jsonb;
  bad  text;
begin
  perform private.train_staff(true);
  perform pg_advisory_xact_lock(hashtextextended('train-shops', 0));
  select * into old from train_shops where country = p_country for update;
  if old.country is null then
    perform private.ac_fail(404, 'no_such_shop', 'There is no shop there.');
  end if;
  if p_prices is not null then
    if jsonb_typeof(p_prices) <> 'array' or jsonb_array_length(p_prices) = 0 then
      perform private.ac_fail(400, 'no_prices', 'Keep at least one price.');
    end if;
    select x ->> 'bundle' into bad from jsonb_array_elements(p_prices) x
     where not exists (select 1 from train_bundles b where b.key = x ->> 'bundle')
        or coalesce((x ->> 'days')::int, 0) not in (30, 365)
        -- Whole units, and Fapshi takes nothing under 100 francs.
        or coalesce((x ->> 'amount_minor')::bigint, 0) not between (case when old.provider = 'fapshi' then 10000 else 100 end) and 1000000000
        or (x ->> 'amount_minor')::bigint % 100 <> 0
     limit 1;
    if found then
      perform private.ac_fail(400, 'bad_price', 'Prices are whole amounts' ||
        case when old.provider = 'fapshi' then ', 100 FCFA or more.' else ', 1 or more.' end);
    end if;
    select jsonb_agg(jsonb_build_object('bundle', bundle, 'days', days, 'amount_minor', amount_minor) order by bundle, days)
      into was from train_prices where country = p_country;
    delete from train_prices where country = p_country;
    insert into train_prices (country, bundle, days, amount_minor)
    select p_country, x ->> 'bundle', (x ->> 'days')::int, (x ->> 'amount_minor')::bigint from jsonb_array_elements(p_prices) x;
    perform private.ac_audit('train.prices', 'train_shop', p_country, was, p_prices);
  end if;
  if p_default and not old.is_default then
    update train_shops set is_default = false where is_default;
    update train_shops set is_default = true where country = p_country;
    perform private.ac_audit('train.default_shop', 'train_shop', p_country, null, '{"is_default": true}'::jsonb);
  end if;
  if p_shown is not null and p_shown <> old.shown then
    update train_shops set shown = p_shown where country = p_country;
    perform private.ac_audit('train.shop_shown', 'train_shop', p_country, jsonb_build_object('shown', old.shown),
                             jsonb_build_object('shown', p_shown));
  end if;
  return public.train_admin();
end $$;

-- How people pay there: Fapshi's checkout, or the links below.
create or replace function public.train_admin_pay_by(p_country text, p_pay_by text)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare old public.train_shops;
begin
  perform private.train_staff(true);
  select * into old from train_shops where country = p_country and provider = 'fapshi' for update;
  if old.country is null or p_pay_by is null or p_pay_by not in ('checkout', 'link') then
    perform private.ac_fail(404, 'no_such_shop', 'Payment links only work where Fapshi takes the money.');
  end if;
  if old.pay_by <> p_pay_by then
    update train_shops set pay_by = p_pay_by where country = p_country;
    perform private.ac_audit('train.pay_by', 'train_shop', p_country, jsonb_build_object('pay_by', old.pay_by),
                             jsonb_build_object('pay_by', p_pay_by));
  end if;
  return public.train_admin();
end $$;

-- The link for one price, or null for none. The API has read the page first.
create or replace function public.train_admin_pay_link(p_country text, p_amount bigint, p_link text)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare was text;
begin
  perform private.train_staff(true);
  if not exists (select 1 from train_shops where country = p_country and provider = 'fapshi') then
    perform private.ac_fail(404, 'no_such_shop', 'Payment links only work where Fapshi takes the money.');
  end if;
  if not exists (select 1 from train_prices where country = p_country and amount_minor = p_amount) then
    perform private.ac_fail(400, 'no_such_price', 'Nothing costs that. Save the price first.');
  end if;
  select link_id into was from train_pay_links where country = p_country and amount_minor = p_amount for update;
  if p_link is null then
    delete from train_pay_links where country = p_country and amount_minor = p_amount;
  else
    if p_link !~ '^[0-9]{6,12}$' then
      perform private.ac_fail(400, 'bad_link', 'That isn''t a Fapshi payment link.');
    end if;
    insert into train_pay_pages (link_id, country) values (p_link, p_country) on conflict do nothing;
    insert into train_pay_links (country, amount_minor, link_id) values (p_country, p_amount, p_link)
    on conflict (country, amount_minor) do update set link_id = excluded.link_id;
  end if;
  if was is distinct from p_link then
    perform private.ac_audit('train.pay_link', 'train_shop', p_country, jsonb_build_object('amount_minor', p_amount, 'link', was),
                             jsonb_build_object('amount_minor', p_amount, 'link', p_link));
  end if;
  return public.train_admin();
end $$;

-- Give a payment nobody claimed to a customer (username or full email), as a bundle.
create or replace function public.train_admin_link_assign(p_seen bigint, p_who text, p_bundle text, p_days int)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  s     public.train_link_payments;
  shop  public.train_shops;
  u     uuid;
  p     public.payments;
  term  text := lower(btrim(ltrim(btrim(coalesce(p_who, '')), '@')));
begin
  perform private.train_staff(true);
  select * into s from train_link_payments where id = p_seen for update;
  if s.id is null or s.payment_id is not null then
    perform private.ac_fail(409, 'already_placed', 'That payment already belongs to someone.');
  end if;
  select f.id into u from profiles f left join auth.users a on a.id = f.id
   where f.kind = 'account' and (f.username = term or lower(a.email) = term) order by f.username = term desc limit 1;
  if u is null then
    perform private.ac_fail(404, 'no_such_account', 'No account has that username or email.');
  end if;
  if not exists (select 1 from train_bundles where key = p_bundle and active) or p_days is null or p_days not in (30, 365) then
    perform private.ac_fail(400, 'no_such_bundle', 'Choose the bundle and how long.');
  end if;
  select h.* into shop from train_shops h join train_pay_pages g on g.country = h.country where g.link_id = s.link_id;
  -- Their waiting order if there is one, so the page they left open opens too.
  select q.* into p from payments q join train_orders o on o.payment_id = q.id
   where o.user_id = u and o.bundle = p_bundle and o.days = p_days and q.provider = 'fapshi_link'
     and q.status in ('initialized', 'abandoned') and q.charge_minor = s.amount_minor order by q.created_at desc limit 1;
  if p.id is null then
    insert into payments (reference, provider, country, payer_id, amount_minor, currency, charge_minor, purpose)
    values ('OCH-' || upper(encode(extensions.gen_random_bytes(8), 'hex')), 'fapshi_link', shop.country, u, s.amount_minor, shop.currency,
            s.amount_minor, 'bundle') returning * into p;
    insert into train_orders (payment_id, user_id, bundle, days) values (p.id, u, p_bundle, p_days);
  end if;
  perform private.train_link_settle(s.id, p.id);
  perform private.ac_audit('train.link_assign', 'train_link_payment', s.id::text, to_jsonb(s),
                           jsonb_build_object('reference', p.reference, 'user_id', u, 'bundle', p_bundle, 'days', p_days));
  return public.train_admin();
end $$;

-- Not for a bundle: off the list. The money and the record of it stay.
create or replace function public.train_admin_link_dismiss(p_seen bigint)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
begin
  perform private.train_staff(true);
  update train_link_payments set dismissed_at = now() where id = p_seen and payment_id is null and dismissed_at is null;
  if found then
    perform private.ac_audit('train.link_dismiss', 'train_link_payment', p_seen::text, null, null);
  end if;
  return public.train_admin();
end $$;

create or replace function public.train_admin_shop(p_country text, p_on boolean)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  old public.train_shops;
begin
  perform private.train_staff(true);
  select * into old from train_shops where country = p_country and provider is not null for update;
  if old.country is null or p_on is null then
    perform private.ac_fail(404, 'no_such_shop', 'Bundles can''t be sold there yet.');
  end if;
  update train_shops set on_sale = p_on where country = p_country;
  if old.on_sale <> p_on then
    perform private.ac_audit('train.shop', 'train_shop', p_country, jsonb_build_object('on_sale', old.on_sale),
                             jsonb_build_object('on_sale', p_on));
  end if;
  return public.train_admin();
end $$;

-- -----------------------------------------------------------------------------
-- What someone has and has paid, for their account page
-- -----------------------------------------------------------------------------
create or replace function public.train_mine()
returns jsonb language plpgsql stable security definer set search_path = public, extensions as $$
declare me uuid := auth.uid();
begin
  if me is null or not exists (select 1 from profiles where id = me and kind = 'account' and closed_at is null) then
    perform private.ac_fail(401, 'sign_in', 'Sign in to see your training.');
  end if;
  return jsonb_build_object(
    -- One line for each bundle: open, or ended in the last ninety days.
    'passes', (select coalesce(jsonb_agg(jsonb_build_object('bundle', x.key, 'name', x.name, 'line', x.line, 'active', x.active, 'ends_at', x.ends_at)
                                         order by x.active desc, x.position), '[]'::jsonb)
                 from (select b.key, b.name, b.line, b.position, bool_or(private.train_grant_active(g)) as active,
                              case when not bool_or(private.train_grant_active(g) and g.ends_at is null) then max(g.ends_at) end as ends_at
                         from train_grants g join train_bundles b on b.key = g.bundle
                        where g.user_id = me and g.revoked_at is null and (g.ends_at is null or g.ends_at > now() - interval '90 days')
                        group by 1, 2, 3, 4) x),
    'payments', (select coalesce(jsonb_agg(jsonb_build_object('reference', p.reference, 'name', b.name, 'days', o.days,
                          'amount_minor', p.charge_minor, 'currency', p.currency, 'paid_at', p.paid_at,
                          'refund', (select f.status from private.academy_refunds f where f.payment_id = p.id order by f.created_at desc limit 1))
                                         order by p.paid_at desc), '[]'::jsonb)
                   from train_orders o join payments p on p.id = o.payment_id join train_bundles b on b.key = o.bundle
                  where o.user_id = me and p.paid_at is not null));
end $$;

-- -----------------------------------------------------------------------------
-- Before a pass ends, and once it has
-- -----------------------------------------------------------------------------
-- Once a day, in the morning in Cameroon. Only for time that really runs out:
-- nothing is said about a pass while another one keeps the same exercises
-- open for longer, nor about a trial of a week or less.
create or replace function private.train_pass_mail()
returns int language plpgsql security definer set search_path = public, extensions as $$
declare
  today date := (now() at time zone 'Africa/Douala')::date;
  r     record;
  n     int := 0;
begin
  for r in
    select g.id, g.user_id, g.bundle, b.name, g.ends_at, g.ends_at <= now() as ended,
           (select p.currency from train_orders o join payments p on p.id = o.payment_id where o.grant_id = g.id) as currency
      from train_grants g join train_bundles b on b.key = g.bundle
     where g.revoked_at is null and g.starts_at <= now() and g.ends_at - g.created_at > interval '7 days'
       and ((g.ends_at > now() and g.told_soon_at is null and (g.ends_at at time zone 'Africa/Douala')::date <= today + 3)
            or (g.ends_at <= now() and g.ends_at > now() - interval '3 days' and g.told_end_at is null))
       and not exists (select 1 from train_grants h join train_bundles w on w.key = h.bundle
                        where h.user_id = g.user_id and h.id <> g.id and h.revoked_at is null and h.starts_at <= now() and w.rooms @> b.rooms
                          and (h.ends_at is null or (h.ends_at, h.id) > (g.ends_at, g.id)))
     order by g.ends_at for update of g skip locked
  loop
    if r.ended then update train_grants set told_end_at = now() where id = r.id;
    else update train_grants set told_soon_at = now() where id = r.id; end if;
    insert into private.mail_outbox (kind, to_user, data)
    values (case when r.ended then 'train-ended' else 'train-ending' end, r.user_id,
            jsonb_build_object('name', r.name, 'bundle', r.bundle, 'ends_at', r.ends_at, 'currency', r.currency));
    n := n + 1;
  end loop;
  return n;
end $$;

do $$
begin
  if exists (select 1 from pg_extension where extname = 'pg_cron') then
    perform cron.schedule('ocheso-train-passes', '0 8 * * *', 'select private.train_pass_mail()');
  end if;
end $$;

-- -----------------------------------------------------------------------------
-- Who may call what
-- -----------------------------------------------------------------------------
do $$
declare f record;
begin
  for f in select p.oid::regprocedure as sig, n.nspname, p.proname
             from pg_proc p join pg_namespace n on n.oid = p.pronamespace
            where p.proname like 'train\_%' and n.nspname in ('public', 'private')
              -- train_plan.sql opens these itself: running this file alone must not close them.
              and not (n.nspname = 'public' and p.proname in ('train_sync', 'train_forget', 'train_read', 'train_read_start',
                                                              'train_read_stop', 'train_call')) loop
    execute format('revoke all on function %s from public, anon, authenticated', f.sig);
  end loop;
end $$;
grant execute on function public.train_home(date), public.train_level(text, int), public.train_shop(text, boolean),
                          public.train_code(text) to anon, authenticated;
grant execute on function public.train_finish(text, int, jsonb, date), public.train_recall(date, int), public.train_admin(text),
                          public.train_code_use(text), public.train_mine(), public.train_admin_code(text, jsonb, boolean),
                          public.train_admin_customer(uuid),
                          public.train_admin_grant(uuid, text, int, boolean, text),
                          public.train_admin_revoke(uuid), public.train_buy(text, int, text), public.train_payment(text),
                          public.train_admin_refund(uuid), public.train_admin_refund_sent(uuid),
                          public.train_admin_shop(text, boolean), public.train_admin_pay_by(text, text),
                          public.train_admin_pay_link(text, bigint, text), public.train_admin_link_dismiss(bigint),
                          public.train_admin_link_assign(bigint, text, text, int),
                          public.train_admin_pricing(text, jsonb, boolean, boolean) to authenticated;
