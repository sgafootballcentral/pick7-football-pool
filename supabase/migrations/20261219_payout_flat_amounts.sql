-- Lets each payout place independently be a straight percentage of the
-- pool OR a flat dollar amount, instead of every place always being a
-- percentage. Requested by Trent 2026-12-19.
--
-- A flat place always pays exactly its set amount, even if the pool
-- hasn't fully collected yet; the percentage places split 100% of
-- whatever's left over after every flat place's amount is subtracted, not
-- 100% of the whole pool (compute_pool_summary/computePoolSummary do that
-- math -- this migration just adds somewhere to store the choice).
--
-- payout_type_N is 'pct' (the only thing that existed before this) or
-- 'flat'; every season predating this feature has type_1 default to
-- 'pct' and reads exactly as it always did. payout_pct_1 drops its NOT
-- NULL so a flat 1st place can leave it null instead of a stale 100.
--
-- The "percentages must add up to 100" check that used to raise an
-- exception here is gone -- Trent asked for a heads-up instead of a hard
-- block once dollar amounts could be mixed in (2026-12-19), so the UI
-- shows a warning caption but this function no longer refuses to save
-- over it.
--
-- New overload (not a drop+replace of the earlier ones) for
-- update_league_settings, same pattern every earlier addition to this
-- function has used -- the app now always sends the six new params, so
-- PostgREST lands every call on this version; nothing calling an older
-- shape breaks.

alter table seasons add column if not exists payout_type_1 text not null default 'pct'
  check (payout_type_1 in ('pct', 'flat'));
alter table seasons add column if not exists payout_type_2 text
  check (payout_type_2 is null or payout_type_2 in ('pct', 'flat'));
alter table seasons add column if not exists payout_type_3 text
  check (payout_type_3 is null or payout_type_3 in ('pct', 'flat'));
alter table seasons add column if not exists payout_flat_1 numeric(10,2)
  check (payout_flat_1 is null or payout_flat_1 >= 0);
alter table seasons add column if not exists payout_flat_2 numeric(10,2)
  check (payout_flat_2 is null or payout_flat_2 >= 0);
alter table seasons add column if not exists payout_flat_3 numeric(10,2)
  check (payout_flat_3 is null or payout_flat_3 >= 0);
alter table seasons alter column payout_pct_1 drop not null;

create or replace function update_league_settings(
  p_league_id bigint,
  p_name text,
  p_pick_count_mode text,
  p_pick_count_exact int,
  p_sync_leagues text[],
  p_default_lock_offset_minutes int,
  p_season_weeks int default null,
  p_tiebreaker_rules text[] default null,
  p_buyin_amount numeric default null,
  p_payout_mode text default null,
  p_payout_pct_1 numeric default null,
  p_payout_pct_2 numeric default null,
  p_payout_pct_3 numeric default null,
  p_league_format text default 'season',
  p_grading_method text default 'spread',
  p_payout_type_1 text default null,
  p_payout_type_2 text default null,
  p_payout_type_3 text default null,
  p_payout_flat_1 numeric default null,
  p_payout_flat_2 numeric default null,
  p_payout_flat_3 numeric default null
)
returns void
language plpgsql
security definer
as $$
declare
  v_season_id bigint;
  v_current_weeks int;
