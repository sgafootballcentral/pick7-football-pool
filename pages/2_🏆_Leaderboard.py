import streamlit as st
import streamlit.components.v1 as components
import pandas as pd
import io
import requests
import json
import time as time_module
from datetime import datetime
from streamlit_autorefresh import st_autorefresh
from supabase import create_client, Client
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
from openpyxl.utils import get_column_letter

SUPABASE_URL = st.secrets.get("SUPABASE_URL")
SUPABASE_KEY = st.secrets.get("SUPABASE_KEY")
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)


def get_current_season():
    """The full seasons row with is_current=true for CURRENT_LEAGUE_ID (id,
    season_weeks, ...). Mirrors the same helper in pages/1_Admin.py / app.py
    -- needed everywhere a read is keyed on week_number alone, since week
    numbers repeat across seasons, and to drive season-setup options like
    the week range below. "Current" is per-league now, not global --
    CURRENT_LEAGUE_ID is resolved once, below, before this is ever called."""
    try:
        resp = (
            supabase.table("seasons").select("*")
            .eq("league_id", CURRENT_LEAGUE_ID).eq("is_current", True).limit(1).execute()
        )
        rows = resp.data or []
        return rows[0] if rows else None
    except Exception:
        return None


def get_current_season_id():
    season = get_current_season()
    return season["id"] if season else None


def get_user_leagues(uid):
    """Every league this user belongs to, with their role in each."""
    try:
        resp = (
            supabase.table("league_members")
            .select("league_id, role, leagues(id, name, invite_code)")
            .eq("user_id", uid).execute()
        )
        rows = resp.data or []
        return [
            {
                "id": r["leagues"]["id"], "name": r["leagues"]["name"],
                "invite_code": r["leagues"]["invite_code"], "role": r["role"],
            }
            for r in rows if r.get("leagues")
        ]
    except Exception:
        return []


def is_league_admin(league_id, uid):
    """Mirrors the is_league_admin() SQL function: a global super-admin, or
    this specific league's own league_members admin."""
    try:
        role_resp = supabase.table("league_users").select("role").eq("id", uid).execute()
        if role_resp.data and role_resp.data[0].get("role") == "admin":
            return True
    except Exception:
        pass
    try:
        member_resp = (
            supabase.table("league_members").select("role")
            .eq("league_id", league_id).eq("user_id", uid).execute()
        )
        return bool(member_resp.data) and member_resp.data[0].get("role") == "admin"
    except Exception:
        return False


def get_league_players(league_id, order_by=None):
    """All players on this league's roster (league_members joined to
    players)."""
    try:
        resp = (
            supabase.table("league_members").select("players(*)")
            .eq("league_id", league_id).execute()
        )
        rows = resp.data or []
        players_list = [r["players"] for r in rows if r.get("players")]
        if order_by:
            players_list.sort(key=lambda pl: (pl.get(order_by) or "").lower())
        return players_list
    except Exception:
        return []


# ---------------------------------------------------------------------
# SEASON-END TIEBREAKERS -- resolves ties in the final standings once the
# season's last week is fully graded, per the league's own configured
# chain (leagues.tiebreaker_rules; see the Admin page's Edit League
# panel). No "closing the league out" action is involved -- this just
# runs automatically the moment the data says the season is over, same
# spirit as docs/js/app.js's checkWeekRecap() "completed week" detection.
# An empty chain (or a season that isn't complete yet) means today's
# plain behavior: tied players share a place.
# ---------------------------------------------------------------------

TIEBREAKER_SHORT_LABELS = {
    "head_to_head": "Head-to-Head",
    "margin": "Cumulative Margin",
    "score_guess": "Score Guess",
}


def season_last_week_complete(season_id, season_weeks):
    """True once every game in the season's LAST week (week_number ==
    season_weeks) has status == 'final' -- mirrors checkWeekRecap()'s own
    "completed week" check, just pinned to the final week instead of
    "whichever week just finished". A season with no games yet in that
    week (not scheduled/synced) is not complete."""
    if not season_weeks:
        return False
    try:
        rows = (
            supabase.table("games").select("status")
            .eq("season_id", season_id).eq("week_number", season_weeks).execute().data or []
        )
    except Exception:
        return False
    return bool(rows) and all(r.get("status") == "final" for r in rows)


