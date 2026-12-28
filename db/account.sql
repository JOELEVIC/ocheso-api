-- =============================================================================
-- Deleting an account
-- =============================================================================
-- Applied last (db/apply.sh), idempotent.
--
-- What goes: the sign-in, name, username, picture, country, training, linked
-- ratings, goals, homework, lesson messages, agents, bundle time, uploaded
-- files. What stays, with no name on it: games other people played too, and
-- payments with what they bought, which the law has us keep. The profile row
-- stays as "Deleted player" to hold those together.
--
-- It is refused, with the reason, while someone else depends on the account:
-- a lesson to come, money owed either way, an event or an organisation to run.
-- =============================================================================

create table if not exists private.account_files (
  path        text primary key,             -- in the bucket academy-private
  request_id  bigint,
  asked_at    timestamptz,
  at          timestamptz not null default now()
);
revoke all on private.account_files from public, anon, authenticated;

create or replace function private.account_blocks(p_user uuid)
returns jsonb language sql stable security definer set search_path = public, extensions as $$
  select coalesce(jsonb_agg(jsonb_build_object('code', code, 'what', what) order by n), '[]'::jsonb) from (
    select 1 n, 'staff' code, 'You''re Ocheso staff. Ask an admin to take your staff role away first.' what
     where exists (select 1 from academy_staff where user_id = p_user)
    union all
    select 2, 'owns_org', format('You own %s. Hand it to someone else first.', string_agg(o.name, ', ' order by o.name))
      from org_members m join organizations o on o.id = m.org_id where m.user_id = p_user and m.role = 'owner' having count(*) > 0
    union all
    select 3, 'runs_event', format('You run %s. Finish it, or take it back to a draft, first.', string_agg(title, ', ' order by starts_at))
      from tournaments where owner_id = p_user and status in ('registration', 'live') having count(*) > 0
    union all
    select 4, 'in_game', 'You''re in a game. Finish it first.'
     where exists (select 1 from games where p_user in (white_id, black_id) and status = 'live')
    union all
    select 5, 'lessons', 'You have a lesson that is booked or not settled yet. Cancel it, or wait until it''s settled.'
     where exists (select 1 from lessons where p_user in (coach_id, student_id)
                      and (status in ('booked', 'completed', 'disputed') or (status = 'held' and hold_until > now())))
    union all
    select 6, 'money', 'There is money on your account: lesson credit, or earnings not paid out. Use it, or write to us, first.'
     where exists (select 1 from private.ledger_accounts a join private.ledger_entries e on e.account_id = a.id
                    where a.owner_id = p_user and a.kind in ('student_credit', 'coach_payable')
                    group by a.id having sum(e.amount_minor) <> 0)
        or exists (select 1 from payouts where coach_id = p_user and status in ('queued', 'pending'))
        or exists (select 1 from private.academy_refunds f join payments p on p.id = f.payment_id
                    where p.payer_id = p_user and f.status in ('pending', 'sent'))
    union all
    select 7, 'paying', 'A payment you started is still open. Try again in an hour.'
     where exists (select 1 from payments where payer_id = p_user and status = 'initialized' and created_at > now() - interval '1 hour')
  ) b
$$;

-- What deleting would do, for the page that asks.
create or replace function public.account_deletion()
returns jsonb language plpgsql stable security definer set search_path = public, extensions as $$
declare me uuid := auth.uid();
begin
  if me is null or not exists (select 1 from profiles where id = me and closed_at is null) then
    perform private.ac_fail(401, 'sign_in', 'Sign in to delete your account.');
  end if;
  return jsonb_build_object(
    'blocks', private.account_blocks(me),
    'streak_days', (select count(*) from train_days where user_id = me and tried > 0),
    'games', (select count(*) from train_games where user_id = me),
    'played', (select count(*) from games where me in (white_id, black_id) and status = 'finished'),
    'payments', (select count(*) from payments where payer_id = me and status in ('success', 'refunded_part', 'refunded')),
    'bundles', coalesce((select jsonb_agg(jsonb_build_object('name', b.name, 'ends_at', g.ends_at) order by g.ends_at)
                           from train_grants g join train_bundles b on b.key = g.bundle
                          where g.user_id = me and private.train_grant_active(g)), '[]'::jsonb));
end $$;

-- Files wait here until Storage says they are gone (its own API: a delete in
-- SQL would leave the file behind).
create or replace function private.account_files_purge()
returns int language plpgsql security definer set search_path = public, extensions as $$
declare
  key  text := private.ac_secret('academy_storage_key');
  base text := private.ac_secret('academy_storage_url');
  f    record;
  n    int := 0;
begin
  delete from private.mail_outbox where kind = 'account-deleted' and sent_at < now() - interval '7 days';
  delete from private.account_files a using net._http_response r
   where r.id = a.request_id and (r.status_code between 200 and 299 or r.status_code = 404);
  if key is null or base is null or base !~ '^https://\S+$' then return 0; end if;
  for f in select path from private.account_files where asked_at is null or asked_at < now() - interval '1 hour' order by at limit 100 loop
    update private.account_files set asked_at = now(), request_id = net.http_delete(
      url := rtrim(base, '/') || '/storage/v1/object/academy-private/' || f.path,
      headers := jsonb_build_object('Authorization', 'Bearer ' || key, 'apikey', key)) where path = f.path;
    n := n + 1;
  end loop;
  return n;
end $$;

create or replace function public.account_delete(p_confirm text)
returns jsonb language plpgsql security definer set search_path = public, extensions as $$
declare
  me     uuid := auth.uid();
  mail   text;
  blocks jsonb;
