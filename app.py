import streamlit as st
import streamlit.components.v1 as components
import requests
import io
import json
from urllib.parse import parse_qs
from streamlit_autorefresh import st_autorefresh
from supabase import create_client, Client
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, PatternFill
from openpyxl.utils import get_column_letter
from reportlab.lib.pagesizes import letter, landscape
from reportlab.lib.units import inch
from reportlab.lib import colors
from reportlab.pdfgen import canvas as pdf_canvas
from reportlab.pdfbase import pdfmetrics
from conferences import team_matches_query
from shared import (
    REMEMBER_AT_KEY, REMEMBER_RT_KEY,
    remember_session_in_browser, forget_session_in_browser,
    get_current_season as _shared_get_current_season,
    get_user_leagues as _shared_get_user_leagues,
    is_league_admin as _shared_is_league_admin,
    md_hard_breaks,
    derive_home_away_names,
)

# 1. Connection and Secrets Verification
SUPABASE_URL = st.secrets.get("SUPABASE_URL")
SUPABASE_KEY = st.secrets.get("SUPABASE_KEY")

if not SUPABASE_URL or not SUPABASE_KEY:
    st.error("Missing critical Supabase connection variables in Streamlit Secrets.")
    st.stop()

supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)


def get_current_season(league_id):
    return _shared_get_current_season(supabase, league_id)


def get_user_leagues(user_id):
    return _shared_get_user_leagues(supabase, user_id)


def is_league_admin(league_id, user_id):
    return _shared_is_league_admin(supabase, league_id, user_id)

# "Remember me" persistence -- keeps a logged-in session across a full
# close-and-reopen of the tab/PWA, not just within one still-open browser
# tab. Streamlit's own session_state only lives as long as that one tab's
# live connection to the server, so without this, closing the tab, the
# app going idle, or reopening later always meant a fresh login even
# though the underlying Supabase refresh token was still perfectly valid.
# Uses the exact same components.html() + window.top.location redirect
# trick already used above for the password-recovery link and the PWA's
# admin SSO handoff -- localStorage lives in the real page's origin, not
# the sandboxed iframe components.html() renders into, so the only way to
# get a value from there back into Python is to round-trip it through the
# URL like those other two flows already do. remember_session_in_browser /
# forget_session_in_browser and the REMEMBER_AT_KEY/REMEMBER_RT_KEY keys
# themselves now live in shared.py (imported above) -- every other page
# does the same round trip the same way.


def nudge_off_whole_number(odds_string: str) -> str:
    """Same rule as the Admin page -- keeps a live-refreshed line from reintroducing
    a whole-number spread that could push."""
    if not odds_string or odds_string == "0.0" or " " not in odds_string:
        return odds_string
    team_abbr, number_str = odds_string.rsplit(" ", 1)
    try:
        value = float(number_str)
    except ValueError:
        return odds_string
    if value != 0 and value == int(value):
        value += 0.5 if value < 0 else -0.5
    return f"{team_abbr} {value:.1f}"


def compute_game_numbers(week_games):
    """Same odd/even numbering as the Admin exports: favorite=odd, underdog=even,
    assigned in chronological kickoff order. Tie-broken by game_id when two or
    more games share the exact same kickoff time (a common noon CFB slot, for
    instance) -- without a deterministic tiebreaker, Postgres/PostgREST don't
    guarantee row order, so the Streamlit app and the PWA could each see a
    different tie-break order and number the same game differently."""
    sorted_games = sorted(week_games, key=lambda g: (g.get("kickoff_time") or "", g.get("game_id") or ""))
    numbers = {}
    for i, g in enumerate(sorted_games, start=1):
        numbers[g["game_id"]] = {"fav_num": 2 * i - 1, "und_num": 2 * i}
    return numbers


def save_picks_atomically(new_picks, game_lookup, week_number, user_id, username, season_id):
    """Writes this player's picks for a week as a single upsert, keyed on
    the picks table's own (user_id, week_number, game_id) unique
    constraint, instead of the old delete-everything-then-insert-in-a-loop
    pattern. That pattern deleted the player's existing picks FIRST, so if
    any one of the 7 follow-up inserts failed partway through (a dropped
    connection, a transient Supabase error), the player was left with
    fewer picks on file than before -- the old ones were already gone, and
    nothing rolled back or retried. A single upsert either writes all 7 new
    picks or writes none of them (it's one statement), so a failure here
    can never leave the player with an incomplete set. The stale-row
    cleanup (removing any previously-picked game that isn't part of this
    new selection) only runs after the upsert has already succeeded.
    """
    new_game_ids = [p["game_id"] for p in new_picks]
    payload = [
        {
            "user_id": user_id, "username": username, "week_number": week_number,
            "game_id": p["game_id"], "selected_team": p["selected_team"],
            "spread_at_pick": game_lookup.get(p["game_id"], {}).get("spread_value", ""),
            "season_id": season_id,
        }
        for p in new_picks
    ]
    supabase.table("picks").upsert(payload, on_conflict="user_id,week_number,game_id").execute()
    # Scoped by season_id too, not just user_id+week_number -- week numbers
    # repeat across seasons, so without this a cleanup delete for this
    # week's picks could silently also delete this same player's picks for
    # the SAME week number in a completely different season.
    delete_query = (
        supabase.table("picks").delete()
        .eq("user_id", user_id).eq("week_number", week_number).eq("season_id", season_id)
    )
    if new_game_ids:
        delete_query = delete_query.not_.in_("game_id", new_game_ids)
    delete_query.execute()


@st.cache_data(ttl=60)
def fetch_live_scores(games_for_week):
    """Pull live/final scores from ESPN for whatever leagues/dates this week's
    games actually span. Cached for 60s so repeated page loads/reruns across
    everyone viewing the app don't hammer ESPN's rate limits."""
    scores = {}
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://www.espn.com/",
        "Accept": "application/json",
    }
    league_url_map = {
        "NFL": "https://site.web.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard",
        "CFB": "https://site.web.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard",
    }

    games_by_league = {}
    for g in games_for_week:
        games_by_league.setdefault(g.get("league"), []).append(g)

    for league_name, league_games in games_by_league.items():
        url = league_url_map.get(league_name)
        if not url:
            continue  # manually-added or historical-import games have no live ESPN source

        kickoff_dates = []
        for g in league_games:
            try:
                kickoff_dates.append(datetime.fromisoformat(g["kickoff_time"].replace("Z", "+00:00")))
            except (ValueError, AttributeError, TypeError):
                pass
        if not kickoff_dates:
            continue

        # ESPN's scoreboard endpoint used to accept a "YYYYMMDD-YYYYMMDD" date
        # range, but it now rejects any hyphenated range with an HTTP 400
        # ("Failed to get events endpoint.") -- only a single bare date works.
        # So instead of one request for the whole week's span, fetch each
        # unique kickoff date separately and merge the results together.
        # IMPORTANT: bucket by the game's Eastern calendar date, not its raw
        # UTC date -- ESPN's own "dates" param buckets a night game (e.g. an
        # 8:15pm ET kickoff, which is already past midnight UTC) under the
        # Eastern date, so a bare .strftime() on a UTC-aware datetime lands
        # one day late and silently never finds primetime games at all.
        unique_dates = sorted({d.astimezone(ZoneInfo("America/New_York")).strftime("%Y%m%d") for d in kickoff_dates})

        for date_str in unique_dates:
            # ESPN also silently truncates CFB results to a fraction of the
            # real slate when "limit" is set anywhere near/at 1000 (a value
            # that used to work fine) -- 500 is comfortably under whatever
            # their new cap is and still far more than any single day's games.
            params = {"limit": 500, "dates": date_str}
            if league_name == "CFB":
                params["groups"] = 80

            try:
                resp = requests.get(url, params=params, headers=headers, timeout=15)
                if resp.status_code != 200:
                    continue
                data = resp.json()
            except Exception:
                continue

            for event in data.get("events", []):
                g_id = f"espn_{event.get('id')}"
                status_type = event.get("status", {}).get("type", {})
                state = status_type.get("state", "pre")
                completed = bool(status_type.get("completed", False))
                status_name = (status_type.get("name") or "").upper()
                detail_clock = status_type.get("shortDetail") or status_type.get("detail", "")

                competitions = event.get("competitions", [{}])[0]
                competitors = competitions.get("competitors", [])
                home_node = next((c for c in competitors if c.get("homeAway") == "home"), {})
                away_node = next((c for c in competitors if c.get("homeAway") == "away"), {})

                odds_node = competitions.get("odds", [])
                odds_line = odds_node[0].get("details", "0.0") if odds_node else "0.0"
                odds_line = nudge_off_whole_number(odds_line)

                scores[g_id] = {
                    "home_score": home_node.get("score", "0"),
                    "away_score": away_node.get("score", "0"),
                    # Alongside the scores, not just cosmetic: see
                    # resolve_fav_is_home() below for why callers need these
                    # names rather than trusting games.favorite_team_home.
                    "home_team": home_node.get("team", {}).get("displayName"),
                    "away_team": away_node.get("team", {}).get("displayName"),
                    "state": state,
                    "completed": completed,
                    "status_name": status_name,
                    "clock": detail_clock,
                    "line": odds_line,
                }
    return scores


def resolve_fav_is_home(game, live_data):
    """Whether the favorite is the home team, checked fresh against this
    live fetch instead of trusting games.favorite_team_home.

    That flag is set ONCE, when a game is first imported during weekly
    setup, and nothing that only displays a game ever touches it again. For
    a normal on-campus game that's fine -- home never changes mid-week. But
    for a neutral-site game (a conference championship, a bowl), ESPN can
    revise which side it calls "home" sometime between that import and
    kickoff -- confirmed happening for a Big Ten Championship game, where
    ESPN's live feed disagreed with what weekly setup had recorded, and the
    picks page showed the right score next to the wrong team name.

    live_data (when present) always carries THIS fetch's own team names, so
    matching by name here is always being re-verified against ESPN's
    current designation and can never go stale the way the stored flag can.
    Falls back to the stored flag only when there's no live name to check
    (pre-fetch, or ESPN had nothing for this game yet)."""
    live_data = live_data or {}
    fav = (game.get("favorite_team") or "").strip().lower()
    und = (game.get("underdog_team") or "").strip().lower()
    live_home = (live_data.get("home_team") or "").strip().lower()
    live_away = (live_data.get("away_team") or "").strip().lower()
    if live_home and live_home == fav:
        return True
    if live_home and live_home == und:
        return False
    if live_away and live_away == fav:
        return False
    if live_away and live_away == und:
        return True
    return bool(game.get("favorite_team_home"))


