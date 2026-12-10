-- Add missing indexes on FK / frequently-filtered columns, found via a
-- database audit (Dec 2026 cleanup pass). Foreign keys in Postgres are
-- NOT automatically indexed, so every one of these was doing a full
-- table scan on every query filtering by that column. Tables are still
-- small today (picks ~1,700 rows, games ~900), but this is free to add
-- now and painful to retrofit once the season's data grows. Pure
-- additive change -- no data touched, no behavior change, safe to run
-- any time. Applied directly against production via the Supabase SQL
-- editor; not wired into a migration runner.

create index if not exists idx_admin_notices_league_id on admin_notices(league_id);
create index if not exists idx_chat_messages_league_id on chat_messages(league_id);
create index if not exists idx_feature_requests_poll_id on feature_requests(poll_id);
create index if not exists idx_feature_requests_requester_id on feature_requests(requester_id);
create index if not exists idx_feature_requests_reviewed_by on feature_requests(reviewed_by);
create index if not exists idx_games_season_id on games(season_id);
create index if not exists idx_leagues_created_by on leagues(created_by);
create index if not exists idx_pick_lock_exceptions_reviewed_by on pick_lock_exceptions(reviewed_by);
create index if not exists idx_pick_lock_exceptions_season_id on pick_lock_exceptions(season_id);
create index if not exists idx_pick_submissions_season_id on pick_submissions(season_id);
create index if not exists idx_picks_season_id on picks(season_id);
create index if not exists idx_players_last_recap_season_id on players(last_recap_season_id);
create index if not exists idx_poll_votes_option_id on poll_votes(option_id);
create index if not exists idx_polls_created_by on polls(created_by);
create index if not exists idx_polls_request_id on polls(request_id);
create index if not exists idx_polls_result_option_id on polls(result_option_id);
create index if not exists idx_seasons_tiebreaker_game_id on seasons(tiebreaker_game_id);
create index if not exists idx_week_pick_locks_set_by on week_pick_locks(set_by);

-- picks.game_id isn't a declared FK (games.game_id / picks.game_id are
-- matched at the app level -- both are the ESPN event id -- not a real
-- DB foreign key), and the only index covering it today is the
-- composite unique index on (user_id, week_number, game_id), which is
-- useless for the grading loop's actual query pattern
-- (".eq('game_id', X)" alone, no user_id/week_number in the filter)
-- since game_id is the trailing column there. Needs its own index.
create index if not exists idx_picks_game_id on picks(game_id);
