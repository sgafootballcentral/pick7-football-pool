# Small helpers duplicated -- with small, accumulated drift -- across app.py
# and every page under pages/. Each page keeps its own `supabase` client
# and already has its own CURRENT_LEAGUE_ID/user id in scope by the time it
# needs one of these, so every function here takes whatever it needs as an
# explicit argument instead of assuming a global or importing/creating a
# second supabase client of its own. Most pages wrap these in a tiny local
# function that already knows its own supabase/CURRENT_LEAGUE_ID, so none
# of their existing call sites had to change when this module was split out.

import io
import json
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import streamlit as st
import streamlit.components.v1 as components
import pypdf

# Query-param / localStorage keys used to restore a session across a
# browser refresh (see remember_session_in_browser / forget_session_in_browser
# below, and app.py's own read of these on load).
REMEMBER_AT_KEY = "pick7_remember_at"
REMEMBER_RT_KEY = "pick7_remember_rt"


def remember_session_in_browser(access_token, refresh_token):
    """Stashes the current Supabase session in the browser's localStorage so
    a refresh (or a bookmark/revisit) can restore it without forcing a
    re-login. Fire-and-forget -- the injected script swallows its own
    errors since a failure here should never break the page."""
    components.html(f"""
        <script>
        try {{
            localStorage.setItem({json.dumps(REMEMBER_AT_KEY)}, {json.dumps(access_token)});
            localStorage.setItem({json.dumps(REMEMBER_RT_KEY)}, {json.dumps(refresh_token)});
        }} catch (e) {{}}
        </script>
    """, height=0)


def forget_session_in_browser():
    """The sign-out counterpart to remember_session_in_browser -- clears
    whatever was stashed so a refresh after logout doesn't silently log the
    user back in."""
    components.html(f"""
        <script>
        try {{
            localStorage.removeItem({json.dumps(REMEMBER_AT_KEY)});
            localStorage.removeItem({json.dumps(REMEMBER_RT_KEY)});
        }} catch (e) {{}}
        </script>
    """, height=0)


def get_current_season(supabase, league_id):
    """The full seasons row with is_current=true for this league (id,
    pick_count_mode, pick_count_exact, sync_leagues, season_weeks,
    default_lock_offset_minutes, ...). Every games/picks read needs the id
    -- week numbers repeat across seasons (a new season starts back at Week
    1), so a read keyed only on week_number would otherwise silently pull
    in another season's games/picks too, the moment a second season exists.
    "Current" is per-league (seasons.league_id), not global, so a league_id
    is required -- without it this could silently resolve to some OTHER
    league's current season. Deliberately not cached: a season rollover
    mid-session should never leave a read pointed at the outgoing season."""
    try:
        resp = (
            supabase.table("seasons").select("*")
            .eq("league_id", league_id).eq("is_current", True).limit(1).execute()
        )
        rows = resp.data or []
        return rows[0] if rows else None
    except Exception:
        return None


def get_current_season_id(supabase, league_id):
    """Just the id of the current season for this league -- the same
    answer as get_current_season(supabase, league_id)["id"], but without
    pulling every other column when only the id is needed (which is most
    call sites)."""
    try:
        resp = (
            supabase.table("seasons").select("id")
            .eq("league_id", league_id).eq("is_current", True).limit(1).execute()
        )
        rows = resp.data or []
        return rows[0]["id"] if rows else None
    except Exception:
        return None


def get_user_leagues(supabase, user_id):
    """Every league this user belongs to, with their role in each
    (league_members joined to leagues). Powers the league switcher -- a
    user who belongs to just one league never sees it at all."""
    try:
        resp = (
            supabase.table("league_members")
            .select("league_id, role, leagues(id, name, invite_code)")
            .eq("user_id", user_id).execute()
        )
        rows = resp.data or []
        return [
            {
                "id": r["leagues"]["id"],
                "name": r["leagues"]["name"],
                "invite_code": r["leagues"]["invite_code"],
                "role": r["role"],
            }
            for r in rows if r.get("leagues")
        ]
    except Exception:
        return []


def is_global_super_admin(supabase, user_id):
    """The original, single global admin flag -- a super-admin is admin of
    every league automatically. Gates account-wide tools (create a league,
    see every league's roster) separately from ordinary per-league admin."""
    try:
        resp = supabase.table("league_users").select("role").eq("id", user_id).execute()
        return bool(resp.data) and resp.data[0].get("role") == "admin"
    except Exception:
        return False


