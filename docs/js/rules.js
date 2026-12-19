import { escapeHtml, renderNoticeMarkup } from "./app.js";

// Mirrors shared.py's TIEBREAKER_LABELS/TIEBREAKER_DESCRIPTIONS exactly --
// keep these in sync if either side's copy ever changes. (The website's
// own copy lives in shared.py since both pages/1_⚙️_Admin.py and
// pages/6_📜_Rules_&_Notices.py there import one shared source; the app
// has no equivalent shared Python module to import from, so this is its
// own copy.)
const TIEBREAKER_LABELS = {
  head_to_head: "\u{1F91D} Head-to-Head Record",
  margin: "\u{1F4CA} Cumulative Spread Margin",
  score_guess: "\u{1F3AF} Score-Guess Game",
  exact_score_guess: "\u{1F522} Exact Team Scores",
};
const TIEBREAKER_DESCRIPTIONS = {
  head_to_head: "Among the tied players, whoever won more of the games where their picks against each other were different.",
  margin: "Whoever beat the spread by the most points in total, added up across every graded pick all season.",
  score_guess: "Whoever's single guess at a designated game's combined final score lands closest, among players still tied.",
  exact_score_guess: "Whoever's guess at a designated game's two team scores (not just the total) lands closest overall, among players still tied.",
};

function round2(n) {
  return Math.round(n * 100) / 100;
}