begin
  if not is_league_admin(p_league_id) then
    raise exception 'Not an admin of this league';
  end if;

  if p_name is null or btrim(p_name) = '' then
    raise exception 'League name cannot be blank';
  end if;

  if p_sync_leagues is null or cardinality(p_sync_leagues) = 0 then
    raise exception 'Pick at least one league to sync games from';
  end if;

  if p_league_format not in ('season', 'playoff_bracket') then
    raise exception 'Invalid league format';
  end if;

  if p_grading_method not in ('spread', 'straight_up') then
    raise exception 'Invalid grading method';
  end if;

  if p_league_format = 'playoff_bracket' and cardinality(p_sync_leagues) <> 1 then
    raise exception 'A Playoff Bracket league can only sync one sport at a time';
  end if;

  if p_pick_count_mode = 'exact' and (p_pick_count_exact is null or p_pick_count_exact < 1) then
    raise exception 'Enter how many games each player picks (at least 1)';
  end if;

  if p_buyin_amount is not null and p_buyin_amount < 0 then
    raise exception 'Buy-in amount cannot be negative';
  end if;

  if p_payout_mode is not null and p_payout_mode not in ('winner_take_all', 'top_2', 'top_3') then
    raise exception 'Invalid payout mode';
  end if;

  if p_payout_type_1 is not null and p_payout_type_1 not in ('pct', 'flat') then
    raise exception 'Invalid 1st place payout type';
  end if;
  if p_payout_type_2 is not null and p_payout_type_2 not in ('pct', 'flat') then
    raise exception 'Invalid 2nd place payout type';
  end if;
  if p_payout_type_3 is not null and p_payout_type_3 not in ('pct', 'flat') then
    raise exception 'Invalid 3rd place payout type';
  end if;

  -- Force every unused place's columns back to null so a stale value from
  -- an earlier mode or type can never linger and silently misstate the
  -- split -- a flat place keeps its dollar amount and drops its
  -- percentage, a percentage place keeps its percentage and drops its
  -- dollar amount, same spirit as the mode-switch nulling this function
  -- already did before flat amounts existed.
  if p_payout_mode = 'winner_take_all' then
    if coalesce(p_payout_type_1, 'pct') = 'flat' then
      p_payout_pct_1 := null;
    else
      p_payout_type_1 := 'pct';
      p_payout_pct_1 := 100;
      p_payout_flat_1 := null;
    end if;
    p_payout_type_2 := null; p_payout_pct_2 := null; p_payout_flat_2 := null;
    p_payout_type_3 := null; p_payout_pct_3 := null; p_payout_flat_3 := null;
  elsif p_payout_mode = 'top_2' then
    p_payout_type_3 := null; p_payout_pct_3 := null; p_payout_flat_3 := null;
    if coalesce(p_payout_type_1, 'pct') = 'flat' then
      p_payout_pct_1 := null;
    else
      p_payout_type_1 := 'pct'; p_payout_flat_1 := null;
    end if;
    if coalesce(p_payout_type_2, 'pct') = 'flat' then
      p_payout_pct_2 := null;
    else
      p_payout_type_2 := 'pct'; p_payout_flat_2 := null;
    end if;
  elsif p_payout_mode = 'top_3' then
    if coalesce(p_payout_type_1, 'pct') = 'flat' then
      p_payout_pct_1 := null;
    else
      p_payout_type_1 := 'pct'; p_payout_flat_1 := null;
    end if;
    if coalesce(p_payout_type_2, 'pct') = 'flat' then
      p_payout_pct_2 := null;
    else
      p_payout_type_2 := 'pct'; p_payout_flat_2 := null;
    end if;
    if coalesce(p_payout_type_3, 'pct') = 'flat' then
      p_payout_pct_3 := null;
    else
      p_payout_type_3 := 'pct'; p_payout_flat_3 := null;
    end if;
  end if;

  update leagues set
    name = btrim(p_name),
    tiebreaker_rules = coalesce(p_tiebreaker_rules, tiebreaker_rules)
  where id = p_league_id;

  select id, season_weeks into v_season_id, v_current_weeks
  from seasons
  where league_id = p_league_id and is_current = true;

  if v_season_id is null then
    raise exception 'No current season for this league';
  end if;

  if p_season_weeks is not null and p_season_weeks is distinct from v_current_weeks then
    if not exists (select 1 from league_users where id = auth.uid() and role = 'admin') then
      raise exception 'Only a super admin can change season length';
    end if;
    if p_season_weeks < 1 then
      raise exception 'Enter a valid season length';
    end if;
    update seasons set season_weeks = p_season_weeks where id = v_season_id;
  end if;

  update seasons set
    pick_count_mode = p_pick_count_mode,
    pick_count_exact = p_pick_count_exact,
    sync_leagues = p_sync_leagues,
    default_lock_offset_minutes = p_default_lock_offset_minutes,
    buyin_amount = p_buyin_amount,
    payout_mode = coalesce(p_payout_mode, payout_mode),
    payout_type_1 = case when p_payout_mode is not null then coalesce(p_payout_type_1, 'pct') else payout_type_1 end,
    payout_type_2 = case when p_payout_mode is not null then p_payout_type_2 else payout_type_2 end,
    payout_type_3 = case when p_payout_mode is not null then p_payout_type_3 else payout_type_3 end,
    payout_pct_1 = case when p_payout_mode is not null then p_payout_pct_1 else payout_pct_1 end,
    payout_pct_2 = case when p_payout_mode is not null then p_payout_pct_2 else payout_pct_2 end,
    payout_pct_3 = case when p_payout_mode is not null then p_payout_pct_3 else payout_pct_3 end,
    payout_flat_1 = case when p_payout_mode is not null then p_payout_flat_1 else payout_flat_1 end,
    payout_flat_2 = case when p_payout_mode is not null then p_payout_flat_2 else payout_flat_2 end,
    payout_flat_3 = case when p_payout_mode is not null then p_payout_flat_3 else payout_flat_3 end,
    league_format = p_league_format,
    grading_method = p_grading_method
  where id = v_season_id;
