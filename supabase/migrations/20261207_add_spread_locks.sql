-- Spread Lock: lets an admin choose a date/time per week after which that
-- week's games keep whatever spread they had at that moment. Mirrors
-- week_pick_locks (which freezes PLAYER submissions) but freezes the
-- number itself instead -- today, spread_value is just "whatever ESPN
-- showed the last time someone re-pulled/edited it," with nothing stopping
-- an accidental re-pull from moving it right up until kickoff.
--
-- lock_at: the admin's chosen time (set via the new "Spread Lock" Admin
--   section, same UI pattern as Pick Lock).
-- locked_at: set once the lock-spreads scheduled function actually applies
--   the lock (copies spread_locked_at onto games, backfills
--   picks.spread_at_pick) -- null means "scheduled, not fired yet". This
--   also makes the function's run idempotent: a week already processed is
--   skipped on every later run.
create table if not exists week_spread_locks (
  season_id bigint not null references seasons(id) on delete cascade,
  week_number int not null,
  lock_at timestamptz not null,
  locked_at timestamptz,
  set_by uuid references auth.users(id),
  created_at timestamptz not null default now(),
  primary key (season_id, week_number)
);

-- Set once lock-spreads actually fires for this game's week -- null means
-- not locked (normal, pre-lock behavior: re-pulls/edits still apply).
-- Used both to show the 🔒 badge on the picks page and, in the admin
-- sync/edit code, to block changing spread_value once it's set.
alter table games add column if not exists spread_locked_at timestamptz;