def is_league_admin(supabase, league_id, user_id):
    """Mirrors the is_league_admin() SQL function: a global super-admin, or
    this specific league's own league_members admin."""
    if is_global_super_admin(supabase, user_id):
        return True
    try:
        member_resp = (
            supabase.table("league_members").select("role")
            .eq("league_id", league_id).eq("user_id", user_id).execute()
        )
        return bool(member_resp.data) and member_resp.data[0].get("role") == "admin"
    except Exception:
        return False


def fetch_all_rows(query_fn, page_size=1000):
    """Pages through a Supabase query in page_size-row batches via
    .range() -- PostgREST silently caps a select at 1000 rows regardless
    of how it's filtered, so anything that could plausibly exceed that
    (a season's picks, a league's chat messages, ...) needs to page
    through instead of trusting a single select() to return everything.
    Mirrors docs/js/leaderboard.js's fetchAllRows, generalized: that one's
    hardcoded to an .eq("season_id", ...) filter, but the same callers on
    the Python side also need to page a plain .in_("game_id", ...) filter
    and a .eq("league_id", ...) filter, so this takes a zero-arg query_fn
    that returns a FRESH query builder (supabase.table(...).select(...)
    .eq(...)/.in_(...)/...) each call -- fresh because the same builder
    object can't have .range() applied to it twice with different
    bounds. Example: fetch_all_rows(lambda: supabase.table("picks")
    .select("*").eq("season_id", season_id))."""
    rows = []
    offset = 0
    while True:
        batch = query_fn().range(offset, offset + page_size - 1).execute().data or []
        rows.extend(batch)
        if len(batch) < page_size:
            break
        offset += page_size
    return rows


def get_league_players(supabase, league_id, order_by=None):
    """All players on this league's roster (league_members joined to
    players), replacing a bare, unscoped players-table read now that there
    can be more than one league. order_by, given as a players column name,
    sorts the result client-side.

    paid/payment_method/payment_method_other live on league_members, not on
    players -- a player's payment status is specific to one league's buy-in,
    not a fact about them globally. (Before this, those three columns were
    still on players and shared by a player across every league they
    belonged to, so marking someone paid in one league silently marked them
    paid everywhere else too -- reported 2026-12-10.) Merged into each
    returned dict here so every existing call site -- which already expects
    a flat dict with "paid" on it -- keeps working unchanged."""
    try:
        resp = (
            supabase.table("league_members")
            .select("paid, payment_method, payment_method_other, free_play, players(*)")
            .eq("league_id", league_id).execute()
        )
        rows = resp.data or []
        players_list = []
        for r in rows:
            pl = r.get("players")
            if not pl:
                continue
            players_list.append({
                **pl,
                "paid": r.get("paid"),
                "payment_method": r.get("payment_method"),
                "payment_method_other": r.get("payment_method_other"),
                "free_play": r.get("free_play"),
            })
        if order_by:
            players_list.sort(key=lambda pl: (pl.get(order_by) or "").lower())
        return players_list
    except Exception:
        return []