def _fetch_paginated(table_name, select_cols, season_id):
    """Supabase's API caps an unfiltered select at 1000 rows -- a season
    with enough picks would silently truncate past that, the same bug
    class the picks_week_tallies view exists to avoid for win/loss
    tallies. The tiebreaker math below needs raw per-pick data that view
    doesn't carry (selected_team, margin), so it pages through instead."""
    rows = []
    offset = 0
    page_size = 1000
    while True:
        batch = (
            supabase.table(table_name).select(select_cols).eq("season_id", season_id)
            .range(offset, offset + page_size - 1).execute().data or []
        )
        rows.extend(batch)
        if len(batch) < page_size:
            break
        offset += page_size
    return rows


def _tiebreaker_scores(rule, usernames, ctx):
    """Returns {username: score} for this rule, higher = better, among
    just these (currently tied) usernames -- or None if this rule can't
    be applied at all right now (e.g. no tiebreaker game configured),
    in which case the caller moves on to the next rule in the chain
    untouched. A per-player None score (only possible for score_guess)
    means THAT player couldn't be scored (no guess submitted) -- they
    sort after everyone who could be, and stay grouped with any other
    unscored players for the next rule."""
    uset = set(usernames)

    if rule == "head_to_head":
        # Among these tied players only: for every game where two of them
        # picked DIFFERENT teams, the one who picked the actual winner
        # gets a point against the other. Summed across every pair and
        # every graded game they're both in. Deliberately recomputed from
        # scratch each time this is called (not reused across recursion
        # levels) -- the pairwise comparisons change depending on exactly
        # who's still in the tied group at this point in the chain.
        sub = [p for p in ctx["picks"] if p["username"] in uset]
        by_game = {}
        for p in sub:
            by_game.setdefault(p["game_id"], {})[p["username"]] = p["selected_team"]
        h2h = {u: 0 for u in usernames}
        for game_id, picks_map in by_game.items():
            winning_team = ctx["games_by_id"].get(game_id, {}).get("winning_team")
            if not winning_team:
                continue
            players_in_game = list(picks_map.keys())
            for i in range(len(players_in_game)):
                for j in range(i + 1, len(players_in_game)):
                    a, b = players_in_game[i], players_in_game[j]
                    if picks_map[a] == picks_map[b]:
                        continue  # same pick -- doesn't separate them
                    if picks_map[a] == winning_team:
                        h2h[a] += 1
                    elif picks_map[b] == winning_team:
                        h2h[b] += 1
        return h2h

    if rule == "margin":
        # Cumulative picks.margin (already signed from each player's own
        # perspective -- see the grading loop/backfill tool) across every
        # graded pick all season.
        totals = {u: 0.0 for u in usernames}
        for p in ctx["picks"]:
            if p["username"] in uset and p.get("margin") is not None:
                totals[p["username"]] += float(p["margin"])
        return totals

    if rule == "score_guess":
        if ctx["tb_final_total"] is None:
            return None  # no tiebreaker game configured, or it's not final yet
        result = {}
        for u in usernames:
            guess = ctx["guesses_by_username"].get(u)
            result[u] = None if guess is None else -abs(float(guess) - ctx["tb_final_total"])
        return result

    return None


def resolve_tiebreaker_groups(tied_usernames, rules, ctx):
    """Returns an ORDERED list of (members, decided_by_label) -- members
    is a still-tied cluster (size 1 once fully resolved), decided_by_label
    is which method separated this cluster from the others at the step
    that did it (None if the whole chain ran out and this cluster of
    size > 1 is still tied, same as today's "share a place" behavior)."""
    if len(tied_usernames) <= 1:
        return [(list(tied_usernames), None)]
    if not rules:
        return [(list(tied_usernames), None)]

    rule, remaining_rules = rules[0], rules[1:]
    scores = _tiebreaker_scores(rule, tied_usernames, ctx)
    if scores is None:
        return resolve_tiebreaker_groups(tied_usernames, remaining_rules, ctx)

    ordered = sorted(tied_usernames, key=lambda u: (scores.get(u) is None, -(scores.get(u) or 0)))
    buckets = []
    for u in ordered:
        v = scores.get(u)
        if buckets and buckets[-1][0] == v and v is not None:
            buckets[-1][1].append(u)
        else:
            buckets.append([v, [u]])

    result = []
    label = TIEBREAKER_SHORT_LABELS.get(rule, rule)
    for v, members in buckets:
        if len(members) == 1:
            result.append((members, label))
        else:
            result.extend(resolve_tiebreaker_groups(members, remaining_rules, ctx))
    return result


