-- Adds "Exact Team Scores" as a NEW tiebreaker method alongside the
-- existing "Score-Guess Game" (score_guess, a single combined-total
-- guess). Players guess each team's final score individually instead
-- of (or in addition to) the combined total; a league can pick either
-- method, both, or neither in its tiebreaker_rules chain, same as any
-- other method (see leagues.tiebreaker_rules, 20261208_add_tiebreakers.sql).
--
-- home_guess/away_guess are new, nullable columns on tiebreaker_guesses
-- so the existing `guess` column (used only by score_guess) is
-- completely untouched -- one row per (season_id, user_id) can carry
-- either or both pairs of fields, upserted the same way `guess` already
-- is. Both new methods key off the same per-season tiebreaker_game_id/
-- tiebreaker_guess_deadline -- no new "which game" configuration needed.
--
-- No RLS changes needed: tiebreaker_guesses' existing policies (open
-- select for authenticated, self-only insert/update) already cover
-- these new columns since they're just additional columns on the same
-- rows those policies already govern.

alter table tiebreaker_guesses
  add column if not exists home_guess numeric,
  add column if not exists away_guess numeric;