def compute_pool_summary(season, players):
    """Given a season row (buyin_amount/payout_mode/payout_type_1/2/3/
    payout_pct_1/2/3/payout_flat_1/2/3) and this league's roster (as
    returned by get_league_players, each with a "paid" key), works out the
    pool's current total, what it'd be if everyone paid, and the dollar
    amount each payout place is worth both right now (against what's
    actually collected) and at a full pool (against every player paying).
    Returns None if this season isn't tracking a pool at all (no buy-in
    amount set) -- callers should hide the pool box in that case rather
    than show a $0 one.

    Each place is independently either a straight percentage of the pool
    or a flat dollar amount (payout_type_N) -- a flat place always pays
    exactly that amount, even if the pool hasn't fully collected yet, and
    the percentage places split 100% of whatever's left over after every
    flat place's amount is subtracted, not 100% of the whole pool. A
    season predating payout_type_N (every row before this feature) has
    None there, which this treats as "pct" -- its existing payout_pct_N
    values keep meaning exactly what they always did.

    Recomputed fresh from live data every call rather than stored anywhere,
    so it's always in sync with whoever's marked paid right now -- there's
    nothing to go stale."""
    if not season:
        return None
    buyin = season.get("buyin_amount")
    if not buyin:
        return None
    buyin = float(buyin)
    # A free-play entry is on the roster and plays for standings, but never
    # owes (or gets credited with paying) a buy-in -- counting it here would
    # overstate the pool by one buy-in per comped player.
    paying_players = [p for p in players if not p.get("free_play")]
    free_play_count = len(players) - len(paying_players)
    paid_count = sum(1 for p in paying_players if p.get("paid"))
    total_count = len(paying_players)
    collected = round(buyin * paid_count, 2)
    target = round(buyin * total_count, 2)

    mode = season.get("payout_mode") or "winner_take_all"
    if mode == "top_3":
        place_indices = [("1st", 1), ("2nd", 2), ("3rd", 3)]
    elif mode == "top_2":
        place_indices = [("1st", 1), ("2nd", 2)]
    else:
        place_indices = [("1st", 1)]

    place_defs = []
    for label, idx in place_indices:
        ptype = season.get(f"payout_type_{idx}") or "pct"
        if ptype == "flat":
            place_defs.append({"label": label, "type": "flat", "value": float(season.get(f"payout_flat_{idx}") or 0)})
        else:
            place_defs.append({"label": label, "type": "pct", "value": float(season.get(f"payout_pct_{idx}") or 0)})

    # Validation lives with the caller (it's a UI concern -- warn, don't
    # block), but both pieces it needs are computed once here: the total
    # of just the percentage places (should add up to 100), and whether
    # there are any percentage places to even check.
    pct_total = sum(p["value"] for p in place_defs if p["type"] == "pct")
    has_pct_places = any(p["type"] == "pct" for p in place_defs)
    has_flat_places = any(p["type"] == "flat" for p in place_defs)

    def payouts_for(pool_amount):
        flat_total = sum(p["value"] for p in place_defs if p["type"] == "flat")
        remainder = max(pool_amount - flat_total, 0.0)
        out = []
        for p in place_defs:
            if p["type"] == "flat":
                amt = round(p["value"], 2)
            else:
                amt = round(remainder * p["value"] / 100, 2)
            # What share of the OVERALL pool this place's dollar amount
            # actually comes to -- for a flat place this can be any
            # number, and for a percentage place it is NOT the same as
            # its configured percentage once flat places have carved
            # money out first (that configured value is a share of the
            # remainder, not of the whole pool) -- e.g. "1st: 100%" of a
            # $500 remainder is really only ~91% of a $550 pool once a
            # flat 2nd place has taken its $50. Only meaningful once
            # there's a nonzero pool to compare against.
            pct_of_pool = round(amt / pool_amount * 100, 2) if pool_amount > 0 else None
            out.append({
                "label": p["label"], "type": p["type"], "value": p["value"], "amount": amt,
                "pct_of_pool": pct_of_pool,
            })
        return out

    return {
        "buyin": buyin,
        "paid_count": paid_count,
        "total_count": total_count,
        "free_play_count": free_play_count,
        "collected": collected,
        "target": target,
        "mode": mode,
        # Each a list of {label, type ("pct"|"flat"), value, amount} --
        # "now" is worth against collected, "full" against target.
        "payouts_now": payouts_for(collected),
        "payouts_full": payouts_for(target),
        "pct_total": pct_total,
        "has_pct_places": has_pct_places,
        "has_flat_places": has_flat_places,
    }


def format_payout_bits(payouts):
    """Turns one of compute_pool_summary's payouts_now/payouts_full lists
    into the "1st 91% ($500.00)  ·  2nd 9% ($50.00)" string shown on every
    page with a pool breakdown. The percentage shown for EVERY place is
    its actual share of the overall pool (amount / pool total), not a
    percentage place's configured split -- those two only match when
    there's no flat place carving money out first, so a 1st place
    configured as "100% of what's left" reads as "91%" once a flat 2nd
    place has taken its cut, rather than the misleading "100%". A flat
    place reads "$50.00 flat (9%)" instead, same idea, and either kind
    drops the percentage when the pool is $0, since a share of nothing
    isn't meaningful (percentage places then fall back to their
    configured split, the only number left to show)."""
    bits = []
    for p in payouts:
        if p["type"] == "flat":
            pct_bit = f" ({p['pct_of_pool']:g}%)" if p.get("pct_of_pool") is not None else ""
            bits.append(f"{p['label']} ${p['value']:,.2f} flat{pct_bit}")
        else:
            pct = p["pct_of_pool"] if p.get("pct_of_pool") is not None else p["value"]
            bits.append(f"{p['label']} {pct:g}% (${p['amount']:,.2f})")
    return "  \u00b7  ".join(bits)