# Same "remember me" browser storage keys/helpers as app.py -- see there for
# the full explanation.
REMEMBER_AT_KEY = "pick7_remember_at"
REMEMBER_RT_KEY = "pick7_remember_rt"


def remember_session_in_browser(access_token, refresh_token):
    components.html(f"""
        <script>
        try {{
            localStorage.setItem({json.dumps(REMEMBER_AT_KEY)}, {json.dumps(access_token)});
            localStorage.setItem({json.dumps(REMEMBER_RT_KEY)}, {json.dumps(refresh_token)});
        }} catch (e) {{}}
        </script>
    """, height=0)


def forget_session_in_browser():
    components.html(f"""
        <script>
        try {{
            localStorage.removeItem({json.dumps(REMEMBER_AT_KEY)});
            localStorage.removeItem({json.dumps(REMEMBER_RT_KEY)});
        }} catch (e) {{}}
        </script>
    """, height=0)


if st.session_state.get("access_token"):
    try:
        supabase.auth.set_session(st.session_state.access_token, st.session_state.refresh_token)
    except Exception:
        # Same fix as app.py: try one explicit refresh before giving up --
        # keeps this page's queries authenticated instead of silently
        # falling back to an anon-level session.
        try:
            refreshed = supabase.auth.refresh_session(st.session_state.refresh_token)
            st.session_state.access_token = refreshed.session.access_token
            st.session_state.refresh_token = refreshed.session.refresh_token
            remember_session_in_browser(refreshed.session.access_token, refreshed.session.refresh_token)
        except Exception:
            # Genuinely dead -- clear it out (quietly, matching this page's
            # existing behavior) rather than leaving a broken session
            # sitting in session_state; app.py will show the login screen
            # again on the next visit there.
            st.session_state.user = None
            st.session_state.access_token = None
            st.session_state.refresh_token = None
            forget_session_in_browser()
            st.session_state["_just_logged_out"] = True

CURRENT_LEAGUE_ID = None
if st.session_state.get("user"):
    _lb_user_leagues = get_user_leagues(st.session_state.user.id)
    if _lb_user_leagues:
        if len(_lb_user_leagues) == 1:
            _lb_current_league = _lb_user_leagues[0]
        else:
            _lb_remembered_id = st.session_state.get("current_league_id")
            _lb_idx = next((i for i, l in enumerate(_lb_user_leagues) if l["id"] == _lb_remembered_id), 0)
            _lb_current_league = st.sidebar.selectbox(
                "League", options=_lb_user_leagues, index=_lb_idx,
                format_func=lambda l: l["name"], key="lb_league_selector",
            )
        st.session_state["current_league_id"] = _lb_current_league["id"]
        CURRENT_LEAGUE_ID = _lb_current_league["id"]

if CURRENT_LEAGUE_ID is None:
    _lb_fallback_league = supabase.table("leagues").select("id").order("id").limit(1).execute().data
    CURRENT_LEAGUE_ID = _lb_fallback_league[0]["id"] if _lb_fallback_league else None

is_admin = False
if st.session_state.get("user"):
    is_admin = is_league_admin(CURRENT_LEAGUE_ID, st.session_state.user.id)

st.title("🏆 League Standings & Leaderboard")
st.write("Running tab of each participant's record week over week.")

# Refresh controls, same idea as the main app page -- available to everyone,
# since seeing updated standings matters to players too, not just admins.
col_refresh_btn, col_auto_toggle, col_auto_interval = st.columns([1, 1, 1])
with col_refresh_btn:
    if st.button("🔄 Refresh Now"):
        st.rerun()
with col_auto_toggle:
    lb_auto_refresh_on = st.checkbox("Auto-refresh", key="lb_auto_refresh_enabled")
