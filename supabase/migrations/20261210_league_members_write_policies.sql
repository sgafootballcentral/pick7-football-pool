-- league_members was created with SELECT-only RLS (see 20261116_add_leagues.sql)
-- and never got INSERT/DELETE policies -- only UPDATE was added earlier today
-- (20261210_scope_payment_to_league.sql), once it started mattering for the
-- payment-status fix. The INSERT/DELETE gaps sat unnoticed because they fail
-- differently: DELETE and UPDATE with no matching policy just silently affect 0
-- rows (no error raised), while INSERT raises a hard RLS-violation exception --
-- which is what surfaced this, via "Add a Player Without an Account" failing
-- with: new row violates row-level security policy for table "league_members"
--
-- Confirmed broken as a result (all silently except the INSERT case):
--  - Add a Player Without an Account / Bulk Add Players (INSERT -- loud failure)
--  - "Remove from this league" when a player is in more than one league (DELETE)
--
-- Same admin check as the UPDATE policy already in place.

create policy "admins can insert any league_member" on league_members
  for insert to authenticated
  with check (is_league_admin(league_id, auth.uid()));
grant insert on league_members to authenticated;

create policy "admins can delete any league_member" on league_members
  for delete to authenticated
  using (is_league_admin(league_id, auth.uid()));
grant delete on league_members to authenticated;
