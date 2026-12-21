import { escapeHtml, avatarInnerHtml, fetchAvatarsByUsername, fetchLiveScores, openGameDetailModal, weekPickRowHtml } from "./app.js";
import { getSharedWeek, setSharedWeek } from "./weekState.js";
import { computePoolSummary, fmtMoney } from "./rules.js";

const MEDALS = { 1: "\u{1F947}", 2: "\u{1F948}", 3: "\u{1F949}" };

// Mirrors pages/2_🏆_Leaderboard.py's TIEBREAKER_SHORT_LABELS exactly --
// keep these in sync if either side's labels ever change.
const TIEBREAKER_SHORT_LABELS = {
  head_to_head: "Head-to-Head",
  margin: "Cumulative Margin",
  score_guess: "Score Guess",
  exact_score_guess: "Exact Score Guess",
};

// Supabase's API caps an unfiltered select at 1000 rows -- a season with
// enough picks would silently truncate past that, same bug class
// picks_week_tallies exists to avoid for win/loss tallies. The tiebreaker
// math needs raw per-pick data that view doesn't carry, so it pages
// through instead.
async function fetchAllRows(supabase, table, selectCols, seasonId) {
  let rows = [];
  let offset = 0;
  const pageSize = 1000;
  for (;;) {
    const { data, error } = await supabase.from(table).select(selectCols).eq("season_id", seasonId).range(offset, offset + pageSize - 1);
    if (error) throw error;
    rows = rows.concat(data || []);
    if (!data || data.length < pageSize) break;
    offset += pageSize;
  }
  return rows;
}

// Returns {username: score} for this rule, higher = better, among just
// these (currently tied) usernames -- or null if this rule can't be
// applied at all right now (e.g. no tiebreaker game configured), in which
// case the caller moves on to the next rule in the chain untouched. A
// per-player null score (only possible for score_guess) means THAT player
// couldn't be scored (no guess submitted). Mirrors
// pages/2_🏆_Leaderboard.py's _tiebreaker_scores() exactly.
function tiebreakerScores(rule, usernames, ctx) {
  const uset = new Set(usernames);

  if (rule === "head_to_head") {
    const byGame = {};
    for (const p of ctx.picks) {
      if (!uset.has(p.username)) continue;
      (byGame[p.game_id] ||= {})[p.username] = p.selected_team;
    }
    const h2h = {};
    for (const u of usernames) h2h[u] = 0;
    for (const gameId in byGame) {
      const picksMap = byGame[gameId];
      const winningTeam = ctx.gamesById[gameId]?.winning_team;
      if (!winningTeam) continue;
      const players = Object.keys(picksMap);
      for (let i = 0; i < players.length; i++) {
        for (let j = i + 1; j < players.length; j++) {
          const a = players[i], b = players[j];
          if (picksMap[a] === picksMap[b]) continue; // same pick -- doesn't separate them
          if (picksMap[a] === winningTeam) h2h[a]++;
          else if (picksMap[b] === winningTeam) h2h[b]++;
        }
      }
    }
    return h2h;
  }

  if (rule === "margin") {
    const totals = {};
    for (const u of usernames) totals[u] = 0;
    for (const p of ctx.picks) {
      if (uset.has(p.username) && p.margin != null) totals[p.username] += Number(p.margin);
    }
    return totals;
  }

  if (rule === "score_guess") {
    if (ctx.finalTotal == null) return null;
    const result = {};
    for (const u of usernames) {
      const guess = ctx.guessesByUsername[u];
      result[u] = guess == null ? null : -Math.abs(Number(guess) - ctx.finalTotal);
    }
    return result;
  }

  if (rule === "exact_score_guess") {
    if (ctx.tbHomeScore == null || ctx.tbAwayScore == null) return null;
    const result = {};
    for (const u of usernames) {
      const g = ctx.exactGuessesByUsername[u];
      if (!g || g.homeGuess == null || g.awayGuess == null) {
        result[u] = null;
      } else {
        result[u] = -(Math.abs(Number(g.homeGuess) - ctx.tbHomeScore) + Math.abs(Number(g.awayGuess) - ctx.tbAwayScore));
      }
    }
    return result;
  }

  return null;
}

// Returns an ORDERED list of [members, decidedByLabel] -- members is a
// still-tied cluster (size 1 once fully resolved), decidedByLabel is
// which method separated this cluster from the others at the step that
// did it (null if the whole chain ran out and this cluster of size > 1 is
// still tied, same as today's "share a place" behavior). Mirrors
// pages/2_🏆_Leaderboard.py's resolve_tiebreaker_groups() exactly.
function resolveTiebreakerGroups(tiedUsernames, rules, ctx) {
  if (tiedUsernames.length <= 1) return [[tiedUsernames.slice(), null]];
  if (!rules.length) return [[tiedUsernames.slice(), null]];

  const [rule, ...remainingRules] = rules;
  const scores = tiebreakerScores(rule, tiedUsernames, ctx);
  if (scores == null) return resolveTiebreakerGroups(tiedUsernames, remainingRules, ctx);

  const ordered = [...tiedUsernames].sort((a, b) => {
    const sa = scores[a] ?? null, sb = scores[b] ?? null;
    if ((sa === null) !== (sb === null)) return sa === null ? 1 : -1;
    if (sa === null && sb === null) return 0;
    return sb - sa;
  });
  const buckets = [];
  for (const u of ordered) {
    const v = scores[u] ?? null;
    const last = buckets[buckets.length - 1];
    if (last && v !== null && last.v === v) last.members.push(u);
    else buckets.push({ v, members: [u] });
  }

  const label = TIEBREAKER_SHORT_LABELS[rule] || rule;
  const result = [];
  for (const { members } of buckets) {
    if (members.length === 1) result.push([members, label]);
    else result.push(...resolveTiebreakerGroups(members, remainingRules, ctx));
  }
  return result;
}

