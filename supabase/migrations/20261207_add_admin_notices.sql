-- Admin Notices: an admin-postable message that shows to every affected
-- player on next app open, until they tap to acknowledge it. Two scopes:
-- league_id set -- shows only to that league's own players (any admin of
-- that league can post one); league_id null -- app-wide, shows to every
-- player in every league (super admin only, enforced in the UI same as
-- the rest of the Leagues tab).
--
-- "One active notice at a time per scope" is enforced by the posting code
-- (delete the old active row(s) for that scope, then insert the new one),
-- not a DB constraint -- same convention as week_pick_locks /
-- week_spread_locks.
create table if not exists admin_notices (
  id bigserial primary key,
  league_id bigint references leagues(id) on delete cascade,
  message text not null,
  created_at timestamptz not null default now(),
  created_by uuid references auth.users(id),
  active boolean not null default true
);

-- Tracks which players have acknowledged which notice. A notice only ever
-- shows once per player -- posting a NEW notice is a new row in
-- admin_notices (not a reset of this table), so a player who already
-- acked an older notice still gets shown the new one once it's posted.
create table if not exists notice_acknowledgments (
  notice_id bigint not null references admin_notices(id) on delete cascade,
  user_id uuid not null references auth.users(id) on delete cascade,
  acknowledged_at timestamptz not null default now(),
  primary key (notice_id, user_id)
);

alter table admin_notices enable row level security;
alter table notice_acknowledgments enable row level security;

-- Same "readable by all" convention as picks/week_pick_locks -- both the
-- PWA and the Streamlit player page read active notices directly with the
-- anon key, so this needs an open SELECT policy (nothing sensitive here).
create policy "admin notices readable by all" on admin_notices
  for select using (true);

-- Admin.py writes these (post/remove a notice) with its privileged key,
-- which bypasses RLS -- same as week_pick_locks/week_spread_locks -- so no
-- insert/update/delete policy is needed on admin_notices itself.

-- A player acknowledges a notice by inserting their own row -- same
-- self-insert convention as "picks self insert".
create policy "notice acks self insert" on notice_acknowledgments
  for insert with check (auth.uid() = user_id);

-- The PWA/Streamlit player page also need to read back which notices THIS
-- player has already acked, to decide what's still unacknowledged -- open
-- read, same convention as the tables above (nothing sensitive here either).
create policy "notice acks readable by all" on notice_acknowledgments
  for select using (true);
