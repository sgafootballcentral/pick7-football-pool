-- Scope payment status to league membership instead of the global
-- players row. Applied directly against production via the Supabase SQL
-- editor; this file documents what was run (same convention as
-- 20261116_add_leagues.sql -- it is not wired into a migration runner).
--
-- Bug (reported by Trent 2026-12-10): paid / payment_method /
-- payment_method_other lived on players, one row per user across the
-- whole app. league_members was added later for per-league roster/role,
-- but payment status was never moved there -- so marking a player paid in
-- one league silently marked them paid in every other league they also
-- belonged to. Confirmed against production: 7 players in both Pick 7 and
-- CFB Playoffs all shared one paid/payment_method value across both.
--
-- This is additive only -- the old players columns are left in place as a
-- safety net and dropped in a separate follow-up once the Payment Status
-- page has been checked against this.

-- New columns, scoped per (league_id, user_id) same as role already is.
alter table league_members add column paid boolean not null default false;
alter table league_members add column payment_method text;
alter table league_members add column payment_method_other text;

-- Backfill: every existing league_members row inherits whatever value is
-- on the player's global row today -- this is exactly what every league
-- already (incorrectly) showed for that player, so nothing changes from
-- what's on screen right now. Each league's payment status is independent
-- from this point forward -- go uncheck/adjust any league where a past
-- payment actually only applied to one of a player's leagues.
update league_members lm
set paid = p.paid,
    payment_method = p.payment_method,
    payment_method_other = p.payment_method_other
from players p
where p.id = lm.user_id;

-- league_members had SELECT-only RLS (confirmed via pg_policies before
-- this change) -- no UPDATE policy existed at all, so a direct client
-- update to this table always silently affected 0 rows for a normal
-- (non-service-role) session. That means the existing "Make Admin /
-- Remove Admin" league-roster toggle in Admin.py's Super Admin Tools
-- section has been a silent no-op in production. This same policy fixes
-- both that and the new payment-status writes, since both need the same
-- "this league's own admin, or a global super admin" check already used
-- everywhere else (is_league_admin()).
create policy "admins can update any league_member" on league_members
  for update to authenticated
  using (is_league_admin(league_id, auth.uid()));
grant update on league_members to authenticated;

-- Follow-up (run only after the app side is confirmed working):
--   alter table players drop column paid;
--   alter table players drop column payment_method;
--   alter table players drop column payment_method_other;
