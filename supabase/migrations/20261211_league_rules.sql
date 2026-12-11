-- Lets each league's admin write a free-form "house rules" text for
-- their league, shown on the new Rules & Notices page alongside an
-- auto-generated summary of the league's actual settings (pick format,
-- payout structure, tiebreaker chain, etc. -- computed live from
-- existing columns, nothing new needed for that half). This is just
-- the editable-text half.

alter table leagues add column if not exists custom_rules_text text;

-- A dedicated RPC rather than folding this into update_league_settings --
-- keeps rules editing independent of that function's (already long)
-- argument list/validation, and lets it be called right after
-- create_league() too (a new league has no "current season" yet for
-- update_league_settings to operate on). Same is_league_admin() gating
-- every other per-league write already uses.
create or replace function update_league_rules(p_league_id bigint, p_custom_rules_text text)
returns void language plpgsql security definer as $$
begin
  if not is_league_admin(p_league_id) then
    raise exception 'Not an admin of this league';
  end if;

  update leagues set custom_rules_text = p_custom_rules_text where id = p_league_id;
end;
$$;
grant execute on function update_league_rules(bigint, text) to authenticated;