@st.dialog("🔢 Confirm Your Picks")
def show_number_picks_preview(preview_data):
    st.write(f"You are submitting picks for **Week {preview_data['week']}**.")
    st.write("Here's what these numbers resolve to:")
    st.dataframe(preview_data["rows"], use_container_width=True, hide_index=True)

    col_apply, col_cancel = st.columns(2)
    with col_apply:
        if st.button("✅ Apply These Picks", type="primary", use_container_width=True, key="confirm_apply_number_picks"):
            for item in preview_data["resolved"]:
                st.session_state[f"sel_{item['game_id']}"] = item["team"]
            st.session_state.pending_number_preview = None
            st.rerun()
    with col_cancel:
        if st.button("Cancel", use_container_width=True, key="cancel_number_picks"):
            st.session_state.pending_number_preview = None
            st.rerun()


@st.dialog("📢 Notice")
def show_admin_notice_dialog(notice, is_app_wide, league_name):
    posted_dt = datetime.fromisoformat(notice["created_at"].replace("Z", "+00:00")).astimezone(ZoneInfo("America/New_York"))
    posted_str = posted_dt.strftime("%a %m/%d").replace(" 0", " ")
    st.caption(f"Posted {posted_str}" + (f" · {league_name}" if not is_app_wide and league_name else ""))
    st.write(md_hard_breaks(notice["message"]))
    if st.button("Got it!", use_container_width=True, type="primary"):
        try:
            supabase.table("notice_acknowledgments").insert({"notice_id": notice["id"], "user_id": user.id}).execute()
        except Exception:
            pass
        st.rerun()


@st.dialog("🔒 Your Picks Are Locked In!")
def show_picks_recap(recap_rows):
    st.write("Here's what you picked for this week:")
    for item in recap_rows:
        st.markdown(f"- **{item['selected_team']}** — {item['matchup']}  (`{item['spread']}`)")
    if st.button("Got it!", use_container_width=True):
        st.rerun()


@st.dialog("⏳ Picks Submitted — Pending Admin Approval")
def show_pending_recap(recap_rows):
    st.write("The week is locked, so these are saved as pending until an admin approves them:")
    for item in recap_rows:
        st.markdown(f"- **{item['selected_team']}** — {item['matchup']}  (`{item['spread']}`)")
    st.caption("You can come back and change these any time before an admin reviews them.")
    if st.button("Got it!", use_container_width=True):
        st.rerun()


@st.dialog("⚠️ You've Already Submitted This Week")
def confirm_resubmit(existing_picks_raw, new_picks, game_lookup):
    st.write("Here's how your on-file picks compare to your new selections:")

    existing_map = {p["game_id"]: p["selected_team"] for p in existing_picks_raw}
    new_map = {p["game_id"]: p["selected_team"] for p in new_picks}
    all_game_ids = set(existing_map) | set(new_map)

    comparison_rows = []
    for gid in all_game_ids:
        g = game_lookup.get(gid, {})
        on_file = existing_map.get(gid, "—")
        new_pick = new_map.get(gid, "—")
        comparison_rows.append({
            "_kickoff": g.get("kickoff_time", ""),
            "Matchup": g.get("display_text", gid),
            "Spread": g.get("spread_value", ""),
            "On File": on_file,
            "New Selection": new_pick,
            "": "🔄" if on_file != new_pick else "",
        })
    comparison_rows.sort(key=lambda r: r["_kickoff"])
    for r in comparison_rows:
        r.pop("_kickoff")

    st.dataframe(comparison_rows, use_container_width=True, hide_index=True)
    st.write("Replace your on-file picks with the new selections above?")

    col_yes, col_no = st.columns(2)
    with col_yes:
        if st.button("Yes, resubmit", type="primary", use_container_width=True):
            if effectively_locked:
                # Doesn't block the submission -- saves it as pending instead,
                # and leaves whatever's already on file untouched until an
                # admin approves it. See queue_picks_pending below.
                queue_picks_pending(new_picks, game_lookup)
            else:
                try:
                    save_picks_atomically(new_picks, game_lookup, CURRENT_WEEK, user.id, username, CURRENT_SEASON_ID)
                    # One row per submission event (not per pick) -- a Database
                    # Webhook on this table's INSERT is what triggers the admin
                    # push notification, see supabase/functions/send-picks-push.
                    try:
                        supabase.table("pick_submissions").insert({
                            "user_id": user.id, "username": username,
                            "week_number": CURRENT_WEEK, "picks_count": len(new_picks),
                            "season_id": CURRENT_SEASON_ID,
                        }).execute()
                    except Exception:
                        pass  # non-critical -- picks themselves are already saved
                    st.session_state.pending_resubmit = None
                    st.rerun()
                except Exception as e:
                    st.error(f"Database error: {e}")
    with col_no:
        if st.button("Cancel", use_container_width=True):
            st.session_state.pending_resubmit = None
            st.rerun()

st.set_page_config(page_title="Football Pick-7 Pool", page_icon="🏈", layout="wide")

# Reserve space for the fixed sticky bar defined later in this file. This has to
# happen here, before ANY other content (including the title), because a
# position:fixed element always renders at the same screen coordinate no matter
# where in the page it's actually defined -- so everything that would otherwise
# render underneath it needs to be pushed down first. Streamlit doesn't support
# true sticky/fixed containers natively (see streamlit/streamlit#7034, #9545),
# so this is a manual, best-effort spacer -- sized generously since the bar now
# holds two rows (the ticker + the button row). If there's a visible gap or
# overlap once this is live, tell me which direction it's off by and I'll
# adjust this one number.
st.markdown('<div style="margin-top: 10.5rem;"></div>', unsafe_allow_html=True)

st.title("🏈 Pick 7 Against The Spread")

# Password recovery landing. There are two different link formats to handle here:
#  1. The RAW link straight from the email itself: a supabase.co/auth/v1/verify
#     URL with a "token" query param. This one is easy -- it's a normal query
#     param (not a hash fragment), so Python can read it directly, and it can
#     be verified server-side via verify_otp(), no JavaScript needed at all.
#  2. The link Supabase redirects the browser TO after verifying #1: the app's
#     own URL with the tokens after a "#" (a "hash fragment"), which browsers
#     NEVER send to the server -- Python can't see this one at all without a
#     small script to move it into the query string first.
recovery_access_token = st.session_state.get("_recovery_access_token") or st.query_params.get("access_token")
recovery_refresh_token = st.session_state.get("_recovery_refresh_token") or st.query_params.get("refresh_token", "")

if not recovery_access_token and not st.session_state.get("user"):
    components.html("""
        <script>
        (function() {
            const hash = window.top.location.hash;
            if (hash && hash.includes('access_token') && hash.includes('type=recovery')) {
                const params = new URLSearchParams(hash.substring(1));
                const accessToken = params.get('access_token');
                const refreshToken = params.get('refresh_token');
                if (accessToken) {
                    const newUrl = window.top.location.pathname
                        + '?access_token=' + encodeURIComponent(accessToken)
                        + '&refresh_token=' + encodeURIComponent(refreshToken || '')
                        + '&type=recovery';
                    window.top.location.replace(newUrl);
                }
            }
        })();
        </script>
    """, height=0)

if recovery_access_token and not st.session_state.get("user"):
    st.subheader("🔑 Set a New Password")
    try:
        supabase.auth.set_session(recovery_access_token, recovery_refresh_token)
        with st.form("set_new_password_form"):
            new_pw = st.text_input("New password", type="password", key="recovery_new_pw")
            confirm_pw = st.text_input("Confirm new password", type="password", key="recovery_confirm_pw")
            submitted_new_pw = st.form_submit_button("Update Password", use_container_width=True)
        if submitted_new_pw:
            if not new_pw or new_pw != confirm_pw:
                st.error("Passwords must match and can't be blank.")
            else:
                try:
                    supabase.auth.update_user({"password": new_pw})
                    st.success("Password updated! Clear this link from your address bar, then log in with your new password below.")
                    st.query_params.clear()
                    st.session_state.pop("_recovery_access_token", None)
                    st.session_state.pop("_recovery_refresh_token", None)
                except Exception as e:
                    st.error(f"Couldn't update password: {e}")
    except Exception as e:
        st.error(f"This reset link is invalid or has expired -- request a new one below. ({e})")
        st.query_params.clear()
        st.session_state.pop("_recovery_access_token", None)
        st.session_state.pop("_recovery_refresh_token", None)
    st.stop()

# 2. Track user sessions
if "user" not in st.session_state:
    st.session_state.user = None

# Single-sign-on handoff from the PWA's Admin shortcut: the PWA (already
# logged in there) passes its own Supabase session tokens along as
# admin_sso_at/admin_sso_rt so an admin doesn't have to log in a second
# time here. Deliberately different param names from the password-recovery
# handling above (access_token/refresh_token) so the two flows can never be
# confused with each other or trigger the wrong one.
sso_access_token = st.query_params.get("admin_sso_at")
sso_refresh_token = st.query_params.get("admin_sso_rt")
if sso_access_token and not st.session_state.user:
    try:
        res = supabase.auth.set_session(sso_access_token, sso_refresh_token or "")
        st.session_state.user = res.user
        st.session_state.access_token = res.session.access_token
        st.session_state.refresh_token = res.session.refresh_token
        remember_session_in_browser(res.session.access_token, res.session.refresh_token)
    except Exception:
        pass  # invalid/expired handoff token -- fall through to the normal login screen
    finally:
        # Scrub the tokens out of the URL either way -- they've done their
        # job (or failed to) and shouldn't linger in the address bar/history.
        st.query_params.clear()
        st.rerun()

# "Remember me" restore, step 2: the redirect the localStorage-check script
# below sends the browser to lands back here with the saved tokens in the
# query string, the same way the SSO handoff above works.
remembered_at = st.query_params.get(REMEMBER_AT_KEY)
remembered_rt = st.query_params.get(REMEMBER_RT_KEY)
if remembered_at and not st.session_state.user:
    try:
        res = supabase.auth.set_session(remembered_at, remembered_rt or "")
        st.session_state.user = res.user
        st.session_state.access_token = res.session.access_token
        st.session_state.refresh_token = res.session.refresh_token
        # set_session() may have handed back a freshly-refreshed access
        # token rather than the one that was saved -- keep localStorage
        # current so the next restore doesn't start from a stale one.
        remember_session_in_browser(res.session.access_token, res.session.refresh_token)
    except Exception:
        # Saved tokens are no longer any good (revoked, refresh token
        # used up, etc.) -- clear them so this doesn't loop forever
        # retrying the same dead tokens on every future visit.
        forget_session_in_browser()
    finally:
        st.query_params.clear()
        st.rerun()

