-- Keeps a record of every previous version of a notice's message when
-- an admin edits it in place from the Rules & Notices page (see
-- 20261211_admin_notices_delete_policy.sql for the companion "delete
-- from history" feature -- this is the "edit" half's own history).
-- Each row is a SNAPSHOT of the message right before one edit happened,
-- so the full prior-version sequence for a notice is just this table's
-- rows for that notice_id, ordered by edited_at.

create table if not exists admin_notice_edits (
  id bigserial primary key,
  notice_id bigint not null references admin_notices(id) on delete cascade,
  previous_message text not null,
  edited_at timestamptz not null default now(),
  edited_by uuid references auth.users(id)
);

alter table admin_notice_edits enable row level security;

-- Same "readable by all" convention as admin_notices itself -- nothing
-- sensitive in a notice's edit history, and the Rules & Notices page
-- shows it to every viewer, not just admins (transparency: anyone who
-- could read the current notice can see what it used to say).
create policy "admin notice edits readable by all" on admin_notice_edits
  for select using (true);

-- Only an edit of a notice this user could already edit should be able
-- to write a history row for it -- same is_league_admin(league_id)
-- gating as admin_notices' own update/delete policies, just reached via
-- the parent notice row since this table has no league_id column of its
-- own (resolves to global-super-admin-only for an app-wide notice,
-- same as those policies, since is_league_admin(null)'s league_members
-- half can never match).
create policy "admin notice edits insert by league admin" on admin_notice_edits
  for insert with check (
    is_league_admin((select league_id from admin_notices where id = notice_id))
  );

grant select, insert on admin_notice_edits to authenticated;