# Tiebreaker chain: leagues.tiebreaker_rules is an ordered list of up to 3
# methods, tried in order until a tie breaks; an empty list means "no
# tiebreaker" -- tied players share a place, exactly today's behavior.
# Single source of truth shared by the Admin page's Create/Edit League
# forms AND the Rules & Notices page's auto-generated "how this league
# works" summary, so they can never drift apart on labels/descriptions.
TIEBREAKER_LABELS = {
    "head_to_head": "🤝 Head-to-Head Record",
    "margin": "📊 Cumulative Spread Margin",
    "score_guess": "🎯 Score-Guess Game",
    "exact_score_guess": "🔢 Exact Team Scores",
}
TIEBREAKER_DESCRIPTIONS = {
    None: "Ties aren't broken by this step — tied players stay tied and share the placement.",
    "head_to_head": "Among the tied players, whoever won more of the games where their picks against each other were different.",
    "margin": "Whoever beat the spread by the most points in total, added up across every graded pick all season.",
    "score_guess": "Whoever's single guess at a designated game's combined final score lands closest, among players still tied.",
    "exact_score_guess": "Whoever's guess at a designated game's two team scores (not just the total) lands closest overall, among players still tied.",
}
TIEBREAKER_NONE_LABEL = "— Don't use —"


# ---------------------------------------------------------------------
# League Rules PDF attachment -- a league admin can attach a PDF (in
# addition to the plain custom_rules_text above) from the Rules & Notices
# page or Admin's Edit League panel. One PDF per league, stored at a
# FIXED storage path (league-rules-pdfs/<league_id>/rules.pdf) so
# re-uploading overwrites in place rather than piling up orphaned files.
# ---------------------------------------------------------------------

def extract_pdf_text(file_bytes):
    """Pulls the plain text out of an uploaded PDF (every page, joined
    with blank lines) to prefill a rules text_area -- lossy (drops all
    layout/formatting/images), but lets an admin start from whatever they
    already have as a PDF instead of retyping it by hand. Returns "" if
    the PDF has no extractable text (e.g. a scanned image with no text
    layer) rather than raising, so callers can show a clear message and
    fall back to just attaching the file."""
    try:
        reader = pypdf.PdfReader(io.BytesIO(file_bytes))
        pages_text = [(page.extract_text() or "").strip() for page in reader.pages]
        return "\n\n".join(t for t in pages_text if t)
    except Exception:
        return ""


def upload_league_rules_pdf(supabase, league_id, file_bytes):
    """Uploads an admin's PDF for this league's rules to the fixed
    <league_id>/rules.pdf path in the league-rules-pdfs bucket (upsert,
    so a re-upload replaces it in place). Returns the public URL to save
    via update_league_rules_pdf, with a cache-busting ?v=<timestamp>
    query param -- Supabase's own public URL for a given path is
    otherwise stable even after the file underneath it changes, which
    would leave browsers/CDNs serving the stale previous PDF."""
    path = f"{league_id}/rules.pdf"
    supabase.storage.from_("league-rules-pdfs").upload(
        path, file_bytes, {"content-type": "application/pdf", "upsert": "true"},
    )
    base_url = supabase.storage.from_("league-rules-pdfs").get_public_url(path)
    return f"{base_url}?v={int(time.time())}"


def remove_league_rules_pdf(supabase, league_id):
    """Clears a league's attached rules PDF -- best-effort storage
    cleanup (the object at its fixed path) plus the DB column that
    points the Rules & Notices page/app at it. Safe to call even if
    nothing was ever uploaded."""
    try:
        supabase.storage.from_("league-rules-pdfs").remove([f"{league_id}/rules.pdf"])
    except Exception:
        pass  # non-critical -- worst case an orphaned object sits in storage
    supabase.rpc("update_league_rules_pdf", {
        "p_league_id": league_id, "p_rules_pdf_url": None,
    }).execute()