# "Remember me" restore, step 1: nobody's logged in yet on this fresh
# session_state (new tab, reopened PWA, app woke back up, etc.) and we're
# not already mid-recovery, mid-SSO-handoff, or immediately after an
# intentional Log Out -- check whether the browser has a saved session and,
# if so, kick off step 2 above.
just_logged_out = st.session_state.pop("_just_logged_out", False)
if (
    not st.session_state.user
    and not recovery_access_token
    and not sso_access_token
    and not just_logged_out
):
    components.html(f"""
        <script>
        (function() {{
            try {{
                const at = localStorage.getItem({json.dumps(REMEMBER_AT_KEY)});
                const rt = localStorage.getItem({json.dumps(REMEMBER_RT_KEY)});
                if (at && rt) {{
                    const url = new URL(window.top.location.href);
                    if (!url.searchParams.has({json.dumps(REMEMBER_AT_KEY)})) {{
                        url.searchParams.set({json.dumps(REMEMBER_AT_KEY)}, at);
                        url.searchParams.set({json.dumps(REMEMBER_RT_KEY)}, rt);
                        window.top.location.replace(url.toString());
                    }}
                }}
            }} catch (e) {{}}
        }})();
        </script>
    """, height=0)

# 3. Secure Authentication Interface
if not st.session_state.user:
    tab1, tab2 = st.tabs(["Log In", "Sign Up"])
    with tab1:
        with st.form("login_form"):
            login_email = st.text_input("Email", key="l_email")
            login_pass = st.text_input("Password", type="password", key="l_pass")
            login_submitted = st.form_submit_button("Log In", use_container_width=True)
        if login_submitted:
            try:
                res = supabase.auth.sign_in_with_password({"email": login_email, "password": login_pass})
                st.session_state.user = res.user
                st.session_state.access_token = res.session.access_token
                st.session_state.refresh_token = res.session.refresh_token
                remember_session_in_browser(res.session.access_token, res.session.refresh_token)
                st.rerun()
            except Exception: st.error("Login failed. Check entries.")

        with st.expander("Forgot your password?"):
            with st.form("forgot_password_form"):
                reset_email = st.text_input("Email", key="reset_email")
                reset_submitted = st.form_submit_button("Send Reset Link")
            if reset_submitted:
                app_url = st.secrets.get("APP_URL")
                if not app_url:
                    st.error("APP_URL isn't set in secrets yet -- add your app's live URL first (see setup notes).")
                else:
                    try:
                        supabase.auth.reset_password_for_email(reset_email, {"redirect_to": app_url})
                        st.success("Email sent! Check below for how to use the link.")
                    except Exception as e:
                        st.error(f"Couldn't send reset email: {e}")

            st.divider()
            # This is the actual, reliable way to complete a password reset in
            # this app. Clicking the email link directly doesn't work reliably
            # here (Streamlit Cloud's iframe sandboxing blocks the script that
            # would otherwise catch the redirect), and since the link is
            # single-use, clicking it first would burn it before ever reaching
            # this box anyway. Copying it without clicking sidesteps that.
            st.info("📋 **Don't click the link in your email.** Right-click it, choose **Copy Link Address**, and paste it below instead.")
            pasted_link = st.text_input("Paste your reset link here:", key="pasted_reset_link")
            if pasted_link:
                query_part = pasted_link.split("?", 1)[1] if "?" in pasted_link else ""
                hash_part = pasted_link.split("#", 1)[1] if "#" in pasted_link else ""
                query_parsed = parse_qs(query_part)
                hash_parsed = parse_qs(hash_part)

                raw_token_hash = query_parsed.get("token", [None])[0]
                pasted_access_token = hash_parsed.get("access_token", query_parsed.get("access_token", [None]))[0]
                pasted_refresh_token = hash_parsed.get("refresh_token", query_parsed.get("refresh_token", [None]))[0]
                pasted_type = hash_parsed.get("type", query_parsed.get("type", [None]))[0]

                if raw_token_hash and pasted_type == "recovery":
                    # The raw email link -- verify it directly, no hash/JS needed.
                    try:
                        res = supabase.auth.verify_otp({"token_hash": raw_token_hash, "type": "recovery"})
                        st.session_state["_recovery_access_token"] = res.session.access_token
                        st.session_state["_recovery_refresh_token"] = res.session.refresh_token
                        st.rerun()
                    except Exception as e:
                        st.error(f"That link didn't work: {e}. If you clicked it before pasting it, request a fresh one -- each link only works once.")
                elif pasted_access_token and pasted_type == "recovery":
                    st.query_params["access_token"] = pasted_access_token
                    st.query_params["refresh_token"] = pasted_refresh_token or ""
                    st.query_params["type"] = "recovery"
                    st.rerun()
                else:
                    st.error("Couldn't find a reset token in that link -- make sure you pasted the entire thing.")
    with tab2:
        with st.form("signup_form"):
            signup_full_name = st.text_input("Your name", key="s_full_name")
            signup_email = st.text_input("Email", key="s_email")
            signup_pass = st.text_input("Password", type="password", key="s_pass")
            signup_username = st.text_input("Display name", key="s_username")
            st.caption("This is what other players will see on picks, the leaderboard, and chat.")
            signup_submitted = st.form_submit_button("Sign Up", use_container_width=True)
        if signup_submitted:
            if not signup_full_name.strip():
                st.error("Please enter your name.")
            elif not signup_username.strip():
                st.error("Please enter a display name.")
            else:
                try:
                    supabase.auth.sign_up({
                        "email": signup_email,
                        "password": signup_pass,
                        "options": {"data": {
                            "username": signup_username.strip(),
                            "full_name": signup_full_name.strip(),
                        }},
                    })
                    st.success("Account created! If your league requires email confirmation, check your inbox, then log in on the other tab.")
                except Exception as e:
                    st.error(f"Sign up failed: {e}")
    st.stop()

# --- Authenticated User Area Hub ---
user = st.session_state.user
if st.session_state.get("access_token"):
    try:
        supabase.auth.set_session(st.session_state.access_token, st.session_state.refresh_token)
    except Exception:
        # set_session() is supposed to silently refresh an expired access
        # token using the refresh token -- but supabase-py's client has had
        # real bugs where a refresh that actually succeeds still gets
        # treated as a failure (e.g. supabase-py#1646), which would log
        # someone out mid-session for no real reason. So before accepting
        # this as a genuine "you're logged out", try one explicit refresh
        # using the refresh token directly. Only if that ALSO fails is the
        # session actually gone.
        try:
            refreshed = supabase.auth.refresh_session(st.session_state.refresh_token)
            st.session_state.access_token = refreshed.session.access_token
            st.session_state.refresh_token = refreshed.session.refresh_token
            remember_session_in_browser(refreshed.session.access_token, refreshed.session.refresh_token)
        except Exception:
            # Genuinely expired/invalid (or truly logged out elsewhere) --
            # force a fresh login, and don't leave a dead session behind
            # for the "remember me" restore to keep retrying.
            st.session_state.user = None
            st.session_state.access_token = None
            st.session_state.refresh_token = None
            forget_session_in_browser()
            st.session_state["_just_logged_out"] = True
            st.rerun()
signup_username = user.user_metadata.get("username", user.email)
signup_full_name = user.user_metadata.get("full_name", "")
try:
    existing_player_row = supabase.table("players").select("username, full_name").eq("id", user.id).execute().data
    if existing_player_row:
        # Already on file -- use whatever name is there (an admin may have
        # renamed them since signup) instead of overwriting it back to the
        # name chosen at signup every time they log in. Same idea for
        # full_name -- only ever backfill it if it's missing, never stomp
        # something the admin may have corrected.
        username = existing_player_row[0].get("username") or signup_username
        if not existing_player_row[0].get("full_name") and signup_full_name:
            try:
                supabase.table("players").update({"full_name": signup_full_name}).eq("id", user.id).execute()
            except Exception:
                pass  # non-critical
    else:
        username = signup_username
        supabase.table("players").insert({
            "id": user.id, "username": username, "full_name": signup_full_name or None,
        }).execute()
except Exception:
    username = signup_username  # non-critical -- don't block the session over this
st.sidebar.write(f"Logged in as: **{username}**")
if st.sidebar.button("Log Out", use_container_width=True):
    supabase.auth.sign_out()
    st.session_state.user = None
    st.session_state.access_token = None
    st.session_state.refresh_token = None
    forget_session_in_browser()
    st.session_state["_just_logged_out"] = True
    st.rerun()

# League resolution -- which league's season/games/roster this page reads.
# A brand new player (just inserted into `players` above, nothing in
# league_members yet) can't do anything until they join one, so that's
# gated here before anything league-scoped runs below.
user_leagues = get_user_leagues(user.id)
if not user_leagues:
    st.warning("You're not part of a league yet. Ask your league's admin for an invite code to join.")
    join_code_input = st.text_input("Invite code", key="app_join_code").strip()
    if st.button("Join League", key="app_join_btn"):
        if not join_code_input:
            st.error("Enter an invite code first.")
        else:
            try:
                supabase.rpc("join_league_by_code", {"p_code": join_code_input}).execute()
                st.success("Joined! Loading your league...")
                st.rerun()
            except Exception as e:
                st.error(f"Couldn't join with that code: {e}")
    st.stop()

if len(user_leagues) == 1:
    CURRENT_LEAGUE = user_leagues[0]
else:
    _remembered_league_id = st.session_state.get("current_league_id")
    _league_idx = next(
        (i for i, l in enumerate(user_leagues) if l["id"] == _remembered_league_id), 0
    )
    CURRENT_LEAGUE = st.sidebar.selectbox(
        "League", options=user_leagues, index=_league_idx,
        format_func=lambda l: l["name"], key="app_league_selector",
    )
st.session_state["current_league_id"] = CURRENT_LEAGUE["id"]
CURRENT_LEAGUE_ID = CURRENT_LEAGUE["id"]

