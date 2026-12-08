-- Fix: admin_notices had RLS enabled with only a SELECT policy -- no
-- INSERT or UPDATE policy existed at all, so every "Post Notice" click
-- in the admin UI failed with Postgres 42501 ("new row violates
-- row-level security policy for table admin_notices"). This was a
-- pre-existing production bug, unrelated to the tiebreaker work in
-- 20261208_add_tiebreakers.sql, surfaced when an admin tried to post a
-- notice. Diagnosed from the real error text (not the redacted on-screen
-- message) and confirmed live via pg_policy that only the "readable by
-- all" select policy existed before this fix.
--
-- Applied directly against production via the Supabase SQL editor;
-- not wired into a migration runner. Mirrors the is_league_admin()
-- gating used by every other per-league write (tiebreaker_guesses,
-- week_spread_locks, etc.) rather than the older role='admin' pattern.
--
-- Table-level grants were separately verified (via
-- information_schema.role_table_grants) to already include INSERT and
-- UPDATE for both anon and authenticated on admin_notices, so no grant
-- statement was needed here -- RLS policies were the only missing piece.

create policy "admin notices insert by league admin" on admin_notices
  for insert with check (is_league_admin(league_id));

create policy "admin notices update by league admin" on admin_notices
  for update using (is_league_admin(league_id)) with check (is_league_admin(league_id));
