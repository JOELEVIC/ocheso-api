-- =============================================================================
-- Train's plan: a player's own games, their mistakes, and the practice on them
-- =============================================================================
-- Applied after train.sql (db/apply.sh), idempotent. Until December 2026 all of
-- this lived in one browser. Signed in, it is kept here, so a session begun on
-- a phone is finished on a laptop. Without an account nothing is sent.
--
--   train_books      whose games these are, and the seven days being worked on
--   train_games      each game read: moves, evaluations, clocks
--   train_mistakes   each mistake in them, as a position to practise
--   train_reviews    how often it was tried, and when it comes back
--   train_days       positions tried and solved, day by day (the streak)
--   train_answers    answers already counted, so one sent twice counts once
--   train_reads      a request to read someone's games on our server
--   train_read_games games waiting for the engine
--   train_read_days  what each player used per day, and the processor time
--
-- Every row carries the revision that last changed it. A device names the one
-- it has seen and gets what is newer (train_sync). Answers are sent as events,
-- not totals, so two devices offline at once both count.
-- =============================================================================

create table if not exists public.train_books (
  user_id     uuid primary key references public.profiles(id) on delete cascade,
  id          uuid not null,               -- made by the device that began it
  source      text not null check (source in ('lichess', 'chesscom')),
  username    text not null check (username ~ '^[A-Za-z0-9_-]{2,30}$'),
  scope       jsonb not null default '{"count": 20, "pace": "all"}'::jsonb,
  built_at    timestamptz,
  course      jsonb check (octet_length(course::text) <= 4096),
  rev         bigint not null default 1,
  created_at  timestamptz not null default now()
);
create table if not exists public.train_games (
  user_id  uuid not null references public.train_books(user_id) on delete cascade,
  id       text not null check (id ~ '^[A-Za-z0-9]{4,20}$'),
  at       bigint not null,                -- when it ended, in seconds
  record   jsonb not null check (octet_length(record::text) <= 16384),
  rev      bigint not null,
  primary key (user_id, id)
);
create index if not exists train_games_at on public.train_games (user_id, at desc);
create table if not exists public.train_mistakes (
  user_id  uuid not null references public.train_books(user_id) on delete cascade,
  id       text not null check (id ~ '^[A-Za-z0-9]{4,20}-[0-9]{1,4}$'),
  at       bigint not null default 0,      -- its game's
  puzzle   jsonb not null check (octet_length(puzzle::text) <= 4096),
  rev      bigint not null,
  primary key (user_id, id)
);
create table if not exists public.train_reviews (
  user_id  uuid not null,
  id       text not null,
  box      int not null check (box between 0 and 4),
  due      date not null,
  seen     int not null check (seen >= 0),
  solved   int not null check (solved between 0 and seen),
  rev      bigint not null,
  primary key (user_id, id),
  foreign key (user_id, id) references public.train_mistakes(user_id, id) on delete cascade
);
create table if not exists public.train_days (
  user_id  uuid not null references public.train_books(user_id) on delete cascade,
  day      date not null,
  tried    int not null check (tried between 0 and 100000),
  solved   int not null check (solved between 0 and tried),
  rev      bigint not null,
  primary key (user_id, day)
);
create table if not exists public.train_answers (
  user_id  uuid not null references public.train_books(user_id) on delete cascade,
  id       uuid not null,
  at       timestamptz not null default now(),
  primary key (user_id, id)
);