end;
$$;
grant execute on function update_league_settings(bigint, text, text, int, text[], int, int, text[], numeric, text, numeric, numeric, numeric, text, text, text, text, text, numeric, numeric, numeric) to authenticated;

-- start_new_season: unchanged signature, carries the new payout_type_N/
-- payout_flat_N columns forward onto the new season too, same as it
-- already does for buyin_amount/payout_mode/payout_pct_N.
create or replace function start_new_season(
  p_league_id bigint, p_year integer, p_label text default null,
  p_pick_count_mode text default 'exact', p_pick_count_exact integer default 7,
  p_sync_leagues text[] default '{NFL,CFB}', p_season_weeks integer default 16,
  p_default_lock_offset_minutes integer default null,
  p_league_format text default 'season',
  p_grading_method text default 'spread'
) returns bigint language plpgsql security definer as $$
declare
  v_old_season_id bigint;
  v_new_season_id bigint;
  v_label text;
  v_old_buyin numeric(10,2);
  v_old_payout_mode text;
  v_old_pct1 numeric(5,2);
  v_old_pct2 numeric(5,2);
  v_old_pct3 numeric(5,2);
  v_old_type1 text;
  v_old_type2 text;
  v_old_type3 text;
  v_old_flat1 numeric(10,2);
  v_old_flat2 numeric(10,2);
  v_old_flat3 numeric(10,2);
begin
  if not is_league_admin(p_league_id) then
    raise exception 'only an admin of this league can start a new season';
  end if;

  if p_league_format not in ('season', 'playoff_bracket') then
    raise exception 'Invalid league format';
  end if;

  if p_grading_method not in ('spread', 'straight_up') then
    raise exception 'Invalid grading method';
  end if;

  if p_league_format = 'playoff_bracket' and cardinality(p_sync_leagues) <> 1 then
    raise exception 'A Playoff Bracket league can only sync one sport at a time';
  end if;

  select id, buyin_amount, payout_mode, payout_pct_1, payout_pct_2, payout_pct_3,
         payout_type_1, payout_type_2, payout_type_3, payout_flat_1, payout_flat_2, payout_flat_3
    into v_old_season_id, v_old_buyin, v_old_payout_mode, v_old_pct1, v_old_pct2, v_old_pct3,
         v_old_type1, v_old_type2, v_old_type3, v_old_flat1, v_old_flat2, v_old_flat3
    from seasons where league_id = p_league_id and is_current;
  v_label := coalesce(p_label, p_year::text || ' Season');

  if v_old_season_id is not null then
    update seasons set is_current = false where id = v_old_season_id;
  end if;

  insert into seasons (
    league_id, year, label, is_current, pick_count_mode, pick_count_exact,
    sync_leagues, season_weeks, default_lock_offset_minutes,
    buyin_amount, payout_mode, payout_pct_1, payout_pct_2, payout_pct_3,
    payout_type_1, payout_type_2, payout_type_3, payout_flat_1, payout_flat_2, payout_flat_3,
    league_format, grading_method
  ) values (
    p_league_id, p_year, v_label, true, p_pick_count_mode, p_pick_count_exact,
    p_sync_leagues, p_season_weeks, p_default_lock_offset_minutes,
    v_old_buyin, coalesce(v_old_payout_mode, 'winner_take_all'),
    coalesce(v_old_pct1, 100), v_old_pct2, v_old_pct3,
    coalesce(v_old_type1, 'pct'), v_old_type2, v_old_type3, v_old_flat1, v_old_flat2, v_old_flat3,
    p_league_format, p_grading_method
  )
    returning id into v_new_season_id;

  update league_members set paid = false, payment_method = null, payment_method_other = null
    where league_id = p_league_id;

  return v_new_season_id;
end;
$$;
grant execute on function start_new_season(bigint, integer, text, text, integer, text[], integer, integer, text, text) to authenticated;