with st.sidebar.expander("🔑 Join another league"):
    other_join_code = st.text_input("Invite code", key="app_join_code_other").strip()
    if st.button("Join League", key="app_join_btn_other"):
        if not other_join_code:
            st.error("Enter an invite code first.")
        else:
            try:
                supabase.rpc("join_league_by_code", {"p_code": other_join_code}).execute()
                st.success("Joined! Switch to it above.")
                st.rerun()
            except Exception as e:
                st.error(f"Couldn't join with that code: {e}")

CURRENT_SEASON = get_current_season(CURRENT_LEAGUE_ID)
CURRENT_SEASON_ID = CURRENT_SEASON["id"] if CURRENT_SEASON else None

# Admin-postable notices (see the Admin page's "League Notice"/"App-Wide
# Notice" sections) -- a blocking dialog for any notice this player hasn't
# acknowledged yet, app-wide first then this league's own, one at a time.
# Re-runs naturally pick up the next one in the queue: acknowledging calls
# st.rerun(), this whole check runs again from scratch, and the
# just-acked notice is now excluded -- same one-at-a-time behavior as the
# PWA's matching popup in docs/js/app.js (checkAdminNotices/showNoticeModal).
try:
    # show_at/expires_at gating mirrors docs/js/app.js's checkAdminNotices --
    # see render_notice_poster in shared.py for where these get set.
    _notices_now_iso = datetime.now(timezone.utc).isoformat()
    _notice_rows = (
        supabase.table("admin_notices")
        .select("id, league_id, message, created_at")
        .eq("active", True)
        .or_(f"league_id.is.null,league_id.eq.{CURRENT_LEAGUE_ID}")
        .or_(f"show_at.is.null,show_at.lte.{_notices_now_iso}")
        .or_(f"expires_at.is.null,expires_at.gt.{_notices_now_iso}")
        .order("league_id", desc=False, nullsfirst=True)
        .order("created_at")
        .execute()
        .data
        or []
    )
    if _notice_rows:
        _acked_rows = supabase.table("notice_acknowledgments").select("notice_id").eq("user_id", user.id).execute().data or []
        _acked_ids = {a["notice_id"] for a in _acked_rows}
        _notice_queue = [n for n in _notice_rows if n["id"] not in _acked_ids]
        if _notice_queue:
            _next_notice = _notice_queue[0]
            show_admin_notice_dialog(_next_notice, _next_notice["league_id"] is None, CURRENT_LEAGUE["name"])
except Exception:
    pass  # non-critical -- never block the page over this

# Season tiebreaker guess card(s) -- each of the two game-based tiebreaker
# methods (score_guess / exact_score_guess) can be keyed to its OWN game
# now (season_tiebreaker_games, one row per (season, method) -- see the
# Admin page's Picks tab, "Tiebreaker Games" section), so this renders up
# to two independent cards, one per method that actually has a game set.
# Not a blocking dialog -- a player can submit or change a guess any time
# before that method's own deadline, same spirit as picks themselves.
# Self-only insert/update is enforced server-side by tiebreaker_guesses'
# own RLS policies, so each upsert below mirrors picks' own upsert call
# above almost exactly -- and each one sends ONLY the column(s) that
# method owns (guess, or home_guess+away_guess), so submitting one
# method's guess never clobbers the other method's guess sitting on the
# same tiebreaker_guesses row.
def _render_tiebreaker_guess_card(method, is_exact):
    _tb_row = (
        supabase.table("season_tiebreaker_games")
        .select("game_id, guess_deadline, games(display_text, week_number, kickoff_time, favorite_team, underdog_team, favorite_team_home)")
        .eq("season_id", CURRENT_SEASON_ID).eq("method", method).maybe_single().execute().data
    )
    if not _tb_row or not _tb_row.get("games"):
        return
    _tb_game = _tb_row["games"]
    _tb_home_name, _tb_away_name = derive_home_away_names(_tb_game) if is_exact else (None, None)
    _tb_deadline_dt = None
    if _tb_row.get("guess_deadline"):
        _tb_deadline_dt = datetime.fromisoformat(_tb_row["guess_deadline"].replace("Z", "+00:00"))
    _tb_closed = _tb_deadline_dt is not None and datetime.now(timezone.utc) >= _tb_deadline_dt
    _tb_select_cols = "home_guess, away_guess" if is_exact else "guess"
    _tb_my_guess_row = (
        supabase.table("tiebreaker_guesses").select(_tb_select_cols)
        .eq("season_id", CURRENT_SEASON_ID).eq("user_id", user.id).maybe_single().execute().data
    )
    with st.container(border=True):
        st.markdown("**🎯 Season Tiebreaker — Exact Team Scores**" if is_exact else "**🎯 Season Tiebreaker — Combined Score**")
        if is_exact:
            st.caption(f"Week {_tb_game['week_number']}: {_tb_game['display_text']} — guess each team's exact final score.")
        else:
            st.caption(f"Week {_tb_game['week_number']}: {_tb_game['display_text']} — guess the combined final score (both teams' points added together).")
        if _tb_deadline_dt:
            _tb_deadline_str = _tb_deadline_dt.astimezone(ZoneInfo("America/New_York")).strftime("%a %m/%d %I:%M %p ET").replace(" 0", " ")
            if _tb_closed:
                st.caption(f"🔒 Guesses closed as of {_tb_deadline_str}.")
            else:
                st.caption(f"⏳ Guesses close {_tb_deadline_str}.")
        if _tb_closed:
            if is_exact:
                if _tb_my_guess_row and _tb_my_guess_row.get("home_guess") is not None and _tb_my_guess_row.get("away_guess") is not None:
                    st.caption(
                        f"Your guess: {_tb_away_name or 'away team'} **{_tb_my_guess_row['away_guess']:g}**, "
                        f"{_tb_home_name or 'home team'} **{_tb_my_guess_row['home_guess']:g}**"
                    )
                else:
                    st.caption("You didn't submit a guess.")
            else:
                if _tb_my_guess_row and _tb_my_guess_row.get("guess") is not None:
                    st.caption(f"Your guess: **{_tb_my_guess_row['guess']:g}**")
                else:
                    st.caption("You didn't submit a guess.")
        else:
            if is_exact:
                _tb_away_default = float(_tb_my_guess_row["away_guess"]) if _tb_my_guess_row and _tb_my_guess_row.get("away_guess") is not None else 0.0
                _tb_home_default = float(_tb_my_guess_row["home_guess"]) if _tb_my_guess_row and _tb_my_guess_row.get("home_guess") is not None else 0.0
                _tb_col_away, _tb_col_home = st.columns(2)
                with _tb_col_away:
                    _tb_away_guess_input = st.number_input(
                        f"{_tb_away_name or 'Away team'} exact score:", min_value=0.0, step=1.0,
                        value=_tb_away_default, key=f"tiebreaker_away_guess_input_{method}",
                    )
                with _tb_col_home:
                    _tb_home_guess_input = st.number_input(
                        f"{_tb_home_name or 'Home team'} exact score:", min_value=0.0, step=1.0,
                        value=_tb_home_default, key=f"tiebreaker_home_guess_input_{method}",
                    )
                if st.button("Submit Guess", key=f"submit_tiebreaker_guess_{method}"):
                    try:
                        supabase.table("tiebreaker_guesses").upsert({
                            "season_id": CURRENT_SEASON_ID, "user_id": user.id,
                            "home_guess": _tb_home_guess_input,
                            "away_guess": _tb_away_guess_input,
                        }, on_conflict="season_id,user_id").execute()
                        st.success("Guess submitted!")
                        st.rerun()
                    except Exception as e:
                        st.error(f"Database error: {e}")
            else:
                _tb_guess_default = float(_tb_my_guess_row["guess"]) if _tb_my_guess_row and _tb_my_guess_row.get("guess") is not None else 0.0
                _tb_guess_input = st.number_input(
                    "Combined final score (both teams added together):", min_value=0.0, step=1.0,
                    value=_tb_guess_default, key=f"tiebreaker_guess_input_{method}",
                )
                if st.button("Submit Guess", key=f"submit_tiebreaker_guess_{method}"):
                    try:
                        supabase.table("tiebreaker_guesses").upsert({
                            "season_id": CURRENT_SEASON_ID, "user_id": user.id,
                            "guess": _tb_guess_input,
                        }, on_conflict="season_id,user_id").execute()
                        st.success("Guess submitted!")
                        st.rerun()
                    except Exception as e:
                        st.error(f"Database error: {e}")


try:
    if CURRENT_SEASON:
        _render_tiebreaker_guess_card("score_guess", is_exact=False)
        _render_tiebreaker_guess_card("exact_score_guess", is_exact=True)
except Exception:
    pass  # non-critical -- never block the page over this


# game_week_status pre-aggregates one row per week instead of one row
# per game -- same reason picks_week_tallies exists: an unfiltered pull
# of the whole games table would silently truncate at Supabase's
# 1000-row API cap once it grows past that, the same way the
# Leaderboard page's picks query already did.
available_week_rows = supabase.table("game_week_status").select("week_number").eq("season_id", CURRENT_SEASON_ID).execute().data
available_weeks = sorted({w["week_number"] for w in available_week_rows}, reverse=True)

if not available_weeks:
    st.info("No games have been loaded yet. Check back once the admin sets up a week.")
    st.stop()

# Bidirectional week sync with the Admin page (and Leaderboard), via a single
# shared "global_week" value. IMPORTANT: Streamlit deletes a widget's own
# session_state key entirely when you navigate away from the page it's on, so
# the widget key ("app_selected_week") must be reseeded from global_week
# whenever it's missing or invalid for this page -- not just "when global_week
# last changed" (that was the actual bug: the key can vanish from navigation
# even when global_week hasn't changed at all).
if "global_week" not in st.session_state:
    st.session_state["global_week"] = available_weeks[0]

if "app_selected_week" not in st.session_state or st.session_state["app_selected_week"] not in available_weeks:
    st.session_state["app_selected_week"] = (
        st.session_state["global_week"] if st.session_state["global_week"] in available_weeks else available_weeks[0]
    )

CURRENT_WEEK = st.selectbox("Select Week:", available_weeks, key="app_selected_week")

if CURRENT_WEEK != st.session_state["global_week"]:
    st.session_state["global_week"] = CURRENT_WEEK

st.header(f"Week {CURRENT_WEEK} Master Slate")
now = datetime.now(timezone.utc)
EASTERN_TZ = ZoneInfo("America/New_York")