def render_rules_pdf_manager(supabase, league_id, text_key, current_pdf_url):
    """The PDF half of League Rules editing -- shown alongside the plain
    custom_rules_text text_area (same text_key render_text_file_uploader
    already fills from a .txt/.md upload). Shows a "View" link + "Remove"
    button for whatever PDF is currently attached (if any), plus an
    uploader to attach or replace one. A new PDF is uploaded/saved
    IMMEDIATELY on selection (not deferred to the caller's own "Save"
    button, since there's no separate "save the file" step the way
    there is for the plain-text box) and its extracted text -- if any --
    is dropped into text_key the same way a .txt/.md upload fills it, so
    there's something to review/edit even though the PDF's own formatting
    isn't editable. Caller must call this BEFORE instantiating the
    text_area for text_key, same ordering constraint render_text_file_uploader
    already has."""
    if current_pdf_url:
        col_view, col_remove = st.columns([3, 1])
        with col_view:
            st.link_button("📄 View Current Rules PDF", current_pdf_url)
        with col_remove:
            if st.button("🗑️ Remove PDF", key=f"rules_pdf_remove_{league_id}"):
                try:
                    remove_league_rules_pdf(supabase, league_id)
                    st.rerun()
                except Exception as e:
                    st.error(f"Couldn't remove the PDF: {e}")

    uploaded_pdf = st.file_uploader(
        "Or attach a PDF (saved as a downloadable file immediately; its text -- if any -- also fills the box above):",
        type=["pdf"], key=f"rules_pdf_upload_{league_id}",
    )
    if uploaded_pdf is not None:
        applied_key = f"rules_pdf_upload_{league_id}_applied"
        sig = (uploaded_pdf.name, uploaded_pdf.size)
        if st.session_state.get(applied_key) != sig:
            try:
                file_bytes = uploaded_pdf.read()
                pdf_url = upload_league_rules_pdf(supabase, league_id, file_bytes)
                supabase.rpc("update_league_rules_pdf", {
                    "p_league_id": league_id, "p_rules_pdf_url": pdf_url,
                }).execute()
                extracted = extract_pdf_text(file_bytes)
                if extracted:
                    st.session_state[text_key] = extracted
                st.session_state[applied_key] = sig
                st.rerun()
            except Exception as e:
                st.error(f"PDF upload failed: {e}")


def derive_home_away_names(game):
    """Returns (home_team_name, away_team_name) for a games row -- used
    to label the exact-team-score tiebreaker guess inputs. Prefers
    favorite_team/underdog_team/favorite_team_home, which are set
    whenever the game was synced/created with a spread (see the
    Admin page's game-sync code); falls back to parsing display_text,
    which is always formatted as "{away} at {home}" for the rare game
    missing favorite/underdog data. Returns (None, None) if neither is
    available -- callers should fall back to generic "home team"/"away
    team" labels in that case."""
    if not game:
        return None, None
    fav = game.get("favorite_team")
    und = game.get("underdog_team")
    fav_home = game.get("favorite_team_home")
    if fav and und and fav_home is not None:
        return (fav, und) if fav_home else (und, fav)
    dt = game.get("display_text") or ""
    if " at " in dt:
        away, home = dt.split(" at ", 1)
        return home.strip(), away.strip()
    return None, None


def render_text_file_uploader(key_prefix, text_key):
    """Renders a small 'upload a .txt/.md file' control that fills in a
    text_area instead of typing it by hand -- used for the League Rules
    text, which can run long enough that pasting from a file beats
    retyping it. MUST be called BEFORE the text_area with key=text_key is
    instantiated: it works by seeding st.session_state[text_key] and
    rerunning, and Streamlit refuses to change a widget's session_state
    value after that widget has already been created in the same run.

    Only applies a given upload ONCE (tracked by filename+size under
    f"{key_prefix}_upload_applied") rather than every rerun -- since
    Streamlit keeps re-delivering the same UploadedFile object on every
    rerun for as long as that file stays selected in the widget, applying
    it unconditionally would silently stomp on anything the admin typed
    into the text area afterward, making it feel read-only until they
    removed the file."""
    uploaded = st.file_uploader(
        "Or upload a .txt/.md file to fill this in:", type=["txt", "md"], key=f"{key_prefix}_upload",
    )
    if uploaded is not None:
        applied_key = f"{key_prefix}_upload_applied"
        sig = (uploaded.name, uploaded.size)
        if st.session_state.get(applied_key) != sig:
            try:
                file_text = uploaded.read().decode("utf-8", errors="replace")
            except Exception:
                file_text = ""
            st.session_state[text_key] = file_text
            st.session_state[applied_key] = sig
            st.rerun()