export function renderLeaderboard(el, { supabase, user, username, unreadDmSenders, markDmRead, currentSeason, currentLeague }) {
  // Falls back to Week 1 only if the Picks tab hasn't set a week yet this
  // session (Picks is the default tab, so in practice this almost always
  // already reflects whatever week the player was just looking at there).
  const s = {
    loading: true, error: "", picksData: [], avatars: {}, selectedWeek: getSharedWeek() || 1,
    seasons: [], selectedSeasonId: currentSeason?.id ?? null,
    poolPlayers: [], // league_members.select("paid, free_play") for this league -- loaded once in init(), not season-scoped
    profile: null, // { userId, username } when the profile sheet is open
    dm: null, // { otherId, otherUsername, messages, loading } when a DM thread is open
    tiebreakerRules: [], // this league's leagues.tiebreaker_rules, refreshed by loadStandings()
    tiebreakCtx: null, // {picks, gamesById, finalTotal, guessesByUsername} -- only set once a chain is configured AND the season's last week is fully graded
  };
  let dmTimer = null;

  function draw() {
    if (s.loading) {
      el.innerHTML = `<div class="centered"><div class="loading-spinner"></div></div>`;
      return;
    }
    if (s.error) {
      el.innerHTML = `<div class="error-msg">${escapeHtml(s.error)}</div>`;
      return;
    }
    if (!s.picksData.length) {
      el.innerHTML = `<h2>\u{1F3C6} League Standings</h2><div class="card">No player picks have been submitted yet in this league.</div>`;
      return;
    }

    const hasAnyGraded = s.picksData.some((r) => r.wins > 0 || r.losses > 0);
    if (!hasAnyGraded) {
      const roster = [...new Set(s.picksData.map((p) => p.username))];
      el.innerHTML = `
        <h2>\u{1F3C6} League Standings</h2>
        <div class="card">\u{1F3C8} Total standings will update here as soon as games are graded.</div>
        <h3>Active League Roster</h3>
        <div class="card">${roster.map((u) => `
          <div class="player-with-avatar" style="margin-bottom:6px;">
            <span class="avatar-circle-sm">${avatarInnerHtml(s.avatars[u]?.url, s.avatars[u]?.monogram, u)}</span>${escapeHtml(u)}
          </div>
        `).join("")}</div>
      `;
      return;
    }

    // Keyed by the stable user_id, never by the display name -- a rename
    // can never split or orphan someone's record here, because
    // picks_week_tallies (see the "avatars everywhere" migration) groups
    // by user_id in Postgres and joins in whatever the player's CURRENT
    // name is, live, every time this loads.
    const byPlayer = {};
    for (const r of s.picksData) {
      const rec = (byPlayer[r.user_id] ||= { user_id: r.user_id, username: r.username, wins: 0, losses: 0 });
      rec.wins += r.wins;
      rec.losses += r.losses;
    }
    const standings = Object.values(byPlayer).filter((r) => r.wins + r.losses > 0);
    standings.forEach((r) => (r.winPct = r.wins / (r.wins + r.losses)));
    standings.sort((a, b) => (b.wins - a.wins) || (a.losses - b.losses));

    // Rank by wins, ties share a place (1-2-2-4), same as Excel's RANK().
    let lastWins = null, lastPlace = 0;
    standings.forEach((r, i) => {
      if (r.wins !== lastWins) { lastPlace = i + 1; lastWins = r.wins; }
      r.place = lastPlace;
    });

    const winsCounts = {};
    for (const r of standings) winsCounts[r.wins] = (winsCounts[r.wins] || 0) + 1;
    const hasTies = Object.values(winsCounts).some((c) => c > 1);
    let tiebreakApplied = false;

    // Season-end tiebreakers -- mirrors pages/2_\u{1F3C6}_Leaderboard.py's own
    // resolve_tiebreaker_groups exactly. s.tiebreakCtx is only set once
    // this league has a chain configured AND loadTiebreakers() determined
    // the season's last week is fully graded.
    if (s.tiebreakCtx) {
      const byWins = {};
      for (const r of standings) (byWins[r.wins] ||= []).push(r);
      for (const wins in byWins) {
        const group = byWins[wins];
        if (group.length <= 1) continue;
        const byUsername = {};
        for (const r of group) byUsername[r.username] = r;
        const tiedUsernames = group.map((r) => r.username);
        let placeCounter = group[0].place;
        for (const [members, label] of resolveTiebreakerGroups(tiedUsernames, s.tiebreakerRules, s.tiebreakCtx)) {
          for (const u of members) {
            const r = byUsername[u];
            r.place = placeCounter;
            if (label) r.tiebreakLabel = label;
          }
          placeCounter += members.length;
        }
      }
      standings.sort((a, b) => a.place - b.place || b.wins - a.wins);
      tiebreakApplied = true;
    }

    // Rank change vs. the standings as of the week before the most recent
    // one with any graded games -- a lightweight "last week" comparison
    // computed from the same picks_week_tallies rows already loaded, no
    // extra query needed.
    const weeksWithData = [...new Set(s.picksData.filter((r) => r.wins + r.losses > 0).map((r) => r.week_number))].sort((a, b) => a - b);
    const latestWeek = weeksWithData[weeksWithData.length - 1];
    const priorByPlayer = {};
    if (latestWeek != null) {
      for (const r of s.picksData) {
        if (r.week_number >= latestWeek) continue;
        const rec = (priorByPlayer[r.user_id] ||= { wins: 0, losses: 0 });
        rec.wins += r.wins;
        rec.losses += r.losses;
      }
    }
    const priorList = Object.entries(priorByPlayer)
      .map(([uid, rec]) => ({ user_id: uid, ...rec }))
      .filter((r) => r.wins + r.losses > 0);
    priorList.sort((a, b) => (b.wins - a.wins) || (a.losses - b.losses));
    let plw = null, plp = 0;
    priorList.forEach((r, i) => { if (r.wins !== plw) { plp = i + 1; plw = r.wins; } r.place = plp; });
    const priorPlaceByUser = Object.fromEntries(priorList.map((r) => [r.user_id, r.place]));

    function rankChipHtml(r) {
      const prior = priorPlaceByUser[r.user_id];
      if (prior == null) return `<span class="rank-chip same">NEW</span>`;
      const delta = prior - r.place;
      if (delta > 0) return `<span class="rank-chip up">▲${delta}</span>`;
      if (delta < 0) return `<span class="rank-chip down">▼${-delta}</span>`;
      return `<span class="rank-chip same">–</span>`;
    }
    // Stash each player's trend chip on their standings row -- since
    // `standings` entries are the very same objects stored in `byPlayer`
    // (Object.values doesn't clone), this makes the trend available to
    // drawProfileModal(byPlayer) too, without threading extra state
    // through a function that only ever receives byPlayer.
    standings.forEach((r) => { r.trendHtml = rankChipHtml(r); });

    // The view already has (at most) one row per player per week, so this
    // is a direct lookup rather than a re-aggregation.
    const weekByPlayer = {};
    for (const r of s.picksData) {
      if (r.week_number === s.selectedWeek) weekByPlayer[r.user_id] = { wins: r.wins, losses: r.losses };
    }

    // Week range follows whichever season is selected above (this page can
    // browse past seasons, not just the current one) -- falls back to the
    // live currentSeason's length, then to 16, if the selected season isn't
    // in s.seasons yet (e.g. still loading) or predates this column.
    const _selectedSeasonRow = s.seasons.find((se) => se.id === s.selectedSeasonId);
    const _weekRangeLength = _selectedSeasonRow?.season_weeks ?? currentSeason?.season_weeks ?? 16;
    // Read-only here (unlike the Payment Status / Rules pages, there is no
    // edit control) -- just how much is collected and what each podium
    // place is worth, split evenly across a tie. Null when this league/
    // season isn't tracking a pool at all (no buy-in set), same "hide it"
    // signal those other pages use.
    const _poolSummary = computePoolSummary(_selectedSeasonRow, s.poolPlayers);
    const weekOptions = Array.from({ length: _weekRangeLength }, (_, i) => i + 1);

    // The podium is for actual places 1, 2 and 3 ONLY -- never "whichever
    // 3 distinct place values happen to be smallest". A tie swallows places:
    // a 3-way tie for 1st leaves no place 2 or 3 at all (the next player is
    // 4th), and a 3-way tie for 2nd leaves no place 3 (the next player is
    // 5th) -- in both cases nobody belongs on the podium beyond whatever
    // place groups genuinely exist, and everyone else starts the table
    // below, however their actual place number reads.
    const TIER_BY_PLACE = { 1: "first", 2: "second", 3: "third" };
    const ORDINAL_BY_PLACE = { 1: "1st", 2: "2nd", 3: "3rd" };
    const groupsByPlace = {};
    for (const pl of [1, 2, 3]) {
      const players = standings.filter((r) => r.place === pl);
      if (players.length) groupsByPlace[pl] = { place: pl, tier: TIER_BY_PLACE[pl], players };
    }
    const podiumGroups = Object.values(groupsByPlace);
    const restPlayers = standings.filter((r) => r.place > 3);
    // Classic podium order -- 2nd on the left, 1st centered, 3rd on the
    // right -- now that height is back as a visual cue (the riser block
    // below each card), centering the champion reads correctly again.
    // Any place without a group (swallowed by a tie above it) is simply
    // omitted rather than leaving a gap.
    const visualOrder = [2, 1, 3].map((pl) => groupsByPlace[pl]).filter(Boolean);

    // True podium silhouette: a colored "riser" block per place, height
    // tiered by rank (1st tallest), anchored to a shared baseline so the
    // steps actually line up like a real award podium. The player card
    // above the riser is the same shape for every place, so a big tie
    // (several avatars) just wraps into a row instead of being squeezed
    // into a shrunken block -- that cramped-tie look was the "confusing"
    // feedback the earlier flat redesign was reacting to; this keeps the
    // podium silhouette the user liked while fixing that specific case.
    // Solo place: the full avatar-above-name card (unchanged). Tied place:
    // a compact row -- small avatar beside name + a single condensed
    // stat line -- so a 3-4 way tie reads as a mini leaderboard within
    // that one riser instead of a wide, shrunken wrap of cards.
    function podiumPlayerHtml(r, tied) {
      const dmDot = unreadDmSenders?.[r.user_id] ? `<span class="dm-unread-dot" title="New message"></span>` : "";
      const wk = weekByPlayer[r.user_id] || { wins: 0, losses: 0 };
      if (tied) {
        // Trend sits in its own flex slot, OUTSIDE the name/record column
        // that truncates with an ellipsis -- otherwise on a narrow tied
        // card the trend chip was exactly what got clipped off the end
        // of "7–3 · 70.0% · ▼1", making it look like trend wasn't there.
        return `
          <button type="button" class="podium-player" data-open-profile="${escapeHtml(r.user_id)}" data-open-profile-name="${escapeHtml(r.username)}">
            <span class="avatar-circle-lg podium-avatar">${avatarInnerHtml(s.avatars[r.username]?.url, s.avatars[r.username]?.monogram, r.username)}</span>
            <div class="podium-player-info">
              <div class="podium-name">${escapeHtml(r.username)}${dmDot}</div>
              <div class="podium-record">${r.wins}–${r.losses} · ${(r.winPct * 100).toFixed(1)}%</div>
              <div class="podium-record">Wk ${s.selectedWeek}: ${wk.wins}–${wk.losses}</div>
            </div>
            <span class="podium-trend">${rankChipHtml(r)}</span>
          </button>
        `;
      }
      return `
        <button type="button" class="podium-player" data-open-profile="${escapeHtml(r.user_id)}" data-open-profile-name="${escapeHtml(r.username)}">
          <span class="avatar-circle-lg podium-avatar">${avatarInnerHtml(s.avatars[r.username]?.url, s.avatars[r.username]?.monogram, r.username)}</span>
          <div class="podium-name">${escapeHtml(r.username)}${dmDot}</div>
          <div class="podium-record">${r.wins}–${r.losses} <span style="opacity:0.7;">overall</span></div>
          <div class="podium-record">${(r.winPct * 100).toFixed(1)}% win · ${rankChipHtml(r)}</div>
          <div class="podium-record">Wk ${s.selectedWeek}: ${wk.wins}–${wk.losses}</div>
        </button>
      `;
    }

    function podiumTierHtml(group) {
      const { tier, place, players } = group;
      const medal = MEDALS[place];
      const tied = players.length > 1;
      const tierClass = tied ? `${tier} podium-tied` : tier;
      // A tie splits that place's payout evenly across however many
      // players share it -- e.g. two players tied for 1st each get half
      // of the 1st-place amount, not the full amount twice over.
      let amountHtml = "";
      if (_poolSummary) {
        const payoutEntry = _poolSummary.payoutsNow.find((p) => p.label === ORDINAL_BY_PLACE[place]);
        const amt = payoutEntry ? payoutEntry.amount : 0;
        if (amt > 0) {
          amountHtml = `<div class="podium-riser-amount">${fmtMoney(amt / players.length)}${tied ? " ea." : ""}</div>`;
        }
      }
      return `
        <div class="podium-item ${tierClass}">
          <div class="podium-rank-badge">${medal} ${ORDINAL_BY_PLACE[place]}</div>
          <div class="podium-players-stack">
            ${players.map((r) => podiumPlayerHtml(r, tied)).join("")}
          </div>
          <div class="podium-riser">
            <div class="podium-riser-num">${place}</div>
            ${amountHtml}
          </div>
        </div>
      `;
    }

    el.innerHTML = `
      <h2>\u{1F3C6} League Standings</h2>
      <div class="lb-selectors-row">
        ${s.seasons.length > 1 ? `
          <div class="lb-select-group">
            <label class="hint" style="white-space:nowrap;">Season:</label>
            <select id="lb-season-select">
              ${s.seasons.map((se) => `<option value="${se.id}" ${se.id === s.selectedSeasonId ? "selected" : ""}>${escapeHtml(se.label)}</option>`).join("")}
            </select>
          </div>
        ` : ""}
        <div class="lb-select-group">
          <label class="hint" style="white-space:nowrap;">Week:</label>
          <select id="lb-week-select">
            ${weekOptions.map((w) => `<option value="${w}" ${w === s.selectedWeek ? "selected" : ""}>${w}</option>`).join("")}
          </select>
        </div>
      </div>

      ${_poolSummary ? `<div class="card" style="margin-bottom:10px;">\u{1F4B0} <b>${fmtMoney(_poolSummary.collected)}</b> collected. Full pool if everyone pays: ${fmtMoney(_poolSummary.target)}.</div>` : ""}

      ${tiebreakApplied
        ? `<div class="hint" style="margin-bottom:8px;">\u{1F3C6} Season complete — ties broken using: ${s.tiebreakerRules.map((r) => escapeHtml(TIEBREAKER_SHORT_LABELS[r] || r)).join(" → ")}. Players still listed at the same place remain tied even after the full chain.</div>`
        : (s.tiebreakerRules.length && hasTies ? `<div class="hint" style="margin-bottom:8px;">ℹ️ This league's tiebreaker chain will apply to these ties once the season is complete.</div>` : "")}

      ${podiumGroups.length ? `<div class="podium">${visualOrder.map(podiumTierHtml).join("")}</div>` : ""}

      <div style="overflow-x:auto;">
        <table class="standings">
          <thead><tr><th>Rank</th><th>Player</th><th>Overall</th><th>Week ${s.selectedWeek}</th><th>Win %</th></tr></thead>
          <tbody>
            ${(restPlayers.length ? restPlayers : standings).map((r) => {
              const wk = weekByPlayer[r.user_id] || { wins: 0, losses: 0 };
              const rankClass = r.place <= 3 ? `rank-${r.place}` : "";
              const isMe = r.user_id === user.id;
              return `<tr class="standings-clickable ${isMe ? "standings-me" : ""}" data-open-profile="${escapeHtml(r.user_id)}" data-open-profile-name="${escapeHtml(r.username)}">
                <td class="${rankClass} rank-cell">
                  <div class="rank-num">${MEDALS[r.place] || r.place}</div>
                  ${rankChipHtml(r)}
                </td>
                <td><span class="player-with-avatar"><span class="avatar-circle-sm">${avatarInnerHtml(s.avatars[r.username]?.url, s.avatars[r.username]?.monogram, r.username)}</span>${escapeHtml(r.username)}${isMe ? ` <span class="hint">(you)</span>` : ""}${unreadDmSenders?.[r.user_id] ? `<span class="dm-unread-dot" title="New message"></span>` : ""}${r.tiebreakLabel ? `<div class="hint" style="font-size:0.72rem;">${escapeHtml(r.tiebreakLabel)}</div>` : ""}</span></td>
                <td>${r.wins} | ${r.losses}</td>
                <td>${wk.wins} | ${wk.losses}</td>
                <td>${(r.winPct * 100).toFixed(1)}%</td>
              </tr>`;
            }).join("")}
          </tbody>
        </table>
      </div>
      <div class="hint" style="margin-top:8px;">Tap a player to see their picture, full record, and send them a message.</div>
    `;

    el.querySelector("#lb-week-select").addEventListener("change", (e) => {
      s.selectedWeek = Number(e.target.value);
      setSharedWeek(s.selectedWeek);
      draw();
    });

    el.querySelector("#lb-season-select")?.addEventListener("change", async (e) => {
      s.selectedSeasonId = Number(e.target.value);
      await loadStandings();
    });

    el.querySelectorAll("[data-open-profile]").forEach((node) => {
      node.addEventListener("click", () => {
        openProfile(node.dataset.openProfile, node.dataset.openProfileName);
      });
    });

    const modalAlreadyOpen = !!document.querySelector(".modal-backdrop");
    if (s.profile && !modalAlreadyOpen) drawProfileModal(byPlayer);
    if (s.dm && !modalAlreadyOpen) drawDmModal();
  }

  function openProfile(userId, uname) {
    s.profile = { userId, username: uname };
    draw();
  }

  function drawProfileModal(byPlayer) {
    const { userId, username: uname } = s.profile;
    const rec = byPlayer[userId] || { wins: 0, losses: 0 };
    const weeks = s.picksData
      .filter((r) => r.user_id === userId && r.wins + r.losses > 0)
      .sort((a, b) => a.week_number - b.week_number);
    const isMe = userId === user.id;

    const wrap = document.createElement("div");
    wrap.className = "modal-backdrop";
    wrap.innerHTML = `
      <div class="modal-sheet">
        <div class="profile-head">
          <span class="avatar-circle-lg profile-avatar-xl">${avatarInnerHtml(s.avatars[uname]?.url, s.avatars[uname]?.monogram, uname)}</span>
          <h2 style="margin:0;">${escapeHtml(uname)}${isMe ? ` <span class="hint">(you)</span>` : ""}</h2>
          <div class="hint">${rec.wins}–${rec.losses} overall · ${rec.wins + rec.losses ? ((rec.wins / (rec.wins + rec.losses)) * 100).toFixed(1) : "0.0"}% win rate${rec.trendHtml ? ` · ${rec.trendHtml}` : ""}</div>
        </div>
        ${weeks.length ? `
          <table class="profile-weeks">
            <thead><tr><th>Week</th><th>W</th><th>L</th></tr></thead>
            <tbody>${weeks.map((w) => `<tr class="standings-clickable" data-week="${w.week_number}"><td>${w.week_number}</td><td>${w.wins}</td><td>${w.losses}</td></tr>`).join("")}</tbody>
          </table>
          <div class="hint" style="text-align:center; margin-top:6px;">Tap a week to see those picks.</div>
        ` : `<div class="hint" style="text-align:center;">No graded weeks yet.</div>`}
        <div class="btn-row" style="margin-top:14px;">
          ${!isMe ? `<button class="btn btn-primary" id="profile-message-btn">\u{1F4AC} Message ${escapeHtml(uname)}</button>` : ""}
          <button class="btn btn-secondary" id="profile-close-btn">Close</button>
        </div>
      </div>
    `;
    document.body.appendChild(wrap);
    wrap.querySelectorAll("tr[data-week]").forEach((row) => {
      row.addEventListener("click", () => {
        openWeekPicksModal(userId, uname, Number(row.dataset.week), wrap);
      });
    });
    wrap.querySelector("#profile-close-btn").addEventListener("click", () => {
      s.profile = null;
      wrap.remove();
    });
    wrap.querySelector("#profile-message-btn")?.addEventListener("click", () => {
      s.profile = null;
      wrap.remove();
      openDmThread(userId, uname);
    });
  }

  // Opens on top of the profile sheet (its own stacked modal-backdrop, same
  // pattern as the DM thread / photo cropper elsewhere) and shows exactly
  // what a player picked that week -- matchup, their team, the spread they
  // picked it at, and the graded result if there is one. Scoped to
  // whichever season the Standings tab is currently showing, not always
  // the live current season, so this stays correct when looking at a past
  // season's final standings too.
  async function openWeekPicksModal(userId, uname, weekNumber, profileWrap) {
    const panel = document.createElement("div");
    panel.className = "modal-backdrop";
    document.body.appendChild(panel);

    // The X goes all the way back to the Standings list -- it closes both
    // this popup and the profile sheet underneath it, not just itself.
    function closeToStandings() {
      panel.remove();
      profileWrap?.remove();
      s.profile = null;
    }

    panel.innerHTML = `
      <div class="modal-sheet sched-sheet">
        <button class="modal-close-x" id="week-picks-x-btn" aria-label="Close">&times;</button>
        <div class="sheet-compact-title" id="week-picks-compact-title">${escapeHtml(uname)} &middot; Wk ${weekNumber}</div>
        <div class="sheet-scroll" id="week-picks-scroll">
          <div class="team-sched-hero">
            <div class="team-sched-hero-avatar">${avatarInnerHtml(s.avatars[uname]?.url, s.avatars[uname]?.monogram, uname)}</div>
            <h3 class="team-sched-hero-name">${escapeHtml(uname)}</h3>
            <div class="team-sched-hero-sub">Week ${weekNumber} Picks</div>
          </div>
          <div class="hint" style="text-align:center;">Loading…</div>
        </div>
      </div>
    `;
    panel.querySelector("#week-picks-x-btn").addEventListener("click", closeToStandings);

    try {
      // Only game_id/result/selected_team/spread_at_pick are ever read out of
      // these rows below (by weekPickRowHtml) -- narrowed from select("*").
      let picksQuery = supabase.from("picks").select("game_id, result, selected_team, spread_at_pick").eq("user_id", userId).eq("week_number", weekNumber);
      let gamesQuery = supabase.from("games").select("*").eq("week_number", weekNumber);
      if (s.selectedSeasonId != null) {
        picksQuery = picksQuery.eq("season_id", s.selectedSeasonId);
        gamesQuery = gamesQuery.eq("season_id", s.selectedSeasonId);
      }
      const [{ data: picks, error: pErr }, { data: games, error: gErr }] = await Promise.all([picksQuery, gamesQuery]);
      if (pErr) throw pErr;
      if (gErr) throw gErr;

      const gameLookup = Object.fromEntries((games || []).map((g) => [g.game_id, g]));
      // Best-effort -- an empty/failed result from ESPN just means the
      // detail popup opens without a live clock/linescore for this game,
      // same graceful-degradation as everywhere else that uses this.
      const liveScores = await fetchLiveScores(games || []);
      const rows = (picks || []).slice().sort((a, b) => {
        const ga = gameLookup[a.game_id], gb = gameLookup[b.game_id];
        return (ga?.kickoff_time || "").localeCompare(gb?.kickoff_time || "");
      });

      panel.innerHTML = `
        <div class="modal-sheet sched-sheet">
          <button class="modal-close-x" id="week-picks-x-btn" aria-label="Close">&times;</button>
          <div class="sheet-compact-title" id="week-picks-compact-title">${escapeHtml(uname)} &middot; Wk ${weekNumber}</div>
          <div class="sheet-scroll" id="week-picks-scroll">
            <div class="team-sched-hero">
              <div class="team-sched-hero-avatar">${avatarInnerHtml(s.avatars[uname]?.url, s.avatars[uname]?.monogram, uname)}</div>
              <h3 class="team-sched-hero-name">${escapeHtml(uname)}</h3>
              <div class="team-sched-hero-sub">Week ${weekNumber} Picks</div>
            </div>
            ${rows.length ? rows.map((p) => weekPickRowHtml(gameLookup[p.game_id], p, liveScores[p.game_id])).join("") : `<div class="hint" style="text-align:center;">No picks on file for this week.</div>`}
            <button class="btn btn-secondary" id="week-picks-close-btn" style="margin-top:10px;">Close</button>
          </div>
        </div>
      `;
      panel.querySelector("#week-picks-x-btn").addEventListener("click", closeToStandings);
      panel.querySelector("#week-picks-close-btn").addEventListener("click", () => panel.remove());
      const weekPicksScrollEl = panel.querySelector("#week-picks-scroll");
      const weekPicksCompactTitle = panel.querySelector("#week-picks-compact-title");
      weekPicksScrollEl.addEventListener("scroll", () => {
        weekPicksCompactTitle.classList.toggle("visible", weekPicksScrollEl.scrollTop > 70);
      });
      panel.querySelectorAll("[data-open-gamecard]").forEach((headerEl) => {
        headerEl.addEventListener("click", () => {
          const gid = headerEl.dataset.openGamecard;
          const g = gameLookup[gid];
          if (g) openGameDetailModal(g, liveScores[gid]);
        });
      });
    } catch (e) {
      panel.innerHTML = `
        <div class="modal-sheet">
          <button class="modal-close-x" id="week-picks-x-btn" aria-label="Close">&times;</button>
          <h3 style="text-align:center; margin-top:0;">${escapeHtml(uname)} -- Week ${weekNumber}</h3>
          <div class="error-msg" style="text-align:center;">Couldn't load picks: ${escapeHtml(e.message || String(e))}</div>
          <button class="btn btn-secondary" id="week-picks-close-btn" style="margin-top:10px;">Close</button>
        </div>
      `;
      panel.querySelector("#week-picks-x-btn").addEventListener("click", closeToStandings);
      panel.querySelector("#week-picks-close-btn").addEventListener("click", () => panel.remove());
    }
  }

  async function openDmThread(otherId, otherUsername) {
    markDmRead?.(otherId);
    s.dm = { otherId, otherUsername, messages: [], loading: true };
    draw();
    await loadDm();
    if (dmTimer) clearInterval(dmTimer);
    dmTimer = setInterval(loadDm, 4000);
  }

  function closeDm() {
    s.dm = null;
    if (dmTimer) { clearInterval(dmTimer); dmTimer = null; }
  }

  async function loadDm() {
    if (!s.dm) return;
    try {
      const { otherId } = s.dm;
      // Only sender_id/created_at/message are ever read off these rows --
    // narrowed from select("*"). Polled every 4s while this thread is open.
    const { data, error } = await supabase.from("direct_messages").select("sender_id, created_at, message")
        .or(`and(sender_id.eq.${user.id},recipient_id.eq.${otherId}),and(sender_id.eq.${otherId},recipient_id.eq.${user.id})`)
        .order("created_at", { ascending: true });
      if (error) throw error;
      s.dm.messages = data || [];
      s.dm.loading = false;
      redrawDmModal();
    } catch (e) {
      s.dm.loading = false;
      s.dm.error = e.message || "Couldn't load messages.";
      redrawDmModal();
    }
  }

  function dmMsgHtml(m) {
    const mine = m.sender_id === user.id;
    let timeStr = "";
    try {
      timeStr = new Date(m.created_at).toLocaleString("en-US", {
        month: "numeric", day: "numeric", hour: "numeric", minute: "2-digit", timeZone: "America/New_York",
      });
    } catch (_) {}
    return `
      <div class="dm-msg ${mine ? "mine" : ""}">
        <div class="meta">${mine ? "You" : escapeHtml(s.dm.otherUsername)} · ${escapeHtml(timeStr)}</div>
        <div class="bubble">${escapeHtml(m.message)}</div>
      </div>
    `;
  }

  function drawDmModal() {
    const wrap = document.createElement("div");
    wrap.className = "modal-backdrop";
    wrap.id = "dm-modal-backdrop";
    renderDmInner(wrap);
    document.body.appendChild(wrap);
  }

  function renderDmInner(wrap) {
    const { otherUsername, messages, loading, error } = s.dm;
    wrap.innerHTML = `
      <div class="modal-sheet">
        <h2 style="display:flex; align-items:center; gap:8px;">
          <span class="avatar-circle-sm">${avatarInnerHtml(s.avatars[otherUsername]?.url, s.avatars[otherUsername]?.monogram, otherUsername)}</span>
          ${escapeHtml(otherUsername)}
        </h2>
        ${error ? `<div class="error-msg">${escapeHtml(error)}</div>` : ""}
        <div class="dm-list" id="dm-list">
          ${loading ? `<div class="centered" style="min-height:0; padding:20px 0;"><div class="loading-spinner"></div></div>` : (
            messages.length ? messages.map(dmMsgHtml).join("") : `<div class="hint" style="text-align:center;">No messages yet — say hi!</div>`
          )}
        </div>
        <div class="dm-input-row">
          <textarea id="dm-text-input" placeholder="Message ${escapeHtml(otherUsername)}…" rows="1"></textarea>
          <button class="btn btn-primary" id="dm-send-btn">Send</button>
        </div>
        <button class="btn btn-secondary" id="dm-close-btn" style="margin-top:10px;">Close</button>
      </div>
    `;
    const list = wrap.querySelector("#dm-list");
    if (list) list.scrollTop = list.scrollHeight + 1000;

    wrap.querySelector("#dm-close-btn").addEventListener("click", () => {
      closeDm();
      wrap.remove();
    });
    const sendBtn = wrap.querySelector("#dm-send-btn");
    const textInput = wrap.querySelector("#dm-text-input");
    const send = async () => {
      const text = (textInput.value || "").trim();
      if (!text || !s.dm) return;
      sendBtn.disabled = true;
      try {
        const { error: insErr } = await supabase.from("direct_messages").insert({
          sender_id: user.id, recipient_id: s.dm.otherId, message: text,
        });
        if (insErr) throw insErr;
        textInput.value = "";
        await loadDm();
      } catch (e) {
        s.dm.error = "Couldn't send: " + (e.message || e);
        redrawDmModal();
      } finally {
        sendBtn.disabled = false;
      }
    };
    sendBtn.addEventListener("click", send);
    textInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); }
    });
  }

  function redrawDmModal() {
    const wrap = document.getElementById("dm-modal-backdrop");
    if (wrap) renderDmInner(wrap);
  }

  // Re-usable for both the first load and a season-switch -- the season
  // dropdown only ever needs to swap this data and redraw, not reload the
  // whole page.
  async function loadStandings() {
    s.loading = true;
    draw();
    try {
      // picks_week_tallies is a Postgres view (user_id + week_number -> wins/
      // losses, with the player's current name and season_id joined in
      // live) instead of raw picks rows. Two things this fixes at once:
      // (1) the raw picks table recently passed Supabase's default 1000-row
      // API cap, which was silently truncating this unfiltered select and
      // producing wrong, randomly-shifting totals; (2) grouping by user_id
      // instead of by username means a display-name change can never split
      // or orphan anyone's record again, however the rename happens.
      let tallyQuery = supabase.from("picks_week_tallies").select("user_id, username, week_number, wins, losses, season_id");
      if (s.selectedSeasonId != null) tallyQuery = tallyQuery.eq("season_id", s.selectedSeasonId);
      const [{ data, error }, avatars] = await Promise.all([
        tallyQuery,
        fetchAvatarsByUsername(supabase),
      ]);
      if (error) throw error;
      s.picksData = data || [];
      s.avatars = avatars;
      await loadTiebreakers();
      s.loading = false;
      draw();
    } catch (e) {
      s.loading = false;
      s.error = e.message || "Couldn't load standings.";
      draw();
    }
  }

  // Season-end tiebreakers -- only prefetches the extra data (raw picks,
  // games, guesses) once this league has a chain configured AND the
  // season's last week is fully graded (mirrors checkWeekRecap()'s own
  // "completed week" check, just pinned to the season's final week).
  // draw() stays synchronous -- it just reads whatever this already
  // resolved into s.tiebreakerRules/s.tiebreakCtx.
  async function loadTiebreakers() {
    s.tiebreakerRules = [];
    s.tiebreakCtx = null;
    if (!currentLeague?.id || s.selectedSeasonId == null) return;
    try {
      const { data: leagueRow } = await supabase.from("leagues").select("tiebreaker_rules").eq("id", currentLeague.id).maybeSingle();
      const rules = leagueRow?.tiebreaker_rules || [];
      if (!rules.length) return;

      const seasonMeta = s.seasons.find((se) => se.id === s.selectedSeasonId);
      const seasonWeeks = seasonMeta?.season_weeks;
      if (!seasonWeeks) return;

      const { data: lastWeekGames } = await supabase.from("games").select("status")
        .eq("season_id", s.selectedSeasonId).eq("week_number", seasonWeeks);
      const seasonComplete = !!(lastWeekGames && lastWeekGames.length && lastWeekGames.every((g) => g.status === "final"));
      s.tiebreakerRules = rules;
      if (!seasonComplete) return;

      // Each game-based method (score_guess / exact_score_guess) can point
      // at a DIFFERENT game -- season_tiebreaker_games has one row per
      // (season, method), each embedding its own game's status/scores, so
      // the two methods are resolved independently here instead of
      // assuming they share one game (mirrors pages/2_🏆_Leaderboard.py's
      // own _tb_final_scores() exactly; the single shared seasons.
      // tiebreaker_game_id column this used to read is no longer kept up
      // to date by the admin UI -- see season_tiebreaker_games instead).
      const [{ data: tbGameRows }, picksRows, gamesRows] = await Promise.all([
        supabase.from("season_tiebreaker_games").select("method, games(status, home_score, away_score)").eq("season_id", s.selectedSeasonId),
        fetchAllRows(supabase, "picks", "username, game_id, selected_team, margin", s.selectedSeasonId),
        fetchAllRows(supabase, "games", "game_id, winning_team", s.selectedSeasonId),
      ]);
      const tbGamesByMethod = {};
      for (const r of tbGameRows || []) {
        if (r.games) tbGamesByMethod[r.method] = r.games;
      }
      function tbFinalScores(method) {
        const g = tbGamesByMethod[method];
        if (g && g.status === "final" && g.home_score != null && g.away_score != null) {
          return [Number(g.home_score), Number(g.away_score)];
        }
        return [null, null];
      }
      const [sgHome, sgAway] = tbFinalScores("score_guess");
      const finalTotal = sgHome != null ? sgHome + sgAway : null;
      const [tbHomeScore, tbAwayScore] = tbFinalScores("exact_score_guess");

      // Built from this season's own picks_week_tallies rows (already
      // fetched above into s.picksData) rather than a separate, unscoped
      // players query -- every player with a tiebreaker guess has at
      // least one pick this season, so this covers everyone who matters.
      const usernameById = {};
      for (const r of s.picksData) usernameById[r.user_id] = r.username;
      const guessesByUsername = {};
      const exactGuessesByUsername = {};
      if (sgHome != null || tbHomeScore != null) {
        const { data: guessRows } = await supabase.from("tiebreaker_guesses").select("user_id, guess, home_guess, away_guess").eq("season_id", s.selectedSeasonId);
        for (const g of guessRows || []) {
          const uname = usernameById[g.user_id];
          if (!uname) continue;
          if (g.guess != null) guessesByUsername[uname] = g.guess;
          exactGuessesByUsername[uname] = { homeGuess: g.home_guess, awayGuess: g.away_guess };
        }
      }

      const gamesById = {};
      for (const g of gamesRows) gamesById[g.game_id] = g;
      s.tiebreakCtx = { picks: picksRows, gamesById, finalTotal, guessesByUsername, tbHomeScore, tbAwayScore, exactGuessesByUsername };
    } catch (_) {
      s.tiebreakerRules = [];
      s.tiebreakCtx = null;
    }
  }

  (async function init() {
    try {
      const [{ data: seasons }, { data: memberRows }] = await Promise.all([
        // Scoped to this league -- without .eq("league_id", ...) this
        // pulled every season from every league in the database, so the
        // season switcher could show (and let you select) a completely
        // different league's season, e.g. two leagues both happening to
        // have a season literally labeled "2026 Season".
        supabase.from("seasons").select("id, year, label, season_weeks, buyin_amount, payout_mode, payout_pct_1, payout_pct_2, payout_pct_3, payout_type_1, payout_type_2, payout_type_3, payout_flat_1, payout_flat_2, payout_flat_3").eq("league_id", currentLeague.id).order("year", { ascending: false }),
        supabase.from("league_members").select("paid, free_play").eq("league_id", currentLeague.id),
      ]);
      s.seasons = seasons || [];
      s.poolPlayers = memberRows || [];
      if (s.selectedSeasonId == null && s.seasons.length) s.selectedSeasonId = s.seasons[0].id;
    } catch (_) {
      s.seasons = [];
      s.poolPlayers = [];
    }
    await loadStandings();
  })();

  draw();

  const observer = new MutationObserver(() => {
    if (!document.body.contains(el)) {
      if (dmTimer) clearInterval(dmTimer);
      observer.disconnect();
    }
  });
  observer.observe(document.body, { childList: true, subtree: true });
}