export function fmtMoney(n) {
  return "$" + Number(n).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

// Drops a trailing ".0" the way Python's f"{pct:g}" does (75 not 75.0,
// 18.75 stays 18.75) -- JS's own Number -> String already behaves this
// way, so this just centralizes the one rounding step.
function fmtPct(pct) {
  return String(Math.round(pct * 100) / 100);
}

function fmtDateTime(iso) {
  try {
    return new Date(iso).toLocaleString("en-US", {
      timeZone: "America/New_York", weekday: "short", month: "numeric", day: "numeric",
      year: "numeric", hour: "numeric", minute: "2-digit", hour12: true,
    }) + " ET";
  } catch (_) {
    return iso;
  }
}

// Mirrors shared.py's compute_pool_summary(season, players) exactly --
// returns null if this season isn't tracking a pool/payout at all (no
// buy-in amount set), same "hide the pool box" signal the website uses.
export function computePoolSummary(season, players) {
  if (!season) return null;
  const buyin = Number(season.buyin_amount);
  if (!buyin) return null;

  const payingPlayers = players.filter((p) => !p.free_play);
  const freePlayCount = players.length - payingPlayers.length;
  const paidCount = payingPlayers.filter((p) => p.paid).length;
  const totalCount = payingPlayers.length;
  const collected = round2(buyin * paidCount);
  const target = round2(buyin * totalCount);

  const mode = season.payout_mode || "winner_take_all";
  let placeIndices;
  if (mode === "top_3") placeIndices = [["1st", 1], ["2nd", 2], ["3rd", 3]];
  else if (mode === "top_2") placeIndices = [["1st", 1], ["2nd", 2]];
  else placeIndices = [["1st", 1]];

  // Each place is independently either a straight percentage of the pool
  // or a flat dollar amount (payout_type_N) -- mirrors shared.py's
  // compute_pool_summary exactly, payout_type_N missing/null (every
  // season predating this feature) defaults to "pct".
  const placeDefs = placeIndices.map(([label, idx]) => {
    const ptype = season[`payout_type_${idx}`] || "pct";
    if (ptype === "flat") {
      return { label, type: "flat", value: Number(season[`payout_flat_${idx}`]) || 0 };
    }
    return { label, type: "pct", value: Number(season[`payout_pct_${idx}`]) || 0 };
  });

  const pctTotal = placeDefs.filter((p) => p.type === "pct").reduce((sum, p) => sum + p.value, 0);
  const hasPctPlaces = placeDefs.some((p) => p.type === "pct");
  const hasFlatPlaces = placeDefs.some((p) => p.type === "flat");

  // A flat place always pays exactly its set amount; the percentage
  // places split 100% of whatever's left after every flat place's amount
  // is subtracted -- not 100% of the whole pool.
  function payoutsFor(poolAmount) {
    const flatTotal = placeDefs.filter((p) => p.type === "flat").reduce((sum, p) => sum + p.value, 0);
    const remainder = Math.max(poolAmount - flatTotal, 0);
    return placeDefs.map((p) => {
      const amt = p.type === "flat" ? round2(p.value) : round2((remainder * p.value) / 100);
      // What share of the OVERALL pool this place's dollar amount
      // actually comes to -- not the same as a percentage place's
      // configured split once a flat place has carved money out first.
      // Omitted when the pool is $0, since a share of nothing isn't
      // meaningful.
      const pctOfPool = poolAmount > 0 ? Math.round((amt / poolAmount) * 10000) / 100 : null;
      return { label: p.label, type: p.type, value: p.value, amount: amt, pctOfPool };
    });
  }

  return {
    buyin, paidCount, totalCount, freePlayCount, collected, target, mode,
    // Each a list of {label, type ("pct"|"flat"), value, amount} -- "Now"
    // is worth against collected, "Full" against target (full pool).
    payoutsNow: payoutsFor(collected),
    payoutsFull: payoutsFor(target),
    pctTotal, hasPctPlaces, hasFlatPlaces,
  };
}

// Turns one of computePoolSummary's payoutsNow/payoutsFull lists into the
// "1st 91% ($500.00)  \u00b7  2nd 9% ($50.00)" string shown on every page
// with a pool breakdown -- mirrors shared.py's format_payout_bits exactly.
// The percentage shown is always the place's actual share of the overall
// pool (amount / pool total), not a percentage place's configured split
// -- those only match when no flat place has carved money out first.
export function formatPayoutBits(payouts) {
  return payouts.map((p) => (
    p.type === "flat"
      ? `${p.label} ${fmtMoney(p.value)} flat${p.pctOfPool != null ? ` (${fmtPct(p.pctOfPool)}%)` : ""}`
      : `${p.label} ${fmtPct(p.pctOfPool != null ? p.pctOfPool : p.value)}% (${fmtMoney(p.amount)})`
  )).join("  \u00b7  ");
}

export function renderRulesNotices(el, { supabase, user, isAdmin, isSuperAdmin, currentLeague }) {
  const s = {
    loading: true,
    error: "",
    leagueRow: null, // leagues.select("name, tiebreaker_rules, custom_rules_text")
    season: null, // full seasons row (settings + pool/payout columns)
    players: [], // league_members.select("paid, free_play") for this league
    tbGameByMethod: {}, // method -> games row, from season_tiebreaker_games
    notices: [],
    editsByNotice: {}, // notice_id -> [{previous_message, edited_at}], newest first
    rulesEditing: false,
    rulesSaving: false,
    rulesMsg: "",
    pdfMsg: "",
    pdfBusy: false,
    editingNoticeId: null,
    noticeSaving: false,
    pendingDelete: null, // {id, scope, dtStr, message} while the confirm modal is open
    deleteBusy: false,
  };

  function canManage(isAppWide) {
    return isAppWide ? isSuperAdmin : isAdmin;
  }

  function howLeagueWorksHtml() {
    if (!s.season) {
      return `<div class="hint">No current season set up for this league yet.</div>`;
    }
    const season = s.season;
    const pickMode = season.pick_count_mode || "exact";
    const picksLine = pickMode === "all"
      ? `\u{1F3C8} <b>Picks:</b> Everyone picks every game each week.`
      : `\u{1F3C8} <b>Picks:</b> Pick <b>${escapeHtml(String(season.pick_count_exact || 7))}</b> games against the spread each week.`;

    const sync = (season.sync_leagues && season.sync_leagues.length) ? season.sync_leagues : ["NFL", "CFB"];
    const syncLabels = { NFL: "\u{1F3C8} NFL", CFB: "\u{1F393} College Football" };
    const syncLine = `\u{1F3AE} <b>Games from:</b> ` + sync.map((x) => syncLabels[x] || x).join(", ");

    const weeksLine = `\u{1F4C5} <b>Season length:</b> ${escapeHtml(String(season.season_weeks || 16))} weeks.`;

    const lockOffset = season.default_lock_offset_minutes;
    const lockLine = lockOffset
      ? `\u{1F512} <b>Picks lock:</b> ${escapeHtml(String(lockOffset))} minutes before kickoff by default (an admin can override this per week).`
      : `\u{1F512} <b>Picks lock:</b> at kickoff by default (an admin can override this per week).`;

    const summary = computePoolSummary(s.season, s.players);
    let poolLine;
    if (summary) {
      const nowBits = formatPayoutBits(summary.payoutsNow);
      const fullBits = formatPayoutBits(summary.payoutsFull);
      const freeNote = summary.freePlayCount ? ` (${summary.freePlayCount} on a free play, not counted)` : "";
      poolLine = `\u{1F4B0} <b>Pool:</b> ${fmtMoney(summary.buyin)} buy-in per player.<br>` +
        `Right now: <b>${fmtMoney(summary.collected)}</b> collected (${summary.paidCount} of ${summary.totalCount} paid)${freeNote} → ${nowBits}.<br>` +
        `If everyone pays: <b>${fmtMoney(summary.target)}</b> total → ${fullBits}.`;
    } else {
      poolLine = `\u{1F4B0} <b>Pool:</b> This league isn't tracking a pool/payout.`;
    }

    const tbRules = (s.leagueRow && s.leagueRow.tiebreaker_rules) || [];
    let tbHtml;
    if (!tbRules.length) {
      tbHtml = `\u{1F3C6} <b>Tiebreaker:</b> None set -- players tied in the final standings share the placement.`;
    } else {
      const rows = tbRules.map((method, i) => {
        const label = TIEBREAKER_LABELS[method] || method;
        const desc = TIEBREAKER_DESCRIPTIONS[method] || "";
        const game = s.tbGameByMethod[method];
        const gameNote = game ? ` (keyed to Week ${escapeHtml(String(game.week_number))}: ${escapeHtml(game.display_text)})` : "";
        return `<div style="margin-top:4px;">${i + 1}. <b>${escapeHtml(label)}</b>${gameNote} — ${escapeHtml(desc)}</div>`;
      }).join("");
      tbHtml = `\u{1F3C6} <b>Tiebreaker (season-end), tried in this order until a tie breaks:</b>${rows}`;
    }

    return [picksLine, syncLine, weeksLine, lockLine, poolLine].map((l) => `<div style="margin-top:6px;">${l}</div>`).join("") +
      `<div style="margin-top:6px;">${tbHtml}</div>`;
  }

  function rulesSectionHtml() {
    const customRules = (s.leagueRow && s.leagueRow.custom_rules_text) || "";
    const pdfUrl = s.leagueRow && s.leagueRow.rules_pdf_url;
    const body = customRules.trim()
      ? `<div style="margin-top:4px;">${renderNoticeMarkup(customRules)}</div>`
      : `<div class="hint">No additional rules posted for this league yet.</div>`;
    const pdfLink = pdfUrl ? `<div style="margin-top:8px;"><a class="btn btn-secondary" href="${escapeHtml(pdfUrl)}" target="_blank" rel="noopener" style="display:inline-block; width:auto; padding:8px 16px; text-decoration:none;">\u{1F4C4} View Full Rules (PDF)</a></div>` : "";

    if (!isAdmin) return body + pdfLink;

    // PDF upload/replace saves itself immediately on selection (storage +
    // update_league_rules_pdf RPC) -- there's no separate "save the file"
    // step the way there is for the plain-text box below, which only
    // saves on the Save Rules button. Text extraction from an uploaded
    // PDF (same spirit as the .txt/.md uploader) is website-only -- the
    // app just attaches the file here.
    const pdfManage = `
      <div class="field" style="margin-top:10px;">
        ${pdfUrl ? `<button class="btn btn-secondary" id="rn-rules-pdf-remove-btn" style="width:auto; padding:8px 16px;">\u{1F5D1}️ Remove PDF</button>` : ""}
        <label style="margin-top:8px;">Or attach a PDF (saved immediately as a downloadable file):</label>
        <input type="file" id="rn-rules-pdf-file" accept="application/pdf">
        ${s.pdfMsg ? `<div class="hint">${escapeHtml(s.pdfMsg)}</div>` : ""}
      </div>
    `;

    const editor = s.rulesEditing ? `
      <div class="card" style="margin-top:10px;">
        <div class="field">
          <label>Or upload a .txt/.md file to fill this in:</label>
          <input type="file" id="rn-rules-file" accept=".txt,.md">
        </div>
        <div class="field">
          <label>Rules text:</label>
          <textarea id="rn-rules-textarea" rows="6">${escapeHtml(customRules)}</textarea>
        </div>
        ${pdfManage}
        ${s.rulesMsg ? `<div class="hint">${escapeHtml(s.rulesMsg)}</div>` : ""}
        <div class="btn-row">
          <button class="btn btn-primary" id="rn-rules-save-btn" ${s.rulesSaving ? "disabled" : ""}>${s.rulesSaving ? "Saving…" : "Save Rules"}</button>
          <button class="btn btn-secondary" id="rn-rules-cancel-btn">Cancel</button>
        </div>
      </div>
    ` : `
      <details style="margin-top:10px;">
        <summary class="hint">✏️ Edit League Rules</summary>
        <button class="btn btn-secondary" id="rn-rules-open-btn" style="margin-top:8px; width:auto; padding:8px 16px;">Edit</button>
      </details>
    `;

    return body + pdfLink + editor;
  }

  function noticeHtml(n) {
    const isAppWide = n.league_id == null;
    const scope = isAppWide ? "\u{1F310} App-Wide" : "\u{1F3C8} This League";
    const dtStr = fmtDateTime(n.created_at);
    const activeTag = n.active ? "  ·  \u{1F7E2} Currently posted" : "";
    const manage = canManage(isAppWide);
    const history = s.editsByNotice[n.id] || [];

    let body;
    if (s.editingNoticeId === n.id) {
      body = `
        <div class="field" style="margin-top:8px;">
          <textarea id="rn-notice-edit-text" rows="4">${escapeHtml(n.message)}</textarea>
        </div>
        <div class="btn-row">
          <button class="btn btn-primary" data-save-notice="${n.id}" ${s.noticeSaving ? "disabled" : ""}>${s.noticeSaving ? "Saving…" : "Save"}</button>
          <button class="btn btn-secondary" data-cancel-edit-notice="${n.id}">Cancel</button>
        </div>
      `;
    } else {
      const historyHtml = history.length ? `
        <details style="margin-top:8px;">
          <summary class="hint">\u{1F554} Edit history (${history.length})</summary>
          ${history.map((h) => `
            <div style="margin-top:6px;">
              <div class="hint">Said this until ${escapeHtml(fmtDateTime(h.edited_at))}:</div>
              <div>${renderNoticeMarkup(h.previous_message)}</div>
            </div>
          `).join("")}
        </details>
      ` : "";
      const manageButtons = manage ? `
        <div class="btn-row" style="margin-top:8px;">
          <button class="btn btn-secondary" data-edit-notice="${n.id}" style="width:auto; padding:8px 16px;">✏️ Edit</button>
          <button class="btn btn-danger" data-delete-notice="${n.id}" style="width:auto; padding:8px 16px;">\u{1F5D1}️ Delete from history</button>
        </div>
      ` : "";
      body = `
        <div style="margin-top:6px; line-height:1.5;">${renderNoticeMarkup(n.message)}</div>
        ${historyHtml}
        ${manageButtons}
      `;
    }

    return `
      <div class="card">
        <div class="hint">${scope}  ·  ${escapeHtml(dtStr)}${activeTag}</div>
        ${body}
      </div>
    `;
  }

  function confirmDeleteHtml() {
    if (!s.pendingDelete) return "";
    const info = s.pendingDelete;
    return `
      <div class="modal-backdrop" id="rn-delete-backdrop">
        <div class="modal-sheet">
          <h3 style="text-align:center; margin-top:0;">⚠️ Delete This Notice?</h3>
          <div class="card">
            <div class="hint">${escapeHtml(info.scope)}  ·  ${escapeHtml(info.dtStr)}</div>
            <div style="margin-top:6px;">${renderNoticeMarkup(info.message)}</div>
          </div>
          <div class="hint" style="margin:10px 0;">This permanently removes this notice from the history for everyone. This cannot be undone.</div>
          <div class="btn-row">
            <button class="btn btn-danger" id="rn-confirm-delete-btn" ${s.deleteBusy ? "disabled" : ""}>${s.deleteBusy ? "Deleting…" : "Yes, delete"}</button>
            <button class="btn btn-secondary" id="rn-cancel-delete-btn">Cancel</button>
          </div>
        </div>
      </div>
    `;
  }

  function draw() {
    if (s.loading) {
      el.innerHTML = `<div class="centered"><div class="loading-spinner"></div></div>`;
      return;
    }

    const hasCustomRules = !!((s.leagueRow && s.leagueRow.custom_rules_text) || "").trim();

    el.innerHTML = `
      <h2>\u{1F4DC} Rules & Notices</h2>
      <p class="hint">How ${escapeHtml(currentLeague?.name || "this league")} works, plus a running history of every notice that's gone out.</p>
      ${s.error ? `<div class="error-msg">${escapeHtml(s.error)}</div>` : ""}

      ${hasCustomRules ? "" : `
        <h3 style="margin-top:4px;">\u{1F3C8} How This League Works</h3>
        <div class="card">${howLeagueWorksHtml()}</div>
      `}

      <h3>\u{1F4CB} League Rules</h3>
      <div class="card">${rulesSectionHtml()}</div>

      <h3>\u{1F4E2} Past Notices</h3>
      ${s.notices.length ? s.notices.map(noticeHtml).join("") : `<div class="hint">No notices have been posted yet.</div>`}

      ${confirmDeleteHtml()}
    `;

    wireEvents();
  }

  function wireEvents() {
    el.querySelector("#rn-rules-open-btn")?.addEventListener("click", () => {
      s.rulesEditing = true;
      s.rulesMsg = "";
      draw();
    });
    el.querySelector("#rn-rules-cancel-btn")?.addEventListener("click", () => {
      s.rulesEditing = false;
      s.rulesMsg = "";
      draw();
    });
    el.querySelector("#rn-rules-file")?.addEventListener("change", async (e) => {
      const f = e.target.files && e.target.files[0];
      if (!f) return;
      try {
        const text = await f.text();
        const ta = el.querySelector("#rn-rules-textarea");
        if (ta) ta.value = text;
      } catch (_) {
        /* non-critical -- user can still type it in */
      }
    });
    el.querySelector("#rn-rules-save-btn")?.addEventListener("click", onSaveRules);
    el.querySelector("#rn-rules-pdf-file")?.addEventListener("change", onUploadPdf);
    el.querySelector("#rn-rules-pdf-remove-btn")?.addEventListener("click", onRemovePdf);

    el.querySelectorAll("[data-edit-notice]").forEach((btn) => {
      btn.addEventListener("click", () => {
        s.editingNoticeId = Number(btn.dataset.editNotice);
        draw();
      });
    });
    el.querySelectorAll("[data-cancel-edit-notice]").forEach((btn) => {
      btn.addEventListener("click", () => {
        s.editingNoticeId = null;
        draw();
      });
    });
    el.querySelectorAll("[data-save-notice]").forEach((btn) => {
      btn.addEventListener("click", () => onSaveNotice(Number(btn.dataset.saveNotice)));
    });
    el.querySelectorAll("[data-delete-notice]").forEach((btn) => {
      btn.addEventListener("click", () => onRequestDelete(Number(btn.dataset.deleteNotice)));
    });

    el.querySelector("#rn-confirm-delete-btn")?.addEventListener("click", onConfirmDelete);
    el.querySelector("#rn-cancel-delete-btn")?.addEventListener("click", () => {
      s.pendingDelete = null;
      draw();
    });
  }

  async function onSaveRules() {
    const ta = el.querySelector("#rn-rules-textarea");
    const text = (ta?.value || "").trim();
    s.rulesSaving = true;
    s.rulesMsg = "";
    draw();
    try {
      const { error } = await supabase.rpc("update_league_rules", {
        p_league_id: currentLeague.id,
        p_custom_rules_text: text || null,
      });
      if (error) throw error;
      if (s.leagueRow) s.leagueRow.custom_rules_text = text;
      s.rulesEditing = false;
      s.rulesSaving = false;
      draw();
    } catch (e) {
      s.rulesSaving = false;
      s.rulesMsg = "Database error: " + (e.message || e);
      draw();
    }
  }

  // Uploads/replaces this league's rules PDF immediately on selection --
  // overwrites the fixed <league_id>/rules.pdf storage path (so no
  // cleanup of a previous file is needed) and saves its public URL via
  // update_league_rules_pdf. A cache-busting ?v= timestamp is appended
  // since Supabase's own public URL for a path is otherwise stable even
  // after the file underneath it changes, which would leave this (or
  // anyone else's) browser serving the stale previous PDF.
  async function onUploadPdf(e) {
    const f = e.target.files && e.target.files[0];
    if (!f) return;
    s.pdfBusy = true;
    s.pdfMsg = "Uploading…";
    draw();
    try {
      const path = `${currentLeague.id}/rules.pdf`;
      const { error: upErr } = await supabase.storage.from("league-rules-pdfs").upload(path, f, {
        contentType: "application/pdf", upsert: true,
      });
      if (upErr) throw upErr;
      const { data } = supabase.storage.from("league-rules-pdfs").getPublicUrl(path);
      const pdfUrl = `${data.publicUrl}?v=${Date.now()}`;
      const { error: rpcErr } = await supabase.rpc("update_league_rules_pdf", {
        p_league_id: currentLeague.id, p_rules_pdf_url: pdfUrl,
      });
      if (rpcErr) throw rpcErr;
      if (s.leagueRow) s.leagueRow.rules_pdf_url = pdfUrl;
      s.pdfBusy = false;
      s.pdfMsg = "";
      draw();
    } catch (err) {
      s.pdfBusy = false;
      s.pdfMsg = "PDF upload failed: " + (err.message || err);
      draw();
    }
  }

  async function onRemovePdf() {
    s.pdfBusy = true;
    draw();
    try {
      try {
        await supabase.storage.from("league-rules-pdfs").remove([`${currentLeague.id}/rules.pdf`]);
      } catch (_) {
        /* non-critical -- worst case an orphaned object sits in storage */
      }
      const { error } = await supabase.rpc("update_league_rules_pdf", {
        p_league_id: currentLeague.id, p_rules_pdf_url: null,
      });
      if (error) throw error;
      if (s.leagueRow) s.leagueRow.rules_pdf_url = null;
      s.pdfBusy = false;
      draw();
    } catch (err) {
      s.pdfBusy = false;
      s.pdfMsg = "Couldn't remove the PDF: " + (err.message || err);
      draw();
    }
  }

  function findNotice(id) {
    return s.notices.find((n) => n.id === id);
  }

  async function onSaveNotice(id) {
    const notice = findNotice(id);
    if (!notice) return;
    const ta = el.querySelector("#rn-notice-edit-text");
    const text = (ta?.value || "").trim();
    if (!text) return;

    s.noticeSaving = true;
    draw();
    try {
      const { error: editErr } = await supabase.from("admin_notice_edits").insert({
        notice_id: id, previous_message: notice.message, edited_by: user.id,
      });
      if (editErr) throw editErr;
      const { error: updErr } = await supabase.from("admin_notices").update({ message: text }).eq("id", id);
      if (updErr) throw updErr;

      // Keep local state in sync without a full reload -- push the old
      // message onto this notice's history (newest-first, same order the
      // batched fetch returns) and swap in the new one.
      (s.editsByNotice[id] ||= []).unshift({ previous_message: notice.message, edited_at: new Date().toISOString() });
      notice.message = text;
      s.editingNoticeId = null;
      s.noticeSaving = false;
      draw();
    } catch (e) {
      s.noticeSaving = false;
      s.error = "Couldn't save that edit: " + (e.message || e);
      draw();
    }
  }

  function onRequestDelete(id) {
    const notice = findNotice(id);
    if (!notice) return;
    const isAppWide = notice.league_id == null;
    s.pendingDelete = {
      id, message: notice.message,
      scope: isAppWide ? "\u{1F310} App-Wide" : "\u{1F3C8} This League",
      dtStr: fmtDateTime(notice.created_at),
    };
    draw();
  }

  async function onConfirmDelete() {
    if (!s.pendingDelete) return;
    const id = s.pendingDelete.id;
    s.deleteBusy = true;
    draw();
    try {
      const { error } = await supabase.from("admin_notices").delete().eq("id", id);
      if (error) throw error;
      s.notices = s.notices.filter((n) => n.id !== id);
      delete s.editsByNotice[id];
      s.pendingDelete = null;
      s.deleteBusy = false;
      draw();
    } catch (e) {
      s.deleteBusy = false;
      s.error = "Couldn't delete that notice: " + (e.message || e);
      s.pendingDelete = null;
      draw();
    }
  }

  async function load() {
    try {
      const [{ data: leagueRow }, { data: season }, { data: memberRows }] = await Promise.all([
        supabase.from("leagues").select("name, tiebreaker_rules, custom_rules_text").eq("id", currentLeague.id).maybeSingle(),
        supabase.from("seasons").select("*").eq("league_id", currentLeague.id).eq("is_current", true).maybeSingle(),
        supabase.from("league_members").select("paid, free_play").eq("league_id", currentLeague.id),
      ]);
      s.leagueRow = leagueRow || null;
      s.season = season || null;
      s.players = memberRows || [];

      s.tbGameByMethod = {};
      if (s.season && s.leagueRow && (s.leagueRow.tiebreaker_rules || []).length) {
        const { data: tbRows } = await supabase
          .from("season_tiebreaker_games")
          .select("method, games(display_text, week_number)")
          .eq("season_id", s.season.id);
        for (const r of tbRows || []) {
          if (r.games) s.tbGameByMethod[r.method] = r.games;
        }
      }

      const leagueId = currentLeague.id;
      const orFilter = `league_id.is.null,league_id.eq.${leagueId}`;
      const { data: notices } = await supabase.from("admin_notices")
        .select("id, league_id, message, active, created_at")
        .or(orFilter)
        .order("created_at", { ascending: false });
      s.notices = notices || [];

      s.editsByNotice = {};
      if (s.notices.length) {
        const { data: editRows } = await supabase.from("admin_notice_edits")
          .select("notice_id, previous_message, edited_at")
          .in("notice_id", s.notices.map((n) => n.id))
          .order("edited_at", { ascending: false });
        for (const e of editRows || []) {
          (s.editsByNotice[e.notice_id] ||= []).push(e);
        }
      }

      s.loading = false;
      draw();
    } catch (e) {
      s.loading = false;
      s.error = e.message || "Couldn't load rules & notices.";
      draw();
    }
  }

  load();
  draw();
}