def md_hard_breaks(text):
    """Turns every line break an admin typed into an actually-visible line
    break when rendered through st.write/st.markdown/st.info. Streamlit's
    markdown renderer treats a single trailing newline as a soft break --
    collapsed to a space, same as plain CommonMark -- and only shows a
    real line break for a line ending in two-or-more spaces, or a blank
    line between paragraphs. Someone typing a multi-line notice
    reasonably expects every Enter they pressed to show up as a new
    line, so this normalizes line endings and forces a hard break after
    each one. Bold/italic/bullets/etc. still render as ordinary markdown
    -- this only touches line-break behavior. Mirrored on the PWA side
    by renderNoticeMarkup() in docs/js/app.js so a notice looks the same
    on the website and in the app."""
    if not text:
        return text
    return text.replace("\r\n", "\n").replace("\n", "  \n")


# ---------------------------------------------------------------------
# League Notice / App-Wide Notice posting -- shared by Admin's "League
# Notice" (Picks tab, per-league) and "App-Wide Notice" (Leagues tab,
# super-admin, league_id=None) sections. Both are otherwise identical:
# one active admin_notices row at a time per scope, posting a new one
# deactivates whatever was up before (active=False, never deleted, so
# Rules & Notices' history stays intact) and inserts a fresh row.
#
# Two optional timing controls, added on top of that existing behavior:
#   show_at (nullable) -- when the notice should first become visible.
#     NULL means immediately, which is every row from before this
#     feature existed, so nothing already posted changes behavior.
#   expires_at (nullable) -- when it should stop being visible. NULL
#     means it stays up until an admin removes it, same as today.
# Both are enforced at READ time by the three places that show notices
# to players (docs/js/app.js's checkAdminNotices, its iOS mirror, and
# app.py's matching dialog), which filter on show_at/expires_at against
# the viewer's own clock -- there's no cron job flipping `active` off on
# a timer, a scheduled-but-not-yet-shown or already-expired row simply
# stops matching those queries.
# ---------------------------------------------------------------------

