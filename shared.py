# Small helpers duplicated -- with small, accumulated drift -- across app.py
# and every page under pages/. Each page keeps its own `supabase` client
# and already has its own CURRENT_LEAGUE_ID/user id in scope by the time it
# needs one of these, so every function here takes whatever it needs as an
# explicit argument instead of assuming a global or importing/creating a
# second supabase client of its own. Most pages wrap these in a tiny local
# function that already knows its own supabase/CURRENT_LEAGUE_ID, so none
# of their existing call sites had to change when this module was split out.

import json
import streamlit as st
import streamlit.components.v1 as components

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
    """Given a season row (buyin_amount/payout_mode/payout_pct_1/2/3) and
    this league's roster (as returned by get_league_players, each with a
    "paid" key), works out the pool's current total, what it'd be if
    everyone paid, and the dollar amount each payout place is worth right
    now. Returns None if this season isn't tracking a pool at all (no
    buy-in amount set) -- callers should hide the pool box in that case
    rather than show a $0 one.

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
        places = [
            ("1st", float(season.get("payout_pct_1") or 0)),
            ("2nd", float(season.get("payout_pct_2") or 0)),
            ("3rd", float(season.get("payout_pct_3") or 0)),
        ]
    elif mode == "top_2":
        places = [
            ("1st", float(season.get("payout_pct_1") or 0)),
            ("2nd", float(season.get("payout_pct_2") or 0)),
        ]
    else:
        places = [("1st", 100.0)]

    # Each payout entry carries both the percentage and the dollar amount
    # it's currently worth, so callers can show "1st: 75% ($600.00)"
    # instead of just the dollar figure.
    payouts = [(label, pct, round(collected * pct / 100, 2)) for label, pct in places]

    return {
        "buyin": buyin,
        "paid_count": paid_count,
        "total_count": total_count,
        "free_play_count": free_play_count,
        "collected": collected,
        "target": target,
        "mode": mode,
        "payouts": payouts,
    }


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
