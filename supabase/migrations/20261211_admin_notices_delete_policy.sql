-- admin_notices had SELECT (open), INSERT and UPDATE (both gated by
-- is_league_admin(league_id) -- added in 20261208_fix_admin_notices_rls.sql)
-- but no DELETE policy at all, so the new "Delete from history" button on
-- the Rules & Notices page would otherwise fail with the same 42501 bug
-- class that migration fixed for INSERT/UPDATE. Mirrors that same gating
-- exactly: is_league_admin(league_id) returns true for this league's own
-- admin when league_id is set, and only for a GLOBAL super admin when
-- league_id is null (app-wide notice) -- see is_league_admin()'s own
-- definition in 20261116_add_leagues.sql for why that split falls out
-- naturally (the league_members half of its OR can never match a null
-- league_id).
create policy "admin notices delete by league admin" on admin_notices
  for delete using (is_league_admin(league_id));