def render_notice_poster(supabase, user_id, league_id, key_prefix, empty_caption="No notice currently posted."):
    """Renders the status display + post/schedule form for one notice
    scope. league_id=None means the app-wide notice (super-admin only);
    any other value scopes to that league's own notice. key_prefix must
    be unique per call on a page (e.g. "league_notice"/"appwide_notice")
    so the two copies' widget keys don't collide when both are present.
    """
    try:
        _query = supabase.table("admin_notices").select("*").eq("active", True)
        _query = _query.is_("league_id", "null") if league_id is None else _query.eq("league_id", league_id)
        notice_row = _query.order("created_at", desc=True).limit(1).maybe_single().execute().data
    except Exception:
        notice_row = None

    now_utc = datetime.now(timezone.utc)

    def _fmt_et(iso_str):
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00")).astimezone(ZoneInfo("America/New_York"))
        return dt.strftime("%a %m/%d %I:%M %p ET").replace(" 0", " ")

    is_scheduled = False
    is_expired = False
    if notice_row:
        show_at = notice_row.get("show_at")
        expires_at = notice_row.get("expires_at")
        is_scheduled = bool(show_at) and datetime.fromisoformat(show_at.replace("Z", "+00:00")) > now_utc
        # expires_at only takes a row out of what players see (enforced at
        # read time, see checkAdminNotices in app.js / app.py's matching
        # query) -- nothing flips `active` off on a timer, so a notice can
        # sit here as "active" long after it's actually stopped showing.
        # Flag that case explicitly rather than letting it look live.
        is_expired = (
            bool(expires_at) and not is_scheduled
            and datetime.fromisoformat(expires_at.replace("Z", "+00:00")) <= now_utc
        )
        expiry_bit = f", up through {_fmt_et(expires_at)}" if expires_at else " (up indefinitely, until removed)"
        _msg = md_hard_breaks(notice_row["message"])
        if is_scheduled:
            st.info(
                f"⏳ **Scheduled** to post {_fmt_et(show_at)}{expiry_bit} (not visible to players yet): "
                f'"{_msg}"'
            )
            _remove_label = "Cancel scheduled notice"
        elif is_expired:
            st.warning(
                f"⌛ **Expired** {_fmt_et(expires_at)} -- no longer shown to players. "
                f'Posted {_fmt_et(notice_row["created_at"])}: "{_msg}"'
            )
            _remove_label = "Clear expired notice"
        else:
            st.info(f'📢 Posted {_fmt_et(notice_row["created_at"])}{expiry_bit}: "{_msg}"')
            _remove_label = "Remove notice"
        if st.button(_remove_label, key=f"{key_prefix}_remove"):
            supabase.table("admin_notices").update({"active": False}).eq("id", notice_row["id"]).execute()
            st.success("Scheduled notice canceled." if is_scheduled else "Notice removed.")
            st.rerun()
    else:
        st.caption(f"⚪ {empty_caption}")

    st.markdown("**Post / change the notice:**")
    new_msg = st.text_area(
        "Message", key=f"{key_prefix}_text",
        value=notice_row["message"] if notice_row else "",
    )

    schedule_it = st.checkbox(
        "⏰ Schedule this for later (instead of posting immediately)", key=f"{key_prefix}_schedule_toggle",
    )
    show_at_utc = None
    if schedule_it:
        _default_dt = datetime.now(ZoneInfo("America/New_York")) + timedelta(days=1)
        col_date, col_time = st.columns(2)
        with col_date:
            _sched_date = st.date_input("Post date", value=_default_dt.date(), key=f"{key_prefix}_post_date")
        with col_time:
            _sched_time = st.time_input(
                "Post time", value=_default_dt.time().replace(second=0, microsecond=0), key=f"{key_prefix}_post_time",
            )
        st.caption("Eastern time. The notice won't show to any player until this moment.")
        _show_at_local = datetime.combine(_sched_date, _sched_time).replace(tzinfo=ZoneInfo("America/New_York"))
        show_at_utc = _show_at_local.astimezone(timezone.utc)

    expire_it = st.checkbox(
        "⏳ Automatically take this down after it's been up for a while", key=f"{key_prefix}_duration_toggle",
    )
    duration_delta = None
    if expire_it:
        col_amount, col_unit = st.columns([1, 2])
        with col_amount:
            _dur_amount = st.number_input(
                "Keep it up for", min_value=1, value=3, step=1,
                key=f"{key_prefix}_duration_amount", label_visibility="collapsed",
            )
        with col_unit:
            _dur_unit = st.selectbox(
                "Unit", ["Hours", "Days", "Weeks"], index=1,
                key=f"{key_prefix}_duration_unit", label_visibility="collapsed",
            )
        duration_delta = timedelta(**{_dur_unit.lower(): _dur_amount})
        st.caption(
            "Counts from whenever the notice actually starts showing -- right now if posting immediately, "
            "or from the scheduled post time above if you set one. Leave this unchecked and it stays up "
            "until you remove it yourself, same as today."
        )

    st.caption("Posting (now or scheduled) replaces whatever's currently up or scheduled for this scope.")
    _post_label = "⏰ Schedule Notice" if schedule_it else "📢 Post Notice"
    if st.button(_post_label, key=f"{key_prefix}_post", type="primary"):
        if not new_msg.strip():
            st.error("Message can't be empty.")
        else:
            _effective_show_at = show_at_utc or now_utc
            _expires_at_utc = (_effective_show_at + duration_delta) if duration_delta else None

            _deact = supabase.table("admin_notices").update({"active": False}).eq("active", True)
            _deact = _deact.is_("league_id", "null") if league_id is None else _deact.eq("league_id", league_id)
            _deact.execute()

            supabase.table("admin_notices").insert({
                "league_id": league_id, "message": new_msg.strip(), "created_by": user_id,
                "show_at": show_at_utc.isoformat() if show_at_utc else None,
                "expires_at": _expires_at_utc.isoformat() if _expires_at_utc else None,
            }).execute()
            st.success("Notice scheduled." if schedule_it else "Notice posted.")
            st.rerun()
