import { escapeHtml, openGameDetailModal, resolveFavIsHome, fetchWeekLock } from "./app.js";
import { getSharedWeek, setSharedWeek } from "./weekState.js";
import { teamMatchesQuery } from "./conferences.js";

const EASTERN_TZ = "America/New_York";

// Every game in the season for a playoff_bracket league -- doesn't depend
// on which week is currently selected at all, so there's no reason to
// re-fetch it on every week-dropdown change or every time the player flips
// back to the Picks tab (renderPicks rebuilds its whole state each time
// it's called). Cached at module scope (survives across renderPicks calls,
// unlike the per-render `s` object) with the same 60s TTL as the live-score
// auto-refresh below, so a newly-synced later round still shows up quickly.
const ALL_SEASON_GAMES_CACHE_TTL_MS = 60000;
let _allSeasonGamesCache = null; // { at, seasonId, games } | null

// ESPN's scoreboard "dates" param buckets a game by its Eastern calendar
// date, not its raw UTC date -- a night game (e.g. an 8:15pm ET kickoff,
// already past midnight UTC) needs to be queried under the Eastern date, or
// it's silently never found. en-CA gives YYYY-MM-DD ordering directly.
const easternDateFmt = new Intl.DateTimeFormat("en-CA", {
  timeZone: EASTERN_TZ, year: "numeric", month: "2-digit", day: "2-digit",
});
function toEasternDateStr(isoTimestamp) {
  return easternDateFmt.format(new Date(isoTimestamp)).replace(/-/g, "");
}

// Tie-broken by game_id when two or more games share the exact same kickoff
// time (a common noon CFB slot, for instance) -- without a deterministic
// tiebreaker, Postgres/PostgREST don't guarantee row order, so this and the
// Streamlit app's own compute_game_numbers() could each see a different
// tie-break order and number the same game differently.
function gameSortKey(a, b) {
  const t = (a.kickoff_time || "").localeCompare(b.kickoff_time || "");
  if (t !== 0) return t;
  return (a.game_id || "").localeCompare(b.game_id || "");
}

function computeGameNumbers(games) {
  const sorted = [...games].sort(gameSortKey);
  const numbers = {};
  sorted.forEach((g, i) => {
    numbers[g.game_id] = { favNum: 2 * (i + 1) - 1, undNum: 2 * (i + 1) };
  });
  return numbers;
}

async function fetchLiveScores(games) {
  const url = window.APP_CONFIG.LIVE_SCORES_URL;
  if (!url || url.includes("YOUR-PROJECT-REF")) return {};

  const byLeague = {};
  for (const g of games) {
    if (!g.league) continue;
    (byLeague[g.league] ||= []).push(g);
  }

  const params = new URLSearchParams();
  for (const [league, list] of Object.entries(byLeague)) {
    const dates = list
      .map((g) => g.kickoff_time)
      .filter(Boolean)
      .map(toEasternDateStr);
    if (!dates.length) continue;
    const min = dates.reduce((a, b) => (a < b ? a : b));
    const max = dates.reduce((a, b) => (a > b ? a : b));
    params.set(`${league.toLowerCase()}_dates`, `${min}-${max}`);
  }
  if (![...params.keys()].length) return {};

  try {
    const resp = await fetch(`${url}?${params.toString()}`, {
      headers: {
        apikey: window.APP_CONFIG.SUPABASE_ANON_KEY,
        Authorization: `Bearer ${window.APP_CONFIG.SUPABASE_ANON_KEY}`,
      },
    });
    if (!resp.ok) return {};
    const data = await resp.json();
    return data.scores || {};
  } catch (_) {
    return {};
  }
}

function formatKickoff(iso) {
  const d = new Date(iso);
  const dateStr = d.toLocaleDateString("en-US", { weekday: "short", month: "short", day: "numeric", timeZone: EASTERN_TZ });
  const timeStr = d.toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit", timeZone: EASTERN_TZ }) + " ET";
  return { dateStr, timeStr };
}

// Fallback for the lock-time notice below when an admin hasn't set an
// explicit week_pick_locks row: every game still locks individually at its
// own kickoff regardless, so the earliest one on the slate is the de facto
// "picks lock by" time worth telling people about.
function earliestKickoff(games) {
  const times = (games || []).map((g) => g.kickoff_time).filter(Boolean).sort();
  return times[0] || null;
}

// Same sheet as the admin's .xlsx slate export (full grid, thick red line
// between leagues), but as a one-page PDF anyone can download straight from
// the Picks tab. Mirrors the Python version of this in app.py
// (build_slate_pdf): same columns, same "Fit to 1 page" idea (one uniform
// shrink factor, never enlarged, so it's always a single page). Portrait
// Letter -- easier to read on a phone without rotating it than landscape,
// and with a full slate's worth of rows the taller portrait page actually
// needs LESS shrinking than landscape did, since landscape's height was
// the tighter constraint. Same 0.5" top/bottom margins, 0.75" left/right,
// centered horizontally, anchored to the top of the page -- not vertically
// centered. Any cell whose text is still too wide for its column at the
// page's shrink factor (e.g. a "ESPN, ABC, Disney+" multi-network
// broadcast) gets its own extra font shrink on top of that, and as a last
// resort an ellipsis, so text never spills into the next column.
async function buildSlatePdf(games, weekNumber) {
  const { jsPDF } = await import("https://cdn.jsdelivr.net/npm/jspdf@2.5.2/+esm");
  const doc = new jsPDF({ orientation: "portrait", unit: "pt", format: "letter" });

  const headers = ["#", "FAVORITE", "#", "UNDERDOG", "SPREAD", "KICKOFF (ET)", "TV"];
  const naturalColWidths = [20, 148, 20, 148, 40, 98, 92];
  const naturalTitleH = 22, naturalHeaderH = 18, naturalRowH = 15;
  const titleFont = 14, headerFont = 10, dataFont = 9;
  const CELL_PAD = 3, MIN_FONT = 4;

  const sorted = [...games].sort(gameSortKey);
  const n = sorted.length;

  const pageW = doc.internal.pageSize.getWidth();
  const pageH = doc.internal.pageSize.getHeight();
  const marginTop = 0.5 * 72, marginLeft = 0.75 * 72, marginRight = 0.75 * 72;
  const printableW = pageW - marginLeft - marginRight;
  const printableH = pageH - marginTop - 0.5 * 72;

  const naturalW = naturalColWidths.reduce((a, b) => a + b, 0);
  const naturalH = naturalTitleH + naturalHeaderH + n * naturalRowH;
  const scale = Math.min(printableW / naturalW, printableH / Math.max(naturalH, 1), 1);

  const colWidths = naturalColWidths.map((w) => w * scale);
  const titleH = naturalTitleH * scale;
  const headerH = naturalHeaderH * scale;
  const rowH = naturalRowH * scale;
  const tableW = colWidths.reduce((a, b) => a + b, 0);
  const tableH = titleH + headerH + n * rowH;

  const x0 = marginLeft + (printableW - tableW) / 2;
  const yTop = marginTop; // top-anchored -- jsPDF's origin is top-left, unlike reportlab's bottom-left

  function colX(idx) {
    return x0 + colWidths.slice(0, idx).reduce((a, b) => a + b, 0);
  }

  // Shrinks a cell's font (down to MIN_FONT) so its text fits the column's
  // width, and truncates with an ellipsis in the rare case it still
  // doesn't fit even at MIN_FONT -- never lets text spill into the next
  // column.
  function fitCellContent(text, colIdx, bold, desiredSize) {
    const maxWidth = Math.max(colWidths[colIdx] - CELL_PAD * 2, 1);
    doc.setFont("helvetica", bold ? "bold" : "normal");
    let size = Math.max(desiredSize, 0.5);
    doc.setFontSize(size);
    let str = String(text);
    let w = doc.getTextWidth(str);
    if (w > maxWidth && w > 0) {
      size = Math.max(size * (maxWidth / w), MIN_FONT);
      doc.setFontSize(size);
      w = doc.getTextWidth(str);
    }
    // TRUNCATE_EPS: the proportional shrink above is meant to land exactly
    // at maxWidth, but float rounding in the shrink math/font metrics can
    // leave w a hair (~1e-14pt) over -- without this tolerance that noise
    // was enough to trip the ellipsis fallback on text that actually fits.
    const TRUNCATE_EPS = 0.1;
    if (w > maxWidth + TRUNCATE_EPS) {
      while (str.length > 1 && doc.getTextWidth(str + "…") > maxWidth + TRUNCATE_EPS) {
        str = str.slice(0, -1);
      }
      str = str + "…";
    }
    return { size, str };
  }

  function drawCellText(text, colIdx, rowTop, rowHeight, bold, fontSize, rgb) {
    const { size, str } = fitCellContent(text, colIdx, bold, fontSize);
    doc.setTextColor(...(rgb || [0, 0, 0]));
    const cx = colX(colIdx) + colWidths[colIdx] / 2;
    const cy = rowTop + rowHeight / 2 + size * 0.35;
    doc.text(str, cx, cy, { align: "center" });
  }

  // --- 1. Fills first (header/stripes), so the grid lines below draw on top ---
  doc.setFillColor(0x1f, 0x4e, 0x78);
  doc.rect(x0, yTop + titleH, tableW, headerH, "F");

  let rowTop = yTop + titleH + headerH;
  for (let i = 0; i < n; i++) {
    if (i % 2 === 1) {
      doc.setFillColor(0xf2, 0xf2, 0xf2);
      doc.rect(x0, rowTop, tableW, rowH, "F");
    }
    rowTop += rowH;
  }

  // --- 2. Text ---
  doc.setFont("helvetica", "bold");
  doc.setFontSize(Math.max(titleFont * scale, 0.5));
  doc.setTextColor(0, 0, 0);
  doc.text(`Week ${weekNumber}`, x0 + tableW / 2, yTop + titleH / 2 + titleFont * scale * 0.35, { align: "center" });

  const headerTop = yTop + titleH;
  headers.forEach((h, i) => drawCellText(h, i, headerTop, headerH, true, headerFont * scale, [255, 255, 255]));

  rowTop = headerTop + headerH;
  for (let i = 0; i < n; i++) {
    const g = sorted[i];
    const favNum = 2 * (i + 1) - 1;
    const undNum = 2 * (i + 1);
    let favT = g.favorite_team || "";
    let undT = g.underdog_team || "";
    favT = g.favorite_team_home ? `${favT} (Home)` : favT;
    undT = g.underdog_team_home ? `${undT} (Home)` : undT;
    const spreadParts = (g.spread_value || "").split(" ");
    const spreadNumber = spreadParts[spreadParts.length - 1];

    let kickoffDisplay = g.kickoff_time || "";
    const d = new Date(kickoffDisplay);
    if (!isNaN(d)) {
      const weekday = d.toLocaleDateString("en-US", { weekday: "short", timeZone: EASTERN_TZ });
      const md = d.toLocaleDateString("en-US", { month: "numeric", day: "numeric", timeZone: EASTERN_TZ });
      const time = d.toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit", timeZone: EASTERN_TZ });
      kickoffDisplay = `${weekday} ${md} ${time} ET`;
    }

    const tv = g.tv_network || "";
    const values = [favNum, favT, undNum, undT, spreadNumber, kickoffDisplay, tv];
    values.forEach((val, colIdx) => {
      const bold = colIdx === 0 || colIdx === 2;
      drawCellText(val, colIdx, rowTop, rowH, bold, dataFont * scale);
    });
    rowTop += rowH;
  }

  // --- 3. Grid: starts at the header row, not the title row above it --
  // no border around the empty title-row cells, just the floating
  // "Week N" text. Verticals span header+data rows only; horizontals thin
  // except a thick red line right where one league's games end and the
  // other's begin ---
  doc.setLineWidth(0.4);
  doc.setDrawColor(0, 0, 0);
  for (let i = 0; i <= headers.length; i++) {
    const x = i < headers.length ? colX(i) : x0 + tableW;
    doc.line(x, headerTop, x, headerTop + (tableH - titleH));
  }

  const boundaries = [headerTop];
  let y = headerTop + headerH;
  boundaries.push(y);
  for (let i = 0; i < n; i++) {
    y += rowH;
    boundaries.push(y);
  }

  boundaries.forEach((by, idx) => {
    // boundaries[0]=top of header, [1]=header/row1, then one per data-row
    // bottom edge -- a league change shows up right after that row, i.e.
    // boundaries[2 + i].
    const dataRowI = idx - 2;
    const isLeagueBoundary = dataRowI >= 0 && dataRowI < n - 1 && sorted[dataRowI].league !== sorted[dataRowI + 1].league;
    if (isLeagueBoundary) {
      doc.setLineWidth(2.2);
      doc.setDrawColor(255, 0, 0);
    } else {
      doc.setLineWidth(0.4);
      doc.setDrawColor(0, 0, 0);
    }
    doc.line(x0, by, x0 + tableW, by);
  });

  return doc;
}