# 🔒 ADMIN PICK LOCK -- an admin can freeze picks from writing straight to
# the games table for a week starting at a specific time (Admin -> Picks
# tab), independent of each game's own kickoff-time lock further below.
# Submitting while locked doesn't get blocked outright, though -- see
# queue_picks_pending below -- it's saved as a pending request instead, and
# an admin approving it is what actually commits it to the real picks table.
try:
    _lock_row = supabase.table("week_pick_locks").select("*").eq("week_number", CURRENT_WEEK).eq("season_id", CURRENT_SEASON_ID).maybe_single().execute().data
except Exception:
    _lock_row = None

week_locked = False
lock_at_dt = None
if _lock_row and _lock_row.get("lock_at"):
    lock_at_dt = datetime.fromisoformat(_lock_row["lock_at"].replace("Z", "+00:00"))
    week_locked = now >= lock_at_dt

# Fallback for the lock-time notice below when an admin hasn't set an
# explicit week_pick_locks row: every game still locks individually at its
# own kickoff regardless, so the earliest one on the slate is the de facto
# "picks lock by" time worth telling people about ahead of time.
upcoming_at_dt = lock_at_dt
if not upcoming_at_dt:
    try:
        _wk_kickoffs = (
            supabase.table("games").select("kickoff_time")
            .eq("week_number", CURRENT_WEEK).eq("season_id", CURRENT_SEASON_ID)
            .execute().data or []
        )
        _kickoff_strs = sorted(k["kickoff_time"] for k in _wk_kickoffs if k.get("kickoff_time"))
        if _kickoff_strs:
            upcoming_at_dt = datetime.fromisoformat(_kickoff_strs[0].replace("Z", "+00:00"))
    except Exception:
        upcoming_at_dt = None

try:
    my_exceptions_this_week = (
        supabase.table("pick_lock_exceptions").select("*")
        .eq("week_number", CURRENT_WEEK).eq("user_id", user.id).eq("season_id", CURRENT_SEASON_ID)
        .order("requested_at", desc=True).execute().data or []
    )
except Exception:
    my_exceptions_this_week = []

latest_exception = my_exceptions_this_week[0] if my_exceptions_this_week else None
has_approved_exception = bool(latest_exception and latest_exception["status"] == "approved")
effectively_locked = week_locked and not has_approved_exception


def queue_picks_pending(new_picks, game_lookup):
    """Called instead of writing straight to `picks` when the week is locked
    and this player doesn't have an approved exception yet. Saves the
    attempted picks on the pending pick_lock_exceptions row (updating it in
    place if they already have one pending, so re-submitting while waiting
    just updates what's pending rather than piling up duplicate requests)
    instead of touching the real picks table -- whatever they had on file
    before the lock (if anything) stays exactly as it was unless/until an
    admin approves this, at which point Admin's approval handler is what
    actually commits it.
    """
    try:
        payload = [
            {
                "game_id": p["game_id"], "selected_team": p["selected_team"],
                "spread_at_pick": game_lookup.get(p["game_id"], {}).get("spread_value", ""),
            }
            for p in new_picks
        ]
        if latest_exception and latest_exception.get("status") == "pending":
            supabase.table("pick_lock_exceptions").update({
                "picks_payload": payload,
                "requested_at": datetime.now(timezone.utc).isoformat(),
            }).eq("id", latest_exception["id"]).execute()
        else:
            supabase.table("pick_lock_exceptions").insert({
                "week_number": CURRENT_WEEK, "user_id": user.id, "username": username,
                "status": "pending", "picks_payload": payload,
                "season_id": CURRENT_SEASON_ID,
            }).execute()
        st.session_state.pending_resubmit = None
        recap_rows = [
            {
                "selected_team": p["selected_team"],
                "matchup": game_lookup.get(p["game_id"], {}).get("display_text", p["game_id"]),
                "spread": game_lookup.get(p["game_id"], {}).get("spread_value", ""),
            }
            for p in new_picks
        ]
        show_pending_recap(recap_rows)
    except Exception as e:
        st.error(f"Database error: {e}")


if week_locked:
    lock_at_est = lock_at_dt.astimezone(EASTERN_TZ)
    lock_at_str = lock_at_est.strftime("%a %m/%d %I:%M %p ET").replace(" 0", " ")
    if has_approved_exception:
        st.success(f"🔓 Picks for Week {CURRENT_WEEK} locked as of {lock_at_str} -- but an admin approved an exception for you, so you can still submit or change picks.")
    elif latest_exception and latest_exception["status"] == "pending":
        st.info(f"⏳ Picks for Week {CURRENT_WEEK} locked as of {lock_at_str}. Your picks are saved and waiting on an admin to approve them -- pick again and submit below any time to update what's pending.")
    else:
        st.warning(f"🔒 Picks for Week {CURRENT_WEEK} locked as of {lock_at_str}. You can still pick and submit below -- it'll be saved as pending until an admin approves it.")
        if latest_exception and latest_exception["status"] == "denied":
            if latest_exception.get("denial_reason"):
                st.caption(f"Your last submission was denied -- admin note: {latest_exception['denial_reason']}")
            else:
                st.caption("Your last submission was denied.")
elif upcoming_at_dt:
    # Not locked yet -- tell people when picks WILL lock, so nobody's caught
    # off guard: the admin's lock time if one's been set for this week,
    # otherwise the week's earliest kickoff (every game locks individually
    # at its own kickoff regardless of whether an admin lock exists).
    upcoming_est = upcoming_at_dt.astimezone(EASTERN_TZ)
    upcoming_str = upcoming_est.strftime("%a %m/%d %I:%M %p ET").replace(" 0", " ")
    if lock_at_dt:
        st.info(f"🔒 Picks for Week {CURRENT_WEEK} lock **{upcoming_str}** -- get your picks in before then.")
    else:
        st.info(f"🔒 Earliest kickoff this week: **{upcoming_str}** -- each game's picks lock once it starts.")

# 4. Pull active week slate from database rows
try:
    all_games = supabase.table("games").select("*").eq("week_number", CURRENT_WEEK).eq("season_id", CURRENT_SEASON_ID).execute().data
except Exception:
    all_games = []

# How many picks are required this week: a fixed number (today's behavior,
# and still the default), or every game on the slate -- e.g. for a playoff
# season where every game gets picked. Driven by the current season's
# pick_count_mode/pick_count_exact (see season-setup options).
_season_pick_mode = (CURRENT_SEASON or {}).get("pick_count_mode", "exact")
REQUIRED_PICK_COUNT = (
    len(all_games) if _season_pick_mode == "all"
    else (CURRENT_SEASON or {}).get("pick_count_exact", 7)
)

# 5. 🌐 LIVE SCOREBOARD FEED FROM ESPN (fetch_live_scores is defined near the
# top of this file so the refresh controls above can call .clear() on it)
espn_scores = fetch_live_scores(all_games) if all_games else {}

if not all_games:
    st.info(f"No games loaded yet for Week {CURRENT_WEEK}.")