with col_auto_interval:
    if lb_auto_refresh_on:
        lb_interval_label = st.selectbox(
            "Every:", ["60 sec", "2 min", "5 min"], key="lb_auto_refresh_interval", label_visibility="collapsed",
        )
        lb_interval_seconds = {"60 sec": 60, "2 min": 120, "5 min": 300}[lb_interval_label]
        st_autorefresh(interval=lb_interval_seconds * 1000, key="lb_autorefresh")

if is_admin:
    with st.expander("🏁 Grade Finished Games (Admin)"):
        # Follows the same shared "global_week" used on the app and Admin pages --
        # changing it here also updates it there, and vice versa. Note: Streamlit
        # deletes a widget's own session_state key entirely when you navigate away
        # from the page it's on, so the widget key must be reseeded from
        # global_week whenever it's missing -- not just "when global_week last
        # changed", since the key can vanish even when global_week hasn't.
        if "global_week" not in st.session_state:
            st.session_state["global_week"] = 1

        if "lb_grade_week" not in st.session_state:
            st.session_state["lb_grade_week"] = st.session_state["global_week"]

        _grade_season_weeks = (get_current_season() or {}).get("season_weeks", 16)
        grade_week_num = st.selectbox("Week to grade:", options=list(range(1, _grade_season_weeks + 1)), key="lb_grade_week")

        if grade_week_num != st.session_state["global_week"]:
            st.session_state["global_week"] = grade_week_num

        if st.button("🔄 Refresh Scores & Grade", type="primary", key="lb_grade_btn"):
            games_in_week = supabase.table("games").select("*").eq("week_number", grade_week_num).eq("season_id", get_current_season_id()).execute().data

            if not games_in_week:
                st.warning(f"No games found for Week {grade_week_num}.")
            else:
                with st.spinner("Pulling final scores from ESPN..."):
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
                    for g in games_in_week:
                        games_by_league.setdefault(g["league"], []).append(g)

                    espn_scores = {}

                    for league_name, league_games in games_by_league.items():
                        url = league_url_map.get(league_name)
                        if not url:
                            continue

                        kickoff_dates = []
                        for g in league_games:
                            try:
                                kickoff_dates.append(datetime.fromisoformat(g["kickoff_time"].replace("Z", "+00:00")))
                            except (ValueError, AttributeError, TypeError):
                                pass
                        if not kickoff_dates:
                            continue

                        # ESPN's scoreboard endpoint used to accept a "YYYYMMDD-YYYYMMDD"
                        # date range, but it now rejects any hyphenated range with an
                        # HTTP 400 ("Failed to get events endpoint.") -- only a single
                        # bare date works. So fetch each unique kickoff date separately
                        # and merge the results, instead of one request for the whole
                        # week's span.
                        unique_dates = sorted({d.strftime("%Y%m%d") for d in kickoff_dates})

                        for date_str in unique_dates:
                            # ESPN also silently truncates CFB results to a fraction
                            # of the real slate when "limit" is set anywhere near/at
                            # 1000 (a value that used to work fine) -- 500 is
                            # comfortably under whatever their new cap is.
                            params = {"limit": 500, "dates": date_str}
                            if league_name == "CFB":
                                params["groups"] = 80

                            try:
                                resp = requests.get(url, params=params, headers=headers, timeout=15)
                                if resp.status_code != 200:
                                    st.warning(f"{league_name} score refresh failed for {date_str}: HTTP {resp.status_code}")
                                    continue
                                data = resp.json()
                                time_module.sleep(2)
                            except Exception as e:
                                st.warning(f"{league_name} score refresh error for {date_str}: {e}")
                                continue

                            for event in data.get("events", []):
                                gid = f"espn_{event.get('id')}"
                                state = event.get("status", {}).get("type", {}).get("state", "pre")

                                competitions = event.get("competitions", [{}])[0]
                                competitors = competitions.get("competitors", [])
                                home_node = next((c for c in competitors if c.get("homeAway") == "home"), {})
                                away_node = next((c for c in competitors if c.get("homeAway") == "away"), {})
                                try:
                                    home_score = int(home_node.get("score", 0))
                                    away_score = int(away_node.get("score", 0))
                                except (TypeError, ValueError):
                                    home_score, away_score = 0, 0

                                espn_scores[gid] = {"state": state, "home_score": home_score, "away_score": away_score}

                    graded_count = 0
                    already_final_count = 0
                    still_pending_count = 0

                    for g in games_in_week:
                        if g.get("status") == "final":
                            already_final_count += 1
                            continue

                        live = espn_scores.get(g["game_id"])
                        if not live or live["state"] != "post":
                            still_pending_count += 1
                            continue

                        home_score, away_score = live["home_score"], live["away_score"]

                        spread_num_str = (g.get("spread_value") or "").rsplit(" ", 1)[-1]
                        try:
                            spread_num = float(spread_num_str)
                        except ValueError:
                            spread_num = 0.0

                        fav_is_home = bool(g.get("favorite_team_home"))
                        fav_score = home_score if fav_is_home else away_score
                        und_score = away_score if fav_is_home else home_score

                        margin = (fav_score + spread_num) - und_score
                        winning_team = g.get("favorite_team") if margin > 0 else g.get("underdog_team")

                        supabase.table("games").update({
                            "status": "final",
                            "winning_team": winning_team,
                            "home_score": home_score,
                            "away_score": away_score,
                        }).eq("id", g["id"]).execute()

                        picks_for_game = supabase.table("picks").select("*").eq("game_id", g["game_id"]).execute().data
                        for p in picks_for_game:
                            locked_spread_str = (p.get("spread_at_pick") or g.get("spread_value") or "").rsplit(" ", 1)[-1]
                            try:
                                locked_spread_num = float(locked_spread_str)
                            except ValueError:
                                locked_spread_num = spread_num

                            pick_margin = (fav_score + locked_spread_num) - und_score
                            pick_winning_team = g.get("favorite_team") if pick_margin > 0 else g.get("underdog_team")
                            pick_result = "win" if p.get("selected_team") == pick_winning_team else "loss"

                            supabase.table("picks").update({"result": pick_result}).eq("id", p["id"]).execute()

                        graded_count += 1

                st.success(
                    f"Graded {graded_count} newly-final game(s) for Week {grade_week_num}. "
                    f"{already_final_count} were already graded, {still_pending_count} still in progress or not yet started."
                )
                st.rerun()