create table if not exists public.train_reads (
  id          uuid primary key default gen_random_uuid(),
  user_id     uuid not null references public.profiles(id) on delete cascade,
  book        uuid not null,
  want        int not null check (want between 1 and 200),
  pace        text not null check (pace in ('all', 'bullet', 'blitz', 'rapid', 'daily')),
  -- finding: the site hasn't been asked yet. resting: today's share is used.
  status      text not null default 'finding' check (status in ('finding', 'reading', 'resting', 'done', 'failed', 'stopped')),
  problem     text,
  total       int not null default 0,
  done        int not null default 0,
  mistakes    int not null default 0,
  tries       int not null default 0,      -- failures in a row
  lease       uuid,
  lease_until timestamptz,
  next_at     timestamptz not null default now(),
  created_at  timestamptz not null default now(),
  finished_at timestamptz
);
create unique index if not exists train_reads_one on public.train_reads (user_id) where status in ('finding', 'reading', 'resting');
create index if not exists train_reads_open on public.train_reads (next_at) where status in ('finding', 'reading', 'resting');
create table if not exists public.train_read_games (
  read_id  uuid not null references public.train_reads(id) on delete cascade,
  pos      int not null,
  id       text not null,
  game     jsonb not null check (octet_length(game::text) <= 16384),
  tries    int not null default 0,
  primary key (read_id, id)
);
create table if not exists public.train_read_days (
  user_id  uuid not null references public.profiles(id) on delete cascade,
  day      date not null,
  games    int not null default 0,
  cpu_ms   bigint not null default 0,      -- the engine's own processor time
  primary key (user_id, day)
);

-- Reading on the server costs money, so it is off until tick_url says where
-- the reader is, and it has two ceilings: games a player a day (more with a
-- bundle), and in all.
create table if not exists private.train_read_settings (
  id          boolean primary key default true check (id),
  tick_url    text check (tick_url ~ '^https?://'),
  free_day    int not null default 10 check (free_day between 1 and 200),
  bundle_day  int not null default 50 check (bundle_day between 1 and 200),
  all_day     int not null default 2000 check (all_day >= 0)
);
-- Until 27 Dec 2026 everyone had the same 20 a day, in player_day.
do $$
begin
  if exists (select 1 from information_schema.columns where table_schema = 'private' and table_name = 'train_read_settings' and column_name = 'player_day') then
    alter table private.train_read_settings add column free_day int not null default 10 check (free_day between 1 and 200);
    alter table private.train_read_settings rename column player_day to bundle_day;
    alter table private.train_read_settings alter column bundle_day set default 50;
    update private.train_read_settings set bundle_day = 50;
  end if;
end $$;
insert into private.train_read_settings default values on conflict do nothing;
revoke all on private.train_read_settings from public, anon, authenticated;

do $$
declare t text;
begin
  foreach t in array array['train_books', 'train_games', 'train_mistakes', 'train_reviews', 'train_days', 'train_answers',
                          'train_reads', 'train_read_games', 'train_read_days'] loop
    execute format('alter table public.%I enable row level security', t);
    execute format('revoke all on public.%I from public, anon, authenticated', t);
  end loop;
end $$;

-- -----------------------------------------------------------------------------
-- Saving
-- -----------------------------------------------------------------------------
create or replace function private.train_steps() returns int[] language sql immutable as $$ select '{1,3,7,14,30}'::int[] $$;

-- Games and their mistakes, from a device or from our own reader. A game seen
-- before is left as it was: it doesn't change once it is over. Keeps the newest
-- 300 games and 1500 mistakes; one being practised always stays. The devices
-- keep the same numbers (site lib/train.ts), so nothing says what was dropped.
create or replace function private.train_keep(p_user uuid, p_games jsonb, p_puzzles jsonb, p_rev bigint)
returns void language plpgsql security definer set search_path = public, extensions as $$
begin
  if exists (select 1 from jsonb_array_elements(coalesce(p_games, '[]')) g where g ->> 'url' !~ '^https://(lichess\.org|www\.chess\.com)/')
     or exists (select 1 from jsonb_array_elements(coalesce(p_puzzles, '[]')) p where p ->> 'gameUrl' !~ '^https://(lichess\.org|www\.chess\.com)/') then
    perform private.ac_fail(400, 'invalid', 'A game has to link to Lichess or Chess.com.');
  end if;
  insert into train_games (user_id, id, at, record, rev)
  select p_user, g ->> 'id', (g ->> 'at')::bigint, g, p_rev from jsonb_array_elements(coalesce(p_games, '[]')) g
  on conflict do nothing;
  insert into train_mistakes (user_id, id, at, puzzle, rev)
  select p_user, p ->> 'id', coalesce(g.at, 0), p, p_rev
    from jsonb_array_elements(coalesce(p_puzzles, '[]')) p
    left join train_games g on g.user_id = p_user and g.id = split_part(p ->> 'id', '-', 1)
  on conflict do nothing;
  delete from train_games where user_id = p_user and id in
    (select id from train_games where user_id = p_user order by at desc, id offset 300);
  delete from train_mistakes where user_id = p_user and id in
    (select m.id from train_mistakes m where m.user_id = p_user
        and not exists (select 1 from train_reviews r where r.user_id = p_user and r.id = m.id)
      order by m.at desc, m.id offset 1500);
