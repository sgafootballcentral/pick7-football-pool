# lock-spreads Edge Function

Automated version of what the Admin page's new **🔒📈 Spread Lock** section
schedules. Runs on a schedule (see Cron Job setup below) so a week's
spreads actually freeze at the admin's chosen time, without anyone needing
to be online when it hits.

It does **not** touch `games.spread_value` itself -- that column stays the
single source of truth and is never duplicated. All this does is:

1. Stamp `games.spread_locked_at` for every game in a week whose scheduled
   lock time has passed. The Admin page's sync/edit code checks this
   column and blocks any further change to `spread_value` once it's set.
2. Backfill `picks.spread_at_pick` for every pick already submitted for
   that week, so an early pick (made while the line was still moving)
   ends up graded against the exact same number as everyone else.
3. Mark the `week_spread_locks` row as processed (`locked_at`), so it's
   never re-applied on a later run.

Each run is cheap -- if nothing is due, it makes zero database writes
beyond the one lookup.

## Deploy it (one-time)

1. Supabase dashboard -> **Edge Functions** -> **Deploy a new function**.
2. Name it `lock-spreads`.
3. Paste in the contents of `index.ts` from this folder.
4. Deploy. No new secrets needed -- `SUPABASE_URL` and
   `SUPABASE_SERVICE_ROLE_KEY` are provided automatically by the Edge
   Functions runtime, same as `grade-games`.

## Schedule it to run automatically

Same pg_cron setup as `grade-games` -- see that function's README if this
is the first one you're setting up. Then: Supabase dashboard ->
**Integrations** -> **Cron** -> **Jobs** -> **Create job**:

- Name: `lock-spreads-every-15min` (cron jobs can't be renamed later, but
  the name is just a label)
- Schedule: `*/15 * * * *` (every 15 minutes -- a spread lock doesn't need
  second-level precision the way live grading does, so this doesn't need
  to run anywhere near as often as grade-games)
- Type: **Supabase Edge Function**
- Method: `POST`
- Edge Function: `lock-spreads`
- Timeout: `5000` ms
- HTTP Headers: add both
  - `Authorization: Bearer <anon/publishable key>`
  - `apikey: <anon/publishable key>`