begin
  if me is null then perform private.ac_fail(401, 'sign_in', 'Sign in to delete your account.'); end if;
  perform private.throttle('account-delete:' || me, 10, 3600);
  if p_confirm is distinct from 'DELETE' then
    perform private.ac_fail(400, 'confirm', 'Type DELETE to confirm.');
  end if;
  perform 1 from profiles where id = me and closed_at is null for update;
  if not found then perform private.ac_fail(401, 'account_closed', 'This account is closed already.'); end if;
  blocks := private.account_blocks(me);
  if blocks <> '[]'::jsonb then
    perform private.ac_fail(409, blocks #>> '{0,code}', blocks #>> '{0,what}');
  end if;
  select lower(email) into mail from auth.users where id = me;

  -- First, so that everything after this sees a closed account.
  update profiles set closed_at = now(), username = null, display_name = 'Deleted player', avatar_url = null, country = null,
         chess_rating = 1500, checkers_rating = 1500 where id = me;

  -- Training. A bundle that was paid for keeps its row, ended: it is part of the payment.
  perform private.train_drop(me);
  delete from train_reads where user_id = me;
  delete from train_runs where user_id = me;
  delete from train_plans where user_id = me;
  delete from train_recalls where user_id = me;
  delete from train_code_uses where user_id = me;
  -- (train_read_days stays: how many games were read that day, for the shared ceiling.)
  update train_grants set revoked_at = coalesce(revoked_at, now()), note = null where user_id = me;
  delete from train_grants g where g.user_id = me and not exists (select 1 from train_orders o where o.grant_id = g.id);

  -- Files, before the rows that name them. Everything of theirs is in their own folder.
  insert into private.account_files (path) select name from storage.objects
   where bucket_id = 'academy-private' and starts_with(name, me::text || '/') on conflict do nothing;

  -- The academy.
  delete from academy_waitlist where profile_id = me;
  delete from rating_flags where profile_id = me;
  delete from goals where profile_id = me;
  delete from guide_progress where profile_id = me;
  delete from linked_ratings where profile_id = me;
  delete from rating_history where profile_id = me;
  delete from ocheso_ratings where profile_id = me;
  delete from ocheso_index where profile_id = me;
  delete from homework where student_id = me;
  delete from lesson_messages where me in (coach_id, student_id);
  delete from lesson_boards b using lessons l where l.id = b.lesson_id and me in (l.coach_id, l.student_id);
  update lesson_reviews r set text = null from lessons l where l.id = r.lesson_id and l.student_id = me;
  delete from lessons where me in (coach_id, student_id) and status = 'held';
  update lessons set video_link = null, coach_notes = null, dispute_reason = null where me in (coach_id, student_id);
  delete from coach_payout_accounts where profile_id = me;
  delete from coach_availability where coach_id = me;
  delete from coach_time_off where coach_id = me;
  if exists (select 1 from lessons where me in (coach_id, student_id)) or exists (select 1 from payouts where coach_id = me) then
    update coaches set status = 'removed', headline = null, bio = null, titles = '{}', video_link_hint = null, id_document_path = null,
           sample_video_path = null, sample_url = null, review_note = null where profile_id = me;
    update academy_members set birth_year = 1900, birth_month = 1, languages = '{en}', timezone = 'UTC', visibility = '{}', invited_by = null
     where profile_id = me;
  else
    delete from coaches where profile_id = me;
    delete from academy_members where profile_id = me;
  end if;

  -- Tournaments. Ones not begun lose the entry; ones under way go on without them.
  delete from arena_queue where user_id = me;
  delete from tournaments where owner_id = me and status = 'draft';
  delete from participants p using tournaments t where t.id = p.tournament_id and p.user_id = me and t.status in ('draft', 'registration');
  update participants p set status = 'withdrawn' from tournaments t
   where t.id = p.tournament_id and p.user_id = me and t.status = 'live' and p.status in ('pending', 'approved');
  delete from tournament_admins where user_id = me;
  delete from org_members where user_id = me;
  -- An address on somebody's guest list is only kept where it is still being asked.
  delete from tournament_invites where claimed_by = me or (lower(email) = mail and status <> 'pending');
  delete from org_invites where accepted_by = me or (lower(email) = mail and status <> 'pending');

  -- Agents and their keys, which stop working now.
  delete from agent_sessions where owner_id = me;
  delete from agent_usage where owner_id = me;
  delete from agents where owner_id = me;
  delete from agent_keys where owner_id = me;

  delete from private.mail_outbox where to_user = me or lower(to_email) = mail;
  if mail is not null then
    insert into private.mail_outbox (kind, to_email, data) values ('account-deleted', mail, '{}'::jsonb);
  end if;
  perform private.ac_audit('account.deleted', 'profile', me::text, null, null);

  -- The sign-in itself: identities, sessions and refresh tokens go with it.
  delete from auth.users where id = me;
  perform private.account_files_purge();
  return jsonb_build_object('deleted', true);
end $$;

revoke all on function private.account_blocks(uuid) from public, anon, authenticated;
revoke all on function private.account_files_purge() from public, anon, authenticated;
revoke all on function public.account_deletion() from public, anon;
revoke all on function public.account_delete(text) from public, anon;
grant execute on function public.account_deletion() to authenticated;
grant execute on function public.account_delete(text) to authenticated;

do $$
begin
  if exists (select 1 from pg_extension where extname = 'pg_cron') then
    perform cron.schedule('ocheso-account-files', '17 * * * *', 'select private.account_files_purge()');
  end if;
end $$;