end $$;

-- A plan let go, with whatever was being read for it.
create or replace function private.train_drop(p_user uuid)
returns void language plpgsql security definer set search_path = public, extensions as $$
begin
  update train_reads set status = 'stopped', finished_at = now(), lease = null, lease_until = null
   where user_id = p_user and status in ('finding', 'reading', 'resting');
  delete from train_read_games g using train_reads r where r.id = g.read_id and r.user_id = p_user;
  delete from train_books where user_id = p_user;
end $$;

-- What a device has that we don't, then what we have that it doesn't.
--   p_book   the plan it holds, as it last heard; null when it has never synced
--   p_since  the revision it has seen
--   p_push   {start: {id, source, username, replace}, scope, built_at, games,
--             puzzles, reviews, days, answers, course}; `start` offers a plan
--             made on that device before it was signed in
-- Answers: {plan, rev, whole, games, puzzles, reviews, days}. `whole` means
-- replace what you have. {clash} means the account holds someone else's games:
-- nothing was saved, and the player has to choose.
create or replace function public.train_sync(p_book uuid default null, p_since bigint default 0, p_push jsonb default '{}'::jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me     uuid := auth.uid();
  b      public.train_books;
  start  jsonb := p_push -> 'start';
  since  bigint := greatest(coalesce(p_since, 0), 0);
  whole  boolean := false;
  steps  int[] := private.train_steps();
  a      jsonb;
  d      date;
  ok     boolean;
  r      public.train_reviews;
  fresh  uuid;
  utc    date := (now() at time zone 'utc')::date;
begin
  if me is null then
    perform private.ac_fail(401, 'sign_in', 'Sign in to keep your plan on your account.');
  end if;
  perform private.throttle('train-sync:' || me, 240, 60);
  if octet_length(p_push::text) > 4000000 then
    perform private.ac_fail(413, 'too_large', 'That is too much at once.');
  end if;
  perform 1 from profiles where id = me and closed_at is null for share;
  if not found then
    perform private.ac_fail(401, 'account_closed', 'This account is closed.');
  end if;
  select * into b from train_books where user_id = me for update;

  if start is not null and jsonb_typeof(start) = 'object' then
    if b.id is not null and b.id <> (start ->> 'id')::uuid
       and (b.source <> start ->> 'source' or lower(b.username) <> lower(start ->> 'username')) then
      if not coalesce((start ->> 'replace')::boolean, false) then
        return jsonb_build_object('clash', jsonb_build_object('source', b.source, 'username', b.username,
          'games', (select count(*) from train_games where user_id = me),
          'last', (select max(day) from train_days where user_id = me)));
      end if;
      perform private.train_drop(me);
      b := null;
    end if;
    if b.id is null then
      insert into train_books (user_id, id, source, username) values (me, (start ->> 'id')::uuid, start ->> 'source', start ->> 'username')
      on conflict (user_id) do nothing returning * into b;
      if b.id is null then
        perform private.ac_fail(409, 'busy', 'Another device is saving. Try again.');
      end if;
    end if;
    since := 0;
    whole := true;
  elsif b.id is null then
    return jsonb_build_object('plan', null);
  elsif p_book is distinct from b.id then
    -- The account moved on to other games. What this device adds belongs to the old ones.
    p_push := '{}'::jsonb;
    since := 0;
    whole := true;
  end if;

  if p_push - 'start' <> '{}'::jsonb then
    update train_books set rev = rev + 1,
           scope = coalesce(p_push -> 'scope', scope),
           built_at = greatest(built_at, (p_push ->> 'built_at')::timestamptz),
           course = case when p_push ? 'course' then nullif(p_push -> 'course', 'null'::jsonb) else course end
     where user_id = me returning * into b;
    perform private.train_keep(me, p_push -> 'games', p_push -> 'puzzles', b.rev);
    -- History from before the account: the fuller one wins, nothing is added twice.
    insert into train_reviews (user_id, id, box, due, seen, solved, rev)
    select me, k, (v ->> 'box')::int, (v ->> 'due')::date, (v ->> 'seen')::int, (v ->> 'right')::int, b.rev
      from jsonb_each(coalesce(p_push -> 'reviews', '{}')) x(k, v)
     where exists (select 1 from train_mistakes m where m.user_id = me and m.id = k)
    on conflict (user_id, id) do update set box = excluded.box, due = excluded.due, seen = excluded.seen,
                                            solved = excluded.solved, rev = excluded.rev
      where excluded.seen > train_reviews.seen;
    insert into train_days (user_id, day, tried, solved, rev)
    select me, k::date, (v ->> 'tried')::int, (v ->> 'right')::int, b.rev
      from jsonb_each(coalesce(p_push -> 'days', '{}')) x(k, v) where k::date <= utc + 1
    on conflict (user_id, day) do update set tried = excluded.tried, solved = excluded.solved, rev = excluded.rev
      where excluded.tried > train_days.tried;
    for a in select x from jsonb_array_elements(coalesce(p_push -> 'answers', '[]')) x loop
      fresh := null;
      insert into train_answers (user_id, id) values (me, (a ->> 'id')::uuid) on conflict do nothing returning id into fresh;
      continue when fresh is null;
      ok := (a ->> 'right')::boolean;
      -- The player's own day. Offline answers may arrive weeks later.
      d := (a ->> 'day')::date;
      if d is null or d not between utc - 60 and utc + 1 then d := utc; end if;
      insert into train_days as t (user_id, day, tried, solved, rev) values (me, d, 1, ok::int, b.rev)
      on conflict (user_id, day) do update set tried = t.tried + 1, solved = t.solved + ok::int, rev = b.rev;
      if exists (select 1 from train_mistakes m where m.user_id = me and m.id = a ->> 'puzzle') then
        select * into r from train_reviews where user_id = me and id = a ->> 'puzzle';
        r.box := case when ok then least(coalesce(r.box, 0) + 1, cardinality(steps) - 1) else 0 end;
        insert into train_reviews as t (user_id, id, box, due, seen, solved, rev)
        values (me, a ->> 'puzzle', r.box, d + case when ok then steps[r.box + 1] else 1 end, 1, ok::int, b.rev)
        on conflict (user_id, id) do update set box = excluded.box, due = excluded.due, seen = t.seen + 1,
                                                solved = t.solved + ok::int, rev = b.rev;
      end if;
    end loop;
    delete from train_answers where user_id = me and at < now() - interval '90 days';
  end if;

  return jsonb_build_object(
    'plan', jsonb_build_object('id', b.id, 'source', b.source, 'username', b.username, 'scope', b.scope,
                               'built_at', coalesce(b.built_at, b.created_at), 'course', b.course),
    'rev', b.rev, 'whole', whole,
    'games', coalesce((select jsonb_agg(record order by at desc) from train_games where user_id = me and rev > since), '[]'::jsonb),
    'puzzles', coalesce((select jsonb_agg(puzzle) from train_mistakes where user_id = me and rev > since), '[]'::jsonb),
    'reviews', coalesce((select jsonb_object_agg(id, jsonb_build_object('box', box, 'due', due, 'seen', seen, 'right', solved))
                           from train_reviews where user_id = me and rev > since), '{}'::jsonb),
    'days', coalesce((select jsonb_object_agg(day, jsonb_build_object('tried', tried, 'right', solved))
                        from train_days where user_id = me and rev > since), '{}'::jsonb));
exception
  when invalid_text_representation or invalid_datetime_format or datetime_field_overflow or check_violation
    or not_null_violation or numeric_value_out_of_range or invalid_parameter_value or cardinality_violation then
    perform private.ac_fail(400, 'invalid', 'That plan could not be read.');
    return null;
end $$;

-- Lets the plan go: another username, or starting over.
create or replace function public.train_forget()
returns void language plpgsql security definer set search_path = public, extensions as $$
begin
  if auth.uid() is null then perform private.ac_fail(401, 'sign_in', 'Sign in first.'); end if;
  perform private.train_drop(auth.uid());
end $$;

-- -----------------------------------------------------------------------------
-- Reading games on our server (agents/reading.py does the reading)
-- -----------------------------------------------------------------------------
create or replace function private.train_read_view(r public.train_reads)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select jsonb_build_object('status', r.status, 'problem', r.problem, 'want', r.want, 'pace', r.pace, 'total', r.total,
    'done', r.done, 'mistakes', r.mistakes, 'next_at', case when r.status = 'resting' then r.next_at end, 'started_at', r.created_at)
$$;

-- What someone may have read: {day, most}, games a day and the furthest back.
-- Any running bundle raises both.
create or replace function private.train_read_share(p_user uuid)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select case when exists (select 1 from train_grants g where g.user_id = p_user and private.train_grant_active(g))
              then jsonb_build_object('day', s.bundle_day, 'most', 200)
              else jsonb_build_object('day', s.free_day, 'most', s.free_day) end
    from private.train_read_settings s
$$;
revoke all on function private.train_read_share(uuid) from public, anon, authenticated;

create or replace function public.train_read()
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select jsonb_build_object(
    'open', (select tick_url is not null from private.train_read_settings), 'a_day', (private.train_read_share(auth.uid()) ->> 'day')::int,
    'most', (private.train_read_share(auth.uid()) ->> 'most')::int,
    'read', (select private.train_read_view(r) from train_reads r where r.user_id = auth.uid() order by r.created_at desc limit 1))
$$;

create or replace function private.train_read_left(p_user uuid)
returns int language sql stable security definer set search_path = public, extensions as $$
  select greatest(0, least(
    (private.train_read_share(p_user) ->> 'day')::int - coalesce((select games from train_read_days where user_id = p_user and day = (now() at time zone 'utc')::date), 0),
    s.all_day - coalesce((select sum(games) from train_read_days where day = (now() at time zone 'utc')::date), 0)))::int
    from private.train_read_settings s
$$;

create or replace function private.train_read_kick()
returns bigint language plpgsql security definer set search_path = public, extensions as $$
declare
  url text := (select tick_url from private.train_read_settings);
  b   jsonb;
begin
  if url is null or not exists (select 1 from train_reads where status in ('finding', 'reading', 'resting') and next_at <= now()
                                   and coalesce(lease_until, '-infinity') < now()) then
    return null;
  end if;
  b := jsonb_build_object('kind', 'train-tick', 'ts', extract(epoch from now())::bigint, 'nonce', encode(extensions.gen_random_bytes(12), 'hex'));
  return net.http_post(url := url, body := b,
    headers := jsonb_build_object('Content-Type', 'application/json',
      'X-Ocheso-Tick', encode(extensions.hmac(b::text, private.derived_key('ocheso:v1:train-tick'), 'sha256'), 'hex')),
    timeout_milliseconds := 60000);
end $$;

-- Starts reading the newest games, as many as this person may. One read at a
-- time each.
create or replace function public.train_read_start(p_source text, p_username text, p_want int, p_pace text, p_replace boolean default false)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me uuid := auth.uid();
  b  public.train_books;
  r  public.train_reads;
  n  int := least(p_want, (private.train_read_share(me) ->> 'most')::int);
begin
  if me is null then perform private.ac_fail(401, 'sign_in', 'Sign in and we read your games for you.'); end if;
  if (select tick_url from private.train_read_settings) is null then
    perform private.ac_fail(409, 'not_open', 'Reading on our side isn''t open yet.');
  end if;
  perform private.throttle('train-read:' || me, 20, 3600);
  perform 1 from profiles where id = me and closed_at is null for share;
  if not found then perform private.ac_fail(401, 'account_closed', 'This account is closed.'); end if;
  if p_source is null or p_source not in ('lichess', 'chesscom') or p_username is null or p_username !~ '^[A-Za-z0-9_-]{2,30}$' then
    perform private.ac_fail(400, 'invalid_username', 'Enter your username exactly as it is on the site.');
  end if;
  select * into b from train_books where user_id = me for update;
  if b.id is not null and (b.source <> p_source or lower(b.username) <> lower(p_username)) then
    if not coalesce(p_replace, false) then
      perform private.ac_fail(409, 'other_plan', format('Your account has a plan from %s''s games. Reading someone else''s replaces it.', b.username));
    end if;
    perform private.train_drop(me);
    b := null;
  end if;
  if b.id is null then
    insert into train_books (user_id, id, source, username, scope)
    values (me, gen_random_uuid(), p_source, p_username, jsonb_build_object('count', n, 'pace', p_pace)) returning * into b;
  elsif exists (select 1 from train_reads where user_id = me and status in ('finding', 'reading', 'resting')) then
    perform private.ac_fail(409, 'reading', 'We''re reading your games already.');
  else
    update train_books set rev = rev + 1, scope = jsonb_build_object('count', n, 'pace', p_pace) where user_id = me;
  end if;
  insert into train_reads (user_id, book, want, pace) values (me, b.id, n, p_pace) returning * into r;
  perform private.train_read_kick();
  return private.train_read_view(r);
end $$;

-- Stops after the game being read. What is read stays.
create or replace function public.train_read_stop()
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
begin
  if auth.uid() is null then perform private.ac_fail(401, 'sign_in', 'Sign in first.'); end if;
  update train_reads set status = 'stopped', finished_at = now(), lease = null, lease_until = null
   where user_id = auth.uid() and status in ('finding', 'reading', 'resting');
  delete from train_read_games g using train_reads r where r.id = g.read_id and r.user_id = auth.uid() and r.status = 'stopped';
  return public.train_read();
end $$;

-- The reader asks for work: a read whose games aren't found yet, or its next
-- game. {lease}: null for a new caller, else the read it already holds.
-- One request at a time to each site: while one read is being found, others on
-- the same site wait.
create or replace function private.train_read_next(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  held uuid := (body ->> 'lease')::uuid;
  r    public.train_reads;
  b    public.train_books;
  g    public.train_read_games;
begin
  perform pg_advisory_xact_lock(hashtext('ocheso:train-read'));
  if held is not null then
    select * into r from train_reads where lease = held and status in ('finding', 'reading') for update;
    if r.id is null then return jsonb_build_object('work', null); end if;
  else
    select x.* into r from train_reads x join train_books k on k.user_id = x.user_id
     where x.status in ('finding', 'reading', 'resting') and x.next_at <= now() and coalesce(x.lease_until, '-infinity') < now()
       and (exists (select 1 from train_read_games q where q.read_id = x.id) or not exists (
         select 1 from train_reads y join train_books j on j.user_id = y.user_id
          where y.status = 'finding' and y.lease_until > now() and j.source = k.source))
     order by x.next_at limit 1 for update of x skip locked;
    if r.id is null then return jsonb_build_object('work', null); end if;
    held := gen_random_uuid();
  end if;
  select * into b from train_books where user_id = r.user_id;
  -- A game that broke the reader three times is passed over.
  delete from train_read_games where read_id = r.id and tries >= 3;
  select * into g from train_read_games where read_id = r.id order by pos limit 1 for update;
  if g.id is null and r.total > 0 then
    update train_reads set status = 'done', finished_at = now(), lease = null, lease_until = null where id = r.id;
    return jsonb_build_object('work', null, 'finished', true);
  end if;
  if private.train_read_left(r.user_id) = 0 then
    update train_reads set status = 'resting', lease = null, lease_until = null,
           next_at = ((now() at time zone 'utc')::date + 1)::timestamp at time zone 'utc' + interval '5 minutes' where id = r.id;
    return jsonb_build_object('work', null);
  end if;
  update train_reads set lease = held, lease_until = now() + interval '90 seconds',
         status = case when g.id is null then 'finding' else 'reading' end where id = r.id;
  if g.id is null then
    return jsonb_build_object('work', 'find', 'lease', held, 'source', b.source, 'username', b.username, 'want', r.want, 'pace', r.pace,
      'have', coalesce((select jsonb_agg(id) from train_games where user_id = r.user_id), '[]'::jsonb));
  end if;
  update train_read_games set tries = tries + 1 where read_id = r.id and id = g.id;
  return jsonb_build_object('work', 'read', 'lease', held, 'game', g.game);
end $$;

-- The games found: ones the site had analysed come already read ({games,
-- puzzles}), the rest wait for the engine ({waiting}, newest first).
create or replace function private.train_read_found(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  r public.train_reads;
  v bigint;
  n int := jsonb_array_length(coalesce(body -> 'games', '[]'));
begin
  select * into r from train_reads where lease = (body ->> 'lease')::uuid and status = 'finding' for update;
  if r.id is null then return jsonb_build_object('ok', false); end if;
  update train_books set rev = rev + 1, username = case when lower(username) = lower(body ->> 'name') then body ->> 'name' else username end,
         built_at = case when n > 0 then now() else built_at end where user_id = r.user_id returning rev into v;
  perform private.train_keep(r.user_id, body -> 'games', body -> 'puzzles', v);
  insert into train_read_games (read_id, pos, id, game)
  select r.id, o, g ->> 'id', g from jsonb_array_elements(coalesce(body -> 'waiting', '[]')) with ordinality x(g, o) on conflict do nothing;
  update train_reads set status = 'reading', tries = 0, total = n + jsonb_array_length(coalesce(body -> 'waiting', '[]')), done = n,
         mistakes = jsonb_array_length(coalesce(body -> 'puzzles', '[]')) where id = r.id;
  return jsonb_build_object('ok', true);
end $$;

-- One game read: {lease, game, puzzles, cpu_ms}.
create or replace function private.train_read_done(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  r public.train_reads;
  v bigint;
begin
  select * into r from train_reads where lease = (body ->> 'lease')::uuid and status = 'reading' for update;
  if r.id is null then return jsonb_build_object('ok', false); end if;
  delete from train_read_games where read_id = r.id and id = body #>> '{game,id}';
  if not found then return jsonb_build_object('ok', false); end if;
  update train_books set rev = rev + 1, built_at = now() where user_id = r.user_id returning rev into v;
  perform private.train_keep(r.user_id, jsonb_build_array(body -> 'game'), body -> 'puzzles', v);
  update train_reads set done = done + 1, tries = 0, mistakes = mistakes + jsonb_array_length(coalesce(body -> 'puzzles', '[]')) where id = r.id;
  insert into train_read_days as t (user_id, day, games, cpu_ms)
  values (r.user_id, (now() at time zone 'utc')::date, 1, (body ->> 'cpu_ms')::bigint)
  on conflict (user_id, day) do update set games = t.games + 1, cpu_ms = t.cpu_ms + excluded.cpu_ms;
  return jsonb_build_object('ok', true);
end $$;

-- {lease, problem, final}: the site had nothing (final), or something broke
-- and is tried again, a little later each time.
create or replace function private.train_read_failed(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare r public.train_reads;
begin
  select * into r from train_reads where lease = (body ->> 'lease')::uuid and status in ('finding', 'reading') for update;
  if r.id is null then return jsonb_build_object('ok', false); end if;
  if coalesce((body ->> 'final')::boolean, false) or r.tries >= 4 then
    update train_reads set status = 'failed', problem = left(body ->> 'problem', 40), finished_at = now(), lease = null, lease_until = null where id = r.id;
    delete from train_read_games where read_id = r.id;
    -- A plan with no games is no plan.
    delete from train_books b where b.user_id = r.user_id and not exists (select 1 from train_games g where g.user_id = r.user_id);
  else
    update train_reads set tries = tries + 1, problem = left(body ->> 'problem', 40), lease = null, lease_until = null,
           next_at = now() + make_interval(mins => power(3, r.tries)::int) where id = r.id;
  end if;
  return jsonb_build_object('ok', true);
end $$;

-- The reader is out of time: hand the read back and knock again at once.
create or replace function private.train_read_pause(body jsonb)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
begin
  update train_reads set lease = null, lease_until = null where lease = (body ->> 'lease')::uuid;
  perform private.train_read_kick();
  return jsonb_build_object('ok', true);
end $$;

create or replace function public.train_call(p_payload text, p_sig text)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  body jsonb := private.machine_request(p_payload, p_sig, p_payload::jsonb ->> 'kind');
begin
  case body ->> 'kind'
    when 'tr-next' then return private.train_read_next(body);
    when 'tr-found' then return private.train_read_found(body);
    when 'tr-done' then return private.train_read_done(body);
    when 'tr-failed' then return private.train_read_failed(body);
    when 'tr-pause' then return private.train_read_pause(body);
    else raise exception 'that request is for something else' using errcode = '28000';
  end case;
end $$;

do $$
declare f regprocedure;
begin
  for f in select p.oid::regprocedure from pg_proc p join pg_namespace n on n.oid = p.pronamespace
            where n.nspname = 'private' and p.proname in ('train_steps', 'train_keep', 'train_drop', 'train_read_view', 'train_read_left', 'train_read_kick',
              'train_read_next', 'train_read_found', 'train_read_done', 'train_read_failed', 'train_read_pause') loop
    execute format('revoke all on function %s from public, anon, authenticated', f);
  end loop;
end $$;
revoke all on function public.train_sync(uuid, bigint, jsonb) from public, anon;
revoke all on function public.train_forget() from public, anon;
revoke all on function public.train_read() from public, anon;
revoke all on function public.train_read_start(text, text, int, text, boolean) from public, anon;
revoke all on function public.train_read_stop() from public, anon;
revoke all on function public.train_call(text, text) from public;
grant execute on function public.train_sync(uuid, bigint, jsonb) to authenticated;
grant execute on function public.train_forget() to authenticated;
grant execute on function public.train_read() to authenticated;
grant execute on function public.train_read_start(text, text, int, text, boolean) to authenticated;
grant execute on function public.train_read_stop() to authenticated;
grant execute on function public.train_call(text, text) to anon, authenticated;

-- A knock that was lost, a read that rested, a reader that died: once a minute.
do $$
begin
  if exists (select 1 from pg_extension where extname = 'pg_cron') then
    perform cron.schedule('ocheso-train-read', '* * * * *', 'select private.train_read_kick()');
  end if;
end $$;