else:
    is_admin = is_league_admin(CURRENT_LEAGUE_ID, user.id)

    if is_admin:
        def build_slate_workbook_for_export(games_rows, week_number):
            wb = Workbook()
            ws = wb.active
            ws.title = f"Week {week_number}"[:31]
            headers = ["#", "FAVORITE", "#", "UNDERDOG", "SPREAD", "KICKOFF (ET)", "TV"]

            ws.append([f"Week {week_number}"])
            ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(headers))
            title_cell = ws.cell(row=1, column=1)
            title_cell.font = Font(name="Arial", bold=True, size=14)
            title_cell.alignment = Alignment(horizontal="center")

            ws.append(headers)
            for col_idx in range(1, len(headers) + 1):
                cell = ws.cell(row=2, column=col_idx)
                cell.font = Font(name="Arial", bold=True, color="FFFFFF")
                cell.fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
                cell.alignment = Alignment(horizontal="center")

            sorted_for_export = sorted(games_rows, key=lambda g: (g.get("kickoff_time") or "", g.get("game_id") or ""))
            for i, g in enumerate(sorted_for_export, start=1):
                fav_num, und_num = 2 * i - 1, 2 * i
                fav_t = g.get("favorite_team", "")
                und_t = g.get("underdog_team", "")
                fav_t = f"{fav_t} (Home)" if g.get("favorite_team_home") else fav_t
                und_t = f"{und_t} (Home)" if g.get("underdog_team_home") else und_t
                spread_number = (g.get("spread_value") or "").rsplit(" ", 1)[-1]

                kickoff_display = g.get("kickoff_time", "") or ""
                try:
                    kickoff_dt = datetime.fromisoformat(kickoff_display.replace("Z", "+00:00")).astimezone(ZoneInfo("America/New_York"))
                    kickoff_display = kickoff_dt.strftime("%a %m/%d %I:%M %p ET").replace(" 0", " ")
                except (ValueError, AttributeError):
                    pass

                ws.append([fav_num, fav_t, und_num, und_t, spread_number, kickoff_display, g.get("tv_network", "") or ""])
                for col_idx in range(1, len(headers) + 1):
                    ws.cell(row=i + 2, column=col_idx).font = Font(name="Arial")

            for col_idx, header in enumerate(headers, start=1):
                col_letter = get_column_letter(col_idx)
                longest = max(
                    [len(str(header))] +
                    [len(str(ws.cell(row=r, column=col_idx).value or "")) for r in range(3, ws.max_row + 1)]
                )
                ws.column_dimensions[col_letter].width = longest + 4
            ws.freeze_panes = "A3"

            buffer = io.BytesIO()
            wb.save(buffer)
            buffer.seek(0)
            return buffer

        slate_buffer = build_slate_workbook_for_export(all_games, CURRENT_WEEK)
        st.download_button(
            f"⬇️ Export Week {CURRENT_WEEK} Slate (.xlsx)",
            data=slate_buffer,
            file_name=f"week_{CURRENT_WEEK}_slate.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    # ⬇️ PDF slate download -- same sheet as the Excel export above (full
    # grid, thick red line between leagues), but open to every player, not
    # just admins. Single page no matter how many games are in the slate,
    # using the same idea as Excel's own "Fit to 1 page" print scaling: one
    # uniform shrink factor (never enlarged) for the whole sheet, centered
    # horizontally, anchored to the top of the page -- matches the print
    # setup Trent already uses for this sheet (0.5" top/bottom margins,
    # 0.75" left/right, "Center on page: Horizontally" only).
    def build_slate_pdf(games_rows, week_number):
        headers = ["#", "FAVORITE", "#", "UNDERDOG", "SPREAD", "KICKOFF (ET)", "TV"]
        natural_col_widths = [20, 148, 20, 148, 40, 98, 92]
        natural_title_h, natural_header_h, natural_row_h = 22, 18, 15
        title_font, header_font, data_font = 14, 10, 9
        CELL_PAD, MIN_FONT = 3, 4

        sorted_games = sorted(games_rows, key=lambda g: (g.get("kickoff_time") or "", g.get("game_id") or ""))
        n = len(sorted_games)

        # Portrait Letter -- easier to read on a phone without rotating it
        # than landscape, and with a full slate's worth of rows the taller
        # portrait page actually needs LESS shrinking than landscape did,
        # since landscape's height was the tighter constraint.
        page_w, page_h = letter
        margin_top, margin_bottom = 0.5 * inch, 0.5 * inch
        margin_left, margin_right = 0.75 * inch, 0.75 * inch
        printable_w = page_w - margin_left - margin_right
        printable_h = page_h - margin_top - margin_bottom

        natural_w = sum(natural_col_widths)
        natural_h = natural_title_h + natural_header_h + n * natural_row_h
        scale = min(printable_w / natural_w, printable_h / max(natural_h, 1), 1.0)

        col_widths = [w * scale for w in natural_col_widths]
        title_h = natural_title_h * scale
        header_h = natural_header_h * scale
        row_h = natural_row_h * scale
        table_w = sum(col_widths)
        table_h = title_h + header_h + n * row_h

        x0 = margin_left + (printable_w - table_w) / 2
        y_top = page_h - margin_top

        def col_x(idx):
            return x0 + sum(col_widths[:idx])

        buffer = io.BytesIO()
        c = pdf_canvas.Canvas(buffer, pagesize=(page_w, page_h))

        def fit_cell_content(text, col_idx, font_name, desired_size):
            # Shrinks a cell's font (down to MIN_FONT) so its text fits the
            # column's width, and truncates with an ellipsis in the rare
            # case it still doesn't fit even at MIN_FONT -- never lets text
            # spill into the next column (e.g. a "ESPN, ABC, Disney+"
            # multi-network broadcast).
            max_width = max(col_widths[col_idx] - CELL_PAD * 2, 1)
            size = max(desired_size, 0.5)
            s = str(text)
            w = pdfmetrics.stringWidth(s, font_name, size)
            if w > max_width and w > 0:
                size = max(size * (max_width / w), MIN_FONT)
                w = pdfmetrics.stringWidth(s, font_name, size)
            # TRUNCATE_EPS: the proportional shrink above is meant to land
            # exactly at max_width, but float rounding in the shrink math /
            # font metrics can leave w a hair (~1e-14pt) over -- without this
            # tolerance that noise was enough to trip the ellipsis fallback
            # on text that actually fits.
            TRUNCATE_EPS = 0.1
            if w > max_width + TRUNCATE_EPS:
                while len(s) > 1 and pdfmetrics.stringWidth(s + "…", font_name, size) > max_width + TRUNCATE_EPS:
                    s = s[:-1]
                s = s + "…"
            return size, s

        def draw_cell_text(text, col_idx, row_top, row_height, font_name, font_size, color=colors.black):
            size, s = fit_cell_content(text, col_idx, font_name, font_size)
            c.setFont(font_name, size)
            c.setFillColor(color)
            cx = col_x(col_idx) + col_widths[col_idx] / 2
            cy = row_top - row_height / 2 - size * 0.35
            c.drawCentredString(cx, cy, s)

        # --- 1. Fills first (title/header/stripes), so the grid lines below draw on top ---
        c.setFillColor(colors.HexColor("#1F4E78"))
        c.rect(x0, y_top - title_h - header_h, table_w, header_h, stroke=0, fill=1)

        row_top = y_top - title_h - header_h
        for i in range(n):
            if i % 2 == 1:
                c.setFillColor(colors.HexColor("#F2F2F2"))
                c.rect(x0, row_top - row_h, table_w, row_h, stroke=0, fill=1)
            row_top -= row_h

        # --- 2. Text ---
        c.setFont("Helvetica-Bold", max(title_font * scale, 0.5))
        c.setFillColor(colors.black)
        c.drawCentredString(x0 + table_w / 2, y_top - title_h / 2 - (title_font * scale) * 0.35, f"Week {week_number}")

        header_top = y_top - title_h
        for i, h in enumerate(headers):
            draw_cell_text(h, i, header_top, header_h, "Helvetica-Bold", header_font * scale, colors.white)

        row_top = header_top - header_h
        for i, g in enumerate(sorted_games):
            fav_num, und_num = 2 * (i + 1) - 1, 2 * (i + 1)
            fav_t = g.get("favorite_team", "")
            und_t = g.get("underdog_team", "")
            fav_t = f"{fav_t} (Home)" if g.get("favorite_team_home") else fav_t
            und_t = f"{und_t} (Home)" if g.get("underdog_team_home") else und_t
            spread_number = (g.get("spread_value") or "").rsplit(" ", 1)[-1]

            kickoff_display = g.get("kickoff_time", "") or ""
            try:
                kickoff_dt = datetime.fromisoformat(kickoff_display.replace("Z", "+00:00")).astimezone(ZoneInfo("America/New_York"))
                kickoff_display = kickoff_dt.strftime("%a %m/%d %I:%M %p ET").replace(" 0", " ")
            except (ValueError, AttributeError):
                pass
            tv_network = g.get("tv_network", "") or ""

            values = [fav_num, fav_t, und_num, und_t, spread_number, kickoff_display, tv_network]
            for col_idx, val in enumerate(values):
                bold = col_idx in (0, 2)
                draw_cell_text(val, col_idx, row_top, row_h, "Helvetica-Bold" if bold else "Helvetica", data_font * scale)
            row_top -= row_h

        # --- 3. Grid: starts at the header row, not the title row above it
        # -- no border around the empty title-row cells, just the floating
        # "Week N" text. Verticals span header+data rows only; horizontals
        # thin except a thick red line right where one league's games end
        # and the other's begin ---
        c.setLineWidth(0.4)
        c.setStrokeColor(colors.black)
        for i in range(len(headers) + 1):
            x = col_x(i) if i < len(headers) else x0 + table_w
            c.line(x, header_top, x, header_top - (table_h - title_h))

        y = header_top
        boundaries = [y]
        y -= header_h
        boundaries.append(y)
        for i in range(n):
            y -= row_h
            boundaries.append(y)

        for idx in range(len(boundaries)):
            by = boundaries[idx]
            # boundaries[0]=top of header, [1]=header/row1, then one per
            # data-row bottom edge -- a league change shows up on the
            # boundary right after that row, i.e. boundaries[2 + i].
            data_row_i = idx - 2
            is_league_boundary = (
                0 <= data_row_i < n - 1
                and sorted_games[data_row_i].get("league") != sorted_games[data_row_i + 1].get("league")
            )
            if is_league_boundary:
                c.setLineWidth(2.2)
                c.setStrokeColor(colors.red)
            else:
                c.setLineWidth(0.4)
                c.setStrokeColor(colors.black)
            c.line(x0, by, x0 + table_w, by)

        c.showPage()
        c.save()
        buffer.seek(0)
        return buffer

    pdf_buffer = build_slate_pdf(all_games, CURRENT_WEEK)
    st.download_button(
        f"⬇️ Download Week {CURRENT_WEEK} Slate (PDF)",
        data=pdf_buffer,
        file_name=f"week_{CURRENT_WEEK}_slate.pdf",
        mime="application/pdf",
    )

    all_games = sorted(all_games, key=lambda x: x.get("game_number") or 999)
    # Sort chronologically first so the day groups come out in calendar order below.
    # Tie-broken by game_id (same rule as compute_game_numbers) purely so the
    # on-screen row order is itself deterministic too -- the #N labels above
    # already come from compute_game_numbers(), so this doesn't change any
    # number, only which row two same-kickoff games land on first.
    games_chronological = sorted(all_games, key=lambda g: (g.get("kickoff_time") or "", g.get("game_id") or ""))

    # Each pick's radio (key=f"sel_{game_id}") starts with nothing selected
    # and never looks at the database on its own -- without this, switching
    # to a week you've already picked (including just reloading the page)
    # would show every game as unpicked. Only seed a key the very first
    # time it shows up in this session, so it never overwrites an edit
    # already in progress this session (e.g. mid-resubmit).
    # One query for everyone's picks this week -- existing_picks (mine) is
    # filtered out of it below, and the rest powers the "view someone else's
    # picks" selector further down. Reading other players' own picks table
    # rows is already how the Leaderboard page works for every logged-in
    # user, not just admins, so this doesn't open up anything new.
    week_picks_all = supabase.table("picks").select("*").eq("week_number", CURRENT_WEEK).eq("season_id", CURRENT_SEASON_ID).execute().data
    existing_picks = [p for p in week_picks_all if p["user_id"] == user.id]

    # A pending late submission (see queue_picks_pending) reflects this
    # player's most recent intent, so seed from it FIRST -- the guard below
    # means whichever loop runs first wins, and we want a pending attempt to
    # take priority over whatever's officially on file from before the lock.
    if latest_exception and latest_exception.get("status") == "pending" and latest_exception.get("picks_payload"):
        for _pp in latest_exception["picks_payload"]:
            _sel_key = f"sel_{_pp['game_id']}"
            if _sel_key not in st.session_state:
                st.session_state[_sel_key] = _pp["selected_team"]

    pick_results_by_game = {}
    for _p in existing_picks:
        _sel_key = f"sel_{_p['game_id']}"
        if _sel_key not in st.session_state:
            st.session_state[_sel_key] = _p["selected_team"]
        pick_results_by_game[_p["game_id"]] = _p.get("result")

    picks_by_username_this_week = {}
    for _p in week_picks_all:
        picks_by_username_this_week.setdefault(_p.get("username", "Unknown"), []).append(_p)
    other_players_submitted = sorted(u for u in picks_by_username_this_week if u != username)

    current_picks_count = sum(1 for g in all_games if st.session_state.get(f"sel_{g['game_id']}") is not None)
    ui_max_reached = current_picks_count >= REQUIRED_PICK_COUNT

    # Computed immediately (not inside the game-row loop below) so the Lock In
    # button can live in a sticky bar at the top, before any games have rendered.
    chosen_picks = [
        {"game_id": g["game_id"], "selected_team": st.session_state.get(f"sel_{g['game_id']}")}
        for g in all_games
        if st.session_state.get(f"sel_{g['game_id']}") is not None
    ]

    # 🔢 PICK BY NUMBER -- fills in the same dropdowns below rather than duplicating
    # the submit logic, so locking, resubmit protection, etc. all just work.
    with st.expander("🔢 Enter your picks by number instead"):
        numbers_map_player = compute_game_numbers(all_games)
        games_by_id_player = {g["game_id"]: g for g in all_games}
        number_lookup_player = {}
        for g in all_games:
            nums = numbers_map_player.get(g["game_id"], {})
            number_lookup_player[nums["fav_num"]] = {"game_id": g["game_id"], "team": g.get("favorite_team", "")}
            number_lookup_player[nums["und_num"]] = {"game_id": g["game_id"], "team": g.get("underdog_team", "")}

        numbers_text = st.text_input(
            f"Your {REQUIRED_PICK_COUNT} picks, comma-separated (e.g. 1,5,9,12,23,78,100):",
            key="picks_by_number_input",
        )

        if st.button("Preview My Picks", key="preview_picks_by_number"):
            raw_parts = [p.strip() for p in numbers_text.split(",") if p.strip()]
            try:
                entered_numbers = [int(p) for p in raw_parts]
            except ValueError:
                entered_numbers = None
                st.error("Please enter numbers only, separated by commas.")

            if entered_numbers is not None:
                invalid_numbers = sorted({n for n in entered_numbers if n not in number_lookup_player})
                duplicate_numbers = sorted({n for n in entered_numbers if entered_numbers.count(n) > 1})

                locked_numbers = []
                for n in entered_numbers:
                    info = number_lookup_player.get(n)
                    if not info:
                        continue
                    g = games_by_id_player.get(info["game_id"], {})
                    try:
                        kickoff_dt = datetime.fromisoformat(g.get("kickoff_time", "").replace("Z", "+00:00"))
                        if now >= kickoff_dt:
                            locked_numbers.append(n)
                    except (ValueError, AttributeError):
                        pass

                if invalid_numbers:
                    st.error(f"These numbers don't match any game this week: {invalid_numbers}")
                elif duplicate_numbers:
                    st.error(f"These numbers were entered more than once: {duplicate_numbers}")
                elif locked_numbers:
                    st.error(f"These games have already started and can't be picked: {locked_numbers}")
                elif len(entered_numbers) != REQUIRED_PICK_COUNT:
                    st.error(f"You entered {len(entered_numbers)} number(s) -- exactly {REQUIRED_PICK_COUNT} are required.")
                else:
                    preview_rows = []
                    resolved_picks = []
                    for n in entered_numbers:
                        info = number_lookup_player[n]
                        g = games_by_id_player[info["game_id"]]
                        preview_rows.append({
                            "#": n, "Team": info["team"],
                            "Matchup": g.get("display_text", ""), "Spread": g.get("spread_value", ""),
                        })
                        resolved_picks.append({"game_id": info["game_id"], "team": info["team"]})
                    st.session_state.pending_number_preview = {
                        "week": CURRENT_WEEK, "rows": preview_rows, "resolved": resolved_picks,
                    }
                    st.rerun()

        if st.session_state.get("pending_number_preview"):
            show_number_picks_preview(st.session_state.pending_number_preview)

    pct = min(current_picks_count / REQUIRED_PICK_COUNT * 100, 100)

    # CSS targets the container below by its Streamlit-assigned key class.
    # "fixed" (not "sticky") -- position:sticky is silently broken here because
    # a Streamlit ancestor container has overflow set for its own internal
    # scrolling, which disables sticky per the CSS spec (this is a documented,
    # open Streamlit limitation: streamlit/streamlit#7034, #9545). "fixed"
    # doesn't have that restriction, but it ignores document flow entirely and
    # always renders at the same screen coordinate -- which is why the matching
    # spacer at the very top of this file (before the title) has to exist, to
    # keep it from covering anything. left/width aren't set here in CSS -- a
    # small script below sets them directly, since CSS alone can't reliably
    # track the sidebar's live width or open/closed state (a "static position"
    # CSS-only approach was tried first but produced a shrink-to-fit width that
    # cut off content once the sidebar was open).
    st.markdown("""
        <style>
        div[class*="st-key-sticky_top_bar"] {
            position: fixed !important;
            top: 3.7rem;
            z-index: 9999;
            padding: 10px 20px 4px 20px;
            border-bottom: 2px solid var(--secondary-background-color, #333);
            box-shadow: 0 4px 10px rgba(0, 0, 0, 0.3);
        }
        div[class*="st-key-sticky_top_bar"],
        div[class*="st-key-sticky_top_bar"] > div {
            background-color: var(--background-color, #0e1117) !important;
            opacity: 1 !important;
        }
        .sticky-ticker-track {
            background-color: var(--secondary-background-color, #333);
            border-radius: 6px;
            height: 8px;
            width: 100%;
            max-width: 500px;
            margin: 6px auto 10px auto;
            overflow: hidden;
        }
        .sticky-ticker-fill {
            background-color: var(--primary-color, #ff4b4b);
            height: 100%;
        }
        </style>
    """, unsafe_allow_html=True)

    # Keeps the sticky bar's left edge and width matched to the actual visible
    # content area (i.e., clear of the sidebar), and re-syncs continuously so it
    # adjusts the moment the sidebar opens, closes, or gets resized -- which is
    # also why the "games selected" ticker re-centers correctly either way: it's
    # centered within this same box, so once the box is sized right, so is it.
    components.html("""
        <script>
        function syncStickyBarToSidebar() {
            const doc = window.parent.document;
            const bar = doc.querySelector('div[class*="st-key-sticky_top_bar"]');
            if (!bar) return;
            const sidebar = doc.querySelector('[data-testid="stSidebar"]');
            let leftEdge = 0;
            if (sidebar) {
                const expanded = sidebar.getAttribute('aria-expanded');
                if (expanded === 'true') {
                    leftEdge = sidebar.getBoundingClientRect().right;
                }
            }
            bar.style.left = leftEdge + 'px';
            bar.style.width = (window.parent.innerWidth - leftEdge) + 'px';
        }
        syncStickyBarToSidebar();
        setInterval(syncStickyBarToSidebar, 400);
        window.parent.addEventListener('resize', syncStickyBarToSidebar);
        </script>
    """, height=0)

    with st.container(key="sticky_top_bar"):
        st.markdown(f"""
            <div style="text-align: center; font-weight: 600;">
                🏈 {current_picks_count} of {REQUIRED_PICK_COUNT} games selected
                <div class="sticky-ticker-track">
                    <div class="sticky-ticker-fill" style="width: {pct}%;"></div>
                </div>
            </div>
        """, unsafe_allow_html=True)

        game_lookup = {g["game_id"]: g for g in all_games}
        already_submitted = bool(existing_picks)  # fetched above, before the game rows render

        col_lock, col_refresh_btn, col_auto_toggle, col_auto_interval = st.columns([2, 1, 1, 1])
        with col_lock:
            lock_clicked = st.button(
                "Lock In Weekly Picks", type="primary", use_container_width=True,
            )
        with col_refresh_btn:
            if st.button("🔄 Refresh Scores", use_container_width=True):
                fetch_live_scores.clear()
                st.rerun()
        with col_auto_toggle:
            auto_refresh_on = st.checkbox("Auto-refresh", key="auto_refresh_enabled")
        with col_auto_interval:
            if auto_refresh_on:
                interval_label = st.selectbox(
                    "Every:", ["60 sec", "2 min", "5 min"], key="auto_refresh_interval", label_visibility="collapsed",
                )
                interval_seconds = {"60 sec": 60, "2 min": 120, "5 min": 300}[interval_label]
                st_autorefresh(interval=interval_seconds * 1000, key="scoreboard_autorefresh")

        if lock_clicked:
            if len(chosen_picks) != REQUIRED_PICK_COUNT:
                st.error(f"Validation Error: You must pick exactly {REQUIRED_PICK_COUNT} games.")
            elif already_submitted:
                st.session_state.pending_resubmit = {
                    "existing_picks": existing_picks,
                    "new_picks": chosen_picks,
                    "game_lookup": game_lookup,
                }
                st.rerun()
            elif effectively_locked:
                # Doesn't block the submission -- saves it as pending instead.
                queue_picks_pending(chosen_picks, game_lookup)
            else:
                try:
                    save_picks_atomically(chosen_picks, game_lookup, CURRENT_WEEK, user.id, username, CURRENT_SEASON_ID)
                    # One row per submission event (not per pick) -- a Database
                    # Webhook on this table's INSERT is what triggers the admin
                    # push notification, see supabase/functions/send-picks-push.
                    try:
                        supabase.table("pick_submissions").insert({
                            "user_id": user.id, "username": username,
                            "week_number": CURRENT_WEEK, "picks_count": len(chosen_picks),
                            "season_id": CURRENT_SEASON_ID,
                        }).execute()
                    except Exception:
                        pass  # non-critical -- picks themselves are already saved
                    st.success(f"Boom! Your {REQUIRED_PICK_COUNT} picks are saved securely.")

                    recap_rows = [
                        {
                            "selected_team": p["selected_team"],
                            "matchup": game_lookup.get(p["game_id"], {}).get("display_text", p["game_id"]),
                            "spread": game_lookup.get(p["game_id"], {}).get("spread_value", ""),
                        }
                        for p in chosen_picks
                    ]
                    show_picks_recap(recap_rows)
                except Exception as e:
                    st.error(f"Database error: {e}")

        # Checked every rerun (not just on the button click above) so the dialog's
        # own Yes/Cancel buttons get a chance to actually be detected as clicked.
        if st.session_state.get("pending_resubmit"):
            confirm_resubmit(
                st.session_state.pending_resubmit["existing_picks"],
                st.session_state.pending_resubmit["new_picks"],
                st.session_state.pending_resubmit["game_lookup"],
            )

    # Which games to actually show below: the full slate, just the games
    # you've picked, or -- read-only, and only once a game has kicked off,
    # so nobody can scout a still-editable pick -- another player's picks.
    # The selector can only ever offer players who've submitted at least
    # one pick this week (other_players_submitted, built above from the
    # week's picks rows), so there's no way to pick someone with nothing
    # submitted yet.
    st.write("---")
    search_col, view_col = st.columns(2)
    with search_col:
        search_query = st.text_input(
            "🔎 Search team or conference",
            key=f"picks_team_search_{CURRENT_WEEK}",
            placeholder="e.g. Georgia or SEC",
        ).strip()
    with view_col:
        view_scope_options = ["All games", "My picks"] + [f"{p}'s picks" for p in other_players_submitted]
        selected_view_scope = st.selectbox(
            "👀 Which games would you like to view?",
            view_scope_options,
            key=f"picks_view_scope_{CURRENT_WEEK}",
        )

    viewing_other_player = None
    other_picks_by_game = {}
    if selected_view_scope == "My picks":
        my_game_ids = {p["game_id"] for p in existing_picks}
        games_chronological = [g for g in games_chronological if g["game_id"] in my_game_ids]
        if not games_chronological:
            st.info("You haven't made any picks yet for this week.")
    elif selected_view_scope != "All games":
        viewing_other_player = selected_view_scope[: -len("'s picks")]
        other_picks_this_week = picks_by_username_this_week.get(viewing_other_player, [])
        other_picks_by_game = {p["game_id"]: p for p in other_picks_this_week}
        games_chronological = [g for g in games_chronological if g["game_id"] in other_picks_by_game]
        if not games_chronological:
            st.info(f"{viewing_other_player} hasn't picked any games yet for this week.")

    # Team-name or conference search, layered on top of the view-scope
    # filter above -- e.g. viewing "All games" and searching "SEC" shows
    # every SEC game on the slate; viewing "My picks" and searching "SEC"
    # shows just the SEC games you picked.
    if search_query and games_chronological:
        games_chronological = [
            g for g in games_chronological
            if team_matches_query(
                g.get("favorite_team", ""), g.get("underdog_team", ""), search_query,
                fav_conference=g.get("favorite_conference"), und_conference=g.get("underdog_conference"),
            )
        ]
        if games_chronological:
            st.caption(f"{len(games_chronological)} game{'s' if len(games_chronological) != 1 else ''} match \"{search_query}\"")
        else:
            st.info(f'No games match "{search_query}". Check the spelling, or clear the search to see everyone.')

    grouped_by_date = {}
    for game in games_chronological:
        kickoff_utc = datetime.fromisoformat(game['kickoff_time'].replace('Z', '+00:00'))
        kickoff_est = kickoff_utc.astimezone(EASTERN_TZ)
        date_str = kickoff_est.strftime("%A, %b %d")
        if date_str not in grouped_by_date:
            grouped_by_date[date_str] = []
        grouped_by_date[date_str].append((game, kickoff_est, kickoff_utc))

    for date_header, games_in_day in grouped_by_date.items():
        st.write("")
        st.markdown(f"### 📅 {date_header}")
        
        hdr_fav, hdr_und, hdr_spr, hdr_pck = st.columns(4)
        with hdr_fav: st.markdown("**FAVORITE**")
        with hdr_und: st.markdown("**UNDERDOG**")
        with hdr_spr: st.markdown("**SPREAD**")
        with hdr_pck:
            st.markdown(f"**{viewing_other_player.upper()}'S PICK**" if viewing_other_player else "**YOUR SELECTION**")
        st.divider()

        for game, kickoff_est, kickoff_utc in games_in_day:
            is_time_locked = now >= kickoff_utc
            time_str = kickoff_est.strftime("%I:%M %p ET").lstrip("0")
            
            fav_team = game.get("favorite_team", "Away Team")
            und_team = game.get("underdog_team", "Home Team")
            
            def _highlight(name):
                # Highlights the part of `name` that matched the active
                # team/conference search, same idea as the PWA's <mark>
                # highlighting. Nothing to highlight for a conference match
                # (the query itself isn't literally in the team name).
                if not search_query:
                    return name
                idx = name.lower().find(search_query.lower())
                if idx == -1:
                    return name
                end = idx + len(search_query)
                return f'{name[:idx]}<mark>{name[idx:end]}</mark>{name[end:]}'

            fav_label = f"{_highlight(fav_team)} 🏠" if game.get("favorite_team_home") else _highlight(fav_team)
            und_label = f"{_highlight(und_team)} 🏠" if game.get("underdog_team_home") else _highlight(und_team)

            # Once the game is graded, highlight whichever team covered.
            winning_team = game.get("winning_team")
            game_graded = game.get("status") == "final" and winning_team
            if game_graded and winning_team == fav_team:
                fav_label = f'<span style="color: #2ecc71;">✅ {fav_label}</span>'
            elif game_graded and winning_team == und_team:
                und_label = f'<span style="color: #2ecc71;">✅ {und_label}</span>'

            fav_score_text = ""
            und_score_text = ""
            status_ticker = f"`🕒 {time_str}`"
            # locked_line is what the player actually picks against and what
            # grading uses -- it never changes once synced. live_market_line
            # is only ever shown alongside it, labeled, so a mid-week market
            # move never looks like the real number changed.
            locked_line = game.get("spread_value", "0.0")
            live_market_line = None
            # Set once the lock-spreads cron freezes this week (see the
            # Admin page's Spread Lock section) -- purely informational
            # here, the actual freeze is enforced server-side (re-pulls and
            # manual edits are blocked once this is set).
            spread_is_locked = bool(game.get("spread_locked_at"))

            live_data = espn_scores.get(game["game_id"])
            if not live_data and game_graded and game.get("home_score") is not None and game.get("away_score") is not None:
                # ESPN's live feed only really covers today's/this week's
                # games -- looking back at an old, already-graded week falls
                # back to the final score the admin's grading step saved
                # directly on this game, instead of showing a blank score.
                _fav_score = game["home_score"] if game.get("favorite_team_home") else game["away_score"]
                _und_score = game["home_score"] if game.get("underdog_team_home") else game["away_score"]
                fav_score_text = f"  \n**Score: {_fav_score}**"
                und_score_text = f"  \n**Score: {_und_score}**"
                status_ticker = "`🏁 FINAL`"
            elif live_data:
                # Surface the live market line alongside the locked one, but
                # only when it's actually different -- once the game goes
                # live ESPN typically stops returning this field at all, so
                # it just quietly stops showing rather than snapping back.
                if live_data.get("line") and live_data["line"] != "0.0" and live_data["line"] != locked_line:
                    live_market_line = live_data["line"]

                state = live_data["state"]
                completed = live_data.get("completed", False)

                if completed:
                    _fav_is_home = resolve_fav_is_home(game, live_data)
                    fav_score = live_data["home_score"] if _fav_is_home else live_data["away_score"]
                    und_score = live_data["home_score"] if not _fav_is_home else live_data["away_score"]
                    fav_score_text = f"  \n**Score: {fav_score}**"
                    und_score_text = f"  \n**Score: {und_score}**"
                    status_ticker = "`🏁 FINAL`"
                elif state == "in":
                    _fav_is_home = resolve_fav_is_home(game, live_data)
                    fav_score = live_data["home_score"] if _fav_is_home else live_data["away_score"]
                    und_score = live_data["home_score"] if not _fav_is_home else live_data["away_score"]
                    fav_score_text = f"  \n**Score: {fav_score}**"
                    und_score_text = f"  \n**Score: {und_score}**"
                    status_ticker = f"`🔴 LIVE - {live_data['clock']}`"
                elif any(flag in live_data.get("status_name", "") for flag in ("DELAY", "POSTPON", "SUSPEND", "CANCEL")):
                    # Genuinely unusual -- e.g. "Weather Delay", "Postponed". Show
                    # ESPN's own description instead of the normal scheduled-time
                    # ticker, and definitely instead of falsely claiming FINAL.
                    status_ticker = f"`⏳ {live_data['clock']}`" if live_data.get("clock") else "`⏳ Delayed`"

            c_fav, c_und, c_spr, c_pck = st.columns(4)
            with c_fav: st.markdown(f"**{fav_label}**{fav_score_text}  \n{status_ticker}", unsafe_allow_html=True)
            with c_und: st.markdown(f"**{und_label}**{und_score_text}", unsafe_allow_html=True)
            with c_spr:
                if (CURRENT_SEASON or {}).get("grading_method") != "straight_up":
                    st.markdown(f"`{locked_line}`")
                    if spread_is_locked:
                        st.caption("🔒 Locked")
                    if live_market_line:
                        st.caption(f"Now: {live_market_line}")
            with c_pck:
                if viewing_other_player:
                    # Read-only, and only for games that have actually kicked
                    # off -- never reveal another player's still-editable
                    # pick, only what they had locked in once it's too late
                    # to change anyway.
                    if is_time_locked:
                        other_pick = other_picks_by_game.get(game["game_id"], {})
                        other_team = other_pick.get("selected_team")
                        if other_team:
                            _result = other_pick.get("result")
                            _badge = " \u2705 Win" if _result == "win" else (" \u274C Loss" if _result == "loss" else "")
                            st.markdown(f"\U0001F464 {viewing_other_player} picked:  \n**{other_team}**{_badge}")
                        else:
                            st.caption("No pick found for this game.")
                    else:
                        st.caption("\U0001F512 Locks at kickoff -- check back after this game starts.")
                elif is_time_locked:
                    locked_team = st.session_state.get(f"sel_{game['game_id']}")
                    if locked_team:
                        _result = pick_results_by_game.get(game["game_id"])
                        _badge = " \u2705 Win" if _result == "win" else (" \u274C Loss" if _result == "loss" else "")
                        st.markdown(f"\U0001F512 You picked:  \n**{locked_team}**{_badge}")
                    else:
                        st.caption("\U0001F512 Locked -- no pick made")
                else:
                    is_current_empty = st.session_state.get(f"sel_{game['game_id']}") is None
                    should_disable = ui_max_reached and is_current_empty

                    # A radio group has no built-in way to click your way back
                    # to "nothing selected" -- clicking the already-chosen
                    # option again is simply a no-op. This is the only way to
                    # back out of a game once picked, short of the widget
                    # itself supporting it.
                    if not is_current_empty:
                        if st.button("✖ Clear", key=f"clear_{game['game_id']}", use_container_width=True):
                            st.session_state[f"sel_{game['game_id']}"] = None
                            st.rerun()

                    pick = st.radio(
                        "Choose", options=[fav_team, und_team], index=None, horizontal=True,
                        key=f"sel_{game['game_id']}", label_visibility="collapsed", disabled=should_disable
                    )

    st.divider()
    st.subheader("Your Submission Status")
    st.write(f"Total Games Selected: **{len(chosen_picks)} / 7**")
    st.caption("Use the 'Lock In Weekly Picks' button at the top of the page to submit.")