try:
    # Pull from picks_week_tallies (a view that pre-groups picks by
    # user/week, already used by the PWA's own leaderboard) instead of the
    # raw picks table directly. The raw table has passed Supabase's default
    # 1000-row API cap, so a plain unfiltered select on it silently
    # truncates and produces wrong, randomly-shifting totals -- whoever's
    # rows happen to fall past row 1000 just vanishes from the standings.
    # The view avoids this by aggregating server-side, so only one small
    # row per player per week ever crosses the wire.
    tallies_data = supabase.table("picks_week_tallies").select("username, week_number, wins, losses").eq("season_id", get_current_season_id()).execute().data

    if not tallies_data:
        st.info("No player picks have been submitted yet in this league.")
    else:
        df_tallies = pd.DataFrame(tallies_data)
        df_graded = df_tallies[(df_tallies["wins"] > 0) | (df_tallies["losses"] > 0)]

        if df_graded.empty:
            st.info("🏈 Total standings will update here as soon as the commissioner grades completed games.")
            st.subheader("Active League Roster")
            st.dataframe(df_tallies[["username"]].drop_duplicates().reset_index(drop=True), use_container_width=True)
        else:
            standings = df_graded.groupby("username")[["wins", "losses"]].sum().reset_index()
            standings = standings.rename(columns={"wins": "Wins", "losses": "Losses"})
            standings["Win %"] = (standings["Wins"] / (standings["Wins"] + standings["Losses"])).round(3)

            # Rank by total WINS (not win %) -- someone who skips a week shouldn't
            # rank higher just for having fewer picks. Ties share the same place,
            # same as "1-2-2-4" scoring: method="min" matches Excel's RANK().
            standings["Place"] = standings["Wins"].rank(method="min", ascending=False).astype(int)
            standings = standings.sort_values(["Wins", "Losses"], ascending=[False, True]).reset_index(drop=True)
            standings["Tiebreaker"] = ""

            # Season-end tiebreakers -- only kicks in once this league has a
            # tiebreaker chain configured (Admin page, Leagues tab, Edit
            # League) AND the season's last week is fully graded. No
            # "closing the league out" step involved. Until both are true,
            # tied players keep sharing a place, same as always.
            _tb_league_row = supabase.table("leagues").select("tiebreaker_rules").eq("id", CURRENT_LEAGUE_ID).maybe_single().execute().data or {}
            _tb_rules = _tb_league_row.get("tiebreaker_rules") or []
            _tb_season_weeks = (get_current_season() or {}).get("season_weeks", 16)
            _tb_has_ties = standings["Wins"].duplicated(keep=False).any()
            _tb_applied = False

            if _tb_rules and _tb_has_ties and season_last_week_complete(get_current_season_id(), _tb_season_weeks):
                _tb_season_row = supabase.table("seasons").select("tiebreaker_game_id").eq("id", get_current_season_id()).maybe_single().execute().data or {}
                _tb_final_total = None
                _tb_guesses_by_username = {}
                if _tb_season_row.get("tiebreaker_game_id"):
                    _tb_game_row = supabase.table("games").select("status, home_score, away_score").eq("id", _tb_season_row["tiebreaker_game_id"]).maybe_single().execute().data
                    if _tb_game_row and _tb_game_row.get("status") == "final" and _tb_game_row.get("home_score") is not None and _tb_game_row.get("away_score") is not None:
                        _tb_final_total = float(_tb_game_row["home_score"]) + float(_tb_game_row["away_score"])
                    _tb_guess_rows = supabase.table("tiebreaker_guesses").select("user_id, guess").eq("season_id", get_current_season_id()).execute().data or []
                    _tb_players = get_league_players(CURRENT_LEAGUE_ID)
                    _tb_username_by_id = {p["id"]: p["username"] for p in _tb_players if p.get("id")}
                    _tb_guesses_by_username = {
                        _tb_username_by_id[g["user_id"]]: g["guess"]
                        for g in _tb_guess_rows if g.get("user_id") in _tb_username_by_id
                    }

                _tb_picks = _fetch_paginated("picks", "username, game_id, selected_team, margin", get_current_season_id())
                _tb_games_rows = _fetch_paginated("games", "game_id, winning_team", get_current_season_id())
                _tb_games_by_id = {g["game_id"]: g for g in _tb_games_rows}
                _tb_ctx = {
                    "picks": _tb_picks,
                    "games_by_id": _tb_games_by_id,
                    "tb_final_total": _tb_final_total,
                    "guesses_by_username": _tb_guesses_by_username,
                }

                _tb_new_place = {}
                _tb_note = {}
                for _, _tb_group_df in standings.groupby("Wins", sort=False):
                    _tb_tied_usernames = _tb_group_df["username"].tolist()
                    _tb_base_place = int(_tb_group_df["Place"].iloc[0])
                    if len(_tb_tied_usernames) == 1:
                        _tb_new_place[_tb_tied_usernames[0]] = _tb_base_place
                        continue
                    _tb_place_counter = _tb_base_place
                    for _tb_members, _tb_label in resolve_tiebreaker_groups(_tb_tied_usernames, _tb_rules, _tb_ctx):
                        for _tb_u in _tb_members:
                            _tb_new_place[_tb_u] = _tb_place_counter
                            if _tb_label:
                                _tb_note[_tb_u] = _tb_label
                        _tb_place_counter += len(_tb_members)

                standings["Place"] = standings["username"].map(_tb_new_place).astype(int)
                standings["Tiebreaker"] = standings["username"].map(lambda u: _tb_note.get(u, ""))
                standings = standings.sort_values(["Place", "Wins"], ascending=[True, False]).reset_index(drop=True)
                _tb_applied = True

            medals = {1: "🥇", 2: "🥈", 3: "🥉"}
            standings["Rank"] = standings["Place"].map(lambda p: medals.get(p, str(p)))
            standings = standings.rename(columns={"username": "Player"})

            # Week selector for the per-week record column -- follows the same
            # shared "global_week" as everywhere else in the app. Same fix as
            # above: reseed whenever the widget key is missing, since Streamlit
            # deletes it on navigating away regardless of whether global_week
            # itself changed in the meantime.
            if "global_week" not in st.session_state:
                st.session_state["global_week"] = 1
            if "lb_view_week" not in st.session_state:
                st.session_state["lb_view_week"] = st.session_state["global_week"]

            _view_season_weeks = (get_current_season() or {}).get("season_weeks", 16)
            selected_week = st.selectbox("Show record for week:", options=list(range(1, _view_season_weeks + 1)), key="lb_view_week")

            if selected_week != st.session_state["global_week"]:
                st.session_state["global_week"] = selected_week

            # Per-week record, merged in alongside the overall record
            week_df = df_graded[df_graded["week_number"] == selected_week]
            if week_df.empty:
                week_record = pd.DataFrame(columns=["Player", "WeekWins", "WeekLosses"])
            else:
                week_record = week_df.groupby("username")[["wins", "losses"]].sum().reset_index().rename(
                    columns={"username": "Player", "wins": "WeekWins", "losses": "WeekLosses"}
                )

            display_standings = standings.merge(week_record, on="Player", how="left")
            display_standings["WeekWins"] = display_standings["WeekWins"].fillna(0).astype(int)
            display_standings["WeekLosses"] = display_standings["WeekLosses"].fillna(0).astype(int)
            display_standings["Overall Record"] = display_standings["Wins"].astype(str) + " | " + display_standings["Losses"].astype(str)
            display_standings[f"Week {selected_week} Record"] = display_standings["WeekWins"].astype(str) + " | " + display_standings["WeekLosses"].astype(str)
            _tb_display_cols = ["Rank", "Player", "Overall Record", f"Week {selected_week} Record", "Win %"]
            if "Tiebreaker" in display_standings.columns and (display_standings["Tiebreaker"] != "").any():
                _tb_display_cols.append("Tiebreaker")
            display_standings = display_standings[_tb_display_cols]

            st.subheader("🔥 Current Standings")
            if _tb_applied:
                st.caption(
                    "🏆 Season complete — ties broken using: " +
                    " → ".join(TIEBREAKER_SHORT_LABELS.get(r, r) for r in _tb_rules) +
                    ". The \"Tiebreaker\" column shows which step decided each resolved tie; "
                    "players still listed at the same place remain tied even after the full chain."
                )
            elif _tb_rules and _tb_has_ties:
                st.caption("ℹ️ This league's tiebreaker chain will apply to these ties once the season is complete.")
            st.dataframe(display_standings, use_container_width=True, hide_index=True)

            # 📢 Notify players once a week's games are ALL graded -- separate
            # from grade-games' own automatic 15-minute Cron run, since nothing
            # there can know "this is a good moment to tell everyone." An admin
            # looks at these standings, confirms the week looks right, and
            # sends a push to everyone -- same push plumbing as the other
            # notification features, just never automatic. Gated on
            # selected_week (whatever week they're already viewing standings
            # for above) actually being fully graded, not just partly.
            if is_admin:
                graded_check_games = supabase.table("games").select("id,status").eq("week_number", selected_week).eq("season_id", get_current_season_id()).execute().data or []
                graded_check_total = len(graded_check_games)
                graded_check_pending = sum(1 for g in graded_check_games if g.get("status") != "final")

                st.write("")
                if graded_check_total == 0:
                    st.caption(f"No games loaded for Week {selected_week} yet -- nothing to notify about.")
                elif graded_check_pending > 0:
                    st.caption(
                        f"⏳ {graded_check_pending} of {graded_check_total} game(s) in Week {selected_week} "
                        "aren't graded yet. Check back once they're all final to notify players."
                    )
                elif st.session_state.get("pending_notify_graded_week") == selected_week:
                    st.write(f"Send a push notification to everyone that Week {selected_week}'s results are final?")
                    col_notify_yes, col_notify_no = st.columns(2)
                    with col_notify_yes:
                        notify_confirm_clicked = st.button(
                            "Yes, notify everyone", type="primary", key="confirm_notify_graded", use_container_width=True,
                        )
                    with col_notify_no:
                        notify_cancel_clicked = st.button("Cancel", key="cancel_notify_graded", use_container_width=True)

                    if notify_confirm_clicked:
                        try:
                            supabase.table("week_graded_announcements").insert({
                                "week_number": int(selected_week), "created_by": st.session_state.user.id,
                            }).execute()
                            st.session_state["pending_notify_graded_week"] = None
                            st.success(f"Notification sent -- everyone's being told Week {selected_week} is final.")
                        except Exception as e:
                            st.error(f"Couldn't send the notification: {e}")
                    elif notify_cancel_clicked:
                        st.session_state["pending_notify_graded_week"] = None
                        st.rerun()
                else:
                    if st.button(f"📢 Notify Players -- Week {selected_week} Results Are In", key="notify_graded_btn"):
                        st.session_state["pending_notify_graded_week"] = selected_week
                        st.rerun()

            if is_admin:
                players_rows = get_league_players(CURRENT_LEAGUE_ID)
                paid_by_username = {p["username"]: bool(p.get("paid")) for p in players_rows}

                def build_leaderboard_workbook(standings_df):
                    wb = Workbook()
                    ws = wb.active
                    ws.title = "Season Standings"

                    header_font = Font(name="Arial", bold=True, color="FFFFFF")
                    header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
                    center = Alignment(horizontal="center")
                    divider = Border(right=Side(style="thin", color="000000"))

                    # Row 1: Player and Place/Paid span two rows; Overall Record spans two columns.
                    ws.cell(row=1, column=1, value="Player")
                    ws.merge_cells(start_row=1, start_column=1, end_row=2, end_column=1)
                    ws.cell(row=1, column=2, value="Overall Record")
                    ws.merge_cells(start_row=1, start_column=2, end_row=1, end_column=3)
                    ws.cell(row=1, column=4, value="Place")
                    ws.merge_cells(start_row=1, start_column=4, end_row=2, end_column=4)
                    ws.cell(row=1, column=5, value="Paid")
                    ws.merge_cells(start_row=1, start_column=5, end_row=2, end_column=5)

                    for row in (1, 2):
                        for col_idx in range(1, 6):
                            cell = ws.cell(row=row, column=col_idx)
                            cell.font = header_font
                            cell.fill = header_fill
                            cell.alignment = center

                    medal_colors = {1: "FFD700", 2: "C0C0C0", 3: "CD7F32"}

                    for _, row in standings_df.iterrows():
                        paid = paid_by_username.get(row["Player"], False)
                        ws.append([row["Player"], int(row["Wins"]), int(row["Losses"]), row["Rank"], "Yes" if paid else "No"])
                        r_idx = ws.max_row
                        name_cell = ws.cell(row=r_idx, column=1)
                        name_cell.font = Font(name="Arial", bold=True)
                        paid_color = "FF00B050" if paid else "FFFF0000"
                        name_cell.fill = PatternFill(start_color=paid_color, end_color=paid_color, fill_type="solid")
                        for col_idx in (2, 3, 4, 5):
                            ws.cell(row=r_idx, column=col_idx).font = Font(name="Arial")
                        ws.cell(row=r_idx, column=2).border = divider  # the vertical line between wins/losses

                        if int(row["Place"]) in medal_colors:
                            rank_cell = ws.cell(row=r_idx, column=4)
                            rank_cell.font = Font(name="Arial", bold=True)
                            rank_color = medal_colors[int(row["Place"])]
                            rank_cell.fill = PatternFill(start_color=rank_color, end_color=rank_color, fill_type="solid")

                    headers = ["Player", "Overall Record", "", "Place", "Paid"]
                    for col_idx, header in enumerate(headers, start=1):
                        col_letter = get_column_letter(col_idx)
                        longest = max(
                            [len(str(header))] +
                            [len(str(ws.cell(row=r, column=col_idx).value or "")) for r in range(3, ws.max_row + 1)]
                        )
                        ws.column_dimensions[col_letter].width = min(longest + 3, 22)
                    ws.freeze_panes = "A3"

                    buffer = io.BytesIO()
                    wb.save(buffer)
                    buffer.seek(0)
                    return buffer

                leaderboard_buffer = build_leaderboard_workbook(standings)
                st.download_button(
                    "⬇️ Export Leaderboard (.xlsx)",
                    data=leaderboard_buffer,
                    file_name="season_leaderboard.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )

except Exception as e:
    st.error(f"Error building standings board: {e}")