export function renderPicks(el, { supabase, user, username, isAdmin, currentSeason }) {
  const seasonId = currentSeason?.id ?? null;
  function withSeason(query) {
    return seasonId ? query.eq("season_id", seasonId) : query;
  }
  // How many picks are required this week: a fixed number (today's
  // behavior, and still the default), or every game on the slate -- e.g.
  // for a playoff season where every game gets picked. Driven by the
  // current season's pick_count_mode/pick_count_exact (see season-setup
  // options). A function, not a cached value, so it stays correct as
  // s.games changes across week switches.
  function requiredPickCount() {
    const mode = currentSeason?.pick_count_mode ?? "exact";
    return mode === "all" ? s.games.length : (currentSeason?.pick_count_exact ?? 7);
  }
  const s = {
    loading: true,
    error: "",
    weeks: [],
    week: getSharedWeek(),
    games: [],
    scores: {},
    existingPicks: [],
    selected: {}, // game_id -> team name
    pickResults: {}, // game_id -> "win" | "loss" | null (graded result of that pick, once the admin grades it)
    weekPicksByUsername: {}, // everyone's picks this week, grouped by username -- powers the view-scope selector below
    viewScope: "all", // "all" | "mine" | a specific other player's username
    searchQuery: "", // team name or conference typed into the search box, "" when empty
    searchExpanded: false, // whether the search box UI is expanded (typing) or collapsed (icon only)
    weekLock: null, // the week_pick_locks row for s.week, or null if no lock is set
    myExceptions: [], // my pick_lock_exceptions rows for s.week, newest first
    autoRefresh: false,
    numberInput: "",
    numberError: "",
    preview: null, // {rows, resolved}
    resubmit: null, // {existingMap, newPicks}
    recap: null, // rows
    recapPending: false, // true if the open recap is a pending (post-lock) submission, not a final one
    tiebreakerGame: null, // {id, display_text, week_number}, once a tiebreaker game is set for this season
    myTiebreakerGuess: null, // number | null -- my existing guess, if I've already submitted one
    tiebreakerGuessInput: "",
    tiebreakerSaving: false,
    // Playoff Bracket leagues only (currentSeason.league_format ===
    // "playoff_bracket"): "week" (today's view, unchanged) or "bracket"
    // (the Full Bracket tab). Every other league never reads this.
    bracketView: "week",
    // Every game in the season, not just s.week's -- the bracket diagram
    // needs to show every round at once (synced rounds for real, future
    // rounds as TBD placeholders), not just whichever week is selected.
    allSeasonGames: [],
  };

  let autoTimer = null;
  let searchDebounceTimer = null; // see the #team-search "input" listener below

  function draw() {
    if (s.loading) {
      el.innerHTML = `<div class="centered"><div class="loading-spinner"></div></div>`;
      return;
    }
    if (s.error) {
      el.innerHTML = `<div class="error-msg">${escapeHtml(s.error)}</div>`;
      return;
    }
    if (!s.weeks.length) {
      el.innerHTML = `<div class="card">No games have been loaded yet. Check back once the games are set up.</div>`;
      return;
    }

    const count = Object.keys(s.selected).length;
    const pct = Math.min((count / requiredPickCount()) * 100, 100);
    const numbersMap = computeGameNumbers(s.games);

    // \u{1F512} ADMIN PICK LOCK -- mirrors app.py: an admin can freeze all pick
    // submissions/changes for a week starting at a specific time (Admin tab),
    // independent of each game's own kickoff-time lock further below. A
    // player who's locked out can request an exception; once an admin
    // approves it, that player can submit/change picks same as if it weren't
    // locked. isWeekLocked/isEffectivelyLocked below are the source of truth
    // (also used by onLockIn and the resubmit modal); these locals just
    // mirror them for rendering.
    const weekLocked = isWeekLocked();
    const latestException = s.myExceptions[0] || null;
    const hasApprovedException = !!(latestException && latestException.status === "approved");
    const effectivelyLocked = weekLocked && !hasApprovedException;

    // Which games to actually show below: the full slate, just the games
    // you've picked, or -- read-only, and only once a game has kicked off,
    // so nobody can scout a still-editable pick -- another player's picks.
    // otherPlayersSubmitted can only ever list players who've submitted at
    // least one pick this week, so there's no way to pick someone with
    // nothing submitted yet.
    const otherPlayersSubmitted = Object.keys(s.weekPicksByUsername).filter((u) => u !== username).sort();
    let visibleGames = s.games;
    let viewingOtherPlayer = null;
    let otherPicksByGame = {};
    let scopeEmptyMessage = "";
    if (s.viewScope === "mine") {
      const myGameIds = new Set(s.existingPicks.map((p) => p.game_id));
      visibleGames = s.games.filter((g) => myGameIds.has(g.game_id));
      if (!visibleGames.length) scopeEmptyMessage = "You haven't made any picks yet for this week.";
    } else if (s.viewScope !== "all") {
      viewingOtherPlayer = s.viewScope;
      const otherPicks = s.weekPicksByUsername[viewingOtherPlayer] || [];
      otherPicksByGame = Object.fromEntries(otherPicks.map((p) => [p.game_id, p]));
      visibleGames = s.games.filter((g) => g.game_id in otherPicksByGame);
      if (!visibleGames.length) scopeEmptyMessage = `${viewingOtherPlayer} hasn't picked any games yet for this week.`;
    }

    // Team-name or conference search, layered on top of the view-scope
    // filter above -- e.g. viewing "All games" and searching "SEC" shows
    // every SEC game on the slate; viewing "My picks" and searching "SEC"
    // shows just the SEC games you picked.
    const searchQuery = s.searchQuery.trim();
    let searchEmptyMessage = "";
    if (searchQuery && visibleGames.length) {
      visibleGames = visibleGames.filter((g) => teamMatchesQuery(g.favorite_team, g.underdog_team, searchQuery, g.favorite_conference, g.underdog_conference));
      if (!visibleGames.length) {
        searchEmptyMessage = `No games match "${searchQuery}". Check the spelling, or clear the search to see everyone.`;
      }
    }

    const grouped = {};
    for (const g of [...visibleGames].sort(gameSortKey)) {
      const { dateStr } = formatKickoff(g.kickoff_time);
      (grouped[dateStr] ||= []).push(g);
    }

    // \u{1F3AF} SEASON TIEBREAKER -- only renders once an admin has set a
    // tiebreaker game for this season (Admin page, Picks tab, "Tiebreaker
    // Game" section). Not a blocking dialog -- a player can submit or
    // change their guess any time before the deadline, same spirit as
    // picks themselves. Mirrors app.py's matching card.
    function tiebreakerCardHtml() {
      if (!s.tiebreakerGame) return "";
      const deadline = currentSeason?.tiebreaker_guess_deadline;
      const deadlineDt = deadline ? new Date(deadline) : null;
      const closed = deadlineDt ? Date.now() >= deadlineDt.getTime() : false;
      const deadlineEst = deadlineDt ? deadlineDt.toLocaleString("en-US", {
        timeZone: "America/New_York", weekday: "short", month: "numeric", day: "numeric",
        hour: "numeric", minute: "2-digit", hour12: true,
      }) : null;
      const guessBody = closed
        ? (s.myTiebreakerGuess != null
            ? `<div class="hint">Your guess: <b>${s.myTiebreakerGuess}</b></div>`
            : `<div class="hint">You didn't submit a guess.</div>`)
        : `
          <div class="field">
            <label>Your guess (combined final score):</label>
            <input type="number" id="tiebreaker-guess-input" min="0" step="1" value="${escapeHtml(s.tiebreakerGuessInput)}">
          </div>
          <button class="btn btn-primary" id="submit-tiebreaker-guess-btn" ${s.tiebreakerSaving ? "disabled" : ""}>${s.tiebreakerSaving ? "Saving..." : "Submit Guess"}</button>
        `;
      return `
        <div class="card" style="margin-bottom:12px;">
          <div style="font-weight:600;">\u{1F3AF} Season Tiebreaker</div>
          <div class="hint">Week ${s.tiebreakerGame.week_number}: ${escapeHtml(s.tiebreakerGame.display_text)} -- guess the combined final score (both teams' points added together).</div>
          ${deadlineEst ? `<div class="hint">${closed ? "\u{1F512} Guesses closed as of" : "⏳ Guesses close"} ${escapeHtml(deadlineEst)} ET.</div>` : ""}
          ${guessBody}
        </div>
      `;
    }

    function weekLockBannerHtml() {
      if (!weekLocked) {
        // Not locked yet -- tell people when picks WILL lock, so nobody's
        // caught off guard: the admin's lock time if one's been set for
        // this week, otherwise the week's earliest kickoff (since every
        // game locks individually at its own kickoff regardless of whether
        // an admin lock exists).
        const adminLockAt = s.weekLock?.lock_at || null;
        const upcomingAt = adminLockAt || earliestKickoff(s.games);
        if (!upcomingAt) return "";
        const upcomingEst = new Date(upcomingAt).toLocaleString("en-US", {
          timeZone: "America/New_York", weekday: "short", month: "numeric", day: "numeric",
          hour: "numeric", minute: "2-digit", hour12: true,
        });
        return adminLockAt
          ? `<div class="card" style="border-left:4px solid #4b9bff; margin-bottom:12px;">
              \u{1F512} Picks for Week ${s.week} lock <b>${escapeHtml(upcomingEst)} ET</b> -- get your picks in before then.
            </div>`
          : `<div class="card" style="border-left:4px solid #4b9bff; margin-bottom:12px;">
              \u{1F512} Earliest kickoff this week: <b>${escapeHtml(upcomingEst)} ET</b> -- each game's picks lock once it starts.
            </div>`;
      }
      const lockAtEst = new Date(s.weekLock.lock_at).toLocaleString("en-US", {
        timeZone: "America/New_York", weekday: "short", month: "numeric", day: "numeric",
        hour: "numeric", minute: "2-digit", hour12: true,
      });
      if (hasApprovedException) {
        return `<div class="card" style="border-left:4px solid #2e7d32; margin-bottom:12px;">
          \u{1F513} Picks for Week ${s.week} locked as of ${escapeHtml(lockAtEst)} ET -- but an admin approved an exception for you, so you can still submit or change picks.
        </div>`;
      }
      // Doesn't block submitting below -- picking games and hitting "Lock In
      // Weekly Picks" still works, it just saves as pending (see
      // queuePendingPicks) instead of writing straight to the real picks
      // table until an admin approves it. No separate "request an
      // exception" step needed.
      if (latestException && latestException.status === "pending") {
        return `<div class="card" style="border-left:4px solid #e9a825; margin-bottom:12px;">
          \u23F3 Picks for Week ${s.week} locked as of ${escapeHtml(lockAtEst)} ET. Your picks are saved and waiting on an admin to approve them -- pick again and submit below any time to update what's pending.
        </div>`;
      }
      let extra = "";
      if (latestException && latestException.status === "denied") {
        extra = latestException.denial_reason
          ? `<div class="hint" style="margin-top:8px;">Your last submission was denied -- admin note: ${escapeHtml(latestException.denial_reason)}</div>`
          : `<div class="hint" style="margin-top:8px;">Your last submission was denied.</div>`;
      }
      return `<div class="card" style="border-left:4px solid #c62828; margin-bottom:12px;">
        \u{1F512} Picks for Week ${s.week} locked as of ${escapeHtml(lockAtEst)} ET. You can still pick and submit below -- it'll be saved as pending until an admin approves it.
        ${extra}
      </div>`;
    }

    const isBracketLeague = currentSeason?.league_format === "playoff_bracket";

    el.innerHTML = `
      ${isBracketLeague ? `
      <div class="tabs">
        <button class="view-tab-btn ${s.bracketView === "week" ? "active" : ""}" data-view="week">\u{1F4C5} By Week</button>
        <button class="view-tab-btn ${s.bracketView === "bracket" ? "active" : ""}" data-view="bracket">\u{1F3C6} Full Bracket</button>
      </div>
      ` : ""}
      <div id="view-week" style="${isBracketLeague && s.bracketView === "bracket" ? "display:none;" : ""}">
      <div class="week-select-row">
        <label class="hint" style="white-space:nowrap;">Week:</label>
        <select id="week-select">
          ${s.weeks.map((w) => `<option value="${w}" ${w === s.week ? "selected" : ""}>${w}</option>`).join("")}
        </select>
        <button class="btn btn-secondary" id="pdf-download-btn" style="flex:0 0 auto; width:auto; padding:10px 12px;" title="Download this week's slate as a PDF">⬇️ PDF</button>
      </div>

      ${weekLockBannerHtml()}

      ${tiebreakerCardHtml()}

      <div class="sticky-bar">
        <div style="text-align:center; font-weight:600;">
          \u{1F3C8} ${count} of ${requiredPickCount()} games selected
          <div class="progress-track"><div class="progress-fill" style="width:${pct}%;"></div></div>
        </div>
        <div class="btn-row" style="margin-top:8px;">
          <button class="btn btn-primary" id="lock-btn">Lock In Weekly Picks</button>
          <button class="btn btn-secondary" id="refresh-btn" style="flex:0 0 auto; width:auto; padding:11px 14px;">\u{1F504}</button>
        </div>
        <div class="hint" style="text-align:center; margin-top:4px; font-size:0.78rem;">You don't have to pick all ${requiredPickCount()} at once -- lock in as many as you're sure about now, and come back for the rest later.</div>
        <label class="hint" style="display:flex; align-items:center; gap:6px; margin-top:6px; justify-content:center;">
          <input type="checkbox" id="auto-refresh-toggle" ${s.autoRefresh ? "checked" : ""}> Auto-refresh scores every 60s
        </label>
      </div>

      <details style="margin: 10px 0;">
        <summary class="hint" style="cursor:pointer;">\u{1F522} Enter your picks by number instead</summary>
        <div class="card" style="margin-top:8px;">
          <div class="field">
            <label>Your picks, comma-separated -- 1 to ${requiredPickCount()} of them (e.g. 1,5,9,12,23,78,100)</label>
            <input type="text" id="number-input" value="${escapeHtml(s.numberInput)}" placeholder="1,5,9,12,23,78,100">
          </div>
          ${s.numberError ? `<div class="error-msg">${escapeHtml(s.numberError)}</div>` : ""}
          <button class="btn btn-secondary" id="preview-numbers-btn">Preview My Picks</button>
        </div>
      </details>

      <div class="view-row" id="view-row">
        <div class="labels-row">
          <span class="col-label">\u{1F50E} Search</span>
          <span class="col-label">\u{1F440} Viewing:</span>
        </div>
        <div class="controls-row">
          <div class="search-pill ${s.searchExpanded ? "expanded" : ""}" id="search-pill">
            <input type="text" id="team-search" aria-label="Search teams or conferences" placeholder="e.g. Georgia or SEC" autocomplete="off" value="${escapeHtml(s.searchQuery)}">
            <button class="clear-btn" id="clear-search" aria-label="Close search">&times;</button>
          </div>
          <div class="viewing-half">
            <select id="view-scope-select">
              <option value="all" ${s.viewScope === "all" ? "selected" : ""}>All games</option>
              <option value="mine" ${s.viewScope === "mine" ? "selected" : ""}>My picks</option>
              ${otherPlayersSubmitted.map((p) => `<option value="${escapeHtml(p)}" ${s.viewScope === p ? "selected" : ""}>${escapeHtml(p)}'s picks</option>`).join("")}
            </select>
          </div>
        </div>
      </div>
      ${searchQuery ? `<div class="match-count">${visibleGames.length === 1 ? "1 game matches" : `${visibleGames.length} games match`} "${escapeHtml(searchQuery)}"</div>` : ""}
      ${viewingOtherPlayer ? `<div class="hint" style="margin-bottom:10px;">\u{1F464} Showing ${escapeHtml(viewingOtherPlayer)}'s picks -- revealed only for games that have already kicked off.</div>` : ""}

      ${(scopeEmptyMessage || searchEmptyMessage) ? `<div class="card">${escapeHtml(scopeEmptyMessage || searchEmptyMessage)}</div>` : Object.entries(grouped).map(([dateStr, dayGames]) => `
        <div class="day-group">
          <h3>\u{1F4C5} ${dateStr}</h3>
          ${dayGames.map((g) => gameRowHtml(g, s, numbersMap, viewingOtherPlayer, otherPicksByGame)).join("")}
        </div>
      `).join("")}

      <div class="hint" style="margin-top:14px;">Total games selected: <b>${count} / ${requiredPickCount()}</b></div>
      </div><!-- /view-week -->
      ${isBracketLeague ? `<div id="view-bracket" style="${s.bracketView === "bracket" ? "" : "display:none;"}">${bracketDiagramHtml()}</div>` : ""}
    `;

    el.querySelectorAll(".view-tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        s.bracketView = btn.dataset.view;
        draw();
      });
    });
    el.querySelector("#week-select").addEventListener("change", (e) => {
      s.week = Number(e.target.value);
      setSharedWeek(s.week);
      loadWeek();
    });
    el.querySelector("#pdf-download-btn")?.addEventListener("click", onDownloadPdf);
    el.querySelector("#refresh-btn").addEventListener("click", () => loadScoresOnly());
    el.querySelector("#lock-btn").addEventListener("click", onLockIn);
    el.querySelector("#tiebreaker-guess-input")?.addEventListener("input", (e) => { s.tiebreakerGuessInput = e.target.value; });
    el.querySelector("#submit-tiebreaker-guess-btn")?.addEventListener("click", onSubmitTiebreakerGuess);
    el.querySelector("#auto-refresh-toggle").addEventListener("change", (e) => {
      s.autoRefresh = e.target.checked;
      setupAutoRefresh();
    });
    // Bracket view's own copy of the sticky-bar (see bracketStickyBarHtml) --
    // only present in the DOM for a playoff_bracket league, hence the "?.".
    el.querySelector("#bracket-lock-btn")?.addEventListener("click", onLockIn);
    el.querySelector("#bracket-refresh-btn")?.addEventListener("click", () => loadScoresOnly());
    el.querySelector("#bracket-auto-refresh-toggle")?.addEventListener("change", (e) => {
      s.autoRefresh = e.target.checked;
      setupAutoRefresh();
    });
    el.querySelector("#view-scope-select").addEventListener("change", (e) => {
      s.viewScope = e.target.value;
      draw();
    });
    function expandSearch() {
      s.searchExpanded = true;
      draw();
      el.querySelector("#team-search")?.focus();
    }
    function collapseSearch() {
      s.searchExpanded = false;
      s.searchQuery = "";
      draw();
    }
    el.querySelector("#search-pill").addEventListener("click", () => {
      if (!s.searchExpanded) expandSearch();
    });
    el.querySelector("#clear-search").addEventListener("click", (e) => {
      e.stopPropagation();
      collapseSearch();
    });
    el.querySelector("#team-search").addEventListener("input", (e) => {
      // draw() rebuilds this whole tab's innerHTML from scratch (every game
      // card, not just the filtered list), so redrawing on every keystroke
      // got noticeably janky on a full slate -- debounce it instead: update
      // the filter state immediately (so a fast typist's last keystroke always
      // wins) but only actually redraw once they pause for 150ms.
      const cursorPos = e.target.selectionStart;
      s.searchQuery = e.target.value;
      clearTimeout(searchDebounceTimer);
      searchDebounceTimer = setTimeout(() => {
        draw();
        const input = el.querySelector("#team-search");
        if (input) {
          input.focus();
          input.setSelectionRange(cursorPos, cursorPos);
        }
      }, 150);
    });
    el.querySelector("#team-search").addEventListener("keydown", (e) => {
      if (e.key === "Escape") collapseSearch();
    });
    el.querySelector("#number-input").addEventListener("input", (e) => { s.numberInput = e.target.value; });
    el.querySelector("#preview-numbers-btn").addEventListener("click", onPreviewNumbers);

    // Tapping the matchup/score header of a game card (NOT the pick
    // buttons below it, which have their own click handling further down)
    // opens the ESPN-gamecast-style detail popup for that one game.
    el.querySelectorAll("[data-open-gamecard]").forEach((headerEl) => {
      headerEl.addEventListener("click", () => {
        const gid = headerEl.dataset.openGamecard;
        // Falls back to allSeasonGames for a bracket-originated tap on a
        // game outside the currently-selected week -- s.games only holds
        // that one week's slate, while allSeasonGames spans the whole
        // season (populated for playoff_bracket leagues only).
        const g = s.games.find((game) => game.game_id === gid) || s.allSeasonGames.find((game) => game.game_id === gid);
        if (g) openGameDetailModal(g, s.scores[gid]);
      });
    });

    el.querySelectorAll("[data-pick-game]").forEach((input) => {
      // "click" (not "change") on purpose -- clicking an already-checked
      // radio never fires "change" (its checked state doesn't move), so
      // there was no way to back out of a game once picked short of
      // immediately choosing the other team in it. Treat a click on the
      // currently-selected option as "clear this pick" instead.
      input.addEventListener("click", (e) => {
        const gid = e.target.dataset.pickGame;
        const team = e.target.value;
        if (s.selected[gid] === team) {
          delete s.selected[gid];
          draw();
          return;
        }
        if (count >= requiredPickCount() && !(gid in s.selected)) {
          e.preventDefault();
          return; // capped client-side too
        }
        s.selected[gid] = team;
        draw();
      });
    });

    // Guard against duplicate modals: a background auto-refresh redraw
    // (or any other draw() call) while a modal is already open must not
    // stack a second copy on top of it.
    const modalAlreadyOpen = !!document.querySelector(".modal-backdrop");
    if (s.preview && !modalAlreadyOpen) drawPreviewModal();
    if (s.confirmSubmit && !modalAlreadyOpen) drawConfirmSubmitModal();
    if (s.resubmit && !modalAlreadyOpen) drawResubmitModal();
    if (s.recap && !modalAlreadyOpen) drawRecapModal();
  }

  function lockedPickHtml(selectedTeam, result) {
    if (!selectedTeam) return `<div class="pick-locked">\u{1F512} Locked -- no pick made</div>`;
    let resultBadge = "";
    if (result === "win") resultBadge = ` <span class="pick-result win">\u2705 Win</span>`;
    else if (result === "loss") resultBadge = ` <span class="pick-result loss">\u274C Loss</span>`;
    return `<div class="pick-locked has-pick">\u{1F512} You picked <b>${escapeHtml(selectedTeam)}</b>${resultBadge}</div>`;
  }

  function otherPlayerPickHtml(g, viewingOtherPlayer, otherPicksByGame, isLocked) {
    // Read-only, and only for games that have actually kicked off -- never
    // reveal another player's still-editable pick, only what they had
    // locked in once it's too late to change anyway.
    if (!isLocked) {
      return `<div class="pick-locked">\u{1F512} Locks at kickoff -- check back after this game starts.</div>`;
    }
    const otherPick = otherPicksByGame[g.game_id];
    const otherTeam = otherPick && otherPick.selected_team;
    if (!otherTeam) return `<div class="pick-locked">No pick found for this game.</div>`;
    let resultBadge = "";
    if (otherPick.result === "win") resultBadge = ` <span class="pick-result win">\u2705 Win</span>`;
    else if (otherPick.result === "loss") resultBadge = ` <span class="pick-result loss">\u274C Loss</span>`;
    return `<div class="pick-locked has-pick">\u{1F464} ${escapeHtml(viewingOtherPlayer)} picked <b>${escapeHtml(otherTeam)}</b>${resultBadge}</div>`;
  }

  // Wraps the part of `name` that matches the active search query in
  // <mark>, so a team/conference search visibly highlights what matched
  // (nothing to highlight for a conference match -- the query itself
  // isn't literally in the team name).
  function highlightTeamName(name, query) {
    if (!query) return escapeHtml(name);
    const idx = name.toLowerCase().indexOf(query.toLowerCase());
    if (idx === -1) return escapeHtml(name);
    const before = name.slice(0, idx);
    const matchText = name.slice(idx, idx + query.length);
    const after = name.slice(idx + query.length);
    return `${escapeHtml(before)}<mark>${escapeHtml(matchText)}</mark>${escapeHtml(after)}`;
  }

  // 🏆 FULL BRACKET VIEW -- only reachable for a Playoff Bracket
  // league (currentSeason.league_format === "playoff_bracket"); draw()
  // only renders the toggle/tab markup that calls these when that's true.
  // CFB's 12-team shape is a fixed bracket (seeds don't reseed after a
  // round), so it gets the real connector-line diagram below. NFL reseeds
  // the Divisional round live based on which Wild Card winners survive --
  // not a fixed bracket position -- so a fixed-line diagram would show a
  // matchup that may never happen; NFL gets a simpler round-grouped list
  // instead (nflBracketFallbackHtml), no fabricated lines.
  function cfbBnodeInner(g) {
    const { dateStr, timeStr } = formatKickoff(g.kickoff_time);
    const favHome = !!g.favorite_team_home;
    const favTeam = g.favorite_team || "Favorite";
    const undTeam = g.underdog_team || "Underdog";
    // Home emoji goes BEFORE the name, not after -- .bteam truncates with
    // an ellipsis past 170px, and a trailing " \u{1F3E0}" on a long team
    // name (e.g. "Notre Dame Fighting Irish") was the first thing to get
    // cut off, silently dropping the only home/away indicator on screen.
    const teamsHtml = `
        <div class="bteam">${favHome ? "\u{1F3E0} " : ""}${escapeHtml(favTeam)}</div>
        <div class="bteam">${!favHome ? "\u{1F3E0} " : ""}${escapeHtml(undTeam)}</div>`;
    // Tapping this line opens the same ESPN-gamecast-style popup the By
    // Week view uses -- see the broadened [data-open-gamecard] handler in
    // draw(), which also checks allSeasonGames for a bracket game outside
    // the currently-selected week.
    const spreadHtml = `<div class="bspread game-card-clickable" data-open-gamecard="${escapeHtml(g.game_id)}" title="Tap to see game detail">${escapeHtml(g.spread_value || "")} \u00B7 ${escapeHtml(dateStr)} ${escapeHtml(timeStr)}</div>`;

    const isLocked = new Date() >= new Date(g.kickoff_time);
    if (isLocked) {
      return `${teamsHtml}${spreadHtml}${lockedPickHtml(s.selected[g.game_id], s.pickResults[g.game_id])}`;
    }

    // Picks are submitted as a batch tagged with the single currently-
    // selected week (see submitPicks -- every row goes in with
    // week_number: s.week), so a bracket game belonging to any OTHER week
    // can't safely be made pickable from here: it would get saved under
    // the wrong week_number. In practice this never actually restricts
    // anything -- the next round isn't synced in (and so isn't a real game
    // yet, shown as TBD) until this one has already kicked off (handled
    // above) -- but it's a real guard against a pick ending up mistagged.
    if (g.week_number !== s.week) {
      return `${teamsHtml}${spreadHtml}<div class="pick-locked">Switch to Week ${g.week_number} above to pick</div>`;
    }

    const selectedTeam = s.selected[g.game_id];
    const isEmpty = !selectedTeam;
    const capReached = Object.keys(s.selected).length >= requiredPickCount();
    const disable = capReached && isEmpty;
    // Distinct name/id ("bpick..." not "pick...") from the By Week view's
    // radios for this same game -- both views are always in the DOM at
    // once (just one hidden via display:none), and native radio groups are
    // scoped by `name` across the whole document regardless of
    // visibility, so sharing a name would silently un-check the other
    // view's selection. The shared data-pick-game/value attributes are
    // what the existing [data-pick-game] handler keys off of, so both
    // groups still write to the same s.selected[gameId] -- draw() rebuilds
    // both views from that same shared state on every change.
    // Labels get the same home-team house emoji teamsHtml used to show --
    // this is the only team-name display left in this branch now that the
    // redundant teamsHtml header is gone (see cfbBnodeInner's isLocked
    // branch above for why that header had to go), so it's what has to
    // carry the home/away indicator here. It's prefixed (see teamsHtml's
    // own comment above), and it's on the label text only, never the
    // radio's value -- that still has to stay the plain team name, since
    // it's what gets saved as the pick.
    const pickHtml = `
      <div class="pick-seg vertical">
        <div class="pick-seg-btn">
          <input type="radio" id="bpickfav_${g.game_id}" name="bpick_${g.game_id}" data-pick-game="${g.game_id}" value="${escapeHtml(favTeam)}"
            ${selectedTeam === favTeam ? "checked" : ""} ${disable && selectedTeam !== favTeam ? "disabled" : ""}>
          <label for="bpickfav_${g.game_id}">${favHome ? "\u{1F3E0} " : ""}${escapeHtml(favTeam)}</label>
        </div>
        <div class="pick-seg-btn">
          <input type="radio" id="bpickund_${g.game_id}" name="bpick_${g.game_id}" data-pick-game="${g.game_id}" value="${escapeHtml(undTeam)}"
            ${selectedTeam === undTeam ? "checked" : ""} ${disable && selectedTeam !== undTeam ? "disabled" : ""}>
          <label for="bpickund_${g.game_id}">${!favHome ? "\u{1F3E0} " : ""}${escapeHtml(undTeam)}</label>
        </div>
      </div>`;
    // No teamsHtml header here -- it would just repeat each team's name a
    // second time right above the pick buttons that already show them
    // (see teamsHtml/pickHtml above), and this box's fixed 64px height
    // doesn't have room for both: that's what let the two buttons below
    // get silently clipped off (one of the "both teams are not listed and
    // you can not pick" reports) once the team-name header lines stopped
    // being the thing that quietly absorbed the overflow.
    return `${spreadHtml}${pickHtml}`;
  }

  function cfbBracketHtml() {
    const byWeek = {};
    for (const g of s.allSeasonGames) (byWeek[g.week_number] ||= []).push(g);
    for (const wk in byWeek) byWeek[wk].sort(gameSortKey);
    const slot = (wk, idx) => (byWeek[wk] || [])[idx] || null;

    const r1tops = [13, 103, 193, 283];
    const r2tops = [13, 103, 193, 283];
    const r3tops = [58, 238];
    const r4top = 148;

    const r1 = r1tops.map((top, i) => {
      const g = slot(1, i);
      return g
        ? `<div class="bnode" style="left:0; top:${top}px;">${cfbBnodeInner(g)}</div>`
        : `<div class="bnode tbd" style="left:0; top:${top}px;">First Round<br>Game ${i + 1} -- TBD</div>`;
    }).join("");

    const r2 = r2tops.map((top, i) => {
      const g = slot(2, i);
      return g
        ? `<div class="bnode" style="left:210px; top:${top}px;">${cfbBnodeInner(g)}</div>`
        : `<div class="bnode tbd" style="left:210px; top:${top}px;">Winner, Game ${i + 1}<br>vs. bye seed -- TBD</div>`;
    }).join("");

    const r3 = r3tops.map((top, i) => {
      const g = slot(3, i);
      return g
        ? `<div class="bnode" style="left:420px; top:${top}px;">${cfbBnodeInner(g)}</div>`
        : `<div class="bnode tbd" style="left:420px; top:${top}px;">Semifinal ${i + 1} -- TBD</div>`;
    }).join("");

    const r4g = slot(4, 0);
    const r4 = r4g
      ? `<div class="bnode" style="left:630px; top:${r4top}px;">${cfbBnodeInner(r4g)}</div>`
      : `<div class="bnode tbd" style="left:630px; top:${r4top}px;">National<br>Championship -- TBD</div>`;

    return `
      <div class="card" style="margin-bottom:14px;">
        <div class="hint">Real games show up here as each round is synced in -- everything still dashed hasn't been decided yet. Scroll sideways to see the whole bracket.</div>
      </div>
      <div class="bracket-scroll">
        <div class="bracket-diagram" style="margin-top:30px;">
          <div class="bracket-round-label" style="left:0;">First Round</div>
          <div class="bracket-round-label" style="left:210px;">Quarterfinals</div>
          <div class="bracket-round-label" style="left:420px;">Semifinals</div>
          <div class="bracket-round-label" style="left:630px;">Championship</div>

          ${r1}

          <div class="bline-h" style="left:170px; width:40px; top:44px;"></div>
          <div class="bline-h" style="left:170px; width:40px; top:134px;"></div>
          <div class="bline-h" style="left:170px; width:40px; top:224px;"></div>
          <div class="bline-h" style="left:170px; width:40px; top:314px;"></div>

          ${r2}

          <div class="bline-h" style="left:380px; width:20px; top:44px;"></div>
          <div class="bline-h" style="left:380px; width:20px; top:134px;"></div>
          <div class="bline-v" style="left:399px; top:45px; height:90px;"></div>
          <div class="bline-h" style="left:400px; width:20px; top:89px;"></div>

          <div class="bline-h" style="left:380px; width:20px; top:224px;"></div>
          <div class="bline-h" style="left:380px; width:20px; top:314px;"></div>
          <div class="bline-v" style="left:399px; top:225px; height:90px;"></div>
          <div class="bline-h" style="left:400px; width:20px; top:269px;"></div>

          ${r3}

          <div class="bline-h" style="left:590px; width:20px; top:89px;"></div>
          <div class="bline-h" style="left:590px; width:20px; top:269px;"></div>
          <div class="bline-v" style="left:609px; top:90px; height:180px;"></div>
          <div class="bline-h" style="left:610px; width:20px; top:179px;"></div>

          ${r4}
        </div>
      </div>
    `;
  }

  function nflBracketFallbackHtml() {
    const labels = { 1: "Wild Card", 2: "Divisional Round", 3: "Conference Championships", 4: "Super Bowl" };
    const slotCounts = { 1: 6, 2: 4, 3: 2, 4: 1 };
    const byWeek = {};
    for (const g of s.allSeasonGames) (byWeek[g.week_number] ||= []).push(g);
    for (const wk in byWeek) byWeek[wk].sort(gameSortKey);

    function gameCardHtml(g) {
      const { dateStr, timeStr } = formatKickoff(g.kickoff_time);
      const favHome = !!g.favorite_team_home;
      const favTeam = g.favorite_team || "Favorite";
      const undTeam = g.underdog_team || "Underdog";
      const isLocked = new Date() >= new Date(g.kickoff_time);
      const selectedTeam = s.selected[g.game_id];
      const isEmpty = !selectedTeam;
      const capReached = Object.keys(s.selected).length >= requiredPickCount();
      const disable = capReached && isEmpty;

      let pickHtml;
      if (isLocked) {
        pickHtml = lockedPickHtml(selectedTeam, s.pickResults[g.game_id]);
      } else if (g.week_number !== s.week) {
        // See the matching comment in cfbBnodeInner -- keeps a pick from
        // ever being submitted tagged with the wrong week_number.
        pickHtml = `<div class="pick-locked">Switch to Week ${g.week_number} above to pick</div>`;
      } else {
        pickHtml = `
          <div class="pick-seg">
            <div class="pick-seg-btn">
              <input type="radio" id="bpickfav_${g.game_id}" name="bpick_${g.game_id}" data-pick-game="${g.game_id}" value="${escapeHtml(favTeam)}"
                ${selectedTeam === favTeam ? "checked" : ""} ${disable && selectedTeam !== favTeam ? "disabled" : ""}>
              <label for="bpickfav_${g.game_id}">${escapeHtml(favTeam)}</label>
            </div>
            <div class="pick-seg-btn">
              <input type="radio" id="bpickund_${g.game_id}" name="bpick_${g.game_id}" data-pick-game="${g.game_id}" value="${escapeHtml(undTeam)}"
                ${selectedTeam === undTeam ? "checked" : ""} ${disable && selectedTeam !== undTeam ? "disabled" : ""}>
              <label for="bpickund_${g.game_id}">${escapeHtml(undTeam)}</label>
            </div>
          </div>`;
      }

      return `
        <div class="card" style="margin-bottom:7px;">
          <div class="game-card-clickable" data-open-gamecard="${escapeHtml(g.game_id)}" title="Tap to see game detail" style="font-weight:600;">${escapeHtml(favTeam)}${favHome ? " \u{1F3E0}" : ""} vs ${escapeHtml(undTeam)}${!favHome ? " \u{1F3E0}" : ""}</div>
          <div class="hint" style="margin-bottom:8px;">${escapeHtml(g.spread_value || "")} \u00B7 ${escapeHtml(dateStr)} ${escapeHtml(timeStr)}</div>
          ${pickHtml}
        </div>`;
    }

    const rounds = [1, 2, 3, 4].map((rd) => {
      const games = byWeek[rd] || [];
      const rows = games.length
        ? games.map(gameCardHtml).join("")
        : Array.from({ length: slotCounts[rd] }).map(() => `<div class="bracket-tbd-card">TBD</div>`).join("");
      return `<div class="round-group-label">${labels[rd]}</div>${rows}`;
    }).join("");

    return `
      <div class="card" style="margin-bottom:14px;">
        <div class="hint">NFL re-seeds after every round based on results, not locked bracket slots like CFB's -- so this shows each round's real games once synced, grouped by round, instead of fixed connector lines that could show the wrong matchup.</div>
      </div>
      ${rounds}
    `;
  }

  // Distinct ids from the By Week view's sticky-bar (#lock-btn/#refresh-btn/
  // #auto-refresh-toggle) -- #view-week and #view-bracket are both always
  // in the DOM at once (just one display:none), and the By Week listeners
  // below use el.querySelector (first-match-only), so a duplicate id here
  // would leave this copy's buttons silently inert.
  function bracketStickyBarHtml() {
    const count = Object.keys(s.selected).length;
    const pct = Math.min((count / requiredPickCount()) * 100, 100);
    return `
      <div class="sticky-bar" style="position:static; margin-top:16px;">
        <div style="text-align:center; font-weight:600;">
          \u{1F3C8} ${count} of ${requiredPickCount()} games selected
          <div class="progress-track"><div class="progress-fill" style="width:${pct}%;"></div></div>
        </div>
        <div class="btn-row" style="margin-top:8px;">
          <button class="btn btn-primary" id="bracket-lock-btn">Lock In Weekly Picks</button>
          <button class="btn btn-secondary" id="bracket-refresh-btn" style="flex:0 0 auto; width:auto; padding:11px 14px;">\u{1F504}</button>
        </div>
        <div class="hint" style="text-align:center; margin-top:4px; font-size:0.78rem;">You don't have to pick all ${requiredPickCount()} at once -- lock in as many as you're sure about now, and come back for the rest later.</div>
        <label class="hint" style="display:flex; align-items:center; gap:6px; margin-top:6px; justify-content:center;">
          <input type="checkbox" id="bracket-auto-refresh-toggle" ${s.autoRefresh ? "checked" : ""}> Auto-refresh scores every 60s
        </label>
      </div>`;
  }

  function bracketDiagramHtml() {
    const sport = (currentSeason?.sync_leagues && currentSeason.sync_leagues[0]) || "CFB";
    const body = sport === "NFL" ? nflBracketFallbackHtml() : cfbBracketHtml();
    return `${body}${bracketStickyBarHtml()}`;
  }

  function gameRowHtml(g, s, numbersMap, viewingOtherPlayer, otherPicksByGame) {
    const { timeStr } = formatKickoff(g.kickoff_time);
    const now = new Date();
    const kickoff = new Date(g.kickoff_time);
    const isLocked = now >= kickoff;

    const favTeam = g.favorite_team || "Favorite";
    const undTeam = g.underdog_team || "Underdog";

    const live = s.scores[g.game_id];
    // See resolveFavIsHome() in app.js: g.favorite_team_home is a one-time
    // snapshot from weekly setup, and ESPN can revise which side it calls
    // "home" for a neutral-site game (confirmed happening for a Big Ten
    // Championship game) before this re-checks it against a live fetch.
    const favHome = resolveFavIsHome(g, live);
    const undHome = !favHome;
    // lockedLine is what the player actually picks against and what grading
    // uses -- it never changes once synced. liveMarketLine is only ever
    // shown alongside it, labeled, so a mid-week market move never looks
    // like the real number changed.
    const lockedLine = g.spread_value || "0.0";
    // Set once the lock-spreads cron freezes this week (see the Admin
    // page's Spread Lock section) -- purely informational here, the
    // actual freeze is enforced server-side (re-pulls and manual edits
    // are blocked once this is set).
    const spreadIsLocked = !!g.spread_locked_at;
    let liveMarketLine = null;
    let statusHtml = `<span class="status">\u{1F552} ${timeStr}</span>`;
    let favScoreHtml = "", undScoreHtml = "";

    if (live) {
      // Once the game goes live ESPN typically stops returning this field
      // at all, so it just quietly stops showing rather than snapping back.
      if (live.line && live.line !== "0.0" && live.line !== lockedLine) liveMarketLine = live.line;
      const favScore = favHome ? live.home_score : live.away_score;
      const undScore = undHome ? live.home_score : live.away_score;
      if (live.completed) {
        favScoreHtml = `<span class="score"> ${favScore}</span>`;
        undScoreHtml = `<span class="score"> ${undScore}</span>`;
        statusHtml = `<span class="status">\u{1F3C1} FINAL</span>`;
      } else if (live.state === "in") {
        favScoreHtml = `<span class="score"> ${favScore}</span>`;
        undScoreHtml = `<span class="score"> ${undScore}</span>`;
        statusHtml = `<span class="status live">\u{1F534} LIVE - ${escapeHtml(live.clock || "")}</span>`;
      } else if (/DELAY|POSTPON|SUSPEND|CANCEL/.test(live.status_name || "")) {
        statusHtml = `<span class="status">⏳ ${escapeHtml(live.clock || "Delayed")}</span>`;
      }
    } else if (g.status === "final" && g.home_score != null && g.away_score != null) {
      // The live ESPN feed only really has today's/this week's games --
      // looking back at an old, already-graded week falls back to the
      // final score the admin's grading step saved directly on this game,
      // so past weeks don't just show a blank score.
      const favScore = favHome ? g.home_score : g.away_score;
      const undScore = undHome ? g.home_score : g.away_score;
      favScoreHtml = `<span class="score"> ${favScore}</span>`;
      undScoreHtml = `<span class="score"> ${undScore}</span>`;
      statusHtml = `<span class="status">\u{1F3C1} FINAL</span>`;
    }

    const graded = g.status === "final" && g.winning_team;
    const favCovered = graded && g.winning_team === favTeam;
    const undCovered = graded && g.winning_team === undTeam;

    const nums = numbersMap[g.game_id] || {};
    const selectedTeam = s.selected[g.game_id];
    const isEmpty = !selectedTeam;
    const capReached = Object.keys(s.selected).length >= requiredPickCount();
    const disable = capReached && isEmpty;

    const myResult = s.pickResults[g.game_id];
    let stripeClass = "";
    if (live && live.state === "in") stripeClass = "live";
    else if (graded && myResult === "win") stripeClass = "win";
    else if (graded && myResult === "loss") stripeClass = "loss";

    let metaRightHtml;
    if (live && live.state === "in") {
      metaRightHtml = `<span class="live-chip"><span class="dot"></span><span class="clock">${escapeHtml(live.clock || "LIVE")}</span></span>`;
    } else if ((live && live.completed) || (g.status === "final" && g.home_score != null && g.away_score != null)) {
      metaRightHtml = `<span class="final-tag">FINAL</span>`;
    } else if (live && /DELAY|POSTPON|SUSPEND|CANCEL/.test(live.status_name || "")) {
      metaRightHtml = `<span class="final-tag">${escapeHtml(live.clock || "Delayed")}</span>`;
    } else {
      metaRightHtml = `<span class="time">${escapeHtml(timeStr)}</span>`;
    }

    const pickRowHtml = viewingOtherPlayer
      ? otherPlayerPickHtml(g, viewingOtherPlayer, otherPicksByGame, isLocked)
      : (isLocked ? lockedPickHtml(selectedTeam, myResult) : `
        <div class="pick-seg">
          <div class="pick-seg-btn">
            <input type="radio" id="pickfav_${g.game_id}" name="pick_${g.game_id}" data-pick-game="${g.game_id}" value="${escapeHtml(favTeam)}"
              ${selectedTeam === favTeam ? "checked" : ""} ${disable && selectedTeam !== favTeam ? "disabled" : ""}>
            <label for="pickfav_${g.game_id}">${escapeHtml(favTeam)}</label>
          </div>
          <div class="pick-seg-btn">
            <input type="radio" id="pickund_${g.game_id}" name="pick_${g.game_id}" data-pick-game="${g.game_id}" value="${escapeHtml(undTeam)}"
              ${selectedTeam === undTeam ? "checked" : ""} ${disable && selectedTeam !== undTeam ? "disabled" : ""}>
            <label for="pickund_${g.game_id}">${escapeHtml(undTeam)}</label>
          </div>
        </div>
      `);

    return `
      <div class="game-card">
        <div class="game-card-stripe ${stripeClass}"></div>
        <div class="game-card-body">
          <div class="game-card-top game-card-clickable" data-open-gamecard="${escapeHtml(g.game_id)}">
            <div class="game-card-matchup">
              <span class="${favCovered ? "covered" : ""}">#${nums.favNum || ""} ${highlightTeamName(favTeam, s.searchQuery)}${favHome ? " \u{1F3E0}" : ""}</span>${favScoreHtml}${favCovered ? " ✅" : ""}
              <span class="vs">${undHome ? "at" : "vs"}</span>
              <span class="${undCovered ? "covered" : ""}">#${nums.undNum || ""} ${highlightTeamName(undTeam, s.searchQuery)}${undHome ? " \u{1F3E0}" : ""}</span>${undScoreHtml}${undCovered ? " ✅" : ""}
            </div>
            <div class="game-card-meta">
              ${currentSeason?.grading_method === "straight_up" ? "" : `<span class="spread">${escapeHtml(lockedLine)}</span>`}${metaRightHtml}
              ${currentSeason?.grading_method === "straight_up" ? "" : (spreadIsLocked ? `<div class="spread-locked-badge">🔒 Locked</div>` : "")}
              ${currentSeason?.grading_method === "straight_up" ? "" : (liveMarketLine ? `<div class="spread-live">Now: ${escapeHtml(liveMarketLine)}</div>` : "")}
            </div>
          </div>
          ${pickRowHtml}
        </div>
      </div>
    `;
  }

  function drawPreviewModal() {
    const wrap = document.createElement("div");
    wrap.className = "modal-backdrop";
    wrap.innerHTML = `
      <div class="modal-sheet">
        <h2>\u{1F522} Confirm Your Picks</h2>
        <p class="hint">You are submitting picks for Week ${s.week}. Here's what these numbers resolve to:</p>
        ${s.preview.rows.map((r) => `<div class="card" style="padding:10px 12px; margin-bottom:6px;">
          <b>#${r.num}</b> ${escapeHtml(r.team)} — ${escapeHtml(r.matchup)}${currentSeason?.grading_method === "straight_up" ? "" : ` <span class="hint">(${escapeHtml(r.spread)})</span>`}
        </div>`).join("")}
        <div class="btn-row" style="margin-top:10px;">
          <button class="btn btn-primary" id="apply-numbers-btn">✅ Apply These Picks</button>
          <button class="btn btn-secondary" id="cancel-numbers-btn">Cancel</button>
        </div>
      </div>
    `;
    document.body.appendChild(wrap);
    wrap.querySelector("#apply-numbers-btn").addEventListener("click", () => {
      for (const item of s.preview.resolved) s.selected[item.game_id] = item.team;
      s.preview = null;
      wrap.remove();
      draw();
    });
    wrap.querySelector("#cancel-numbers-btn").addEventListener("click", () => {
      s.preview = null;
      wrap.remove();
    });
  }

  function drawResubmitModal() {
    const wrap = document.createElement("div");
    wrap.className = "modal-backdrop";
    const gameLookup = Object.fromEntries(s.games.map((g) => [g.game_id, g]));
    const existingMap = Object.fromEntries(s.resubmit.existingPicks.map((p) => [p.game_id, p.selected_team]));
    const newMap = s.resubmit.newPicks;
    const allIds = new Set([...Object.keys(existingMap), ...Object.keys(newMap)]);
    const rows = [...allIds].map((gid) => {
      const g = gameLookup[gid] || {};
      return {
        matchup: `${g.favorite_team || ""} vs ${g.underdog_team || gid}`,
        onFile: existingMap[gid] || "—",
        newPick: newMap[gid] || "—",
        changed: existingMap[gid] !== newMap[gid],
      };
    });
    const onFileCount = Object.keys(existingMap).length;
    const addedCount = Object.keys(newMap).filter((gid) => !(gid in existingMap)).length;
    const changedCount = Object.keys(newMap).filter((gid) => gid in existingMap && existingMap[gid] !== newMap[gid]).length;
    const totalCount = Object.keys(newMap).length;
    const summaryBits = [];
    if (addedCount) summaryBits.push(`${addedCount} new pick${addedCount === 1 ? "" : "s"}`);
    if (changedCount) summaryBits.push(`${changedCount} changed pick${changedCount === 1 ? "" : "s"}`);
    const summaryText = summaryBits.length
      ? `You already have ${onFileCount} of ${requiredPickCount()} on file. This adds ${summaryBits.join(" and ")}, for ${totalCount} of ${requiredPickCount()} total.`
      : `You already have ${onFileCount} of ${requiredPickCount()} on file. Nothing is actually changing in this submission.`;

    wrap.innerHTML = `
      <div class="modal-sheet">
        <h2>⚠️ You've Already Submitted This Week</h2>
        <p class="hint"><b>${escapeHtml(summaryText)}</b></p>
        <p class="hint">Here's how your on-file picks compare to your new selections:</p>
        ${rows.map((r) => `<div class="card" style="padding:10px 12px; margin-bottom:6px;">
          <div style="font-size:0.85rem;">${escapeHtml(r.matchup)}</div>
          <div style="font-size:0.85rem; margin-top:4px;">On File: <b>${escapeHtml(r.onFile)}</b> &rarr; New: <b>${escapeHtml(r.newPick)}</b> ${r.changed ? "\u{1F504}" : ""}</div>
        </div>`).join("")}
        <p>Replace your on-file picks with the new selections above?</p>
        <div class="btn-row">
          <button class="btn btn-primary" id="confirm-resubmit-btn">Yes, resubmit</button>
          <button class="btn btn-secondary" id="cancel-resubmit-btn">Cancel</button>
        </div>
      </div>
    `;
    document.body.appendChild(wrap);
    wrap.querySelector("#confirm-resubmit-btn").addEventListener("click", async () => {
      if (isEffectivelyLocked()) {
        // Doesn't block it -- saves it as pending instead, and leaves
        // whatever's already on file untouched until an admin approves it.
        await queuePendingPicks(newMap);
      } else {
        await submitPicks();
      }
      s.resubmit = null;
      wrap.remove();
    });
    wrap.querySelector("#cancel-resubmit-btn").addEventListener("click", () => {
      s.resubmit = null;
      wrap.remove();
    });
  }

  function drawRecapModal() {
    const wrap = document.createElement("div");
    wrap.className = "modal-backdrop";
    const title = s.recapPending ? "\u23F3 Picks Submitted — Pending Admin Approval" : "\u{1F512} Your Picks Are Locked In!";
    const intro = s.recapPending
      ? "The week is locked, so these are saved as pending until an admin approves them:"
      : "Here's what you picked for this week:";
    const outro = s.recapPending
      ? `<p class="hint" style="margin-top:8px;">You can come back and change these any time before an admin reviews them.</p>`
      : "";
    wrap.innerHTML = `
      <div class="modal-sheet">
        <h2>${title}</h2>
        <p class="hint">${intro}</p>
        ${s.recap.map((r) => `<div class="card" style="padding:10px 12px; margin-bottom:6px;">
          <b>${escapeHtml(r.selected_team)}</b> — ${escapeHtml(r.matchup)} <span class="hint">(${escapeHtml(r.spread)})</span>
        </div>`).join("")}
        ${outro}
        <button class="btn btn-primary" id="recap-ok-btn">Got it!</button>
      </div>
    `;
    document.body.appendChild(wrap);
    wrap.querySelector("#recap-ok-btn").addEventListener("click", () => {
      s.recap = null;
      s.recapPending = false;
      wrap.remove();
    });
  }

  function onPreviewNumbers() {
    s.numberError = "";
    const parts = s.numberInput.split(",").map((p) => p.trim()).filter(Boolean);
    let entered;
    try {
      entered = parts.map((p) => { const n = Number(p); if (!Number.isInteger(n)) throw new Error(); return n; });
    } catch {
      s.numberError = "Please enter numbers only, separated by commas.";
      draw();
      return;
    }

    const numbersMap = computeGameNumbers(s.games);
    const lookup = {};
    for (const g of s.games) {
      const nums = numbersMap[g.game_id];
      lookup[nums.favNum] = { gameId: g.game_id, team: g.favorite_team };
      lookup[nums.undNum] = { gameId: g.game_id, team: g.underdog_team };
    }

    const invalid = [...new Set(entered.filter((n) => !lookup[n]))];
    const dupes = [...new Set(entered.filter((n) => entered.filter((x) => x === n).length > 1))];
    const now = new Date();
    const locked = entered.filter((n) => {
      const info = lookup[n];
      if (!info) return false;
      const g = s.games.find((x) => x.game_id === info.gameId);
      return g && now >= new Date(g.kickoff_time);
    });

    if (invalid.length) s.numberError = `These numbers don't match any game this week: ${invalid.join(", ")}`;
    else if (dupes.length) s.numberError = `These numbers were entered more than once: ${dupes.join(", ")}`;
    else if (locked.length) s.numberError = `These games have already started and can't be picked: ${locked.join(", ")}`;
    else if (entered.length === 0) s.numberError = "Enter at least one number.";
    else if (entered.length > 7) s.numberError = `You entered ${entered.length} numbers -- at most 7 are allowed.`;
    else {
      const gameLookup = Object.fromEntries(s.games.map((g) => [g.game_id, g]));
      const rows = entered.map((n) => {
        const info = lookup[n];
        const g = gameLookup[info.gameId];
        return { num: n, team: info.team, matchup: `${g.favorite_team} vs ${g.underdog_team}`, spread: g.spread_value || "" };
      });
      const resolved = entered.map((n) => ({ game_id: lookup[n].gameId, team: lookup[n].team }));
      s.preview = { rows, resolved };
    }
    draw();
  }

  async function submitPicks() {
    const gameLookup = Object.fromEntries(s.games.map((g) => [g.game_id, g]));
    const rows = Object.entries(s.selected).map(([gameId, team]) => ({
      user_id: user.id, username, week_number: s.week,
      game_id: gameId, selected_team: team,
      spread_at_pick: gameLookup[gameId]?.spread_value || "",
      ...(seasonId ? { season_id: seasonId } : {}),
    }));
    // Upsert keyed on the picks table's own (user_id, week_number, game_id)
    // unique constraint instead of delete-then-insert -- the old order left
    // a real failure mode: the delete already ran, so a dropped connection
    // or a failed insert right after (easy on a phone's signal) could leave
    // whoever hit it with NO picks saved for the week despite having picks
    // on file a moment before. Upserting first means a failure here leaves
    // the previous picks untouched; only after it succeeds do we clean up
    // any previously-picked games that are no longer selected.
    if (rows.length) {
      const { error: upErr } = await supabase.from("picks").upsert(rows, { onConflict: "user_id,week_number,game_id" });
      if (upErr) {
        alert("Couldn't save your picks -- please try again: " + (upErr.message || upErr));
        return;
      }
    }
    const keepIds = rows.map((r) => r.game_id);
    // Scoped by season_id too, not just user_id+week_number -- week numbers
    // repeat across seasons, so without this a cleanup delete for this
    // week's picks could silently also delete this same player's picks for
    // the SAME week number in a completely different season.
    let cleanup = supabase.from("picks").delete().eq("user_id", user.id).eq("week_number", s.week);
    if (seasonId) cleanup = cleanup.eq("season_id", seasonId);
    cleanup = keepIds.length ? cleanup.not("game_id", "in", `(${keepIds.join(",")})`) : cleanup;
    await cleanup;
    // One row per submission event (not per pick) -- a Database Webhook on
    // this table's INSERT is what triggers the admin push notification,
    // see supabase/functions/send-picks-push. Non-critical if it fails --
    // the picks themselves are already saved above.
    try {
      await supabase.from("pick_submissions").insert({
        user_id: user.id, username, week_number: s.week, picks_count: rows.length,
        ...(seasonId ? { season_id: seasonId } : {}),
      });
    } catch (_) { /* non-critical */ }
    s.recap = rows.map((r) => ({
      selected_team: r.selected_team,
      matchup: `${gameLookup[r.game_id]?.favorite_team || ""} vs ${gameLookup[r.game_id]?.underdog_team || r.game_id}`,
      spread: gameLookup[r.game_id]?.spread_value || "",
    }));
    s.recapPending = false;
    // Only game_id/selected_team/result are read out of existingPicks
    // anywhere in this file -- narrowed from select("*").
    const { data } = await withSeason(supabase.from("picks").select("game_id, selected_team, result").eq("user_id", user.id).eq("week_number", s.week));
    s.existingPicks = data || [];
    s.pickResults = {};
    for (const p of s.existingPicks) s.pickResults[p.game_id] = p.result;
    draw();
  }

  function isWeekLocked() {
    if (!s.weekLock?.lock_at) return false;
    return new Date() >= new Date(s.weekLock.lock_at);
  }

  function isEffectivelyLocked() {
    if (!isWeekLocked()) return false;
    const latest = s.myExceptions[0];
    return !(latest && latest.status === "approved");
  }

  // Called instead of writing straight to `picks` when the week is locked
  // and this player doesn't have an approved exception yet. Saves the
  // attempted picks on the pending pick_lock_exceptions row (updating it in
  // place if one's already pending, so resubmitting while waiting just
  // updates what's pending instead of piling up duplicate requests) --
  // whatever was on file before the lock (if anything) is left exactly as
  // it was unless/until an admin approves this from the Admin page.
  async function queuePendingPicks(selected) {
    const gameLookup = Object.fromEntries(s.games.map((g) => [g.game_id, g]));
    const payload = Object.entries(selected).map(([gameId, team]) => ({
      game_id: gameId, selected_team: team,
      spread_at_pick: gameLookup[gameId]?.spread_value || "",
    }));
    const latest = s.myExceptions[0] || null;
    if (latest && latest.status === "pending") {
      await supabase.from("pick_lock_exceptions").update({
        picks_payload: payload, requested_at: new Date().toISOString(),
      }).eq("id", latest.id);
    } else {
      await supabase.from("pick_lock_exceptions").insert({
        week_number: s.week, user_id: user.id, username,
        status: "pending", picks_payload: payload,
        ...(seasonId ? { season_id: seasonId } : {}),
      });
    }
    // Only id/status/picks_payload are ever read off myExceptions entries
    // -- ordering by requested_at still works server-side even though it's
    // not in the select list. Narrowed from select("*").
    const { data } = await withSeason(supabase.from("pick_lock_exceptions").select("id, status, picks_payload")
      .eq("week_number", s.week).eq("user_id", user.id)).order("requested_at", { ascending: false });
    s.myExceptions = data || [];
    s.recap = payload.map((r) => ({
      selected_team: r.selected_team,
      matchup: `${gameLookup[r.game_id]?.favorite_team || ""} vs ${gameLookup[r.game_id]?.underdog_team || r.game_id}`,
      spread: gameLookup[r.game_id]?.spread_value || "",
    }));
    s.recapPending = true;
    draw();
  }

  async function onSubmitTiebreakerGuess() {
    const raw = s.tiebreakerGuessInput.trim();
    const val = Number(raw);
    if (!raw || Number.isNaN(val) || val < 0) {
      alert("Enter a valid guess (a non-negative number).");
      return;
    }
    s.tiebreakerSaving = true; draw();
    try {
      const { error } = await supabase.from("tiebreaker_guesses").upsert(
        { season_id: seasonId, user_id: user.id, guess: val },
        { onConflict: "season_id,user_id" }
      );
      if (error) throw error;
      s.myTiebreakerGuess = val;
      s.tiebreakerGuessInput = String(val);
    } catch (e) {
      alert(e.message || "Couldn't save your guess.");
    }
    s.tiebreakerSaving = false;
    draw();
  }

  // Season-level, not week-level -- loaded once in init(), not on every
  // week switch. Mirrors app.py's matching card: fetches the game this
  // season's tiebreaker is keyed to (if any) and my own existing guess,
  // if I've already submitted one.
  async function loadTiebreaker() {
    const gameId = currentSeason?.tiebreaker_game_id;
    if (!gameId || !seasonId) { s.tiebreakerGame = null; return; }
    try {
      const { data: game } = await supabase.from("games").select("id, display_text, week_number").eq("id", gameId).maybeSingle();
      s.tiebreakerGame = game || null;
      const { data: guessRow } = await supabase.from("tiebreaker_guesses").select("guess")
        .eq("season_id", seasonId).eq("user_id", user.id).maybeSingle();
      s.myTiebreakerGuess = guessRow ? Number(guessRow.guess) : null;
      s.tiebreakerGuessInput = guessRow ? String(guessRow.guess) : "";
    } catch (_) {
      s.tiebreakerGame = null;
    }
  }

  async function onDownloadPdf() {
    const btn = el.querySelector("#pdf-download-btn");
    if (btn) { btn.disabled = true; btn.textContent = "Building\u2026"; }
    try {
      const doc = await buildSlatePdf(s.games, s.week);
      doc.save(`week_${s.week}_slate.pdf`);
    } catch (e) {
      alert("Couldn't build the PDF: " + (e.message || e));
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "\u2b07\ufe0f PDF"; }
    }
  }

  async function onLockIn() {
    const count = Object.keys(s.selected).length;
    if (count === 0) {
      s.error = "";
      alert("Pick at least one game before locking in your picks.");
      return;
    }
    if (s.existingPicks.length) {
      // Already have picks on file -- always show the full on-file-vs-new
      // comparison (it spells out the new total and exactly what's being
      // added or changed) rather than a bare count, since "6 of 7" alone
      // doesn't say whether that's 3 new ones on top of 3 already saved,
      // or 6 brand new picks replacing nothing.
      s.resubmit = { existingPicks: s.existingPicks, newPicks: { ...s.selected } };
      draw();
      return;
    }
    if (count < requiredPickCount()) {
      // First submission this week, but not all 7 yet -- show exactly what
      // they're about to submit (not just a number) before it goes through.
      const gameLookup = Object.fromEntries(s.games.map((g) => [g.game_id, g]));
      s.confirmSubmit = {
        count,
        rows: Object.entries(s.selected).map(([gameId, team]) => ({
          selected_team: team,
          matchup: `${gameLookup[gameId]?.favorite_team || ""} vs ${gameLookup[gameId]?.underdog_team || gameId}`,
          spread: gameLookup[gameId]?.spread_value || "",
        })),
      };
      draw();
      return;
    }
    if (isEffectivelyLocked()) {
      // Doesn't block it -- saves it as pending instead of writing straight
      // to the real picks table, until an admin approves it.
      await queuePendingPicks(s.selected);
    } else {
      await submitPicks();
    }
  }

  // Review-and-confirm modal for a FIRST submission this week that's short
  // of all 7 -- lists the actual matchups/teams so "what am I about to
  // submit" is answered with the real picks, not just a count.
  function drawConfirmSubmitModal() {
    const wrap = document.createElement("div");
    wrap.className = "modal-backdrop";
    const { count, rows } = s.confirmSubmit;
    const remaining = requiredPickCount() - count;
    wrap.innerHTML = `
      <div class="modal-sheet">
        <h2>\u{1F3C8} Submit ${count} of ${requiredPickCount()} Picks?</h2>
        <p class="hint">You haven't picked all ${requiredPickCount()} games yet. Here's exactly what you're about to submit -- the other ${remaining} game${remaining === 1 ? "" : "s"} will stay unpicked for now, and you can come back to add to or change these any time before kickoff.</p>
        ${rows.map((r) => `<div class="card" style="padding:10px 12px; margin-bottom:6px;">
          <b>${escapeHtml(r.selected_team)}</b> &mdash; ${escapeHtml(r.matchup)} <span class="hint">(${escapeHtml(r.spread)})</span>
        </div>`).join("")}
        <div class="btn-row">
          <button class="btn btn-primary" id="confirm-submit-btn">Yes, submit these ${count}</button>
          <button class="btn btn-secondary" id="cancel-submit-btn">Keep picking</button>
        </div>
      </div>
    `;
    document.body.appendChild(wrap);
    wrap.querySelector("#confirm-submit-btn").addEventListener("click", async () => {
      s.confirmSubmit = null;
      wrap.remove();
      if (isEffectivelyLocked()) {
        await queuePendingPicks(s.selected);
      } else {
        await submitPicks();
      }
    });
    wrap.querySelector("#cancel-submit-btn").addEventListener("click", () => {
      s.confirmSubmit = null;
      wrap.remove();
    });
  }

  async function loadScoresOnly() {
    s.scores = await fetchLiveScores(s.games);
    draw();
  }

  function setupAutoRefresh() {
    if (autoTimer) clearInterval(autoTimer);
    if (s.autoRefresh) autoTimer = setInterval(loadScoresOnly, 60000);
  }

  async function loadWeek() {
    // Guard against overlapping calls -- loadWeek is async with several
    // awaits, and nothing used to stop an older call (started for a week
    // the player has since switched away from, e.g. a slow connection or a
    // fast double-click on the selector) from resolving AFTER a newer call
    // and overwriting its freshly-loaded games/picks with stale data. That
    // left the dropdown showing the just-picked week while every game on
    // screen -- and whatever the player then selected or submitted -- was
    // silently still the OLD week's. targetWeek freezes which week THIS
    // call is for; stillCurrent() checks whether s.week has since moved on,
    // and every mutation below is skipped once it has.
    const targetWeek = s.week;
    const stillCurrent = () => s.week === targetWeek;

    s.loading = true; draw();
    try {
      const { data: games, error: gErr } = await withSeason(supabase.from("games").select("*").eq("week_number", targetWeek));
      if (gErr) throw gErr;
      if (!stillCurrent()) return;
      s.games = games || [];
      s.selected = {};

      if (currentSeason?.league_format === "playoff_bracket") {
        const seasonId = currentSeason?.id ?? null;
        const cached = _allSeasonGamesCache;
        const cacheIsFresh = cached && cached.seasonId === seasonId && (Date.now() - cached.at < ALL_SEASON_GAMES_CACHE_TTL_MS);
        if (cacheIsFresh) {
          s.allSeasonGames = cached.games;
        } else {
          const { data: allGames } = await withSeason(supabase.from("games").select("*"));
          if (!stillCurrent()) return;
          s.allSeasonGames = allGames || [];
          _allSeasonGamesCache = { at: Date.now(), seasonId, games: s.allSeasonGames };
        }
      }

      // One query for everyone's picks this week, same idea as the Streamlit
      // app -- existingPicks (mine) is filtered out of it below, and the
      // rest powers the "view someone else's picks" selector. This used to
      // silently swallow a query error (a failed/empty result looked
      // identical to "nobody's picked yet"), which made a real problem here
      // look exactly like normal, empty data -- log it now so it's visible
      // in the console instead of just quietly showing nothing.
      // Only user_id/username/game_id/selected_team/result feed
      // existingPicks/pickResults/weekPicksByUsername below -- narrowed
      // from select("*").
      const { data: weekPicks, error: pErr } = await withSeason(supabase.from("picks").select("user_id, username, game_id, selected_team, result").eq("week_number", targetWeek));
      if (pErr) console.error("Couldn't load this week's picks:", pErr);
      if (!stillCurrent()) return;
      const weekPicksAll = weekPicks || [];
      s.existingPicks = weekPicksAll.filter((p) => p.user_id === user.id);
      s.pickResults = {};
      for (const p of s.existingPicks) {
        s.selected[p.game_id] = p.selected_team;
        s.pickResults[p.game_id] = p.result;
      }
      s.weekPicksByUsername = {};
      for (const p of weekPicksAll) {
        const uname = p.username || "Unknown";
        (s.weekPicksByUsername[uname] ||= []).push(p);
      }
      s.viewScope = "all"; // reset on every week switch/reload, same as the Streamlit app

      // \u{1F512} Admin pick lock for this week, and my own exception requests
      // against it (if any) -- see the ADMIN PICK LOCK block in draw().
      const lockRow = await fetchWeekLock(supabase, withSeason, targetWeek);
      if (!stillCurrent()) return;
      s.weekLock = lockRow;
      try {
        // Same narrowing as queuePendingPicks's own pick_lock_exceptions
        // fetch above -- only id/status/picks_payload are ever read.
        const { data: exceptions } = await withSeason(supabase.from("pick_lock_exceptions").select("id, status, picks_payload")
          .eq("week_number", targetWeek).eq("user_id", user.id)).order("requested_at", { ascending: false });
        if (!stillCurrent()) return;
        s.myExceptions = exceptions || [];
      } catch (_) {
        if (!stillCurrent()) return;
        s.myExceptions = [];
      }

      // A pending late submission reflects this player's most recent
      // intent, so it wins over whatever's officially on file from before
      // the lock when pre-filling the selections below.
      const latestExceptionForPrefill = s.myExceptions[0] || null;
      if (latestExceptionForPrefill?.status === "pending" && latestExceptionForPrefill.picks_payload) {
        for (const pp of latestExceptionForPrefill.picks_payload) {
          s.selected[pp.game_id] = pp.selected_team;
        }
      }

      const scores = await fetchLiveScores(s.games);
      if (!stillCurrent()) return;
      s.scores = scores;
      s.loading = false;
      draw();
    } catch (e) {
      if (!stillCurrent()) return;
      s.loading = false;
      s.error = e.message || "Couldn't load this week's games.";
      draw();
    }
  }

  (async function init() {
    try {
      // game_week_status pre-aggregates one row per week instead of one row
      // per game -- an unfiltered pull of the whole games table would
      // eventually hit the same Supabase 1000-row API cap that already
      // silently truncated the Leaderboard page's old picks query.
      const { data: rows, error: wErr } = await withSeason(supabase.from("game_week_status").select("week_number"));
      if (wErr) throw wErr;
      const weeks = [...new Set((rows || []).map((r) => r.week_number))].sort((a, b) => b - a);
      s.weeks = weeks;
      if (!weeks.length) { s.loading = false; draw(); return; }
      s.week = weeks.includes(s.week) ? s.week : weeks[0];
      setSharedWeek(s.week);
      await loadTiebreaker();
      await loadWeek();
    } catch (e) {
      s.loading = false;
      s.error = e.message || "Couldn't load weeks.";
      draw();
    }
  })();

  draw();

  // Clean up the interval if this tab's DOM gets replaced by a re-render elsewhere.
  const observer = new MutationObserver(() => {
    if (!document.body.contains(el)) {
      if (autoTimer) clearInterval(autoTimer);
      observer.disconnect();
    }
  });
  observer.observe(document.body, { childList: true, subtree: true });
}
