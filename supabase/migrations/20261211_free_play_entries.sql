-- Free-play (comped) entries: a player who's on the roster and plays for
-- standings but never owes (or gets credited with paying) a buy-in --
-- e.g. the commissioner's own entry. Lives on league_members, same as
-- paid/payment_method, and resets each season along with them (Trent:
-- "reset each season" rather than carrying forward automatically --
-- someone comped this year isn't necessarily comped next year too).

alter table league_members add column if not exists free_play boolean not null default false;

create or replace function start_new_season(
  p_league_id bigint, p_year integer, p_label text default null,
  p_pick_count_mode text default 'exact', p_pick_count_exact integer default 7,
  p_sync_leagues text[] default '{NFL,CFB}', p_season_weeks integer default 16,
  p_default_lock_offset_minutes integer default null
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
    buyin_amount, payout_mode, payout_pct_1, payout_pct_2, payout_pct_3
  ) values (
    p_league_id, p_year, v_label, true, p_pick_count_mode, p_pick_count_exact,
    p_sync_leagues, p_season_weeks, p_default_lock_offset_minutes,
    v_old_buyin, coalesce(v_old_payout_mode, 'winner_take_all'),
    coalesce(v_old_pct1, 100), v_old_pct2, v_old_pct3
  )
    returning id into v_new_season_id;

  -- Dues (and who's comped) are decided fresh each season.
  update league_members set
    paid = false, payment_method = null, payment_method_other = null, free_play = false
    where league_id = p_league_id;

  return v_new_season_id;
end;
$$;
grant execute on function start_new_season(bigint, integer, text, text, integer, text[], integer, integer) to authenticated;
