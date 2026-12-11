-- Lets each tiebreaker method be keyed to ITS OWN game, instead of both
-- score-guess methods sharing a single seasons.tiebreaker_game_id --
-- e.g. the combined-score guess can be decided by the conference
-- championship while the exact-team-scores guess is decided by a bowl
-- game, same season. Generalized as a (season_id, method) table rather
-- than bolting on a second "_2" pair of columns, so a future
-- game-based tiebreaker method just adds another row, not another
-- column pair.
--
-- Applied directly against production via the Supabase SQL editor; not
-- wired into a migration runner (same as every other migration here).

-- A. The new table. One row per (season_id, method) that has a game
-- configured; a method with no row configured simply isn't active yet
-- (same meaning as seasons.tiebreaker_game_id being null today).
create table if not exists season_tiebreaker_games (
  season_id bigint not null references seasons(id) on delete cascade,
  method text not null check (method in ('score_guess', 'exact_score_guess')),
  game_id bigint not null references games(id) on delete cascade,
  guess_deadline timestamptz,
  primary key (season_id, method)
);

alter table season_tiebreaker_games enable row level security;

create policy "season tiebreaker games readable by all" on season_tiebreaker_games
  for select using (true);

grant select on season_tiebreaker_games to authenticated;
-- No insert/update/delete grants -- every write goes through the
-- security-definer RPCs below (same pattern as the old
-- seasons.tiebreaker_game_id columns, which authenticated could never
-- write to directly either).

create index if not exists idx_season_tiebreaker_games_game_id on season_tiebreaker_games(game_id);

-- B. Backfill: whatever's already set in seasons.tiebreaker_game_id /
-- tiebreaker_guess_deadline today was always for the score-guess method
-- (the only one that existed before this migration), so it maps
-- straight across.
insert into season_tiebreaker_games (season_id, method, game_id, guess_deadline)
select id, 'score_guess', tiebreaker_game_id, tiebreaker_guess_deadline
from seasons
where tiebreaker_game_id is not null
on conflict (season_id, method) do nothing;

-- The old seasons columns are now unused (left in place as a safety net,
-- same as every other additive migration here -- drop once confirmed
-- nothing reads them anymore).

-- C. tiebreaker_guesses.guess was NOT NULL (back when a row could only
-- ever mean a combined-total guess). With two independently-configured
-- methods, a player might submit only an exact-team-scores guess and
-- never a combined one (or vice versa) -- that's a perfectly valid row
-- now, so this can no longer be NOT NULL.
alter table tiebreaker_guesses alter column guess drop not null;

-- D. set_season_tiebreaker_game / remove_season_tiebreaker_game -- now
-- take p_method and read/write season_tiebreaker_games instead of the
-- seasons columns. remove_season_tiebreaker_game only clears the guess
-- DATA that method actually owns (guess for score_guess; home_guess/
-- away_guess for exact_score_guess) -- a player's guess for the OTHER
-- method, stored on the same tiebreaker_guesses row, must survive.
-- The row itself is only deleted once every guess column on it is
-- empty, so it doesn't pile up empty rows forever.
create or replace function set_season_tiebreaker_game(p_season_id bigint, p_method text, p_game_id bigint, p_deadline timestamptz)
returns void language plpgsql security definer as $$
declare
  v_league_id bigint;
  v_game_season_id bigint;
begin
  if p_method not in ('score_guess', 'exact_score_guess') then
    raise exception 'Unknown tiebreaker method: %', p_method;
  end if;

  select league_id into v_league_id from seasons where id = p_season_id;
  if v_league_id is null then
    raise exception 'Season not found';
  end if;
  if not is_league_admin(v_league_id) then
    raise exception 'Not an admin of this league';
  end if;

  select season_id into v_game_season_id from games where id = p_game_id;
  if v_game_season_id is distinct from p_season_id then
    raise exception 'That game is not in this season';
  end if;

  insert into season_tiebreaker_games (season_id, method, game_id, guess_deadline)
  values (p_season_id, p_method, p_game_id, p_deadline)
  on conflict (season_id, method) do update
    set game_id = excluded.game_id, guess_deadline = excluded.guess_deadline;
end;
$$;
grant execute on function set_season_tiebreaker_game(bigint, text, bigint, timestamptz) to authenticated;

create or replace function remove_season_tiebreaker_game(p_season_id bigint, p_method text)
returns void language plpgsql security definer as $$
declare
  v_league_id bigint;
begin
  if p_method not in ('score_guess', 'exact_score_guess') then
    raise exception 'Unknown tiebreaker method: %', p_method;
  end if;

  select league_id into v_league_id from seasons where id = p_season_id;
  if v_league_id is null then
    raise exception 'Season not found';
  end if;
  if not is_league_admin(v_league_id) then
    raise exception 'Not an admin of this league';
  end if;

  delete from season_tiebreaker_games where season_id = p_season_id and method = p_method;

  if p_method = 'score_guess' then
    update tiebreaker_guesses set guess = null where season_id = p_season_id;
  else
    update tiebreaker_guesses set home_guess = null, away_guess = null where season_id = p_season_id;
  end if;

  delete from tiebreaker_guesses
    where season_id = p_season_id and guess is null and home_guess is null and away_guess is null;
end;
$$;
grant execute on function remove_season_tiebreaker_game(bigint, text) to authenticated;

-- E. Cleanup: `create or replace function` doesn't replace a function
-- whose parameter list differs in count from an existing one -- it
-- creates a new overload alongside it (same gotcha documented in
-- 20261208_add_tiebreakers.sql section H). Drop the old 3-arg /
-- 1-arg signatures explicitly so only the new, method-aware versions
-- remain.
drop function if exists set_season_tiebreaker_game(bigint, bigint, timestamptz);
drop function if exists remove_season_tiebreaker_game(bigint);
