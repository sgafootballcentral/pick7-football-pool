-- Season-end tiebreakers: a per-league configurable chain of methods
-- (head-to-head record, cumulative spread margin, score-guess game), with
-- an explicit "no tiebreaker" being simply an empty array. Resolves ties
-- in the final standings once a season's last week is fully graded --
-- no closing the league out first. Applied directly against production
-- via the Supabase SQL editor; not wired into a migration runner.

-- A. leagues.tiebreaker_rules -- ordered chain, tried in array order
-- until ties break; empty = no tiebreaker (today's behavior, ties share
-- a place).
alter table leagues add column if not exists tiebreaker_rules text[] not null default '{}';

-- B. picks.margin -- how many points this pick's selection beat the
-- spread by (negative on a miss), stamped during grading alongside
-- result. Needed for the cumulative-spread-margin tiebreaker. Nothing
-- reads this before today, so it's safe to add without blocking on a
-- backfill here -- Admin.py's new "Recompute Pick Margins" tool (Grading
-- tab) lets an admin backfill it for weeks graded before this column
-- existed, using the exact same formula the grading loop uses going
-- forward, so turning the margin tiebreaker on mid-season still works.
alter table picks add column if not exists margin numeric;

-- C. seasons.tiebreaker_game_id / tiebreaker_guess_deadline -- which
-- game this season's score-guess tiebreaker (if configured) is keyed
-- to, and when guesses close. Per-season rather than per-league since
-- the actual game (a bowl, a championship) usually isn't known until
-- partway through the season.
alter table seasons add column if not exists tiebreaker_game_id bigint references games(id);
alter table seasons add column if not exists tiebreaker_guess_deadline timestamptz;

-- D. tiebreaker_guesses -- one row per player per season, upserted (not
-- inserted fresh each time) so a player can change their guess any time
-- before the deadline, mirroring how picks themselves work. Read by
-- every league member's own standings view (to resolve ties), so it's
-- open-read like picks/notices; write is self-only.
create table if not exists tiebreaker_guesses (
  season_id bigint not null references seasons(id) on delete cascade,
  user_id uuid not null references players(id) on delete cascade,
  guess numeric not null,
  submitted_at timestamptz not null default now(),
  primary key (season_id, user_id)
);

alter table tiebreaker_guesses enable row level security;

create policy "tiebreaker guesses readable by all" on tiebreaker_guesses
  for select using (true);

create policy "tiebreaker guesses self insert" on tiebreaker_guesses
  for insert with check (auth.uid() = user_id);

create policy "tiebreaker guesses self update" on tiebreaker_guesses
  for update using (auth.uid() = user_id) with check (auth.uid() = user_id);

grant select, insert, update on tiebreaker_guesses to authenticated;

-- E. create_league -- now takes an optional tiebreaker chain at creation
-- time (defaults to '{}', i.e. "no tiebreaker").
create or replace function create_league(p_name text, p_tiebreaker_rules text[] default '{}')
returns bigint language plpgsql security definer as $$
declare
  v_is_super_admin boolean;
  v_code text;
  v_league_id bigint;
begin
  select (role = 'admin') into v_is_super_admin from league_users where id = auth.uid();
  if not coalesce(v_is_super_admin, false) then
    raise exception 'only a super admin can create a league';
  end if;

  loop
    v_code := upper(substr(md5(random()::text || clock_timestamp()::text), 1, 8));
    exit when not exists (select 1 from leagues where invite_code = v_code);
  end loop;

  insert into leagues (name, invite_code, created_by, tiebreaker_rules)
    values (p_name, v_code, auth.uid(), coalesce(p_tiebreaker_rules, '{}'))
    returning id into v_league_id;

  insert into league_members (league_id, user_id, role)
    values (v_league_id, auth.uid(), 'admin');

  return v_league_id;
end;
$$;
grant execute on function create_league(text, text[]) to authenticated;

-- F. update_league_settings -- now also accepts the tiebreaker chain,
-- editable by any admin of this league (not locked to super-admin,
-- unlike season length).
create or replace function update_league_settings(
  p_league_id bigint,
  p_name text,
  p_pick_count_mode text,
  p_pick_count_exact int,
  p_sync_leagues text[],
  p_default_lock_offset_minutes int,
  p_season_weeks int default null,
  p_tiebreaker_rules text[] default null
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

  if p_pick_count_mode = 'exact' and (p_pick_count_exact is null or p_pick_count_exact < 1) then
    raise exception 'Enter how many games each player picks (at least 1)';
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
    default_lock_offset_minutes = p_default_lock_offset_minutes
  where id = v_season_id;
end;
$$;
grant execute on function update_league_settings(bigint, text, text, int, text[], int, int, text[]) to authenticated;

-- G. set_season_tiebreaker_game / remove_season_tiebreaker_game -- lets
-- any admin of this league assign (or clear) which game this season's
-- score-guess tiebreaker is keyed to, and the guess deadline. Mirrors
-- the is_league_admin() gating every other per-league write already
-- uses (same pattern as week_spread_locks).
create or replace function set_season_tiebreaker_game(p_season_id bigint, p_game_id bigint, p_deadline timestamptz)
returns void language plpgsql security definer as $$
declare
  v_league_id bigint;
  v_game_season_id bigint;
begin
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

  update seasons set tiebreaker_game_id = p_game_id, tiebreaker_guess_deadline = p_deadline where id = p_season_id;
end;
$$;
grant execute on function set_season_tiebreaker_game(bigint, bigint, timestamptz) to authenticated;

create or replace function remove_season_tiebreaker_game(p_season_id bigint)
returns void language plpgsql security definer as $$
declare
  v_league_id bigint;
begin
  select league_id into v_league_id from seasons where id = p_season_id;
  if v_league_id is null then
    raise exception 'Season not found';
  end if;
  if not is_league_admin(v_league_id) then
    raise exception 'Not an admin of this league';
  end if;

  update seasons set tiebreaker_game_id = null, tiebreaker_guess_deadline = null where id = p_season_id;
  delete from tiebreaker_guesses where season_id = p_season_id;
end;
$$;
grant execute on function remove_season_tiebreaker_game(bigint) to authenticated;

-- H. Cleanup: `create or replace function` does NOT replace a function
-- whose declared parameter list differs from an existing one (count,
-- order, or types) -- Postgres treats it as a new overload instead,
-- leaving the pre-migration versions of create_league and
-- update_league_settings live alongside the new ones. Confirmed via:
--   select proname, pg_get_function_identity_arguments(oid) as args
--   from pg_proc where proname in ('create_league','update_league_settings')
--   order by proname, args;
-- (2 rows each, old signature + new signature). Dropped the obsolete
-- old-signature overloads explicitly so only the new, tiebreaker-aware
-- signature remains for each -- re-verified afterward (4 rows total
-- across all 4 tiebreaker functions, exactly one overload apiece).
drop function if exists create_league(text);
drop function if exists update_league_settings(bigint, text, text, int, text[], int, int);
