// Supabase Edge Function: lock-spreads
//
// Automated version of what the Admin page's new 🔒📈 Spread Lock section
// schedules. Runs on a schedule (Integrations -> Cron, same as
// grade-games) so a week's spreads actually freeze at the admin's chosen
// time, without anyone needing to be online when it hits.
//
// It does NOT touch games.spread_value itself -- that column stays the
// single source of truth and is never duplicated. All this does is:
//
// 1. Stamp games.spread_locked_at for every game in a week whose
//    scheduled lock time has passed. The Admin page's sync/edit code
//    checks this column and blocks any further change to spread_value
//    once it's set.
// 2. Backfill picks.spread_at_pick for every pick already submitted for
//    that week, so an early pick (made while the line was still moving)
//    ends up graded against the exact same number as everyone else.
// 3. Mark the week_spread_locks row as processed (locked_at), so it's
//    never re-applied on a later run.
//
// SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are provided automatically by
// the Supabase Edge Functions runtime -- no new secrets to configure.
//
// Manual trigger (e.g. to test): GET or POST this function's URL with an
// apikey/Authorization header, same as any other Edge Function call.

import { createClient } from "npm:@supabase/supabase-js@2";

const SUPABASE_URL = Deno.env.get("SUPABASE_URL") ?? "";
const SUPABASE_SERVICE_ROLE_KEY = Deno.env.get("SUPABASE_SERVICE_ROLE_KEY") ?? "";

const CORS_HEADERS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "authorization, x-client-info, apikey, content-type",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
};

Deno.serve(async (req) => {
  if (req.method === "OPTIONS") {
    return new Response(null, { headers: CORS_HEADERS });
  }

  const supabase = createClient(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY);
  const warnings: string[] = [];
  const locked: Array<{ season_id: number; week_number: number; games: number; picks: number }> = [];

  try {
    const nowIso = new Date().toISOString();

    // Only weeks whose scheduled lock time has passed and that haven't
    // been processed yet -- keeps this cheap (no work at all when nothing
    // is due) and makes repeated runs safe.
    const { data: dueLocks, error: locksErr } = await supabase
      .from("week_spread_locks")
      .select("*")
      .is("locked_at", null)
      .lte("lock_at", nowIso);
    if (locksErr) throw locksErr;

    if (!dueLocks || dueLocks.length === 0) {
      return new Response(JSON.stringify({ locked: 0, message: "No spread locks due." }), {
        headers: { ...CORS_HEADERS, "Content-Type": "application/json" },
      });
    }

    for (const lockRow of dueLocks) {
      try {
        const { data: weekGames, error: gamesErr } = await supabase
          .from("games")
          .select("game_id, spread_value")
          .eq("season_id", lockRow.season_id)
          .eq("week_number", lockRow.week_number);
        if (gamesErr) throw gamesErr;

        const lockTimestamp = new Date().toISOString();

        // Freeze every game in this week, regardless of whether it has a
        // posted spread -- the point is that nothing can change it going
        // forward, not just the ones with a value right now.
        const { error: stampErr } = await supabase
          .from("games")
          .update({ spread_locked_at: lockTimestamp })
          .eq("season_id", lockRow.season_id)
          .eq("week_number", lockRow.week_number);
        if (stampErr) throw stampErr;

        // Backfill every pick already made for this week's games so an
        // early pick (made while the line was still moving) grades against
        // the same final number as everyone else -- one update per game
        // (not per pick) since every pick on a given game shares the same
        // target value.
        let picksTouched = 0;
        for (const g of weekGames || []) {
          if (!g.spread_value) continue;
          const { data: updatedPicks, error: picksErr } = await supabase
            .from("picks")
            .update({ spread_at_pick: g.spread_value })
            .eq("game_id", g.game_id)
            .select("game_id");
          if (picksErr) {
            warnings.push(`pick backfill failed for ${g.game_id}: ${picksErr.message}`);
            continue;
          }
          picksTouched += (updatedPicks || []).length;
        }

        const { error: markErr } = await supabase
          .from("week_spread_locks")
          .update({ locked_at: lockTimestamp })
          .eq("season_id", lockRow.season_id)
          .eq("week_number", lockRow.week_number);
        if (markErr) throw markErr;

        locked.push({
          season_id: lockRow.season_id,
          week_number: lockRow.week_number,
          games: (weekGames || []).length,
          picks: picksTouched,
        });
      } catch (e) {
        warnings.push(
          `week ${lockRow.week_number} (season ${lockRow.season_id}) failed: ${String((e as any)?.message || e)}`,
        );
      }
    }

    return new Response(JSON.stringify({ locked: locked.length, details: locked, warnings }), {
      headers: { ...CORS_HEADERS, "Content-Type": "application/json" },
    });
  } catch (e) {
    return new Response(JSON.stringify({ error: String((e as any)?.message || e), warnings }), {
      status: 500,
      headers: { ...CORS_HEADERS, "Content-Type": "application/json" },
    });
  }
});
