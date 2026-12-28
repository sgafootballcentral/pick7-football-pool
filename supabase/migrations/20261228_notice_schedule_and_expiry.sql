-- Adds optional scheduling to admin_notices: an admin can now set a
-- future show_at (post this later, instead of immediately) and/or an
-- expires_at (take this down automatically after a while) when posting
-- a League Notice or App-Wide Notice. Both are nullable and default to
-- NULL, which preserves every existing row's behavior exactly as it was
-- before this migration (show immediately, stay up until removed) --
-- no backfill needed.
--
-- Enforced entirely at READ time by the three places that show notices
-- to players (docs/js/app.js's checkAdminNotices, its iOS mirror, and
-- app.py's matching dialog): each now filters on
-- "show_at is null or show_at <= now()" and
-- "expires_at is null or expires_at > now()" in addition to the
-- existing active/league_id filters. There's no cron job or trigger
-- that flips `active` off on a timer -- a scheduled-but-not-yet-shown
-- or already-expired row just stops matching those queries on its own.
--
-- No RLS policy changes needed: the existing insert/update policies
-- (20261208_fix_admin_notices_rls.sql) are gated on is_league_admin(),
-- not specific columns, so they already cover these two new ones.

alter table admin_notices
  add column if not exists show_at timestamptz,
  add column if not exists expires_at timestamptz;
