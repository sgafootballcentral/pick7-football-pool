-- Lets a league be set up as a Playoff Bracket (CFB or NFL playoffs, one
-- sport at a time, picks lock round by round as each round is synced in)
-- instead of a regular Full Season pool, and lets either kind of league
-- grade picks Straight-Up (just who wins) instead of Against the Spread.
-- Requested by Trent 2026-12-11, after reviewing the bracket-view and
-- Edit League mockups.
--
-- Both new settings default to exactly today's behavior ('season' /
-- 'spread'), so every existing league is completely unaffected until an
-- admin explicitly flips a league to Playoff Bracket and/or Straight-Up.
--
-- New overloads (not a drop+replace of the old ones) for
-- update_league_settings/start_new_season -- same pattern already used
-- for every earlier addition to these two functions: PostgREST dispatches
-- by the exact set of named parameters a caller sends, so as long as the
-- app always sends p_league_format/p_grading_method going forward, it
-- lands on this version; nothing calling the old shape breaks.

alter table seasons add column if not exists league_format text not null default 'season'
  check (league_format in ('season', 'playoff_bracket'));
alter table seasons add column if not exists grading_method text not null default 'spread'
  check (grading_method in ('spread', 'straight_up'));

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
  p_grading_method text default 'spread'
)
returns void
language plpgsql
security definer
as $$
declare
  v_season_id bigint;
  v_current_weeks int;
  v_pct_sum numeric;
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

  -- A bracket is one sport's bracket -- CFB and NFL playoffs have
  -- different formats/seeding entirely, so a Playoff Bracket league can't
  -- sync both at once the way a Full Season league can.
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

  if p_payout_mode = 'winner_take_all' then
    p_payout_pct_1 := 100;
    p_payout_pct_2 := null;
    p_payout_pct_3 := null;
  elsif p_payout_mode = 'top_2' then
    v_pct_sum := coalesce(p_payout_pct_1, 0) + coalesce(p_payout_pct_2, 0);
    if abs(v_pct_sum - 100) > 0.5 then
      raise exception '1st + 2nd place payout percentages must add up to 100 (got %)', v_pct_sum;
    end if;
    p_payout_pct_3 := null;
  elsif p_payout_mode = 'top_3' then
    v_pct_sum := coalesce(p_payout_pct_1, 0) + coalesce(p_payout_pct_2, 0) + coalesce(p_payout_pct_3, 0);
    if abs(v_pct_sum - 100) > 0.5 then
      raise exception '1st + 2nd + 3rd place payout percentages must add up to 100 (got %)', v_pct_sum;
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
    payout_pct_1 = case when p_payout_mode is not null then p_payout_pct_1 else payout_pct_1 end,
    payout_pct_2 = case when p_payout_mode is not null then p_payout_pct_2 else payout_pct_2 end,
    payout_pct_3 = case when p_payout_mode is not null then p_payout_pct_3 else payout_pct_3 end,
    league_format = p_league_format,
    grading_method = p_grading_method
  where id = v_season_id;
end;
$$;
grant execute on function update_league_settings(bigint, text, text, int, text[], int, int, text[], numeric, text, numeric, numeric, numeric, text, text) to authenticated;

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

  select id, buyin_amount, payout_mode, payout_pct_1, payout_pct_2, payout_pct_3
    into v_old_season_id, v_old_buyin, v_old_payout_mode, v_old_pct1, v_old_pct2, v_old_pct3
    from seasons where league_id = p_league_id and is_current;
  v_label := coalesce(p_label, p_year::text || ' Season');

  if v_old_season_id is not null then
    update seasons set is_current = false where id = v_old_season_id;
  end if;

  insert into seasons (
    league_id, year, label, is_current, pick_count_mode, pick_count_exact,
    sync_leagues, season_weeks, default_lock_offset_minutes,
    buyin_amount, payout_mode, payout_pct_1, payout_pct_2, payout_pct_3,
    league_format, grading_method
  ) values (
    p_league_id, p_year, v_label, true, p_pick_count_mode, p_pick_count_exact,
    p_sync_leagues, p_season_weeks, p_default_lock_offset_minutes,
    v_old_buyin, coalesce(v_old_payout_mode, 'winner_take_all'),
    coalesce(v_old_pct1, 100), v_old_pct2, v_old_pct3,
    p_league_format, p_grading_method
  )
    returning id into v_new_season_id;

  update league_members set paid = false, payment_method = null, payment_method_other = null
    where league_id = p_league_id;

  return v_new_season_id;
end;
$$;
grant execute on function start_new_season(bigint, integer, text, text, integer, text[], integer, integer, text, text) to authenticated;
